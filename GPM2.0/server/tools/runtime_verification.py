"""Cost policy for trusted, atomically published workspace artifacts."""
import hashlib
import os
from contextlib import contextmanager
from pathlib import Path


RUNTIME_PROTOCOL_VERSION = 1
FAST_STAT_MIN_BYTES = 1024 * 1024  # 1 MiB


class RuntimeIdentity(dict):
    """Compact installer projection, with the fingerprint of its detailed v1 receipt."""
    def __init__(self, fields, inventory_digest):
        super().__init__(fields)
        self.inventory_digest = inventory_digest


def stat_identity(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def strict_verify():
    return os.environ.get("CGAT_STRICT_VERIFY") == "1"


def fast_digest(path) -> str:
    """Exact byte SHA-256 for small files or CGAT_STRICT_VERIFY=1; stat-sealed digest for >=1 MiB."""
    p = Path(path)
    st = p.stat()
    if strict_verify() or st.st_size < FAST_STAT_MIN_BYTES:
        try:
            from run_orchestration import sha256_file
        except ModuleNotFoundError:
            from .run_orchestration import sha256_file
        return sha256_file(p)
    return hashlib.sha256(f"stat-v1:{st.st_size}:{st.st_mtime_ns}".encode()).hexdigest()


@contextmanager
def strict_audit():
    prior = os.environ.get("CGAT_STRICT_VERIFY")
    os.environ["CGAT_STRICT_VERIFY"] = "1"
    try:
        yield
    finally:
        if prior is None:
            del os.environ["CGAT_STRICT_VERIFY"]
        else:
            os.environ["CGAT_STRICT_VERIFY"] = prior


def trust_upstream():
    return not strict_verify() and os.environ.get("GPM_SKIP_UPSTREAM_CHECKS") == "1"


def output_header(path):
    """Quick framing at publication. Empty PAFs and logs can be genuine tool output."""
    magic = {".fa": (b">",), ".fasta": (b">",), ".gz": (b"\x1f\x8b",),
             ".zip": (b"PK\x03\x04",), ".sam": (b"@HD", b"@SQ")}.get(path.suffix.lower())
    if magic:
        with path.open("rb") as stream:
            if not stream.read(4).startswith(magic):
                raise ValueError(f"invalid output header: {path}")
    elif path.suffix.lower() == ".paf":
        paf_edges(path, allow_empty=True)


def paf_edges(path, *, allow_empty=False):
    """Check field count at both ends, without loading even a long CIGAR."""
    size = path.stat().st_size
    if not size:
        if allow_empty:
            return
        raise ValueError(f"empty PAF: {path}")
    with path.open("rb") as stream:
        first = stream.readline(8192)
        if first.count(b"\t") < 11:
            raise ValueError(f"invalid first PAF row: {path}")
        # Walk backwards only for a last row with an unusually long optional tag.
        end = size
        while end:
            start = max(0, end - 8192)
            stream.seek(start)
            chunk = stream.read(end - start)
            if end == size:
                chunk = chunk.rstrip(b"\r\n")
            pos = chunk.rfind(b"\n")
            if pos >= 0 or start == 0:
                stream.seek(start + pos + 1)
                if stream.readline(8192).count(b"\t") < 11:
                    raise ValueError(f"invalid last PAF row: {path}")
                return
            end = start
