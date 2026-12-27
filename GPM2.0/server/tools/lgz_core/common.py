from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Iterable

try:
    from runtime_verification import strict_verify
except ModuleNotFoundError:
    try:
        from ..runtime_verification import strict_verify
    except (ImportError, ModuleNotFoundError):
        def strict_verify() -> bool:
            return os.environ.get("CGAT_STRICT_VERIFY") == "1"

WORKFLOW = "gpm_grt_precomputed_v2"

SCHEMA_VERSION = "2"
CURRENT_PACKAGE_SCHEMA_VERSION = "4"
Q0_PACKAGE_SCHEMA_VERSIONS = {"3", "4"}


def final_q_version(schema_version: str) -> str:
    return "q3" if schema_version == CURRENT_PACKAGE_SCHEMA_VERSION else "q4"


FINAL_PATH_SCHEMA_VERSION = "1"

Q_GAP_LENGTH = 100

MIN_DONOR_LENGTH = 1_000

MIN_QV = 30.0

MIN_QC_LENGTH = 100_000

MIN_TELOMERE_BP = 500

DNA_ALPHABET = frozenset("ACGTRYSWKMBDHVN")

COMPLEMENT = str.maketrans(
    "ACGTRYSWKMBDHVN",
    "TGCAYRSWMKVHDBN",
)

Q_SEGMENT_FIELDS = [
    "q_version",
    "chr",
    "segment_id",
    "segment_kind",
    "q_start",
    "q_end",
    "dataset_name",
    "contig_name",
    "source_start",
    "source_end",
    "orientation",
    "source_card_key",
    "evidence_ids_json",
]

DONOR_MEMBER_FIELDS = [
    "donor_set_id",
    "member_id",
    "dataset_name",
    "contig_name",
    "source_start",
    "source_end",
    "orientation",
    "fasta_record_name",
    "sequence_sha256",
]

DONOR_FRAGMENT_FIELDS = [
    "donor_set_id",
    "member_id",
    "fragment_id",
    "fasta_record_name",
    "fragment_start",
    "fragment_end",
    "fragment_length",
    "sequence_sha256",
    "left_boundary",
    "right_boundary",
]

EVIDENCE_FIELDS = [
    "evidence_id",
    "stage",
    "evidence_type",
    "status",
    "q_version",
    "q_source_sha256",
    "query_artifact_relpath",
    "query_sha256",
    "donor_set_id",
    "target_artifact_relpath",
    "target_sha256",
    "source_dataset",
    "source_contig",
    "source_start",
    "source_end",
    "orientation",
    "target_chr",
    "target_start",
    "target_end",
    "tool",
    "tool_version",
    "preset",
    "parameters_json",
    "raw_artifact_relpath",
    "raw_artifact_sha256",
    "coordinate_system",
    "projection_status",
]

CHR_ASSIGNMENT_FIELDS = [
    "dataset_name",
    "seq_name",
    "seq_length_bp",
    "assigned_chr_name",
    "source_orientation",
    "orientation_source",
    "support_bp",
    "support_percent",
    "anchor_start",
]

def fail(message: str) -> None:
    raise SystemExit(f"ERROR: {message}")


def compose_orientation(left: str, right: str) -> str:
    """Compose two canonical +/- orientations."""
    return "+" if left == right else "-"


def intervals_overlap(
    left_start: int,
    left_end: int,
    right_start: int,
    right_end: int,
) -> bool:
    return left_start <= right_end and right_start <= left_end


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))

def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()

def sha256_ascii(sequence: str, chunk_size: int = 4 << 20) -> str:
    """Hash an ASCII sequence in bounded chunks to avoid large temp buffers and long GIL holds."""
    if hasattr(sequence, "iter_chunks"):
        return sha256_interval(sequence, 0, len(sequence))
    if len(sequence) <= chunk_size:
        return hashlib.sha256(sequence.encode("ascii")).hexdigest()
    digest = hashlib.sha256()
    for offset in range(0, len(sequence), chunk_size):
        digest.update(sequence[offset : offset + chunk_size].encode("ascii"))
    return digest.hexdigest()

def sequence_chunks(sequence, start, end, *, strand="+"):
    if hasattr(sequence, "iter_chunks"):
        yield from sequence.iter_chunks(start=start, end=end, strand=strand)
    elif strand == "+":
        for i in range(start, end, 1 << 20):
            yield sequence[i:min(i + (1 << 20), end)]
    else:
        for i in range(end, start, -(1 << 20)):
            yield reverse_complement(sequence[max(start, i - (1 << 20)):i])


def sha256_interval(sequence, start, end):
    digest = hashlib.sha256()
    for block in sequence_chunks(sequence, start, end):
        digest.update(block.encode("ascii"))
    return digest.hexdigest()


_N_RUN = re.compile(r"N+")


def chunk_n_runs(blocks, min_length):
    # Merge runs crossing an I/O boundary before applying the cutoff.
    offset, pending = 0, None
    for block in blocks:
        prefix = len(block) - len(block.lstrip("N"))
        if pending is not None and prefix < len(block):
            if offset + prefix - pending >= min_length:
                yield pending, offset + prefix
            pending = None
        elif pending is not None:
            offset += len(block)
            continue
        else:
            prefix = 0
        for match in _N_RUN.finditer(block, prefix):
            if match.end() == len(block):
                pending = offset + match.start()
            elif match.end() - match.start() >= min_length:
                yield offset + match.start(), offset + match.end()
        offset += len(block)
    if pending is not None and offset-pending >= min_length:
        yield pending, offset


def iter_n_runs(sequence: str, min_length: int = Q_GAP_LENGTH, chunk_size: int = 16 << 20):
    """Yield (start0, end0) for every maximal 'N' run of length >= min_length without long GIL stalls."""
    if min_length <= 0:
        raise ValueError("min_length must be positive")
    if hasattr(sequence, "iter_chunks"):
        yield from chunk_n_runs(sequence.iter_chunks(), min_length)
        return
    needle = "N" * min_length
    length = len(sequence)
    step = max(chunk_size, min_length * 2)
    pos = 0
    while pos < length:
        limit = min(length, pos + step)
        idx = sequence.find(needle, pos, limit)
        if idx < 0:
            if limit >= length:
                break
            pos = max(pos + 1, limit - (min_length - 1))
            continue
        while idx > 0 and sequence[idx - 1] == "N":
            idx -= 1
        end = idx + min_length
        while end < length and sequence[end] == "N":
            block = sequence[end : end + (1 << 20)]
            advance = len(block) - len(block.lstrip("N"))
            if not advance:
                break
            end += advance
        yield idx, end
        pos = end

def has_n_run(sequence: str, min_length: int = Q_GAP_LENGTH, chunk_size: int = 16 << 20) -> bool:
    """Return True if sequence contains any 'N' run of length >= min_length without long GIL stalls."""
    return next(iter_n_runs(sequence, min_length, chunk_size), None) is not None

_LGZ_SHA256_CACHE_LIMIT = 4096
_LGZ_SHA256_CACHE: OrderedDict[tuple, str] = OrderedDict()
_LGZ_SHA256_CACHE_LOCK = threading.RLock()
_EXEC_ID_CACHE: dict[tuple, dict[str, str]] = {}
_EXEC_ID_CACHE_LOCK = threading.RLock()


def _lgz_stat_key(path: Path) -> tuple | None:
    try:
        resolved = Path(path).resolve(strict=True)
        st = resolved.stat()
    except OSError:
        return None
    return (str(resolved), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def sha256_file(path: Path) -> str:
    p = Path(path)
    use_cache = not strict_verify()
    key = _lgz_stat_key(p) if use_cache else None
    if key is not None:
        with _LGZ_SHA256_CACHE_LOCK:
            cached = _LGZ_SHA256_CACHE.get(key)
            if cached is not None:
                _LGZ_SHA256_CACHE.move_to_end(key)
                return cached
    digest = hashlib.sha256()
    with p.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    result = digest.hexdigest()
    if key is not None and _lgz_stat_key(p) == key:
        with _LGZ_SHA256_CACHE_LOCK:
            _LGZ_SHA256_CACHE[key] = result
            _LGZ_SHA256_CACHE.move_to_end(key)
            while len(_LGZ_SHA256_CACHE) > _LGZ_SHA256_CACHE_LIMIT:
                _LGZ_SHA256_CACHE.popitem(last=False)
    return result

def stable_id(prefix: str, value: object, length: int = 24) -> str:
    return f"{prefix}-{sha256_bytes(canonical_json(value).encode('utf-8'))[:length]}"

def reverse_complement(sequence: str) -> str:
    return sequence.translate(COMPLEMENT)[::-1]

def donor_fragment_rows(
    donor_set_id: str,
    members: list[dict[str, str]],
    sequences: dict[tuple[str, str], str],
) -> list[dict[str, object]]:
    """Index D0 sequence fragments without changing the frozen donor FASTA.

    LGZ treats long N-runs as fragment boundaries.  The fragment table is an
    index only: all repair candidates still point to the original D0 member,
    source coordinates and donor-set hash.
    """
    rows: list[dict[str, object]] = []
    for member in members:
        sequence = sequences[(member["dataset_name"], member["contig_name"])]
        intervals: list[tuple[int, int]] = []
        cursor = 0
        for start0, end0 in iter_n_runs(sequence):
            if cursor < start0:
                intervals.append((cursor, start0))
            cursor = end0
        if cursor < len(sequence):
            intervals.append((cursor, len(sequence)))
        for start0, end0 in intervals:
            fragment_sha256 = sha256_interval(sequence, start0, end0)
            fragment_start = start0 + 1
            fragment_end = end0
            fragment_id = stable_id(
                "d0-fragment",
                {
                    "donor_set_id": donor_set_id,
                    "member_id": member["member_id"],
                    "start": fragment_start,
                    "end": fragment_end,
                    "sequence_sha256": fragment_sha256,
                },
                20,
            )
            rows.append(
                {
                    "donor_set_id": donor_set_id,
                    "member_id": member["member_id"],
                    "fragment_id": fragment_id,
                    "fasta_record_name": member["fasta_record_name"],
                    "fragment_start": fragment_start,
                    "fragment_end": fragment_end,
                    "fragment_length": end0 - start0,
                    "sequence_sha256": fragment_sha256,
                    "left_boundary": str(start0 == 0).lower(),
                    "right_boundary": str(end0 == len(sequence)).lower(),
                }
            )
    return rows

def read_tsv(path: Path, expected_header: list[str] | None = None) -> list[dict[str, str]]:
    return list(iter_tsv(path, expected_header))


def iter_tsv(path: Path, expected_header: list[str] | None = None):
    if not path.is_file():
        fail(f"required TSV is missing: {path}")
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        header = list(reader.fieldnames or [])
        if expected_header is not None and header != expected_header:
            fail(f"unexpected header in {path}: expected {expected_header}, got {header}")
        yield from reader

def read_key_values(path: Path) -> dict[str, str]:
    rows = read_tsv(path, ["key", "value"])
    return {row["key"]: row["value"] for row in rows}

def read_fasta(path: Path) -> list[tuple[str, str]]:
    if not path.is_file():
        fail(f"FASTA is missing: {path}")
    records: list[tuple[str, str]] = []
    seen: set[str] = set()
    name: str | None = None
    parts: list[str] = []
    with path.open(encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith(">"):
                if name is not None:
                    records.append((name, "".join(parts).upper()))
                name = line[1:].split()[0]
                if not name or name in seen:
                    fail(f"empty or duplicate FASTA ID at {path}:{line_number}: {name!r}")
                seen.add(name)
                parts = []
            else:
                if name is None:
                    fail(f"sequence appears before FASTA header at {path}:{line_number}")
                parts.append(line)
    if name is not None:
        records.append((name, "".join(parts).upper()))
    if not records:
        fail(f"FASTA has no records: {path}")
    return records

_FASTA_WRAP_LINES = re.compile(r".{1,80}", re.DOTALL)
_FASTA_BLOCK_BASES = 80 * 1024  # A bounded block of whole lines, not a whole contig.


def write_wrapped_sequence(handle, sequence: str, start: int, end: int, *, uppercase=False):
    """Write an interval with 80-character lines, without copying the whole source interval."""
    for i in range(start, end, _FASTA_BLOCK_BASES):
        j = min(i + _FASTA_BLOCK_BASES, end)
        if not isinstance(sequence, str):
            block = sequence[i:j]
            lines = _FASTA_WRAP_LINES.findall(block.upper() if uppercase else block)
        elif uppercase:
            lines = _FASTA_WRAP_LINES.findall(sequence[i:j].upper())
        else:
            lines = _FASTA_WRAP_LINES.findall(sequence, i, j)
        handle.write("\n".join(lines) + "\n")


def write_fasta_records(handle, records):
    for name, sequence in records:
        if hasattr(sequence, "write_fasta_record"):
            sequence.write_fasta_record(handle, name)
        else:
            handle.write(f">{name}\n")
            write_wrapped_sequence(handle, sequence, 0, len(sequence))


def write_fasta(path: Path, records: Iterable[tuple[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        write_fasta_records(handle, records)


def wrapped_fasta_sha256(records):
    digest = hashlib.sha256()

    class Sink:
        def write(self, text):
            digest.update(text.encode("utf-8"))
            return len(text)

    write_fasta_records(Sink(), records)
    return digest.hexdigest()


def write_fasta_and_sha256(path: Path, records: Iterable[tuple[str, str]]) -> str:
    """Write wrapped FASTA records while computing the exact SHA-256 in a single pass."""
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()

    class _HashingWriter:
        __slots__ = ("_handle", "_digest")

        def __init__(self, handle, hasher):
            self._handle = handle
            self._digest = hasher

        def write(self, text: str) -> int:
            raw = text.encode("utf-8")
            self._digest.update(raw)
            self._handle.write(raw)
            return len(text)

    with path.open("wb") as raw_handle:
        write_fasta_records(_HashingWriter(raw_handle, digest), records)
    result = digest.hexdigest()
    if not strict_verify():
        key = _lgz_stat_key(path)
        if key is not None:
            with _LGZ_SHA256_CACHE_LOCK:
                _LGZ_SHA256_CACHE[key] = result
                _LGZ_SHA256_CACHE.move_to_end(key)
                while len(_LGZ_SHA256_CACHE) > _LGZ_SHA256_CACHE_LIMIT:
                    _LGZ_SHA256_CACHE.popitem(last=False)
    return result

def write_tsv(path: Path, fields: list[str], rows: Iterable[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)

def merged_intervals(intervals: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[list[int]] = []
    for start, end in sorted(intervals):
        if not merged or start > merged[-1][1] + 1:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)
    return [(start, end) for start, end in merged]

def intervals_cover(container: list[tuple[int, int]], subject: list[tuple[int, int]]) -> bool:
    if not subject:
        return False
    index = 0
    for start, end in subject:
        while index < len(container) and container[index][1] < start:
            index += 1
        if index == len(container) or container[index][0] > start or container[index][1] < end:
            return False
    return True

def path_hashes(paths: Iterable[Path], root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): sha256_file(path)
        for path in sorted(paths, key=lambda value: value.as_posix())
    }

def executable_identity(command: str) -> dict[str, str]:
    resolved = shutil.which(command) if "/" not in command else str(Path(command).resolve())
    if not resolved or not Path(resolved).is_file() or not os.access(resolved, os.X_OK):
        fail(f"required executable is unavailable: {command}")
    resolved_path = Path(resolved).resolve()
    stat_key = None
    if not strict_verify():
        try:
            st = resolved_path.stat()
            stat_key = (command, str(resolved_path), st.st_size, st.st_mtime_ns)
        except OSError:
            stat_key = None
    if stat_key is not None:
        with _EXEC_ID_CACHE_LOCK:
            cached = _EXEC_ID_CACHE.get(stat_key)
            if cached is not None:
                return dict(cached)
    version = "unknown"
    try:
        completed = subprocess.run(
            [str(resolved_path), "--version"], check=False, capture_output=True, text=True, timeout=10
        )
        text = (completed.stdout or completed.stderr).strip()
        if completed.returncode == 0 and text:
            version = text.splitlines()[0][:200]
    except (OSError, subprocess.TimeoutExpired):
        pass
    identity = {
        "command": command,
        "resolved": str(resolved_path),
        "sha256": sha256_file(resolved_path),
        "version": version,
    }
    if stat_key is not None:
        with _EXEC_ID_CACHE_LOCK:
            _EXEC_ID_CACHE[stat_key] = identity
    return dict(identity)

def run_command(
    command: list[str],
    cwd: Path,
    log_prefix: Path,
    env_overrides: dict[str, str] | None = None,
) -> None:
    log_prefix.parent.mkdir(parents=True, exist_ok=True)
    command_text = shlex.join(command)
    if env_overrides:
        assignments = " ".join(
            f"{key}={shlex.quote(value)}" for key, value in sorted(env_overrides.items())
        )
        command_text = f"{assignments} {command_text}"
    log_prefix.with_suffix(".command.txt").write_text(
        command_text + "\n", encoding="utf-8", newline=""
    )
    stdout_path = log_prefix.with_suffix(".stdout.log")
    stderr_path = log_prefix.with_suffix(".stderr.log")
    with stdout_path.open("w", encoding="utf-8") as stdout_handle, stderr_path.open(
        "w", encoding="utf-8"
    ) as stderr_handle:
        command_env = None
        if env_overrides:
            command_env = os.environ.copy()
            command_env.update(env_overrides)
        completed = subprocess.run(
            command,
            cwd=cwd,
            check=False,
            stdout=stdout_handle,
            stderr=stderr_handle,
            text=True,
            env=command_env,
        )
    if completed.returncode != 0:
        details = [f"command failed ({completed.returncode}): {shlex.join(command)}"]
        # Preserve diagnostics in the outer log before temporary QC files disappear.
        for label, path in (("stderr", stderr_path), ("stdout", stdout_path)):
            with path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - 8192))
                tail = handle.read().decode("utf-8", errors="replace").strip()
            if tail:
                details.append(
                    f"{label} (last 20 lines):\n" + "\n".join(tail.splitlines()[-20:])
                )
        fail("\n".join(details))
