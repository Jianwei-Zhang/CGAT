#!/usr/bin/env python3
"""Prewarm frozen Step 1 full-query or gap-window alignments outside a read-only workspace."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, redirect_stdout
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from functools import partial
import tempfile
from threading import Event

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

from lgz_core import repair_mummer as engine
from lgz_core.q0_publication import FREEZE, FREEZE_SCHEMAS
from lgz_core.stage_metadata import verify_donor_freeze
from workspace_layout import workspace_join


def shard(spec, env):
    if spec != "auto":
        i, n = map(int, spec.split("/"))
    elif "SLURM_ARRAY_TASK_ID" in env:
        first = int(env["SLURM_ARRAY_TASK_MIN"])
        step = int(env.get("SLURM_ARRAY_TASK_STEP", 1))
        offset = int(env["SLURM_ARRAY_TASK_ID"]) - first
        if step <= 0 or offset % step:
            raise ValueError("invalid Slurm array stride")
        i = 1 + offset // step
        n = (
            int(env["SLURM_ARRAY_TASK_COUNT"])
            if "SLURM_ARRAY_TASK_COUNT" in env
            else 1 + (int(env["SLURM_ARRAY_TASK_MAX"]) - first) // step
        )
        if (
            "SLURM_ARRAY_TASK_MAX" in env
            and int(env["SLURM_ARRAY_TASK_MAX"]) != first + (n - 1) * step
        ):
            raise ValueError("sparse arrays require explicit i/N")
    elif "LSB_JOBINDEX" in env:
        i, n = int(env["LSB_JOBINDEX"]), int(env["LSB_JOBINDEX_END"])
    elif "PBS_ARRAY_INDEX" in env:
        i, n = int(env["PBS_ARRAY_INDEX"]), int(env["GPM_SHARD_COUNT"])
    elif "SGE_TASK_ID" in env:
        step = int(env.get("SGE_TASK_STEPSIZE", 1))
        first = int(env["SGE_TASK_FIRST"])
        offset = int(env["SGE_TASK_ID"]) - first
        if step <= 0 or offset % step:
            raise ValueError("invalid SGE array stride")
        i, n = 1 + offset // step, 1 + (int(env["SGE_TASK_LAST"]) - first) // step
    else:
        i, n = int(env["GPM_SHARD_INDEX"]), int(env["GPM_SHARD_COUNT"])
    if not 1 <= i <= n:
        raise ValueError("shards are one-based i/N")
    return i, n


def assign(records, i, n, names=None):
    if names and set(names) - records.keys():
        raise ValueError("unknown chromosome")
    eligible = [k for k in records if records[k].gap and (not names or k in names)]
    bins = [0] * min(n, len(eligible))
    mine = set()
    for k in sorted(eligible, key=lambda k: -records[k].bp):
        slot = min(range(len(bins)), key=bins.__getitem__)
        bins[slot] += records[k].bp
        if slot + 1 == i:
            mine.add(k)
    return [k for k in eligible if k in mine]


@dataclass(frozen=True)
class Record:
    start: int
    stop: int
    bp: int
    gap: bool


def index_fasta(path):
    """Offsets in memory only; never create a .fai beside an input."""
    records = {}
    name = None
    offset = 0
    start = bp = tail = 0
    gap = False
    with path.open("rb") as f:
        bol = True
        while line := f.readline(1 << 20):
            header = bol and line.startswith(b">")
            bol = line.endswith(b"\n")
            if header:
                if not bol and len(line) == 1 << 20:
                    raise ValueError("oversized FASTA header")
                if name is not None:
                    records[name] = Record(start, offset, bp, gap)
                name = line[1:].split()[0].decode()
                if name in records:
                    raise ValueError("duplicate FASTA name")
                start = offset + len(line)
                bp = tail = 0
                gap = False
            else:
                seq = line.strip().upper()
                bp += len(seq)
                if name is None:
                    raise ValueError("sequence before FASTA header")
                if not gap:
                    gap = b"N" * 100 in b"N" * tail + seq
                    tail = min(
                        99,
                        len(seq)
                        - len(seq.rstrip(b"N"))
                        + (tail if not seq.strip(b"N") else 0),
                    )
            offset += len(line)
    if name is not None:
        records[name] = Record(start, offset, bp, gap)
    return records


def emit(path, index, names, out=None):
    """Same bytes as fasta_bytes, in bounded 80-column blocks; hash what native tools read."""
    digest = hashlib.sha256()

    def write(data):
        digest.update(data)
        if out is not None:
            out.write(data)

    with path.open("rb") as f:
        for name in names:
            rec = index[name]
            f.seek(rec.start)
            left = rec.stop - rec.start
            carry = b""
            write(f">{name}\n".encode())
            while left:
                data = f.read(min(1 << 20, left))
                if not data:
                    raise ValueError("truncated frozen FASTA")
                left -= len(data)
                bases = carry + b"".join(data.split()).upper()
                end = len(bases) // 80 * 80
                if end:
                    write(b"\n".join(re.findall(b".{80}", bases[:end])) + b"\n")
                carry = bases[end:]
            if carry:
                write(carry + b"\n")
    return digest.hexdigest()


def base_chunks(path, rec):
    with path.open("rb") as f:
        f.seek(rec.start)
        left = rec.stop - rec.start
        while left:
            chunk = f.read(min(left, 1 << 20))
            if not chunk:
                raise ValueError("truncated frozen FASTA")
            left -= len(chunk)
            yield b"".join(chunk.split()).upper()


def gap_runs(path, rec):
    pos = 0
    start = None
    for bases in base_chunks(path, rec):
        for match in re.finditer(b"N+|[^N]+", bases):
            if bases[match.start()] == 78:
                if start is None:
                    start = pos
            elif start is not None:
                if pos-start >= 100:
                    yield start, pos
                start = None
            pos += match.end()-match.start()
    if start is not None and pos-start >= 100:
        yield start, pos


def emit_windows(path, rec, windows, out=None):
    digest = hashlib.sha256()
    def write(data):
        digest.update(data)
        if out is not None:
            out.write(data)
    intervals = iter(windows.items())
    item = next(intervals, None)
    pos = 0
    carry = b""
    for chunk in base_chunks(path, rec):
        end = pos + len(chunk)
        while item:
            name, w = item
            a, b = w["start"]-1, w["end"]
            if a >= end:
                break
            if a >= pos:
                write(f">{name}\n".encode())
            data = carry + chunk[max(0,a-pos):min(end,b)-pos]
            cut = len(data)//80*80
            if cut:
                write(b"\n".join(re.findall(b".{80}", data[:cut])) + b"\n")
            carry = data[cut:]
            if b > end:
                break
            if carry:
                write(carry+b"\n")
            carry = b""
            item = next(intervals, None)
        if not item:
            break
        pos = end
    if item:
        raise ValueError("truncated frozen query")
    return digest.hexdigest()


def inputs(ws):
    def path(name):
        return workspace_join(ws, name)

    recipe = engine.read_single(path("metadata/grt_recipe.tsv"))
    donor, rows, stage = verify_donor_freeze(ws, recipe, verify_fragments=False)
    receipt = json.loads(path(stage["checkpoint_relpath"]).read_bytes())
    seal = path(FREEZE)
    hashes = receipt["output_hashes"]
    if (
        receipt["status"] != "success"
        or receipt["stage"] != "donor_freeze"
        or receipt["recipe_id"] != recipe["recipe_id"]
        or receipt["donor_set_id"] != donor["donor_set_id"]
        or hashes.get(FREEZE, hashes.get(seal.relative_to(ws).as_posix()))
        != engine.sha256_file(seal)
    ):
        raise ValueError("invalid donor-freeze receipt")
    frozen = json.loads(seal.read_bytes())
    if frozen["schema"] not in FREEZE_SCHEMAS:
        raise ValueError("unsupported donor freeze")
    for n in (
        "metadata/grt_recipe.tsv",
        "metadata/grt_donor_sets.tsv",
        "metadata/grt_donor_members.tsv",
        "grt/q/q0.fa",
    ):
        if engine.sha256_file(path(n)) != frozen["artifacts"][n]:
            raise ValueError(f"frozen input changed: {n}")
    if frozen["artifacts"][donor["fasta_relpath"]] != donor["fasta_sha256"]:
        raise ValueError("D0 seal mismatch")
    return path("grt/q/q0.fa"), path(donor["fasta_relpath"]), rows


def compact_screen(*args):
    path, reused, elapsed, _rows, race = engine.cached_mummer_screen_partition(*args)
    return path, reused, elapsed, race


def run(a):
    ws = a.workspace.resolve(strict=True)
    screen = getattr(a, "scope", "full") == "gap-screen"
    namespace = "raw_mummer_screen" if screen else "raw_mummer"
    primary = workspace_join(ws, f"grt/cache/step12/{namespace}/v1")
    out = a.cache_out.resolve()
    work = a.work_dir.resolve() if a.work_dir else out.parent / (out.name + ".work")
    full_extra = [*a.extra_raw_cache, *engine.raw_cache.extra_roots()]
    screen_extra = [*getattr(a, "extra_screen_cache", ()), *engine.raw_cache.extra_roots(True)]
    for group, is_screen in ((full_extra, False), (screen_extra, True)):
        for path in group:
            engine.raw_cache.namespace_root(path.resolve(), is_screen)
    if any(p.resolve().is_relative_to(q.resolve()) or q.resolve().is_relative_to(p.resolve())
           for p in full_extra for q in screen_extra):
        raise ValueError("full and screen cache roots overlap")
    extra = tuple(
        dict.fromkeys(
            [
                primary,
                *(p.resolve() for p in (screen_extra if screen else full_extra)),
            ]
        )
    )
    imports = tuple(p.resolve(strict=True) for p in a.import_from)
    for path in (out, *imports):
        engine.raw_cache.namespace_root(path, screen)
    protected = [ws, *(p.resolve() for p in (*full_extra, *screen_extra)), *imports]
    if any(
        p.is_relative_to(q) or q.is_relative_to(p)
        for p in (out, work)
        for q in protected
    ):
        raise ValueError(
            "writable paths must be disjoint from workspace and read-only cache roots"
        )
    if work.is_relative_to(out) or out.is_relative_to(work):
        raise ValueError("work and cache roots overlap")
    if a.threads < 1:
        raise ValueError("threads must be positive")
    if a.memory_limit_gib is not None:
        engine.job_headroom.scope.apply_cli_cap(a.memory_limit_gib)
    engine.job_headroom.scope.declared_cap(os.environ, Path("/proc"))
    i, n = shard(a.shard, os.environ)
    q, d, rows = inputs(ws)
    qi, di = index_fasta(q), index_fasta(d)
    members = {r["fasta_record_name"]: r for r in rows}
    if members.keys() != di.keys() or len(members) != len(rows):
        raise ValueError("D0 member inventory differs")
    lengths = {k: v.bp for k, v in di.items()}
    parts = engine.partition_mummer_targets({k: range(lengths[k]) for k in members})
    selected = assign(qi, i, n, a.chromosomes.split(",") if a.chromosomes else None)
    tools = {
        k: engine.executable_identity(getattr(a, k.replace("-", "_")))
        for k in ("nucmer", "delta-filter", "show-coords")
    }
    summary = dict(
        shard=f"{i}/{n}",
        chromosomes=selected,
        partitions=len(parts),
        hits=0,
        missing=0,
        published=0,
        gate=None,
    )
    if screen:
        summary.update(scope="gap-screen", planned_screen=0, planned_full=0, native_starts=0, publication_races=0)
    execute = not (a.plan_only or a.verify_only or imports)
    if not selected or not parts:
        return summary
    with ExitStack() as stack:
        prepared = {}
        scratch = None
        sizes = [sum(len(seq) for _, seq in part) for part in parts]
        if execute:
            work.mkdir(parents=True, exist_ok=True)
            scratch = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=work, ignore_cleanup_errors=True)))
            old_tmp = tempfile.tempdir
            stack.callback(setattr, tempfile, "tempdir", old_tmp)
            tempfile.tempdir = str(scratch)
            for var in ("TMPDIR", "TMP", "TEMP"):
                if var in os.environ:
                    stack.callback(os.environ.__setitem__, var, os.environ[var])
                else:
                    stack.callback(os.environ.pop, var, None)
                os.environ[var] = str(scratch)
        for j, part in enumerate(parts, 1):
            names = [k for k, _ in part]
            h = emit(d, di, names)
            path = workspace_join(ws, "grt/cache/step12/inputs/v1", h + ".fa")
            if execute:
                if path.exists():
                    if engine.sha256_file(path) != h:
                        raise ValueError("corrupt prepared target")
                else:
                    path = scratch / (h + ".fa")
                    with tempfile.NamedTemporaryFile(dir=scratch, delete=False) as f:
                        temporary = Path(f.name)
                        actual = emit(d, di, names, f)
                    # Scratch is private and owned by the enclosing ExitStack;
                    # only a fully verified target can acquire the digest name.
                    if actual != h:
                        raise ValueError("target changed")
                    os.replace(temporary, path)
                    engine.write_tsv(
                        path.with_suffix(".manifest.tsv"),
                        engine.DONOR_MEMBER_FIELDS,
                        [members[k] for k in names],
                    )
            prepared[j] = engine.PreparedMummerInput(path, h)
        if execute:
            width = min(
                a.threads,
                engine.execution_threads(a.threads),
                len(os.sched_getaffinity(0)),
                len(parts),
            )
            cancel = Event()
            pool = stack.enter_context(ThreadPoolExecutor(width))
            gate = engine.configured_gate(
                pool, width, sizes, engine.mummer_memory_sample(), cancel, stack
            )
            execution = engine.MummerExecution(
                {},
                parts,
                [],
                prepared,
                pool,
                width,
                cancel,
                raw_root=None if screen else out,
                extra_raw=() if screen else extra,
                screen_root=out if screen else None,
                extra_screen=extra if screen else (),
                gate=gate,
            )
            summary["gate"] = getattr(gate, "mode", "legacy")
        for chrom in selected:
            if screen:
                rec = qi[chrom]
                windows = engine.screen_geometry("step1", rec.bp, gap_runs(q, rec))
                if list(windows.values()) == [{"start": 1, "end": rec.bp}]:
                    summary["planned_full"] += len(parts)
                    continue  # owner uses the real full Q; never manufacture a screen key
                emit_query = partial(emit_windows, q, rec, windows)
                query_bp = sum(w["end"]-w["start"]+1 for w in windows.values())
                summary["planned_screen"] += len(parts)
                parse = partial(engine.parse_mummer_screen_coords, windows=windows,
                                members_by_record=members, donor_lengths=lengths)
            else:
                emit_query = partial(emit, q, qi, [chrom])
                query_bp = qi[chrom].bp
                parse = partial(engine.parse_mummer_coords, stage="step1", chromosome=chrom,
                                chromosome_length=query_bp, members_by_record=members, donor_lengths=lengths)
            if execute:
                with (scratch / "query.fa").open("wb") as f:
                    qsha = emit_query(f)
            else:
                qsha = emit_query()
            pending = []
            for j in prepared:
                if execute:
                    args = (
                        ws,
                        scratch,
                        "step1",
                        chrom,
                        j,
                        len(parts),
                        [],
                        qsha,
                        *((windows,) if screen else (query_bp, "ordinary_donor")),
                        members,
                        lengths,
                        tools,
                        cancel,
                        prepared[j],
                        execution,
                    )
                    pending.append(
                        execution.submit_part(
                            j,
                            query_bp,
                            compact_screen if screen else engine.cached_mummer_partition,
                            *args,
                            kind="screen" if screen else "full",
                            query_digest=qsha,
                            tools=tools,
                        )
                    )
                    continue
                payload, key, _, names = engine.raw_mummer_cache_identity(
                    ws, [], qsha, tools, prepared[j], screen=screen
                )
                dest = out / key
                parse_part = partial(parse, members_by_record={k: members[k] for k, _ in parts[j-1]})
                if engine.find_raw_entry(
                    [dest, *(p / key for p in extra)], payload, names, parse_part
                ):
                    summary["hits"] += 1
                elif imports and (
                    src := engine.find_raw_entry(
                        [p / key for p in imports], payload, names, parse_part
                    )
                ):
                    hit = engine.raw_cache.publish(
                        src,
                        dest,
                        names,
                        lambda p: engine.verify_raw_entry(p, payload, names, parse_part),
                    )
                    summary["hits" if hit else "published"] += 1
                else:
                    summary["missing"] += 1
            for f in as_completed(pending):
                if screen:
                    _, reused, _, race = f.result()
                    summary["hits"] += int(reused)
                    summary["native_starts"] += int(not reused)
                    summary["publication_races"] += int(race)
                    summary["published"] += int(not (reused or race))
                else:
                    _, hit, _ = f.result()
                    summary["hits" if hit else "published"] += 1
    return summary


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--scope", choices=("full", "gap-screen"), default="full")
    p.add_argument("--extra-screen-cache", action="append", type=Path, default=[])
    p.add_argument("--workspace", type=Path, required=True)
    p.add_argument(
        "--cache-out",
        type=Path,
        required=True,
        help="exact external writable v1 root for the selected scope",
    )
    p.add_argument("--work-dir", type=Path)
    p.add_argument("--threads", type=int, default=1)
    p.add_argument("--memory-limit-gib", type=float)
    p.add_argument("--shard", default="1/1")
    p.add_argument("--chromosomes")
    p.add_argument("--extra-raw-cache", action="append", type=Path, default=[])
    modes = p.add_mutually_exclusive_group()
    modes.add_argument("--plan-only", action="store_true")
    modes.add_argument("--verify-only", action="store_true")
    modes.add_argument("--import-from", action="append", type=Path, default=[])
    for k in ("nucmer", "delta-filter", "show-coords"):
        p.add_argument("--" + k, default=k)
    a = p.parse_args()
    os.environ.setdefault("GPM_MUMMER_GATE_MODE", "auto")
    with redirect_stdout(sys.stderr):
        result = run(a)
    print(json.dumps(result, sort_keys=True))
    return int(a.verify_only and bool(result["missing"]))


if __name__ == "__main__":
    raise SystemExit(main())
