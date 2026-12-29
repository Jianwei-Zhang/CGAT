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
from collections import deque
from concurrent.futures import ThreadPoolExecutor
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

from ExtensionFamilies import fingerprint as _fingerprint
from FamilyTools import (
    _STAT_FINGERPRINT_MIN_BYTES,
    content_hash as true_content_hash,
    drop_file_cache,
    file_stat_identity,
    file_stat_identity_from_stat,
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
# Paged sparse bitset for prefixed ordinals: 65,536 bits = 8 KiB per page,
# capped at 512 resident pages (4 MiB total RAM) with disk SQLite spill.
_BITSET_PAGE_SHIFT = 16
_BITSET_PAGE_MASK = (1 << _BITSET_PAGE_SHIFT) - 1
_BITSET_PAGE_BYTES = 1 << (_BITSET_PAGE_SHIFT - 3)  # 8192 bytes
_MAX_BITSET_PAGES = 512
_BAD_QUAL_BYTES = re.compile(rb"[^\x21-\x7e]")
_BAD_QUAL_STR = re.compile(r"[^\x21-\x7e]")
_STAT_KEYS = frozenset({"size", "mtime_ns", "ctime_ns", "ino"})


def _strict_verify():
    return os.environ.get("CGAT_STRICT_VERIFY") == "1"


def _is_hex64(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _is_stat_identity(value):
    return (
        isinstance(value, dict)
        and set(value) == _STAT_KEYS
        and all(type(v) is int and v >= 0 for v in value.values())
    )


def _portable_stat(value):
    # st_dev is a local mount number, not part of an on-disk cache binding.
    # Accept the old five-field shape, but never discard an unknown field.
    if isinstance(value, dict) and "dev" in value:
        value = value.copy()
        dev = value.pop("dev")
        if type(dev) is not int or dev < 0:
            raise ValueError("ONT quality cache changed: invalid device number")
    if not _is_stat_identity(value):
        raise ValueError("ONT quality cache changed: invalid stat identity")
    return value


def _path_stat(path):
    return _portable_stat(file_stat_identity(path))


def _fd_stat(st):
    return _portable_stat(file_stat_identity_from_stat(st))


def _portable_source(source):
    if not isinstance(source, dict):
        raise ValueError("ONT quality cache changed: invalid source")
    return dict(source, stat=_portable_stat(source["stat"])) if "stat" in source else source


def _cache_sources(contract):
    sources = [_portable_source(s) for s in contract]
    return sources, [_path_stat(s["path"]) for s in sources]


def _portable_metadata(payload):
    """Normalize both key inputs and receipts, without changing caller-owned contracts."""
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("sources"), list)
        or not isinstance(payload.get("source_stats"), list)
    ):
        raise ValueError("ONT quality cache changed: invalid metadata")
    result = payload.copy()
    result["sources"] = [_portable_source(s) for s in payload["sources"]]
    result["source_stats"] = [_portable_stat(st) for st in payload["source_stats"]]
    if payload.get("working_fasta") is not None:
        result["working_fasta"] = _portable_source(payload["working_fasta"])
    for key in ("db_stat", "bin_stat"):
        if key in payload:
            result[key] = _portable_stat(payload[key])
    return result


def fingerprint(payload):
    """Canonical ONT cache key, including when supplied legacy source stats."""
    return _fingerprint(_portable_metadata(payload))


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
            "stat": _path_stat(resolved),
        })
    return out


def _verify_sources(contract, label="Original ONT FASTQ changed"):
    for source in contract:
        path = source["path"]
        if content_hash(path) != source["sha256"]:
            raise ValueError(f"{label}: {path}")
        if "stat" in source and _path_stat(path) != _portable_stat(source["stat"]):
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


def _lexical_parts(raw_path):
    """Split a path lexically from '/' without resolving symlinks or collapsing '..'."""
    raw_str = os.fspath(raw_path)
    if not raw_str or not raw_str.strip():
        raise ValueError("Empty ONT quality cache directory path")
    if not os.path.isabs(raw_str):
        cwd = os.getcwd()
        raw_str = os.path.join(cwd, raw_str)
    parts = [p for p in raw_str.split("/") if p and p != "."]
    if not parts:
        raise ValueError("Refusing root directory as ONT quality cache: " + raw_str)
    return raw_str, parts


def validate_quality_cache_path(raw_path):
    """Validate every existing path component of raw_path with O_NOFOLLOW; return lexical normalized Path."""
    raw_str, parts = _lexical_parts(raw_path)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    cur_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for idx, part in enumerate(parts):
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                # Non-existent trailing components are allowed (will be created under O_NOFOLLOW),
                # but check lstat in case of any unexpected dangling symlink and reject '..' after missing.
                try:
                    st = os.lstat(part, dir_fd=cur_fd)
                    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                        raise ValueError("Refusing symlinked or non-directory ONT quality cache: " + raw_str)
                except FileNotFoundError:
                    pass
                if any(rem == ".." for rem in parts[idx + 1 :]):
                    raise ValueError("Refusing parent traversal through non-existent ONT quality cache path: " + raw_str)
                break
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError("Refusing symlinked or non-directory ONT quality cache: " + raw_str) from exc
                raise
            os.close(cur_fd)
            cur_fd = next_fd
    finally:
        if cur_fd >= 0:
            os.close(cur_fd)
    return Path(os.path.normpath("/" + "/".join(parts)))


def resolve_quality_cache_dir(base=None, default_out=None):
    """Resolve ONT quality cache directory lexically in precedence order:
    explicit base.ont_quality_cache -> DEGAP_ONT_QUALITY_CACHE env var -> <out>/ont-quality-cache.
    Refuses symlinked cache directories or symlinked ancestor components without resolving symlinks.
    """
    explicit = getattr(base, "ont_quality_cache", None) if base is not None else None
    if explicit:
        return validate_quality_cache_path(explicit)
    env_dir = (os.environ.get("DEGAP_ONT_QUALITY_CACHE") or "").strip()
    if env_dir:
        return validate_quality_cache_path(env_dir)
    out_dir = getattr(base, "out", None) if base is not None else None
    if not out_dir:
        out_dir = default_out
    if not out_dir:
        raise ValueError("Cannot resolve ONT quality cache directory without base.out or DEGAP_ONT_QUALITY_CACHE")
    out_str = os.fspath(out_dir)
    candidate = os.path.join(out_str, "ont-quality-cache")
    return validate_quality_cache_path(candidate)


@contextlib.contextmanager
def _open_cache_dir(directory):
    """Walk directory from '/' with O_NOFOLLOW, create missing leaf/sub-dirs at mode 0700, yield (Path, dir_fd)."""
    raw_str, parts = _lexical_parts(directory)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    cur_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts:
            created = False
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                if part == "..":
                    raise ValueError("Refusing invalid ONT quality cache path: " + raw_str)
                try:
                    os.mkdir(part, 0o700, dir_fd=cur_fd)
                    created = True
                except FileExistsError:
                    pass
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise ValueError("Refusing symlinked or non-directory ONT quality cache: " + raw_str) from exc
                    raise
                try:
                    next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise ValueError("Refusing symlinked or non-directory ONT quality cache: " + raw_str) from exc
                    raise
                if created:
                    os.fchmod(next_fd, 0o700)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError("Refusing symlinked or non-directory ONT quality cache: " + raw_str) from exc
                raise
            os.close(cur_fd)
            cur_fd = next_fd
        lexical_path = Path(os.path.normpath("/" + "/".join(parts)))
        yield lexical_path, cur_fd
    finally:
        if cur_fd >= 0:
            os.close(cur_fd)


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
            raise ValueError("Refusing non-regular ONT quality cache lock: " + name)
        if (st.st_mode & 0o777) != 0o600:
            os.fchmod(fd, 0o600)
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


def _unlink_uncommitted_nofollow(dir_fd, *names):
    """Safely remove uncommitted final-name artifacts for an identity without a receipt (refusing symlinks)."""
    for name in names:
        try:
            st = os.lstat(name, dir_fd=dir_fd)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError("Refusing symlinked or non-regular ONT quality cache artifact: " + name)
        os.unlink(name, dir_fd=dir_fd)


def _fd_sha256(fd):
    """Compute true content SHA-256 of an open file descriptor from offset 0, then rewind to 0."""
    hasher = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        block = os.read(fd, 4 * 1024 * 1024)
        if not block:
            break
        hasher.update(block)
    os.lseek(fd, 0, os.SEEK_SET)
    return hasher.hexdigest()


def _fstat_regular_nofollow(dir_fd, name, *, compute_sha256=False):
    """Open name via dir_fd with O_NOFOLLOW, verify regular file, return stat identity (and optional true sha256)."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError as exc:
        raise ValueError("ONT quality cache changed: " + name) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("ONT quality cache changed: " + name)
        ident = _fd_stat(st)
        if compute_sha256:
            return ident, _fd_sha256(fd)
        return ident
    finally:
        os.close(fd)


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
def _open_regular_ro_pinned(dir_fd, name, *, expected_stat=None, expected_sha256=None):
    """Open a cached regular file via dir_fd + O_NOFOLLOW, verify stat/sha256 on the SAME fd, and verify after read."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError as exc:
        raise ValueError("ONT quality cache changed: " + name) from exc
    stream = None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ValueError("ONT quality cache changed: " + name)
        actual_stat = _fd_stat(fst)
        if expected_stat is not None and actual_stat != expected_stat:
            raise ValueError("ONT quality cache changed: " + name)
        if expected_sha256 is not None and _fd_sha256(fd) != expected_sha256:
            raise ValueError("ONT quality cache changed: " + name)
        stream = os.fdopen(fd, "rb")
        fd = -1
        yield stream
        # Confirm underlying pinned inode was never mutated or replaced during read.
        after = os.fstat(stream.fileno())
        if (after.st_dev, after.st_ino) != (fst.st_dev, fst.st_ino) or (
            expected_stat is not None and _fd_stat(after) != expected_stat
        ):
            raise ValueError("ONT quality cache changed: " + name)
        lst = os.lstat(name, dir_fd=dir_fd)
        if stat.S_ISLNK(lst.st_mode) or (lst.st_dev, lst.st_ino) != (fst.st_dev, fst.st_ino):
            raise ValueError("ONT quality cache changed: " + name)
    finally:
        if stream is not None:
            stream.close()
        elif fd >= 0:
            os.close(fd)


def _has_other_fd_for_inode(exclude_fd, dev, ino):
    """Best-effort Linux /proc/self/fd confirmation that SQLite holds an open fd for the pinned inode."""
    proc_fd = "/proc/self/fd"
    if not os.path.isdir(proc_fd):
        return True
    try:
        entries = os.listdir(proc_fd)
    except OSError:
        return True
    for entry in entries:
        try:
            cfd = int(entry)
        except ValueError:
            continue
        if cfd == exclude_fd:
            continue
        try:
            cst = os.fstat(cfd)
        except OSError:
            continue
        if cst.st_dev == dev and cst.st_ino == ino:
            return True
    return False


@contextlib.contextmanager
def _connect_sqlite_ro_pinned(dir_fd, directory, name, *, expected_stat=None, expected_sha256=None):
    """Open SQLite read-only while holding a verified O_NOFOLLOW fd open to eliminate check-close-reopen races."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError as exc:
        raise ValueError("ONT quality cache changed: " + name) from exc
    conn = None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ValueError("ONT quality cache changed: " + name)
        actual_stat = _fd_stat(fst)
        if expected_stat is not None and actual_stat != expected_stat:
            raise ValueError("ONT quality cache changed: " + name)
        if expected_sha256 is not None and _fd_sha256(fd) != expected_sha256:
            raise ValueError("ONT quality cache changed: " + name)
        dir_st = os.fstat(dir_fd)
        path_dir_st = os.lstat(directory)
        if stat.S_ISLNK(path_dir_st.st_mode) or (dir_st.st_dev, dir_st.st_ino) != (path_dir_st.st_dev, path_dir_st.st_ino):
            raise ValueError("ONT quality cache changed: " + str(directory))
        path = directory / name
        lst = os.lstat(path)
        if stat.S_ISLNK(lst.st_mode) or (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
            raise ValueError("ONT quality cache changed: " + str(path))
        conn = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        # Force SQLite to open its file descriptor immediately and verify it opened the pinned inode.
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        lst_after_open = os.lstat(name, dir_fd=dir_fd)
        if (
            stat.S_ISLNK(lst_after_open.st_mode)
            or (lst_after_open.st_dev, lst_after_open.st_ino) != (fst.st_dev, fst.st_ino)
            or not _has_other_fd_for_inode(fd, fst.st_dev, fst.st_ino)
        ):
            raise ValueError("ONT quality cache changed: " + str(path))
        yield conn
        # Re-verify pinned inode and directory entry after queries complete.
        post_fst = os.fstat(fd)
        if (post_fst.st_dev, post_fst.st_ino) != (fst.st_dev, fst.st_ino) or (
            expected_stat is not None and _fd_stat(post_fst) != expected_stat
        ):
            raise ValueError("ONT quality cache changed: " + str(path))
        lst_post = os.lstat(name, dir_fd=dir_fd)
        if stat.S_ISLNK(lst_post.st_mode) or (lst_post.st_dev, lst_post.st_ino) != (fst.st_dev, fst.st_ino):
            raise ValueError("ONT quality cache changed: " + str(path))
    except sqlite3.DatabaseError as error:
        raise ValueError("ONT quality cache changed: " + name) from error
    finally:
        if conn is not None:
            conn.close()
        os.close(fd)


def _rmtree_nofollow_at(dir_fd, name):
    """Safely remove a private staging subdirectory via dir_fd without following symlinks."""
    try:
        st = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError("Refusing symlinked or non-directory ONT staging directory: " + name)
    sub_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        for entry in os.listdir(sub_fd):
            est = os.lstat(entry, dir_fd=sub_fd)
            if stat.S_ISDIR(est.st_mode):
                _rmtree_nofollow_at(sub_fd, entry)
            else:
                os.unlink(entry, dir_fd=sub_fd)
    finally:
        os.close(sub_fd)
    os.rmdir(name, dir_fd=dir_fd)


@contextlib.contextmanager
def _open_staging_dir(dir_fd, cache_dir, identity):
    """Create a clean 0700 identity-specific staging dir via dir_fd under LOCK_EX, yielding (Path, staging_fd)."""
    staging_name = f".staging-{identity}"
    _rmtree_nofollow_at(dir_fd, staging_name)
    os.mkdir(staging_name, 0o700, dir_fd=dir_fd)
    staging_fd = os.open(staging_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        os.fchmod(staging_fd, 0o700)
        yield cache_dir / staging_name, staging_fd
    finally:
        os.close(staging_fd)
        try:
            _rmtree_nofollow_at(dir_fd, staging_name)
        except OSError:
            pass


def _precreate_file_0600(dir_fd, name):
    """Atomically create a new regular file at mode 0600 via dir_fd + O_NOFOLLOW (immune to umask)."""
    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def _finalize_staged_file_0600(staging_fd, name):
    """Ensure staged file is regular, mode 0600, fsynced, and return its true SHA-256."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=staging_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Refusing non-regular staged ONT cache file: " + name)
        os.fchmod(fd, 0o600)
        os.fsync(fd)
        return _fd_sha256(fd)
    finally:
        os.close(fd)


def _atomic_json_via_staging(staging_fd, dir_fd, target_name, payload):
    fd = os.open("receipt.json", os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=staging_fd)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = -1
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        if fd >= 0:
            os.close(fd)
    os.replace("receipt.json", target_name, src_dir_fd=staging_fd, dst_dir_fd=dir_fd)


def _total_source_bytes(contract):
    return sum(Path(source["path"]).stat().st_size for source in contract)


def _is_compressed_path(path):
    return str(path).lower().endswith((".gz", ".bgz"))


def _worker_count(threads):
    if threads is None:
        threads = os.cpu_count() or 1
    return max(1, min(8, int(threads)))


@contextlib.contextmanager
def _open_fastq_binary(path, *, threads=None):
    """Stream raw FASTQ bytes using multi-threaded pigz when available."""
    path_str = str(path)
    if _is_compressed_path(path_str):
        pigz = shutil.which("pigz")
        gzip_bin = shutil.which("gzip")
        cmd = None
        if pigz:
            cmd = [pigz, "-dc", "-p", str(_worker_count(threads)), path_str]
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


def _iter_working_fasta_ids(wf, *, chunk_size=4 * 1024 * 1024):
    """Yield retained read ID bytes directly from working_fasta via fast 4 MiB binary scans.

    Zero reliance on external sibling .fai files so truncated or interior-omitted .fai files
    can never silently drop retained reads from qblocks.
    """
    wf = Path(wf).resolve()
    if wf.stat().st_size == 0:
        return
    in_header = False
    header_buf = bytearray()
    prev_ended_nl = True  # start of file acts as after newline
    with wf.open("rb") as stream:
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                break
            pos = 0
            n = len(chunk)
            if in_header:
                nl = chunk.find(b"\n")
                if nl < 0:
                    header_buf.extend(chunk)
                    prev_ended_nl = False
                    continue
                header_buf.extend(chunk[:nl])
                rest = bytes(header_buf).strip()
                if rest:
                    yield rest.split(None, 1)[0]
                header_buf.clear()
                in_header = False
                pos = nl  # keep pos on '\n' so chunk.find(b"\n>", pos) catches adjacent headers
                prev_ended_nl = False
            if prev_ended_nl and pos < n and chunk[pos] == 62:  # ord('>') == 62
                nl = chunk.find(b"\n", pos + 1)
                if nl < 0:
                    header_buf.extend(chunk[pos + 1 :])
                    in_header = True
                    prev_ended_nl = False
                    continue
                rest = chunk[pos + 1 : nl].strip()
                if rest:
                    yield rest.split(None, 1)[0]
                pos = nl
            while pos < n:
                idx = chunk.find(b"\n>", pos)
                if idx < 0:
                    break
                hdr_start = idx + 2
                nl = chunk.find(b"\n", hdr_start)
                if nl < 0:
                    header_buf.extend(chunk[hdr_start:])
                    in_header = True
                    break
                rest = chunk[hdr_start:nl].strip()
                if rest:
                    yield rest.split(None, 1)[0]
                pos = nl
            if not in_header:
                prev_ended_nl = chunk[-1] == 10  # ord('\n') == 10
    if in_header and header_buf:
        rest = bytes(header_buf).strip()
        if rest:
            yield rest.split(None, 1)[0]
    drop_file_cache(wf)


class _WorkingFastaFilter:
    """Memory-bounded working_fasta membership filter (paged bitsets + SQLite spill for sparse ordinals & plain IDs)."""

    def __init__(self, working_fasta_path, contract, staging_dir, *, staging_fd=None):
        self.bitsets = {}  # input_index -> {page_id: bytearray(_BITSET_PAGE_BYTES)}
        self.max_ordinals = {}
        self._total_pages = 0
        self._ord_db = None
        self._ord_conn = None
        self._ord_spill_inputs = set()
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
                self.bitsets[input_index] = {}
                self.max_ordinals[input_index] = 0
            else:
                has_plain = True

        plain_batch = []
        ord_batch = []
        if has_plain:
            self._plain_mem = set()

        for rid_b in _iter_working_fasta_ids(working_fasta_path):
            for input_index, tag_bytes, tag_len in prefixed_tags:
                if rid_b.startswith(tag_bytes):
                    ord_idx = _canonical_positive_int_bytes(rid_b[tag_len:])
                    if ord_idx is not None:
                        self._add_ordinal(input_index, ord_idx, staging_dir, staging_fd, ord_batch)
                        break
            # When ANY source uses plain IDs, record EVERY retained ID in plain membership
            # even if it also matched a prefixed source's ordinal tag so mixed-source duplicates
            # are ALWAYS detected on subset hits as well as subset misses and full builds.
            if has_plain:
                if self._plain_mem is not None:
                    self._plain_mem.add(rid_b)
                    if len(self._plain_mem) > _PLAIN_KEEP_MEM_LIMIT:
                        self._spill_plain_to_disk(staging_dir, staging_fd)
                else:
                    plain_batch.append((rid_b.decode("utf-8", errors="surrogateescape"),))
                    if len(plain_batch) >= _SQL_INSERT_BATCH:
                        self._plain_conn.executemany("INSERT OR IGNORE INTO keep_ids VALUES (?)", plain_batch)
                        plain_batch.clear()

        if self._ord_conn is not None:
            if ord_batch:
                self._ord_conn.executemany("INSERT OR IGNORE INTO keep_ordinals VALUES (?, ?)", ord_batch)
                ord_batch.clear()
            self._ord_conn.commit()
        if self._plain_conn is not None:
            if plain_batch:
                self._plain_conn.executemany("INSERT OR IGNORE INTO keep_ids VALUES (?)", plain_batch)
                plain_batch.clear()
            self._plain_conn.commit()

    def _ensure_ord_db(self, staging_dir, staging_fd):
        if self._ord_conn is not None:
            return
        self._ord_db = staging_dir / "keep_ordinals.sqlite"
        if staging_fd is not None:
            _precreate_file_0600(staging_fd, "keep_ordinals.sqlite")
        else:
            fd = os.open(self._ord_db, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.fchmod(fd, 0o600)
            os.close(fd)
        conn = sqlite3.connect(self._ord_db)
        conn.execute("PRAGMA journal_mode = OFF")
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute("PRAGMA temp_store = FILE")
        conn.execute("PRAGMA cache_size = -16384")
        conn.execute("CREATE TABLE keep_ordinals (input_idx INTEGER NOT NULL, ord_text TEXT NOT NULL, PRIMARY KEY (input_idx, ord_text))")
        self._ord_conn = conn

    def _add_ordinal(self, input_index, ord_idx, staging_dir, staging_fd, ord_batch):
        if ord_idx > self.max_ordinals[input_index]:
            self.max_ordinals[input_index] = ord_idx
        pages = self.bitsets[input_index]
        page_id = ord_idx >> _BITSET_PAGE_SHIFT
        page = pages.get(page_id)
        if page is None:
            if self._total_pages < _MAX_BITSET_PAGES:
                page = bytearray(_BITSET_PAGE_BYTES)
                pages[page_id] = page
                self._total_pages += 1
            else:
                self._ensure_ord_db(staging_dir, staging_fd)
                self._ord_spill_inputs.add(input_index)
                ord_batch.append((input_index, str(ord_idx)))
                if len(ord_batch) >= _SQL_INSERT_BATCH:
                    self._ord_conn.executemany("INSERT OR IGNORE INTO keep_ordinals VALUES (?, ?)", ord_batch)
                    ord_batch.clear()
                return
        local_bit = ord_idx & _BITSET_PAGE_MASK
        page[local_bit >> 3] |= (1 << (local_bit & 7))

    def _spill_plain_to_disk(self, staging_dir, staging_fd):
        self._plain_db = staging_dir / "keep_ids.sqlite"
        if staging_fd is not None:
            _precreate_file_0600(staging_fd, "keep_ids.sqlite")
        else:
            fd = os.open(self._plain_db, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.fchmod(fd, 0o600)
            os.close(fd)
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

    def allocated_bitset_bytes(self):
        return sum(len(page) for pages in self.bitsets.values() for page in pages.values())

    def has_ordinal(self, input_index, rec_idx):
        max_ord = self.max_ordinals.get(input_index, 0)
        if rec_idx > max_ord or rec_idx <= 0:
            return False
        page = self.bitsets[input_index].get(rec_idx >> _BITSET_PAGE_SHIFT)
        if page is not None:
            local_bit = rec_idx & _BITSET_PAGE_MASK
            return bool(page[local_bit >> 3] & (1 << (local_bit & 7)))
        if self._ord_conn is not None and input_index in self._ord_spill_inputs:
            return (
                self._ord_conn.execute(
                    "SELECT 1 FROM keep_ordinals WHERE input_idx = ? AND ord_text = ?",
                    (input_index, str(rec_idx)),
                ).fetchone()
                is not None
            )
        return False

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
        self._total_pages = 0
        self._ord_spill_inputs.clear()
        if self._ord_conn is not None:
            try:
                self._ord_conn.close()
            finally:
                self._ord_conn = None
        if self._ord_db is not None and self._ord_db.exists():
            try:
                self._ord_db.unlink()
            except OSError:
                pass
            self._ord_db = None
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


def _build_full_index(contract, source_stats, cache_dir, dir_fd, identity, db_name, receipt_name):
    """Build small full compressed SQLite quality store at mode 0600 with true SHA-256 and db_stat."""
    _unlink_uncommitted_nofollow(dir_fd, db_name)
    with _open_staging_dir(dir_fd, cache_dir, identity) as (staging, staging_fd):
        tmp_name = "qualities.sqlite"
        temporary = staging / tmp_name
        _precreate_file_0600(staging_fd, tmp_name)
        source_content_shas = []
        connection = sqlite3.connect(temporary)
        try:
            connection.execute("PRAGMA journal_mode = OFF")
            connection.execute("PRAGMA synchronous = OFF")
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
                source_content_shas.append(true_content_hash(path))
                if content_hash(path) != source["sha256"] or _path_stat(path) != source_stats[input_index - 1]:
                    raise ValueError("Original ONT FASTQ changed while indexing: " + path)
            if not count:
                raise ValueError("Original ONT FASTQ is empty")
            connection.commit()
        finally:
            connection.close()
        db_sha256 = _finalize_staged_file_0600(staging_fd, tmp_name)
        os.replace(tmp_name, db_name, src_dir_fd=staging_fd, dst_dir_fd=dir_fd)
        db_stat = _fstat_regular_nofollow(dir_fd, db_name)
        _atomic_json_via_staging(
            staging_fd,
            dir_fd,
            receipt_name,
            {
                "schema": 2,
                "mode": "full",
                "sources": contract,
                "source_stats": source_stats,
                "source_content_sha256": source_content_shas,
                "sha256": db_sha256,
                "db_sha256": db_sha256,
                "db_stat": db_stat,
                "reads": count,
            },
        )


def _validate_full_index_receipt(saved, contract, source_stats, dir_fd, db_name, database, *, strict):
    if (
        saved.get("schema") != 2
        or saved.get("mode") != "full"
        or saved.get("sources") != contract
        or saved.get("source_stats") != source_stats
        or not _is_stat_identity(saved.get("db_stat"))
        or not _is_hex64(saved.get("db_sha256"))
        or saved.get("sha256") != saved.get("db_sha256")
        or not _exists_regular_nofollow(dir_fd, db_name)
    ):
        raise ValueError("ONT quality cache changed: " + str(database))
    if strict:
        src_shas = saved.get("source_content_sha256")
        if not isinstance(src_shas, list) or len(src_shas) != len(contract):
            raise ValueError("ONT quality cache changed: " + str(database))
        for idx, source in enumerate(contract):
            if true_content_hash(source["path"]) != src_shas[idx]:
                raise ValueError("Original ONT FASTQ changed: " + source["path"])


def _quality_index(contract, directory):
    if not contract:
        raise ValueError("ONT-only assembly requires original FASTQ with genuine qualities; "
                         "ONT FASTA alone is not supported. Supply --ont reads.fastq[.gz].")
    strict = _strict_verify()
    with _open_cache_dir(directory) as (cache_dir, dir_fd):
        contract, source_stats = _cache_sources(contract)
        identity = fingerprint({"schema": 2, "mode": "full", "sources": contract, "source_stats": source_stats})
        db_name = identity + ".sqlite"
        receipt_name = identity + ".json"
        lock_name = identity + ".lock"
        database = cache_dir / db_name
        with _open_lock_nofollow(dir_fd, lock_name) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            _verify_sources(contract)
            if not _exists_regular_nofollow(dir_fd, receipt_name):
                fcntl.flock(lock, fcntl.LOCK_UN)
                fcntl.flock(lock, fcntl.LOCK_EX)
                _verify_sources(contract)
                if not _exists_regular_nofollow(dir_fd, receipt_name):
                    _build_full_index(contract, source_stats, cache_dir, dir_fd, identity, db_name, receipt_name)
            saved = _portable_metadata(_read_json_nofollow(dir_fd, receipt_name))
            _validate_full_index_receipt(saved, contract, source_stats, dir_fd, db_name, database, strict=strict)
            db_stat, db_sha = _fstat_regular_nofollow(dir_fd, db_name, compute_sha256=True)
            if db_stat != saved["db_stat"] or db_sha != saved["db_sha256"]:
                raise ValueError("ONT quality cache changed: " + str(database))
            return database


def _full_index_lookup(selected_ids, contract, directory):
    """Pinned O(K) lookup from the <=64 MiB full compressed SQLite quality store."""
    if not contract:
        raise ValueError("ONT-only assembly requires original FASTQ with genuine qualities; "
                         "ONT FASTA alone is not supported. Supply --ont reads.fastq[.gz].")
    strict = _strict_verify()
    with _open_cache_dir(directory) as (cache_dir, dir_fd):
        contract, source_stats = _cache_sources(contract)
        identity = fingerprint({"schema": 2, "mode": "full", "sources": contract, "source_stats": source_stats})
        db_name = identity + ".sqlite"
        receipt_name = identity + ".json"
        lock_name = identity + ".lock"
        database = cache_dir / db_name
        with _open_lock_nofollow(dir_fd, lock_name) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            _verify_sources(contract)
            if not _exists_regular_nofollow(dir_fd, receipt_name):
                fcntl.flock(lock, fcntl.LOCK_UN)
                fcntl.flock(lock, fcntl.LOCK_EX)
                _verify_sources(contract)
                if not _exists_regular_nofollow(dir_fd, receipt_name):
                    _build_full_index(contract, source_stats, cache_dir, dir_fd, identity, db_name, receipt_name)
            saved = _portable_metadata(_read_json_nofollow(dir_fd, receipt_name))
            _validate_full_index_receipt(saved, contract, source_stats, dir_fd, db_name, database, strict=strict)
            resolved = {}
            with _connect_sqlite_ro_pinned(
                dir_fd,
                cache_dir,
                db_name,
                expected_stat=saved["db_stat"],
                expected_sha256=saved["db_sha256"],
            ) as connection:
                for rid in dict.fromkeys(selected_ids):
                    row = connection.execute("SELECT record FROM reads WHERE id=?", (rid,)).fetchone()
                    if row is None:
                        raise ValueError("Selected ONT read missing from original FASTQ: " + rid)
                    try:
                        seq, qual = zlib.decompress(row[0]).decode("ascii").split("\n")
                    except (zlib.error, UnicodeDecodeError, ValueError) as error:
                        raise ValueError("ONT quality cache changed: " + str(database)) from error
                    resolved[rid] = (seq, qual)
    return resolved


def _build_offset_index(contract, source_stats, cache_dir, dir_fd, identity, db_name, receipt_name):
    """One-time linear binary pass recording read_id -> (source_idx, byte_offset) for uncompressed FASTQ."""
    _unlink_uncommitted_nofollow(dir_fd, db_name)
    with _open_staging_dir(dir_fd, cache_dir, identity) as (staging, staging_fd):
        tmp_name = "offset.sqlite"
        temporary = staging / tmp_name
        _precreate_file_0600(staging_fd, tmp_name)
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
                expected_stat = source_stats[source_idx]
                prefix = source.get("id_prefix")
                rec_idx = 0
                byte_offset = 0
                src_hasher = hashlib.sha256()
                raw_fd = os.open(path, os.O_RDONLY)
                with os.fdopen(raw_fd, "rb", buffering=4 * 1024 * 1024) as stream:
                    st_before = os.fstat(stream.fileno())
                    if not stat.S_ISREG(st_before.st_mode) or _fd_stat(st_before) != expected_stat:
                        raise ValueError("Original ONT FASTQ changed while indexing: " + path)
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
                    st_after = os.fstat(stream.fileno())
                    if st_after.st_dev != st_before.st_dev or _fd_stat(st_after) != expected_stat:
                        raise ValueError("Original ONT FASTQ changed while indexing: " + path)
                count += rec_idx
                source_content_shas.append(src_hasher.hexdigest())
                drop_file_cache(path)
                if content_hash(path) != source["sha256"] or _path_stat(path) != expected_stat:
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
        db_sha256 = _finalize_staged_file_0600(staging_fd, tmp_name)
        os.replace(tmp_name, db_name, src_dir_fd=staging_fd, dst_dir_fd=dir_fd)
        db_stat = _fstat_regular_nofollow(dir_fd, db_name)
        _atomic_json_via_staging(
            staging_fd,
            dir_fd,
            receipt_name,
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


def _offset_index_lookup(selected_ids, contract, directory):
    """O(K) direct-seek lookup for uncompressed FASTQ sources with pinned raw FASTQ descriptors."""
    if not contract:
        raise ValueError("ONT-only assembly requires original FASTQ with genuine qualities; "
                         "ONT FASTA alone is not supported. Supply --ont reads.fastq[.gz].")
    strict = _strict_verify()
    with _open_cache_dir(directory) as (cache_dir, dir_fd):
        contract, source_stats = _cache_sources(contract)
        identity = fingerprint({"schema": 4, "mode": "offset", "sources": contract, "source_stats": source_stats})
        db_name = identity + ".offset.sqlite"
        receipt_name = identity + ".offset.json"
        lock_name = identity + ".offset.lock"
        database = cache_dir / db_name

        with _open_lock_nofollow(dir_fd, lock_name) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            _verify_sources(contract)
            if not _exists_regular_nofollow(dir_fd, receipt_name):
                fcntl.flock(lock, fcntl.LOCK_UN)
                fcntl.flock(lock, fcntl.LOCK_EX)
                _verify_sources(contract)
                if not _exists_regular_nofollow(dir_fd, receipt_name):
                    _build_offset_index(contract, source_stats, cache_dir, dir_fd, identity, db_name, receipt_name)
            saved = _portable_metadata(_read_json_nofollow(dir_fd, receipt_name))
            if (
                saved.get("schema") != 4
                or saved.get("mode") != "offset"
                or saved.get("sources") != contract
                or saved.get("source_stats") != source_stats
                or not _is_stat_identity(saved.get("db_stat"))
                or not _is_hex64(saved.get("db_sha256"))
                or not _exists_regular_nofollow(dir_fd, db_name)
            ):
                raise ValueError("ONT quality cache changed: " + str(database))
            if strict:
                src_shas = saved.get("source_content_sha256")
                if not isinstance(src_shas, list) or len(src_shas) != len(contract):
                    raise ValueError("ONT quality cache changed: " + str(database))
                for idx, source in enumerate(contract):
                    if true_content_hash(source["path"]) != src_shas[idx]:
                        raise ValueError("Original ONT FASTQ changed: " + source["path"])

            by_source = {}
            found_ids = set()
            with _connect_sqlite_ro_pinned(
                dir_fd,
                cache_dir,
                db_name,
                expected_stat=saved["db_stat"],
                expected_sha256=(saved["db_sha256"] if strict else None),
            ) as connection:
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

            for rid in selected_ids:
                if rid not in found_ids:
                    raise ValueError("Selected ONT read missing from original FASTQ: " + rid)

            resolved = {}
            for source_idx, entries in by_source.items():
                if not (0 <= source_idx < len(contract)):
                    raise ValueError("ONT quality cache changed: " + str(database))
                source = contract[source_idx]
                path = source["path"]
                expected_stat = source_stats[source_idx]
                if "stat" in source and source["stat"] != expected_stat:
                    raise ValueError("Original ONT FASTQ changed: " + path)
                has_prefix = "id_prefix" in source
                entries.sort(key=lambda item: item[0])
                raw_fd = os.open(path, os.O_RDONLY)
                with os.fdopen(raw_fd, "rb") as stream:
                    st_before = os.fstat(stream.fileno())
                    if not stat.S_ISREG(st_before.st_mode) or _fd_stat(st_before) != expected_stat:
                        raise ValueError("Original ONT FASTQ changed: " + path)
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
                    st_after = os.fstat(stream.fileno())
                    if st_after.st_dev != st_before.st_dev or _fd_stat(st_after) != expected_stat:
                        raise ValueError("Original ONT FASTQ changed: " + path)
                if _path_stat(path) != expected_stat:
                    raise ValueError("Original ONT FASTQ changed: " + path)
    return resolved


def _pack_qblock(items):
    """Own the detached batch; only the IDs need to survive compression."""
    raw = bytearray()
    ids = []
    for rid, seq, qual in items:
        ids.append(rid.decode("utf-8"))
        raw += struct.pack("<II", len(rid), len(seq))
        raw += rid
        raw += seq
        raw += qual
    items.clear()
    del seq, qual
    compressed = zlib.compress(raw, level=1)
    del raw
    return ids, compressed, hashlib.sha256(compressed).digest()


def _build_qblocks_sidecar(
    contract,
    source_stats,
    cache_dir,
    dir_fd,
    identity,
    bin_name,
    db_name,
    receipt_name,
    *,
    working_fasta_spec=None,
    threads=None,
):
    """One-time streaming build of chunked-zlib random-access quality sidecar for .fastq.gz/.bgz inputs."""
    workers = _worker_count(threads)
    _unlink_uncommitted_nofollow(dir_fd, bin_name, db_name)
    wf_filter = None
    with _open_staging_dir(dir_fd, cache_dir, identity) as (staging, staging_fd):
        tmp_bin_name = "qblocks.bin"
        tmp_db_name = "qblocks.sqlite"
        tmp_db = staging / tmp_db_name
        try:
            if working_fasta_spec is not None:
                wf_filter = _WorkingFastaFilter(
                    working_fasta_spec["path"], contract, staging, staging_fd=staging_fd
                )

            _precreate_file_0600(staging_fd, tmp_db_name)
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

                bin_fd = os.open(
                    tmp_bin_name,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=staging_fd,
                )
                os.fchmod(bin_fd, 0o600)
                max_in_flight = workers * 2
                pending = deque()
                with (
                    os.fdopen(bin_fd, "wb", buffering=4 * 1024 * 1024) as bin_stream,
                    ThreadPoolExecutor(max_workers=workers) as pool,
                ):
                    bin_stream.write(_QBLOCK_MAGIC)
                    bin_hasher.update(_QBLOCK_MAGIC)
                    bin_offset = len(_QBLOCK_MAGIC)

                    def write_next():
                        # The reader alone owns offsets, the file hash and both SQL batches.
                        nonlocal block_count, bin_offset
                        ids, compressed, block_sha = pending.popleft().result()
                        comp_len = len(compressed)
                        offset = bin_offset
                        bin_stream.write(compressed)
                        bin_hasher.update(compressed)
                        del compressed
                        bin_offset += comp_len
                        block_batch.append((offset, comp_len, block_sha))
                        for item_idx, rid in enumerate(ids):
                            sql_batch.append((rid, offset, comp_len, item_idx))
                        if len(block_batch) >= 1000:
                            connection.executemany("INSERT INTO blocks VALUES (?, ?, ?)", block_batch)
                            block_batch.clear()
                        if len(sql_batch) >= _SQL_INSERT_BATCH:
                            connection.executemany("INSERT INTO reads VALUES (?, ?, ?, ?)", sql_batch)
                            sql_batch.clear()
                        block_count += 1

                    def flush_block():
                        nonlocal block_items, block_raw_bytes
                        if not block_items:
                            return
                        pending.append(pool.submit(_pack_qblock, block_items))
                        block_items = []
                        block_raw_bytes = 0
                        if len(pending) >= max_in_flight:
                            write_next()

                    try:
                        for input_index, source in enumerate(contract, 1):
                            path = source["path"]
                            prefix = source.get("id_prefix")
                            is_prefixed = prefix is not None
                            max_ordinal = wf_filter.max_ordinal(input_index) if (is_prefixed and wf_filter is not None) else None

                            with _open_fastq_binary(path, threads=workers) as (stream, early_stop):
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

                            if content_hash(path) != source["sha256"] or _path_stat(path) != source_stats[input_index - 1]:
                                raise ValueError("Original ONT FASTQ changed while indexing: " + path)

                        flush_block()
                        while pending:
                            write_next()
                        bin_stream.flush()
                        os.fsync(bin_stream.fileno())
                    except BaseException:
                        for fut in pending:
                            fut.cancel()
                        raise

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
                    or _path_stat(working_fasta_spec["path"]) != working_fasta_spec["stat"]
                ):
                    raise ValueError("Working ONT FASTA changed while indexing: " + working_fasta_spec["path"])

            bin_sha256 = bin_hasher.hexdigest()
            db_sha256 = _finalize_staged_file_0600(staging_fd, tmp_db_name)

            os.replace(tmp_bin_name, bin_name, src_dir_fd=staging_fd, dst_dir_fd=dir_fd)
            os.replace(tmp_db_name, db_name, src_dir_fd=staging_fd, dst_dir_fd=dir_fd)
            drop_file_cache(cache_dir / bin_name)
            bin_stat = _fstat_regular_nofollow(dir_fd, bin_name)
            db_stat = _fstat_regular_nofollow(dir_fd, db_name)
            _atomic_json_via_staging(
                staging_fd,
                dir_fd,
                receipt_name,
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


def _ids_covered(connection, ids):
    """Check every distinct ID per bounded batch against idx_reads_id (not just the selected K)."""
    batch_size = max(1, int(_SQL_IN_BATCH))
    try:
        connection.execute("PRAGMA cache_size = -32768")
    except sqlite3.DatabaseError:
        pass
    full_sql = f"SELECT count(*) FROM reads WHERE id IN ({','.join('?' for _ in range(batch_size))})"
    batch = set()

    def covered():
        sql = full_sql if len(batch) == batch_size else (
            f"SELECT count(*) FROM reads WHERE id IN ({','.join('?' for _ in batch)})"
        )
        count, = connection.execute(sql, tuple(batch)).fetchone()
        return count == len(batch)

    for rid in ids:
        try:
            batch.add(rid.decode("utf-8"))
        except UnicodeDecodeError:
            return False
        if len(batch) == batch_size:
            if not covered():
                return False
            batch.clear()
    return not batch or covered()


def _subtraction_fai_coverage(connection, wf, *, saved_reads=None, fai_cache=None):
    """Use only the paired, sealed subtraction index. A fresh-looking bare .fai can omit interior IDs."""
    path = Path(wf["path"])
    receipt = path.parent / "read-subtraction.json"
    fai = Path(str(path) + ".fai")
    try:
        if not receipt.is_file() or receipt.is_symlink() or not fai.is_file() or fai.is_symlink():
            return None
        receipt_st = receipt.stat()
        meta = json.loads(receipt.read_bytes())
        fa_info, idx = meta["output_fasta"], meta["output_fai"]
        expected_reads = meta["counts"]["output_reads"]
        if type(expected_reads) is not int or expected_reads < 0:
            return None
        # read_digest may be a stat token for large FASTAs. Only trust the producer's
        # paired publication if the FASTA hasn't changed since the receipt was written.
        size = wf["stat"]["size"]
        exact_digest = _strict_verify() or size < _STAT_FINGERPRINT_MIN_BYTES
        if (
            meta["schema"] != "degap.read-subtraction.v1"
            or meta["mode"] != "auto"
            or meta["platform"] != "ont"
            or fa_info["path"] != str(path)
            or fa_info["size"] != size
            or not _is_hex64(fa_info["sha256"])
            or (exact_digest and fa_info["sha256"] != wf["sha256"])
            or wf["stat"]["mtime_ns"] > receipt_st.st_mtime_ns
            or wf["stat"]["ctime_ns"] > receipt_st.st_ctime_ns
            or idx["path"] != str(fai)
            or not _is_hex64(idx["sha256"])
        ):
            return None

        fd = os.open(fai, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or fst.st_size != idx["size"]:
                return None
            fai_stat = _fd_stat(fst)
            cache_key = (str(fai), idx["sha256"], expected_reads, tuple(sorted(fai_stat.items())))
            cached_ok = fai_cache.get(cache_key) if fai_cache is not None else None
            if cached_ok is False:
                return None
            # A sidecar with fewer unique reads than a verified subtraction index cannot cover it.
            if saved_reads is not None and saved_reads < expected_reads:
                if cached_ok is True:
                    return False
                digest = hashlib.sha256()
                count = 0
                ended_nl = True
                with os.fdopen(fd, "rb", buffering=0) as raw:
                    fd = -1
                    while True:
                        chunk = raw.read(4 * 1024 * 1024)
                        if not chunk:
                            break
                        digest.update(chunk)
                        count += chunk.count(b"\n")
                        ended_nl = chunk[-1] == 10
                if not ended_nl:
                    count += 1
                ok = digest.hexdigest() == idx["sha256"] and count == expected_reads
                if fai_cache is not None:
                    fai_cache[cache_key] = ok
                return False if ok else None

            digest = hashlib.sha256()
            count = 0
            carry = b""
            ended_nl = True
            chunk_buf = None
            chunk_pos = 0

            def ids(raw):
                nonlocal count, carry, ended_nl, chunk_buf, chunk_pos
                while True:
                    chunk = raw.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                    ended_nl = chunk[-1] == 10
                    data = carry + chunk if carry else chunk
                    last_nl = data.rfind(b"\n")
                    if last_nl < 0:
                        carry = data
                        continue
                    carry = data[last_nl + 1 :]
                    lines = data[:last_nl].split(b"\n")
                    chunk_buf = lines
                    for i, line in enumerate(lines):
                        chunk_pos = i + 1
                        count += 1
                        yield line.split(b"\t", 1)[0]
                    chunk_buf = None
                    chunk_pos = 0
                if carry:
                    count += 1
                    ended_nl = True
                    line = carry
                    carry = b""
                    yield line.split(b"\t", 1)[0]

            with os.fdopen(fd, "rb", buffering=0) as raw:
                fd = -1
                rows = ids(raw)
                covered = _ids_covered(connection, rows)
                if not covered:
                    # Finish verifying the index in 4 MiB chunks before trusting even a negative result.
                    if chunk_buf is not None:
                        count += len(chunk_buf) - chunk_pos
                        chunk_buf = None
                    while True:
                        chunk = raw.read(4 * 1024 * 1024)
                        if not chunk:
                            break
                        digest.update(chunk)
                        count += chunk.count(b"\n")
                        ended_nl = chunk[-1] == 10
                    if not ended_nl:
                        count += 1
            ok = digest.hexdigest() == idx["sha256"] and count == expected_reads
            if fai_cache is not None:
                fai_cache[cache_key] = ok
            if ok:
                return covered
        finally:
            if fd >= 0:
                os.close(fd)
            drop_file_cache(fai)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _qblocks_inputs(saved):
    inputs = {k: saved[k] for k in ("schema", "mode", "sources", "source_stats")}
    if saved.get("working_fasta") is not None:
        inputs["working_fasta"] = saved["working_fasta"]
    return inputs


def _same_qblocks_sources(inputs, request):
    # Never allow a subset to stand in for an unsubtracted (full) request.
    return "working_fasta" in request and all(
        inputs[k] == request[k] for k in ("schema", "mode", "sources", "source_stats")
    )


def _find_legacy_qblocks(dir_fd, identity, request):
    """Cold miss only. Prefer exact legacy names, then full indexes, then larger subsets."""
    suffix = ".qblocks.json"
    matches = []
    for name in os.listdir(dir_fd):
        key = name[:-len(suffix)]
        if not name.endswith(suffix) or not _is_hex64(key) or key == identity:
            continue
        try:
            if not _exists_regular_nofollow(dir_fd, name):
                continue
            saved = _read_json_nofollow(dir_fd, name)
            raw = _qblocks_inputs(saved)
            inputs = _portable_metadata(raw)
            if key not in (_fingerprint(raw), _fingerprint(inputs)):
                continue
            if inputs == request:
                matches.append((0, 0, key))
            elif _same_qblocks_sources(inputs, request):
                matches.append((1 if "working_fasta" not in inputs else 2, -int(saved["reads"]), key))
        except (KeyError, TypeError, ValueError):
            continue
    return [key for _, _, key in sorted(matches)]


@contextlib.contextmanager
def _open_qblocks(cache_dir, dir_fd, key, request, identity, ref, *, fai_cache=None):
    """Re-read under the artifact lock. Keep the same verified descriptors through coverage and lookup."""
    db_name, bin_name = key + ".qblocks.sqlite", key + ".qblocks.bin"
    raw = _read_json_nofollow(dir_fd, key + ".qblocks.json")
    try:
        saved = _portable_metadata(raw)
        inputs = _qblocks_inputs(saved)
        valid_key = key in (_fingerprint(inputs), _fingerprint(_qblocks_inputs(raw)))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("ONT quality cache changed: " + db_name) from exc
    exact = inputs == request
    if (
        not valid_key
        or not (exact or _same_qblocks_sources(inputs, request))
        or not _is_stat_identity(saved.get("bin_stat"))
        or not _is_stat_identity(saved.get("db_stat"))
        or not _is_hex64(saved.get("bin_sha256"))
        or not _is_hex64(saved.get("db_sha256"))
        or not _exists_regular_nofollow(dir_fd, bin_name)
        or not _exists_regular_nofollow(dir_fd, db_name)
    ):
        raise ValueError("ONT quality cache changed: " + db_name)
    # Legacy string hints prove only exact hits. Bind a cross-subset proof to BOTH
    # the requested identity and the complete portable receipt; never follow chains.
    proof = key if exact else {
        "target": key,
        "coverage": _fingerprint({"request": identity, "target": key, "receipt": saved}),
    }
    if ref is not None and ref != proof:
        raise ValueError("ONT quality cache changed: " + identity + ".qblocks.ref")
    strict = _strict_verify()
    with _open_regular_ro_pinned(
        dir_fd, bin_name, expected_stat=saved["bin_stat"], expected_sha256=saved["bin_sha256"] if strict else None,
    ) as stream, _connect_sqlite_ro_pinned(
        dir_fd, cache_dir, db_name, expected_stat=saved["db_stat"], expected_sha256=saved["db_sha256"] if strict else None,
    ) as connection:
        if stream.read(len(_QBLOCK_MAGIC)) != _QBLOCK_MAGIC:
            raise ValueError("ONT quality cache changed: " + bin_name)
        if not exact and ref is None and "working_fasta" in inputs:
            wf = request["working_fasta"]
            saved_reads = saved.get("reads") if type(saved.get("reads")) is int else None
            covered = _subtraction_fai_coverage(connection, wf, saved_reads=saved_reads, fai_cache=fai_cache)
            if covered is None:
                covered = _ids_covered(connection, _iter_working_fasta_ids(wf["path"]))
            if not covered:
                yield None
                return
        yield proof, (connection, stream, cache_dir / bin_name)


@contextlib.contextmanager
def _locked_qblocks(cache_dir, dir_fd, request, threads):
    """Lock the requested name and any adopted artifact; never link or rename sealed files."""
    identity = fingerprint(request)
    contract = request["sources"]
    receipt = identity + ".qblocks.json"
    ref_name = identity + ".qblocks.ref"
    with _open_lock_nofollow(dir_fd, identity + ".qblocks.lock") as lock:
        for mode in (fcntl.LOCK_SH, fcntl.LOCK_EX):
            fcntl.flock(lock, mode)
            _verify_sources(contract)
            if _exists_regular_nofollow(dir_fd, receipt):
                with _open_qblocks(cache_dir, dir_fd, identity, request, identity, None) as (_, handles):
                    yield handles
                return
            has_ref = _exists_regular_nofollow(dir_fd, ref_name)
            if has_ref or mode == fcntl.LOCK_EX:
                break
            fcntl.flock(lock, fcntl.LOCK_UN)
        ref = None
        if has_ref:
            ref = _read_json_nofollow(dir_fd, ref_name)
            key = ref.get("target") if isinstance(ref, dict) else ref
            if not _is_hex64(key) or key == identity or not _exists_regular_nofollow(dir_fd, key + ".qblocks.json"):
                raise ValueError("ONT quality cache changed: " + ref_name)
            candidates = [key]
        else:
            candidates = _find_legacy_qblocks(dir_fd, identity, request)
        fai_cache = {}
        for key in candidates:
            with _open_lock_nofollow(dir_fd, key + ".qblocks.lock") as old_lock:
                fcntl.flock(old_lock, fcntl.LOCK_SH)
                _verify_sources(contract)
                with _open_qblocks(cache_dir, dir_fd, key, request, identity, ref, fai_cache=fai_cache) as candidate:
                    if candidate is None:
                        continue
                    proof, handles = candidate
                    yield handles
                if not has_ref:
                    # Publish only after block authentication and both inode post-checks.
                    if "working_fasta" in request:
                        _verify_sources([request["working_fasta"]], label="Working ONT FASTA changed")
                    _verify_sources(contract)
                    with _open_staging_dir(dir_fd, cache_dir, identity) as (_, staging_fd):
                        _atomic_json_via_staging(staging_fd, dir_fd, ref_name, proof)
                return
        _build_qblocks_sidecar(
            contract, request["source_stats"], cache_dir, dir_fd, identity,
            identity + ".qblocks.bin", identity + ".qblocks.sqlite", receipt,
            working_fasta_spec=request.get("working_fasta"), threads=threads,
        )
        with _open_qblocks(cache_dir, dir_fd, identity, request, identity, None) as (_, handles):
            yield handles


def _qblocks_lookup(selected_ids, contract, directory, *, working_fasta=None, threads=None):
    """O(K) random-access lookup from chunked-zlib quality sidecar, with streaming fallback for subset misses."""
    if not contract:
        raise ValueError("ONT-only assembly requires original FASTQ with genuine qualities; "
                         "ONT FASTA alone is not supported. Supply --ont reads.fastq[.gz].")
    with _open_cache_dir(directory) as (cache_dir, dir_fd):
        contract, source_stats = _cache_sources(contract)
        working_fasta_spec = None
        if working_fasta:
            wf_path = Path(working_fasta).resolve()
            if wf_path.is_file():
                working_fasta_spec = {
                    "path": str(wf_path),
                    "sha256": content_hash(wf_path),
                    "stat": _path_stat(wf_path),
                }

        fp_payload = {"schema": 5, "mode": "qblocks", "sources": contract, "source_stats": source_stats}
        if working_fasta_spec is not None:
            fp_payload["working_fasta"] = working_fasta_spec
        with _locked_qblocks(cache_dir, dir_fd, fp_payload, threads) as (connection, bin_stream, bin_path):
            blocks = {}
            block_hashes = {}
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

            resolved = {}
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
            fetched = _stream_missing_reads(contract, missing, threads=threads)
            for rid in missing:
                if rid not in fetched:
                    raise ValueError("Selected ONT read missing from original FASTQ: " + rid)
            resolved.update(fetched)
        else:
            raise ValueError("Selected ONT read missing from original FASTQ: " + missing[0])
    return resolved


def _stream_missing_reads(contract, missing_ids, *, threads=None):
    """Stream large FASTQ sources once and extract requested read IDs with strict canonical & uniqueness checks."""
    found = {}
    requested = set(missing_ids)
    wanted_plain_bytes = {rid.encode("utf-8"): rid for rid in requested}

    # Pre-parse strict canonical positive-integer (input_index, record_index) targets for prefixed sources.
    prefixed_targets = {}
    for input_index, source in enumerate(contract, 1):
        prefix = source.get("id_prefix")
        if prefix is not None:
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

        with _open_fastq_binary(path, threads=threads) as (stream, early_stop):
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

        _verify_sources([source], label="Original ONT FASTQ changed while indexing")

    if scanned_all and total_records_seen == 0:
        raise ValueError("Original ONT FASTQ is empty")

    return found


def _streaming_quality_lookup(selected_ids, contract, directory, *, threads=None):
    """Return {read_id: (seq, qual)} using an incremental tiny SQLite cache."""
    if not contract:
        raise ValueError("ONT-only assembly requires original FASTQ with genuine qualities; "
                         "ONT FASTA alone is not supported. Supply --ont reads.fastq[.gz].")
    with _open_cache_dir(directory) as (cache_dir, dir_fd):
        contract, source_stats = _cache_sources(contract)
        identity = fingerprint({"schema": 3, "mode": "streaming", "sources": contract, "source_stats": source_stats})
        db_name = identity + ".sqlite"
        receipt_name = identity + ".json"
        lock_name = identity + ".lock"
        database = cache_dir / db_name
        resolved = {}
        with _open_lock_nofollow(dir_fd, lock_name) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _verify_sources(contract)
            has_existing = _exists_regular_nofollow(dir_fd, receipt_name)
            if has_existing:
                saved = _portable_metadata(_read_json_nofollow(dir_fd, receipt_name))
                if (
                    saved.get("schema") != 3
                    or saved.get("mode") != "streaming"
                    or saved.get("sources") != contract
                    or saved.get("source_stats") != source_stats
                    or not _is_stat_identity(saved.get("db_stat"))
                    or not _is_hex64(saved.get("db_sha256"))
                    or saved.get("sha256") != saved.get("db_sha256")
                    or not _exists_regular_nofollow(dir_fd, db_name)
                ):
                    raise ValueError("ONT quality cache changed: " + str(database))
                with _connect_sqlite_ro_pinned(
                    dir_fd,
                    cache_dir,
                    db_name,
                    expected_stat=saved["db_stat"],
                    expected_sha256=saved["db_sha256"],
                ) as connection:
                    for rid in selected_ids:
                        row = connection.execute("SELECT record FROM reads WHERE id=?", (rid,)).fetchone()
                        if row is not None:
                            seq, qual = zlib.decompress(row[0]).decode("ascii").split("\n")
                            resolved[rid] = (seq, qual)
            else:
                _unlink_uncommitted_nofollow(dir_fd, db_name)
            missing = [rid for rid in selected_ids if rid not in resolved]
            if missing:
                fetched = _stream_missing_reads(contract, missing, threads=threads)
                for rid in missing:
                    if rid not in fetched:
                        raise ValueError("Selected ONT read missing from original FASTQ: " + rid)
                resolved.update(fetched)
                with _open_staging_dir(dir_fd, cache_dir, identity) as (staging, staging_fd):
                    tmp_name = "streaming.sqlite"
                    temporary = staging / tmp_name
                    _precreate_file_0600(staging_fd, tmp_name)
                    if has_existing:
                        with _open_regular_ro_pinned(dir_fd, db_name) as src_stream:
                            dst_fd = os.open(tmp_name, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, dir_fd=staging_fd)
                            with os.fdopen(dst_fd, "wb") as dst_stream:
                                shutil.copyfileobj(src_stream, dst_stream)
                    connection = sqlite3.connect(temporary)
                    try:
                        connection.execute("PRAGMA journal_mode = OFF")
                        connection.execute("PRAGMA synchronous = OFF")
                        connection.execute("CREATE TABLE IF NOT EXISTS reads (id TEXT PRIMARY KEY, record BLOB NOT NULL)")
                        for rid, (seq, qual) in fetched.items():
                            payload = zlib.compress((seq + "\n" + qual).encode("ascii"))
                            connection.execute("INSERT OR REPLACE INTO reads VALUES (?, ?)", (rid, payload))
                        connection.commit()
                    finally:
                        connection.close()
                    db_sha256 = _finalize_staged_file_0600(staging_fd, tmp_name)
                    os.replace(tmp_name, db_name, src_dir_fd=staging_fd, dst_dir_fd=dir_fd)
                    db_stat = _fstat_regular_nofollow(dir_fd, db_name)
                    _atomic_json_via_staging(
                        staging_fd,
                        dir_fd,
                        receipt_name,
                        {
                            "schema": 3,
                            "sources": contract,
                            "source_stats": source_stats,
                            "mode": "streaming",
                            "sha256": db_sha256,
                            "db_sha256": db_sha256,
                            "db_stat": db_stat,
                        },
                    )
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


def restore_fastq(selected_fasta, contract, output_fastq, cache_directory, *, working_fasta=None, threads=None):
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
    selected_ids = [rid for rid, _ in selected_records]

    if use_indexed:
        all_uncompressed = all(not _is_compressed_path(source["path"]) for source in contract)
        if all_uncompressed:
            resolved = _offset_index_lookup(selected_ids, contract, cache_directory)
        else:
            resolved = _qblocks_lookup(
                selected_ids, contract, cache_directory, working_fasta=working_fasta, threads=threads
            )
    else:
        resolved = _full_index_lookup(selected_ids, contract, cache_directory)

    fd, temporary = tempfile.mkstemp(prefix=".ont-selected-", dir=output.parent)
    try:
        os.fchmod(fd, 0o600)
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


def prepare_ont_fastq(selected_fasta, base, output_fastq, *, threads=None):
    contract = getattr(base, "ont_quality_sources", None)
    if contract is None:
        contract = source_contract(original_ont(base))
    cache = resolve_quality_cache_dir(base)
    if threads is None:
        threads = getattr(base, "thread", None)
    return restore_fastq(selected_fasta, contract, output_fastq, cache, working_fasta=working_ont(base), threads=threads)
