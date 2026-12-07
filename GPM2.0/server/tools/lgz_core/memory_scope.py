"""Linux memory scope discovery. Allocation declarations are caps, never measurements."""

import os
import re
from pathlib import Path

MIB = 1 << 20
UNLIMITED = 1 << 60


def positive(s):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", s):
        raise ValueError("expected a positive decimal memory/CPU quantity")
    return int(s)


def declared_cap(env, proc):
    caps = []
    if "GPM_JOB_MEMORY_LIMIT_BYTES" in env:
        n = positive(env["GPM_JOB_MEMORY_LIMIT_BYTES"])
        total = (
            int(
                re.search(
                    r"^MemTotal:\s+(\d+) kB$", (proc / "meminfo").read_text(), re.M
                )[1]
            )
            << 10
        )
        if not 256 * MIB <= n <= total:
            raise ValueError(
                "explicit memory cap must be between 256 MiB and host MemTotal"
            )
        caps.append((n, "explicit_limit"))
    if env.get("SLURM_JOB_ID") and (
        "SLURM_MEM_PER_NODE" in env or "SLURM_MEM_PER_CPU" in env
    ):
        job = str(positive(env["SLURM_JOB_ID"]))
        try:
            membership = (proc / "self/cgroup").read_text()
        except FileNotFoundError:
            membership = (
                ""  # scheduler allocation on a host without a memory controller
            )
        ids = set(re.findall(r"/job[_-](\d+)(?:/|\.|$)", membership, re.M))
        if ids and ids != {job}:
            raise ValueError("Slurm job identity mismatch")
        if "SLURM_MEM_PER_NODE" in env and env["SLURM_MEM_PER_NODE"] != "0":
            caps.append((positive(env["SLURM_MEM_PER_NODE"]) * MIB, "slurm"))
        if "SLURM_MEM_PER_CPU" in env:
            caps.append(
                (
                    positive(env["SLURM_MEM_PER_CPU"])
                    * positive(env["SLURM_CPUS_ON_NODE"])
                    * MIB,
                    "slurm",
                )
            )
    if env.get("LSB_JOBID") and env.get("LSB_DJOB_MEMLIMIT"):
        positive(env["LSB_JOBID"])
        if len(set(env.get("LSB_HOSTS", "").split())) > 1:
            raise ValueError("a distributed LSF grant is not a node-local memory limit")
        # Site-exported per-job limit in bsub -M units (default KB). Never parse
        # LSB_MEMLIMIT_ENFORCE=Y as a number. Use an explicit byte cap if unsure.
        unit = env.get("LSF_UNIT_FOR_LIMITS", "KB").upper()
        caps.append(
            (
                positive(env["LSB_DJOB_MEMLIMIT"])
                * {"KB": 1024, "MB": MIB, "GB": 1 << 30, "TB": 1 << 40}[unit],
                "lsf",
            )
        )
    # No portable numeric per-host grant in PBS_JOBID or SGE JOB_ID. Accept a
    # site-exported byte cap rather than interpreting per-slot h_vmem as job RAM.
    for job, var, name in [
        ("PBS_JOBID", "PBS_JOB_MEMORY_LIMIT_BYTES", "pbs"),
        ("JOB_ID", "SGE_JOB_MEMORY_LIMIT_BYTES", "sge"),
    ]:
        if env.get(job) and var in env:
            caps.append((positive(env[var]), name))
    return min(caps) if caps else (None, None)


def apply_cli_cap(gib):
    size = int(gib * (1 << 30))
    prev = os.environ.get("GPM_JOB_MEMORY_LIMIT_BYTES")
    value = str(min(size, positive(prev)) if prev else size)
    declared_cap(dict(os.environ, GPM_JOB_MEMORY_LIMIT_BYTES=value), Path("/proc"))
    os.environ["GPM_JOB_MEMORY_LIMIT_BYTES"] = value


def memberships(path):
    for line in path.read_text().splitlines():
        _, controllers, member = line.split(":", 2)
        if (
            (not controllers or "memory" in controllers.split(","))
            and member.startswith("/")
            and ".." not in Path(member).parts
        ):
            yield not controllers, member


def job_owner(member, env, donau=None, *, generic=False):
    """Cgroup membership path for the job itself, never a task or shared parent."""
    if donau:
        pattern = rf"^/batch/container_{re.escape(donau)}_rg0_[A-Za-z0-9_]+"
    elif env.get("SLURM_JOB_ID"):
        pattern = rf"/job[_-]{re.escape(env['SLURM_JOB_ID'])}"
    elif env.get("LSB_JOBID"):
        pattern = rf"/(?:lsf/[^/]+/)?job[._-]{re.escape(env['LSB_JOBID'])}(?:\.[^/]+)?"
    elif env.get("PBS_JOBID"):
        full = re.escape(env["PBS_JOBID"])
        num = re.escape(env["PBS_JOBID"].split(".", 1)[0])
        pattern = rf"/(?:pbs_jobs\.service/jobid/|pbspro\.jobs/|job[._-])(?:{full}|{num})"
    elif env.get("JOB_ID"):
        jid = re.escape(env["JOB_ID"])
        pattern = rf"/(?:sge/[^/]+/{jid}(?:\.[^/]+)?|job[._-]{jid}(?:\.[^/]+)?)"
    elif generic and env.get("CCS_JOB_ID"):
        pattern = rf"^/batch/container_{re.escape(env['CCS_JOB_ID'])}_rg0_[A-Za-z0-9_]+"
    elif generic:
        # A job-labelled cgroup (e.g. /batch/job42) with no scheduler ID.
        pattern = r"(?:/job[._-]?[0-9]+|^/batch/container_[0-9]+_rg0_[A-Za-z0-9_]+)"
    else:
        return None
    match = re.search(pattern + r"(?=/|$)", member)
    return Path(member[:match.end()]) if match else None


def mount_scope(proc, v2, member):
    by_superblock = {}
    for line in (proc / "self/mountinfo").read_text().splitlines():
        left, right = line.split(" - ", 1)
        fs, _, opts = right.split()[:3]
        if not (
            v2
            and fs == "cgroup2"
            or not v2
            and fs == "cgroup"
            and "memory" in opts.split(",")
        ):
            continue
        fields = left.split()
        dev = fields[2]
        root, mount = [
            Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), x))
            for x in fields[3:5]
        ]
        if Path(member).is_relative_to(root):
            cand = (mount, mount / Path(member).relative_to(root), root)
        elif member == "/":  # namespaced container root mounted from a subtree
            cand = (mount, mount, root)
        else:
            continue
        key = (fs, dev, root)
        prev = by_superblock.get(key)
        if prev is None or (
            not str(prev[0]).startswith("/sys/fs/cgroup")
            and str(mount).startswith("/sys/fs/cgroup")
        ):
            by_superblock[key] = cand
    yield from by_superblock.values()


def counter(p):
    v = p.read_text().strip()
    if v == "max":
        return 1 << 63
    if not re.fullmatch(r"[0-9]+", v):
        raise ValueError(f"invalid memory counter {p}")
    return int(v)


def hierarchy(mount, leaf, v2, *, charge_swap=False, require_readable_limits=False, owner=None):
    """Finite bounds, nearest first, plus the requested owner even if unlimited."""
    rows = []
    for p in (leaf, *leaf.parents):
        lim = p / ("memory.max" if v2 else "memory.limit_in_bytes")
        try:
            maximum = counter(lim)
        except PermissionError:
            if require_readable_limits:
                raise
        except FileNotFoundError:
            pass  # still inspect visible ancestors for tighter bounds
        else:
            if maximum == 0:
                raise ValueError("zero kernel memory limit")
            try:
                used = counter(
                    p / ("memory.current" if v2 else "memory.usage_in_bytes")
                )
                left = max(0, maximum - used)
                if v2:
                    try:
                        swap = counter(p / "memory.swap.current")
                        if swap and not charge_swap:
                            raise ValueError("active swap")
                        used += (
                            swap  # only legacy pricing; never add swap to RAM headroom
                        )
                        left = max(0, maximum - used)
                    except FileNotFoundError:
                        if (p / "memory.swap.max").exists():
                            raise ValueError("unknown swap usage")
                else:
                    try:
                        memsw = counter(p / "memory.memsw.limit_in_bytes")
                    except FileNotFoundError:
                        pass
                    else:
                        left = min(
                            left,
                            max(0, memsw - counter(p / "memory.memsw.usage_in_bytes")),
                        )
            except (FileNotFoundError, PermissionError):
                # Keep a visible hard cap even when its charge cannot be read.
                # An incomplete observation cannot authorize kernel-tier eviction.
                used, left = None, maximum
            if p == owner or 0 < maximum < UNLIMITED or left < UNLIMITED:
                rows.append((p, maximum, used, left))
        if p == mount:
            break
    return rows


def process_rss(proc, member, *, scope=None, pid=None, charge_swap=False):
    """Sample RSS (not cgroup charge). Pin PID identity; decline inaccessible live members."""
    pid = os.getpid() if pid is None else pid
    rows = {}
    if scope and not Path(member).is_relative_to(scope):
        raise ValueError("caller outside declared scope")
    for p in proc.iterdir():
        if not p.name.isdecimal():
            continue
        try:
            if p.stat().st_uid != os.getuid():
                continue
            stat = (p / "stat").read_bytes().rsplit(b")", 1)[1].split()
            entry_pid = int(p.name)
            if entry_pid != pid and stat[0] in (b"Z", b"X", b"x"):
                continue
            if scope and not any(
                Path(m).is_relative_to(scope) for _, m in memberships(p / "cgroup")
            ):
                continue
            rows[entry_pid] = (int(stat[1]), stat[19])
        except (FileNotFoundError, ProcessLookupError):
            if p.exists():
                raise ValueError(f"unreadable live process: {p}")
            continue
    if pid not in rows:
        raise ValueError("caller not visible in sampled scope")
    selected = set(rows) if scope else {pid}
    if not scope:
        while (
            more := {i for i, (parent, _) in rows.items() if parent in selected}
            - selected
        ):
            selected.update(more)
    pages = swapped = 0
    for i in selected:
        p = proc / str(i)
        try:
            rss = int((p / "statm").read_bytes().split()[1])
            if charge_swap:
                try:
                    status_lines = (p / "status").read_bytes().splitlines()
                except FileNotFoundError:
                    if not p.exists():
                        raise ProcessLookupError(i)
                    status_lines = ()
                for line in status_lines:
                    if line.startswith(b"VmSwap:"):
                        label, value, unit = line.split()
                        if unit != b"kB":
                            raise ValueError("invalid procfs swap unit")
                        swapped += int(value) << 10
                        break
            if rss < 0:
                raise ValueError("negative RSS")
            stat = (p / "stat").read_bytes().rsplit(b")", 1)[1].split()
            if stat[19] != rows[i][1]:
                raise ValueError("pid changed during RSS sampling")
            if i != pid and stat[0] in (b"Z", b"X", b"x"):
                continue
            if scope and not any(
                Path(m).is_relative_to(scope) for _, m in memberships(p / "cgroup")
            ):
                # Linux cgroup_exit() moves exiting tasks to the root cgroup before
                # waitpid() reaps the zombie. Re-check state so genuine live
                # migrations still fail while exiting children are skipped cleanly.
                if i != pid:
                    recheck = (p / "stat").read_bytes().rsplit(b")", 1)[1].split()
                    if recheck[19] != rows[i][1]:
                        raise ValueError("pid changed during RSS sampling")
                    if recheck[0] in (b"Z", b"X", b"x"):
                        continue
                raise ValueError("process migrated while sampling")
            pages += rss
        except (FileNotFoundError, ProcessLookupError):
            if p.exists():
                raise ValueError(f"unreadable live process: {p}")
            continue
    return pages * os.sysconf("SC_PAGE_SIZE") + swapped
