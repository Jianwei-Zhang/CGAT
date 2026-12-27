#!/usr/bin/env python3

"""Materialize chromosome assignments and chr-local run scripts.

This remains one assignment compiler because weighted placement, partitioned
FASTA output, and the chr-local command graph form one atomic generated result.
The shell entrypoint only supplies a locked environment and then delegates here;
focused Server integration tests exercise Minimap2 output.
"""

try:
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from .workspace_layout import workspace_join


try:
    from project_minimap import project_policy, mapping_flags
except ModuleNotFoundError:
    from .project_minimap import project_policy, mapping_flags

import csv
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

try:
    from alignment_tasks import MANIFEST, Q0_MANIFEST, query_profile, query_threads, write_manifest
except ModuleNotFoundError:
    from .alignment_tasks import MANIFEST, Q0_MANIFEST, query_profile, query_threads, write_manifest


THREAD_ARGUMENT = object()
SELF_BATCH_BASES = 20_000_000
SELF_BATCH_MAX_RECORDS = 64
SELF_MIN_CONTIG_BP = 50_000
SELF_TIER_MIN_CHR_BP = 500_000
SELF_STANDARD_MAX_SECONDARY = 10
FAST_SHARD_PRESET = "asm20"
_FILE_SHA256_CACHE: dict[tuple[str, int, int], str] = {}
threads = "1"


def quote_command_arg(value):
    if value is THREAD_ARGUMENT:
        return '"${GPM_TASK_THREADS:-' + threads + '}"'
    return shlex.quote(value)


def fail(message):
    print(message, file=sys.stderr)
    raise SystemExit(1)


try:
    from runtime_verification import fast_digest
    from run_orchestration import sha256_file
except ModuleNotFoundError:
    from .runtime_verification import fast_digest
    from .run_orchestration import sha256_file


def json_identity(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def read_tsv_rows(path):
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle, delimiter="\t"))


def read_single_tsv_row(path):
    rows = read_tsv_rows(path)
    if len(rows) != 1:
        fail(f"expected exactly one data row in {path}")
    return rows[0]


def read_fasta_records(path):
    records = []
    current_name = None
    current_sequence_parts = []
    with path.open(encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith(">"):
                if current_name is not None:
                    records.append((current_name, "".join(current_sequence_parts)))
                current_name = line[1:].split()[0]
                current_sequence_parts = []
                continue
            current_sequence_parts.append(line)
    if current_name is not None:
        records.append((current_name, "".join(current_sequence_parts)))
    return records


def iter_fasta_records(path):
    current_name = None
    current_sequence_parts = []
    with path.open(encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith(">"):
                if current_name is not None:
                    yield current_name, "".join(current_sequence_parts)
                current_name = line[1:].split()[0]
                current_sequence_parts = []
                continue
            if current_name is None:
                fail(f"sequence before FASTA header: {path}")
            current_sequence_parts.append(line)
    if current_name is not None:
        yield current_name, "".join(current_sequence_parts)


def fasta_lengths(path):
    lengths = {}
    current_name = None
    with path.open(encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith(">"):
                current_name = line[1:].split()[0]
                if not current_name or current_name in lengths:
                    fail(f"duplicate or empty FASTA name: {path}")
                lengths[current_name] = 0
                continue
            if current_name is None:
                fail(f"sequence before FASTA header: {path}")
            lengths[current_name] += len(line)
    if not lengths or any(length < 1 for length in lengths.values()):
        fail(f"empty FASTA input: {path}")
    return lengths


def merged_interval_coverage(intervals):
    if not intervals:
        return 0
    sorted_intervals = sorted(intervals)
    total = 0
    current_start, current_end = sorted_intervals[0]
    for start, end in sorted_intervals[1:]:
        if start <= current_end + 1:
            current_end = max(current_end, end)
            continue
        total += current_end - current_start + 1
        current_start, current_end = start, end
    return total + (current_end - current_start + 1)


def weighted_median_of_positions(values):
    sorted_values = sorted(values, key=lambda item: item[0])
    total_weight = sum(max(0, weight) for _, weight in sorted_values)
    if total_weight <= 0:
        return sorted_values[len(sorted_values) // 2][0]

    threshold = (total_weight // 2) + 1
    cumulative = 0
    for position, weight in sorted_values:
        cumulative += max(0, weight)
        if cumulative >= threshold:
            return position
    return sorted_values[-1][0]


def write_selected_fasta(path, ordered_records, selected_names):
    with path.open("w", encoding="utf-8") as handle:
        for name, sequence in ordered_records:
            if name not in selected_names:
                continue
            handle.write(f">{name}\n{sequence}\n")


def write_single_record_fasta(path, name, sequence):
    with path.open("w", encoding="utf-8") as handle:
        handle.write(f">{name}\n{sequence}\n")


def _materialize_identical_fasta(src: Path, dst: Path, *, allow_hardlink: bool = True) -> None:
    if os.path.abspath(src) == os.path.abspath(dst):
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        dst.unlink()
    except FileNotFoundError:
        pass
    if allow_hardlink:
        try:
            os.link(src, dst)
            return
        except OSError:
            pass
    shutil.copyfile(src, dst)


def _query_threads_from_lengths(seq_lengths: list[int], engine: str, budget: int) -> int:
    if engine != "minimap2":
        return budget
    return max(1, min(budget, len(seq_lengths)))


def _query_profile_from_lengths(seq_lengths: list[int], fasta: Path) -> tuple[int, float]:
    total = sum(seq_lengths)
    if not seq_lengths or total < 1:
        raise ValueError(f"query FASTA has no non-empty records: {fasta}")
    return total, max(seq_lengths) / total


def _cached_sha256_file(path: Path) -> str:
    resolved = Path(path).resolve()
    st = resolved.stat()
    key = (str(resolved), st.st_size, st.st_mtime_ns)
    digest = _FILE_SHA256_CACHE.get(key)
    if digest is None:
        digest = sha256_file(resolved)
        _FILE_SHA256_CACHE[key] = digest
    return digest


def _resolve_minimap2() -> Path:
    minimap2 = Path(shutil.which("minimap2") or "")
    if not minimap2.is_file():
        fail("minimap2 is unavailable while preparing self-alignment batches")
    return minimap2.resolve()


def _scan_dataset_n_regions(ordered_records: list[tuple[str, str]]) -> list[tuple[str, int, int, int]]:
    rows: list[tuple[str, int, int, int]] = []
    for seq_name, sequence in ordered_records:
        for start_bp, end_bp, length_bp in iter_n_regions(sequence):
            rows.append((seq_name, start_bp, end_bp, length_bp))
    return rows


def _run_partition_writes_and_n_scans(write_jobs, n_scan_datasets, max_workers: int):
    worker_count = max(1, int(max_workers))
    total_tasks = len(write_jobs) + len(n_scan_datasets)
    if worker_count <= 1 or total_tasks <= 1:
        for fn, args in write_jobs:
            fn(*args)
        return {
            dataset_name: _scan_dataset_n_regions(ordered_records)
            for dataset_name, ordered_records in n_scan_datasets
        }
    with ThreadPoolExecutor(max_workers=min(worker_count, total_tasks)) as executor:
        write_futures = [executor.submit(fn, *args) for fn, args in write_jobs]
        scan_futures = [
            (dataset_name, executor.submit(_scan_dataset_n_regions, ordered_records))
            for dataset_name, ordered_records in n_scan_datasets
        ]
        for future in write_futures:
            future.result()
        return {
            dataset_name: future.result()
            for dataset_name, future in scan_futures
        }


def write_self_pair_inputs(run_dir, source_fasta, records=None, *, digests_out=None):
    if records is None:
        records = read_fasta_records(source_fasta)
    if len(records) < 2:
        return None
    names = [name for name, _sequence in records]
    if len(set(names)) != len(names):
        fail(f"self alignment input has duplicate record names: {source_fasta}")

    # Minimap2 --dual=no skips query names that sort after the target name.
    # Interleaving target ``a`` and query ``b`` aliases makes each same-record
    # pair sort as query > target while retaining one direction for every pair
    # of different records.
    width = max(9, len(str(len(names))))
    rank_by_name = {
        name: index
        for index, name in enumerate(
            sorted(names, key=lambda value: value.encode("utf-8")), start=1
        )
    }
    target_path = run_dir / "self_target.fa"
    query_path = run_dir / "self_query.fa"
    mapping_path = run_dir / "self_name_map.tsv"
    restore_path = run_dir / "restore_self_paf.py"

    target_hasher = hashlib.sha256()
    query_hasher = hashlib.sha256()
    mapping_hasher = hashlib.sha256()
    with target_path.open("wb") as target_handle, query_path.open(
        "wb"
    ) as query_handle, mapping_path.open("wb") as mapping_handle:
        for name, sequence in records:
            rank = rank_by_name[name]
            target_name = f"gpm_pair_{rank:0{width}d}a"
            query_name = f"gpm_pair_{rank:0{width}d}b"
            target_chunk = f">{target_name}\n{sequence}\n".encode("utf-8")
            query_chunk = f">{query_name}\n{sequence}\n".encode("utf-8")
            mapping_chunk = f"{target_name}\t{name}\n{query_name}\t{name}\n".encode("utf-8")
            target_handle.write(target_chunk)
            target_hasher.update(target_chunk)
            query_handle.write(query_chunk)
            query_hasher.update(query_chunk)
            mapping_handle.write(mapping_chunk)
            mapping_hasher.update(mapping_chunk)

    restore_bytes = (
        r"""#!/usr/bin/env python3
import sys
from pathlib import Path

mapping = {}
for raw in Path(sys.argv[1]).read_bytes().splitlines():
    if not raw:
        continue
    alias, original = raw.split(b"\t", 1)
    if alias in mapping:
        raise SystemExit(f"duplicate self-alignment alias: {alias!r}")
    mapping[alias] = original

for line_number, raw in enumerate(sys.stdin.buffer, start=1):
    fields = raw.rstrip(b"\r\n").split(b"\t")
    if len(fields) < 12:
        raise SystemExit(f"invalid self-alignment PAF row {line_number}")
    try:
        fields[0] = mapping[fields[0]]
        fields[5] = mapping[fields[5]]
    except KeyError as error:
        raise SystemExit(
            f"unknown self-alignment alias at PAF row {line_number}: {error.args[0]!r}"
        ) from None
    if fields[0] == fields[5]:
        raise SystemExit(f"same-contig self alignment survived at PAF row {line_number}")
    sys.stdout.buffer.write(b"\t".join(fields) + b"\n")
"""
    ).encode("utf-8")
    restore_path.write_bytes(restore_bytes)
    if digests_out is not None:
        digests_out["target"] = target_hasher.hexdigest()
        digests_out["query"] = query_hasher.hexdigest()
        digests_out["name_map"] = mapping_hasher.hexdigest()
        digests_out["restore"] = hashlib.sha256(restore_bytes).hexdigest()
    return target_path, query_path, mapping_path, restore_path


def iter_n_regions(sequence, _pattern=re.compile(r"[Nn]+")):
    # Scan with C-level str.find (memchr) and a precompiled run matcher.
    # Keep every mixed-case N run and the existing 1-based inclusive coordinates.
    pos_u = sequence.find("N")
    pos_l = sequence.find("n")
    if pos_u == -1:
        pos = pos_l
        while pos != -1:
            end = _pattern.match(sequence, pos).end()
            yield pos + 1, end, end - pos
            pos = sequence.find("n", end)
        return
    if pos_l == -1:
        pos = pos_u
        while pos != -1:
            end = _pattern.match(sequence, pos).end()
            yield pos + 1, end, end - pos
            pos = sequence.find("N", end)
        return
    while pos_u != -1 or pos_l != -1:
        pos = pos_u if (pos_l == -1 or (pos_u != -1 and pos_u < pos_l)) else pos_l
        end = _pattern.match(sequence, pos).end()
        yield pos + 1, end, end - pos
        if pos_u != -1 and pos_u < end:
            pos_u = sequence.find("N", end)
        if pos_l != -1 and pos_l < end:
            pos_l = sequence.find("n", end)


def write_run_command_script(
    path,
    run_dir,
    left_fa,
    right_fa,
    self_mode,
    threads,
    minimap_preset,
    self_min_chain_score=None,
    self_minimizers=None,
    self_name_map=None,
    self_restore_script=None,
    mapper_policy=None,
):
    lines = ["#!/usr/bin/env bash", "set -euo pipefail", f"cd {shlex.quote(str(run_dir))}"]
    args = ["minimap2", "-c", "-x", minimap_preset, *mapping_flags(mapper_policy or {})]
    if self_mode:
        if self_name_map is None or self_restore_script is None:
            fail("self alignment command requires canonical-name restoration inputs")
        if self_min_chain_score is None or self_minimizers is None:
            fail("self alignment command requires self-specific Minimap2 thresholds")
        args.extend([
            "--dual=no", "-N", str(SELF_STANDARD_MAX_SECONDARY), "--no-hash-name",
            "-m", str(self_min_chain_score),
            "-n", str(self_minimizers),
        ])
        args.extend(["-t", THREAD_ARGUMENT, str(left_fa), str(right_fa)])
        restore_args = ["python3", str(self_restore_script), str(self_name_map)]
        lines.extend(
            [
                "rm -f result.paf result.paf.tmp",
                "{",
                "  "
                + " ".join(quote_command_arg(part) for part in args)
                + " | "
                + " ".join(quote_command_arg(part) for part in restore_args)
                + " > result.paf.tmp",
                "} > stdout.log 2> stderr.log",
                "mv result.paf.tmp result.paf",
            ]
        )
    else:
        args.extend(["-t", THREAD_ARGUMENT, "-o", "result.paf", str(left_fa), str(right_fa)])
        lines.append(
            " ".join(quote_command_arg(part) for part in args)
            + " > stdout.log 2> stderr.log"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_fasta_records(path, records):
    with path.open("w", encoding="utf-8") as handle:
        for name, sequence in records:
            handle.write(f">{name}\n{sequence}\n")


def write_cross_command_script(
    path,
    run_dir,
    left_fa,
    right_fa,
    right_records,
    threads,
    minimap_preset,
    mapper_policy=None,
    *,
    fast_shard_max_bp=0,
):
    standard_fa = run_dir / "query_standard.fa"
    shard_fa = run_dir / "query_fast_shard.fa"
    if fast_shard_max_bp <= 0:
        standard_fa.unlink(missing_ok=True)
        shard_fa.unlink(missing_ok=True)
        write_run_command_script(
            path, run_dir, left_fa, right_fa, False, threads, minimap_preset, mapper_policy=mapper_policy
        )
        return
    standard_records = [(n, s) for n, s in right_records if len(s) >= fast_shard_max_bp]
    shard_records = [(n, s) for n, s in right_records if len(s) < fast_shard_max_bp]
    if not shard_records:
        standard_fa.unlink(missing_ok=True)
        shard_fa.unlink(missing_ok=True)
        write_run_command_script(
            path, run_dir, left_fa, right_fa, False, threads, minimap_preset, mapper_policy=mapper_policy
        )
        return
    flags = mapping_flags(mapper_policy or {})
    if not standard_records:
        standard_fa.unlink(missing_ok=True)
        shard_fa.unlink(missing_ok=True)
        args = [
            "minimap2", "-c", "-x", FAST_SHARD_PRESET, *flags, "--secondary=no",
            "-t", THREAD_ARGUMENT, "-o", "result.paf", str(left_fa), str(right_fa),
        ]
        lines = [
            "#!/usr/bin/env bash",
            "set -euo pipefail",
            f"cd {shlex.quote(str(run_dir))}",
            " ".join(quote_command_arg(part) for part in args) + " > stdout.log 2> stderr.log",
        ]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return
    _write_fasta_records(standard_fa, standard_records)
    _write_fasta_records(shard_fa, shard_records)
    std_args = [
        "minimap2", "-c", "-x", minimap_preset, *flags,
        "-t", THREAD_ARGUMENT, str(left_fa), str(standard_fa),
    ]
    shard_args = [
        "minimap2", "-c", "-x", FAST_SHARD_PRESET, *flags, "--secondary=no",
        "-t", THREAD_ARGUMENT, str(left_fa), str(shard_fa),
    ]
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        f"cd {shlex.quote(str(run_dir))}",
        "rm -f result.paf result.paf.tmp",
        "{",
        "  " + " ".join(quote_command_arg(part) for part in std_args),
        "  " + " ".join(quote_command_arg(part) for part in shard_args),
        "} > result.paf.tmp 2> stderr.log",
        ": > stdout.log",
        "mv result.paf.tmp result.paf",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _chunk_self_batch_records(records):
    groups = []
    current = []
    bases = 0
    for name, sequence in records:
        if current and bases + len(sequence) > SELF_BATCH_BASES:
            groups.append(current)
            current = []
            bases = 0
        current.append((name, sequence))
        bases += len(sequence)
        if bases >= SELF_BATCH_BASES or len(current) >= SELF_BATCH_MAX_RECORDS:
            groups.append(current)
            current = []
            bases = 0
    if current:
        groups.append(current)
    return groups


def write_self_batch_scripts(
    run_dir,
    target_fasta,
    query_fasta,
    name_map,
    restore_script,
    batch_runner,
    threads,
    minimap_preset,
    self_min_chain_score,
    self_minimizers,
    mapper_policy=None,
    *,
    fast_shard_max_bp=0,
    tool_sha256=None,
    batch_runner_sha256=None,
    target_sha256=None,
    query_sha256=None,
    name_map_sha256=None,
    restore_sha256=None,
):
    target_lengths = fasta_lengths(target_fasta)
    target_bases = sum(target_lengths.values())
    if target_bases >= 8_000_000_000:
        fail(f"self alignment target requires a multipart Minimap2 index: {target_fasta}")
    if tool_sha256 is None:
        tool_sha256 = _cached_sha256_file(_resolve_minimap2())
    if batch_runner_sha256 is None:
        batch_runner_sha256 = _cached_sha256_file(batch_runner)
    identities = {
        "tool": tool_sha256,
        "target": target_sha256 if target_sha256 is not None else sha256_file(target_fasta),
        "query": query_sha256 if query_sha256 is not None else sha256_file(query_fasta),
        "name_map": name_map_sha256 if name_map_sha256 is not None else sha256_file(name_map),
        "restore": restore_sha256 if restore_sha256 is not None else sha256_file(restore_script),
        "batch_runner": batch_runner_sha256,
    }
    index_key = json_identity(
        {"tool": identities["tool"], "target": identities["target"], "preset": minimap_preset}
    )
    batch_root = run_dir / "batches"
    batch_root.mkdir(parents=True, exist_ok=True)
    fast_shard_max_bp = int(fast_shard_max_bp or 0)
    standard_records = []
    fast_shard_records = []
    for name, sequence in iter_fasta_records(query_fasta):
        if fast_shard_max_bp > 0 and len(sequence) < fast_shard_max_bp:
            fast_shard_records.append((name, sequence))
        else:
            standard_records.append((name, sequence))
    tiered_groups = [
        ("standard", group) for group in _chunk_self_batch_records(standard_records)
    ] + [
        ("fast_shard", group) for group in _chunk_self_batch_records(fast_shard_records)
    ]
    if not tiered_groups:
        fail(f"self alignment query has no records: {query_fasta}")

    manifest_path = run_dir / "self_batch_manifest.json"
    batch_rows = []
    task_rows = []
    batch_commands = []
    for index, (tier, group) in enumerate(tiered_groups):
        directory = batch_root / f"batch-{index:05d}"
        directory.mkdir(parents=True, exist_ok=True)
        batch_query = directory / "query.fa"
        batch_hasher = hashlib.sha256()
        with batch_query.open("wb") as handle:
            for name, sequence in group:
                chunk = f">{name}\n{sequence}\n".encode("utf-8")
                handle.write(chunk)
                batch_hasher.update(chunk)
        entries = [{"name": name, "length": len(sequence)} for name, sequence in group]
        query_hash = batch_hasher.hexdigest()
        key = json_identity(
            {
                "tool": identities["tool"],
                "target": identities["target"],
                "query": query_hash,
                "name_map": identities["name_map"],
                "restore": identities["restore"],
                "runner": identities["batch_runner"],
                **(mapper_policy or {}),
                "preset": minimap_preset if tier == "standard" else FAST_SHARD_PRESET,
                "tier": tier,
                "max_secondary": SELF_STANDARD_MAX_SECONDARY if tier == "standard" else 0,
                "fast_shard_max_bp": fast_shard_max_bp,
                "min_chain_score": self_min_chain_score,
                "minimizers": self_minimizers,
            }
        )
        batch_rows.append(
            {
                "directory": str(directory),
                "query": str(batch_query),
                "query_sha256": query_hash,
                "tier": tier,
                "entries": entries,
                "key": key,
            }
        )
        command = directory / "command.sh"
        command.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\nexec python3 "
            + shlex.quote(str(batch_runner))
            + " --manifest "
            + shlex.quote(str(manifest_path))
            + " --batch-index "
            + str(index)
            + "\n",
            encoding="utf-8",
        )
        batch_commands.append(command)
        batch_lengths = [len(sequence) for _name, sequence in group]
        total, largest_fraction = _query_profile_from_lengths(batch_lengths, batch_query)
        work = total * target_bases
        task_rows.append(
            (
                command,
                _query_threads_from_lengths(batch_lengths, "minimap2", int(threads)),
                work,
                work,
                largest_fraction,
            )
        )

    manifest = {
        "version": 1,
        "target": str(target_fasta),
        "query": str(query_fasta),
        "name_map": str(name_map),
        "restore": str(restore_script),
        "output": str(run_dir / "result.paf"),
        "cache": str(run_dir / ".self_batch_cache" / index_key),
        **(mapper_policy or {}),
        "preset": minimap_preset,
        "min_chain_score": int(self_min_chain_score),
        "minimizers": int(self_minimizers),
        "max_secondary": SELF_STANDARD_MAX_SECONDARY,
        "fast_shard_max_bp": fast_shard_max_bp,
        "identities": identities,
        "target_lengths": target_lengths,
        "batches": batch_rows,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    master = run_dir / "command.sh"
    master.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        + "\n".join("bash " + shlex.quote(str(command)) for command in batch_commands)
        + "\n",
        encoding="utf-8",
    )
    return master, task_rows


def write_tel_scan_command_script(path, run_dir, work_root, chr_name, selected_dataset_fastas,
                                  reference_chr_fasta=None):
    args = ["python3", "-B", str(workspace_join(work_root, ".lib/tools/tel_scan.py")),
            "--root", str(work_root), "--chr=" + chr_name]
    if reference_chr_fasta is not None:
        args.extend(["--reference-fasta", str(reference_chr_fasta)])
    for dataset, fasta in selected_dataset_fastas:
        args.append(f"--dataset={dataset}={fasta}")
    args.extend(["--threads", THREAD_ARGUMENT])
    command = " ".join(quote_command_arg(part) for part in args)
    path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + command + "\n", encoding="utf-8")


def write_cen_scan_command_script(path, run_dir, work_root, chr_name, selected_dataset_fastas, threads,
                                  minimap_preset, reference_chr_fasta=None):
    if reference_chr_fasta is None:
        rows = read_tsv_rows(workspace_join(work_root, "cen", "reference.tsv"))
        if not any(row.get("chr_name") in ("*", chr_name) for row in rows):
            return False
    args = ["python3", str(workspace_join(work_root, ".lib/tools/cen_scan.py")),
            "--root", str(work_root), "--chr=" + chr_name, "--run-dir", str(run_dir),
            "--threads", THREAD_ARGUMENT]
    if reference_chr_fasta is not None:
        args.extend(["--reference-fasta", str(reference_chr_fasta)])
    for dataset_name, fasta_path in selected_dataset_fastas:
        args.append(f"--dataset={dataset_name}={fasta_path}")
    command = " ".join(quote_command_arg(part) for part in args)
    path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + command + "\n", encoding="utf-8")
    return True


def generated_operation_dirs(chr_run_dir, work_root):
    """Only generated commands authorize retirement; unrelated directories stay."""
    result = set()
    for name in (MANIFEST, Q0_MANIFEST):
        manifest = chr_run_dir / name
        if not manifest.is_file():
            continue
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        for row in payload["tasks"]:
            command = (workspace_join(work_root, row["command"])).resolve()
            relative = command.relative_to(chr_run_dir.resolve())
            if len(relative.parts) >= 2:
                result.add(chr_run_dir / relative.parts[0])
    return result


def write_generated_command_script(path, command_paths, chr_name):
    if not command_paths:
        body = (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f"echo {shlex.quote(f'No chr-local alignments to run for {chr_name}.')} >&2\n"
        )
        path.write_text(body, encoding="utf-8")
        return

    lines = ["#!/usr/bin/env bash", "set -euo pipefail", ""]
    for index, command_path in enumerate(command_paths):
        quoted = shlex.quote(str(command_path))
        if index < len(command_paths) - 1:
            lines.append(f"bash {quoted} && \\")
        else:
            lines.append(f"bash {quoted}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def pinned_assignment_policy(root):
    """The workspace's frozen ``chr_assignment_policy`` (None for legacy/unpinned workspaces)."""
    path = workspace_join(root, "metadata", "prepare_options.tsv")
    if not path.is_file():
        return None
    values = [row.get("value") for row in read_tsv_rows(path) if row.get("key") == "chr_assignment_policy"]
    if not values:
        return None
    if len(values) != 1 or values[0] not in ("v1", "v2"):
        fail(f"invalid pinned chr_assignment_policy in {path}: {values}")
    return values[0]


def resolve_assignment_policy(argv, root):
    import argparse

    parser = argparse.ArgumentParser(description="Materialize chromosome assignments.")
    parser.add_argument("--policy", choices=("v1", "v2"), default=None,
                        help="chr assignment policy (default: the workspace pin, else v1)")
    cli = parser.parse_args(argv)
    pinned = pinned_assignment_policy(root)
    if cli.policy and pinned and cli.policy != pinned:
        fail(f"--policy {cli.policy} conflicts with the pinned chr_assignment_policy={pinned}")
    return cli.policy or pinned or "v1"


def main() -> None:
    global threads
    work_root = Path(os.environ["GPM_FAST_WORK_ROOT"])
    assignment_policy = resolve_assignment_policy(sys.argv[1:], work_root)
    mapper_policy = project_policy(work_root)
    threads = os.environ["GPM_FAST_THREADS"]
    minimap_preset = os.environ["GPM_FAST_MINIMAP_PRESET"]
    try:
        self_min_chain_score = int(os.environ["GPM_FAST_SELF_MIN_CHAIN_SCORE"])
        self_minimizers = int(os.environ["GPM_FAST_SELF_MINIMIZERS"])
    except (KeyError, ValueError) as exc:
        fail(f"invalid self-alignment Minimap2 thresholds: {exc}")
    if self_min_chain_score < 1 or self_minimizers < 1:
        fail("self-alignment Minimap2 thresholds must be positive integers")
    from annotation_library import verify_snapshot
    verify_snapshot(work_root)

    metadata_dir = workspace_join(work_root, "metadata")
    runs_dir = workspace_join(work_root, "runs")
    package = read_single_tsv_row(metadata_dir / "package.tsv")
    datasets = read_tsv_rows(metadata_dir / "datasets.tsv")
    reference = read_single_tsv_row(metadata_dir / "reference.tsv")

    try:
        threshold = float(package["chr_assignment_min_coverage_percent"])
    except (KeyError, ValueError) as exc:
        fail(f"invalid chr_assignment_min_coverage_percent in package.tsv: {exc}")

    skip_self = package.get("self_alignment_scope", "") == "none"
    reference_fasta = workspace_join(work_root, reference["fasta_relpath"])
    reference_records = read_fasta_records(reference_fasta)
    reference_chr_names = [name for name, _sequence in reference_records]
    reference_by_name = {name: sequence for name, sequence in reference_records}
    if not reference_chr_names:
        fail(f"reference fasta has no chromosome records: {reference_fasta}")

    dataset_infos = {}
    dataset_order = []
    for row in datasets:
        dataset_name = row["dataset_name"]
        fasta_path = workspace_join(work_root, row["fasta_relpath"])
        ordered_records = read_fasta_records(fasta_path)
        records_by_name = {name: sequence for name, sequence in ordered_records}
        dataset_order.append(dataset_name)
        dataset_infos[dataset_name] = {
            "fasta_path": fasta_path,
            "ordered_records": ordered_records,
            "records_by_name": records_by_name,
        }

    candidate_map = {}
    for dataset_name in dataset_order if assignment_policy == "v1" else ():
        paf_path = runs_dir / f"{dataset_name}_vs_ref" / "result.paf"
        if not paf_path.exists():
            fail(f"missing ref alignment result: {paf_path}")
        dataset_info = dataset_infos[dataset_name]
        records_by_name = dataset_info["records_by_name"]
        assert isinstance(records_by_name, dict)

        with paf_path.open(encoding="utf-8") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                fields = line.split("\t")
                if len(fields) < 12:
                    continue
                query_name = fields[0]
                sequence = records_by_name.get(query_name)
                if sequence is None:
                    continue
                seq_length = max(len(sequence), 1)
                query_start = int(fields[2]) + 1
                query_end = int(fields[3])
                strand = fields[4]
                target_name = fields[5]
                ref_start = int(fields[7]) + 1
                block_length = int(fields[10])
                if strand not in ("+", "-"):
                    continue
                if target_name not in reference_chr_names:
                    continue
                if query_start < 1 or query_end < query_start or ref_start < 1:
                    continue
                qualified = block_length >= 1000 or ((block_length * 100.0) / seq_length) >= 25.0
                if not qualified:
                    continue
                candidate_anchor = (
                    ref_start - query_start + 1
                    if strand == "+"
                    else ref_start - seq_length + query_end
                )
                key = (dataset_name, query_name, seq_length, target_name)
                bucket = candidate_map.setdefault(
                    key,
                    {
                        "intervals": [],
                        "anchor_weights": [],
                        "strand_block_bp": {"+": 0, "-": 0},
                    },
                )
                bucket["intervals"].append((query_start, query_end))
                bucket["anchor_weights"].append((candidate_anchor, block_length))
                bucket["strand_block_bp"][strand] += block_length

    assignment_rows = []
    selected_by_chr_dataset = {
        chr_name: {} for chr_name in reference_chr_names
    }
    for dataset_name in dataset_order if assignment_policy == "v1" else ():
        dataset_info = dataset_infos[dataset_name]
        ordered_records = dataset_info["ordered_records"]
        assert isinstance(ordered_records, list)
        for seq_name, sequence in ordered_records:
            seq_length = max(len(sequence), 1)
            for chr_name in reference_chr_names:
                key = (dataset_name, seq_name, seq_length, chr_name)
                bucket = candidate_map.get(key)
                if bucket is None:
                    continue
                intervals = bucket["intervals"]
                anchor_weights = bucket["anchor_weights"]
                strand_block_bp = bucket["strand_block_bp"]
                assert isinstance(intervals, list)
                assert isinstance(anchor_weights, list)
                assert isinstance(strand_block_bp, dict)
                support_bp = merged_interval_coverage(intervals)
                support_percent = (support_bp * 100.0) / seq_length
                if support_percent < threshold:
                    continue
                source_orientation = (
                    "-"
                    if int(strand_block_bp.get("-", 0)) > int(strand_block_bp.get("+", 0))
                    else "+"
                )
                assignment_rows.append(
                    {
                        "dataset_name": dataset_name,
                        "seq_name": seq_name,
                        "seq_length_bp": seq_length,
                        "assigned_chr_name": chr_name,
                        "source_orientation": source_orientation,
                        "orientation_source": "ref_alignment",
                        "support_bp": support_bp,
                        "support_percent": f"{support_percent:.3f}",
                        "anchor_start": weighted_median_of_positions(anchor_weights),
                    }
                )
                selected_by_chr_dataset.setdefault(chr_name, {}).setdefault(dataset_name, set()).add(seq_name)

    if assignment_policy == "v2":
        # One arm-level locality profile per contig; the 9-column contract and the
        # partition FASTAs both come from its group projection (Mount <= Group).
        from lgz_core.reference_locality import (
            build_reference_locality,
            receipt_scope,
            write_locality_cache,
        )

        v2_pafs = {}
        for dataset_name in dataset_order:
            paf_path = runs_dir / f"{dataset_name}_vs_ref" / "result.paf"
            if not paf_path.exists():
                fail(f"missing ref alignment result: {paf_path}")
            v2_pafs[dataset_name] = paf_path
        reference_total = sum(len(sequence) for sequence in reference_by_name.values())
        v2_order = [(dataset_name, seq_name) for dataset_name in dataset_order
                    for seq_name, _sequence in dataset_infos[dataset_name]["ordered_records"]]
        v2_lengths = {key: max(len(dataset_infos[key[0]]["records_by_name"][key[1]]), 1) for key in v2_order}
        v2_axes = {name: len(sequence) for name, sequence in reference_records}
        v2_scopes = {ds: receipt_scope(path.parent, reference_fasta, reference_total) for ds, path in v2_pafs.items()}
        v2_paf_digests = {}
        try:
            locality = build_reference_locality(
                v2_pafs,
                v2_lengths,
                v2_axes,
                scopes=v2_scopes,
                threads=max(1, int(threads)),
                computed_digests_out=v2_paf_digests,
            )
        except ValueError as exc:
            fail(f"chr_assignment_policy v2 cannot classify reference locality: {exc}")
        if len(v2_paf_digests) == len(v2_pafs) and all(
            receipt_scope(path.parent, reference_fasta, reference_total, paf_sha256=v2_paf_digests[ds]) == v2_scopes[ds]
            for ds, path in v2_pafs.items()
        ):
            write_locality_cache(work_root, locality, v2_lengths, v2_axes, v2_paf_digests, v2_scopes)
        assignment_rows = locality.group_rows(threshold, v2_order)
        for row in assignment_rows:
            selected_by_chr_dataset.setdefault(row["assigned_chr_name"], {}).setdefault(
                row["dataset_name"], set()).add(row["seq_name"])
        arm_fields = ["dataset_name", "seq_name", "locality_class", "arm_index", "target_chr", "strand",
                      "q_start", "q_end", "support_bp", "role", "junctions_json"]
        # Optional non-contract sidecar: old and Rust readers never open it.
        with (metadata_dir / "chr_assignment_arms.tsv").open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
            writer.writerow(arm_fields)
            for row in locality.arm_rows(v2_order):
                writer.writerow([row[field] for field in arm_fields])
    if skip_self:
        for chromosome, group in selected_by_chr_dataset.items():
            for dataset_name, members in group.items():
                if len(members) > 1:
                    fail(f"q0 requires within-dataset alignment for {dataset_name}:{chromosome}; "
                         "--skip-self conflicts with multiple candidate contigs")

    chr_assignments_path = metadata_dir / "chr_assignments.tsv"
    with chr_assignments_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(
            [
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
        )
        for row in assignment_rows:
            writer.writerow(
                [
                    row["dataset_name"],
                    row["seq_name"],
                    row["seq_length_bp"],
                    row["assigned_chr_name"],
                    row["source_orientation"],
                    row["orientation_source"],
                    row["support_bp"],
                    row["support_percent"],
                    row["anchor_start"],
                ]
            )

    reference_chr_dir = workspace_join(work_root, "data", "reference", "chrs")
    if reference_chr_dir.exists():
        shutil.rmtree(reference_chr_dir)
    reference_chr_dir.mkdir(parents=True, exist_ok=True)
    fasta_write_jobs = []
    for chr_name in reference_chr_names:
        chr_sequence = reference_by_name.get(chr_name)
        if chr_sequence is None:
            fail(f"missing reference sequence for {chr_name}")
        fasta_write_jobs.append(
            (write_single_record_fasta, (reference_chr_dir / f"{chr_name}.fa", chr_name, chr_sequence))
        )

    reference_locator_path = metadata_dir / "reference_chr_locator.tsv"
    with reference_locator_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(["reference_chr_name", "fasta_relpath"])
        for chr_name in reference_chr_names:
            writer.writerow([chr_name, f"data/reference/chrs/{chr_name}.fa"])

    partition_root = workspace_join(work_root, "data", "partitions")
    partition_chr_root = partition_root / "chr"
    partition_unplaced_root = partition_root / "unplaced"
    if partition_root.exists():
        shutil.rmtree(partition_root)
    partition_chr_root.mkdir(parents=True, exist_ok=True)
    partition_unplaced_root.mkdir(parents=True, exist_ok=True)

    source_locator_map = {}
    for chr_name in reference_chr_names:
        chr_partition_dir = partition_chr_root / chr_name
        chr_partition_dir.mkdir(parents=True, exist_ok=True)
        for dataset_name in dataset_order:
            selected_names = selected_by_chr_dataset.get(chr_name, {}).get(dataset_name, set())
            if not selected_names:
                continue
            dataset_info = dataset_infos[dataset_name]
            ordered_records = dataset_info["ordered_records"]
            assert isinstance(ordered_records, list)
            partition_fasta = chr_partition_dir / f"{dataset_name}.fa"
            fasta_write_jobs.append((write_selected_fasta, (partition_fasta, ordered_records, selected_names)))
            relpath = partition_fasta.relative_to(work_root).as_posix()
            for seq_name, _sequence in ordered_records:
                if seq_name in selected_names and (dataset_name, seq_name) not in source_locator_map:
                    source_locator_map[(dataset_name, seq_name)] = relpath

    for dataset_name in dataset_order:
        dataset_info = dataset_infos[dataset_name]
        ordered_records = dataset_info["ordered_records"]
        assert isinstance(ordered_records, list)
        assigned_names = set()
        for chr_name in reference_chr_names:
            assigned_names.update(selected_by_chr_dataset.get(chr_name, {}).get(dataset_name, set()))
        unassigned_names = {seq_name for seq_name, _sequence in ordered_records if seq_name not in assigned_names}
        if unassigned_names:
            unplaced_fasta = partition_unplaced_root / f"{dataset_name}.fa"
            fasta_write_jobs.append((write_selected_fasta, (unplaced_fasta, ordered_records, unassigned_names)))
            relpath = unplaced_fasta.relative_to(work_root).as_posix()
            for seq_name in unassigned_names:
                source_locator_map[(dataset_name, seq_name)] = relpath

    n_scan_datasets = [
        (dataset_name, dataset_infos[dataset_name]["ordered_records"])
        for dataset_name in dataset_order
    ]
    n_regions_by_dataset = _run_partition_writes_and_n_scans(
        fasta_write_jobs,
        n_scan_datasets,
        max_workers=min(max(1, int(threads)), 16),
    )

    source_locator_path = metadata_dir / "source_seq_locator.tsv"
    with source_locator_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(["dataset_name", "seq_name", "fasta_relpath"])
        for dataset_name in dataset_order:
            dataset_info = dataset_infos[dataset_name]
            ordered_records = dataset_info["ordered_records"]
            assert isinstance(ordered_records, list)
            for seq_name, _sequence in ordered_records:
                relpath = source_locator_map.get((dataset_name, seq_name))
                if relpath is None:
                    fail(f"missing source locator for {dataset_name}:{seq_name}")
                writer.writerow([dataset_name, seq_name, relpath])

    n_region_path = metadata_dir / "source_seq_n_regions.tsv"
    with n_region_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(["dataset_name", "seq_name", "start_bp", "end_bp", "length_bp"])
        for dataset_name in dataset_order:
            for seq_name, start_bp, end_bp, length_bp in n_regions_by_dataset[dataset_name]:
                writer.writerow([dataset_name, seq_name, start_bp, end_bp, length_bp])

    batch_runner_path = workspace_join(work_root, ".lib/tools/self_alignment_batches.py")
    cached_self_tool_sha256 = None
    cached_batch_runner_sha256 = None

    for chr_name in reference_chr_names:
        chr_run_dir = runs_dir / f"chr_{chr_name}"
        datasets_dir = chr_run_dir / "datasets"
        datasets_dir.mkdir(parents=True, exist_ok=True)
        for stale_fasta in datasets_dir.glob("*.fa"):
            stale_fasta.unlink()
        previous_operations = generated_operation_dirs(chr_run_dir, work_root)

        selected_dataset_fastas = []
        selected_records_by_dataset = {}
        for dataset_name in dataset_order:
            selected_names = selected_by_chr_dataset.get(chr_name, {}).get(dataset_name, set())
            if not selected_names:
                continue
            dataset_info = dataset_infos[dataset_name]
            ordered_records = dataset_info["ordered_records"]
            assert isinstance(ordered_records, list)
            selected_records_by_dataset[dataset_name] = [
                (seq_name, sequence) for seq_name, sequence in ordered_records if seq_name in selected_names
            ]
            partition_fasta = partition_chr_root / chr_name / f"{dataset_name}.fa"
            output_fasta = datasets_dir / f"{dataset_name}.fa"
            _materialize_identical_fasta(
                partition_fasta,
                output_fasta,
                allow_hardlink=(dataset_name != "derived_ctg"),
            )
            selected_dataset_fastas.append((dataset_name, output_fasta))

        selected_dataset_fastas.sort(key=lambda item: item[0])
        chr_ref_len = len(reference_by_name[chr_name])
        fast_shard_max_bp = SELF_MIN_CONTIG_BP if chr_ref_len >= SELF_TIER_MIN_CHR_BP else 0
        command_paths = []
        task_caps = {}
        task_priorities = {}
        task_profiles = {}
        expanded_tasks = {}
        if not skip_self:
            for dataset_name, output_fasta in selected_dataset_fastas:
                selected_records = selected_records_by_dataset[dataset_name]
                if len(selected_records) < 2:
                    continue
                run_dir = chr_run_dir / f"{dataset_name}_vs_self"
                run_dir.mkdir(parents=True, exist_ok=True)
                self_digests = {}
                self_inputs = write_self_pair_inputs(
                    run_dir, output_fasta, records=selected_records, digests_out=self_digests
                )
                assert self_inputs is not None
                target_fasta, query_fasta, name_map, restore_script = self_inputs
                if cached_self_tool_sha256 is None:
                    cached_self_tool_sha256 = _cached_sha256_file(_resolve_minimap2())
                    cached_batch_runner_sha256 = _cached_sha256_file(batch_runner_path)
                command_path, batch_tasks = write_self_batch_scripts(
                    run_dir,
                    target_fasta,
                    query_fasta,
                    name_map,
                    restore_script,
                    batch_runner_path,
                    threads=threads,
                    minimap_preset=minimap_preset,
                    mapper_policy=mapper_policy,
                    self_min_chain_score=self_min_chain_score,
                    self_minimizers=self_minimizers,
                    fast_shard_max_bp=fast_shard_max_bp,
                    tool_sha256=cached_self_tool_sha256,
                    batch_runner_sha256=cached_batch_runner_sha256,
                    target_sha256=self_digests["target"],
                    query_sha256=self_digests["query"],
                    name_map_sha256=self_digests["name_map"],
                    restore_sha256=self_digests["restore"],
                )
                command_paths.append(command_path)
                expanded_tasks[command_path] = batch_tasks

        dataset_byte_sizes = {
            dataset_name: output_fasta.stat().st_size
            for dataset_name, output_fasta in selected_dataset_fastas
        }
        right_profile_cache = {}
        for left_index, (left_name, left_fasta) in enumerate(selected_dataset_fastas):
            left_size = dataset_byte_sizes[left_name]
            for right_name, right_fasta in selected_dataset_fastas[left_index + 1 :]:
                run_dir = chr_run_dir / f"{left_name}_vs_{right_name}"
                run_dir.mkdir(parents=True, exist_ok=True)
                command_path = run_dir / "command.sh"
                write_cross_command_script(
                    command_path,
                    run_dir,
                    left_fasta,
                    right_fasta,
                    selected_records_by_dataset[right_name],
                    threads=threads,
                    minimap_preset=minimap_preset,
                    mapper_policy=mapper_policy,
                    fast_shard_max_bp=fast_shard_max_bp,
                )
                command_paths.append(command_path)
                right_size = dataset_byte_sizes[right_name]
                cached_profile = right_profile_cache.get(right_name)
                if cached_profile is None:
                    seq_lengths = [len(sequence) for _seq_name, sequence in selected_records_by_dataset[right_name]]
                    q_threads = _query_threads_from_lengths(seq_lengths, "minimap2", int(threads))
                    total, largest_fraction = _query_profile_from_lengths(seq_lengths, right_fasta)
                    cached_profile = (q_threads, total, largest_fraction)
                    right_profile_cache[right_name] = cached_profile
                q_threads, total, largest_fraction = cached_profile
                task_caps[command_path] = q_threads
                task_priorities[command_path] = left_size * right_size
                task_profiles[command_path] = (total * left_size, largest_fraction)

        q0_command_paths = list(command_paths)
        alignment_inputs = []
        for dataset_name, fasta in selected_dataset_fastas:
            run = chr_run_dir / f"{dataset_name}_vs_self"
            if run / "command.sh" in q0_command_paths:
                alignment_inputs.append({
                    "kind": "self", "query_dataset": dataset_name, "target_dataset": dataset_name,
                    "query_fasta": fasta.relative_to(work_root).as_posix(),
                    "target_fasta": fasta.relative_to(work_root).as_posix(),
                    "run_dir": run.relative_to(work_root).as_posix(),
                    "paf": (run / "result.paf").relative_to(work_root).as_posix(),
                })
        for index, (left_name, left_fasta) in enumerate(selected_dataset_fastas):
            for right_name, right_fasta in selected_dataset_fastas[index + 1:]:
                run = chr_run_dir / f"{left_name}_vs_{right_name}"
                alignment_inputs.append({
                    "kind": "cross", "query_dataset": right_name, "target_dataset": left_name,
                    "query_fasta": right_fasta.relative_to(work_root).as_posix(),
                    "target_fasta": left_fasta.relative_to(work_root).as_posix(),
                    "run_dir": run.relative_to(work_root).as_posix(),
                    "paf": (run / "result.paf").relative_to(work_root).as_posix(),
                })
        (chr_run_dir / "q0_alignment_inputs.json").write_text(
            json.dumps({"version": 1, "chromosome": chr_name, "alignments": alignment_inputs},
                       indent=2, sort_keys=True) + "\n", encoding="utf-8")
        command_paths = []

        reference_chr_fasta = reference_chr_dir / f"{chr_name}.fa"
        if not reference_chr_fasta.is_file():
            reference_chr_fasta = None
        has_scan_inputs = bool(selected_dataset_fastas) or reference_chr_fasta is not None
        tel_rules_path = workspace_join(work_root, "tel", "rules.tsv")
        if tel_rules_path.exists() and has_scan_inputs:
            run_dir = chr_run_dir / "tel_scan"
            run_dir.mkdir(parents=True, exist_ok=True)
            command_path = run_dir / "command.sh"
            write_tel_scan_command_script(
                command_path,
                run_dir,
                work_root,
                chr_name,
                selected_dataset_fastas,
                reference_chr_fasta,
            )
            command_paths.append(command_path)
            task_caps[command_path] = len(selected_dataset_fastas) + int(reference_chr_fasta is not None)

        cen_reference_path = workspace_join(work_root, "cen", "reference.tsv")
        if cen_reference_path.exists() and has_scan_inputs:
            run_dir = chr_run_dir / "cen_scan"
            run_dir.mkdir(parents=True, exist_ok=True)
            command_path = run_dir / "command.sh"
            if write_cen_scan_command_script(
                command_path,
                run_dir,
                work_root,
                chr_name,
                selected_dataset_fastas,
                threads,
                minimap_preset,
                reference_chr_fasta,
            ):
                command_paths.append(command_path)
                task_caps[command_path] = int(threads)

        for script_name, manifest_name, phase_commands in (
            ("q0_generated_command.sh", Q0_MANIFEST, q0_command_paths),
            ("generated_command.sh", MANIFEST, command_paths),
        ):
            write_generated_command_script(chr_run_dir / script_name, phase_commands, chr_name)
            manifest_tasks = []
            for command in phase_commands:
                if command in expanded_tasks:
                    manifest_tasks.extend(expanded_tasks[command])
                    continue
                row = (command, task_caps.get(command, 1), task_priorities.get(command, 0))
                if command in task_profiles:
                    row += task_profiles[command]
                manifest_tasks.append(row)
            write_manifest(chr_run_dir / manifest_name, work_root, manifest_tasks,
                           checkpoint_without_tasks=not manifest_tasks)

        # Same-path raw results and self batch caches survive regeneration. Their
        # content-bound checkpoints decide reuse. Retire only previously generated
        # operations no longer in the plan, outside the App's runs/ discovery tree.
        active_operations = {command.parent for command in q0_command_paths + command_paths}
        for operation in sorted(previous_operations - active_operations):
            if operation.is_dir() and operation.name not in {"datasets", "add_ctg"}:
                import uuid
                retired = workspace_join(work_root, ".run_all", "retired_chr_operations", chr_name)
                retired.mkdir(parents=True, exist_ok=True)
                operation.rename(retired / f"{operation.name}.{uuid.uuid4().hex}")


if __name__ == "__main__":
    main()
