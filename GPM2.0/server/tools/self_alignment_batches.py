#!/usr/bin/env python3
"""Run one whole-record self-alignment batch and publish a resumable merge."""

from __future__ import annotations

try:
    from project_minimap import mapping_flags
    from runtime_verification import (
        FAST_STAT_MIN_BYTES,
        fast_digest,
        file_stat_stamp,
        output_header,
        stat_stamp_matches,
        strict_verify,
        verify_sealed_file,
    )
except ModuleNotFoundError:
    from .project_minimap import mapping_flags
    from .runtime_verification import (
        FAST_STAT_MIN_BYTES,
        fast_digest,
        file_stat_stamp,
        output_header,
        stat_stamp_matches,
        strict_verify,
        verify_sealed_file,
    )

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
try:
    from minimap2_diagnostics import cigar_assertion_hint, log_tail
except ModuleNotFoundError:  # Imported through server.tools.
    from .minimap2_diagnostics import cigar_assertion_hint, log_tail
import sys
import tempfile
from pathlib import Path


INDEX_LIMIT_BASES = 8_000_000_000
INDEX_MAX_THREADS = 8
STREAM_CHUNK_BYTES = 1024 * 1024
SELF_STANDARD_MAX_SECONDARY = 10
FAST_SHARD_PRESET = "asm20"
OUTPUTS = ("raw.paf", "result.paf", "stderr.log")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def identity(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def atomic_json(path: Path, value: object) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


@contextlib.contextmanager
def exclusive_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _stat_v1_digest(path: Path) -> str | None:
    if path.is_symlink():
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size < FAST_STAT_MIN_BYTES:
        return None
    return hashlib.sha256(f"stat-v1:{st.st_size}:{st.st_mtime_ns}".encode()).hexdigest()


def _matches_legacy_stat_v1(path: Path, expected: str) -> bool:
    token = _stat_v1_digest(path)
    if token is None or token != expected:
        return False
    try:
        output_header(path)
    except (OSError, ValueError):
        return False
    return True


def _matches_digest(path: Path, expected: str, *, stamp=None) -> bool:
    if not path.is_file():
        return False
    size = path.stat().st_size
    if strict_verify() or size < FAST_STAT_MIN_BYTES:
        if sha256(path) == expected:
            return True
        if strict_verify() and size >= FAST_STAT_MIN_BYTES and _matches_legacy_stat_v1(path, expected):
            return True
        return False
    if stamp is not None:
        return stat_stamp_matches(path, stamp) and verify_sealed_file(
            path, expected, stamp=stamp, strict=False, check_header=True, hasher=sha256
        )
    if fast_digest(path) == expected:
        return _matches_legacy_stat_v1(path, expected)
    return verify_sealed_file(path, expected, strict=False, check_header=True, hasher=sha256)


def valid_outputs(directory: Path, key: str, names: tuple[str, ...]) -> bool:
    try:
        record = json.loads((directory / "complete.json").read_text(encoding="utf-8"))
        stamps = record.get("output_stamps") or {}
        return (
            record["key"] == key
            and set(record["outputs"]) == set(names)
            and all(
                _matches_digest(directory / name, record["outputs"][name], stamp=stamps.get(name))
                for name in names
            )
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False


def publish(
    directory: Path,
    key: str,
    names: tuple[str, ...],
    *,
    digests: dict[str, str] | None = None,
) -> None:
    resolved_digests = digests or {}
    atomic_json(
        directory / "complete.json",
        {
            "key": key,
            "outputs": {
                name: resolved_digests[name] if name in resolved_digests else sha256(directory / name)
                for name in names
            },
            "output_stamps": {name: file_stat_stamp(directory / name) for name in names},
        },
    )


def fasta_lengths(path: Path) -> dict[str, int]:
    lengths: dict[str, int] = {}
    current = None
    with path.open("rb") as handle:
        for line in handle:
            if line.startswith(b">"):
                current = line[1:].split()[0].decode("utf-8")
                if not current or current in lengths:
                    raise ValueError(f"duplicate or empty FASTA name: {path}")
                lengths[current] = 0
            elif current is None:
                if line.strip():
                    raise ValueError(f"sequence before FASTA header: {path}")
            else:
                lengths[current] += len(line.strip())
    if not lengths or any(length < 1 for length in lengths.values()):
        raise ValueError(f"empty FASTA input: {path}")
    return lengths


def validate_raw(path: Path, queries: dict[str, int], targets: dict[str, int]) -> None:
    ranks = {name: rank for rank, name in enumerate(queries)}
    previous = -1
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 12 or fields[0] not in queries or fields[5] not in targets:
                raise ValueError(f"unexpected or incomplete PAF row: {path}")
            rank = ranks[fields[0]]
            if rank < previous:
                raise ValueError(f"query order changed in PAF: {path}")
            previous = rank
            query_length = int(fields[1])
            target_length = int(fields[6])
            if query_length != queries[fields[0]] or target_length != targets[fields[5]]:
                raise ValueError(f"PAF sequence length changed: {path}")
            if not 0 <= int(fields[2]) <= int(fields[3]) <= query_length:
                raise ValueError(f"invalid PAF query coordinates: {path}")
            if not 0 <= int(fields[7]) <= int(fields[8]) <= target_length:
                raise ValueError(f"invalid PAF target coordinates: {path}")
            if fields[4] not in {"+", "-"} or not any(
                tag.startswith("cg:Z:") for tag in fields[12:]
            ):
                raise ValueError(f"PAF row is missing strand or CIGAR: {path}")


def _manifest_query_lengths(entries: object) -> dict[str, int] | None:
    if not isinstance(entries, list) or not entries:
        return None
    lengths: dict[str, int] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        name = entry.get("name")
        length = entry.get("length")
        if (
            not isinstance(name, str)
            or not name
            or name in lengths
            or type(length) is not int
            or length < 1
        ):
            return None
        lengths[name] = length
    return lengths


def load_self_name_map(path: Path) -> dict[bytes, bytes]:
    mapping: dict[bytes, bytes] = {}
    for raw in path.read_bytes().splitlines():
        if not raw:
            continue
        if b"\t" not in raw:
            raise ValueError(f"invalid self-alignment name map row: {path}")
        alias, original = raw.split(b"\t", 1)
        if alias in mapping:
            raise ValueError(f"duplicate self-alignment alias: {alias!r}")
        mapping[alias] = original
    return mapping


def validate_and_restore_raw(
    raw_path: Path,
    result_path: Path,
    queries: dict[str, int],
    targets: dict[str, int],
    name_map_path: Path,
) -> tuple[str, str]:
    mapping = load_self_name_map(name_map_path)
    query_info: dict[bytes, tuple[int, int, bytes | None]] = {}
    for rank, (name, length) in enumerate(queries.items()):
        encoded = name.encode("utf-8")
        query_info[encoded] = (rank, length, mapping.get(encoded))
    target_info: dict[bytes, tuple[int, bytes | None]] = {}
    for name, length in targets.items():
        encoded = name.encode("utf-8")
        target_info[encoded] = (length, mapping.get(encoded))

    raw_hasher = hashlib.sha256()
    result_hasher = hashlib.sha256()
    previous = -1
    out_chunks: list[bytes] = []
    out_buffered = 0

    with raw_path.open("rb", buffering=STREAM_CHUNK_BYTES) as raw_handle, result_path.open(
        "wb", buffering=STREAM_CHUNK_BYTES
    ) as result_handle:
        for line_number, raw_line in enumerate(raw_handle, start=1):
            raw_hasher.update(raw_line)
            fields = raw_line.rstrip(b"\r\n").split(b"\t")
            field_count = len(fields)
            if field_count < 12:
                raise ValueError(f"unexpected or incomplete PAF row: {raw_path}")
            qname = fields[0]
            tname = fields[5]
            q_entry = query_info.get(qname)
            t_entry = target_info.get(tname)
            if q_entry is None or t_entry is None:
                raise ValueError(f"unexpected or incomplete PAF row: {raw_path}")
            rank, expected_qlen, restored_q = q_entry
            if rank < previous:
                raise ValueError(f"query order changed in PAF: {raw_path}")
            previous = rank
            expected_tlen, restored_t = t_entry
            query_length = int(fields[1])
            target_length = int(fields[6])
            if query_length != expected_qlen or target_length != expected_tlen:
                raise ValueError(f"PAF sequence length changed: {raw_path}")
            if not 0 <= int(fields[2]) <= int(fields[3]) <= query_length:
                raise ValueError(f"invalid PAF query coordinates: {raw_path}")
            if not 0 <= int(fields[7]) <= int(fields[8]) <= target_length:
                raise ValueError(f"invalid PAF target coordinates: {raw_path}")
            strand = fields[4]
            has_cigar = field_count > 12 and (
                fields[-1].startswith(b"cg:Z:")
                or any(fields[i].startswith(b"cg:Z:") for i in range(12, field_count - 1))
            )
            if (strand != b"+" and strand != b"-") or not has_cigar:
                raise ValueError(f"PAF row is missing strand or CIGAR: {raw_path}")
            if restored_q is None:
                raise ValueError(
                    f"unknown self-alignment alias at PAF row {line_number}: {qname!r}"
                )
            if restored_t is None:
                raise ValueError(
                    f"unknown self-alignment alias at PAF row {line_number}: {tname!r}"
                )
            if restored_q == restored_t:
                raise ValueError(
                    f"same-contig self alignment survived at PAF row {line_number}"
                )
            fields[0] = restored_q
            fields[5] = restored_t
            out_line = b"\t".join(fields) + b"\n"
            out_chunks.append(out_line)
            out_buffered += len(out_line)
            if out_buffered >= STREAM_CHUNK_BYTES:
                block = b"".join(out_chunks)
                result_handle.write(block)
                result_hasher.update(block)
                out_chunks.clear()
                out_buffered = 0
        if out_chunks:
            block = b"".join(out_chunks)
            result_handle.write(block)
            result_hasher.update(block)
    return raw_hasher.hexdigest(), result_hasher.hexdigest()


def require_identity(manifest: dict, key: str, path: Path) -> None:
    expected = manifest["identities"][key]
    if not _matches_digest(path, expected):
        raise ValueError(f"self-alignment input changed: {path}")


def ensure_index(manifest: dict, tool: Path, target: Path, cache: Path, threads: int) -> Path:
    index = cache / "target.mmi"
    cache.mkdir(parents=True, exist_ok=True)
    key = identity(
        {
            "tool": manifest["identities"]["tool"],
            "target": manifest["identities"]["target"],
            "preset": manifest["preset"],
            "index_limit": "8G",
        }
    )
    with exclusive_lock(cache / "index.lock"):
        if valid_outputs(cache, key, ("target.mmi", "index.stderr.log")):
            return index
        require_identity(manifest, "target", target)
        for stale in (cache / "complete.json",):
            if stale.exists():
                stale.rename(cache / f"invalid-{stale.name}-{os.getpid()}")
        temporary = cache / f"target.mmi.{os.getpid()}.tmp"
        with (cache / "index.stderr.log").open("wb") as stderr:
            subprocess.run(
                [
                    str(tool), "-x", manifest["preset"], "-I", "8G", "-t",
                    str(max(1, min(INDEX_MAX_THREADS, threads))), "-d", str(temporary), str(target),
                ],
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                check=True,
            )
        if (cache / "index.stderr.log").read_text(errors="replace").count(
            "distinct minimizers:"
        ) != 1:
            temporary.unlink(missing_ok=True)
            raise ValueError("multipart or unknown Minimap2 target index is unsupported")
        os.replace(temporary, index)
        publish(cache, key, ("target.mmi", "index.stderr.log"))
    return index


def merge_if_complete(manifest_path: Path, manifest: dict) -> bool:
    output = Path(manifest["output"])
    marker = output.parent / "self_batch_result.json"
    with exclusive_lock(output.parent / ".self_batch_merge.lock"):
        try:
            merged = json.loads(marker.read_text(encoding="utf-8"))
            if (
                merged["manifest_sha256"] == sha256(manifest_path)
                and output.is_file()
                and _matches_digest(output, merged["result_sha256"], stamp=merged.get("result_stamp"))
            ):
                return True
        except (OSError, ValueError, KeyError, TypeError):
            pass
        # An incomplete set cannot be merged. Check small completion markers
        # first instead of hashing every completed prefix after each batch.
        # Marker presence is not acceptance: the full output checks below still
        # run before publication, under the same merge lock.
        directories = [Path(batch["directory"]) for batch in manifest["batches"]]
        if any(not (directory / "complete.json").is_file() for directory in directories):
            return False
        sources = []
        for batch, directory in zip(manifest["batches"], directories):
            if not valid_outputs(directory, batch["key"], OUTPUTS):
                return False
            sources.append(directory / "result.paf")
        temporary = output.with_name(output.name + ".tmp")
        digest = hashlib.sha256()
        with temporary.open("wb") as destination:
            for source in sources:
                with source.open("rb") as handle:
                    while True:
                        block = handle.read(STREAM_CHUNK_BYTES)
                        if not block:
                            break
                        destination.write(block)
                        digest.update(block)
        os.replace(temporary, output)
        atomic_json(
            marker,
            {
                "manifest_sha256": sha256(manifest_path),
                "result_sha256": digest.hexdigest(),
                "result_stamp": file_stat_stamp(output),
                "batches": len(sources),
            },
        )
    return True


def run_batch(manifest_path: Path, batch_index: int) -> None:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("version") != 1:
        raise ValueError(f"unsupported self-batch manifest: {manifest_path}")
    if not 0 <= batch_index < len(manifest["batches"]):
        raise ValueError(f"invalid batch index: {batch_index}")
    tool = Path(shutil.which("minimap2") or "")
    if not tool.is_file() or sha256(tool) != manifest["identities"]["tool"]:
        raise ValueError("Minimap2 binary changed after preparation")
    target = Path(manifest["target"])
    name_map = Path(manifest["name_map"])
    restore = Path(manifest["restore"])
    require_identity(manifest, "name_map", name_map)
    require_identity(manifest, "restore", restore)
    target_lengths = {str(name): int(length) for name, length in manifest["target_lengths"].items()}
    if not target_lengths or any(length < 1 for length in target_lengths.values()):
        raise ValueError("invalid target lengths in self-batch manifest")
    if sum(target_lengths.values()) >= INDEX_LIMIT_BASES:
        raise ValueError("multipart Minimap2 target index is unsupported")
    threads = int(os.environ.get("GPM_TASK_THREADS", "1"))
    if threads < 1:
        raise ValueError("GPM_TASK_THREADS must be positive")
    cache = Path(manifest["cache"])
    index = ensure_index(manifest, tool, target, cache, threads)

    batch = manifest["batches"][batch_index]
    directory = Path(batch["directory"])
    query = Path(batch["query"])
    directory.mkdir(parents=True, exist_ok=True)
    if not _matches_digest(query, batch["query_sha256"]):
        raise ValueError(f"self-alignment query batch changed: {query}")
    manifest_lengths = None if strict_verify() else _manifest_query_lengths(batch.get("entries"))
    if manifest_lengths is not None:
        query_lengths = manifest_lengths
    else:
        query_lengths = fasta_lengths(query)
        if list(query_lengths) != [entry["name"] for entry in batch["entries"]]:
            raise ValueError(f"self-alignment query batch order changed: {query}")
    with exclusive_lock(directory / "batch.lock"):
        if valid_outputs(directory, batch["key"], OUTPUTS):
            print(f"SELF_BATCH_CACHE_HIT {batch_index + 1}/{len(manifest['batches'])}", flush=True)
            merge_if_complete(manifest_path, manifest)
            return
        complete = directory / "complete.json"
        if complete.exists():
            complete.rename(directory / f"invalid-complete-{os.getpid()}.json")
        output = Path(manifest["output"])
        with exclusive_lock(output.parent / ".self_batch_merge.lock"):
            (output.parent / "self_batch_result.json").unlink(missing_ok=True)
        attempt = Path(tempfile.mkdtemp(prefix="attempt-", dir=directory))
        tier = batch.get("tier")
        if tier is None and "max_secondary" not in manifest:
            # Legacy v1 manifest created under unbounded -X: preserve exact legacy flags
            # on a cache miss instead of writing capped output under the old cache key.
            command = [
                str(tool), "-c", "-x", manifest["preset"], *mapping_flags(manifest),
                "-X", "--no-hash-name",
                "-m", str(manifest["min_chain_score"]),
                "-n", str(manifest["minimizers"]),
                "-t", str(min(threads, len(query_lengths))), str(index), str(query),
            ]
        elif tier == "fast_shard":
            command = [
                str(tool), "-c", "-x", FAST_SHARD_PRESET, *mapping_flags(manifest),
                "--dual=no", "--secondary=no", "--no-hash-name",
                "-m", str(manifest["min_chain_score"]),
                "-n", str(manifest["minimizers"]),
                "-t", str(min(threads, len(query_lengths))), str(index), str(query),
            ]
        elif tier in (None, "standard"):
            max_secondary = int(manifest.get("max_secondary", SELF_STANDARD_MAX_SECONDARY))
            command = [
                str(tool), "-c", "-x", manifest["preset"], *mapping_flags(manifest),
                "--dual=no", "-N", str(max_secondary), "--no-hash-name",
                "-m", str(manifest["min_chain_score"]),
                "-n", str(manifest["minimizers"]),
                "-t", str(min(threads, len(query_lengths))), str(index), str(query),
            ]
        else:
            raise ValueError(f"unsupported self-alignment batch tier: {tier!r}")
        atomic_json(attempt / "command.json", command)
        try:
            with (attempt / "raw.paf").open("wb") as raw, (attempt / "stderr.log").open("wb") as stderr:
                subprocess.run(command, stdout=raw, stderr=stderr, check=True)
        except subprocess.CalledProcessError:
            hint = cigar_assertion_hint(log_tail(attempt / "stderr.log"))
            if hint:
                print(f"{hint} Evidence: {attempt}", file=sys.stderr)
            raise
        raw_sha, result_sha = validate_and_restore_raw(
            attempt / "raw.paf", attempt / "result.paf", query_lengths, target_lengths, name_map
        )
        for name in OUTPUTS:
            os.replace(attempt / name, directory / name)
        publish(
            directory,
            batch["key"],
            OUTPUTS,
            digests={"raw.paf": raw_sha, "result.paf": result_sha},
        )
        print(
            f"SELF_BATCH_COMMITTED {batch_index + 1}/{len(manifest['batches'])} "
            f"threads={min(threads, len(query_lengths))}",
            flush=True,
        )
    merge_if_complete(manifest_path, manifest)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--batch-index", required=True, type=int)
    args = parser.parse_args()
    run_batch(args.manifest.resolve(), args.batch_index)


if __name__ == "__main__":
    main()
