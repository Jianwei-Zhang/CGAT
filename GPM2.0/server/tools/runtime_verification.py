"""Cost policy for trusted, atomically published workspace artifacts."""
import csv
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path


RUNTIME_PROTOCOL_VERSION = 1
FAST_STAT_MIN_BYTES = 1024 * 1024  # 1 MiB
EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class RuntimeIdentity(dict):
    """Compact installer projection, with the fingerprint of its detailed v1 receipt."""
    def __init__(self, fields, inventory_digest):
        super().__init__(fields)
        self.inventory_digest = inventory_digest


def stat_identity(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _default_sha256_file(path):
    try:
        from run_orchestration import sha256_file
    except ModuleNotFoundError:
        from .run_orchestration import sha256_file
    return sha256_file(Path(path))


def strict_verify():
    return os.environ.get("CGAT_STRICT_VERIFY") == "1"


def fast_digest(path) -> str:
    """Exact byte SHA-256 for small files or CGAT_STRICT_VERIFY=1; stat-sealed digest for >=1 MiB."""
    p = Path(path)
    st = p.stat()
    if strict_verify() or st.st_size < FAST_STAT_MIN_BYTES:
        return _default_sha256_file(p)
    return hashlib.sha256(f"stat-v1:{st.st_size}:{st.st_mtime_ns}".encode()).hexdigest()


def file_stat_stamp(path) -> list[int]:
    """Return [st_size, st_mtime_ns] for a regular file."""
    p = Path(path)
    st = p.stat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"not a regular file: {p}")
    return [st.st_size, st.st_mtime_ns]


def is_valid_stat_stamp(stamp) -> bool:
    return (
        isinstance(stamp, (list, tuple))
        and len(stamp) == 2
        and type(stamp[0]) is int
        and type(stamp[1]) is int
        and stamp[0] >= 0
    )


def stat_stamp_matches(path, stamp, *, allow_symlink: bool = True) -> bool:
    """Return True iff path is a regular file whose (size, mtime_ns) matches stamp."""
    if not is_valid_stat_stamp(stamp):
        return False
    p = Path(path)
    if not allow_symlink and p.is_symlink():
        return False
    try:
        st = p.stat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size == stamp[0] and st.st_mtime_ns == stamp[1]


def verify_sealed_file(
    path,
    expected_sha,
    *,
    stamp=None,
    strict=None,
    min_bytes: int = FAST_STAT_MIN_BYTES,
    check_header: bool = True,
    allow_symlink: bool = True,
    hasher=None,
) -> bool:
    """Verify a sealed file via exact SHA-256 (strict or <1 MiB) or (size, mtime_ns) + framing (>=1 MiB)."""
    if not isinstance(expected_sha, str) or not _SHA256_HEX_RE.fullmatch(expected_sha):
        return False
    p = Path(path)
    if not allow_symlink and p.is_symlink():
        return False
    try:
        st = p.stat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    _hash = hasher or _default_sha256_file
    is_strict = strict_verify() if strict is None else bool(strict)
    if is_strict:
        try:
            return _hash(p) == expected_sha
        except OSError:
            return False
    if stamp is not None:
        if (
            is_valid_stat_stamp(stamp)
            and st.st_size == stamp[0]
            and st.st_mtime_ns == stamp[1]
            and st.st_size >= min_bytes
        ):
            if check_header and st.st_size > 0:
                try:
                    output_header(p)
                except (OSError, ValueError):
                    return False
            return True
        # Size or mtime_ns mismatch (or <1 MiB file): escalate to exact SHA-256 verification.
        try:
            return _hash(p) == expected_sha
        except OSError:
            return False
    if st.st_size < min_bytes:
        try:
            return _hash(p) == expected_sha
        except OSError:
            return False
    if st.st_size == 0:
        return expected_sha == EMPTY_SHA256
    if check_header:
        try:
            output_header(p)
        except (OSError, ValueError):
            return False
    return True


def _resolve_workspace_path(root: Path, rel: str) -> Path:
    try:
        from workspace_layout import workspace_join
    except ModuleNotFoundError:
        from .workspace_layout import workspace_join
    p = Path(rel)
    if p.is_absolute():
        return p.resolve()
    return workspace_join(root, rel).resolve()


def stage_stamps_path(root, stage: str) -> Path:
    try:
        from workspace_layout import workspace_join
    except ModuleNotFoundError:
        from .workspace_layout import workspace_join
    return workspace_join(Path(root).resolve(), f"grt/checkpoints/{stage}.stamps.json")


def write_stage_stamps(root, stage: str, checkpoint_path, output_relpaths, *, hasher=None) -> Path:
    """Write a non-canonical (size, mtime_ns) sidecar bound to checkpoint_sha256."""
    try:
        from workspace_layout import workspace_join
    except ModuleNotFoundError:
        from .workspace_layout import workspace_join
    root_path = Path(root).resolve()
    cp_path = Path(checkpoint_path)
    _hash = hasher or _default_sha256_file
    stamps = {}
    for relpath in sorted(output_relpaths):
        stamps[str(relpath)] = file_stat_stamp(workspace_join(root_path, str(relpath)))
    payload = {
        "schema": "cgat.stage-stamps.v1",
        "stage": stage,
        "checkpoint_sha256": _hash(cp_path),
        "output_stamps": stamps,
    }
    dest = stage_stamps_path(root_path, stage)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="")
    os.replace(tmp, dest)
    return dest


def read_stage_stamps(root, stage: str, checkpoint_path=None, *, checkpoint_sha256: str | None = None, hasher=None) -> dict[str, list[int]]:
    """Load sidecar (size, mtime_ns) stamps only when cryptographically bound to the live checkpoint."""
    root_path = Path(root).resolve()
    dest = stage_stamps_path(root_path, stage)
    if not dest.is_file() or dest.is_symlink():
        return {}
    try:
        data = json.loads(dest.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict) or data.get("schema") != "cgat.stage-stamps.v1" or data.get("stage") != stage:
        return {}
    expected_cp_sha = checkpoint_sha256
    if expected_cp_sha is None and checkpoint_path is not None:
        _hash = hasher or _default_sha256_file
        try:
            expected_cp_sha = _hash(Path(checkpoint_path))
        except OSError:
            return {}
    if not expected_cp_sha or data.get("checkpoint_sha256") != expected_cp_sha:
        return {}
    raw = data.get("output_stamps")
    if not isinstance(raw, dict):
        return {}
    return {
        rel: [stamp[0], stamp[1]]
        for rel, stamp in raw.items()
        if isinstance(rel, str) and is_valid_stat_stamp(stamp)
    }


def load_stage_checkpoint_seal(root, stage: str, *, hasher=None):
    """Load and authenticate a published LGZ stage checkpoint against metadata/grt_stage_status.tsv."""
    try:
        from workspace_layout import workspace_join
    except ModuleNotFoundError:
        from .workspace_layout import workspace_join
    root = Path(root).resolve()
    status_path = workspace_join(root, "metadata/grt_stage_status.tsv")
    if not status_path.is_file():
        return None
    try:
        with status_path.open(newline="", encoding="utf-8") as handle:
            rows = [r for r in csv.DictReader(handle, delimiter="\t") if r.get("stage") == stage]
    except (OSError, UnicodeError, csv.Error):
        return None
    if len(rows) != 1:
        return None
    row = rows[0]
    expected_rel = f"grt/checkpoints/{stage}.json"
    if row.get("status") != "success" or row.get("checkpoint_relpath") != expected_rel:
        return None
    cp_path = workspace_join(root, expected_rel)
    if not cp_path.is_file():
        return None
    _hash = hasher or _default_sha256_file
    try:
        if _hash(cp_path) != row.get("checkpoint_sha256"):
            return None
        cp = json.loads(cp_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(cp, dict) or cp.get("status") != "success" or cp.get("stage", stage) != stage:
        return None

    input_hashes = {}
    payload = cp.get("fingerprint_payload")
    if isinstance(payload, dict) and isinstance(payload.get("inputs"), list):
        for entry in payload["inputs"]:
            if isinstance(entry, dict) and isinstance(entry.get("path"), str) and isinstance(entry.get("sha256"), str):
                if _SHA256_HEX_RE.fullmatch(entry["sha256"]):
                    input_hashes[_resolve_workspace_path(root, entry["path"])] = entry["sha256"]

    input_stamps = {}
    raw_in_stamps = cp.get("input_stamps")
    if isinstance(raw_in_stamps, dict):
        for rel, stamp in raw_in_stamps.items():
            if isinstance(rel, str) and is_valid_stat_stamp(stamp):
                input_stamps[_resolve_workspace_path(root, rel)] = [stamp[0], stamp[1]]

    output_hashes = {}
    raw_out_hashes = cp.get("output_hashes")
    if isinstance(raw_out_hashes, dict):
        for rel, sha in raw_out_hashes.items():
            if isinstance(rel, str) and isinstance(sha, str) and _SHA256_HEX_RE.fullmatch(sha):
                output_hashes[_resolve_workspace_path(root, rel)] = sha

    output_stamps = {}
    raw_out_stamps = cp.get("output_stamps")
    if isinstance(raw_out_stamps, dict):
        for rel, stamp in raw_out_stamps.items():
            if isinstance(rel, str) and is_valid_stat_stamp(stamp):
                output_stamps[_resolve_workspace_path(root, rel)] = [stamp[0], stamp[1]]
    sidecar_stamps = read_stage_stamps(
        root, stage, checkpoint_sha256=row.get("checkpoint_sha256"), hasher=_hash
    )
    for rel, stamp in sidecar_stamps.items():
        output_stamps.setdefault(_resolve_workspace_path(root, rel), stamp)

    return {
        "stage": stage,
        "stage_row": row,
        "checkpoint": cp,
        "input_hashes": input_hashes,
        "input_stamps": input_stamps,
        "output_hashes": output_hashes,
        "output_stamps": output_stamps,
    }


def load_donor_freeze_seal(root, *, hasher=None):
    return load_stage_checkpoint_seal(root, "donor_freeze", hasher=hasher)


def resolve_sealed_sha256(
    path,
    *,
    expected_sha=None,
    stamp=None,
    seal=None,
    strict=None,
    min_bytes: int = FAST_STAT_MIN_BYTES,
    check_header: bool = True,
    allow_symlink: bool = True,
    hasher=None,
) -> str:
    """Return sealed 64-hex SHA-256 without hashing >=1 MiB files when verified; else compute sha256_file."""
    p = Path(path)
    _hash = hasher or _default_sha256_file
    resolved = p.resolve()
    if seal is not None:
        if expected_sha is None:
            expected_sha = seal["output_hashes"].get(resolved) or seal["input_hashes"].get(resolved)
        if stamp is None:
            stamp = seal["output_stamps"].get(resolved) or seal["input_stamps"].get(resolved)
    if expected_sha is not None and verify_sealed_file(
        p,
        expected_sha,
        stamp=stamp,
        strict=strict,
        min_bytes=min_bytes,
        check_header=check_header,
        allow_symlink=allow_symlink,
        hasher=_hash,
    ):
        return expected_sha
    return _hash(p)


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
    magic = {".fa": (b">",), ".fasta": (b">",), ".gz": (b"\x1f\x8b",), ".bam": (b"\x1f\x8b",),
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
