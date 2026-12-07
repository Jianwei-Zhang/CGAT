"""Optional, out-of-process resource observation. Never a scientific input.

The lock owner only sends bounded nonblocking datagrams. The collector owns
its journal, monotonic clock, proc snapshots and one disposable disk worker.
The report reader accepts a content-bound projection, never raw display text.
"""

from __future__ import annotations

import bisect
import collections
import csv
import contextlib
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import queue
import re
import secrets
import select
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid

GAP = tuple("gap." + t for t in ("degap", "quartet", "tgsgapcloser", "lrgapcloser"))
TEL = ("tel.telseeker", "tel.teloclip", "tel.telocomp")
LGZ = ("alignment", "q0", "step1", "step2", "step3", "step12", "step23", "lgz_finalize")
UNITS = ("prepare", *LGZ, *GAP, *TEL, "delivery", "other")
TOOLS = ("lgz", *GAP, *TEL)
COLUMNS = "segment t_ms tree_mib cores threads procs workspace_mib scratch_mib".split()
SAMPLE = (
    "tree_rss_bytes swap_bytes cgroup_charge_bytes cgroup_peak_bytes anon_bytes file_bytes "
    "inactive_file_bytes cpu_total_s threads procs"
).split()
ENTRIES = ("full", "prepared_plan", "gap_standalone", "tel_standalone")
FLAGS = "drop scope_partial clock_gap counter_reset observer_in_scope storage_timeout storage_stale missing_boundary retry cache_unknown in_run_shared quota_mismatch pre_delivery budget_limited".split()
QUALITY = ("measured", "estimated", "partial", "unavailable")
STATUS = ("success", "failed", "interrupted", "skipped", "not_requested", "unknown")
EXEC = ("computed", "cache_reused", "mixed", "not_run", "unknown")
ENV_ENUMS = dict(
    architecture=("x86_64", "aarch64", "arm64", "i386", "i686", "ppc64le", "riscv64", "s390x", "amd64"),
    platform=("linux", "darwin", "windows", "freebsd"),
    quota_source=("explicit", "allocation", "cgroup", "combined", "unknown"),
    cpu_meter=("cgroup2_usage", "cpuacct_usage", "proc_waited_estimate", "wait_endpoint", "unavailable"),
    rss_meter=("proc_cgroup_members", "proc_descendants", "unavailable"),
    storage_basis=("allocated", "logical", "unavailable"),
    run_class=("cold_verified", "fresh_unverified", "resume", "fork", "mixed", "unknown"),
    cache_scope=("none_verified", "in_run_shared", "prior_reuse", "mixed", "unknown"),
)
ENV_NUM = "requested_threads effective_cpu_limit memory_limit_gib declared_memory_bytes enforced_memory_bytes".split()
SCHEMA = "cgat.stage-resources.v1"
MAX_INT = 2**53 - 1
MAX_LINE = 16384
MAX_RECORDS = 1_000_000
PROFILE_BYTES = 58000  # strict <60 KiB JSON budget while keeping multi-chr timelines intact
GIB = 1 << 30
MIB = 1 << 20


def encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def utc():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")


def number(value, *, integer=False):
    if type(value) in ((int,) if integer else (float, int)) and 0 <= value <= MAX_INT:
        return value
    return None


def choice(value, choices, default=None):
    return value if isinstance(value, str) and value in choices else default


def canonical(name):
    stem = name.split(":", 1)[0]
    if stem in ("ref", "assign", "chr"):
        return "alignment"
    if stem in ("q0_chr", "q0_evidence", "lgz_prepare", "grt_prepare", "backbone_q0"):
        return "q0"
    if stem == "finalize_evidence":
        return "lgz_finalize"
    if stem in ("package_full", "package_light"):
        return "delivery"
    return choice(re.sub(r"^(grt|lgz)_(?=step)", "", stem), UNITS, "other")


def group(unit):
    if unit in LGZ[2:]:
        return "lgz"
    return unit.split(".")[0]


def _stat(proc, pid):
    fields = (proc / str(pid) / "stat").read_bytes().rsplit(b")", 1)[1].split()
    return (int(fields[1]), int(fields[19]), fields[0], sum(int(v) for v in fields[11:15]), int(fields[17]))


def _counter(path):
    try:
        return number(int(path.read_text()), integer=True)
    except (OSError, ValueError):
        return None


def _pairs(path):
    try:
        return {k: int(v) for k, v in (s.split() for s in path.read_text().splitlines())}
    except (OSError, ValueError):
        return {}


def mounts(proc):
    for line in (proc / "self/mountinfo").read_text().splitlines():
        left, right = line.split(" - ")
        a, b = left.split(), right.split()
        decode = lambda s: Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), s))
        yield int(a[0]), decode(a[3]), decode(a[4]), a[5].split(","), b[0], b[2].split(",")


class Meter:
    def __init__(self, root_pid, observer, proc=Path("/proc"), env=None, scheduler=None):
        from lgz_core import memory_scope, job_headroom

        self.proc, self.root, self.observer = proc, root_pid, observer
        self.start = None
        self.scopes = {}
        self.rss_meter = self.cpu_meter = "unavailable"
        self.memory = self.declared = self.ceiling = None
        self.quota_source = "unknown"
        self.epoch = 0
        self.prior = {}
        if sys.platform != "linux":
            return
        env = os.environ if env is None else env
        try:
            if proc == Path("/proc"):
                # With a mismounted procfs, namespace-local PIDs can identify a
                # different process. Refuse that scope instead of guessing.
                if int(os.readlink(proc / "self")) != os.getpid() or not any(
                    m[2] == proc
                    and m[4] == "proc"
                    and not any(o.startswith("hidepid=") and o != "hidepid=0" for o in m[3] + m[5])
                    for m in mounts(proc)
                ):
                    return
            self.start = _stat(proc, root_pid)[1]
        except (OSError, ValueError, IndexError):
            return
        self.rss_meter, self.cpu_meter = "proc_descendants", "proc_waited_estimate"
        limits = []
        try:
            self.ceiling = len(os.sched_getaffinity(root_pid))
        except (OSError, AttributeError):
            pass
        try:
            cap, source = memory_scope.declared_cap(env, proc)
            if cap:
                limits.append((cap, "explicit" if source == "explicit_limit" else "allocation"))
            if cap and "GPM_JOB_MEMORY_LIMIT_BYTES" in env:
                explicit = int(env["GPM_JOB_MEMORY_LIMIT_BYTES"])
                limits.append((explicit, "explicit"))
                other, _ = memory_scope.declared_cap(
                    {k: v for k, v in env.items() if k != "GPM_JOB_MEMORY_LIMIT_BYTES"}, proc
                )
                if other:
                    limits.append((other, "allocation"))
            # A headroom probe has no grant authority. Do not execute it.
            if not env.get("GPM_JOB_MEMORY_PROBE"):
                _, _, grant = (scheduler or job_headroom.scheduler_headroom)(include_limit=True)
                if number(grant) and grant > 0:
                    limits.append((grant, "allocation"))
        except (ValueError, OSError, KeyError, AttributeError):
            pass
        self.declared = min((n for n, _ in limits), default=None)
        try:
            memberships = list(memory_scope.memberships(proc / "self/cgroup"))
            for v2, member in memberships:
                for mount, leaf, _ in memory_scope.mount_scope(proc, v2, member):
                    self._scope("memory", v2, member, leaf, mount)
                    if v2:
                        self._scope("cpu", True, member, leaf, mount)
            for line in (proc / "self/cgroup").read_text().splitlines():
                _, ctrl, member = line.split(":", 2)
                if "cpuacct" not in ctrl.split(",") and "cpu" not in ctrl.split(","):
                    continue
                for _, base, mount, _, fs, opts in mounts(proc):
                    path = Path(member)
                    if fs == "cgroup" and ".." not in path.parts and path.is_relative_to(base):
                        for c in ("cpuacct", "cpu"):
                            if c in ctrl.split(",") and c in opts:
                                self._scope(c, False, member, mount / path.relative_to(base), mount)
        except (OSError, ValueError, IndexError):
            pass
        if self.memory:
            limits.append((self.memory, "cgroup"))
        sources = {s for _, s in limits}
        self.quota_source = "combined" if len(sources) > 1 else next(iter(sources), "unknown")

    def _scope(self, ctrl, v2, member, leaf, mount):
        # A finite ancestor is a ceiling, not metering authority. Counters
        # require a non-root subtree and a separately checked member census.
        for path in (leaf, *leaf.parents):
            if ctrl == "memory" and member != "/":
                n = _counter(path / ("memory.max" if v2 else "memory.limit_in_bytes"))
                if n and n < 1 << 60:
                    self.memory = min(self.memory or n, n)
            elif ctrl == "cpu":
                try:
                    if v2:
                        quota, period = map(int, (path / "cpu.max").read_text().split())
                    else:
                        quota, period = (
                            _counter(path / "cpu.cfs_quota_us"),
                            _counter(path / "cpu.cfs_period_us"),
                        )
                    if quota and period and quota > 0:
                        self.ceiling = min(self.ceiling or quota / period, quota / period)
                except (OSError, ValueError):
                    pass
            if path == mount:
                break
        if member != "/" and leaf != mount and (v2 or ctrl != "cpu"):
            st = leaf.stat()
            self.scopes[ctrl] = (v2, leaf, (st.st_dev, st.st_ino))

    def _members(self, scope, allowed):
        v2, path, identity = scope
        st = path.stat()
        if identity != (st.st_dev, st.st_ino):
            return False
        members = set()
        for home, dirs, _ in os.walk(path, onerror=lambda e: (_ for _ in ()).throw(e)):
            members.update(map(int, (Path(home) / "cgroup.procs").read_text().split()))
            if not members <= allowed:
                return False
        return self.root in members and self.observer in members and members == allowed

    def sample(self):
        result = dict.fromkeys(SAMPLE)
        result.update(attempt=None, scope_id="tree", meter_epoch=self.epoch, quality="unavailable")
        if self.start is None:
            return result
        proc = self.proc
        try:
            rows = {}
            partial = False
            for p in proc.iterdir():
                if not p.name.isdecimal():
                    continue
                try:
                    rows[int(p.name)] = _stat(proc, int(p.name))
                except (FileNotFoundError, ProcessLookupError):
                    continue
                except (ValueError, PermissionError, IndexError):
                    partial = True
            if rows[self.root][1] != self.start:
                return result
            children = collections.defaultdict(list)
            for pid, row in rows.items():
                children[row[0]].append(pid)

            def subtree(pid):
                selected = set()
                pending = [pid]
                while pending:
                    node = pending.pop()
                    if node in selected:
                        continue
                    selected.add(node)
                    pending.extend(children[node])
                return selected

            all_pids = subtree(self.root)
            owned = all_pids - subtree(self.observer)
            # An observed child still alive but no longer in the tree is an
            # escape, not a drop in workload CPU. Invalidate this epoch.
            if any(p in rows and rows[p][1] == key and p not in owned for p, key in self.prior.items()):
                self.epoch += 1
                self.start = None
                return result
            self.prior = {p: rows[p][1] for p in owned}
            rss = ticks = threads = procs = 0
            for pid in owned:
                parent, key, state, cpu, n = rows[pid]
                ticks += cpu
                if state != b"Z":
                    resident = None
                    try:
                        m_pss = re.search(
                            r"^Pss:\s+(\d+) kB$", (proc / str(pid) / "smaps_rollup").read_text(), re.M
                        )
                        if m_pss:
                            resident = int(m_pss[1]) * 1024
                    except OSError:
                        pass
                    if resident is None:
                        try:
                            resident = int((proc / str(pid) / "statm").read_text().split()[1]) * os.sysconf(
                                "SC_PAGE_SIZE"
                            )
                        except (FileNotFoundError, ValueError, IndexError):
                            resident = (
                                int(
                                    re.search(
                                        r"^VmRSS:\s+(\d+) kB$", (proc / str(pid) / "status").read_text(), re.M
                                    )[1]
                                )
                                * 1024
                            )
                    rss += resident
                    procs += 1
                    threads += n
                if _stat(proc, pid)[:2] != (parent, key):
                    return result
            if partial:
                return dict(result, quality="partial")
            result.update(
                tree_rss_bytes=rss,
                cpu_total_s=ticks / os.sysconf("SC_CLK_TCK"),
                threads=threads,
                procs=procs,
                quality="estimated",
            )
            # Only compare independently visible scopes in the same PID namespace.
            try:
                valid_ns = bool(self.scopes) and os.path.samestat(
                    (proc / "self/ns/pid").stat(), (proc / "1/ns/pid").stat()
                )
            except OSError:
                valid_ns = False  # descendant meter does not require a job cgroup
            for ctrl, scope in list(self.scopes.items()):
                if not valid_ns or not self._members(scope, all_pids):
                    del self.scopes[ctrl]
                    continue
                v2, leaf, _ = scope
                if ctrl == "memory":
                    stats = _pairs(leaf / "memory.stat")
                    prefix = "" if v2 else "total_"
                    values = dict(
                        cgroup_charge_bytes=_counter(
                            leaf / ("memory.current" if v2 else "memory.usage_in_bytes")
                        ),
                        cgroup_peak_bytes=_counter(
                            leaf / ("memory.peak" if v2 else "memory.max_usage_in_bytes")
                        ),
                        anon_bytes=stats.get(prefix + ("anon" if v2 else "rss")),
                        file_bytes=stats.get(prefix + ("file" if v2 else "cache")),
                        inactive_file_bytes=stats.get(prefix + "inactive_file"),
                        swap_bytes=_counter(leaf / "memory.swap.current") if v2 else stats.get("total_swap"),
                    )
                    if not v2 and values["swap_bytes"] is None:
                        charge = values["cgroup_charge_bytes"]
                        memsw = _counter(leaf / "memory.memsw.usage_in_bytes")
                        if None not in (memsw, charge) and memsw >= charge:
                            values["swap_bytes"] = memsw - charge
                    if self._members(scope, all_pids):
                        result.update(values)
                        self.rss_meter = "proc_cgroup_members"
                else:
                    counter = (
                        _pairs(leaf / "cpu.stat").get("usage_usec")
                        if v2
                        else _counter(leaf / "cpuacct.usage")
                    )
                    if counter is not None and self._members(scope, all_pids):
                        result.update(
                            scope_id="cg2" if v2 else "cpuacct",
                            cpu_total_s=counter / (1e6 if v2 else 1e9),
                            quality="measured",
                        )
            if not any(k == "memory" for k in self.scopes):
                self.rss_meter = "proc_descendants"
            self.cpu_meter = {
                "tree": "proc_waited_estimate",
                "cg2": "cgroup2_usage",
                "cpuacct": "cpuacct_usage",
            }[result["scope_id"]]
        except (OSError, KeyError, ValueError, IndexError, TypeError):
            return dict(result, quality="partial")
        return result


DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


@contextlib.contextmanager
def directory(path, create_below=None):
    """Pin every path component. Never traverse a redirected ancestor."""
    path = Path(path).absolute()
    if ".." in path.parts:
        raise ValueError("unsafe directory")
    fd = os.open(path.anchor, DIR_FLAGS)
    try:
        for i, name in enumerate(path.parts[1:], 1):
            if create_below is not None and i >= len(create_below.parts):
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            nxt = os.open(name, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nxt
        yield fd
    finally:
        os.close(fd)


def read_file(path, limit):
    with directory(path.parent) as fd:
        f = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(f, "rb") as stream:
            st = os.fstat(f)
            if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
                raise ValueError("invalid file")
            data = stream.read(limit + 1)
            if len(data) > limit:
                raise ValueError("file too large")
            return data


def atomic(fd, name, data):
    tmp = "." + uuid.uuid4().hex
    f = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd)
    try:
        with os.fdopen(f, "wb") as out:
            if isinstance(data, bytes):
                out.write(data)
            else:
                out.writelines(data)
        os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp, dir_fd=fd)


def storage(workspace, scratch=None, *, proc=Path("/proc"), exclude=(), deadline=None, logical=False):
    """Each result is one paired scan. Never count an incomplete traversal."""
    deadline = time.monotonic() + 1.5 if deadline is None else deadline
    table = list(mounts(proc))
    roots = {m for _, _, m, *_ in table}
    skip = {workspace / ".runtime/metrics", workspace / ".runtime/prepared", workspace / ".lib", *exclude}
    seen = set()
    entries = 0
    basis = "logical" if logical or not hasattr(os.stat_result, "st_blocks") else "allocated"

    def scan(path):
        if path is None:
            return 0
        enclosing = [r for r in table if path.is_relative_to(r[2])]
        if not enclosing:
            raise ValueError("unknown mount")
        # Stacked mounts (e.g., autofs + dpc/lustre/gpfs/nfs at the same mountpoint)
        # appear in stack order in mountinfo; the topmost (last) entry owns the fd.
        mount = max(enumerate(enclosing), key=lambda pair: (len(pair[1][2].parts), pair[0]))[1]
        if "ro" in mount[3]:
            raise ValueError("unowned or read-only root")

        def walk(fd, p, depth):
            nonlocal entries
            total = 0
            if proc == Path("/proc"):
                # Recheck the pinned fd itself: a same-device bind can appear
                # after mountinfo was read. Never descend through the new mount.
                info = (proc / "self/fdinfo" / str(fd)).read_text()
                mid = re.search(r"^mnt_id:\s*(\d+)$", info, re.M)
                if not mid or int(mid[1]) != mount[0]:
                    raise ValueError("mount changed during scan")
            if depth > 48:
                raise ValueError("directory depth limit")
            with os.scandir(fd) as files:
                for item in files:
                    entries += 1
                    if entries > 200000 or time.monotonic() >= deadline:
                        raise TimeoutError
                    child = p / item.name
                    if child in roots or child in skip:
                        continue
                    st = item.stat(follow_symlinks=False)
                    if stat.S_ISDIR(st.st_mode):
                        f = os.open(item.name, DIR_FLAGS, dir_fd=fd)
                        try:
                            total += walk(f, child, depth + 1)
                        finally:
                            os.close(f)
                    elif stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) not in seen:
                        seen.add((st.st_dev, st.st_ino))
                        total += st.st_size if basis == "logical" else st.st_blocks * 512
            return total

        with directory(path) as fd:
            return walk(fd, path, 0)

    try:
        s = scan(scratch)
    except FileNotFoundError:
        if scratch is None or scratch.exists():
            raise
        s = 0
    if scratch:
        skip.add(scratch)
    w = scan(workspace)
    if time.monotonic() > deadline:
        raise TimeoutError
    return w, s, basis


class DiskWorker:
    """A stuck syscall consumes at most one daemon worker, never a join."""

    def __init__(self, scan, clock=time.monotonic_ns, timeout_ns=1_500_000_000):
        self.scan, self.clock, self.timeout_ns = scan, clock, int(timeout_ns)
        self.results = queue.SimpleQueue()
        self.running = False
        self.expired = False

    def request(self):
        if self.running:
            return
        self.start = self.clock()
        self.running = True
        self.expired = False

        def work():
            try:
                value = self.scan()
            except Exception:
                value = None
            self.results.put((self.clock(), value))

        threading.Thread(target=work, daemon=True).start()

    def poll(self):
        if not self.running:
            return None
        now = self.clock()
        try:
            end, value = self.results.get_nowait()
            self.running = False
        except queue.Empty:
            if now - self.start < self.timeout_ns or self.expired:
                return None
            end, value = self.start + self.timeout_ns, None
        if self.expired:
            return None
        if end - self.start >= self.timeout_ns:
            self.expired = True
            value = None
        w, s, b = value or (None, None, "unavailable")
        return dict(
            attempt=None,
            scan_start_ns=self.start,
            scan_end_ns=end,
            workspace_bytes=w,
            scratch_bytes=s,
            basis=b,
            quality="measured" if value else "unavailable",
        )


def _extrema(rows, indices):
    out = set()
    for c in range(2, 9):

        def val(i):
            row = rows[i]
            return row[c] if c < 8 else (row[6] + row[7] if None not in row[6:] else None)

        found = [i for i in indices if val(i) is not None]
        if found:
            out.update((min(found, key=val), max(found, key=val)))
    return out


def reduce_rows(rows, bands, limit=480, accept=lambda candidate: True):
    """Select on unrounded observations. None means mandatory data won't fit."""
    if len(rows) <= limit and accept(rows):
        return rows
    # Range extrema index. Re-scanning a several-day stream for every candidate
    # bucket count would make live close/projection needlessly expensive.
    tracks = [[r[c] for r in rows] for c in range(2, 8)]
    tracks.append([a + b if None not in (a, b) else None for a, b in zip(tracks[-2], tracks[-1])])
    block = 64

    def extreme(track, ids):
        pairs = [(track[i], i) for i in ids if track[i] is not None]
        if not pairs:
            return ()
        return min(pairs)[1], max(pairs, key=lambda p: (p[0], -p[1]))[1]

    levels = []
    for track in tracks:
        level = [extreme(track, range(a, min(len(rows), a + block))) for a in range(0, len(rows), block)]
        table = [level]
        step = 1
        while 2 * step <= len(table[0]):
            level = [extreme(track, level[i] + level[i + step]) for i in range(len(level) - step)]
            table.append(level)
            step *= 2
        levels.append(table)

    def indexed(a, b):
        if a >= b:
            return set()
        first = (a + block - 1) // block
        end = b // block
        out = set()
        if first >= end:
            return _extrema(rows, range(a, b))
        power = (end - first).bit_length() - 1
        edge = list(range(a, first * block)) + list(range(end * block, b))
        for track, table in zip(tracks, levels):
            out.update(
                extreme(track, edge + list(table[power][first]) + list(table[power][end - (1 << power)]))
            )
        return out

    groups = collections.defaultdict(list)
    for i, r in enumerate(rows):
        groups[r[0]].append(i)
    mandatory = set()
    spans = []
    for seg, idx in groups.items():
        times = [rows[i][1] for i in idx]
        first, last = times[0], times[-1]
        spans.append((seg, idx, times, first, last))
        mandatory.update((idx[0], idx[-1]))
        transitions = {b[k] * 1000 for b in bands if b["segment"] == seg for k in ("start_s", "end_s")}
        ranges = [0, len(idx)]
        for t in sorted(transitions):
            pos = bisect.bisect_left(times, t)
            ranges.append(pos)
            mandatory.update(idx[max(0, pos - 1) : min(len(idx), pos + 1)])
        bounds = sorted(set(ranges))
        for a, b in zip(bounds, bounds[1:]):
            mandatory.update(indexed(idx[0] + a, idx[0] + b))
        available = {track: [i for i in idx if rows[i][track] is not None] for track in (2, 3, 6)}
        for j, i in enumerate(idx):
            if all(v is None for v in rows[i][2:]):
                mandatory.update(idx[max(0, j - 1) : j + 2])
                # A disk track may last have been observed many CPU ticks ago.
                for track in (2, 3, 6):
                    good = available[track]
                    at = bisect.bisect_left(good, i)
                    mandatory.update(good[max(at - 1, 0) : at + 1])
    if len(mandatory) > limit or not accept([rows[i] for i in sorted(mandatory)]):
        # On real multi-chromosome runs (40-100 bands + transient partial ticks),
        # band-interior extrema and separator neighbors can exceed the byte cap.
        # Fall back cleanly to segment endpoints + global extrema (+ gap markers)
        # before giving up with a zero-row budget_limited wipeout.
        minimal = set()
        core = set()
        for seg, idx, _times, _first, _last in spans:
            seg_min = {idx[0], idx[-1]} | indexed(idx[0], idx[0] + len(idx))
            minimal.update(seg_min)
            core.update(seg_min)
            for i in idx:
                if all(v is None for v in rows[i][2:]):
                    core.add(i)
        if len(core) <= limit and accept([rows[i] for i in sorted(core)]):
            mandatory = core
        elif len(minimal) <= limit and accept([rows[i] for i in sorted(minimal)]):
            mandatory = minimal
        else:
            return None
    total = sum(last - first for _, _, _, first, last in spans) or 1
    # Bucket unions are not monotone in B. A binary search can lose extrema.
    for B in range(limit, -1, -1):
        shares = [B * (last - first) / total for _, _, _, first, last in spans]
        counts = [int(v) for v in shares]
        for j in sorted(range(len(spans)), key=lambda i: (counts[i] - shares[i], i))[: B - sum(counts)]:
            counts[j] += 1
        keep = mandatory.copy()
        for (_, idx, times, first, last), count in zip(spans, counts):
            if not count:
                continue
            a = 0
            for j in range(1, count + 1):
                b = bisect.bisect_left(times, first + (last - first) * j / count) if j < count else len(idx)
                keep.update(indexed(idx[0] + a, idx[0] + b))
                a = b
                if len(keep) > limit:
                    break
            if len(keep) > limit:
                break
        if len(keep) <= limit:
            candidate = [rows[i] for i in sorted(keep)]
            if accept(candidate):
                return candidate
    return None


def _environment(env):
    return {
        **{k: choice(env.get(k), v) for k, v in ENV_ENUMS.items()},
        **{
            k: number(env.get(k), integer=k not in ("effective_cpu_limit", "memory_limit_gib"))
            for k in ENV_NUM
        },
    }


def _anchor(s):
    if not isinstance(s, str) or not re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)", s
    ):
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _peak(old, v):
    return old if v is None else v if old is None else max(old, v)


def _union(intervals):
    wall = 0
    stop = None
    for a, b in sorted(intervals):
        wall += max(0, b - max(a, stop if stop is not None else a))
        stop = max(stop or b, b)
    return wall


def project(shards, cutoff, *, limit=480, budget=PROFILE_BYTES, planned=()):
    """Compute totals before rounding/reduction. Exclusive attribution only."""
    summary = dict.fromkeys(
        (
            "wall_s elapsed_span_s cpu_s avg_cores peak_cores cpu_util_pct tree_peak_bytes tree_peak_pct "
            "single_max_rss_bytes storage_peak_bytes scratch_peak_bytes delivery_full_bytes delivery_light_bytes delivery_bytes"
        ).split()
    )
    summary.update(rss_covered_s=0.0, cpu_covered_s=0.0, disk_scans=0, stage_share_s={})
    flags = {"cache_unknown"}
    invs = []
    segments = []
    bands = []
    rows = []
    metrics = {}
    expected = set(planned)
    measured = set()
    executed = set()
    toolrows = {
        t: dict(
            id=t,
            wall_s=None,
            cpu_s=None,
            tree_peak_bytes=None,
            storage_peak_bytes=None,
            quality="unavailable",
            flags=[],
        )
        for t in TOOLS
    }
    if not shards:
        raise ValueError("no selected invocation")
    cpu_sum = wall = 0.0
    complete = True
    attempt_count = 0
    times = []
    for records in shards:
        if not records or records[0]["kind"] != "open":
            raise ValueError("missing opening boundary")
        op = records[0]["payload"]
        en = records[-1]["payload"] if records[-1]["kind"] == "close" else {}
        start = _anchor(op["started_utc"])
        end = _anchor(en.get("ended_utc"))
        if any(r["mono_ns"] < records[0]["mono_ns"] for r in records):
            raise ValueError("time precedes invocation")
        times.append((start, end))
    elapsed = all(a and b and b >= a and (i == 0 or times[i - 1][1] <= a) for i, (a, b) in enumerate(times))
    if elapsed:
        elapsed = all(
            abs((b - a).total_seconds() - (rs[-1]["mono_ns"] - rs[0]["mono_ns"]) / 1e9) < 1.0
            for (a, b), rs in zip(times, shards)
        )
    if not elapsed and (len(shards) > 1 or any(a and b and b < a for a, b in times)):
        flags.add("clock_gap")
    for seg, records in enumerate(shards):
        if records[-1]["kind"] == "close":
            cutoff_ns = records[-1]["mono_ns"]
            # Queued boundary processing can finish after science shutdown.
            records = [r for r in records if r["kind"] not in ("sample", "disk") or r["mono_ns"] <= cutoff_ns]
        iid = f"i{seg + 1}"
        first = records[0]
        op = first["payload"]
        env = _environment(op["env"])
        start = first["mono_ns"]
        en = records[-1]["payload"] if records[-1]["kind"] == "close" else {}
        offset = (times[seg][0] - times[0][0]).total_seconds() if elapsed else wall
        duration = (max(r["mono_ns"] for r in records) - start) / 1e9
        wall += duration
        invs.append(
            dict(
                env,
                id=iid,
                entry=choice(op["entry"], ENTRIES),
                started_utc=op["started_utc"] if times[seg][0] else None,
                ended_utc=en.get("ended_utc") if times[seg][1] else None,
            )
        )
        partial = any(r["seq"] != i for i, r in enumerate(shards[seg])) or bool(en.get("dropped"))
        if partial:
            flags.add("drop")
        if not en:
            flags.add("missing_boundary")
            partial = True
        segrow = dict(
            id=seg,
            inv_id=iid,
            start_s=offset,
            end_s=offset + duration,
            axis="elapsed" if elapsed else "active_concatenated",
            quality="partial" if partial else "estimated",
        )
        segments.append(segrow)
        ordered = sorted(records, key=lambda r: (r["mono_ns"], r["seq"]))
        attempts = {}
        active = {}
        prev_t = offset
        prev_cpu = None
        last_disk = None
        scan_basis = None
        intervals = collections.defaultdict(list)
        cpu_by_tool = collections.defaultdict(float)
        cov_by_tool = collections.defaultdict(float)
        prior_sum = cpu_sum
        endpoints = []
        last_boundary_ns = start
        boundary_epoch = 0
        seg_cov = 0.0
        cpu_basis = set()
        stats = collections.defaultdict(lambda: [None, None, None, 0.0, 0.0])
        seen = set()
        endings = {r["payload"]["attempt"]: r["payload"] for r in records if r["kind"] == "end"}
        parents = {
            r["payload"]["attempt"]: r["payload"]["parent_attempt"] for r in records if r["kind"] == "begin"
        }

        def leaves():
            nested = {parents[a] for a in active}
            raw = [a for a in active if a not in nested and endings.get(a, {}).get("execution") != "not_run"]
            return [a for a in raw if active[a] != "other"] or raw

        shared_attempts = set()

        def scope():
            units = {active[a] for a in leaves()} or {"other"}
            gs = {group(u) for u in units}
            return (
                next(iter(gs)) if len(gs) == 1 else "parallel",
                next(iter(units)) if len(units) == 1 else None,
            )

        def tool_scope():
            units = {active[a] for a in leaves()} - {"other"}
            if units and units.issubset(LGZ):
                return "lgz"
            if len(units) == 1 and next(iter(units)) in TOOLS:
                if any(
                    endings.get(a, {}).get("execution") not in ("cache_reused", "not_run") for a in leaves()
                ):
                    return next(iter(units))

        def _push_gap():
            if rows and any(v is not None for v in rows[-1][2:]):
                rows.append([seg, t * 1000, *([None] * 6)])

        for rec in ordered:
            t = offset + (rec["mono_ns"] - start) / 1e9
            p = rec["payload"]
            k = rec["kind"]
            g, u = scope()
            tool = tool_scope()
            if t > prev_t:
                concurrent = leaves()
                if len(concurrent) > 1:
                    shared_attempts.update(concurrent)
                shares = summary["stage_share_s"]
                shares[g] = shares.get(g, 0) + t - prev_t
                if (
                    bands
                    and bands[-1]["segment"] == seg
                    and (bands[-1]["group"], bands[-1]["unit_id"]) == (g, u)
                ):
                    bands[-1]["end_s"] = t
                else:
                    bands.append(dict(segment=seg, start_s=prev_t, end_s=t, group=g, unit_id=u))
                if tool:
                    intervals[tool].append((prev_t, t))
            prev_t = t
            if k == "begin":
                a = p["attempt"]
                unit = choice(p["unit_id"], UNITS)
                if not unit or a in attempts:
                    raise ValueError("invalid begin")
                active[a] = unit
                attempt_count += 1
                last_boundary_ns = rec["mono_ns"]
                boundary_epoch += 1
                row = dict.fromkeys(
                    "end_s wall_s cpu_s avg_cores peak_cores tree_peak_bytes single_max_rss_bytes storage_peak_bytes scratch_peak_bytes delivery_bytes".split()
                )
                row.update(
                    attempt_id=f"a{attempt_count}",
                    inv_id=iid,
                    segment=seg,
                    group=group(unit),
                    status="unknown",
                    execution="unknown",
                    product="none",
                    start_s=t,
                    rss_meter=env["rss_meter"],
                    cpu_meter=env["cpu_meter"],
                    quality="unavailable",
                    flags=[],
                )
                attempts[a] = row
                metrics.setdefault(unit, []).append(row)
                if (
                    unit in seen
                    and not any(v == unit for key, v in active.items() if key != a)
                    and unit in (*GAP, *TEL)
                ):
                    flags.add("retry")
                    row["flags"].append("retry")
                seen.add(unit)
            elif k == "end":
                a = p["attempt"]
                unit = active.pop(a, None)
                last_boundary_ns = rec["mono_ns"]
                boundary_epoch += 1
                if not unit:
                    flags.add("missing_boundary")
                    partial = True
                    continue
                r = attempts[a]
                status = choice(p.get("status"), STATUS, "unknown")
                execution = choice(p.get("execution"), EXEC, "unknown")
                if status != "not_requested":
                    expected.add(unit)
                if execution in ("computed", "mixed"):
                    executed.add(unit)
                rss = number(p.get("single_max_rss_bytes"), integer=True)
                cpu = number(p.get("wait_cpu_s"))
                s = stats[a]
                span = t - r["start_s"]
                if cpu is not None:
                    r["cpu_meter"] = "wait_endpoint"
                elif span and abs(s[4] - span) < 1e-7:
                    cpu = s[3]
                if (execution != "not_run" and a not in shared_attempts
                        and (cpu is not None or s[4] > 0) and r["tree_peak_bytes"] is not None):
                    measured.add(unit)
                r.update(
                    status=status,
                    execution=execution,
                    end_s=t,
                    wall_s=span,
                    cpu_s=cpu,
                    avg_cores=cpu / span if cpu is not None and span else None,
                    single_max_rss_bytes=rss,
                    quality="estimated"
                    if cpu is not None and r["tree_peak_bytes"] is not None
                    else "partial",
                )
                if a in shared_attempts:
                    # Allocation-wide samples cannot measure the peak of an individual
                    # overlapping leaf. Only an independent wait endpoint can supply CPU.
                    r.update(tree_peak_bytes=None, peak_cores=None, quality="partial")
                    r["flags"].append("scope_partial")
                    if p.get("wait_cpu_s") is None:
                        r.update(cpu_s=None, avg_cores=None)
                if status == "not_requested" or (execution == "not_run" and unit in (*GAP, *TEL)):
                    r.update(
                        start_s=None,
                        end_s=None,
                        wall_s=None,
                        cpu_s=None,
                        avg_cores=None,
                        peak_cores=None, tree_peak_bytes=None, single_max_rss_bytes=None,
                        quality="unavailable",
                    )
                summary["single_max_rss_bytes"] = _peak(summary["single_max_rss_bytes"], rss)
            elif k == "sample":
                if p.get("scope_id") == "owner_endpoint":
                    if number(p.get("cpu_total_s")) is not None:
                        endpoints.append((rec["mono_ns"], p["cpu_total_s"]))
                    continue
                rss = number(p.get("tree_rss_bytes"), integer=True)
                cpu = number(p.get("cpu_total_s"))
                cores = None
                key = (p.get("scope_id"), p.get("meter_epoch"))
                if any(p.get(k) is not None and number(p[k]) is None for k in SAMPLE):
                    flags.add("scope_partial")
                if p["quality"] not in ("estimated", "measured"):
                    rss = cpu = None
                    flags.add("scope_partial")
                if key[0] in ("cg2", "cpuacct"):
                    flags.add("observer_in_scope")
                if prev_cpu:
                    pt, pc, pr, pk, pe = prev_cpu
                    delta = t - pt
                    if 0 < delta <= 10 and key == pk and rss is not None and pr is not None:
                        summary["rss_covered_s"] += delta
                    if 0 < delta <= 10 and key == pk and None not in (cpu, pc) and cpu >= pc:
                        used = cpu - pc
                        cores = used / delta
                        cpu_sum += used
                        seg_cov += delta
                        cpu_basis.add(key)
                        if pe == boundary_epoch:
                            if tool:
                                cpu_by_tool[tool] += used
                                cov_by_tool[tool] += delta
                            for a in leaves() if len(leaves()) == 1 else ():
                                stats[a][3] += used
                                stats[a][4] += delta
                                attempts[a]["peak_cores"] = _peak(attempts[a]["peak_cores"], cores)
                    elif delta > 10 or pk != key or None in (cpu, pc) or cpu < pc:
                        flags.add(
                            "counter_reset"
                            if pk != key or None not in (cpu, pc) and cpu < pc
                            else "scope_partial"
                        )
                        _push_gap()
                prev_cpu = (t, cpu, rss, key, boundary_epoch)
                summary["tree_peak_bytes"] = _peak(summary["tree_peak_bytes"], rss)
                summary["peak_cores"] = _peak(summary["peak_cores"], cores)
                if tool:
                    toolrows[tool]["tree_peak_bytes"] = _peak(toolrows[tool]["tree_peak_bytes"], rss)
                if len(leaves()) == 1:
                    r = attempts[leaves()[0]]
                    r["tree_peak_bytes"] = _peak(r["tree_peak_bytes"], rss)
                sample_row = [
                    seg,
                    t * 1000,
                    None if rss is None else rss / MIB,
                    cores,
                    number(p.get("threads"), integer=True),
                    number(p.get("procs"), integer=True),
                    None,
                    None,
                ]
                if any(v is not None for v in sample_row[2:]):
                    rows.append(sample_row)
                else:
                    _push_gap()
            elif k == "disk":
                w, s = (number(p.get(n + "_bytes"), integer=True) for n in ("workspace", "scratch"))
                basis = choice(p.get("basis"), ("allocated", "logical"))
                if None in (w, s, basis) or p["quality"] != "measured" or scan_basis not in (None, basis):
                    flags.add("storage_timeout")
                    if last_disk is not None:
                        _push_gap()
                    continue
                if last_disk is not None and t - last_disk > 120:
                    flags.add("storage_stale")
                    _push_gap()
                scan_basis = basis
                last_disk = t
                summary["disk_scans"] += 1
                invs[-1]["storage_basis"] = basis
                if number(w + s, integer=True) is None:
                    flags.add("scope_partial")
                    continue
                summary["storage_peak_bytes"] = _peak(summary["storage_peak_bytes"], w + s)
                summary["scratch_peak_bytes"] = _peak(summary["scratch_peak_bytes"], s)
                paired_with_phase = p["scan_start_ns"] >= last_boundary_ns
                if tool and paired_with_phase:
                    toolrows[tool]["storage_peak_bytes"] = _peak(toolrows[tool]["storage_peak_bytes"], w + s)
                if len(leaves()) == 1 and paired_with_phase:
                    r = attempts[leaves()[0]]
                    r["storage_peak_bytes"] = _peak(r["storage_peak_bytes"], w + s)
                    r["scratch_peak_bytes"] = _peak(r["scratch_peak_bytes"], s)
                rows.append([seg, t * 1000, None, None, None, None, w / MIB, s / MIB])
            elif k == "delivery" and cutoff == "final" and seg == len(shards) - 1:
                f, l = number(p["full_bytes"], integer=True), number(p["light_bytes"], integer=True)
                summary.update(
                    delivery_full_bytes=f,
                    delivery_light_bytes=l,
                    delivery_bytes=number(f + l) if None not in (f, l) else None,
                )
        evidence = {v for p in endings.values() for v in p.get("cache_evidence", [])}
        if "in_run_hit" in evidence:
            flags.add("in_run_shared")
        if "in_run_hit" in evidence and "prior_hit" in evidence:
            invs[-1]["cache_scope"] = "mixed"
        elif "prior_hit" in evidence:
            invs[-1]["cache_scope"] = "prior_reuse"
        elif "in_run_hit" in evidence:
            invs[-1]["cache_scope"] = "in_run_shared"
        if any(p.get("origin_ref") == "frozen_baseline" for p in endings.values()):
            invs[-1]["run_class"] = "fork"
        if active:
            segrow["quality"] = "partial"
            flags.add("missing_boundary")
            partial = True
        for a, unit in active.items():
            expected.add(unit)
            attempts[a]["flags"].append("missing_boundary")
            if a in shared_attempts:
                attempts[a].update(tree_peak_bytes=None, peak_cores=None)
                attempts[a]["flags"].append("scope_partial")
        summary["cpu_covered_s"] += seg_cov
        exact_window = not partial and abs(duration - seg_cov) < 1e-7 and len(cpu_basis) == 1
        if (
            not exact_window
            and len(endpoints) == 2
            and endpoints[0][0] == start
            and endpoints[1][0] == records[-1]["mono_ns"]
            and endpoints[1][1] >= endpoints[0][1]
            and en.get("status") == "success"
        ):
            # Reconcile totals, never fabricate per-tick deltas from wait endpoints.
            cpu_sum = prior_sum + endpoints[1][1] - endpoints[0][1]
            exact_window = True
        complete &= exact_window
        for tool, spans in intervals.items():
            r = toolrows[tool]
            duration_t = _union(spans)
            r["wall_s"] = (r["wall_s"] or 0) + duration_t
            r["quality"] = "partial"
            if abs(cov_by_tool[tool] - duration_t) < 1e-7:
                r["cpu_s"] = (r["cpu_s"] or 0) + cpu_by_tool[tool]
    env = {k: (invs[0][k] if all(i[k] == invs[0][k] for i in invs) else None) for k in (*ENV_ENUMS, *ENV_NUM)}
    env["invocations"] = invs
    if cutoff == "pre_delivery":
        flags.add("pre_delivery")
    if complete and wall:
        summary.update(cpu_s=cpu_sum, avg_cores=cpu_sum / wall)
        if (
            env["requested_threads"]
            and env["effective_cpu_limit"]
            and len({i["memory_limit_gib"] for i in invs}) == 1
        ):
            summary["cpu_util_pct"] = 100 * cpu_sum / wall / env["requested_threads"]
    if env["memory_limit_gib"] and summary["tree_peak_bytes"] is not None:
        summary["tree_peak_pct"] = 100 * summary["tree_peak_bytes"] / (env["memory_limit_gib"] * GIB)
    if len({i["memory_limit_gib"] for i in invs}) > 1:
        flags.add("quota_mismatch")
    summary.update(
        wall_s=wall,
        elapsed_span_s=(times[-1][1] - times[0][0]).total_seconds() if elapsed else None,
        expected_units=len(expected),
        executed_units=len(executed),
        measured_units=len(measured),
    )
    profile = dict(
        version=1,
        cutoff=cutoff,
        environment=env,
        summary=summary,
        segments=segments,
        bands=bands,
        series=dict(columns=COLUMNS, rows=[]),
        unit_metrics=metrics,
        tool_comparison=list(toolrows.values()),
        flags=sorted(flags),
    )
    for tool in (*GAP, *TEL):
        attempts = metrics.get(tool, [])
        r = toolrows[tool]
        if attempts and all(a["execution"] in ("cache_reused", "not_run") for a in attempts):
            r.update(
                wall_s=None, cpu_s=None, tree_peak_bytes=None, storage_peak_bytes=None, quality="unavailable"
            )
        else:
            current = [
                a
                for a in attempts
                if a["execution"] not in ("cache_reused", "not_run") and a["end_s"] is not None
            ]
            if current:
                r["wall_s"] = _union([(a["start_s"], a["end_s"]) for a in current])
                r["quality"] = "partial"
                if (
                    all(a["cpu_s"] is not None for a in current)
                    and abs(r["wall_s"] - sum(a["wall_s"] for a in current)) < 1e-7
                ):
                    r["cpu_s"] = sum(a["cpu_s"] for a in current)
            if any("scope_partial" in a["flags"] for a in attempts):
                r.update(tree_peak_bytes=None, quality="partial")
                r["flags"].append("scope_partial")
                if any(a["cpu_s"] is None for a in attempts if a["execution"] not in ("not_run", "cache_reused")):
                    r["cpu_s"] = None
            if sum(a["status"] not in ("not_requested", "skipped") for a in attempts) > 1:
                r["flags"].append("retry")
                flags.add("retry")
    for b in bands:
        for fk in ("start_s", "end_s"):
            if isinstance(b.get(fk), float):
                b[fk] = round(b[fk], 3)
    for attempts_list in metrics.values():
        for a in attempts_list:
            for fk in ("start_s", "end_s", "wall_s", "cpu_s", "avg_cores", "peak_cores"):
                if isinstance(a.get(fk), float):
                    a[fk] = round(a[fk], 3)
    profile["flags"] = sorted(flags)
    # Join compatible independent observations at the very same timestamp;
    # never cross an explicit epoch/gap separator or overwrite a real value.
    merged = []
    for r in rows:
        prev = merged[-1] if merged else None
        if (
            prev
            and prev[:2] == r[:2]
            and any(v is not None for v in r[2:])
            and any(v is not None for v in prev[2:])
            and all(a is None or b is None or a == b for a, b in zip(r[2:], prev[2:]))
        ):
            merged[-1] = [a if a is not None else b for a, b in zip(prev, r)]
        else:
            merged.append(r)
    rows = merged
    # When the sibling renderer is installed, enforce its *actual* UTF-8
    # markup plus embedded JSON budget, not just an estimate of JSON size.
    # The empty legacy unit list is the conservative (zero legacy bytes) case.
    try:
        from render_overview_summary import _resource_profile_runtime_html as render
    except ImportError:  # backend-only packages / historical report renderer
        render = None

    def fits():
        if len(encode(profile)) >= budget:
            return False
        if render:
            html = render({"lgz_summary": {"timing": {"resource_profile": profile}}}, profile)
            visible = any(any(v is not None for v in r[2:]) for r in profile["series"]["rows"])
            return len(html.encode("utf-8")) < 115000 and not (
                visible and 'data-rt-empty-timeline="1"' in html
            )
        return True

    def accept(selected):
        profile["series"]["rows"] = [
            [r[0], round(r[1]), *(round(v, 3) if isinstance(v, float) else v for v in r[2:])]
            for r in selected
        ]
        return fits()

    # On multi-chromosome resumes, zero-second SKIP_VALID alignment/q0 checkpoint
    # rows can consume >20 KiB of the strict JSON budget and wipe the timeline chart.
    # Prune only redundant skipped/cache_reused alignment/q0 rows (and their empty
    # wrapper rows in skip-only segments) when headroom for series rows is tight.
    if rows and (not fits() or budget - len(encode(profile)) < 12000):
        for unit in ("alignment", "q0"):
            unit_rows = metrics.get(unit)
            if not unit_rows or len(unit_rows) <= 1:
                continue
            has_real_seg = {
                r["segment"]
                for r in unit_rows
                if not (r["status"] == "skipped" and r["execution"] == "cache_reused")
                and not (r["execution"] == "unknown" and r["status"] == "success")
            }
            kept = [
                r
                for r in unit_rows
                if not (r["status"] == "skipped" and r["execution"] == "cache_reused")
                and not (
                    r["execution"] == "unknown"
                    and r["status"] == "success"
                    and r["segment"] not in has_real_seg
                    and (r.get("wall_s") or 0) <= 5
                )
            ]
            if kept and len(kept) < len(unit_rows):
                metrics[unit] = kept
            elif not kept:
                metrics[unit] = unit_rows[:1]

    if fits() and reduce_rows(rows, bands, limit, accept) is not None:
        return profile
    profile["flags"] = sorted(flags | {"budget_limited"})
    profile["series"]["rows"] = []
    for field in ("unit_metrics", "bands", "segments"):
        if fits():
            break
        profile[field] = {} if field == "unit_metrics" else []
    if not fits():
        env["invocations"] = []
    if not fits():
        raise ValueError("selection summary exceeds budget")
    return profile


KINDS = {
    "open": "lineage parent_inv run_id baseline_digest request_digest started_utc entry env",
    "begin": "attempt parent_attempt unit_id source_unit group batch tool_attempt parent_variant",
    "end": "attempt status execution origin_ref cache_evidence single_max_rss_bytes wait_cpu_s",
    "sample": "attempt scope_id meter_epoch " + " ".join(SAMPLE) + " quality",
    "disk": "attempt scan_start_ns scan_end_ns workspace_bytes scratch_bytes basis quality",
    "delivery": "full_bytes light_bytes receipt_digest",
    "close": "status ended_utc dropped",
}


def valid_record(r):
    if set(r) != {"v", "inv", "seq", "mono_ns", "kind", "payload"} or type(r["v"]) != int or r["v"] != 1:
        raise ValueError("record version")
    uuid.UUID(r["inv"])
    p = r["payload"]
    k = r["kind"]
    if k not in KINDS or set(p) != set(KINDS[k].split()):
        raise ValueError("record fields")
    for n in ("seq", "mono_ns"):
        if type(r[n]) != int or not 0 <= r[n] < 2**64:
            raise ValueError("invalid ordinal")
    for n, v in p.items():
        if n.endswith(("_bytes", "_s", "_ns")) or n in (
            "cpu_total_s",
            "threads",
            "procs",
            "meter_epoch",
            "dropped",
        ):
            if v is not None and (
                type(v) not in ((int, float) if n.endswith("_s") else (int,)) or not 0 <= v < 2**64
            ):
                raise ValueError("invalid number")
        if isinstance(v, str) and (not v or len(v) > 512):
            raise ValueError("invalid token")
    if k == "open":
        uuid.UUID(p["lineage"])
        _safe_run(p["run_id"])
        if p["entry"] not in ENTRIES or not _anchor(p["started_utc"]):
            raise ValueError("invalid opening")
    if k in ("begin", "end"):
        uuid.UUID(p["attempt"])
    if k == "begin" and (p["unit_id"] not in UNITS or group(p["unit_id"]) != p["group"]):
        raise ValueError("unit")
    if k == "end" and (
        p["status"] not in STATUS
        or p["execution"] not in EXEC
        or not set(p["cache_evidence"])
        <= {"unobserved", "prior_hit", "in_run_hit", "validated_miss", "same_run_validation"}
    ):
        raise ValueError("outcome")
    if k in ("disk", "sample") and p["quality"] not in QUALITY:
        raise ValueError("quality")
    if k == "disk" and p["scan_end_ns"] < p["scan_start_ns"]:
        raise ValueError("disk clock")
    if k == "close" and (not _anchor(p["ended_utc"]) or p["status"] not in STATUS):
        raise ValueError("invalid close")


def journal(data):
    return _read_records(io.BytesIO(data), hashlib.sha256(), len(data))


def _read_records(stream, digest, size_limit):
    total = 0
    records = []
    seen = {}
    inv = None
    for line in iter(lambda: stream.readline(MAX_LINE + 1), b""):
        total += len(line)
        digest.update(line)
        if total > size_limit:
            raise ValueError("shard size limit")
        if len(line) > MAX_LINE or len(records) >= MAX_RECORDS:
            raise ValueError("oversized shard")
        if not line.endswith(b"\n"):
            break
        r = json.loads(line)
        valid_record(r)
        if inv and inv != r["inv"]:
            raise ValueError("mixed shard")
        inv = r["inv"]
        seq = r["seq"]
        if seq in seen:
            if seen[seq] != hashlib.sha256(line).digest():
                raise ValueError("conflicting record")
            continue
        if records and (seq < records[-1]["seq"] or r["kind"] == "open" or records[-1]["kind"] == "close"):
            raise ValueError("journal order")
        seen[seq] = hashlib.sha256(line).digest()
        records.append(r)
    if not records or records[0]["kind"] != "open":
        raise ValueError("no open record")
    return records


def _safe_run(run):
    if not isinstance(run, str) or not re.fullmatch(r"[\w-][\w.-]{0,127}", run, re.ASCII):
        raise ValueError("invalid run identity")
    return run


def _metrics(root):
    runtime = root / ".runtime"
    read_file(runtime / "workspace.json", 65536)
    return runtime / "metrics"


def _json(path, limit=2**20):
    return json.loads(read_file(path, limit))


def _digest(path):
    try:
        return sha(read_file(path, 4 << 20))
    except FileNotFoundError:
        return None


def _binding(root, run, *, current=True):
    _safe_run(run)
    runtime = root / ".runtime"
    requests = {}
    receipts = {}
    for area in ("refinement", "telomere"):
        for name, target in (("requests", requests), ("completions", receipts)):
            digest = _digest(runtime / area / name / (run + ".json"))
            if digest:
                target[area] = digest
        if area in receipts:
            req = _json(runtime / area / "requests" / (run + ".json"))
            proof = _json(runtime / area / "completions" / (run + ".json"))
            if req.get("run_id") != run or sha(encode(req)) != proof.get("request_sha256"):
                raise ValueError("request mismatch")
            if area == "refinement":
                bid = proof["batch_id"]
                if (
                    proof.get("run_id") != run
                    or not re.fullmatch("[a-f0-9]{32}", bid)
                    or _digest(runtime / area / "batches" / (bid + ".json")) != proof["batch_sha256"]
                ):
                    raise ValueError("batch mismatch")
            elif proof.get("batch"):
                bid = proof["batch"]
                if (
                    not re.fullmatch("[a-f0-9]{32}", bid)
                    or _digest(runtime / area / "batch-publication" / (bid + ".json")) != proof["sha256"]
                ):
                    raise ValueError("changed telomere publication")
                pointer = _json(runtime / area / "current.json")
                if current and pointer != {k: proof[k] for k in ("batch", "sha256")}:
                    raise ValueError("superseded telomere batch")
    base = runtime / "refinement/lgz_baseline.json"
    baseline = _digest(base)
    if baseline:
        receipt = _json(base)
        expected = receipt.get("binding", {}).get("final_path_sha256")
        if (
            receipt.get("state") != "committed"
            or not expected
            or expected != _digest(runtime / "metadata/grt_final_path.json")
        ):
            raise ValueError("baseline content mismatch")
    return dict(
        baseline_digest=baseline,
        request_digest=sha(encode(requests)) if requests else None,
        completion_digest=sha(encode(receipts)) if receipts else None,
    )


def _shard(home, inv):
    if str(uuid.UUID(inv)) != inv:
        raise ValueError("invalid invocation")
    return home / "invocations" / inv


def _prepare_digest(root):
    root = Path(root)
    parts = {}
    for rel in (".runtime/metadata/prepare_options.tsv", "metadata/prepare_options.tsv", ".runtime/run_all/plan.tsv"):
        d = _digest(root / rel)
        if d:
            parts[rel] = d
    return sha(encode(parts)) if parts else None


def _shard_incomplete(records):
    if not records:
        return True
    tail = records[-1]
    return tail.get("kind") != "close" or tail.get("payload", {}).get("status") != "success"


def seal_interrupted_shard(root, inv, *, parent_inv=None):
    """Seal an interrupted shard whose collector died before writing closed.json.

    Never modifies timeline.jsonl; binds exact on-disk bytes, last_seq, workspace,
    prepare_digest, and current binding so a clean resume can chain onto it.
    For legacy interrupted shards created before parent_inv chaining existed, an
    explicit parent_inv may link a verified interrupted predecessor in the same
    workspace via closed.json without mutating timeline.jsonl.
    """
    from workspace_layout import WorkspaceLayout

    root = Path(root).resolve()
    home = _metrics(root)
    path = _shard(home, inv)
    if (path / "closed.json").exists():
        raise FileExistsError("shard already sealed")
    checksum = hashlib.sha256()
    with directory(path) as fd:
        raw_fd = os.open("timeline.jsonl", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(raw_fd, "rb") as stream:
            st = os.fstat(raw_fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > (128 << 20):
                raise ValueError("invalid interrupted journal")
            records = _read_records(stream, checksum, 128 << 20)
        if not records or records[0].get("inv") != inv:
            raise ValueError("invalid interrupted shard header")
        op = records[0]["payload"]
        run = op["run_id"]
        _safe_run(run)
        try:
            binding = _binding(root, run)
        except (ValueError, KeyError, OSError):
            binding = dict.fromkeys(("baseline_digest", "request_digest", "completion_digest"))
        layout = WorkspaceLayout.detect(root)
        try:
            lgz_run = _json(layout.path("report/manifest.json"))["run_id"]
        except (OSError, ValueError, KeyError):
            lgz_run = None
        planned = sorted(
            {
                choice(r["payload"].get("unit"), UNITS)
                for r in records
                if r.get("kind") == "begin" and r.get("payload", {}).get("unit") in UNITS
            }
        )
        req_threads = number(op.get("env", {}).get("requested_threads"), integer=True)
        ws_id = list((root.stat().st_dev, root.stat().st_ino))
        prep = _prepare_digest(root)
        op_parent = op.get("parent_inv")
        legacy_link = False
        if parent_inv is not None:
            if not isinstance(parent_inv, str) or str(uuid.UUID(parent_inv)) != parent_inv or parent_inv == inv:
                raise ValueError("invalid interrupted parent_inv")
            if op_parent is not None and op_parent != parent_inv:
                raise ValueError("cannot override recorded parent_inv")
            parent_seal = _json(_shard(home, parent_inv) / "closed.json")
            if not parent_seal.get("interrupted_recovery") or not _same_workspace_id(parent_seal.get("workspace"), ws_id):
                raise ValueError("legacy parent_inv must reference a sealed interrupted shard in this workspace")
            pb = parent_seal.get("binding") or {}
            if binding.get("baseline_digest"):
                if pb.get("baseline_digest") != binding["baseline_digest"] or pb.get("completion_digest"):
                    raise ValueError("legacy parent_inv baseline mismatch")
            else:
                if pb.get("baseline_digest") or pb.get("completion_digest") or not prep or parent_seal.get("prepare_digest") != prep:
                    raise ValueError("legacy parent_inv prepare_digest mismatch")
            effective_parent = parent_inv
            legacy_link = op_parent is None
        else:
            effective_parent = op_parent
        seal = dict(
            last_seq=records[-1]["seq"],
            digest=checksum.hexdigest(),
            binding=binding,
            prepare_digest=prep,
            delivery=None,
            parent_inv=effective_parent,
            run_id=run,
            lgz_run=lgz_run,
            planned=planned,
            requested_threads=[req_threads] if req_threads else [],
            products=_product_receipts(root, run),
            workspace=ws_id,
            lineage=op["lineage"],
            interrupted_recovery=True,
        )
        if legacy_link:
            seal["legacy_parent_link"] = True
        atomic(fd, "closed.json", encode(seal))
    consolidate(root, inv, publish=False)
    return seal


def consolidate(root, inv, *, publish=True):
    """Rebuild exactly the linked selection, not all sessions in a directory."""
    home = _metrics(root)
    selected = []
    seals = []
    shards = []
    products = []
    grants = []
    planned = set()
    seen = set()
    bytes_left = 128 << 20
    lineage = None
    expected_lineage = None
    allow_legacy_lineage = False
    ws_root = [root.stat().st_dev, root.stat().st_ino]
    while inv:
        if inv in seen or len(seen) > 128:
            raise ValueError("invalid invocation chain")
        seen.add(inv)
        path = _shard(home, inv)
        checksum = hashlib.sha256()
        with directory(path) as fd:
            raw_fd = os.open("timeline.jsonl", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(raw_fd, "rb") as stream:
                st = os.fstat(raw_fd)
                if not stat.S_ISREG(st.st_mode) or st.st_size > bytes_left:
                    raise ValueError("selected journal limit")
                records = _read_records(stream, checksum, bytes_left)
                bytes_left -= stream.tell()
        op = records[0]["payload"]
        seq = records[-1]["seq"]
        try:
            close = _json(path / "closed.json")
        except FileNotFoundError:
            if publish:
                raise ValueError("cannot publish an unsealed shard")
            # Explicit offline recovery only. A close message without its seal
            # is not proof of a clean exit or of the current publication.
            if records[-1]["kind"] == "close":
                records.pop()
                seq = records[-1]["seq"]
            close = dict(
                digest=checksum.hexdigest(),
                last_seq=seq,
                binding=dict(
                    baseline_digest=op["baseline_digest"],
                    request_digest=op["request_digest"],
                    completion_digest=None,
                ),
            )
        if close["digest"] != checksum.hexdigest():
            raise ValueError("shard digest")
        if records[0]["inv"] != inv or close["last_seq"] != seq:
            raise ValueError("lineage mismatch")
        if allow_legacy_lineage and not _same_workspace_id(close.get("workspace"), ws_root):
            raise ValueError("lineage mismatch")
        if expected_lineage is None:
            expected_lineage = op["lineage"]
        elif op["lineage"] != expected_lineage:
            if not allow_legacy_lineage:
                raise ValueError("lineage mismatch")
            expected_lineage = op["lineage"]
        if lineage is None:
            lineage = op["lineage"]
        planned.update(choice(u, UNITS) for u in close.get("planned", []))
        grants.append(close.get("requested_threads", []))
        products.append(close.get("products", []))
        selected.append(dict(inv=inv, run_id=op["run_id"], last_seq=seq, **close["binding"]))
        seals.append(close)
        shards.append(records)
        next_inv = op["parent_inv"]
        if (
            next_inv is None
            and close.get("interrupted_recovery")
            and close.get("legacy_parent_link")
            and close.get("parent_inv")
            and _same_workspace_id(close.get("workspace"), ws_root)
        ):
            next_inv = close["parent_inv"]
            allow_legacy_lineage = True
            expected_lineage = None
        else:
            allow_legacy_lineage = False
            expected_lineage = op["lineage"]
        inv = next_inv
    shards.reverse()
    selected.reverse()
    seals.reverse()
    cur_prepare = _prepare_digest(root)
    for parent, parent_seal, parent_recs, child in zip(selected, seals, shards, shards[1:]):
        baseline = child[0]["payload"]["baseline_digest"]
        parent_incomplete = _shard_incomplete(parent_recs)
        if baseline:
            if baseline != parent["baseline_digest"]:
                raise ValueError("unbound parent baseline")
            if not parent["completion_digest"] and not parent_incomplete:
                raise ValueError("unbound parent baseline")
        else:
            parent_prep = parent_seal.get("prepare_digest")
            if (
                parent["baseline_digest"]
                or parent["completion_digest"]
                or not parent_incomplete
                or not parent_prep
                or parent_prep != cur_prepare
            ):
                raise ValueError("unbound parent baseline")

    def raw_lines():
        for rs in shards:
            for r in rs:
                yield encode(r) + b"\n"

    checksum = hashlib.sha256()
    for line in raw_lines():
        checksum.update(line)
    digest = checksum.hexdigest()
    final = shards[-1][-1]
    cutoff = (
        "final"
        if final["kind"] == "close"
        and (final["payload"]["status"] == "success" or any(r["kind"] == "delivery" for r in shards[-1]))
        else "interrupted"
    )
    projected = []
    for rs, info in zip(shards, reversed(grants)):
        if info and not rs[0]["payload"]["env"].get("requested_threads"):
            op = rs[0]["payload"]
            env0 = dict(
                op["env"], requested_threads=number(info[0], integer=True) if len(info) == 1 else None
            )
            projected.append([dict(rs[0], payload=dict(op, env=env0)), *rs[1:]])
        else:
            projected.append(rs)
    env = dict(
        schema=SCHEMA,
        generation=sha(encode([selected, digest])),
        raw_sha256=digest,
        lineage=lineage,
        selection=selected,
        resource_profile=project(projected, cutoff, planned=planned - {None}),
    )
    _products(env["resource_profile"], shards, reversed(products))
    if publish:
        import fcntl

        with directory(home) as fd:
            lock = os.open(
                "merge.lock", os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDWR, 0o600, dir_fd=fd
            )
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                atomic(fd, "resource_timeline.jsonl", raw_lines())
                # Compact readers can detect mixed generations or replaced raw
                # files without opening a multi-day journal during regeneration.
                tail = _shard(home, selected[-1]["inv"])
                closed = _json(tail / "closed.json")
                closed["projection"] = dict(
                    raw_key=_file_key(os.stat("resource_timeline.jsonl", dir_fd=fd, follow_symlinks=False)),
                    envelope_digest=sha(encode(env)),
                )
                with directory(tail) as dest:
                    atomic(dest, "closed.json", encode(closed))
                atomic(fd, "stage_resources.json", encode(env))
            finally:
                os.close(lock)
    return env


def _product_receipts(root, run):
    products = []
    for area in ("refinement", "telomere"):
        try:
            receipt = _json(root / ".runtime" / area / "completions" / (run + ".json"))
            bid = receipt.get("batch_id") if area == "refinement" else receipt.get("batch")
            if not bid or not re.fullmatch("[a-f0-9]{32}", bid):
                continue
            data = read_file(
                root
                / ".runtime"
                / area
                / ("batches" if area == "refinement" else "batch-publication")
                / (bid + ".json"),
                4 << 20,
            )
            if sha(data) != receipt.get("batch_sha256" if area == "refinement" else "sha256"):
                continue
            for tool, row in json.loads(data)["tools"].items():
                unit = (
                    "gap." + tool
                    if area == "refinement"
                    else "tel." + ("telseeker" if tool == "degap" else tool)
                )
                if row.get("status") == "published":
                    attempt = row.get("run_id") if area == "refinement" else row.get("attempt")
                    products.append([unit, bid, attempt])
        except (ValueError, TypeError, OSError, KeyError):
            continue
    return products


def _products(profile, shards, products):
    """Project only evidence frozen with the selected invocation seals."""
    metrics = profile["unit_metrics"]
    current = {}
    origins = {}
    for receipts in products:
        for unit, bid, attempt in receipts:
            origins[unit, bid] = attempt
            current[unit] = (bid, attempt)
    pos = collections.Counter()
    for records in shards:
        for r in sorted(records, key=lambda x: (x["mono_ns"], x["seq"])):
            if r["kind"] != "begin":
                continue
            p = r["payload"]
            unit = p["unit_id"]
            idx = pos[unit]
            pos[unit] += 1
            if idx >= len(metrics.get(unit, [])) or (unit, p.get("batch")) not in origins:
                continue
            row = metrics[unit][idx]
            receipt_id = origins[unit, p["batch"]]
            if p.get("tool_attempt") == receipt_id and row["status"] == "success":
                row["product"] = "current" if current[unit] == (p["batch"], receipt_id) else "superseded"


def _set_limits(env, threads):
    try:
        env["requested_threads"] = number(int(threads), integer=True) or None
    except (TypeError, ValueError):
        pass


def _scratch(layout):
    from refinement_reads import shared_cache

    # The external base is not ours; only the workspace-keyed cache below it is.
    if os.environ.get("CGAT_REFINEMENT_SCRATCH"):
        base = Path(os.environ["CGAT_REFINEMENT_SCRATCH"]).expanduser().absolute()
        if base.resolve() != base:
            raise ValueError("redirected scratch")
    return shared_cache(layout)


def _receipt_pair(root, rows):
    from workspace_layout import WorkspaceLayout
    from project_delivery_publish import _committed_links

    proof, links = _committed_links(WorkspaceLayout.detect(root))
    if not proof:
        return None
    pair = [proof["files"][k] for k in ("full", "light")]
    if rows != pair:
        return None
    return dict(
        full_bytes=pair[0]["size_bytes"], light_bytes=pair[1]["size_bytes"], receipt_digest=sha(encode(proof))
    )


def _zero_gap_batch(root, run_id):
    runtime = root / ".runtime/refinement"
    proof = _json(runtime / "completions" / (run_id + ".json"))
    bid = proof.get("batch_id")
    if proof.get("run_id") != run_id or not isinstance(bid, str) or not re.fullmatch("[a-f0-9]{32}", bid):
        return None
    batch_path = runtime / "batches" / (bid + ".json")
    if _digest(batch_path) != proof.get("batch_sha256"):
        return None
    batch = _json(batch_path)
    if (
        batch.get("status") == "no_remaining_gaps"
        and batch.get("gap_count") == 0
        and batch.get("exit_code") == 0
    ):
        return batch
    return None


def _completion_matches_prior(layout, prior):
    from report_overview_data import current_completion

    cur = current_completion(layout, prior)
    if cur == f".runtime/refinement/completions/{prior}.json":
        return True
    if not cur:
        return False
    cur_run = Path(cur).stem
    b_prior = _zero_gap_batch(layout.root, prior)
    b_cur = _zero_gap_batch(layout.root, cur_run)
    return bool(
        b_prior is not None
        and b_cur is not None
        and b_prior.get("baseline_inputs") == b_cur.get("baseline_inputs")
    )


def _parent_from_closed_shards(root, run, binding, layout):
    from report_overview_data import current_completion

    home = _metrics(root)
    inv_root = home / "invocations"
    if not inv_root.is_dir() or inv_root.is_symlink():
        return None, None
    st = root.stat()
    cur_comp = current_completion(layout)
    cur_prep = _prepare_digest(root)
    best = None
    for entry_dir in sorted(inv_root.iterdir()):
        if entry_dir.is_symlink() or not entry_dir.is_dir():
            continue
        inv_id = entry_dir.name
        try:
            if str(uuid.UUID(inv_id)) != inv_id:
                continue
            close_path = entry_dir / "closed.json"
            if close_path.is_symlink() or not close_path.is_file():
                continue
            seal = _json(close_path)
            prior = seal.get("run_id")
            if not prior or prior == run:
                continue
            if not _same_workspace_id(seal.get("workspace"), [st.st_dev, st.st_ino]):
                continue
            sb = seal.get("binding") or {}
            b = _binding(root, prior)
            if b != sb:
                continue
            if binding["baseline_digest"]:
                if sb.get("baseline_digest") != binding["baseline_digest"]:
                    continue
                if sb.get("completion_digest"):
                    if not _completion_matches_prior(layout, prior):
                        continue
                else:
                    if cur_comp is not None:
                        continue
            else:
                if (
                    sb.get("baseline_digest")
                    or sb.get("completion_digest")
                    or cur_comp is not None
                    or not cur_prep
                    or seal.get("prepare_digest") != cur_prep
                ):
                    continue
            env = consolidate(root, inv_id, publish=False)
            if not sb.get("completion_digest"):
                if env["resource_profile"]["cutoff"] != "interrupted":
                    continue
            rank = (len(env["selection"]), int(seal.get("last_seq") or 0), inv_id)
            if best is None or rank > best[0]:
                best = (rank, seal["lineage"], inv_id)
        except Exception:
            continue
    return (best[1], best[2]) if best is not None else (None, None)


def _parent(root, run, entry, binding):
    try:
        from workspace_layout import WorkspaceLayout

        layout = WorkspaceLayout.detect(root)
        if binding["baseline_digest"]:
            sr_path = _metrics(root) / "stage_resources.json"
            if sr_path.is_file() and not sr_path.is_symlink():
                prev = _json(sr_path)
                last = prev["selection"][-1]
                prior = last["run_id"]
                if prior != run and _completion_matches_prior(layout, prior):
                    b = _binding(root, prior)
                    seal = _json(_shard(_metrics(root), last["inv"]) / "closed.json")
                    st = root.stat()
                    if (
                        _same_workspace_id(seal.get("workspace"), [st.st_dev, st.st_ino])
                        and seal.get("projection", {}).get("envelope_digest") == sha(encode(prev))
                        and b["baseline_digest"] == binding["baseline_digest"]
                        and b["completion_digest"]
                        and all(last[k] == v for k, v in b.items())
                    ):
                        return prev["lineage"], last["inv"]
        return _parent_from_closed_shards(root, run, binding, layout)
    except Exception:
        pass
    return None, None


def _collect(
    sock,
    root,
    pid,
    identity,
    inv,
    secret,
    run,
    entry,
    started,
    wall,
    threads,
    run_class,
    endpoint=None,
    lifeline=None,
):
    from workspace_layout import WorkspaceLayout

    home = _metrics(root)
    shard = _shard(home, inv)
    records = []
    dropped = 0
    clients = {}
    published = None
    layout = WorkspaceLayout.detect(root)
    if layout.version != 2:
        return
    meter = Meter(pid, os.getpid())
    if identity and meter.start != identity:
        meter.start = None
    first = meter.sample()
    cap = min((v for v in (meter.declared, meter.memory) if v), default=None)
    env = _environment(
        dict(
            architecture=platform.machine().lower(),
            platform=sys.platform,
            requested_threads=threads,
            effective_cpu_limit=meter.ceiling,
            memory_limit_gib=cap / GIB if cap else None,
            declared_memory_bytes=meter.declared,
            enforced_memory_bytes=meter.memory,
            quota_source=meter.quota_source,
            cpu_meter=meter.cpu_meter,
            rss_meter=meter.rss_meter,
            storage_basis="unavailable",
            run_class=run_class,
            cache_scope="unknown",
        )
    )
    if not env["requested_threads"]:
        try:
            from run_resources import read_resources

            n = read_resources(root)["effective"].get("threads")
            if not n:
                with layout.path("metadata/prepare_options.tsv").open() as stream:
                    n = next(
                        (r["value"] for r in csv.DictReader(stream, delimiter="\t") if r["key"] == "threads"),
                        None,
                    )
            _set_limits(env, n)
        except (OSError, ValueError, KeyError):
            pass
    try:
        report_run = _json(layout.path("report/manifest.json"))["run_id"]
    except (OSError, ValueError, KeyError):
        report_run = run
    begin_binding = _binding(root, run)
    lineage, parent = _parent(root, run, entry, begin_binding)
    lineage = lineage or str(uuid.uuid4())
    try:
        scratch = _scratch(layout)
        scratch_known = True
    except Exception:
        scratch = None
        scratch_known = False
    exclude = None

    def scan():
        nonlocal exclude
        if not scratch_known:
            raise ValueError("unknown scratch")
        if exclude is None:
            excluded = []
            if scratch and not scratch.is_relative_to(root):
                try:
                    with directory(scratch) as fd, os.scandir(fd) as items:
                        for item in items:
                            if len(excluded) >= 200000:
                                raise ValueError("cache inventory limit")
                            excluded.append(scratch / item.name)
                except FileNotFoundError:
                    pass
            exclude = excluded
        return storage(root, scratch, exclude=exclude, deadline=time.monotonic() + 20.0)

    grants = set()
    planned = set()
    disk = DiskWorker(scan, timeout_ns=20_000_000_000)
    snapshots = queue.Queue(maxsize=1)

    def publish_snapshots():
        while True:
            addr, batch, n, units = snapshots.get()
            try:
                # Immutable append-only prefix. Do not stall sampling, extend a
                # receipt, or render a partial prefix as the whole current run.
                profile = project([records[:n]], "pre_delivery", planned=units)
                sock.sendto(encode([inv, run, batch, report_run, profile]), socket.MSG_DONTWAIT, addr)
            except Exception:
                pass

    threading.Thread(target=publish_snapshots, daemon=True).start()
    digest = hashlib.sha256()
    sequence = 0
    last_mono_ns = 0
    with directory(shard, create_below=root / ".runtime") as fd:
        handle = os.open("timeline.jsonl", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd)
        with os.fdopen(handle, "wb", buffering=0) as out:

            def log(kind, p, at=None):
                nonlocal sequence, last_mono_ns
                ts = at if at is not None else time.monotonic_ns()
                if ts > last_mono_ns:
                    last_mono_ns = ts
                r = dict(
                    v=1,
                    inv=inv,
                    seq=sequence,
                    mono_ns=ts,
                    kind=kind,
                    payload=p,
                )
                valid_record(r)
                data = encode(r) + b"\n"
                if sequence >= MAX_RECORDS or len(data) > MAX_LINE:
                    raise ValueError("journal capacity")
                if out.write(data) != len(data):
                    raise OSError("short journal write")
                digest.update(data)
                sequence += 1
                if sequence <= 65536:
                    records.append(r)
                elif records:
                    records.clear()  # journal continues; no misleading live prefix

            log(
                "open",
                dict(
                    lineage=lineage,
                    parent_inv=parent,
                    run_id=run,
                    baseline_digest=begin_binding["baseline_digest"],
                    request_digest=begin_binding["request_digest"],
                    started_utc=wall,
                    entry=entry,
                    env=env,
                ),
                started,
            )
            if endpoint is not None:
                log("sample", _endpoint_sample(endpoint), started)
            log("sample", first)
            disk.request()
            next_tick = time.monotonic() + 5
            next_disk = time.monotonic() + 60
            sock.settimeout(0.20)
            status = None
            while status is None:
                scan = disk.poll()
                if scan:
                    log("disk", scan, scan["scan_end_ns"])
                now = time.monotonic()
                if now >= next_tick:
                    try:
                        alive = _stat(Path("/proc"), pid)[1] == identity if identity else os.getppid() == pid
                    except OSError:
                        alive = False
                    if not alive:
                        break
                    log("sample", meter.sample())
                    next_tick = now + 5
                if now >= next_disk:
                    disk.request()
                    next_disk = now + 60
                try:
                    data, addr = sock.recvfrom(MAX_LINE + 1)
                except socket.timeout:
                    if lifeline is not None:
                        try:
                            if not os.read(lifeline, 1):
                                break
                        except BlockingIOError:
                            pass
                    continue
                except BlockingIOError:
                    continue
                try:
                    token, k, ns, p = json.loads(data)
                    if token != secret or ns < started or ns > time.monotonic_ns():
                        continue
                    if k == "close":
                        if not secrets.compare_digest(p["owner"], os.environ["CGAT_METER_OWNER"]):
                            continue
                        end = p["ended_utc"]
                        status = choice(p["status"], STATUS, "unknown")
                        dropped += p["dropped"]
                        stop_ns = ns
                        break
                    if k == "plan":
                        planned.update(u for u in p if u in UNITS)
                        continue
                    if k == "grant":
                        n = number(p, integer=True)
                        if n and len(grants) < 2:
                            grants.add(n)
                        continue
                    if k == "dropped":
                        dropped += number(p, integer=True) or 0
                        continue
                    if k == "published":
                        pair = _receipt_pair(root, p)
                        if pair:
                            log("delivery", pair, ns)
                            published = pair
                        continue
                    if k == "hello":
                        if addr and len(clients) < 8:
                            clients[addr] = None
                    elif k in ("begin", "end"):
                        log(k, p, ns)
                        log("sample", meter.sample())
                        disk.request()
                        if addr in clients and k == "begin" and p.get("batch"):
                            clients[addr] = p["batch"]
                    else:
                        continue
                    # Push to subscribed report composers. The consumer never waits.
                    if clients.get(addr) and records:
                        if snapshots.full():
                            with contextlib.suppress(queue.Empty):
                                snapshots.get_nowait()
                        snapshots.put_nowait((addr, clients[addr], len(records), tuple(planned)))
                except (ValueError, KeyError, TypeError, OSError):
                    dropped += 1
            if status is not None and stop_ns < last_mono_ns:
                stop_ns = last_mono_ns
            if status == "success" and number(p.get("endpoint")) is not None:
                log("sample", _endpoint_sample(p["endpoint"]), stop_ns)
            if status is not None:
                log("close", dict(status=status, ended_utc=end, dropped=dropped), stop_ns)
        try:
            binding = _binding(root, run)
        except (ValueError, KeyError, OSError):
            binding = dict.fromkeys(("baseline_digest", "request_digest", "completion_digest"))
        try:
            lgz_run = _json(layout.path("report/manifest.json"))["run_id"]
        except (OSError, ValueError, KeyError):
            lgz_run = None
        atomic(
            fd,
            "closed.json",
            encode(
                dict(
                    last_seq=sequence - 1,
                    digest=digest.hexdigest(),
                    binding=binding,
                    prepare_digest=_prepare_digest(root),
                    delivery=published,
                    parent_inv=parent,
                    run_id=run,
                    lgz_run=lgz_run,
                    planned=sorted(planned),
                    requested_threads=sorted(grants),
                    products=_product_receipts(root, run),
                    workspace=list((root.stat().st_dev, root.stat().st_ino)),
                    lineage=lineage,
                )
            ),
        )
    records.clear()
    consolidate(root, inv)


# Local capability, deliberately not an arbitrary pathname or command. Only
# refinement worker environments receive it; never persist it in a recipe.
_client = None
_token_env = "CGAT_TELEMETRY_CHANNEL"


def _owner_cpu(entry):
    # Only the actual single-owner CLI, not an arbitrary embedding Python
    # process (which may have waited for unrelated children).
    if (
        Path(sys.argv[0]).name
        != dict(
            zip(
                ENTRIES,
                (
                    "server_run.py",
                    "run_all_runner.py",
                    "post_lgz_refinement.py",
                    "post_lgz_telomere_refinement.py",
                ),
            )
        )[entry]
    ):
        return None
    try:
        import resource

        return sum(
            r.ru_utime + r.ru_stime
            for r in (resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN))
        )
    except (ImportError, OSError, AttributeError):
        return None


def _endpoint_sample(value):
    return dict(
        dict.fromkeys(SAMPLE),
        attempt=None,
        scope_id="owner_endpoint",
        meter_epoch=0,
        cpu_total_s=value,
        quality="measured",
    )


def address(inv, reply=False):
    name = ("cgat.reply." if reply else "cgat.metrics.") + inv
    return "\0" + name if sys.platform == "linux" else "/tmp/" + name


class Client:
    def __init__(self, root, run, inv, secret, owner=None):
        self.root, self.run, self.inv, self.secret, self.owner = root, run, inv, secret, owner
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        reply_address = address(uuid.uuid4().hex, reply=True)
        self.sock.bind(reply_address)
        if sys.platform != "linux":
            os.chmod(reply_address, 0o600)
        self.sock.connect(address(inv))
        self.stale = set()
        self.lost = 0
        self.parent_attempt = None
        self.lgz_run = None
        self.snapshot = {}
        self.frozen = {}
        self.batches = set()
        self.conversions = set()
        self.pending = {}
        self.wait = {}

    def send(self, k, p, *, at_ns=None):
        try:
            msg = encode([self.secret, k, time.monotonic_ns() if at_ns is None else at_ns, p])
            if len(msg) > MAX_LINE:
                raise ValueError("message too large")
            self.sock.send(msg)
        except Exception:
            self.lost += 1

    def receive(self):
        for _ in range(16):
            try:
                inv, run, batch, lgz_run, profile = json.loads(self.sock.recv(65536))
                if inv == self.inv and run == self.run and batch in self.batches:
                    self.snapshot[batch] = validate_profile(profile)
                    self.lgz_run = lgz_run
            except Exception:
                break


def channel():
    if not _client:
        return {}
    c = _client
    return {_token_env: ":".join((c.inv, c.secret, sha(encode([str(c.root), c.run]))))}


def open_session(root, run, entry, *, attached=False, threads=None, fresh=None):
    global _client
    try:
        root = Path(root)
        _safe_run(run)
        if _client or os.name != "posix":
            return None
        if attached:
            inv, secret, binding = os.environ.get(_token_env, "").split(":")
            if (
                str(uuid.UUID(inv)) != inv
                or not re.fullmatch("[a-f0-9]{48}", secret)
                or binding != sha(encode([str(root), run]))
            ):
                return None
            c = Client(root, run, inv, secret)
            os.environ.pop(_token_env, None)  # do not leak channel into native tool recipes
        else:
            inv = str(uuid.uuid4())
            secret = secrets.token_hex(24)
            owner = secrets.token_hex(24)
            server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            server.bind(address(inv))
            if sys.platform != "linux":
                os.chmod(address(inv), 0o600)
            c = Client(root, run, inv, secret, owner)
            pid = os.getpid()
            start = time.monotonic_ns()
            clock = utc()
            endpoint = _owner_cpu(entry)
            rx, c.lifeline = os.pipe()
            os.set_blocking(rx, False)

            def launch():
                try:
                    _metrics(root)  # do not create .runtime on historical layouts
                    identity = _stat(Path("/proc"), pid)[1] if sys.platform == "linux" else 0
                    with subprocess.Popen(
                        [
                            sys.executable,
                            "-B",
                            __file__,
                            "--collector",
                            str(server.fileno()),
                            str(rx),
                            str(root),
                            str(pid),
                            str(identity),
                            inv,
                            run,
                            entry,
                            str(start),
                            clock,
                            str(threads or ""),
                            str(endpoint or 0) if endpoint is not None else "",
                            "fresh_unverified" if fresh else "resume" if fresh is False else "unknown",
                        ],
                        pass_fds=(server.fileno(), rx),
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                        env={**os.environ, "CGAT_METER_SECRET": secret, "CGAT_METER_OWNER": owner},
                    ) as proc:
                        server.close()
                        proc.wait()  # own helper only, on daemon thread
                except Exception:
                    pass
                finally:
                    os.close(rx)
                    server.close()
                    if sys.platform != "linux":
                        with contextlib.suppress(OSError):
                            os.unlink(address(inv))

            threading.Thread(target=launch, daemon=True).start()
        _client = c
        c.entry = entry
        if attached:
            c.send("hello", {})
        return c
    except Exception:
        return None


def close_session(client, code=None):
    global _client
    if client is None or _client is not client:
        return
    try:
        if client.owner:
            exc = sys.exc_info()[1]
            status = (
                "interrupted"
                if isinstance(exc, KeyboardInterrupt) or isinstance(code, int) and code >= 128
                else "failed"
                if exc or code not in (0, None)
                else "success"
                if code == 0
                else "unknown"
            )
            client.send(
                "close",
                dict(
                    owner=client.owner,
                    status=status,
                    ended_utc=utc(),
                    dropped=client.lost,
                    endpoint=_owner_cpu(client.entry),
                ),
            )
        if client.owner:
            os.close(client.lifeline)
        elif client.lost:
            client.send("dropped", client.lost)
        reply = client.sock.getsockname()
        client.sock.close()
        if sys.platform != "linux":
            with contextlib.suppress(OSError):
                os.unlink(reply)
    except Exception:
        pass
    finally:
        _client = None


def parent_attempt():
    return _client.parent_attempt if _client else None


def begin(unit, source=None, *, batch=None, tool_attempt=None, parent_variant=None,
          attempt_id=None, parent_id=None, at_ns=None):
    if not _client:
        return None
    try:
        unit = canonical(unit)
        a = attempt_id or str(uuid.uuid4())
        _client.send(
            "begin",
            dict(
                attempt=a,
                parent_attempt=parent_id if parent_id is not None else _client.parent_attempt,
                unit_id=unit,
                group=group(unit),
                source_unit=source or unit,
                batch=batch,
                tool_attempt=tool_attempt,
                parent_variant=parent_variant,
            ),
            **({"at_ns": at_ns} if at_ns is not None else {}),
        )
        if batch:
            _client.batches.add(batch)
            _client.receive()
        return a
    except Exception:
        return None


@contextlib.contextmanager
def phase(unit, source=None, **fields):
    c = _client
    parent = c.parent_attempt if c else None
    a = begin(unit, source, **fields)
    if c:
        c.parent_attempt = a
    state = {"status": "success"}
    try:
        yield state
    finally:
        if c:
            c.parent_attempt = parent
        exc = sys.exc_info()[1]
        end(a, "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed" if exc else state["status"])


def end(a, status="success", execution="unknown", *, origin=None, cache=None, rss=None, cpu=None, at_ns=None):
    if a and _client:
        _client.receive()
        _client.send(
            "end",
            dict(
                attempt=a,
                status=status,
                execution=execution,
                origin_ref=origin,
                cache_evidence=[cache or "unobserved"],
                single_max_rss_bytes=rss,
                wait_cpu_s=cpu,
            ),
            **({"at_ns": at_ns} if at_ns is not None else {}),
        )


def outcome(a, record, result=None, *, at_ns=None):
    if not _client or not a:
        return
    reused = record.get("reused_from") or record.get("native_reused")
    status = record.get("status")
    failed = status in ("failed", "invalidated", "interrupted")
    skipped = status not in ("staged", "published") and not failed
    not_run = skipped or (not reused and record.get("native_executed") is False)
    origin = record.get("native_origin") or record.get("reused_from")
    cache = "prior_hit" if reused else None
    try:
        # Converter recipes intentionally omit cache_hit. A repeated verified
        # conversion in this *same invocation* is evidence of sharing, not of
        # a fresh native computation or of a prior-workspace miss.
        conversions = (
            (result or {}).get("provenance", {}).get("execution", {}).get("recipe", {}).get("conversions", {})
        )
        for conv in conversions.values():
            key = Path(conv.get("fasta", "")).parent.name
            if not re.fullmatch("[a-f0-9]{64}", key):
                continue
            if key and key in _client.conversions and not reused:
                cache = "in_run_hit"
            if key:
                _client.conversions.add(key)
    except (AttributeError, TypeError):
        pass
    end(
        a,
        "interrupted" if status == "interrupted" else "failed" if failed else "skipped" if not_run else "success",
        "cache_reused"
        if reused
        else "not_run"
        if not_run
        else "computed"
        if record.get("native_executed") or not failed
        else "unknown",
        origin=origin if isinstance(origin, str) else None,
        cache=cache, at_ns=at_ns,
    )


def plan(sources):
    if _client:
        try:
            _client.send("plan", sorted({canonical(u) for u in sources}))
        except Exception:
            pass


def grant(threads):
    if _client:
        try:
            _client.send("grant", int(threads))
        except (ValueError, TypeError):
            pass


def wait_usage(child, usage):
    if _client:
        try:
            _client.wait[child.pid] = (
                int(usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024)),
                usage.ru_utime + usage.ru_stime,
            )
        except Exception:
            pass


def event(name, source, *, child=None, no_tasks=False, peak_mib=None):
    if not _client:
        return
    c = _client
    try:
        if name == "STALE":
            c.stale.add(source)
            return
        if name == "START":
            c.pending[source] = [begin(source, source), "unknown", None, None]
            return
        if name == "CACHE_HIT" and source in c.pending:
            c.pending[source][1] = "cache_reused"
            return
        if name == "WAIT" and source in c.pending:
            c.pending[source][2:] = c.wait.pop(child, (None, None))
            return
        if name not in ("FAILED", "INTERRUPTED", "SUCCESS", "SKIP_VALID", "SKIP_MIGRATED_LGZ"):
            return
        status = {"FAILED": "failed", "INTERRUPTED": "interrupted", "SUCCESS": "success"}.get(name, "skipped")
        row = c.pending.pop(source, None)
        a, ex, rss, cpu = row or (begin(source, source), "unknown", None, None)
        if rss is None and row and peak_mib not in (None, ""):
            rss = number(round(float(peak_mib) * MIB), integer=True)
        if status == "skipped":
            ex = "cache_reused"
        elif no_tasks:
            status, ex = "skipped", "not_run"
        elif status == "success" and ex == "unknown" and canonical(source) != "other":
            ex = "computed"
        end(
            a,
            status,
            ex,
            origin={"SKIP_MIGRATED_LGZ": "frozen_baseline", "SKIP_VALID": "valid_checkpoint"}.get(
                name, "stale_recomputed" if source in c.stale else None
            ),
            cache="prior_hit" if ex == "cache_reused" else None,
            rss=rss,
            cpu=cpu,
        )
        c.stale.discard(source)
    except Exception:
        pass


def publication(artifacts):
    if _client:
        try:
            _client.send(
                "published", [{k: r[k] for k in ("file", "size_bytes", "sha256")} for r in artifacts]
            )
        except Exception:
            pass


def live_profile(root, run, batch):
    c = _client
    if not c or c.root != root or not batch or batch not in c.batches or not run:
        return None
    if batch not in c.frozen:
        c.receive()
        sock = getattr(c, "sock", None)
        if batch not in c.snapshot and sock is not None:
            deadline = time.monotonic() + 0.8
            while batch not in c.snapshot:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    ready, _, _ = select.select([sock], [], [], min(0.05, remaining))
                except Exception:
                    break
                if ready:
                    c.receive()
    if run not in (c.run, c.lgz_run):
        return None
    if batch not in c.frozen and batch in c.snapshot:
        c.frozen[batch] = c.snapshot[batch]
    return c.frozen.get(batch)


def _file_key(st):
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("not regular")
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def _is_anon_dev(dev):
    return isinstance(dev, int) and hasattr(os, "major") and os.major(dev) == 0


def _same_workspace_id(a, b):
    if not (isinstance(a, list) and isinstance(b, list) and len(a) == 2 and len(b) == 2):
        return False
    if a == b:
        return True
    # Shared/network cluster filesystems (Lustre, GPFS, NFS, DPC, CephFS) allocate
    # node-local anonymous device IDs (major == 0) while preserving st_ino across nodes.
    return _is_anon_dev(a[0]) and _is_anon_dev(b[0]) and a[1] == b[1]


def _same_file_key(a, b):
    if not (isinstance(a, list) and isinstance(b, list) and len(a) == 5 and len(b) == 5):
        return False
    if a == b:
        return True
    return _is_anon_dev(a[0]) and _is_anon_dev(b[0]) and a[1:] == b[1:]


def validate_profile(profile):
    """Allow-list all strings and structure at the public trust boundary."""

    def keys(obj, names):
        if not isinstance(obj, dict) or set(obj) != set(names.split()):
            raise ValueError("profile fields")

    def enum(v, options):
        if v not in options:
            raise ValueError("profile enumeration")

    def num(v, integer=False):
        if v is not None and number(v, integer=integer) is None:
            raise ValueError("invalid public number")

    def flags(vals):
        if not isinstance(vals, list) or any(v not in FLAGS for v in vals):
            raise ValueError("profile flags")

    def numerics(obj, ignore):
        for k, v in obj.items():
            if k not in ignore:
                num(v, k.endswith(("_bytes", "_units", "_scans")))

    keys(
        profile, "version cutoff environment summary segments bands series unit_metrics tool_comparison flags"
    )
    enum(profile["cutoff"], ("pre_delivery", "final", "interrupted"))
    if type(profile["version"]) != int or profile["version"] != 1:
        raise ValueError("profile version")
    flags(profile["flags"])
    e = profile["environment"]
    env_names = " ".join((*ENV_ENUMS, *ENV_NUM))
    keys(e, env_names + " invocations")
    invs = e["invocations"]
    for i, row in enumerate(invs, 1):
        keys(row, env_names + " id entry started_utc ended_utc")
        enum(row["id"], [f"i{i}"])
        enum(row["entry"], ENTRIES)
        for field in ("started_utc", "ended_utc"):
            if row[field] is not None and not _anchor(row[field]):
                raise ValueError("invalid UTC anchor")
    for row in [e, *invs]:
        for k, opts in ENV_ENUMS.items():
            enum(row[k], (*opts, None))
        for k in ENV_NUM:
            num(row[k], k not in ("effective_cpu_limit", "memory_limit_gib"))
    summary = profile["summary"]
    keys(
        summary,
        "wall_s elapsed_span_s cpu_s avg_cores peak_cores cpu_util_pct tree_peak_bytes tree_peak_pct single_max_rss_bytes storage_peak_bytes scratch_peak_bytes delivery_full_bytes delivery_light_bytes delivery_bytes stage_share_s expected_units executed_units measured_units rss_covered_s cpu_covered_s disk_scans",
    )
    numerics(summary, {"stage_share_s"})
    groups = {group(u) for u in UNITS} | {"parallel"}
    for g, v in summary["stage_share_s"].items():
        enum(g, groups)
        num(v)
    segs = profile["segments"]
    ids = [r["id"] for r in invs]
    for i, r in enumerate(segs):
        keys(r, "id inv_id start_s end_s axis quality")
        enum(r["id"], [i])
        enum(r["inv_id"], ids)
        enum(r["axis"], ("elapsed", "active_concatenated"))
        enum(r["quality"], QUALITY)
        num(r["start_s"])
        num(r["end_s"])
    for r in profile["bands"]:
        keys(r, "segment start_s end_s group unit_id")
        enum(r["segment"], range(len(segs)))
        enum(r["group"], groups)
        enum(r["unit_id"], (*UNITS, None))
        num(r["start_s"])
        num(r["end_s"])
    series = profile["series"]
    keys(series, "columns rows")
    enum(series["columns"], [COLUMNS])
    if len(series["rows"]) > 480:
        raise ValueError("excess rows")
    for r in series["rows"]:
        if len(r) != 8:
            raise ValueError("series width")
        enum(r[0], range(len(segs)))
        for i, v in enumerate(r[1:], 1):
            num(v, i in (1, 4, 5))
    attempts = set()
    for u, records in profile["unit_metrics"].items():
        enum(u, UNITS)
        for r in records:
            keys(
                r,
                "attempt_id inv_id segment group status execution product start_s end_s wall_s cpu_s avg_cores peak_cores tree_peak_bytes single_max_rss_bytes storage_peak_bytes scratch_peak_bytes delivery_bytes rss_meter cpu_meter quality flags",
            )
            enum(r["group"], [group(u)])
            enum(r["status"], STATUS)
            enum(r["execution"], EXEC)
            enum(r["product"], ("none", "current", "superseded"))
            enum(r["quality"], QUALITY)
            enum(r["inv_id"], ids)
            enum(r["segment"], range(len(segs)))
            flags(r["flags"])
            a = r["attempt_id"]
            if not re.fullmatch(r"a[1-9][0-9]{0,9}", a) or a in attempts:
                raise ValueError("attempt id")
            attempts.add(a)
            for k in ("rss_meter", "cpu_meter"):
                enum(r[k], (*ENV_ENUMS[k], None))
            numerics(
                r,
                "attempt_id inv_id segment group status execution product rss_meter cpu_meter quality flags".split(),
            )
    if [r["id"] for r in profile["tool_comparison"]] != list(TOOLS):
        raise ValueError("tool table")
    for r in profile["tool_comparison"]:
        keys(r, "id wall_s cpu_s tree_peak_bytes storage_peak_bytes quality flags")
        enum(r["quality"], QUALITY)
        flags(r["flags"])
        numerics(r, ("id", "quality", "flags"))
    if len(encode(profile)) >= PROFILE_BYTES:
        raise ValueError("oversized public profile")
    return profile


def detached_profile(layout, run):
    """Read bounded compact metadata. Only validated final archives are hashed;
    no raw journal read or rewrite, report reseal or archive rebuild here."""
    from report_overview_data import current_completion

    root = layout.root
    home = _metrics(root)
    envelope = _json(home / "stage_resources.json", 128 << 10)
    if envelope["schema"] != SCHEMA:
        return None
    selection = envelope["selection"]
    last = selection[-1]
    inv = last["inv"]
    prior_run = last["run_id"]
    _safe_run(prior_run)
    bound = current_completion(layout, run)
    seal = _json(_shard(home, inv) / "closed.json")
    st = root.stat()
    if not _same_workspace_id(seal.get("workspace"), [st.st_dev, st.st_ino]) or not run or run != seal.get("lgz_run"):
        return None
    proof_runs = [r["run_id"] for r in selection]
    if (root / ".runtime/refinement/completions" / f"{prior_run}.json").exists() and not bound:
        return None
    if bound:
        if Path(bound).stem not in proof_runs:
            return None
        if (
            Path(bound).stem != prior_run
            and not (root / ".runtime/telomere/completions" / f"{prior_run}.json").is_file()
        ):
            return None
    elif prior_run != run:
        return None
    binding = _binding(root, prior_run)
    if (
        not binding["baseline_digest"]
        or not binding["completion_digest"]
        or not all(binding[k] == last[k] for k in binding)
    ):
        return None
    closed_list = [_json(_shard(home, row["inv"]) / "closed.json") for row in selection]
    previous = None
    for idx, (row, closed) in enumerate(zip(selection, closed_list)):
        legacy_ancestor = any(
            c.get("interrupted_recovery") and c.get("legacy_parent_link")
            for c in closed_list[idx + 1 :]
        )
        if (
            not _same_workspace_id(closed["workspace"], seal["workspace"])
            or (not legacy_ancestor and closed["lineage"] != envelope["lineage"])
            or closed.get("parent_inv") != previous
            or closed["last_seq"] != row["last_seq"]
            or closed["run_id"] != row["run_id"]
            or any(row[k] != v for k, v in closed["binding"].items())
        ):
            return None
        if row is not last:
            historical = _binding(root, row["run_id"], current=False)
            if row["baseline_digest"] is None and closed.get("prepare_digest"):
                if (
                    closed.get("prepare_digest") != _prepare_digest(root)
                    or historical["request_digest"] != row["request_digest"]
                    or historical["completion_digest"] != row["completion_digest"]
                ):
                    return None
            elif any(row[k] != v for k, v in historical.items()):
                return None
        previous = row["inv"]
    if envelope["generation"] != sha(encode([selection, envelope["raw_sha256"]])):
        return None
    witness = seal["projection"]
    with directory(home) as fd:
        key = _file_key(os.stat("resource_timeline.jsonl", dir_fd=fd, follow_symlinks=False))
    if (
        not isinstance(witness, dict)
        or not _same_file_key(witness.get("raw_key"), key)
        or witness.get("envelope_digest") != sha(encode(envelope))
    ):
        return None
    profile = validate_profile(envelope["resource_profile"])
    pair = seal.get("delivery")
    if pair:
        from project_delivery_publish import _committed_links

        proof, links = _committed_links(layout)
        if not proof or sha(encode(proof)) != pair["receipt_digest"]:
            return None
        for key in ("full", "light"):
            file = layout.path(links[key])
            hashed = hashlib.sha256()
            with directory(file.parent) as fd:
                f = os.open(file.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                with os.fdopen(f, "rb") as stream:
                    if not stat.S_ISREG(os.fstat(f).st_mode):
                        return None
                    for block in iter(lambda: stream.read(1 << 20), b""):
                        hashed.update(block)
            if hashed.hexdigest() != proof["files"][key]["sha256"]:
                return None
    return profile


def rebind_after_overview_refresh(root, run):
    """Re-seal telemetry completion binding after an authorized in-place overview refresh.

    Only updates completion_digest when baseline_digest and request_digest remain identical,
    then republishes the consolidated stage_resources.json projection atomically.
    """
    _safe_run(run)
    root = Path(root).resolve()
    home = _metrics(root)
    try:
        envelope = _json(home / "stage_resources.json", 128 << 10)
    except (FileNotFoundError, OSError, ValueError):
        return False
    if envelope.get("schema") != SCHEMA:
        return False
    selection = envelope.get("selection")
    if not isinstance(selection, list) or not selection:
        return False
    updated = False
    for row in selection:
        if row.get("run_id") != run:
            continue
        tail = _shard(home, row["inv"])
        closed = _json(tail / "closed.json")
        old_binding = closed.get("binding") or {}
        new_binding = _binding(root, run, current=(row is selection[-1]))
        if (
            old_binding.get("baseline_digest") != new_binding.get("baseline_digest")
            or old_binding.get("request_digest") != new_binding.get("request_digest")
            or not new_binding.get("completion_digest")
        ):
            raise ValueError("cannot rebind telemetry: non-overview binding changed")
        if old_binding.get("completion_digest") != new_binding["completion_digest"]:
            closed["binding"] = new_binding
            with directory(tail) as dest:
                atomic(dest, "closed.json", encode(closed))
            updated = True
    if updated:
        consolidate(root, selection[-1]["inv"], publish=True)
    return updated


if __name__ == "__main__" and sys.argv[1:2] == ["--collector"]:
    fd, rx, root, pid, key, inv, run, entry, ns, clock, threads, endpoint, rc = sys.argv[2:]
    try:
        os.nice(5)
        if sys.platform == "linux":
            import resource

            # Limit the expendable reader/merger independently of the workload.
            soft, hard = resource.getrlimit(resource.RLIMIT_AS)
            target = min([768 << 20] + [v for v in (soft, hard) if v != resource.RLIM_INFINITY])
            resource.setrlimit(resource.RLIMIT_AS, (target, hard))
        _collect(
            socket.socket(fileno=int(fd)),
            Path(root),
            int(pid),
            int(key),
            inv,
            os.environ.pop("CGAT_METER_SECRET"),
            run,
            entry,
            int(ns),
            clock,
            int(threads) if threads.isdecimal() else None,
            rc,
            float(endpoint) if endpoint else None,
            int(rx),
        )
    except Exception:
        pass  # optional diagnostics must never signal the workload
