"""One deterministic native invocation per selected refinement tool.

Reads support is a pinned recipe decision, not inferred from executable names.
No user-supplied corrected-reads assertion is required. Native TGS ONT Racon is
an explicit logged stage; no extra external correction pipeline is introduced.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import os
import hashlib
import json
from pathlib import Path
import re
import shlex
import socket
import shutil
import sys
import tempfile

try:
    from project_minimap import project_policy
    from refinement_reads import prepare_ont_quality_cache_dir
    from refinement_tools import TOOLS, ToolError, load_lock, source_location, validate_runtime, fingerprint
    from refinement_presets import defaults as default_degap, degap_args, merge_overrides, needs_degap_parts
except ModuleNotFoundError:
    from .project_minimap import project_policy
    from .refinement_reads import prepare_ont_quality_cache_dir
    from .refinement_tools import TOOLS, ToolError, load_lock, source_location, validate_runtime, fingerprint
    from .refinement_presets import defaults as default_degap, degap_args, merge_overrides, needs_degap_parts


@dataclass(frozen=True)
class Invocation:
    tool: str
    command: tuple[str, ...]
    cwd: Path
    environment: dict[str, str]
    required_outputs: tuple[str, ...]
    recipe: dict


def select_tools(value: str | None, *, has_reads: bool) -> tuple[str, ...]:
    if value is None:
        return ("degap",) if has_reads else ()
    if value == "none":
        return ()
    selected = list(TOOLS) if value == "all" else value.split(",")
    if not selected or any(name not in TOOLS for name in selected) or len(set(selected)) != len(selected):
        raise ToolError("--gapfill-tools requires unique comma-separated degap,tgsgapcloser,quartet,lrgapcloser or none")
    if not has_reads:
        raise ToolError("selected refinement tools require --hifi and/or --ont reads")
    return tuple(name for name in TOOLS if name in selected)


def select_reads(tool: str, groups: dict) -> dict:
    if tool not in TOOLS or set(groups) != {"hifi", "ont"}:
        raise ToolError("invalid tool/reads selection")
    if any(not isinstance(paths, list) or any(not isinstance(p, str) or not p for p in paths) for paths in groups.values()):
        raise ToolError("reads inputs must be path lists")
    groups = {kind: [str(Path(path).resolve()) for path in groups[kind]] for kind in ("hifi", "ont")}
    seen = [path for paths in groups.values() for path in paths]
    if not seen or len(seen) != len(set(seen)):
        raise ToolError("reads must be nonempty and cannot be supplied twice or as both technologies")
    selected = {kind: list(paths) for kind, paths in groups.items()}
    if tool in {"tgsgapcloser", "lrgapcloser"}:
        selected["ont" if groups["hifi"] else "hifi"] = []
    ignored = {kind: [path for path in paths if path not in selected[kind]] for kind, paths in groups.items()}
    return {"selected": selected, "unused": ignored,
            "mode": "mixed" if all(selected.values()) else "hifi" if selected["hifi"] else "ont"}


def native_safe_path(path: Path):
    # The pinned upstream shell writers interpolate paths. A list argv alone
    # cannot make their nested shell strings safe. Fail before invoking them.
    if re.fullmatch(r"[A-Za-z0-9_./-]+", str(path.absolute())) is None:
        raise ToolError("native refinement workspace/runtime paths cannot contain spaces or shell metacharacters")


def filtered_options(options, fraction):
    # Pinned refinement drivers accept one native option string. Replace, never stack -f.
    if not fraction:
        return options
    words = shlex.split(options)
    result = []
    while words:
        arg = words.pop(0)
        if arg == "-f":
            words.pop(0)
        elif not arg.startswith("-f"):
            result.append(arg)
    return shlex.join([*result, "-f", fraction])


def _count_baseline_gaps(baseline: Path, limit: int) -> int | None:
    """Count >=100 bp N-gaps in baseline FASTA, stopping once limit is reached."""
    if not baseline.is_file():
        return None
    gaps = 0
    n_run = 0
    in_gap = False
    with baseline.open("rb") as handle:
        for line in handle:
            if line.startswith(b">"):
                n_run = 0
                in_gap = False
                continue
            if b"N" not in line and b"n" not in line:
                n_run = 0
                in_gap = False
                continue
            for ch in line.rstrip(b"\r\n"):
                if ch in (78, 110):  # N, n
                    n_run += 1
                    if not in_gap and n_run >= 100:
                        gaps += 1
                        in_gap = True
                        if gaps >= limit:
                            return gaps
                else:
                    n_run = 0
                    in_gap = False
    return gaps


class BrokerUnreachableError(ToolError):
    """Raised only when a configured resource broker endpoint is missing or unconnectable."""


def broker_control(env, op, **fields):
    # Only the attempt guardian owns a reservation; control calls never reserve twice.
    address = env.get("CGAT_RESOURCE_BROKER", "")
    if not os.path.isabs(address):
        raise BrokerUnreachableError("incomplete resource broker environment")
    message = dict(op=op, scope=env.get("CGAT_RESOURCE_SCOPE", ""), **fields)
    if env.get("CGAT_RESOURCE_TOKEN"):
        message["token"] = env["CGAT_RESOURCE_TOKEN"]
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        try:
            sock.connect(address)
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            raise BrokerUnreachableError(str(exc)) from exc
        try:
            sock.sendall(json.dumps(message).encode() + b"\n")
            with sock.makefile("rb") as reply:
                raw = reply.readline(16384)
            if not raw or not raw.endswith(b"\n"):
                raise ToolError("malformed resource broker reply")
            result = json.loads(raw)
        except ToolError:
            raise
        except (OSError, ValueError, TypeError) as exc:
            raise ToolError(f"resource broker protocol error during {op}: {exc}") from exc
    if not isinstance(result, dict) or result.get("status") not in (("grant", "queued") if op == "request" else ("ok",)):
        reason = result.get("reason") if isinstance(result, dict) else None
        raise ToolError(f"resource broker refused {op}" + (f": {reason}" if reason else ""))
    return result


def worker_limit(name, threads, requested=None):
    cap = os.environ.get('CGAT_' + name + '_MAX_WORKERS')
    if cap is not None and (not cap.isascii() or not cap.isdecimal() or int(cap) < 1):
        raise ToolError('invalid worker limit for ' + name)
    if cap is not None:
        requested = min(int(cap), requested) if requested is not None else int(cap)
    if "CGAT_RESOURCE_BROKER" in os.environ:
        try:
            broker_control(os.environ, "status")
        except BrokerUnreachableError as exc:
            if os.environ.get("CGAT_STRICT_VERIFY") == "1":
                raise
            print(f"[REFINEMENT] resource broker unavailable ({exc}); falling back to safe local cap", file=sys.stderr)
            return min(4, threads, 4 if requested is None else requested)
        raise ToolError("broker-configured native work requires an attempt lease")
    if "CGAT_REFINE_GRANTED_CPU" in os.environ:
        raw_granted = os.environ["CGAT_REFINE_GRANTED_CPU"]
        if not raw_granted.isascii() or not raw_granted.isdecimal():
            raise ToolError("invalid attempt CPU grant")
        granted = int(raw_granted)
        if not 0 < threads <= granted:
            raise ToolError("requested threads exceed attempt lease")
        return min(threads, requested) if requested is not None else threads
    return 4 if requested is None else requested


# Launch-time planning envelope including bursts, not a live reservation.
DEGAP_WORKER_RAM_BYTES = 24 * 1024**3
DEGAP_DEFAULT_MAX_WORKERS = 12


def _fallback_cgroup_reclaimable_bytes(stat_path, *, v2):
    """Fallback clean unmapped file cache estimate if degap_core is not importable."""
    try:
        if not stat_path.is_file():
            return 0
        stats = {}
        for line in stat_path.read_text().splitlines():
            parts = line.split()
            if len(parts) == 2:
                try:
                    stats[parts[0]] = int(parts[1])
                except ValueError:
                    continue
        if v2:
            file_lru = stats.get("inactive_file", 0) + stats.get("active_file", 0)
            non_reclaim = stats.get("file_mapped", 0) + stats.get("file_dirty", 0) + stats.get("file_writeback", 0)
        else:
            inactive = stats.get("total_inactive_file", stats.get("inactive_file", 0))
            active = stats.get("total_active_file", stats.get("active_file", 0))
            mapped = stats.get("total_mapped_file", stats.get("mapped_file", 0))
            dirty = stats.get("total_dirty", stats.get("dirty", 0))
            writeback = stats.get("total_writeback", stats.get("writeback", 0))
            file_lru = inactive + active
            non_reclaim = mapped + dirty + writeback
        return max(0, file_lru - non_reclaim)
    except OSError:
        return 0


def _fallback_declared_memory_cap_bytes(env=None):
    """Fallback declared allocation ceiling parser if degap_core is not importable."""
    env = os.environ if env is None else env

    def positive(key):
        value = str(env.get(key, "")).strip()
        return int(value) if re.fullmatch(r"[0-9]{1,20}", value) else 0

    explicit = []
    for key in ("GPM_JOB_MEMORY_LIMIT_BYTES", "GPM_REFINEMENT_MEMORY_BYTES"):
        if key in env:
            val = positive(key)
            if not val:
                return 0
            explicit.append(val)
    lsf_units = {
        "KB": 1 << 10, "MB": 1 << 20, "GB": 1 << 30,
        "TB": 1 << 40, "PB": 1 << 50, "EB": 1 << 60,
    }
    lsf_mem = positive("LSB_DJOB_MEMLIMIT")
    lsf_cap = 0
    if lsf_mem:
        lsf_unit = (str(env.get("LSF_UNIT_FOR_LIMITS", "")).strip() or "KB").upper()
        if lsf_unit not in lsf_units:
            return 0
        lsf_cap = lsf_mem * lsf_units[lsf_unit]
    slurm_mem_per_cpu = positive("SLURM_MEM_PER_CPU")
    slurm_per_cpu_cap = (
        (slurm_mem_per_cpu * (positive("SLURM_CPUS_ON_NODE") or 1)) << 20
        if slurm_mem_per_cpu
        else 0
    )
    caps = (
        *explicit,
        positive("PBS_JOB_MEMORY_LIMIT_BYTES"),
        positive("SGE_JOB_MEMORY_LIMIT_BYTES"),
        positive("SLURM_MEM_PER_NODE") << 20,
        slurm_per_cpu_cap,
        lsf_cap,
    )
    return min((cap for cap in caps if cap), default=None)


def _direct_bridge_memory_helpers():
    """Reuse pinned DirectBridge memory helpers when bundled; fall back cleanly if absent."""
    try:
        if __package__:
            from .degap_core.bin.DirectBridge import (
                _cgroup_reclaimable_bytes,
                _declared_memory_cap_bytes,
            )
        else:
            from degap_core.bin.DirectBridge import (
                _cgroup_reclaimable_bytes,
                _declared_memory_cap_bytes,
            )
        return _declared_memory_cap_bytes, _cgroup_reclaimable_bytes
    except ModuleNotFoundError:
        return _fallback_declared_memory_cap_bytes, _fallback_cgroup_reclaimable_bytes


def _host_available_bytes(proc):
    try:
        for row in (proc / "meminfo").read_text().splitlines():
            if row.startswith("MemAvailable:"):
                val = int(row.split()[1])
                if val >= 0:
                    return val * 1024
    except (OSError, ValueError, IndexError):
        pass
    try:
        pages, size = os.sysconf("SC_AVPHYS_PAGES"), os.sysconf("SC_PAGE_SIZE")
        if pages >= 0 and size > 0:
            return pages * size
    except (AttributeError, OSError, ValueError):
        pass
    return None


def _memory_groups(proc, root):
    """Include the visible root even with a namespace-relative /../ membership."""
    try:
        if __package__:
            from .lgz_core.memory_scope import mount_scope
        else:
            from lgz_core.memory_scope import mount_scope
    except ModuleNotFoundError:
        mount_scope = None

    try:
        rows = (proc / "self/cgroup").read_text().splitlines()
    except (FileNotFoundError, NotADirectoryError):
        return
    for row in rows:
        if not row:
            continue
        _, controllers, member = row.split(":", 2)
        v2 = not controllers
        if not v2 and "memory" not in controllers.split(","):
            continue
        if not member.startswith("/"):
            raise ValueError("invalid cgroup path")
        # Retain any visible prefix, but never traverse above a mount.
        member = re.split(r"/\.\.(?:/|$)", member, maxsplit=1)[0] or "/"
        mounts = []
        if mount_scope is not None:
            try:
                mounts = list(mount_scope(proc, v2, member))
            except (PermissionError, FileNotFoundError):
                mounts = []
        if not mounts:
            roots = [root if v2 else root / "memory"]
            if "," in controllers and "/" not in controllers and ".." not in controllers:
                roots.append(root / controllers)
            mounts = [(base, base / member.lstrip("/"), None) for base in roots]
        for base, leaf, _ in mounts:
            for group in (leaf, *leaf.parents):
                yield group, v2
                if group == base:
                    break


def _declared_memory_bytes():
    """Use DirectBridge's allocation ceilings plus unit-bearing PBS/SGE exports."""
    declared_cap_fn, _ = _direct_bridge_memory_helpers()
    declared = declared_cap_fn()
    if declared == 0:
        raise ToolError("invalid explicit memory limit or LSF unit")
    bounds = [] if declared is None else [declared]
    for key in ("PBS_RESC_MEM", "SGE_H_VMEM"):
        if key in os.environ:
            value = os.environ[key].strip().upper()
            if value in ("UNLIMITED", "INFINITY", "NONE"):
                continue
            match = re.fullmatch(r"([0-9]{1,20})(?:\.([0-9]{1,6}))?(?:([KMGTPE])(?:I?B)?|B)?", value)
            if not match:
                raise ToolError(f"invalid {key} memory limit")
            whole, frac, unit = match[1], match[2] or "", match[3] or ""
            power = ("", "K", "M", "G", "T", "P", "E").index(unit)
            size = (int(whole + frac) << (10 * power)) // (10 ** len(frac))
            if size < 1:
                raise ToolError(f"invalid {key} memory limit")
            bounds.append(size)
    return min(bounds, default=None)


def _available_memory_bytes(*, proc=Path("/proc"), cgroup_root=Path("/sys/fs/cgroup")):
    """Launch estimate only: unlike broker admission this needs no job ID or owner probe."""
    _, reclaimable_fn = _direct_bridge_memory_helpers()
    bounds = [n for n in (_declared_memory_bytes(), _host_available_bytes(proc)) if n is not None]
    try:
        for group, v2 in _memory_groups(proc, cgroup_root):
            limit = group / ("memory.max" if v2 else "memory.limit_in_bytes")
            try:
                value = limit.read_text().strip()
            except (PermissionError, FileNotFoundError):
                continue  # A hidden ancestor must not mask a readable root or leaf.
            if (v2 and value == "max") or (not v2 and value == "-1"):
                continue
            if not value.isascii() or not value.isdecimal():
                raise ValueError(f"invalid limit: {limit}")
            maximum = int(value)
            if maximum == 0:
                raise ValueError(f"zero limit: {limit}")
            if maximum >= 1 << 60:
                continue
            # Once a finite limit is known, missing usage is not an unlimited layer.
            usage = group / ("memory.current" if v2 else "memory.usage_in_bytes")
            value = usage.read_text().strip()
            if not value.isascii() or not value.isdecimal():
                raise ValueError(f"invalid usage: {usage}")
            used = int(value)
            reclaimable = reclaimable_fn(group / "memory.stat", v2=v2)
            headroom = maximum - max(0, used - reclaimable)
            bounds.append(max(0, headroom))
    except (OSError, ValueError, IndexError) as exc:
        raise ToolError(f"cannot determine cgroup memory headroom: {exc}") from exc
    return min(bounds, default=None)


def degap_worker_budget(
    baseline: Path,
    threads: int,
    *,
    max_workers: int | None = None,
    min_threads_per_worker: int = 8,
) -> tuple[int, int]:
    """Split DEGAP thread budget across parallel gap workers without oversubscribing."""
    if type(threads) is not int or threads < 1:
        raise ToolError("invalid DEGAP thread budget")
    if type(min_threads_per_worker) is not int or min_threads_per_worker < 1:
        raise ToolError("invalid minimum threads per DEGAP worker")
    if max_workers is not None and (type(max_workers) is not int or max_workers < 1):
        raise ToolError("invalid DEGAP worker limit")
    cpu_cap = max(1, threads // min_threads_per_worker)
    requested = min(DEGAP_DEFAULT_MAX_WORKERS, cpu_cap)
    if max_workers is not None:
        requested = min(requested, max_workers)
    cap = worker_limit("DEGAP", threads, requested)
    available = _available_memory_bytes()
    if available is None:
        mem_cap = 4
    elif available <= 0:
        mem_cap = 1
    else:
        usable = available * 4 // 5  # keep 20% free for other processes and estimation error
        mem_cap = max(1, usable // DEGAP_WORKER_RAM_BYTES)
    cap = min(cap, mem_cap)
    if cap <= 1:
        return 1, threads
    gap_count = _count_baseline_gaps(baseline, cap)
    if gap_count is None or gap_count <= 1:
        return 1, threads
    workers = min(gap_count, cap)
    return workers, max(1, threads // workers)


def _fast_runtime_check(prefix: Path, tool: str, definition: dict) -> dict:
    search_path = str(prefix / "bin") + os.pathsep + os.environ.get("PATH", "")
    required = {
        "degap": ("minimap2", "samtools"),
        "tgsgapcloser": ("tgsgapcloser", "minimap2"),
        "lrgapcloser": ("LR_Gapcloser.sh",),
        "quartet": ("minimap2",),
    }.get(tool, ())
    for binary in required:
        found = shutil.which(binary, path=search_path)
        if not found or not os.access(found, os.X_OK):
            raise ToolError(f"required executable missing or not executable for {tool}: {binary}")
    return {"tool": tool, "recipe": definition["recipe"], "version": definition["version"]}


def make_invocation(tool: str, baseline: Path, prepared_reads: dict, native_dir: Path, threads: int,
                    *, prefix: Path | None = None, runtime: dict | None = None, lock=None, jobs_dir: Path | None = None,
                    shared_degap=None, bridge_pool=None, project_root: Path | None = None, degap_parameters: dict | None = None,
                    tool_parameters: dict | None = None, include_degap_parts: bool | None = None,
                    read_subtraction: dict | None = None, read_subtraction_override: str | None = None,
                    ont_cache_root: Path | None = None) -> Invocation:
    if "CGAT_RESOURCE_BROKER" in os.environ:
        raise ToolError("native invocation requires the attempt lease owner")
    prefix = Path(prefix or sys.prefix).resolve()
    lock = lock or load_lock()
    if tool not in TOOLS or type(threads) is not int or threads < 1:
        raise ToolError("invalid refinement tool/thread budget")
    definition = lock["tools"][tool]
    if runtime is None:
        if os.environ.get("CGAT_STRICT_VERIFY") == "1":
            runtime = validate_runtime(prefix, lock, tool=tool)
        else:
            runtime = _fast_runtime_check(prefix, tool, definition)
    elif os.environ.get("CGAT_STRICT_VERIFY") == "1" and runtime.get("lock_sha256") != fingerprint(lock):
        raise ToolError("native invocation runtime belongs to a different tool lock")
    inputs = select_reads(tool, prepared_reads)
    reads = inputs["selected"]
    baseline, native_dir = baseline.absolute(), native_dir.absolute()
    for path in (prefix, baseline, native_dir, *(Path(p) for paths in reads.values() for p in paths)):
        native_safe_path(path)
    environment = dict(os.environ)
    environment.update(LC_ALL="C", LANG="C", PATH=str(prefix / "bin") + os.pathsep + environment.get("PATH", ""),
                       PYTHONDONTWRITEBYTECODE="1", OMP_NUM_THREADS=str(threads), GPM_TASK_THREADS=str(threads),
                       OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1", NUMEXPR_NUM_THREADS="1")
    for key in ("PYTHONPATH", "PYTHONHOME"):
        environment.pop(key, None)
    overrides = dict(tool_parameters) if isinstance(tool_parameters, dict) else {}
    recipe = {"name": definition["recipe"], "tool": tool, "version": definition["version"],
              "revision": definition["revision"], "runtime_sha256": fingerprint(runtime),
              "reads": inputs, "threads": threads, "parameters": definition.get("parameters", {}), "packaging_patches": definition.get("patches", [])}
    bash, python = str(prefix / "bin/bash"), str(prefix / "bin/python")
    # bash is not necessarily a conda package; using the system interpreter does
    # not substitute the pinned native tool or its declared scientific dependencies.
    if not Path(bash).is_file():
        bash = "/bin/bash"
    policy = project_policy(project_root) if project_root is not None and tool != "lrgapcloser" else {}
    recipe.update(policy)
    fraction = policy.get("minimap_filter")
    if tool == "degap":
        if fraction:
            # The pinned engine finds minimap2 on PATH; do not modify the engine or conda bin.
            bindir = (jobs_dir or native_dir.parent) / "mapper-bin"
            bindir.mkdir(parents=True, exist_ok=True)
            wrapper = bindir / "minimap2"
            with wrapper.open("x") as stream:
                stream.write("#!/bin/sh\nexec " + shlex.join([str(prefix / "bin/minimap2"), "-f", fraction]) + ' "$@"\n')
            wrapper.chmod(0o700)
            environment["PATH"] = str(bindir) + os.pathsep + environment["PATH"]
        engine = Path(__file__).resolve().parent / "degap_core/bin/AutoGapfiller.py"
        native_safe_path(engine)
        degap_workers, degap_threads = degap_worker_budget(baseline, threads)
        if degap_workers > 1:
            environment["OMP_NUM_THREADS"] = str(degap_threads)
        command = [python, "-B", str(engine), "--genome", str(baseline), "--output", str(native_dir),
                   "--work", str(degap_workers), "--thread", str(degap_threads), "--remove",
                   "3" if os.environ.get("CGAT_KEEP_NATIVE_INTERMEDIATES") == "1" else "1"]
        polisher = shutil.which('racon', path=environment['PATH'])
        if polisher and os.access(polisher, os.X_OK):
            path = Path(polisher).resolve()
            st = path.stat()
            recipe['bridge_polisher'] = {'path': str(path), 'size': st.st_size, 'mtime_ns': st.st_mtime_ns}
        if bridge_pool:
            native_safe_path(Path(bridge_pool['path']))
            command.extend(('--bridge-contigs', bridge_pool['path']))
            recipe['bridge_pool_sha256'] = bridge_pool['sha256']
        base_degap = dict(default_degap() if degap_parameters is None else degap_parameters)
        effective_degap = merge_overrides(base_degap, overrides)
        if read_subtraction_override is not None:
            effective_degap["read_subtraction"] = read_subtraction_override
        recipe["extension_parameters"] = effective_degap
        if read_subtraction:
            recipe["read_subtraction"] = {
                kind: {
                    "mode": info["mode"],
                    "receipt_sha256": info["receipt_sha256"],
                    "output_fasta": info["output_fasta"],
                    "baseline_sha256": info["baseline_sha256"],
                    "motif": info.get("motif"),
                    "reused_from_step3": bool(info.get("reused_from_step3")),
                }
                for kind, info in sorted(read_subtraction.items())
            }
            command.extend(degap_args(effective_degap, read_subtraction_override="off"))
        else:
            command.extend(degap_args(effective_degap, read_subtraction_override=read_subtraction_override))
        if effective_degap.get("kmer_size") is not None:
            command.extend(("--kmer_size", str(effective_degap["kmer_size"])))
        if effective_degap.get("kmer_num") is not None:
            command.extend(("--kmer_num", str(effective_degap["kmer_num"])))
        if effective_degap.get("edge") is not None:
            command.extend(("--edge", str(effective_degap["edge"])))
        if effective_degap.get("filter_depth_hifi") is not None:
            command.extend(("--filterDepthHifi", str(effective_degap["filter_depth_hifi"])))
        if effective_degap.get("filter_depth_ont") is not None:
            command.extend(("--filterDepthOnt", str(effective_degap["filter_depth_ont"])))
        for kind, paths in reads.items():
            if paths:
                command += ["--" + kind, *paths]
        for kind, conversion in (shared_degap or {}).items():
            sub_info = (read_subtraction or {}).get(kind)
            if sub_info:
                fasta = Path(sub_info["output_fasta"])
                manifest = Path(sub_info["receipt_path"])
                parts_dir = sub_info.get("parts") if sub_info["mode"] == "auto" else conversion.get("parts")
            else:
                fasta = Path(conversion["fasta"])
                manifest = Path(conversion.get("manifest") or (fasta.parent / "conversion.json"))
                parts_dir = conversion.get("parts")
            want_parts = False
            if parts_dir:
                if include_degap_parts is True:
                    want_parts = True
                elif include_degap_parts is False:
                    want_parts = False
                else:
                    want_parts = needs_degap_parts(effective_degap, fasta if fasta.is_file() else None)
            items = [("fasta", fasta), ("manifest", manifest)]
            if want_parts:
                items.insert(1, ("parts", Path(parts_dir)))
            for key, path in items:
                native_safe_path(path)
                command.extend([f"--prepared-{kind}-{key}", str(path)])
        if shared_degap and "ont" in shared_degap:
            ont_cache_dir = prepare_ont_quality_cache_dir(shared_degap["ont"], cache_root=ont_cache_root)
            native_safe_path(ont_cache_dir)
            environment["DEGAP_ONT_QUALITY_CACHE"] = str(ont_cache_dir)
        outputs = ("03.gap_filling/gap_filling_results.json", "04.genome_integration/genome.filled.fasta")
        cwd = native_dir.parent
    elif tool == "quartet":
        basenames = [Path(path).name for paths in reads.values() for path in paths]
        if len(basenames) != len(set(basenames)):
            raise ToolError("quarTeT input FASTA basenames must be distinct to prevent native alignment reuse")
        effective_quartet = dict(definition.get("parameters", {}))
        if "minimap" in overrides:
            effective_quartet["minimap"] = overrides["minimap"]
        recipe["parameters"] = effective_quartet
        minimap_option = filtered_options(effective_quartet.get("minimap", "-x asm5"), fraction)
        if fraction:
            effective_quartet["minimap"] = minimap_option
        command = [python, "-I", "-B", str(source_location(prefix, definition) / "quartet_runner.py"), "GapFiller",
                   "-d", str(baseline), "-g", *reads["hifi"], *reads["ont"], "-t", str(threads),
                   "-a", "minimap2", "--minimapoption", minimap_option, "--noplot", "-p", "quartet"]
        outputs = ("quartet.genome.filled.fasta", "quartet.genome.filled.detail", "quartet.genome.filled.modified.agp")
        cwd = native_dir
    else:
        paths = reads[inputs["mode"]]
        if len(paths) != 1:
            raise ToolError(f"{tool} requires one content-bound combined FASTA for the selected technology")
        if tool == "tgsgapcloser":
            mode = inputs["mode"]
            parameters = dict(definition["parameters"][mode])
            if f"{mode}_correction" in overrides:
                parameters["correction"] = overrides[f"{mode}_correction"]
            if f"{mode}_racon_rounds" in overrides:
                parameters["racon_rounds"] = overrides[f"{mode}_racon_rounds"]
            if f"{mode}_minimap" in overrides:
                parameters["minimap"] = overrides[f"{mode}_minimap"]
            parameters["minimap"] = filtered_options(parameters["minimap"], fraction)
            effective_all = dict(definition.get("parameters", {}))
            effective_all[mode] = parameters
            recipe["parameters"] = effective_all
            if read_subtraction:
                recipe["read_subtraction"] = {
                    kind: {
                        "mode": info["mode"],
                        "receipt_sha256": info["receipt_sha256"],
                        "output_fasta": info["output_fasta"],
                        "baseline_sha256": info["baseline_sha256"],
                        "motif": info.get("motif"),
                        "reused_from_step3": bool(info.get("reused_from_step3")),
                    }
                    for kind, info in sorted(read_subtraction.items())
                }
            command = [bash, str(prefix / "bin/tgsgapcloser"), "--scaff", str(baseline), "--reads", paths[0],
                       "--output", str(native_dir / "tgs"), "--thread", str(threads),
                       "--tgstype", parameters["tgstype"], "--minmap_arg", " " + parameters["minimap"]]
            if parameters["correction"] == "none":
                command += ["--ne"]
            else:
                racon_rounds = parameters.get("racon_rounds", 1)
                command += ["--racon", str(prefix / "bin/racon"), "--r_round", str(racon_rounds)]
            outputs = ("tgs.scaff_seqs", "tgs.updated_scaff_infos", "tgs.orignial_scaff_infos", "tgs.name_map", "tgs.gap_fill_detail")
            cwd = native_dir
        else:
            parameters = dict(definition["parameters"])
            if "iterations" in overrides:
                parameters["iterations"] = overrides["iterations"]
            if "tag_partitions" in overrides:
                parameters["tag_partitions"] = overrides["tag_partitions"]
            recipe["parameters"] = parameters
            lr_reads_path = paths[0]
            if read_subtraction:
                recipe["read_subtraction"] = {
                    kind: {
                        "mode": info["mode"],
                        "receipt_sha256": info["receipt_sha256"],
                        "output_fasta": info["output_fasta"],
                        "baseline_sha256": info["baseline_sha256"],
                        "motif": info.get("motif"),
                        "reused_from_step3": bool(info.get("reused_from_step3")),
                    }
                    for kind, info in sorted(read_subtraction.items())
                }
                sub_info = read_subtraction.get(inputs["mode"])
                if isinstance(sub_info, dict) and sub_info.get("mode") == "auto":
                    parent_fa = sub_info.get("parent_fasta")
                    out_fa_raw = sub_info.get("output_fasta")
                    if parent_fa and out_fa_raw:
                        out_fa = Path(out_fa_raw)
                        if (
                            Path(lr_reads_path).resolve() == Path(parent_fa).resolve()
                            and not out_fa.is_symlink()
                            and out_fa.is_file()
                            and out_fa.stat().st_size > 0
                        ):
                            native_safe_path(out_fa)
                            lr_reads_path = str(out_fa)
                            inputs["selected"][inputs["mode"]] = [lr_reads_path]
            driver = (jobs_dir or native_dir.parent) / "native_driver.sh"
            native_safe_path(driver)
            environment["CGAT_LR_PROGRAM_DIR"] = str(prefix / "bin")
            recipe["driver_patch"] = definition["driver_patch"]
            recipe["driver_environment"] = {"CGAT_LR_PROGRAM_DIR": str(prefix / "bin")}
            command = [bash, "-e", "-o", "pipefail", str(driver), "-i", str(baseline), "-l", lr_reads_path,
                       "-s", parameters[inputs["mode"] + "_platform"], "-t", str(threads),
                       "-n", str(parameters["tag_partitions"]), "-r", str(parameters["iterations"]), "-o", str(native_dir)]
            outputs = ("iteration-1/gapclosed.fasta",)  # Native may stop early when no Ns remain.
            cwd = native_dir.parent
    return Invocation(tool, tuple(command), cwd, environment, outputs, recipe)


def quartet_inputs(fasta, target_bytes=4 * 1024**3):
    """Split the immutable converted FASTA only between complete reads."""
    fasta = Path(fasta)
    if fasta.stat().st_size <= target_bytes:
        return [str(fasta)]
    # Keep derivatives outside the sealed conversion (which may be mounted read-only).
    dest = fasta.parent.parent / f'quartet-v1-{fasta.parent.name}-{target_bytes}'
    if not dest.exists():
        with tempfile.TemporaryDirectory(dir=dest.parent, prefix='.quartet-') as tmp:
            staged = Path(tmp) / 'parts'
            staged.mkdir()
            part = None
            try:
                with fasta.open('rb') as source:
                    size = number = 0
                    for line in source:
                        if line.startswith(b'>') and (part is None or size >= target_bytes):
                            if part is not None:
                                part.close()
                            number += 1
                            part = (staged / f'{fasta.stem}.part{number:08d}.fa').open('xb')
                            size = 0
                        part.write(line)
                        size += len(line)
            finally:
                if part is not None:
                    part.close()
            staged.rename(dest)
    parts = sorted(dest.glob('*.fa'))
    if sum(p.stat().st_size for p in parts) != fasta.stat().st_size:
        raise ToolError('incomplete quarTeT input partitions')
    return [str(p) for p in parts]


@contextmanager
def _conversion_flight(cache_root, paths):
    # Keep the converter byte-identical: its own digest determines molecule IDs.
    # All native callers enter here. The inode survives release so waiters cannot
    # accidentally lock different files after an interrupted producer.
    cache_root.mkdir(parents=True, exist_ok=True)
    key = fingerprint([str(Path(p).resolve()) for p in paths])
    fd = os.open(cache_root / (".flight-" + key), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def prepare_native_reads(tool: str, groups: dict, cache_root: Path, *, shared_degap=False,
                         include_degap_parts: bool = False) -> dict:
    try:
        from refinement_reads import prepare_fasta, prepare_degap_parts
    except ModuleNotFoundError:
        from .refinement_reads import prepare_fasta, prepare_degap_parts
    if "CGAT_RESOURCE_BROKER" in os.environ:
        raise ToolError("read conversion requires the attempt lease owner")
    if tool in {"teloclip", "telocomp"}:
        selection = select_reads("quartet", groups)
    else:
        selection = select_reads(tool, groups)
    if tool == "degap" and not shared_degap:
        return {"original_selection": selection, "prepared": selection["selected"], "conversions": {}}
    prepared, conversions = {"hifi": [], "ont": []}, {}
    for kind, paths in selection["selected"].items():
        if paths:
            with _conversion_flight(cache_root, paths):
                conversion = prepare_fasta(paths, cache_root)
                if tool == "degap" and include_degap_parts:
                    conversion["parts"] = str(prepare_degap_parts(conversion))
            prepared[kind] = paths if tool == "degap" else [conversion["fasta"]]
            conversions[kind] = conversion
    return {"original_selection": selection, "prepared": prepared, "conversions": conversions}


def materialize_native_driver(invocation: Invocation) -> Path | None:
    """Copy one verified driver with an exact path-discovery-only patch.

    The managed conda package is never edited. The script is audit evidence for
    this attempt and keeps the native helper binaries in their verified prefix.
    """
    if invocation.tool != "lrgapcloser":
        return None
    patch = invocation.recipe["driver_patch"]
    original = Path(invocation.environment["CGAT_LR_PROGRAM_DIR"]) / "LR_Gapcloser.sh"
    payload = original.read_bytes()
    if hashlib.sha256(payload).hexdigest() != patch["before_sha256"]:
        raise ToolError("LR driver differs from the pinned packaging patch input")
    old, new = patch["old"].encode(), patch["new"].encode()
    if payload.count(old) != 1:
        raise ToolError("LR helper directory patch does not match exactly once")
    payload = payload.replace(old, new)
    if hashlib.sha256(payload).hexdigest() != patch["after_sha256"]:
        raise ToolError("LR patched driver checksum differs from lock")
    path = Path(invocation.command[4])
    with path.open("xb") as stream:
        stream.write(payload)
    return path
