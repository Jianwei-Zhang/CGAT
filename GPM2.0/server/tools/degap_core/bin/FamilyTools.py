"""Checked legacy-tool execution for the extension-family adapters only."""
import os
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


def _stream_file_nocache(path, *, chunk_bytes=_STREAM_CHUNK_BYTES, evict_bytes=_FADVISE_WINDOW_BYTES):
    """Stream a file to stdout while rolling-evicting clean read cache."""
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
        file_size = os.fstat(fd).st_size
        use_fadvise = fadvise is not None and dontneed is not None and file_size >= _FADVISE_MIN_BYTES
        if use_fadvise and sequential is not None:
            try:
                fadvise(fd, 0, 0, sequential)
            except OSError:
                pass
        offset = 0
        evicted_to = 0
        while True:
            data = os.read(fd, chunk_bytes)
            if not data:
                break
            view = memoryview(data)
            written = 0
            while written < len(view):
                written += os.write(out_fd, view[written:])
            offset += len(data)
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


def _stream_part_command():
    py = shlex.quote(sys.executable)
    helper = shlex.quote(str(Path(__file__).resolve()))
    return f'{py} {helper} stream-part "$PART_FILE"'


def shell_command(command, strict=False):
    if strict:
        # A successful samtools/redirect must not hide failed minimap2 upstream.
        return subprocess.run(["bash", "-o", "pipefail", "-c", command], check=True).returncode
    return os.system(command)


def rg_extract_script(destination, top1_destination=None, *, strict=True):
    """Stream-filter FASTA records via rg (--no-mmap -j 1) in O(1) RAM.

    rg status 1 means no matches, status >=2 is a real failure.
    When top1_destination is provided, the single longest matching record is
    extracted in the same awk pass without seqkit sort or intermediate copies.
    """
    stream_cmd = _stream_part_command()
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


# Repeated families share large read inputs. Hash unchanged content once per
# process, fenced by inode/size/mtime/ctime and bounded to avoid retaining paths.
def content_hash(path):
    from pathlib import Path
    path = Path(path).resolve()
    before = path.stat()
    stamp = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
    import time
    # Coarse filesystem timestamps can stay identical during a same-size rewrite.
    # Do not memoize small/recent files; immutable large read inputs still share
    # their content hash once their timestamp has settled.
    if before.st_size <= 1024 * 1024 or max(before.st_mtime, before.st_ctime) >= time.time() - 2.0:
        digest = _read_hash(str(path))
    else:
        digest = _hash_at_stamp(str(path), stamp)
    after = path.stat()
    if stamp != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
        raise ValueError(f"Input changed while hashing: {path}")
    return digest


from functools import lru_cache


@lru_cache(maxsize=256)
def _hash_at_stamp(path, stamp):
    return _read_hash(path)


def _read_hash(path):
    import hashlib
    digest = hashlib.sha256()
    fadvise = getattr(os, "posix_fadvise", None)
    dontneed = getattr(os, "POSIX_FADV_DONTNEED", None)
    sequential = getattr(os, "POSIX_FADV_SEQUENTIAL", None)
    with open(path, "rb") as stream:
        fd = stream.fileno()
        try:
            file_size = os.fstat(fd).st_size
        except OSError:
            file_size = 0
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
    return digest.hexdigest()


def mapped_bam(command, bam_path, inputs):
    """A completed minimap2/samtools pipeline survives later reads-filter faults."""
    import shutil
    from pathlib import Path
    import pysam
    from ExtensionFamilies import atomic_json, fingerprint, read_json
    bam = Path(bam_path)
    bam.parent.mkdir(parents=True, exist_ok=True)
    receipt_path = Path(str(bam) + ".receipt.json")
    tools = {}
    for name in ("minimap2", "samtools"):
        path = shutil.which(name)
        if not path:
            raise FileNotFoundError(f"Required mapping tool is unavailable: {name}")
        tools[name] = (path, content_hash(path))
    identity = fingerprint({"mapping": 1, "command": command, "tools": tools,
                            "inputs": [(str(p), content_hash(p)) for p in inputs]})
    if receipt_path.exists():
        receipt = read_json(receipt_path)
        if (receipt.get("identity") != identity or not bam.is_file() or
                receipt.get("sha256") != content_hash(bam)):
            raise ValueError(f"Completed mapping changed: {bam}")
        return 0
    shell_command(command, strict=True)
    with pysam.AlignmentFile(str(bam), "rb") as alignment:
        alignment.check_truncation()
    atomic_json(receipt_path, {"identity": identity, "sha256": content_hash(bam)})
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "stream-part":
        raise SystemExit(_stream_file_nocache(sys.argv[2]))
    raise SystemExit("Usage: FamilyTools.py stream-part <path>")
