"""Checked legacy-tool execution for the extension-family adapters only."""
import errno
import os
import gzip
import hashlib
import json
import re
import stat
import time
import tempfile
import shutil
import fcntl
import uuid
from dataclasses import dataclass
from contextlib import contextmanager
from contextvars import ContextVar
from types import MappingProxyType
from contextlib import ExitStack
from functools import lru_cache
from pathlib import Path
import shlex
import subprocess
import sys


_FADVISE_MIN_BYTES = 16 * 1024 * 1024
_FADVISE_WINDOW_BYTES = 64 * 1024 * 1024
_STREAM_CHUNK_BYTES = 4 * 1024 * 1024


def drop_file_cache(path, *, min_bytes=_FADVISE_MIN_BYTES):
    """Hint the OS to evict clean page-cache pages for large sequential scans."""
    fadvise = getattr(os, "posix_fadvise", None)
    dontneed = getattr(os, "POSIX_FADV_DONTNEED", None)
    if fadvise is None or dontneed is None or not path:
        return
    try:
        st = os.stat(path)
        if st.st_size < min_bytes:
            return
        fd = os.open(path, os.O_RDONLY)
        try:
            fadvise(fd, 0, 0, dontneed)
        finally:
            os.close(fd)
    except OSError:
        pass


def _stream_file_nocache(path, *, start=0, end=None, chunk_bytes=_STREAM_CHUNK_BYTES, evict_bytes=_FADVISE_WINDOW_BYTES):
    """Stream a file to stdout while rolling-evicting clean read cache."""
    if str(path).endswith('.gz'):
        if start or end is not None:
            raise ValueError('Cannot slice gzip streams')
        if os.path.getsize(path) == 0:
            raise EOFError('Empty file is not a gzip stream')
        with gzip.open(path, 'rb') as source:
            for block in iter(lambda: source.read(chunk_bytes), b''):
                sys.stdout.buffer.write(block)
        return 0
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as exc:
        sys.stderr.write(f"stream-part: {path}: {exc}\n")
        return 2
    out_fd = sys.stdout.fileno()
    fadvise = getattr(os, "posix_fadvise", None)
    dontneed = getattr(os, "POSIX_FADV_DONTNEED", None)
    sequential = getattr(os, "POSIX_FADV_SEQUENTIAL", None)
    try:
        st = os.fstat(fd)
        file_size = st.st_size
        if (start < 0 or (stat.S_ISREG(st.st_mode) and start > file_size)
                or (end is not None and not start <= end <= file_size)):
            raise ValueError('Invalid stream range or truncated shard')
        if start:
            os.lseek(fd, start, os.SEEK_SET)
        use_fadvise = fadvise is not None and dontneed is not None and file_size >= _FADVISE_MIN_BYTES
        if use_fadvise and sequential is not None:
            try:
                fadvise(fd, start, 0 if end is None else end - start, sequential)
            except OSError:
                pass
        # Linux sendfile to a pipe can make short transfers. Use the fd's
        # current position so a filesystem fallback resumes at the same byte.
        send = getattr(os, 'sendfile', None) if sys.platform.startswith('linux') and stat.S_ISREG(st.st_mode) else None
        offset = evicted_to = start
        while end is None or offset < end:
            size = chunk_bytes if end is None else min(chunk_bytes, end - offset)
            if send:
                try:
                    count = send(out_fd, fd, None, size)
                except OSError as exc:
                    if exc.errno not in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP, errno.EXDEV, errno.EPERM):
                        raise
                    send = None
                    continue
            else:
                view = memoryview(os.read(fd, size))
                count = len(view)
                while view:
                    view = view[os.write(out_fd, view):]
            if not count:
                if end is not None:
                    raise EOFError('Truncated rough-scan slice')
                break
            offset += count
            if use_fadvise and offset - evicted_to >= evict_bytes:
                try:
                    fadvise(fd, evicted_to, offset - evicted_to, dontneed)
                except OSError:
                    pass
                evicted_to = offset
        if use_fadvise and offset > evicted_to:
            try:
                fadvise(fd, evicted_to, offset - evicted_to, dontneed)
            except OSError:
                pass
    except BrokenPipeError:
        return 0
    finally:
        os.close(fd)
    return 0


# Versioned scientific reader: v1 (6443902b) treated compressed bytes as
# text. v2 inflates .gz and checks the trailer, including in unbatched mode.
# Reduction v2 follows the input manifest, not filesystem creation order.
SCAN_POLICY = 'gzip-stream-v2/manifest-reduction-v2'


_SLICE_BYTES = 512 << 20


def rough_ranges(path, patterns, readers):
    """Find safe cuts by short forward probes, never copying input records.

    A header matching a literal would pull the preceding line into rg -B1.
    Skip such cuts, including pathological long records/headers. No ranges
    means use the original whole-file reader.
    """
    if (readers <= 1 or os.environ.get('RIPGREP_CONFIG_PATH') or
            Path(path).suffix.lower() not in ('.fa', '.fasta', '.fna')):
        return []
    st = os.stat(path)
    if not stat.S_ISREG(st.st_mode) or st.st_size <= _SLICE_BYTES:
        return []
    words = Path(patterns).read_bytes().splitlines()
    if not words or not all(words):
        return []
    cuts = [0]
    with open(path, 'rb') as src:
        if src.read(1) != b'>':
            return []
        for pos in range(_SLICE_BYTES, st.st_size, _SLICE_BYTES):
            if pos <= cuts[-1]:
                continue
            src.seek(pos - 1)
            block = src.read(1 << 20)
            marker = block.find(b'\n>')
            if marker == -1:
                continue
            stop = block.find(b'\n', marker + 1)
            if stop == -1:
                continue
            header = block[marker + 1:stop]
            if not any(word in header for word in words):
                cuts.append(pos + marker)
    if len(cuts) == 1:
        return []
    return list(zip(cuts, cuts[1:] + [st.st_size]))


def _stream_part_command(ranged=False):
    py = shlex.quote(sys.executable)
    helper = shlex.quote(str(Path(__file__).resolve()))
    bounds = ' "$START" "$END"' if ranged else ''
    return f'{py} {helper} stream-part "$PART_FILE"{bounds}'


def run_parallel(stage, script, manifest, threads, *, private=None, script_args=(), validate_inputs=None):
    from ResourceLeaseClient import BrokerClient, request, round_threads
    client = BrokerClient.from_env()
    threads = round_threads(threads)
    def argv(cpu):
        if validate_inputs is not None:
            validate_inputs(manifest)  # For managed jobs the argv binder runs after admission.
        print(f"[grant] {stage}: parallel -j {cpu} manifest={manifest}", flush=True)
        return ['parallel', '--will-cite', '-j', str(cpu), 'bash', str(script),
                *([str(private)] if private else []), *script_args, '::::', str(manifest)]
    if client is None:
        subprocess.run(argv(threads), check=True)
    else:
        with open(manifest) as paths:
            readers = min(threads, sum(1 for _ in paths))
        # One streaming Python/rg/awk pipeline per admitted shard, not one
        # genome-sized allocation. No scheduler or memory-per-core assumption.
        peak = (64 + 128 * readers) << 20
        code, _ = client.run_supervised(argv, req_dict=request(stage, manifest, threads, peak))
        if code:
            raise subprocess.CalledProcessError(code, stage)


def mapper_command(command, strict=False):
    # Production mapper callers enter here explicitly. Never fall through on
    # an invalid or unsupported native flag, even in local execution.
    from ResourceLeaseClient import BrokerClient, cli_threads, round_threads, request
    match = re.match(r'^\s*(?:[^\s]*/)?minimap2\s+-t\s+(\S+)\s+', command)
    if not match:
        raise ValueError('Unsupported mapper command or missing thread count')
    threads = round_threads(cli_threads(match[1]))
    def bound(cpu):
        return command[:match.start(1)] + str(cpu) + command[match.end(1):]
    client = BrokerClient.from_env()
    if client:
        reference = shlex.split(command.split(' | ', 1)[0])[-2]
        peak = (2 << 30) + 8 * os.stat(reference).st_size
        code, _ = client.run_supervised(lambda cpu: ['bash', '-o', 'pipefail', '-c', bound(cpu)],
            req_dict=request('minimap2', command.split('>')[-1].strip(), threads, peak))
        if code and strict:
            raise subprocess.CalledProcessError(code, command)
        return code
    return _shell(bound(threads), strict)


def shell_command(command, strict=False):
    # Compatibility entry point for legacy callers.
    if re.match(r'^\s*(?:[^\s]*/)?minimap2(?:\s|$)', command):
        return mapper_command(command, strict)
    return _shell(command, strict)


def _shell(command, strict):
    if strict:
        # A successful samtools/redirect must not hide failed minimap2 upstream.
        return subprocess.run(["bash", "-o", "pipefail", "-c", command], check=True).returncode
    return os.system(command)


def rg_extract_script(destination, top1_destination=None, *, strict=True, ranged=False):
    """Stream-filter FASTA records via rg (--no-mmap -j 1) in O(1) RAM.

    rg status 1 means no matches, status >=2 is a real failure.
    When top1_destination is provided, the single longest matching record is
    extracted in the same awk pass without seqkit sort or intermediate copies.
    """
    stream_cmd = _stream_part_command(ranged)
    rg_pipe = (
        f'{stream_cmd} | '
        '(rc=0; rg --no-mmap -j 1 -f "$KMER_FILE" -F -B 1 -N -I - || rc=$?; '
        '[ "$rc" -eq 0 ] || [ "$rc" -eq 1 ] || exit "$rc")'
    )
    if top1_destination:
        awk_cmd = (
            f'awk -v top1="{top1_destination}" \''
            '$0 == "--" { next } '
            '{ print } '
            '/^>/ { if (hdr != "" && curlen > bestlen) { bestlen = curlen; besthdr = hdr; bestseq = seq } '
            'hdr = $0; seq = ""; curlen = 0; next } '
            '{ line = $0; sub(/[ \\t\\r]+$/, "", line); seq = seq line; curlen += length(line) } '
            'END { if (hdr != "" && curlen > bestlen) { bestlen = curlen; besthdr = hdr; bestseq = seq } '
            'if (besthdr != "") { print besthdr > top1; print bestseq > top1; close(top1) } }\''
        )
        prefix = f'rm -f "{top1_destination}"\n'
    else:
        awk_cmd = "awk '$0 != \"--\"'"
        prefix = ""
    if strict:
        return f'set -o pipefail\n{prefix}{rg_pipe} | {awk_cmd} > "{destination}"\n'
    return f'{prefix}({rg_pipe} | {awk_cmd} > "{destination}") 2>/dev/null || touch "{destination}"\n'


def rg_count_script(destination, *, strict=True):
    """Stream-count k-mer matches via rg (--no-mmap -j 1) + awk without sort."""
    stream_cmd = _stream_part_command()
    rg_pipe = (
        f'{stream_cmd} | '
        '(rc=0; rg --no-mmap -j 1 -o -F -I -f "$QUERY_FILE" - || rc=$?; '
        '[ "$rc" -eq 0 ] || [ "$rc" -eq 1 ] || exit "$rc")'
    )
    awk_cmd = "awk '{c[$0]++} END {for (k in c) print k, c[k]}'"
    if strict:
        return f'set -o pipefail\n{rg_pipe} | {awk_cmd} > "{destination}"\n'
    return f'({rg_pipe} | {awk_cmd} > "{destination}") 2>/dev/null || touch "{destination}"\n'


_STAT_FINGERPRINT_MIN_BYTES = 1024 * 1024  # 1 MiB


def stat_fingerprint(path):
    """Fast (< 0.1 ms) 64-hex stat fingerprint based on (st_size, st_mtime_ns)."""
    st = os.stat(path)
    return hashlib.sha256(f"stat-v1:{st.st_size}:{st.st_mtime_ns}".encode()).hexdigest()


def file_stat_identity_from_stat(st):
    """Build full POSIX stat identity dict from an os.stat_result."""
    return {
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "ctime_ns": st.st_ctime_ns,
        "dev": st.st_dev,
        "ino": st.st_ino,
    }


def file_stat_identity(path):
    """Return full POSIX stat identity (size, mtime_ns, ctime_ns, dev, ino) to detect same-size/mtime replacements."""
    return file_stat_identity_from_stat(os.stat(path))


def full_stat_fingerprint(path):
    """Fast (< 0.1 ms) 64-hex stat fingerprint binding (size, mtime_ns, ctime_ns, dev, ino)."""
    st = os.stat(path)
    return hashlib.sha256(
        f"stat-v2:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_dev}:{st.st_ino}".encode()
    ).hexdigest()


def fast_file_fingerprint(path):
    """Internal cache key: exact SHA-256 for <1 MiB files, fast (size, mtime_ns) for >=1 MiB."""
    resolved = Path(path).resolve()
    st = resolved.stat()
    if st.st_size >= _STAT_FINGERPRINT_MIN_BYTES:
        return hashlib.sha256(f"stat-v1:{st.st_size}:{st.st_mtime_ns}".encode()).hexdigest()
    return _read_hash(str(resolved))


def read_digest(path):
    """Exact byte SHA-256 for <1 MiB files or CGAT_STRICT_VERIFY=1; O(1) stat token for >=1 MiB."""
    if os.environ.get("CGAT_STRICT_VERIFY") == "1":
        return content_hash(path)
    return fast_file_fingerprint(path)


# Fork workers inherit this table. Only the gap launcher needs an exec handoff.
_RUN_HASHES = ContextVar("degap_run_hashes", default=None)
_HASH_FD_ENV = "_DEGAP_RUN_HASH_FD"


def strict_hashing():
    return os.environ.get("DEGAP_STRICT_HASH") == "1" or os.environ.get("CGAT_STRICT_VERIFY") == "1"


def _stamp(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


@contextmanager
def run_hashes(paths):
    """Hash each canonical regular file once, never persisting a reusable receipt."""
    table = {}
    if not strict_hashing():
        for path in paths:
            resolved = Path(path).resolve()
            key = str(resolved)
            if key in table or not resolved.is_file():
                continue
            before = _stamp(resolved.stat())
            digest = content_hash(resolved)
            if before != _stamp(resolved.stat()) or Path(path).resolve() != resolved:
                raise ValueError("Input changed during snapshot: " + key)
            table[key] = (before, digest)
    table = MappingProxyType(table)
    token = _RUN_HASHES.set(table)
    try:
        yield table
    finally:
        _RUN_HASHES.reset(token)


@contextmanager
def gap_hash_manifest(table):
    """Private, unlinked manifest: pass its descriptor only to this batch's bash children."""
    if not table:
        yield None
        return
    data = json.dumps(dict(table), separators=(",", ":")).encode()
    with tempfile.TemporaryDirectory(prefix="degap-hashes-") as directory:
        path = Path(directory) / "inputs.json"
        path.write_bytes(data)
        path.chmod(0o400)
        with path.open("rb") as stream:
            # No writable descriptors or pathname survive into any worker.
            path.unlink()
            yield stream.fileno(), hashlib.sha256(data).hexdigest()


def gap_hash_env(env, manifest):
    env.pop(_HASH_FD_ENV, None)
    if manifest is None:
        return ()
    fd, checksum = manifest
    env[_HASH_FD_ENV] = f"{fd}:{checksum}"
    return (fd,)


def load_gap_hashes():
    """Consume once at DEGAP worker startup. Missing/invalid proof is a cache miss."""
    binding = os.environ.pop(_HASH_FD_ENV, None)
    if not binding or strict_hashing():
        return
    try:
        number, checksum = binding.split(":", 1)
        fd = int(number)
        st = os.fstat(fd)
        if (fd < 3 or not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDONLY
                or st.st_size > 64 << 20):
            return
        # Forked jobs share the file description; never advance a shared offset.
        data = os.pread(fd, st.st_size, 0)
        if len(data) != st.st_size or hashlib.sha256(data).hexdigest() != checksum:
            return
        os.close(fd)
        table = {}
        for path, (stamp, digest) in json.loads(data).items():
            if (len(stamp) != 5 or not all(type(x) is int for x in stamp)
                    or not re.fullmatch("[0-9a-f]{64}", digest)):
                return
            table[path] = (tuple(stamp), digest)
        _RUN_HASHES.set(MappingProxyType(table))
    except (OSError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        return


@lru_cache(maxsize=256)
def _memoized_sha256(path, size, mtime_ns, dev, ino, ctime_ns):
    return _read_hash(path)


def content_hash(path):
    """True byte SHA-256, with identity-fenced run and process caches."""
    resolved = Path(path).resolve()
    st = resolved.stat()
    if os.environ.get("DEGAP_STRICT_HASH") == "1":
        return _read_hash(str(resolved))
    table = _RUN_HASHES.get()
    if table and not strict_hashing():
        entry = table.get(str(resolved))
        if entry is not None:
            if entry[0] == _stamp(st):
                return entry[1]
            return _read_hash(str(resolved))
    if st.st_size >= _STAT_FINGERPRINT_MIN_BYTES:
        return _memoized_sha256(str(resolved), st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino, st.st_ctime_ns)
    return _read_hash(str(resolved))


def _read_hash(path):
    import hashlib
    digest = hashlib.sha256()
    fadvise = getattr(os, "posix_fadvise", None)
    dontneed = getattr(os, "POSIX_FADV_DONTNEED", None)
    sequential = getattr(os, "POSIX_FADV_SEQUENTIAL", None)
    with open(path, "rb") as stream:
        fd = stream.fileno()
        before = os.fstat(fd)
        file_size = before.st_size
        use_fadvise = fadvise is not None and dontneed is not None and file_size >= _FADVISE_MIN_BYTES
        if use_fadvise and sequential is not None:
            try:
                fadvise(fd, 0, 0, sequential)
            except OSError:
                pass
        offset = 0
        evicted_to = 0
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
            offset += len(block)
            if use_fadvise and offset - evicted_to >= _FADVISE_WINDOW_BYTES:
                try:
                    fadvise(fd, evicted_to, offset - evicted_to, dontneed)
                except OSError:
                    pass
                evicted_to = offset
        if use_fadvise and offset > evicted_to:
            try:
                fadvise(fd, evicted_to, offset - evicted_to, dontneed)
            except OSError:
                pass
        if _stamp(before) != _stamp(os.fstat(fd)) or _stamp(before) != _stamp(os.stat(path)):
            raise ValueError("File changed while hashing: " + str(path))
    return digest.hexdigest()


def mapped_mapper_bam(command, bam_path, inputs, *, producer=None):
    return mapped_bam(command, bam_path, inputs, mapper=True, producer=producer)


def _mapped_input_stamp(path):
    """Content-bind small regenerated inputs (<1 MiB); stat-bind large read pools (>=1 MiB)."""
    st = os.stat(path)
    if st.st_size < _STAT_FINGERPRINT_MIN_BYTES:
        return [str(path), "sha256", content_hash(path)]
    return [str(path), "stat", st.st_size, st.st_mtime_ns]


def _mapped_bam_stamp(bam):
    """Content-bind small BAMs (<1 MiB); stat-bind large BAMs (>=1 MiB)."""
    st = bam.stat()
    if st.st_size < _STAT_FINGERPRINT_MIN_BYTES:
        return ["sha256", content_hash(bam)]
    return ["stat", st.st_size, st.st_mtime_ns]


def _reject_unsafe_bam_shell_syntax(command):
    """Allow only a single pipeline (|) and output redirection (> / 1>); reject compound chains & subshells."""
    quote = None
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if quote == '"':
            if ch == '"':
                quote = None
            elif ch == "`" or (ch == "$" and i + 1 < n and command[i + 1] == "("):
                raise ValueError("Unsupported shell substitution in mapping command")
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch in (";", "\n", "\r", "`", "(", ")"):
            raise ValueError("Unsupported compound or subshell syntax in mapping command")
        if ch == "$" and i + 1 < n and command[i + 1] == "(":
            raise ValueError("Unsupported command substitution in mapping command")
        if ch == "&":
            raise ValueError("Unsupported compound/background operator in mapping command")
        if ch == "|" and i + 1 < n and command[i + 1] == "|":
            raise ValueError("Unsupported compound || operator in mapping command")
        if ch == ">" and i + 1 < n and command[i + 1] in (">", "("):
            raise ValueError("Unsupported append or process substitution in mapping command")
        if ch == "<" and i + 1 < n and command[i + 1] == "(":
            raise ValueError("Unsupported process substitution in mapping command")
        i += 1
    if quote is not None:
        raise ValueError("Unterminated quote in mapping command")


def _count_bam_token_refs(command, bam):
    """Count parsed shell token / redirection target references that resolve to bam."""
    bam_str = str(bam)
    bam_norm = os.path.normpath(bam_str)
    bam_resolved = str(bam.resolve(strict=False))
    try:
        tokens = shlex.split(command)
    except ValueError as exc:
        raise ValueError(f"Invalid mapping command quoting: {exc}") from exc
    refs = 0
    for tok in tokens:
        candidate = tok
        if candidate.startswith("--output="):
            candidate = candidate.split("=", 1)[1]
        elif candidate.startswith("1>"):
            candidate = candidate[2:]
        elif candidate.startswith(">"):
            candidate = candidate[1:]
        if not candidate:
            continue
        if (
            candidate == bam_str
            or os.path.normpath(candidate) == bam_norm
            or str(Path(candidate).resolve(strict=False)) == bam_resolved
        ):
            refs += 1
    return refs


def _stage_bam_command(command, bam, pending):
    """Rewrite a single mapper/samtools pipeline target (> / -o / -bo / --output) to a quoted pending path."""
    _reject_unsafe_bam_shell_syntax(command)
    if _count_bam_token_refs(command, bam) != 1:
        raise ValueError(f"Mapping command must reference target BAM exactly once for atomic staging: {bam}")
    bam_str = str(bam)
    variants = sorted({shlex.quote(bam_str), f"'{bam_str}'", f'"{bam_str}"', bam_str}, key=len, reverse=True)
    target_alt = "|".join(re.escape(v) for v in variants)
    quoted_pending = shlex.quote(str(pending))
    patterns = (
        re.compile(r'(^|[\s|])(1?>\s*)(' + target_alt + r')(?=$|[\s|])'),
        re.compile(r'(^|[\s|])(-[A-Za-z]*o\s+|--output(?:\s+|=))(' + target_alt + r')(?=$|[\s|])'),
    )
    matches = [(pat, m) for pat in patterns for m in pat.finditer(command)]
    if len(matches) != 1:
        raise ValueError(f"Mapping command cannot be atomically staged to {bam}")
    _, m = matches[0]
    staged = command[:m.start(3)] + quoted_pending + command[m.end(3):]
    if _count_bam_token_refs(staged, bam) != 0:
        raise ValueError(f"Mapping command still references final BAM after staging: {bam}")
    return staged


def mapped_bam(command, bam_path, inputs, *, mapper=False, producer=None):
    """A completed minimap2/samtools pipeline survives later reads-filter faults."""
    import pysam
    from ExtensionFamilies import atomic_json, read_json
    bam = Path(bam_path)
    bam.parent.mkdir(parents=True, exist_ok=True)
    receipt_path = Path(str(bam) + ".receipt.json")
    for name in ("minimap2", "samtools"):
        if not shutil.which(name):
            raise FileNotFoundError(f"Required mapping tool is unavailable: {name}")
    input_stats = [_mapped_input_stamp(p) for p in inputs]
    if receipt_path.exists():
        receipt = read_json(receipt_path)
        if (
            receipt.get("command") != command
            or receipt.get("input_stats") != input_stats
            or not bam.is_file()
            or receipt.get("bam_size") != bam.stat().st_size
            or receipt.get("bam_stamp") != _mapped_bam_stamp(bam)
        ):
            raise ValueError(f"Completed mapping changed: {bam}")
        try:
            with pysam.AlignmentFile(str(bam), "rb") as alignment:
                alignment.check_truncation()
        except Exception as exc:
            raise ValueError(f"Completed mapping changed: {bam}") from exc
        return 0
    pending = bam.with_name(f".{bam.name}.{uuid.uuid4().hex}.pending")
    run_cmd = None if producer is not None else _stage_bam_command(command, bam, pending)
    try:
        if producer is not None:
            producer(pending)
        else:
            (mapper_command if mapper else shell_command)(run_cmd, strict=True)
        with pysam.AlignmentFile(str(pending), "rb") as alignment:
            alignment.check_truncation()
        os.replace(pending, bam)
    finally:
        if pending.exists():
            try:
                pending.unlink()
            except OSError:
                pass
    atomic_json(receipt_path, {
        "command": command,
        "input_stats": input_stats,
        "bam_size": bam.stat().st_size,
        "bam_stamp": _mapped_bam_stamp(bam),
    })
    return 0


class RoughScanError(IOError):
    """An unreadable source is not a valid no-hit result, even in legacy mode."""


def _manifest(parts):
    rows = []
    for name in parts:
        path = Path(name).resolve(strict=True)
        st = path.stat()
        rows.append((Path(name).name, str(path), st.st_size, st.st_mtime_ns, st.st_ino))
    return rows


@dataclass(frozen=True)
class DetachedRoughReplay:
    """The original wave request, not a new snapshot taken after admission."""
    manifest: tuple
    patterns: Path
    pattern_bytes: bytes

    def validate(self, parts_file):
        # Validate the ordered path list GNU parallel actually consumes.
        try:
            with open(parts_file) as paths, self.patterns.open('rb') as words:
                manifest = tuple(_manifest(line.rstrip('\n') for line in paths))
                data = words.read(len(self.pattern_bytes) + 1)
        except (OSError, ValueError, RuntimeError) as exc:
            raise RoughScanError('Detached rough scan input unavailable') from exc
        if manifest != self.manifest or data != self.pattern_bytes:
            raise RoughScanError('Detached rough scan input changed')


class _RoughRouter:
    """Aho-Corasick over literal, case-sensitive DNA bytes; output bits are requests.

    Failure transitions include suffix outputs (including overlapping words).
    No Python regex alternation / per-request search on chromosome-sized pools.
    """
    alphabet = b'ACGTNacgtn'
    width = len(alphabet) + 1  # every other byte resets to root
    symbols = bytes.maketrans(alphabet, bytes(range(len(alphabet))))

    def __init__(self, words):
        from array import array
        from collections import deque
        width = self.width
        empty = array('I', [0]) * width
        edges = array('I', empty)
        hits = [0]
        for owner, patterns in enumerate(words):
            for pattern in patterns:
                state = 0
                for symbol in pattern.translate(self.symbols):
                    edge = state * width + symbol
                    if not edges[edge]:
                        edges[edge] = len(hits)
                        edges.extend(empty)
                        hits.append(0)
                    state = edges[edge]
                hits[state] |= 1 << owner
        fail = array('I', [0]) * len(hits)
        queue = deque(state for state in edges[:width] if state)
        while queue:
            state = queue.popleft()
            for symbol in range(width - 1):
                edge = state * width + symbol
                child = edges[edge]
                back = edges[fail[state] * width + symbol]
                if child:
                    fail[child] = back
                    hits[child] |= hits[back]
                    queue.append(child)
                else:
                    edges[edge] = back
        self.edges, self.hits = edges, hits
        self.encode = bytes(self.alphabet.index(c) if c in self.alphabet else width-1 for c in range(256))
        self.all = (1 << len(words)) - 1

    def owners(self, text):
        state = result = 0
        edges, hits, width = self.edges, self.hits, self.width
        for symbol in text.translate(self.encode):
            state = edges[state * width + symbol]
            result |= hits[state]
            if result == self.all:
                break
        return result


def _rough_wave(manifest, requests, scratch=None, progress=None):
    """Only route canonical records. rg still decides rough hits and longest ties."""
    if (len(requests) > MAX_MEMBERS or
            sum(row[2] for row in manifest) > _batch_scan_max_bytes() or
            sum(Path(r['patterns']).stat().st_size for r in requests) > MAX_PATTERNS):
        return False
    remaining = scratch if scratch is not None else MAX_SPOOL
    words = []
    for req in requests:
        data = Path(req['patterns']).read_bytes()
        words.append(data.splitlines())
    if any(not pats or any(not re.fullmatch(b'[ACGTNacgtn]+', p) for p in pats) for pats in words):
        return False
    # Bound automaton scratch before allocation. Oversized waves use rg.
    if sum(map(len, {p for pats in words for p in pats})) > 1_000_000:
        return False
    router = _RoughRouter(words)
    runtime = os.environ.get("DEGAP_SCAN_RUNTIME")
    cancel = Path(runtime)/"cancel" if runtime else None
    next_update = 0
    for basename, path, *_ in manifest:
        with ExitStack() as stack:
            buffers = [stack.enter_context((Path(req['private']) / (basename+'.raw')).open('wb')) for req in requests]
            opener = gzip.open if basename.endswith('.gz') else open
            if opener is gzip.open and os.path.getsize(path) == 0:
                raise EOFError('Empty file is not a gzip stream')
            source = stack.enter_context(opener(path, 'rb'))
            # An unterminated/malformed line must not allocate a whole shard.
            # Oversized intact records take the original reader, never a prefix.
            for index, header in enumerate(iter(lambda: source.readline(64 << 10), b'')):
                if index % 1024 == 0:
                    if cancel and cancel.exists():
                        raise RoughScanError('Batch scan cancelled')
                    if progress is not None and time.monotonic() >= next_update:
                        now = time.monotonic()
                        _publish(progress, str(now).encode())
                        next_update = now + 30
                seq = source.readline(4 << 20)
                # Header hits have line-context semantics, potentially reaching
                # back into a previous record. Do not approximate this case.
                if (not re.fullmatch(rb'>[!-~][ -~]*\n', header) or router.owners(header) or
                        not re.fullmatch(rb'[A-Za-z]+\n', seq)):
                    return False
                owners = router.owners(seq)
                remaining -= owners.bit_count() * (len(header) + len(seq))
                if remaining < 0:
                    return False  # incomplete spools are never consumed
                while owners:
                    bit = owners & -owners
                    out = buffers[bit.bit_length()-1]
                    out.write(header)
                    out.write(seq)
                    owners ^= bit
        if not basename.endswith('.gz'):
            drop_file_cache(path)
    return True


MAX_MEMBERS = 16
MAX_PATTERNS = 1 << 20
MAX_SPOOL = 4 << 30
# Pure-Python Aho-Corasick routing in _rough_wave is ~100-300x slower than
# multi-core SIMD rg on GiB-scale read pools and pins waves to 1 CPU core.
# Keep batched routing strictly for small inputs; large pools fall straight
# through to parallel native rg.
MAX_BATCH_INPUT_BYTES = 16 << 20


def _batch_scan_max_bytes():
    raw = os.environ.get('DEGAP_BATCH_SCAN_MAX_BYTES')
    if raw is None or not raw.strip():
        return MAX_BATCH_INPUT_BYTES
    try:
        value = int(raw.strip())
    except ValueError:
        return MAX_BATCH_INPUT_BYTES
    return max(0, value)


def _publish(path, data):
    tmp = path.with_name('.' + uuid.uuid4().hex)
    tmp.write_bytes(data)
    os.replace(tmp, path)


@contextmanager
def _lock(path, timeout=1.0):
    with path.open('a') as handle:
        until = time.monotonic()+timeout
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise TimeoutError('Rough scan coordination lock unavailable')
                time.sleep(.02)
        yield


def _collect_waves(queue):
    # Called under the queue mutex. Snapshot owners, consumers and the actual
    # route writer each pin a lock (including when SIGSTOPed).
    for wave in queue.glob('wave-*'):
        try:
            with ExitStack() as locks:
                for pin in wave.glob('*.pin'):
                    locks.enter_context(_lock(pin, 0))
                pointer = queue/'open'
                if pointer.exists() and pointer.read_text() == wave.name:
                    pointer.unlink()
            # Release our own *.pin FDs before rmtree so NFS/shared filesystems
            # do not silly-rename open lock files and fail rmdir with ENOTEMPTY.
            shutil.rmtree(wave)
        except (TimeoutError, FileNotFoundError):
            continue
        except OSError as err:
            if err.errno in (errno.ENOTEMPTY, errno.EBUSY, errno.ENOENT):
                continue
            raise


def _pid_epoch(pid):
    if sys.platform.startswith('linux'):
        try:
            row = Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()
            return None if row[0] in ('Z','X','T','t') else row[19]
        except FileNotFoundError:
            return None
    result = subprocess.run(['/bin/ps','-p',str(pid),'-o','stat=','-o','lstart='],
                            capture_output=True, text=True, timeout=2)
    fields = result.stdout.split(None,1)
    return fields[1].strip() if len(fields)==2 and fields[0][0] not in 'TXZ' else None


def batched_rough_inputs(platform, parts, patterns, private, *, window=0.6):
    """Return True for verified spools, False for plain scan, or a bound detached replay."""
    root = os.environ.get('DEGAP_SCAN_RUNTIME')
    if not root or os.environ.get('RIPGREP_CONFIG_PATH') or os.environ.get('DEGAP_DISABLE_BATCH_SCAN'):
        return False
    manifest = _manifest(parts)
    if (len({row[0] for row in manifest}) != len(manifest) or
            sum(row[2] for row in manifest) > _batch_scan_max_bytes()):
        return False
    with Path(patterns).open('rb') as stream:
        data = stream.read(MAX_PATTERNS+1)
    if len(data) > MAX_PATTERNS:
        return False
    key = hashlib.sha256(json.dumps([platform, [(r[0], r[1], r[2]) for r in manifest]]).encode()).hexdigest()
    queue = Path(root)/key
    queue.mkdir(exist_ok=True)
    pointer = queue/'open'
    member = uuid.uuid4().hex
    try:
        with ExitStack() as lifetime:
            with _lock(queue/'lock'):
                _collect_waves(queue)
                wave = queue/pointer.read_text() if pointer.exists() else None
                now = time.monotonic()
                leader = wave is None or now >= json.loads((wave/'owner').read_text())['deadline']
                if leader:
                    wave = Path(tempfile.mkdtemp(prefix='wave-',dir=queue))
                    owner = dict(pid=os.getpid(), epoch=_pid_epoch(os.getpid()), deadline=now+window)
                    _publish(wave/'owner',json.dumps(owner).encode())
                    _publish(pointer,wave.name.encode())
                else:
                    owner = json.loads((wave/'owner').read_text())
                if len(list(wave.glob('*.req'))) >= MAX_MEMBERS:
                    return False
                dest = wave/member
                dest.mkdir()
                lifetime.enter_context(_lock(wave/(member+'.pin')))
                snapshot = dest/'patterns'
                _publish(snapshot,data)
                req = dict(patterns=str(snapshot),private=str(dest))
                _publish(wave/(member+'.req'),json.dumps(req).encode())
            detached = False
            if leader:
                time.sleep(max(0,owner['deadline']-time.monotonic()))
                with _lock(queue/'lock'):
                    if pointer.exists() and pointer.read_text()==wave.name:
                        pointer.unlink()
                    requests = [json.loads(p.read_text()) for p in wave.glob('*.req')]
                try:
                    routed = False
                    if len(requests)>1:
                        from ResourceLeaseClient import BrokerClient, request
                        client = BrokerClient.from_env()
                        scratch = min(MAX_SPOOL, shutil.disk_usage(wave).free//4)
                        if not any(row[0].endswith('.gz') for row in manifest):
                            scratch = min(scratch, sum(row[2] for row in manifest) * len(requests))
                        if client is None:
                            routed = _rough_wave(manifest, requests, scratch, wave/'progress')
                        else:
                            _publish(wave/'plan',json.dumps([manifest,requests,scratch]).encode())
                            reservation = dict(request('rg-route',wave.name,1), scratch_bytes=2*scratch)  # includes cross-device copies
                            code, _ = client.run_supervised([sys.executable,__file__,'route-wave',str(wave)], req_dict=reservation)
                            if code:
                                raise RoughScanError('Shared rough scan failed')
                            routed = json.loads((wave/'routed').read_text())
                    if _manifest(parts) != manifest:
                        raise RoughScanError('Input manifest changed')
                    _publish(wave/'result',json.dumps(routed).encode())
                except BaseException:
                    _publish(wave/'error',b'Rough scan failed')
                    raise
            else:
                idle_limit = 1800
                check_progress = owner['deadline'] + idle_limit
                while not (wave/'result').exists():
                    if ((Path(root)/'cancel').exists() or (wave/'error').exists() or
                            not owner['epoch'] or _pid_epoch(owner['pid']) != owner['epoch']):
                        raise RoughScanError('Rough scan leader unavailable')
                    now = time.monotonic()
                    if now >= check_progress:
                        # Queueing and scanning are not job deadlines. Follow a
                        # progressing router, or detach without using its spools.
                        progress = wave/'progress'
                        if progress.exists():
                            check_progress = float(progress.read_text()) + idle_limit
                        if now >= check_progress:
                            detached = True
                            break
                    time.sleep(.03)
            if (Path(root)/'cancel').exists() or (wave/'error').exists():
                raise RoughScanError('Rough scan cancelled or failed')
            if detached and not (wave/'result').exists():
                if _pid_epoch(owner['pid']) != owner['epoch']:
                    raise RoughScanError('Rough scan leader unavailable')
                return DetachedRoughReplay(tuple(manifest), Path(patterns), data)
            if _manifest(parts) != manifest or Path(patterns).read_bytes() != data:
                raise RoughScanError('Rough scan request changed')
            if not json.loads((wave/'result').read_text()):
                return False
            for basename, *_ in manifest:
                src = dest/(basename+'.raw')
                dst = Path(private)/src.name
                # Only its owner writes the private directory, after verified
                # completion. Cross-filesystem copies never expose a partial file.
                tmp = dst.with_name('.'+uuid.uuid4().hex)
                try:
                    try:
                        os.link(src,tmp)
                    except OSError:
                        shutil.copyfile(src,tmp)
                    os.replace(tmp,dst)
                finally:
                    tmp.unlink(missing_ok=True)
            return True
    finally:
        with _lock(queue/'lock'):
            _collect_waves(queue)


if __name__ == "__main__":
    if len(sys.argv) in (3, 5) and sys.argv[1] == "stream-part":
        bounds = dict(start=int(sys.argv[3]), end=int(sys.argv[4])) if len(sys.argv) == 5 else {}
        raise SystemExit(_stream_file_nocache(sys.argv[2], **bounds))
    if len(sys.argv) == 3 and sys.argv[1] == 'route-wave':
        wave = Path(sys.argv[2])
        with _lock(wave/'writer.pin'):
            manifest,requests,scratch = json.loads((wave/'plan').read_text())
            routed = _rough_wave(manifest, requests, scratch, wave/'progress')
            _publish(wave/'routed',json.dumps(routed).encode())
        raise SystemExit(0)
    raise SystemExit("Usage: FamilyTools.py (stream-part|route-wave) <path>")
