"""Run only inside the isolated ARM allocation; report counter/read costs, not kill latency."""

import json
import math
import os
import re
import socket
import subprocess
import threading
import time
from pathlib import Path

cgroups = Path("/proc/self/cgroup").read_text()
mountinfo = Path("/proc/self/mountinfo").read_text()
Path("self.cgroup").write_text(cgroups)
Path("self.mountinfo").write_text(mountinfo)
(job,) = set(re.findall(r"/batch/container_(\d+)_rg0_", cgroups))
rows = []
for line in cgroups.splitlines():
    _, controllers, member = line.split(":", 2)
    if controllers and "memory" not in controllers.split(","):
        continue
    for entry in mountinfo.splitlines():
        left, right = entry.split(" - ")
        fs, _, opts = right.split()[:3]
        if not (
            (controllers and fs == "cgroup" and "memory" in opts.split(","))
            or (not controllers and fs == "cgroup2")
        ):
            continue
        root, mount = map(Path, left.split()[3:5])
        path = mount / Path(member).relative_to(root)
        while True:
            names = (
                "memory.max memory.current memory.swap.max memory.swap.current memory.events"
                if fs == "cgroup2"
                else "memory.limit_in_bytes memory.usage_in_bytes memory.memsw.limit_in_bytes memory.memsw.usage_in_bytes memory.failcnt"
            )
            rows.append((str(path), [path / n for n in names.split()]))
            if path == mount:
                break
            path = path.parent


def sample():
    def read(f):
        try:
            return f.read_text().strip()
        except OSError as e:
            return {"errno": e.errno}

    return {p: {f.name: read(f) for f in files} for p, files in rows}


start = time.monotonic()
results = {}


def loop(period):
    log = []
    for i in range(96 // period + 1):
        due = start + period * i
        time.sleep(max(0, due - time.monotonic()))
        s = time.monotonic()
        cpu = time.thread_time()
        data = sample()
        end = time.monotonic()
        log.append(
            dict(
                t=s - start,
                late_ms=1000 * (end - due),
                read_ms=1000 * (end - s),
                cpu_ms=1000 * (time.thread_time() - cpu),
                counters=data,
            )
        )
    results[period] = log

    def quant(k, q):
        return sorted(r[k] for r in log)[math.ceil(q * len(log)) - 1]

    print(
        period,
        "n",
        len(log),
        "p95/p99 deadline-to-read ms",
        quant("late_ms", 0.95),
        quant("late_ms", 0.99),
        "read ms",
        quant("read_ms", 0.95),
        quant("read_ms", 0.99),
        "cpu_ms",
        sum(r["cpu_ms"] for r in log),
        flush=True,
    )


threads = [threading.Thread(target=loop, args=(n,)) for n in (2, 5)]
for t in threads:
    t.start()
for i, due in enumerate((0, 32, 64, 96)):
    time.sleep(max(0, start + due - time.monotonic()))
    if i == 0:
        data = bytearray(192 << 20)
        Path("charged.bin").write_bytes(memoryview(data)[: 32 << 20])
    if i == 2:
        del data
        Path("charged.bin").unlink()
    try:
        Path("djob%d.json" % i).write_bytes(subprocess.check_output(["djob", "-ll", "-J", job], timeout=5))
    except (OSError, subprocess.SubprocessError) as e:
        print(str(e))

for t in threads:
    t.join()
Path("probe.json").write_text(
    json.dumps(dict(host=socket.gethostname(), uid=os.getuid(), job=job, samples=results))
)
