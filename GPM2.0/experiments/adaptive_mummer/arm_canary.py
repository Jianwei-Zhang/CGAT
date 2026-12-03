"""Scratch-only numerical comparison. Synthetic accounting never enters the installed runtime."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from unittest.mock import patch

from lgz_core import repair_mummer as engine
from lgz_core import job_headroom as meter, mummer_controller as ctl, mummer_attempt as attempt

G = 1 << 30
root = Path.cwd()
if not root.name.startswith("adaptive-mummer-canary.") or not meter.resources._donau_job_id(Path("/proc")):
    raise RuntimeError("requires private Donau ARM canary")


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def seq(p):
    return "".join(line for line in p.read_text().splitlines() if not line.startswith(">"))


tools = {}
for name in ("nucmer", "delta-filter", "show-coords"):
    path = Path(shutil.which(name)).resolve()
    tools[name] = dict(resolved=str(path), sha256=digest(path), version="MUMmer-4.0.1")
version = subprocess.check_output(
    [tools["nucmer"]["resolved"], "--version"], stderr=subprocess.STDOUT, text=True
).strip()
assert version == "4.0.1", version
(root / "tools.json").write_text(json.dumps(tools, indent=2))
ref = seq(root / "reference.fa")
q = seq(root / "query-input.fa")
records = {"large": ref, "small": ref[:125000]}
parts = [[(k, v)] for k, v in records.items()]
sizes = list(map(len, records.values()))
assert sizes[0].bit_length() != sizes[1].bit_length()
members = {n: dict(member_id=n, dataset_name="fixture", contig_name=n) for n in records}
lengths = dict(zip(records, sizes))
workspace = root / "work"
report = {}
original = attempt.Attempt.execute
for mode in ("serial", "legacy", "shadow", "adaptive", "synthetic"):
    workspace.mkdir()
    prepared = engine.prepare_mummer_inputs(workspace, parts, None)
    forced = mode == "synthetic"
    observed = []
    clean = []
    refs = []
    log = {}
    began = time.monotonic()
    cpu = time.process_time()
    with ExitStack() as context:
        pool = context.enter_context(ThreadPoolExecutor(max_workers=2))
        cancel = threading.Event()
        context.enter_context(
            patch.dict(
                os.environ,
                GPM_MUMMER_GATE_MODE="adaptive" if forced else ("legacy" if mode == "serial" else mode),
            )
        )
        sample = engine.mummer_memory_sample()
        if forced:
            # Match the fast membership of the real native PID; scale only the test
            # ceiling/reclaim threshold and polling interval for these tiny partitions.
            member = next(
                m
                for _, c, m in (r.split(":", 2) for r in Path("/proc/self/cgroup").read_text().splitlines())
                if c == "memory"
            )
            sample = meter.Sample(40 * G, "fixture", 100 * G, 40 * G, "donau", 40 * G)

            def fast(grant):
                avail = 40 * G
                if refs:
                    gate = refs[0]
                    with gate.lock:
                        groups = [a.group for a in gate.active.values() if a.group and a.phase == "building"]
                    if not observed and len(groups) == 2:
                        try:
                            pids = [int(Path(f"/proc/{g}/task/{g}/children").read_text()) for g in groups]
                            if all(
                                Path(f"/proc/{p}/exe").resolve() == Path(tools["nucmer"]["resolved"])
                                for p in pids
                            ):
                                avail = 2 * G
                        except (ValueError, OSError):
                            pass
                return meter.FastSample(time.monotonic(), 40 * G, avail, avail, 100 * G, 0, member)

            context.enter_context(patch.object(meter, "fast_job_sample", fast))
            context.enter_context(
                patch.object(meter, "scheduler_headroom", return_value=(40 * G, "donau", 40 * G))
            )
            context.enter_context(patch.object(ctl.Controller, "POLL_SECONDS", 0.002))
            context.enter_context(patch.object(ctl.Controller, "MIN_PRIVATE", 128 << 10))
            barrier = threading.Barrier(2)

            def launch(a, cmd, *args):
                if (
                    cmd[0] == tools["nucmer"]["resolved"]
                    and a.task.generation == 1
                    and not observed
                    and a.task.cohort[0] == "full"
                ):
                    barrier.wait(timeout=10)
                try:
                    return original(a, cmd, *args)
                except attempt.PreemptedForMemory:
                    a.gate.POLL_SECONDS = 0.25
                    observed.append(
                        dict(
                            cpu_us=a.cpu_us,
                            key=a.task.key,
                            tool=cmd[0],
                            generation=a.task.generation,
                            peak=a.peak,
                        )
                    )
                    raise

            context.enter_context(patch.object(attempt.Attempt, "execute", launch))
            cleanup = attempt.Attempt.cleanup

            def checked(a):
                cleanup(a)
                assert not a.path.exists() and a.group is None
                clean.append(str(a.path))

            context.enter_context(patch.object(attempt.Attempt, "cleanup", checked))
        gate = engine.configured_gate(pool, 2, sizes, sample, cancel, context)
        refs.append(gate)
        execution = engine.MummerExecution(records, parts, [], prepared, pool, 2, cancel, gate=gate)
        for kind in ("full", "screen"):
            tmp = workspace / kind
            tmp.mkdir()
            name = "Chr1" if kind == "full" else "screen_0001"
            data = engine.fasta_bytes([(name, q)])
            (tmp / "query.fa").write_bytes(data)
            query_sha = hashlib.sha256(data).hexdigest()
            futures = []
            for i, part in enumerate(parts, 1):
                common = (workspace, tmp, "step1", "Chr1", i, len(parts), part, query_sha)
                rest = (members, lengths, tools, cancel, prepared[i], execution)
                if kind == "full":
                    fn = engine.cached_mummer_partition
                    args = (*common, len(q), "correction", *rest)
                else:
                    fn = engine.cached_mummer_screen_partition
                    args = (*common, {name: dict(start=1, end=len(q))}, *rest)
                if mode == "serial":
                    futures.append(fn(*args))
                else:
                    futures.append(
                        execution.submit_part(
                            i, len(q), fn, *args, kind=kind, query_digest=query_sha, tools=tools
                        )
                    )
            results = futures if mode == "serial" else [f.result(timeout=240) for f in futures]
            for i, (path, hit, *_) in enumerate(results):
                assert not hit and engine.valid_mummer_cache(
                    path, path.name, ["result.coords", *engine.MUMMER_LOG_NAMES]
                )
                coords = path / "result.coords"
                rows = (
                    engine.parse_mummer_coords(coords, "step1", "Chr1", len(q), members, lengths)
                    if kind == "full"
                    else results[i][-1]
                )
                assert rows
                log[kind + str(i)] = [path.name, digest(coords), len(rows)]
                # Retain the original receipt and actual coordinate bytes independently
                # of the work tree. Do not normalize paths/headers or seal a retry.
                seal = root / "seals" / mode / kind / path.name
                seal.mkdir(parents=True, exist_ok=False)
                for name in ("cache.json", "result.coords", *engine.MUMMER_LOG_NAMES):
                    shutil.copyfile(path / name, seal / name)
                assert engine.valid_mummer_cache(seal, path.name, ["result.coords", *engine.MUMMER_LOG_NAMES])
    report[mode] = dict(
        seconds=time.monotonic() - began,
        coordinator_cpu=time.process_time() - cpu,
        outputs=log,
        evictions=observed,
        cleaned=clean,
        gate=type(gate).__name__,
        managed_native_cpu_us=getattr(gate, "cpu_us", None),
        evicted_native_cpu_us=getattr(gate, "lost_us", None),
    )
    (root / "canary.json").write_text(json.dumps(report, indent=2))
    print(mode, report[mode], flush=True)
    if mode != "serial":
        assert log == report["serial"]["outputs"]
    if forced:
        assert len(clean) == len(observed) == 1 and observed[0]["tool"] == tools["nucmer"]["resolved"]
    shutil.rmtree(workspace)
