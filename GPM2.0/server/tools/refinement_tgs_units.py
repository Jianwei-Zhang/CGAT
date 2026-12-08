"""Pinned TGS build-4 native minimap2/Racon command recovery.

The original shell loops, candidate selection and integration still execute.
Only sealed command streams are replayed; native done tags are never restored.
CGAT_TGS_PARALLEL_PARTS defaults to auto (part-0 uses full CPU budget;
part-1..N scales up to 8 workers within CPU and memory headroom; 0/1/off/false = serial).
Only the version-qualified asm20 / -f 0.005 PAF recipe is split; notably not
ava-ont, SAM, split-prefix, compressed/FASTQ targets or prebuilt indexes.
Standalone concurrency is bounded by available memory; brokered runs use leases.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import errno
import os

import tempfile
import hashlib
import json
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
import uuid

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from runtime_verification import strict_verify, paf_edges, fast_digest
    from workspace_layout import automatic_dir, native_request_root
    from refinement_native_units import owned, file_fact, seal, checked_json, helper_hashes, RECEIPT, REQUEST, SUMMARY, SCHEMA, validate_paf
    from refinement_tools import fingerprint
    from post_lgz_degap import digest, stat_key, atomic_json
    from refinement_path import PathError
    from workspace_migration import sync_directories
except ModuleNotFoundError:
    from .runtime_verification import strict_verify, paf_edges, fast_digest
    from .workspace_layout import automatic_dir, native_request_root
    from .refinement_native_units import owned, file_fact, seal, checked_json, helper_hashes, RECEIPT, REQUEST, SUMMARY, SCHEMA, validate_paf
    from .refinement_tools import fingerprint
    from .post_lgz_degap import digest, stat_key, atomic_json
    from .refinement_path import PathError
    from .workspace_migration import sync_directories

SOURCE_SHA = "456eda7c039cf602204796c6e5a86739127bcb414dafe589994636c663ececf8"
PATCH_ID = "cgat.tgs.native-command-units.v1"
OWNER = "native_owner.json"


def option(command, name, default=None):
    if command.count(name) > 1:
        raise PathError("duplicate TGS native argument " + name)
    return command[command.index(name)+1] if name in command else default


def phases(command):
    if "--ne" in command:
        return [("minimap2", "fill.paf")]
    if "--racon" not in command or "--pilon" in command:
        raise PathError("TGS recovery supports the pinned native Racon recipe")
    chunks, rounds = int(option(command, "--chunk", "3")), int(option(command, "--r_round", "1"))
    if min(chunks, rounds) < 1:
        raise PathError("invalid TGS native chunk/round count")
    return [("minimap2", "sub.paf")] + [row for r in range(rounds) for i in range(chunks)
            for row in (("minimap2", f"{r}.{i}.paf"), ("racon", f"ont.{r}.{i}.racon.fasta"))] + [("minimap2", "fill.paf")]


def generated_files(request):
    jobs = Path(request["jobs"])
    python, source = request["python"], Path(request["command"][1])
    module = str(Path(__file__).resolve())
    files = {}
    for kind in ("minimap2", "racon"):
        words = [python,"-I","-B",module,"--request",str(jobs/REQUEST),"--program",kind,"--"]
        files["native_commands/"+kind] = ("#!/bin/sh\nexec "+shlex.join(words)+' "$@"\n').encode()
    payload = source.read_bytes()
    if digest(source) != SOURCE_SHA:
        raise PathError("TGS driver differs from pinned bioconda build 4")
    old = b"HOOM_DIR=`dirname $0`"
    anchor = b'print_info "Checking basic args & env end."'
    if payload.count(old) != 1 or payload.count(anchor) != 1:
        raise PathError("TGS instrumentation boundaries changed")
    payload = payload.replace(old, ("HOOM_DIR="+shlex.quote(str(source.parent))).encode())
    overrides = "\nMiniMap2="+shlex.quote(str(jobs/"native_commands/minimap2"))+"\nRACON="+shlex.quote(str(jobs/"native_commands/racon"))+"\n"
    files["native_driver.sh"] = payload.replace(anchor, anchor+overrides.encode())
    return files


def launch(root, invocation, paths, record, native_binding):
    jobs = paths["02_jobs"]
    phases(invocation.command)
    if "--ne" not in invocation.command and option(invocation.command,"--racon") != str(Path(invocation.command[1]).parent/"racon"):
        raise PathError("TGS native correction must use its verified managed Racon")
    snapshots = {}
    for role, sha in native_binding["native_inputs"].items():
        path = role
        for name in ("01_inputs","02_jobs","03_native"):
            if role == "@"+name or role.startswith("@"+name+"/"):
                path = str(paths[name])+role[len(name)+1:]
                break
        path = Path(path).resolve()
        snapshots[str(path)] = {"sha256":sha,"identity":list(stat_key(path))}
    helpers = helper_hashes("tgsgapcloser")
    request = {"schema":"cgat.native-refinement-launch","schema_version":1,"root":str(root),"tool":"tgsgapcloser",
               "run_id":record["run_id"],"command":list(invocation.command),"cwd":str(invocation.cwd),"jobs":str(jobs),
               "python":str(Path(invocation.command[1]).parent/"python"),"input_snapshots":snapshots,
               "helpers":helpers,"source_sha256":SOURCE_SHA,"driver_patch":PATCH_ID,
               "session":{"native_binding":native_binding,"threads":record["threads"],"helpers":helpers}}
    files = generated_files(request)
    request["driver_files"] = {name:hashlib.sha256(payload).hexdigest() for name,payload in files.items()}
    for name,payload in files.items():
        path = owned(root,jobs/name); path.parent.mkdir(parents=True,exist_ok=True)
        with path.open("xb") as stream:
            stream.write(payload)
        path.chmod(0o755)
    request["driver_command"] = [invocation.command[0],str(jobs/"native_driver.sh"),*invocation.command[2:]]
    seal(jobs/REQUEST,request)
    return (request["python"],"-I","-B",str(Path(__file__).resolve()),"--request",str(jobs/REQUEST)), jobs/REQUEST


def stream_file(kind, name):
    return "stderr.log" if name == "stderr" else "stdout.paf" if kind == "minimap2" else "stdout.fasta"


# Qualified with the raw-PAF fixtures in test_refinement_tgs_parallel.py.
# Runtime admission uses exact version, partition boundaries, and the observed native cutoff.
MM_VERSION = "2.31-r1302"
MANIFEST = "parallel.json"
CHUNK = 1024 * 1024
INDEX_MINI_BATCH = 50_000_000


class SerialOnly(Exception):
    """Private parallel trial was not admitted; no native stream has been published."""


def index_limit(argv):
    """Only the qualified asm20 PAF recipe, with one plain target and one query."""
    if len(argv) != 10 or any(not p or p.startswith("-") or "\n" in p or "\r" in p for p in argv[-2:]):
        return None
    flags = dict(zip(argv[:-2:2], argv[1:-2:2]))
    if (flags.keys() != {"-x", "-f", "-I", "-t"} or flags["-x"] != "asm20"
            or flags["-f"] != "0.005" or not re.fullmatch(r"[1-9][0-9]{0,3}", flags["-t"])):
        return None
    m = re.fullmatch(r"([1-9][0-9]{0,9})([kKmMgG]?)", flags["-I"])
    if m:
        n = int(m[1]) * {"": 1, "k": 1000, "m": 10**6, "g": 10**9}[m[2].lower()]
        if n <= 2_000_000_000:
            return n
    return None


def _fasta_parts_from_fai(path, limit, expected):
    """Exact minimap2 v2.31 target-part boundaries from a sibling single-line .fai."""
    fai = Path(str(path) + ".fai")
    if strict_verify() or fai.is_symlink() or not fai.is_file():
        return None
    st = path.stat()
    if expected != {"sha256": fast_digest(path), "bytes": st.st_size} or st.st_size <= 0:
        return None
    parts = []
    start = bases = records = mini = prev_end = 0
    cap = min(limit, INDEX_MINI_BATCH)
    tag_prefix = f"stat-part-v1:{st.st_size}:{st.st_mtime_ns}:"
    with fai.open("rb") as index:
        for raw in index:
            fields = raw.rstrip(b"\n").split(b"\t")
            if len(fields) != 5:
                return None
            name_b = fields[0]
            try:
                length = int(fields[1])
                seq_offset = int(fields[2])
                linebases = int(fields[3])
                linewidth = int(fields[4])
            except ValueError:
                return None
            if not (0 < length < 2**31) or linebases != length or linewidth != length + 1:
                return None
            if seq_offset < prev_end + len(name_b) + 2:
                return None
            rec_end = seq_offset + length + 1
            if rec_end > st.st_size:
                if seq_offset + length == st.st_size:
                    rec_end = st.st_size
                else:
                    return None
            records += 1
            mini += length
            bases += length
            prev_end = rec_end
            if mini >= cap:
                mini = 0
                if bases > limit:
                    part_bytes = prev_end - start
                    parts.append(dict(
                        offset=start, bytes=part_bytes, bases=bases, records=records,
                        target_sha256=hashlib.sha256(f"{tag_prefix}{start}:{part_bytes}".encode()).hexdigest(),
                    ))
                    start, bases, records = prev_end, 0, 0
    if prev_end != st.st_size:
        return None
    if records:
        part_bytes = prev_end - start
        parts.append(dict(
            offset=start, bytes=part_bytes, bases=bases, records=records,
            target_sha256=hashlib.sha256(f"{tag_prefix}{start}:{part_bytes}".encode()).hexdigest(),
        ))
    if not parts:
        return None
    with path.open("rb") as src:
        for part in parts:
            src.seek(part["offset"])
            hdr = src.readline(CHUNK)
            if not hdr.endswith(b"\n") or hdr.endswith(b"\r\n") or not re.fullmatch(rb">[!-~][ -~]*\n", hdr):
                return None
    return parts


def fasta_parts(path, limit, expected):
    """Index raw byte spans, not rewritten records. v2.31 index.c + bseq.c:
    finish mini-batch at >=, then (only there) finish index at strictly >.
    Reject FASTQ/gzip/MMI, unusual text and oversized headers rather than guess.
    """
    fast = _fasta_parts_from_fai(path, limit, expected)
    if fast is not None:
        return fast
    parts, total_hash, part_hash = [], hashlib.sha256(), hashlib.sha256()
    start = offset = bases = records = mini = record_len = 0
    cap = min(limit, INDEX_MINI_BATCH)
    at_line_start = True
    with path.open("rb") as src:
        while True:
            line = src.readline(CHUNK)
            if not line or (at_line_start and line.startswith(b">")):
                if records:
                    if not 0 < record_len < 2**31:
                        raise SerialOnly
                    mini += record_len
                    bases += record_len
                    if mini >= cap or not line:
                        mini = 0
                        if bases > limit or not line:
                            parts.append(dict(offset=start, bytes=offset-start, bases=bases, records=records,
                                              target_sha256=part_hash.hexdigest()))
                            start, bases, records, part_hash = offset, 0, 0, hashlib.sha256()
                if not line:
                    break
                if not line.endswith(b"\n") or not re.fullmatch(rb">[!-~][ -~]*\r?\n", line):
                    raise SerialOnly
                records += 1
                record_len = 0
            else:
                seq = line.removesuffix(b"\n").removesuffix(b"\r")
                if not records or ((seq or at_line_start) and not re.fullmatch(rb"[ACGTRYSWKMBDHVNacgtryswkmbdhvn]+", seq)):
                    raise SerialOnly
                record_len += len(seq)
            at_line_start = line.endswith(b"\n")
            if line.endswith(b"\r"):
                raise SerialOnly
            part_hash.update(line)
            total_hash.update(line)
            offset += len(line)
    valid_shas = {total_hash.hexdigest()} if strict_verify() else {total_hash.hexdigest(), fast_digest(path)}
    if expected.get("bytes") != offset or expected.get("sha256") not in valid_shas:
        raise PathError("TGS parallel input differs from its sealed snapshot")
    return parts


def transfer(src, dst, size, *, whole=None, hash_part=True):
    h = hashlib.sha256() if hash_part else None
    while size:
        block = src.read(min(CHUNK, size))
        if not block:
            raise PathError("TGS truncated parallel stream")
        if dst is not None:
            dst.write(block)
        if h is not None:
            h.update(block)
        if whole is not None:
            whole.update(block)
        size -= len(block)
    return h.hexdigest() if h is not None else None


def part_command(logical, target, threads, cutoff):
    cmd = list(logical)
    cmd[-2] = str(target)
    cmd[cmd.index("-t") + 1] = str(threads)
    # main.c: integer -f N sets mid_occ=(int)(N+.499); a comma would
    # also set max_occ. asm20 leaves max_occ=0 and q_occ_frac=.01.
    # options.c only computes/clamps (50..500) when mid_occ <= 0.
    if cutoff is not None:
        cmd[cmd.index("-f") + 1] = str(cutoff)
    return cmd


def native_attestation(raw, part, cmd):
    """Full v2.31 asm20 diagnostic grammar. Hash the same bytes we parsed."""
    if not strict_verify():
        found = re.findall(rb"^\[M::mm_mapopt_update[^\]]*\] mid_occ = (\d+)\s*$", raw, re.M)
        if len(found) != 1 or not 50 <= int(found[0]) <= 500:
            raise SerialOnly("native cutoff unavailable")
        return int(found[0]), hashlib.sha256(raw).hexdigest()
    stamp = rb"::\d+\.\d{3}\*\d+\.\d{2}\] "
    def line(family):
        return rb"\[M::" + family + stamp
    real = rb"\d+\.\d{3}"
    stats = (rb"(?:[1-9]\d* \(\d+\.\d{2}% are singletons\); average occurrences: " + real +
             rb"; average spacing: " + real +
             rb"|0 \(-?nan% are singletons\); average occurrences: -?nan; average spacing: inf)")
    count = str(part["records"]).encode()
    grammar = b"\n".join((line(b"mm_idx_gen") + b"collected minimizers",
        line(b"mm_idx_gen") + b"sorted minimizers",
        line(b"main") + b"loaded/built the index for " + count + rb" target sequence\(s\)",
        line(b"mm_mapopt_update") + rb"mid_occ = (\d+)",
        rb"\[M::mm_idx_stat\] kmer size: 19; skip: 10; is_hpc: 0; #seq: " + count,
        line(b"mm_idx_stat") + b"distinct minimizers: " + stats + b"; total length: " + str(part["bases"]).encode(),
        rb"(?:" + line(b"worker_pipeline") + rb"mapped [1-9]\d* sequences\n)+" + re.escape(b"[M::main] Version: " + MM_VERSION.encode()),
        re.escape(b"[M::main] CMD: " + b" ".join(map(os.fsencode, cmd))),
        rb"\[M::main\] Real time: " + real + b" sec; CPU: " + real + b" sec; Peak RSS: " + real + b" GB\n"))
    m = re.fullmatch(grammar, raw)
    if not m or not 50 <= int(m[1]) <= 500:
        raise PathError("incomplete or contradictory TGS minimap2 diagnostic")
    return int(m[1]), hashlib.sha256(raw).hexdigest()


def broker_runner():
    if "CGAT_RESOURCE_BROKER" not in os.environ:
        return None
    try:
        from resource_broker import BrokerClient
    except ImportError as exc:
        raise PathError("configured TGS resource broker client is unavailable") from exc
    client = BrokerClient.from_env()
    if client is None or not os.environ.get("CGAT_RESOURCE_SCOPE"):
        raise PathError("incomplete TGS resource broker configuration")

    def budget():
        try:
            status = client._call("status", timeout=2)
        except Exception:
            return None
        total = status.get("total_cpu")
        granted = status.get("granted_cpu", 0)
        if type(total) is int and total >= 1 and type(granted) is int and granted >= 0:
            return total, max(0, total - granted)
        return None

    def run(cmd, req, out, err):
        rc, grant = client.run_supervised(cmd, req_dict=req, stdout=out, stderr=err)
        if rc == 0 and grant["cpu"] != req["desired_cpu"]:
            raise PathError("TGS broker grant differs from the worker command")
        return rc

    run.broker_budget = budget
    return run


def auto_workers(t_budget: int) -> int:
    """Scheduler-agnostic auto concurrency target for part-1..N."""
    return max(2, min(8, t_budget // 2)) if t_budget >= 8 else 2


def part_schedule(
    cpus: int,
    num_parts: int,
    requested_workers: int,
    *,
    available_bytes: int | None = None,
    per_worker_bytes: int | None = None,
    free_cpu: int | None = None,
) -> tuple[int, int, int]:
    """Compute (workers, part0_threads, part_threads) without oversubscribing CPU or RAM.

    part-0 runs serially before part-1..N to calibrate minimap2's target-only mid_occ,
    so it receives up to the full CPU budget (or live free broker CPU when siblings
    are active) rather than a single-worker fraction.
    """
    cpus = max(1, int(cpus))
    workers = min(int(requested_workers), int(num_parts) - 1, cpus)
    if available_bytes is not None and per_worker_bytes is not None:
        workers = min(workers, max(0, int(available_bytes) - (1 << 30)) // int(per_worker_bytes))
    if workers < 1:
        raise SerialOnly
    part_threads = max(1, cpus // workers)
    if free_cpu is None:
        part0_threads = cpus
    else:
        avail = max(0, int(free_cpu))
        part0_threads = min(cpus, max(part_threads, avail)) if avail > 0 else part_threads
        part0_threads = max(1, part0_threads)
    return workers, part0_threads, part_threads


def file_stamp(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def path_identity(path):
    return file_stamp(path.lstat())


def bound_stamp(stream, path, expected=None):
    stamp = file_stamp(os.fstat(stream.fileno()))
    if path_identity(path) != stamp or (expected is not None and stamp != expected):
        raise PathError(f"TGS bound file changed: {path.name}")
    return stamp


def open_bound(path):
    return os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb")


def path_links(path):
    p = Path(path).absolute()
    return [(q, path_identity(q)) for q in (*reversed(p.parents), p) if q.is_symlink()]


@contextmanager
def scratch_budget(parent, size):
    """Separate filesystem reservation; never depend on a finished CPU lease.

    Under CGAT_STRICT_VERIFY=1, posix_fallocate reserves the full size upfront.
    In normal mode, check disk_usage and probe writability without triggering
    multi-GB glibc zero-fill emulation on parallel/network filesystems (GPFS/Lustre/NFS).
    """
    if not strict_verify():
        if shutil.disk_usage(parent).free < size:
            raise SerialOnly
        with tempfile.TemporaryFile(dir=parent) as reserve:
            try:
                os.posix_fallocate(reserve.fileno(), 0, min(max(1, size), 4096))
            except OSError as exc:
                if exc.errno in (errno.ENOSPC, errno.EDQUOT, errno.EOPNOTSUPP):
                    raise SerialOnly from exc
                raise
        yield
        return
    with tempfile.TemporaryFile(dir=parent) as reserve:
        try:
            os.posix_fallocate(reserve.fileno(), 0, size)
        except OSError as exc:
            if exc.errno in (errno.ENOSPC, errno.EDQUOT, errno.EOPNOTSUPP):
                raise SerialOnly from exc
            raise
        yield


@contextmanager
def staged_input(source, path, offset, size, sha):
    # Pin the inode through launch/read; even a same-user write followed by
    # restoring the bytes and mtime changes ctime and invalidates the trial.
    with source.open("rb") as src, path.open("xb") as dst:
        src.seek(offset)
        copied_sha = transfer(src, dst, size, hash_part=strict_verify())
        if copied_sha is not None and copied_sha != sha:
            raise PathError("TGS source changed during staging")
        dst.flush()
        os.fchmod(dst.fileno(), 0o400)
        os.fsync(dst.fileno())
        identity = path_identity(path)
    def verify():
        if path_identity(path) != identity or (strict_verify() and digest(path) != sha):
            raise PathError("TGS staged worker input changed")
    verify()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        stream = os.fdopen(fd, 'rb')
    except BaseException:
        os.close(fd)
        raise
    should_unlink = False
    try:
        with stream:
            if (os.fstat(fd).st_dev, os.fstat(fd).st_ino) != identity[:2]:
                raise PathError("TGS staged input inode changed")
            try:
                yield Path(f"/proc/{os.getpid()}/fd/{fd}")
            finally:
                verify()
                should_unlink = True
    finally:
        if should_unlink:
            path.unlink()


def attest_worker(cmd, part, cutoff, paf_budget, out, err):
    # These are the files handed to the subprocess, not their current names.
    # In particular, a replacement empty regular file is not an empty-hit part.
    paf, log = Path(out.name), Path(err.name)
    out.flush(); err.flush()
    # Flush distributed/parallel filesystem metadata (e.g. OceanStor DPC / NFS)
    # before recording bound stamps so a subsequent open() in paf_edges() does
    # not commit/round mtime/ctime and trigger a false tamper error.
    os.fsync(out.fileno()); os.fsync(err.fileno())
    ps, ls = bound_stamp(out, paf), bound_stamp(err, log)
    if ps[2] > paf_budget:
        raise PathError("TGS part PAF exceeds scratch reservation")
    err.seek(0)
    occ, log_sha = native_attestation(err.read(), part, cmd)
    if cutoff is not None and cutoff != occ:
        raise PathError("TGS propagated cutoff changed")
    if strict_verify():
        stream_result("minimap2", Path(f"/proc/self/fd/{out.fileno()}"))
    else:
        paf_edges(paf, allow_empty=True)
    out.seek(0)
    paf_sha = transfer(out, None, ps[2]) if strict_verify() else None
    bound_stamp(out, paf, ps); bound_stamp(err, log, ls)
    return dict(part, argv=cmd, mid_occ=occ, returncode=0, stderr_sha256=log_sha,
                paf_bytes=ps[2], paf_sha256=paf_sha), ps, ls


def run_parts(real, argv, binding, scratch, merged, workers, limit, runner, *, lifetime=None, archive=None, lease_dirs=None):
    logical = [str(real), *argv]
    inputs = binding["inputs"]
    target, query = map(Path, argv[-2:])
    parts = fasta_parts(target, limit, inputs["0"])
    with query.open("rb") as src:
        query_fasta = src.read(1) == b">"
    if len(parts) < 2 or not query_fasta or (strict_verify() and not fasta_parts(query, 2**63, inputs["1"])):
        raise SerialOnly
    cpus = int(option(argv, "-t"))
    if runner is None:
        cpus = min(cpus, len(os.sched_getaffinity(0)))
        per_worker = (2 << 30) + 24 * max(p["bases"] for p in parts) + 6 * inputs["1"]["bytes"]
        workers, part0_threads, part_threads = part_schedule(
            cpus, len(parts), workers,
            available_bytes=standalone_available_bytes(), per_worker_bytes=per_worker,
        )
    else:
        budget_fn = getattr(runner, "broker_budget", None)
        budget = budget_fn() if callable(budget_fn) else None
        free_cpu = None
        if budget is not None:
            broker_total, free_cpu = budget
            cpus = min(cpus, broker_total)
        workers, part0_threads, part_threads = part_schedule(
            cpus, len(parts), workers, free_cpu=free_cpu,
        )
    qbytes = inputs["1"]["bytes"]
    paf_budget = max(CHUNK, min(4*qbytes, 512 << 20))
    scratch_bytes = qbytes + workers*(max(p["bytes"] for p in parts) + paf_budget)
    merge_bytes = len(parts)*paf_budget
    with ExitStack() as stack:
        lease = lifetime if lifetime is not None else stack
        scratch_anchor, merge_anchor = lease_dirs if lease_dirs is not None else (scratch, merged.parent)
        for directory, size in ((scratch_anchor, scratch_bytes + merge_bytes), (merge_anchor, merge_bytes)):
            if shutil.disk_usage(directory).free < 2*size:
                raise SerialOnly
            lease.enter_context(scratch_budget(directory, size))
        q = (stack.enter_context(staged_input(query, scratch/"query.fa", 0, qbytes, inputs["1"]["sha256"]))
             if strict_verify() else query.resolve())
        def run(i, cutoff):
            part = parts[i]
            part_t = part0_threads if i == 0 else part_threads
            paf, log = scratch/f"part-{i}.paf", scratch/f"part-{i}.log"
            with staged_input(target, scratch/f"part-{i}.fa", part["offset"], part["bytes"], part["target_sha256"]) as shard:
                cmd = part_command(logical, shard, part_t, cutoff)
                cmd[-1] = str(q)
                with paf.open("x+b") as out, log.open("x+b") as err:
                    try:
                        if runner is None:
                            rc = subprocess.run(cmd, stdout=out, stderr=err).returncode
                        else:
                            req = dict(attempt=scratch.name + f":{i}", stage="tgs.minimap2.part", min_cpu=part_t,
                                       desired_cpu=part_t, peak_bytes=(2 << 30) + 24*part["bases"] + 6*qbytes,
                                       scratch_bytes=0, io_class="cpu_mem", retry_class="non_evictable")
                            rc = runner(cmd, req, out, err)
                        if rc:
                            raise PathError(f"TGS minimap2 part {i} failed (exit {rc})")
                        return attest_worker(cmd, dict(part, ordinal=i), cutoff, paf_budget, out, err)
                    except BaseException:
                        err.seek(0)
                        with (scratch.parent/f"failed-part-{i}.log").open("xb") as diagnostic:
                            shutil.copyfileobj(err, diagnostic)
                        raise

        # SerialOnly is exclusively a pre-flight decision. A supervisor, parser
        # or worker is not authorized to turn a started trial into a cache miss.
        rows, pending = [], {}
        merged_sha = hashlib.sha256()
        with merged.open("wb") as out, ThreadPoolExecutor(max_workers=workers) as pool:
            try:
                for i in range(len(parts)):
                    row, ps, ls = run(0, None) if i == 0 else pending.pop(i).result()
                    paf = scratch/f"part-{i}.paf"
                    with open_bound(paf) as src:
                        bound_stamp(src, paf, ps)
                        merged_part_sha = transfer(src, out, row["paf_bytes"], whole=merged_sha)
                        if (row["paf_sha256"] is not None and merged_part_sha != row["paf_sha256"]) or src.read(1):
                            raise PathError("TGS parallel PAF changed during merge")
                        row["paf_sha256"] = merged_part_sha
                        bound_stamp(src, paf, ps)
                    paf.unlink()
                    log = scratch/f"part-{i}.log"
                    with open_bound(log) as src:
                        bound_stamp(src, log, ls)
                        if archive is not None:
                            with (archive/log.name).open("xb") as dst:
                                sha = transfer(src, dst, ls[2])
                        else:
                            sha = transfer(src, None, ls[2])
                        if sha != row["stderr_sha256"]:
                            raise PathError("TGS native log changed before archival")
                        bound_stamp(src, log, ls)
                    rows.append(row)
                    for j in range(i+1, min(len(parts), i+1+workers)):
                        if j not in pending:
                            pending[j] = pool.submit(run, j, rows[0]["mid_occ"])
                out.flush()
                os.fsync(out.fileno())
            except BaseException as exc:
                for job in pending.values():
                    job.cancel()
                faults = [exc]
                for job in pending.values():
                    if not job.cancelled():
                        try:
                            job.result()
                        except BaseException as sibling:
                            faults.append(sibling)
                if all(isinstance(e, SerialOnly) for e in faults):
                    raise SerialOnly from exc
                raise PathError("TGS parallel execution failed: " + "; ".join(map(str, faults))) from exc
    return dict(schema="cgat.tgs.parallel-parts", schema_version=2, binding_sha256=fingerprint(binding),
                logical_argv=logical, version=MM_VERSION, binary_sha256=binding["unit"]["binary_sha256"], mid_occ=rows[0]["mid_occ"],
                parts=rows, stdout_sha256=merged_sha.hexdigest())


def standalone_available_bytes(proc=Path("/proc"), env=None):
    """Bound standalone workers by available host RAM and the visible job hierarchy."""
    try:
        from lgz_core import memory_scope as scope, job_headroom
    except ModuleNotFoundError:
        from .lgz_core import memory_scope as scope, job_headroom
    env = os.environ if env is None else env
    batch = any(env.get(k) for k in ("CCS_JOB_ID", "SLURM_JOB_ID", "LSB_JOBID", "PBS_JOBID",
                                     "JOB_ID", "GPM_JOB_MEMORY_PROBE"))
    try:
        host = int(re.search(r"^MemAvailable:\s+(\d+) kB", (proc / "meminfo").read_text(), re.M)[1]) << 10
        bounds = [host]
        cap, _ = scope.declared_cap(env, proc)
        members = list(scope.memberships(proc / "self/cgroup"))
        donau = job_headroom.resources._donau_job_id(proc)
        batch |= donau is not None or any(Path(member).is_relative_to("/batch") for _, member in members)
        metered = False
        scheduler_room, scheduler_source, scheduler_cap = None, "unavailable", None
        if env.get("GPM_JOB_MEMORY_PROBE") or env.get("CCS_JOB_ID") or donau:
            scheduler_room, scheduler_source, scheduler_cap = job_headroom.scheduler_headroom(include_limit=True)
            if scheduler_cap is not None:
                cap = scheduler_cap if cap is None else min(cap, scheduler_cap)
            if scheduler_room is not None:
                bounds.append(scheduler_room)
                if cap is None:
                    metered = True
                elif scheduler_cap is not None:
                    # A smaller CLI cap must also be charged for current job usage.
                    bounds.append(max(0, cap - (scheduler_cap - scheduler_room)))
                    metered = True
        mapped = False
        for v2, member in members:
            job = scope.job_owner(member, env, donau, generic=True)
            batch |= job is not None
            for mount, leaf, root in scope.mount_scope(proc, v2, member):
                mapped = True
                # Namespaced membership "/" may denote a mounted job or merely one task.
                physical = root / leaf.relative_to(mount)
                visible_job = job if str(physical) == member else scope.job_owner(str(physical), env, donau, generic=True)
                batch |= visible_job is not None or physical.is_relative_to("/batch")
                owner = (mount / visible_job.relative_to(root)
                         if visible_job is not None and visible_job.is_relative_to(root) else None)
                try:
                    rows = scope.hierarchy(mount, leaf, v2, owner=owner if cap is not None else None,
                                           require_readable_limits=True)
                except (FileNotFoundError, PermissionError):
                    if scheduler_cap is not None:
                        continue
                    return 0
                for directory, maximum, used, left in rows:
                    if used is None:
                        if scheduler_cap is not None:
                            continue
                        return 0
                    bounds.append(left)  # every visible hard limit can restrict admission
                    if directory == owner:
                        if cap is not None:
                            bounds.append(max(0, cap - used))
                        metered |= cap is not None or maximum < scope.UNLIMITED
        if not metered and (scheduler_cap is not None or (cap is not None and not mapped)):
            sample = job_headroom.fast_job_sample(
                (scheduler_room, scheduler_source, scheduler_cap), proc=proc, env=env
            )
            if type(sample) is job_headroom.FastSample or isinstance(sample, job_headroom.JobProcSample):
                bounds.append(sample.bound)
                bounds.append(sample.host)
                metered = True
        if (batch or cap is not None or not mapped) and not metered:
            return 0
        if cap is not None:
            bounds.append(cap)
        return min(bounds)
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        return 0


def parallel_command(real, argv, binding, directory, merged, check_inputs, lifetime=None, *, lease_dirs=None):
    raw_mode = os.environ.get("CGAT_TGS_PARALLEL_PARTS")
    if raw_mode is None or raw_mode.strip() == "":
        raw_mode = "auto"
    else:
        raw_mode = raw_mode.strip().lower()
    mode = raw_mode.lstrip("0") if raw_mode.isascii() and raw_mode.isdecimal() else raw_mode
    unit = binding["unit"]
    if (unit["program"] != "minimap2" or unit["stdout"] not in {"tgs.fill.paf", "tgs.sub.paf"}
            or not (mode == "auto" or re.fullmatch(r"[1-9][0-9]*", mode))):
        return None
    limit = index_limit(argv)
    if limit is None or binding["inputs"]["0"]["bytes"] <= limit or any(path_links(p) for p in argv[-2:]):
        return None
    t_budget = int(option(argv, "-t"))
    requested = auto_workers(t_budget) if mode == "auto" else int(mode[:2])  # already capped at 8 for any two-digit prefix
    workers = min(8, t_budget, requested)
    if workers < 2:
        return None
    runner = broker_runner()
    if runner is None:
        workers = min(workers, len(os.sched_getaffinity(0)))
        if workers < 2:
            return None
    version = subprocess.run([real, "--version"], capture_output=True)
    if version.returncode or version.stdout.strip() != MM_VERSION.encode():
        return None
    with tempfile.TemporaryDirectory(prefix="parts-", dir=directory) as d:
        scratch = Path(d)
        try:
            manifest = run_parts(real, argv, binding, scratch, merged, workers, limit, runner, lifetime=lifetime, archive=directory, lease_dirs=lease_dirs)
        except SerialOnly:
            check_inputs()
            for i, path in enumerate(argv[-2:] if strict_verify() else ()):
                if file_fact(Path(path))[0] != binding["inputs"][str(i)]:
                    raise PathError("TGS serial fallback input differs from sealed snapshot")
            return None
        seal(directory/MANIFEST, manifest)
        return manifest


def process_identity(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")",1)[1].split()
    if fields[0] == "Z":
        raise PathError("TGS native owner is no longer live")
    return fields[19]


class TgsUnits:
    def __init__(self, request, *, create=False):
        self.request, self.root = request, Path(request["root"]).resolve()
        self.run_id = request["run_id"]
        if not re.fullmatch(r"[0-9a-f]{32}",self.run_id):
            raise PathError("invalid TGS unit owner")
        self.jobs = owned(self.root,automatic_dir(self.root, 'tgsgapcloser') / "02_jobs"/self.run_id)
        self.native = owned(self.root,automatic_dir(self.root, 'tgsgapcloser') / "03_native"/self.run_id)
        self.directory = owned(self.root,self.jobs/"native_units")
        if create:
            self.directory.mkdir(exist_ok=False)
            self.write_summary(None)

    def write_summary(self, code):
        units = []
        for receipt in self.directory.glob("*/"+RECEIPT):
            if re.fullmatch(r"[0-9a-f]{64}",receipt.parent.name):
                value = checked_json(self.root,receipt)
                units.append({"key":value["key"],"receipt":receipt.relative_to(self.root).as_posix(),"receipt_sha256":digest(receipt),
                              "unit":value["binding"]["unit"],"result":value["result"],"origin":value["origin"],
                              "reused":value["origin"] is not None})
        order = [(kind,Path(option(self.request["command"],"--output")).name+"."+name) for kind,name in phases(self.request["command"])]
        units.sort(key=lambda row:order.index((row["unit"]["program"],row["unit"]["stdout"])))
        value = {"schema":"cgat.native-refinement-substeps","schema_version":1,"tool":"tgsgapcloser","run_id":self.run_id,
                 "session":self.request["session"],"native_command":self.request["command"],"units":units,
                 "native_returncode":code,"status":"running" if code is None else "finished"}
        atomic_json(self.jobs/SUMMARY,{**value,"payload_sha256":fingerprint(value)})

    def live_owner(self):
        owner = checked_json(self.root,self.jobs/OWNER)
        if (owner.get("status") != "running" or owner.get("run_id") != self.run_id
                or owner.get("request_sha256") != digest(self.jobs/REQUEST) or owner.get("start") != process_identity(owner["pid"])):
            raise PathError("TGS command lost its live attempt input snapshot")

    def input_fact(self, value):
        path = Path(value).absolute()
        if path.is_symlink() and not path.resolve().is_relative_to(self.native):
            raise PathError("TGS generated input alias leaves the native attempt")
        path = path.resolve()
        saved = self.request["input_snapshots"].get(str(path))
        if saved is not None:
            identity = stat_key(path)
            if list(identity) != saved["identity"]:
                raise PathError("TGS live outer input snapshot changed")
            return path,{"sha256":saved["sha256"],"bytes":identity[2]},identity
        fact,identity = file_fact(path, fast=True)
        return path,fact,identity

    def find(self, key, binding, plain):
        for bundle in sorted(self.jobs.parent.glob("*/native_units/"+key)):
            receipt = bundle/RECEIPT
            value = {}
            try:
                owner = receipt.parents[2].name
                if owner == self.run_id or not re.fullmatch(r"[0-9a-f]{32}",owner):
                    continue
                value = checked_json(self.root,receipt)
                if (value.get("schema") != SCHEMA or value.get("schema_version") not in (1, 2) or value.get("status") != "completed"
                        or value.get("tool") != "tgsgapcloser" or value.get("run_id") != owner or value.get("key") != key
                        or value.get("binding") != binding):
                    if value.get("schema_version") == 2 or (bundle/MANIFEST).exists():
                        raise PathError("TGS parallel producer identity changed")
                    continue
                if value["schema_version"] == 2 or (bundle/MANIFEST).exists():
                    if (value["schema_version"] != 2 or value["execution"]["computed"] is not (value["origin"] is None)):
                        raise PathError("TGS inconsistent v2 producer state")
                    validate_producer_anchor(self.root, receipt, value)
                    validate_bundle(self.root, receipt, value)
                    if not plain or value["origin"] is not None:
                        continue
                    return receipt,value
                if value.get("origin") is not None or value.get("execution",{}).get("computed") is not True:
                    continue
                validate_bundle(self.root,receipt,value)
                return receipt,value
            except (OSError,ValueError,KeyError,TypeError,AttributeError):
                # v1 optional cache-miss policy is unchanged. A damaged parallel
                # producer is not permission to regenerate under the same key.
                if value.get("schema_version") == 2 or (receipt.parent/MANIFEST).exists() or any(receipt.parent.glob("part-*.log")):
                    raise PathError("TGS sealed parallel producer failed verification")
                continue
        return None

    def run(self, kind, argv):
        self.live_owner()
        streams = {}
        for fd,name in ((1,"stdout"),(2,"stderr")):
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise PathError("TGS command streams must target owned native files")
            path = owned(self.root,Path(os.readlink(f"/proc/self/fd/{fd}")))
            if path.parent != self.native or os.fstat(fd).st_size or os.lseek(fd,0,os.SEEK_CUR):
                raise PathError("TGS command output is not a fresh native stream")
            streams[name] = path
        prefix = Path(option(self.request["command"],"--output")).name
        stage = (kind,streams["stdout"].name)
        if stage not in [(k,prefix+"."+suffix) for k,suffix in phases(self.request["command"])]:
            raise PathError("unexpected TGS native command phase")
        expected_threads = str(self.request["session"]["threads"])
        if argv.count("-t") != 1 or option(argv,"-t") != expected_threads:
            raise PathError("TGS command changed the native thread budget")
        real = Path(self.request["command"][1]).parent/kind
        # Correction substeps in the native driver do not all forward --minmap_arg.
        fraction = self.request["session"]["native_binding"].get("native_recipe", {}).get("minimap_filter")
        if kind == "minimap2" and fraction and "-f" not in argv:
            argv = ["-f", fraction, *argv]
        count = 2 if kind == "minimap2" else 3
        if len(argv) < count:
            raise PathError("TGS command lacks its native input files")
        facts,identities,aliases = {},{},{}
        links = {v: path_links(v) for v in argv[-count:]}  # lexical paths, before input_fact resolves aliases
        for number,value in enumerate(argv[-count:]):
            path,fact,identity = self.input_fact(value)
            facts[str(number)],identities[path] = fact,identity
            aliases[Path(value)] = path
        program_fact,program_identity = file_fact(real)
        identities[real] = program_identity
        normalized = []
        for value in argv:
            for path,role in ((self.native,"@native"),(automatic_dir(self.root, 'tgsgapcloser') / "01_inputs"/self.run_id,"@inputs")):
                if value == str(path) or value.startswith(str(path)+"/"):
                    value = role+value[len(str(path)):]; break
            normalized.append(value)
        unit = {"kind":"tgs.command","program":kind,"argv":normalized,"binary":str(real),
                "binary_sha256":program_fact["sha256"],"stdout":streams["stdout"].name,"stderr":streams["stderr"].name}
        binding = {"session":self.request["session"],"unit":unit,"inputs":facts}
        key = fingerprint(binding)
        temporary = self.directory/("incomplete-"+key+"-"+uuid.uuid4().hex); temporary.mkdir()
        seal(temporary/"attempt.json",{"binding":binding,"event":"native_command_started"})
        plain = not any(links.values())
        strong_ids = {p: path_identity(p) for p in aliases.values()}
        cached,origin,started = self.find(key,binding,plain),None,time.monotonic()
        def check_inputs():
            self.live_owner()
            if (any(stat_key(path) != identity for path,identity in identities.items())
                    or any(alias.resolve() != path for alias, path in aliases.items())
                    or any(path_links(v) != old for v, old in links.items())):
                raise PathError("TGS native command consumed a changing input")

        def check_v2_inputs():
            check_inputs()
            if any(path_identity(p) != identity for p, identity in strong_ids.items()):
                raise PathError("TGS live source changed during parallel command")

        if plain and (cached is None or cached[1]["schema_version"] == 2):
            if self.try_v2(real, argv, binding, key, cached, streams, temporary, started, check_v2_inputs):
                return 0
        check_inputs()
        if not plain and kind == "minimap2":
            for i, path in enumerate(argv[-count:]):
                if file_fact(path, fast=True)[0] != facts[str(i)]:
                    raise PathError("TGS serial alias differs from sealed input")
        if cached is None:
            process = subprocess.run([str(real),*argv])
            if process.returncode:
                seal(temporary/"failure.json",{"returncode":process.returncode,"command":[str(real),*argv]})
                return process.returncode
        else:
            receipt,producer = cached
            shutil.copyfile(receipt,temporary/"producer.json")
            if checked_json(self.root,temporary/"producer.json") != producer:
                raise PathError("TGS unit producer changed while restoring")
            for fd,name in ((1,"stdout"),(2,"stderr")):
                with (receipt.parent/stream_file(kind,name)).open("rb") as source, os.fdopen(os.dup(fd),"wb") as destination:
                    shutil.copyfileobj(source,destination)
            origin = {"run_id":producer["run_id"],"receipt":receipt.relative_to(self.root).as_posix(),
                      "receipt_sha256":digest(temporary/"producer.json")}
        check_inputs()
        result = persisted_stream_result(kind, streams["stdout"])
        artifacts = {}
        for name in ("stdout", "stderr"):
            fact,before = file_fact(streams[name])
            if cached is not None and fact["sha256"] != producer["artifacts"][stream_file(kind,name)]:
                raise PathError("TGS replayed stream differs from original producer")
            try:
                os.link(streams[name],temporary/stream_file(kind,name))
            except OSError:
                shutil.copyfile(streams[name],temporary/stream_file(kind,name))
            if ((temporary/stream_file(kind,name)).stat().st_size != fact["bytes"] or stat_key(streams[name]) != before
                    or strict_verify() and digest(temporary/stream_file(kind,name)) != fact["sha256"]):
                raise PathError("TGS command stream changed while sealing")
            artifacts[stream_file(kind,name)] = fact["sha256"]
        if origin:
            artifacts["producer.json"] = origin["receipt_sha256"]
        value = {"schema":SCHEMA,"schema_version":1,"status":"completed","tool":"tgsgapcloser","run_id":self.run_id,
                 "key":key,"binding":binding,"origin":origin,"artifacts":artifacts,"result":result,
                 "execution":{"computed":origin is None,"returncode":0,"seconds":time.monotonic()-started}}
        validate_bundle(self.root,temporary/RECEIPT,value,receipt_required=False)
        seal(temporary/RECEIPT,value)
        final = self.directory/key
        if final.exists() or final.is_symlink():
            raise PathError("TGS command phase executed twice")
        os.rename(temporary,final); sync_directories(self.directory)
        return 0


    def try_v2(self, real, argv, binding, key, cached, streams, bundle, started, check_inputs):
        raw_mode = (os.environ.get("CGAT_TGS_PARALLEL_PARTS") or "").strip().lower()
        parallel_disabled = raw_mode in ("0", "1", "off", "false")
        if cached is None and (parallel_disabled or not index_limit(argv)):
            return False
        final = self.directory/key
        if final.exists() or final.is_symlink():
            raise PathError("TGS command phase executed twice")
        # Both publication streams reside on the native filesystem. No copy or
        # validation ever writes into a shell-owned output descriptor.
        # Cleanup order on failure: archive links/pending receipt, staged
        # streams, then scratch reservations (which cover both filesystems).
        with ExitStack() as leases, tempfile.TemporaryDirectory(dir=self.native, prefix=".tgs-streams-") as workdir, \
                clean_failed_bundle(bundle), ExitStack() as handles:
            work = Path(workdir)
            paf, err = work/"stdout.paf", work/"stderr.log"
            origin = None
            if cached is not None:
                receipt, producer = cached
                # Replaying makes private copies too; it is not a license to
                # bypass filesystem/quota accounting for a large historical PAF.
                stream_bytes = sum((receipt.parent/n).stat().st_size for n in (paf.name, err.name))
                archive_bytes = sum((receipt.parent/n).stat().st_size for n in producer["artifacts"]) + receipt.stat().st_size
                try:
                    leases.enter_context(scratch_budget(self.native, max(1, stream_bytes)))
                    leases.enter_context(scratch_budget(self.directory, max(1, archive_bytes)))
                except SerialOnly as exc:
                    raise PathError("insufficient scratch for private TGS replay") from exc
                for name, expected in producer["artifacts"].items():
                    destination = work/name if name in (paf.name, err.name) else bundle/name
                    copy_private(receipt.parent/name, destination)
                    if (destination.stat().st_size != (receipt.parent/name).stat().st_size
                            or (name != "stdout.paf" or strict_verify()) and digest(destination) != expected):
                        raise PathError("TGS changed parallel replay artifact")
                copy_private(receipt, bundle/"producer.json")
                validate_producer_anchor(self.root, receipt, producer, copied=bundle/"producer.json")
                if checked_json(self.root, bundle/"producer.json") != producer:
                    raise PathError("TGS replayed producer receipt changed")
                origin = dict(run_id=producer["run_id"], receipt=receipt.relative_to(self.root).as_posix(),
                              receipt_sha256=digest(bundle/"producer.json"))
                artifacts = {**producer["artifacts"], "producer.json": origin["receipt_sha256"]}
            else:
                plan = parallel_command(real, argv, binding, bundle, paf, check_inputs, leases, lease_dirs=(self.directory, self.native))
                if plan is None:
                    return False
                err.write_bytes(b"CGAT parallel minimap2: native stderr is sealed in per-part logs (parallel.json).\n")
                artifacts = {paf.name: plan["stdout_sha256"], err.name: digest(err), MANIFEST: digest(bundle/MANIFEST),
                             **{f"part-{r['ordinal']}.log": r["stderr_sha256"] for r in plan["parts"]}}
            for src, fd in ((paf, 1), (err, 2)):
                src.chmod(stat.S_IMODE(os.fstat(fd).st_mode))
                try:
                    os.link(src, bundle/src.name)
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                    copy_private(src, bundle/src.name)
            result = stream_result("minimap2", paf)
            value = dict(schema=SCHEMA, schema_version=2, status="completed", tool="tgsgapcloser", run_id=self.run_id,
                         key=key, binding=binding, origin=origin, artifacts=artifacts, result=result,
                         execution=dict(computed=origin is None, returncode=0, seconds=time.monotonic()-started))
            # All artifacts, not just the JSON seals, must be durable on their
            # own mount. Historical target digests are not live input proof.
            files = [bundle/n for n in artifacts] + [paf, err]
            stamps = {p: path_identity(p) for p in files}
            for p in files:
                with p.open("rb") as f:
                    os.fsync(f.fileno())
            sync_directories(work, bundle)
            validate_bundle(self.root, bundle/RECEIPT, value, receipt_required=False)
            m = checked_json(self.root, bundle/MANIFEST)
            if strict_verify():
                spans = fasta_parts(Path(argv[-2]), index_limit(argv), binding["inputs"]["0"])
                if (len(spans) != len(m["parts"]) or any(any(r[k] != v for k,v in span.items())
                        for r,span in zip(m["parts"],spans)) or file_fact(Path(argv[-1]))[0] != binding["inputs"]["1"]):
                    raise PathError("TGS parallel manifest differs from live inputs")
                if digest(paf) != artifacts[paf.name] or digest(err) != artifacts[err.name]:
                    raise PathError("TGS private publication stream changed")
            # Prepare the receipt privately. Only a completed inventory directory
            # is selectable; PAF is the last native stream to become visible.
            pending = bundle/"pending.json"
            seal(pending, value)
            receipt_fd = handles.enter_context(open_bound(pending))
            raw = receipt_bytes(receipt_fd, pending)
            if json.loads(raw) != {**value, "payload_sha256": fingerprint(value)}:
                raise PathError("TGS private receipt changed before publication")
            stamps[pending] = bound_stamp(receipt_fd, pending)
            check_inputs()
            if any(path_identity(p) != stamp for p, stamp in stamps.items()):
                raise PathError("TGS parallel artifacts changed before publication")
            published = []
            installed = False
            try:
                for src, name in ((err, "stderr"), (paf, "stdout")):
                    os.replace(src, streams[name]); published.append(name)
                sync_directories(self.native)
                os.rename(pending, bundle/RECEIPT)
                sync_directories(bundle)
                os.rename(bundle, final); installed = True
                sync_directories(self.directory)
                # Rename may change ctime. Verify the actual installed inode
                # and its complete sealed bytes, not the old temporary name.
                receipt_bytes(receipt_fd, final/RECEIPT, raw)
            except BaseException:
                for name in reversed(published):
                    # Rebind the shell's descriptors to fresh, unshared files;
                    # otherwise the outer error handler writes to an unlinked log.
                    with (work/name).open("xb") as restored:
                        fd = 2 if name == "stderr" else 1
                        os.fchmod(restored.fileno(), stat.S_IMODE(os.fstat(fd).st_mode))
                        os.replace(work/name, streams[name]); os.dup2(restored.fileno(), fd)
                if installed:
                    os.rename(final, bundle)
                (bundle/RECEIPT).unlink(missing_ok=True)
                sync_directories(self.native, bundle, self.directory)
                raise
            return True


def validate_producer_anchor(root, receipt, value, *, copied=None):
    jobs = receipt.parents[2]
    owner = checked_json(root, jobs/OWNER)
    request = checked_json(root, jobs/REQUEST)
    summary = checked_json(root, jobs/SUMMARY)  # even a running attempt has an initial inventory
    status = owner["status"]
    if (status not in ("running", "finished") or summary["status"] != status
            or summary["schema"] != "cgat.native-refinement-substeps" or summary["schema_version"] != 1
            or not (owner["run_id"] == request["run_id"] == summary["run_id"] == jobs.name == value["run_id"])
            or owner["request_sha256"] != digest(jobs/REQUEST) or request["tool"] != "tgsgapcloser"
            or summary["tool"] != request["tool"] or summary["native_command"] != request["command"]
            or summary["session"] != request["session"] or request["session"] != value["binding"]["session"]
            or (status == "finished" and (type(owner["returncode"]) is not int or type(summary["native_returncode"]) is not int
                                          or owner["returncode"] != summary["native_returncode"]))
            or (status == "running" and summary["native_returncode"] is not None)):
        raise PathError("TGS producer owner and summary disagree")
    rows = [r for r in summary["units"] if r["key"] == value["key"]]
    sha = digest(receipt)
    if copied is not None and digest(copied) != sha:
        raise PathError("TGS copied producer receipt changed")
    if status == "running" and not rows:
        return  # unit was sealed before the interrupted driver's final summary
    expected = dict(key=value["key"], receipt=receipt.relative_to(root).as_posix(), receipt_sha256=sha,
                    unit=value["binding"]["unit"], result=value["result"], origin=value["origin"], reused=value["origin"] is not None)
    if rows != [expected]:
        raise PathError("TGS parallel producer summary does not authenticate receipt")


@contextmanager
def clean_failed_bundle(bundle):
    try:
        yield
    except BaseException:
        # Names are from this newly created attempt, not the producer. Never
        # truncate a link: it may share its inode with another staged stream.
        for name in ("stdout.paf", "stderr.log", "pending.json", RECEIPT, "producer.json", MANIFEST):
            (bundle/name).unlink(missing_ok=True)
        raise


def receipt_bytes(stream, path, expected=None):
    stamp = bound_stamp(stream, path)
    stream.seek(0)
    raw = stream.read()
    bound_stamp(stream, path, stamp)
    if expected is not None and raw != expected:
        raise PathError("TGS installed receipt bytes changed")
    return raw


def copy_private(src, dst):
    with src.open("rb") as source, dst.open("xb") as destination:
        shutil.copyfileobj(source, destination, CHUNK)


def persisted_stream_result(kind, path):
    # The child has exited, but a parallel filesystem can still have pending
    # stream metadata. Flush inherited output descriptors before the first
    # read/identity check, not after parsing or hashing the redirected files.
    for fd in (1, 2):
        os.fsync(fd)
    return stream_result(kind, path)


def stream_result(kind, path):
    if kind == "minimap2":
        if strict_verify():
            return validate_paf(path,allow_empty=True,require_cigar=False)
        try:
            paf_edges(path, allow_empty=True)
        except ValueError as exc:
            raise PathError("invalid completed native PAF") from exc
        # Retain exact record counts for the existing receipt schema.
        with path.open("rb") as stream:
            records = 0
            last = b""
            for block in iter(lambda: stream.read(CHUNK), b""):
                records += block.count(b"\n")
                last = block[-1:]
        records += int(bool(last) and last != b"\n")
        return {"records": records, "outcome": "aligned" if records else "empty_alignment"}
    if kind != "racon":
        raise PathError("unsupported TGS native command")
    if path.stat().st_size == 0:
        return {"outcome":"empty_correction","records":{}}
    try:
        from refinement_native_checkpoint import fasta_facts
    except ModuleNotFoundError:
        from .refinement_native_checkpoint import fasta_facts
    _,records,_ = fasta_facts(path,None)
    return {"outcome":"corrected_fasta","records":records}


def validate_parallel(root, directory, value):
    """Offline closure: re-slice the combined stream (including zero-byte parts).

    Without source FASTAs, shard digests are bound historical evidence, not
    reverified input bytes. Live admission recomputes every span before publish.
    """
    m = checked_json(root, directory/MANIFEST)
    binding, unit = value["binding"], value["binding"]["unit"]
    logical = m["logical_argv"]
    rows = m["parts"]
    producer_id = (value["origin"] or value)["run_id"]
    # Offline replay may be under a relocated root. The producer paths in
    # actual argv stay literal; validate normalized roles by their owned suffix.
    normalized = list(logical[1:])
    for i, arg in enumerate(unit["argv"]):
        for role, subdir in (("@native/", "03_native"), ("@inputs/", "01_inputs")):
            if arg.startswith(role) and i < len(normalized):
                suffix = f"/{subdir}/{producer_id}/" + arg[len(role):]
                if normalized[i].endswith(suffix):
                    normalized[i] = arg
    limit = index_limit(logical[1:])
    if (m["schema"] != "cgat.tgs.parallel-parts" or m["schema_version"] != 2
            or not limit or normalized != unit["argv"] or logical[0] != unit["binary"]
            or unit["program"] != "minimap2" or unit["stdout"] not in ("tgs.fill.paf", "tgs.sub.paf")
            or m["binding_sha256"] != fingerprint(binding) or not isinstance(rows, list) or len(rows) < 2
            or m["version"] != MM_VERSION or m["binary_sha256"] != unit["binary_sha256"]
            or m["stdout_sha256"] != value["artifacts"]["stdout.paf"]):
        raise PathError("TGS parallel manifest does not identify the logical command")
    artifacts = {MANIFEST}
    offset = 0
    with owned(root, directory/"stdout.paf").open("rb") as paf:
        for i, row in enumerate(rows):
            log = f"part-{i}.log"
            artifacts.add(log)
            cmd = row["argv"]
            t = int(option(cmd, "-t"))
            shard = Path(cmd[-2])
            # Original v2 manifests have a named shard and the literal query;
            # current workers use pinned read-only inode handles for both.
            worker_cmd = part_command(logical, shard, t, m["mid_occ"] if i else None)
            pinned = re.fullmatch(r"/proc/([1-9][0-9]*)/fd/[0-9]+", str(shard))
            if pinned and re.fullmatch(r"/proc/" + pinned[1] + r"/fd/[0-9]+", cmd[-1]) and cmd[-1] != cmd[-2]:
                worker_cmd[-1] = cmd[-1]
            elif not (pinned and cmd[-1] == logical[-1]) and shard.name != f"part-{i}.fa":
                raise PathError("TGS parallel worker input handles are invalid")
            if (row["ordinal"] != i or row["returncode"] != 0 or row["offset"] != offset
                    or not 0 < row["records"] <= row["bases"] < row["bytes"] or row["paf_bytes"] < 0
                    or (i < len(rows)-1 and row["bases"] <= limit)
                    or not re.fullmatch(r"[a-f0-9]{64}", row["target_sha256"])
                    or not 1 <= t <= int(option(logical, "-t"))
                    or cmd != worker_cmd
                    or row["mid_occ"] != m["mid_occ"] or row["stderr_sha256"] != value["artifacts"][log]
                    or strict_verify() and transfer(paf, None, row["paf_bytes"]) != row["paf_sha256"]):
                raise PathError("TGS parallel part evidence does not reproduce the command stream")
            if not strict_verify():
                paf.seek(row["paf_bytes"], 1)
            try:
                occ, sha = native_attestation(owned(root, directory/log).read_bytes(), row, cmd)
            except SerialOnly as exc:
                raise PathError("invalid sealed cutoff") from exc
            if occ != m["mid_occ"] or sha != row["stderr_sha256"]:
                raise PathError("TGS sealed native cutoff changed")
            offset += row["bytes"]
        if paf.tell() != os.fstat(paf.fileno()).st_size or offset != binding["inputs"]["0"]["bytes"]:
            raise PathError("TGS parallel part inventory is incomplete")
    return artifacts


def validate_bundle(root, receipt, value, *, receipt_required=True):
    kind = value["binding"]["unit"]["program"]
    expected = {stream_file(kind,name) for name in ("stdout","stderr")} | ({"producer.json"} if value["origin"] else set())
    if value["schema_version"] == 2:
        if value["execution"].get("computed") is not (value["origin"] is None):
            raise PathError("TGS inconsistent v2 producer state")
        expected |= validate_parallel(root, receipt.parent, value)
    if set(value["artifacts"]) != expected or value["execution"].get("returncode") != 0:
        raise PathError("TGS command output inventory/exit proof is incomplete")
    files = []
    for name,sha in value["artifacts"].items():
        path = owned(root,receipt.parent/name)
        if not path.is_file() or (strict_verify() or name != "stdout.paf") and digest(path) != sha:
            raise PathError("TGS unit artifact changed")
        files.append(path)
    if kind == "minimap2" and not strict_verify():
        paf_edges(receipt.parent / "stdout.paf", allow_empty=True)
    elif stream_result(kind,receipt.parent/stream_file(kind,"stdout")) != value["result"]:
        raise PathError("TGS stream does not reproduce the terminal unit")
    if value["origin"]:
        origin = value["origin"]
        producer = checked_json(root,receipt.parent/"producer.json")
        expected_origin = automatic_dir(root, 'tgsgapcloser') / "02_jobs"/origin["run_id"]/"native_units"/value["key"]/RECEIPT
        if (not re.fullmatch(r"[0-9a-f]{32}",origin["run_id"]) or origin["receipt"] != expected_origin.relative_to(root).as_posix()
                or origin["receipt_sha256"] != value["artifacts"]["producer.json"]
                or producer.get("schema") != SCHEMA or producer.get("schema_version") != value["schema_version"] or producer.get("status") != "completed"
                or producer.get("tool") != "tgsgapcloser" or producer.get("run_id") != origin["run_id"]
                or producer.get("key") != value["key"] or producer.get("binding") != value["binding"]
                or producer.get("result") != value["result"] or producer.get("origin") is not None
                or producer.get("execution",{}).get("computed") is not True or producer["execution"].get("returncode") != 0
                or producer.get("artifacts") != {k:v for k,v in value["artifacts"].items() if k != "producer.json"}):
            raise PathError("TGS original producer is not the completed command")
    return files+([receipt] if receipt_required else [])


def capture_units(root, run_id, code, *, required=False):
    jobs = automatic_dir(root, 'tgsgapcloser') / "02_jobs"/run_id
    if not (jobs/SUMMARY).exists() and not required:
        return []
    summary,request = checked_json(root,jobs/SUMMARY),checked_json(root,jobs/REQUEST)
    if (summary.get("schema") != "cgat.native-refinement-substeps" or summary.get("schema_version") != 1
            or summary.get("status") != "finished" or summary.get("tool") != "tgsgapcloser" or summary.get("run_id") != run_id
            or type(summary.get("native_returncode")) is not int or summary["native_returncode"] != code
            or summary["session"] != request["session"] or summary["native_command"] != request["command"]
            or request.get("tool") != "tgsgapcloser" or request.get("run_id") != run_id or request.get("source_sha256") != SOURCE_SHA):
        raise PathError("TGS native command summary does not close its producer")
    files = [jobs/SUMMARY,jobs/REQUEST,jobs/OWNER]
    owner = checked_json(root,jobs/OWNER)
    if owner.get("status") != "finished" or owner.get("run_id") != run_id or owner.get("returncode") != code or owner.get("request_sha256") != digest(jobs/REQUEST):
        raise PathError("TGS native owner did not finish")
    if set(request["driver_files"]) != {"native_driver.sh","native_commands/minimap2","native_commands/racon"}:
        raise PathError("TGS driver inventory is incomplete")
    for name,sha in request["driver_files"].items():
        if name not in {"native_driver.sh","native_commands/minimap2","native_commands/racon"}:
            raise PathError("TGS driver inventory has an unknown file")
        path = owned(root,jobs/name)
        if not path.is_file() or (strict_verify() or name != "stdout.paf") and digest(path) != sha:
            raise PathError("TGS owned driver/wrapper changed")
        files.append(path)
    wanted = [(kind,Path(option(request["command"],"--output")).name+"."+suffix) for kind,suffix in phases(request["command"])]
    seen = []
    for row in summary["units"]:
        key = row["key"]
        if not re.fullmatch(r"[0-9a-f]{64}",key) or key in seen:
            raise PathError("TGS unit key is invalid/duplicated")
        seen.append(key)
        receipt = owned(root,jobs/"native_units"/key/RECEIPT)
        value = checked_json(root,receipt)
        if (value.get("schema") != SCHEMA or value.get("schema_version") not in (1, 2) or value.get("status") != "completed"
                or value.get("tool") != "tgsgapcloser" or value.get("run_id") != run_id or value.get("key") != key
                or row["receipt"] != receipt.relative_to(root).as_posix() or row["receipt_sha256"] != digest(receipt)
                or fingerprint(value["binding"]) != key or value["binding"]["session"] != request["session"]
                or row["unit"] != value["binding"]["unit"] or row["result"] != value["result"] or row["origin"] != value["origin"]
                or type(row["reused"]) is not bool or row["reused"] != bool(value["origin"])
                or value["execution"]["computed"] is not (not row["reused"])):
            raise PathError("TGS native command closure changed")
        if row["unit"].get("kind") != "tgs.command":
            raise PathError("TGS unit has an unknown consumer")
        files += validate_bundle(root,receipt,value)
    actual = [(row["unit"]["program"],row["unit"]["stdout"]) for row in summary["units"]]
    if actual != wanted:
        raise PathError("TGS native units do not cover every expected alignment/correction phase")
    return list(dict.fromkeys(files))


def main():
    args = sys.argv[1:]
    if len(args) < 2 or args[0] != "--request":
        raise PathError("TGS wrapper requires its sealed request")
    request_path = Path(args[1]).absolute(); root = native_request_root(request_path)
    request = checked_json(root,request_path)
    if (request.get("schema") != "cgat.native-refinement-launch" or request.get("tool") != "tgsgapcloser"
            or request.get("run_id") != request_path.parent.name or request.get("root") != str(root)
            or request.get("helpers") != helper_hashes("tgsgapcloser") or request["session"]["helpers"] != request["helpers"]
            or request.get("jobs") != str(request_path.parent) or request.get("cwd") != str(Path.cwd())
            or request_path != automatic_dir(root, 'tgsgapcloser') / "02_jobs"/request["run_id"]/REQUEST):
        raise PathError("TGS native launcher does not match its owned attempt")
    if len(args) > 2:
        if len(args) < 5 or args[2] != "--program" or args[3] not in {"minimap2","racon"} or args[4] != "--":
            raise PathError("unsupported TGS wrapper command")
        return TgsUnits(request).run(args[3],args[5:])
    store = TgsUnits(request,create=True)
    for name,payload in generated_files(request).items():
        path = owned(root,store.jobs/name)
        if path.read_bytes() != payload:
            raise PathError("TGS materialized driver is not the declared source-only instrumentation")
    if list(store.native.glob("done_*tag")):
        raise PathError("TGS fresh attempt already has unsealed native done tags")
    owner = {"schema":"cgat.native-command-owner","run_id":store.run_id,"pid":os.getpid(),"start":process_identity(os.getpid()),
             "request_sha256":digest(request_path),"status":"running"}
    seal(store.jobs/OWNER,owner)
    code = 1
    try:
        code = subprocess.run(request["driver_command"]).returncode
    finally:
        seal(store.jobs/OWNER,{**owner,"status":"finished","returncode":code})
        store.write_summary(code)
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print("CGAT TGS recovery error: "+str(error),file=sys.stderr)
        sys.exit(2)
