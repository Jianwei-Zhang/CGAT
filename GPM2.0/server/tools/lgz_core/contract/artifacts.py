import hashlib
from pathlib import Path

from .errors import *
from .schema import *
from .tables import *

# Reuse stable content reads in the refine worker's later baseline checks.
try:
    from run_orchestration import OrchestrationContractError, sha256_file as stable_digest
except ModuleNotFoundError:
    from ...run_orchestration import OrchestrationContractError, sha256_file as stable_digest


def sha256_bytes(value):
    return hashlib.sha256(value).hexdigest()


def sha256_file(path):
    try:
        return stable_digest(path)
    except OrchestrationContractError as exc:
        fail("INPUT_CHANGED", str(exc))

def validate_sha256(value, label):
    if not SHA256_RE.fullmatch(value or ""):
        fail("INVALID_VALUE", f"{label} must be a lowercase SHA-256")

_DNA = re.compile(r"[ACGTRYSWKMBDHVN]+")


def read_fasta(path, label, allow_empty=False):
    records = {}
    current_name = None
    chunks, lines = [], []

    def flush():
        if not lines:
            return
        sequence = "".join("".join(lines).split()).upper()
        if sequence and not _DNA.fullmatch(sequence):
            for i, line in enumerate(lines, block_start):
                bases = "".join(line.split()).upper()
                if bases and not _DNA.fullmatch(bases):
                    fail("INVALID_FASTA", f"{label}:{i} has unsupported bases")
        chunks.append(sequence)
        lines.clear()

    try:
        with path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if line.lstrip().startswith(">"):
                    flush()
                    if current_name is not None:
                        records[current_name] = "".join(chunks)
                        chunks.clear()
                    fields = line.lstrip()[1:].split(None, 1)
                    if not fields or fields[0] in records:
                        fail("INVALID_FASTA", f"{label}:{line_number} has an empty or duplicate record")
                    current_name = fields[0]
                elif current_name is None:
                    if line.strip():
                        fail("INVALID_FASTA", f"{label}:{line_number} has sequence before header")
                else:
                    if not lines:
                        block_start = line_number
                    lines.append(line)
                    if len(lines) == 1024 or len(line) >= 8192:
                        flush()
            flush()
    except UnicodeDecodeError as exc:
        fail("INVALID_FASTA", f"{label} is not UTF-8: {exc}")
    if current_name is not None:
        records[current_name] = "".join(chunks)
    if not records and allow_empty:
        return records
    if not records or any(not sequence for sequence in records.values()):
        fail("INVALID_FASTA", f"{label} has no non-empty records")
    return records

def validate_artifact(bundle_root, relpath, expected_sha, label):
    validate_sha256(expected_sha, f"{label}.sha256")
    path = bundle_path(bundle_root, relpath, label)
    actual = sha256_file(path)
    if actual != expected_sha:
        fail("CHECKSUM_MISMATCH", f"{label} expected {expected_sha}, got {actual}")
    return path
