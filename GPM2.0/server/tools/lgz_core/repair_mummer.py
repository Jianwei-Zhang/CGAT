"""Shared MUMmer partitioning, numerical caches and bounded task execution."""

from __future__ import annotations

from contextvars import ContextVar

try:
    from long_cigar_recovery.ordinary_resource_grant import cgroup_envelopes
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from ..long_cigar_recovery.ordinary_resource_grant import cgroup_envelopes
    from ..workspace_layout import workspace_join


try:
    from run_resources import execution_threads
except ModuleNotFoundError:  # Imported through server.tools.
    from ..run_resources import execution_threads

from .repair_common import *
from .common import sha256_file as uncached_sha256_file
try:
    from runtime_verification import file_stat_stamp, stat_identity, strict_verify, verify_sealed_file
except ModuleNotFoundError:
    from ..runtime_verification import file_stat_stamp, stat_identity, strict_verify, verify_sealed_file
from .source_store import IndexedSourceCatalog
from . import raw_cache, job_headroom, mummer_rss, mummer_attempt, mummer_controller
from contextlib import ExitStack, contextmanager
from .mummer import active_group_observer, decode_mummer_line, iter_mummer_coords, parse_mummer_window_coords
import hashlib
import errno
import stat
from threading import Condition, Timer
from queue import Queue
from concurrent.futures import FIRST_COMPLETED, Future, wait
from functools import partial


MUMMER_LOG_NAMES = [
    f"{tool}.{suffix}"
    for tool in ("nucmer", "delta_filter", "show_coords")
    for suffix in ("command.txt", "stdout.log", "stderr.log")
]

MUMMER_FAST_SCREEN_MIN_BP = 0


def _mm2_screen_min_bp() -> int:
    raw = os.environ.get("GPM_LGZ_MM2_SCREEN_MIN_BP", "")
    if raw == "":
        return MUMMER_FAST_SCREEN_MIN_BP
    try:
        value = int(raw)
    except ValueError:
        fail("GPM_LGZ_MM2_SCREEN_MIN_BP must be a non-negative integer")
    if value < 0:
        fail("GPM_LGZ_MM2_SCREEN_MIN_BP must be a non-negative integer")
    return value


def effective_mm2_screen_min_bp() -> int:
    """Effective min_bp recorded in screen_aligner_v2 fingerprints (0 when forced to minimap2)."""
    return 0 if os.environ.get("GPM_LGZ_SCREEN_ALIGNER", "") == "minimap2" else _mm2_screen_min_bp()


def step12_screen_aligner_fingerprint(
    mummer_scope: str,
    donor_members: list[dict[str, str]],
    minimap_tool: dict[str, str] | None,
) -> dict[str, object]:
    """Return ``screen_aligner_v2`` stage-checkpoint binding when minimap2 screen is active."""
    if mummer_scope != "gap-screen":
        return {}
    lengths = [
        max(0, int(row["source_end"]) - int(row["source_start"]) + 1)
        for row in donor_members
    ]
    large = [n for n in lengths if n >= MUMMER_LARGE_TARGET_BP]
    small = sorted((n for n in lengths if n < MUMMER_LARGE_TARGET_BP), reverse=True)
    chunks: list[int] = []
    cur = 0
    for n in small:
        if cur and cur + n > MUMMER_SMALL_CHUNK_BP:
            chunks.append(cur)
            cur = 0
        cur += n
    if cur:
        chunks.append(cur)
    part_sizes = [*large, *chunks] or [0]
    if not any(screen_aligner_for_partition(bp, minimap_tool) == "minimap2" for bp in part_sizes):
        return {}
    return {
        "screen_aligner_v2": {
            "aligner": "minimap2",
            "min_bp": effective_mm2_screen_min_bp(),
            "parameters": minimap2_screen_parameters(),
        }
    }


def mummer_screen_provenance(
    identity: dict[str, object],
    projection: dict[str, object],
    tools: dict[str, dict[str, str]],
    minimap: dict[str, str],
    threads: int,
) -> tuple[str, str, str, dict[str, object]]:
    """Return truthful (tool, tool_version, preset, parameters) for a Step1/Step2 screen anchor."""
    binding = projection.get("mummer_window_projection") if isinstance(projection, dict) else None
    aligner = "nucmer"
    if isinstance(binding, dict) and binding.get("raw_query_kind") == "gap_windows":
        partition_aligners = identity.get("partition_aligners")
        if isinstance(partition_aligners, dict):
            aligner = str(partition_aligners.get(binding.get("partition"), "nucmer"))
    if aligner == "minimap2":
        return (
            "minimap2",
            minimap["version"],
            "minimap2-asm5-screen-v2",
            {"screen_aligner": "minimap2", "screen_version": 2, **minimap2_screen_parameters()},
        )
    return (
        "nucmer/delta-filter/show-coords",
        " | ".join(tools[name]["version"] for name in ("nucmer", "delta-filter", "show-coords")),
        "nucmer-maxmatch-c1000-l100;delta-filter-l10000;show-coords-r-l",
        lgz_mummer_parameters(threads),
    )


def screen_aligner_for_partition(partition_bp: int, minimap_tool: dict[str, str] | None) -> str:
    mode = os.environ.get("GPM_LGZ_SCREEN_ALIGNER", "")
    if mode not in ("", "auto", "minimap2", "nucmer"):
        fail("GPM_LGZ_SCREEN_ALIGNER must be 'auto', 'minimap2', or 'nucmer'")
    min_bp = _mm2_screen_min_bp()
    if mode == "nucmer" or minimap_tool is None:
        return "nucmer"
    if mode == "minimap2" or partition_bp >= min_bp:
        return "minimap2"
    return "nucmer"


def mm2_screen_base(target_bp: int, query_bp: int) -> int:
    return max(512 << 20, 8 * target_bp + 2 * query_bp)


def minimap2_screen_parameters() -> dict[str, object]:
    return {
        "minimap2": {
            "preset": "asm5",
            "base_alignment": True,
            "max_chain_gap": 2000,
            "bandwidth": "500,2000",
            "occ_bounds": "20,100",
            "repeat_fraction": "0.005",
            "secondary": True,
            "max_secondary": 20,
            "sec_to_pri_ratio": 0.5,
            "threads": 1,
            "min_alignment": MUMMER_MIN_ALIGNMENT,
        }
    }


def raw_minimap2_screen_recipe(
    query_sha256: str,
    target_sha256: str,
    minimap_tool: dict[str, str],
) -> dict[str, object]:
    return {
        "raw_alignment_version": 1,
        "screen_version": 2,
        "screen_aligner": "minimap2",
        "query_sha256": query_sha256,
        "target_sha256": target_sha256,
        "tools": {"minimap2": command_identity(minimap_tool)},
        "parameters": minimap2_screen_parameters(),
    }


def paf_to_mummer_coords(
    paf_path: Path,
    coords_path: Path,
    target_path: Path,
    query_path: Path,
    *,
    min_alignment: int = MUMMER_MIN_ALIGNMENT,
    record_order: dict[str, int] | None = None,
) -> int:
    """Convert standard PAF rows to deterministic ``show-coords -r -l`` format."""
    rows: list[tuple[tuple, str]] = []
    with paf_path.open(encoding="utf-8") as handle:
        for line_number, raw in enumerate(handle, start=1):
            line = raw.rstrip("\r\n")
            if not line:
                continue
            fields = line.split("\t")
            if len(fields) < 12:
                fail(f"invalid minimap2 screen PAF at {paf_path}:{line_number}")
            qname = fields[0]
            strand = fields[4]
            tname = fields[5]
            try:
                qlen, qstart0, qend0 = map(int, fields[1:4])
                tlen, tstart0, tend0 = map(int, fields[6:9])
                nmatch, blen, _mapq = map(int, fields[9:12])
            except ValueError:
                fail(f"non-integer minimap2 screen PAF field at {paf_path}:{line_number}")
            if blen < min_alignment or tend0 <= tstart0 or qend0 <= qstart0 or strand not in ("+", "-"):
                continue
            s1 = tstart0 + 1
            e1 = tend0
            l1 = tend0 - tstart0
            if strand == "+":
                s2 = qstart0 + 1
                e2 = qend0
            else:
                s2 = qend0
                e2 = qstart0 + 1
            l2 = qend0 - qstart0
            idy = min(100.0, max(0.0, 100.0 * nmatch / max(1, blen)))
            lr = tlen
            lq = qlen
            order = record_order.get(tname, 0) if record_order else 0
            sort_key = (order, tname, s1, e1, qname, min(s2, e2), max(s2, e2), strand)
            formatted = (
                f"{s1:8d} {e1:8d}  | {s2:8d} {e2:8d}  | {l1:8d} {l2:8d}  | "
                f"{idy:7.2f}  | {lr:8d} {lq:8d}  | {tname}\t{qname}\n"
            )
            rows.append((sort_key, formatted))
    if not rows:
        coords_path.write_text("", encoding="utf-8", newline="")
        return 0
    rows.sort(key=lambda item: item[0])
    target_header = os.path.abspath(os.fspath(target_path))
    query_header = os.path.abspath(os.fspath(query_path))
    with coords_path.open("w", encoding="utf-8", newline="") as out:
        out.write(f"{target_header} {query_header}\n")
        out.write("NUCMER\n\n")
        out.write(
            "    [S1]     [E1]  |     [S2]     [E2]  |  [LEN 1]  [LEN 2]  |  [% IDY]  |  [LEN R]  [LEN Q]  | [TAGS]\n"
        )
        out.write("=" * 104 + "\n")
        for _key, formatted in rows:
            out.write(formatted)
    return len(rows)


def _rmtree_best_effort(path: Path, retries: int = 3, delay: float = 0.05) -> None:
    """Clean a private scratch directory without letting transient NFS/Lustre ENOTEMPTY abort published work."""
    for attempt in range(retries):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            if attempt + 1 < retries:
                time.sleep(delay)
    shutil.rmtree(path, ignore_errors=True)
def lgz_mummer_parameters(threads: int) -> dict[str, object]:
    """Return the effective MUMmer contract used by upstream LGZ.

    Upstream's observed ``delta-filter -i -r -l 10000`` invocation consumes
    ``-r`` as the value of ``-i`` and therefore does not apply reference-best
    filtering. Express the resulting semantics unambiguously instead of
    copying that malformed command line.
    """
    # Each task has one query record. Spend the CPU budget on independent
    # target partitions; nucmer query workers cannot split that one record.
    parameters = mummer_parameters(
        1,
        min_cluster=MUMMER_MIN_CLUSTER,
        min_match=MUMMER_MIN_MATCH,
        min_alignment=MUMMER_MIN_ALIGNMENT,
    )
    parameters["delta_filter"]["reference_best"] = False
    return parameters



def partition_mummer_targets(
    records: dict[str, str],
    order_key=None,
) -> list[list[tuple[str, str]]]:
    """Mirror upstream LGZ's target partitions before alignment filtering.

    Upstream aligns every >=1 Mb record independently and packs smaller
    records into <=10 Mb chunks.  It then retains every alignment of at least
    10 kb; notably, its effective command does not apply reference-best
    filtering.  Both the partition boundary and the retained repeat hits are
    therefore part of the observed repair semantics.

    ``order_key`` (``safe_donor_pool_v2`` only) packs small records by their
    primary locality chromosome before length, so chromosome-scoped
    collection schedules far fewer packed blocks. ``None`` keeps v1 bytes.
    """
    large = [
        [(name, sequence)]
        for name, sequence in records.items()
        if len(sequence) >= MUMMER_LARGE_TARGET_BP
    ]
    small = sorted(
        (
            (name, sequence)
            for name, sequence in records.items()
            if len(sequence) < MUMMER_LARGE_TARGET_BP
        ),
        key=(lambda row: -len(row[1])) if order_key is None else (lambda row: (order_key(row[0]), -len(row[1]))),
    )
    chunks: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    current_size = 0
    for record in small:
        record_size = len(record[1])
        if current and current_size + record_size > MUMMER_SMALL_CHUNK_BP:
            chunks.append(current)
            current = []
            current_size = 0
        current.append(record)
        current_size += record_size
    if current:
        chunks.append(current)
    return [*large, *chunks]



def _partition_stamp(path):
    # A prepared target is a regular file, never a path alias.
    try:
        link, target = path.lstat(), path.stat()
    except OSError as exc:
        fail(f"prepared partition unavailable: {path}: {exc}")
    if not stat.S_ISREG(link.st_mode) or stat_identity(link) != stat_identity(target):
        fail(f"invalid prepared partition: {path}")
    return stat_identity(link), stat_identity(target)


@dataclass(frozen=True)
class PreparedMummerInput:
    path: Path
    sha256: str
    stamp: tuple | None = None  # None is a recipe-only prewarm plan, not executable.

    def check_native_input(self):
        if self.stamp is None or _partition_stamp(self.path) != self.stamp:
            fail(f"prepared partition changed: {self.path}")
        if strict_verify():
            verify_partition_bytes(self.path, self.sha256)
            if _partition_stamp(self.path) != self.stamp:
                fail(f"prepared partition changed while hashing: {self.path}")


# Fence callbacks retain their two-argument interface. Only a coordinator in a
# live collection has this handle; pool workers never recursively acquire it.
resolver_execution = ContextVar("mummer_resolver_execution", default=None)


@dataclass
class MummerExecution:
    """One collection's immutable inputs and globally bounded worker pool."""

    records: dict[str, str]
    partitions: list[list[tuple[str, str]]]
    manifest: list[dict[str, object]]
    inputs: dict[int, PreparedMummerInput]
    pool: ThreadPoolExecutor
    workers: int
    cancel_event: Event
    cache_locks: dict[Path, object] = field(default_factory=dict, init=False, repr=False)
    cache_locks_guard: object = field(default_factory=Lock, init=False, repr=False)

    raw_root: Path | None = None
    extra_raw: tuple[Path, ...] = ()
    recovery: RecoveringAdmission | None = None
    gate: MemoryGate | None = None
    screen_root: Path | None = None
    extra_screen: tuple[Path, ...] = ()
    partition_tail: object = field(default=None, init=False, repr=False)

    @property
    def admitted_workers(self):
        return self.recovery.limit if self.recovery else self.workers

    def submit(self, fn, *args):
        if self.recovery is not None:
            return self.pool.submit(self.recovery.run, 'partition', fn, *args)
        return self.pool.submit(fn, *args)

    def submit_part(self, index, query_bp, fn, *args, kind=None, query_digest=None, tools=None, minimap_tool=None):
        if self.gate is None:
            return self.submit(fn, *args)
        size = self.gate.sizes[index - 1]
        screen = kind == "screen"
        aligner = screen_aligner_for_partition(size, minimap_tool) if screen else "nucmer"
        mm2_screen = screen and aligner == "minimap2"
        admit_size = min(size, mummer_controller.GIANT - 1) if mm2_screen else size
        admit_base = mm2_screen_base(size, query_bp) if mm2_screen else None
        sample = _verified_sample(self.gate)
        # Both controllers normally price the callable before it probes cache.
        # On a permanent no-fit only, run its cache path synchronously instead;
        # the two miss branches below are fenced before scratch/native work.
        if sample and (cap := _total_cap(sample)):
            charge = admit_base or MemoryGate.base(size, query_bp)
            if charge + _job_reserve(cap) > cap:
                result = Future()
                _probe_cache(result, sample, charge, fn, args)
                return result
        if isinstance(self.gate, mummer_controller.Controller):
            if mm2_screen:
                recipe = {"tools": {"minimap2": command_identity(minimap_tool)},
                          "parameters": minimap2_screen_parameters()}
                cohort_kind = "mm2_screen"
            else:
                recipe = {"tools": {n: command_identity(v) for n, v in tools.items()},
                          "parameters": lgz_mummer_parameters(1)}
                cohort_kind = kind
            _, key, directory, _ = raw_mummer_cache_identity(
                args[0], [], query_digest, tools, self.inputs[index],
                screen=screen, screen_aligner=aligner, minimap_tool=minimap_tool)
            probe = ()
            if self.gate.mode == 'adaptive':
                paths = tuple(location / "result.coords" for location in raw_locations(directory, self, screen))
                probe = (cohort_kind, key, paths)
            return self.gate.submit_task(admit_size, query_bp, fn, args, key,
                                         (cohort_kind, json_hash(recipe), query_digest, size.bit_length()),
                                         probe=probe, base=admit_base, cache_probe=True)
        if mm2_screen:
            return self.gate.submit(admit_size, query_bp, fn, args, query_scope=query_digest,
                                    work_class="mm2_screen", base=admit_base, cache_probe=True)
        return self.gate.submit(size, query_bp, fn, args, query_scope=query_digest, cache_probe=True)

    def validation(self, target_bp, query_bp, identity, fn, args):
        """One native CPU slot and a target/query-sized memory reservation, like a partition."""
        if isinstance(self.gate, mummer_controller.Controller):
            cohort = ("resolver", "minimap2", identity, target_bp.bit_length())
            future = self.gate.submit_task(target_bp, query_bp, fn, args, identity, cohort)
        elif self.gate:
            future = self.gate.submit(target_bp, query_bp, fn, args, query_scope=identity, work_class="resolver")
        else:
            future = self.submit(fn, *args)
        return future.result()

    def cache_lock(self, directory: Path):
        # Screen records intentionally omit chromosome names. Equal windows in
        # different chromosomes therefore share a numerical key. Serialize that
        # key's check/build/publish, not the whole worker pool, and parse cached
        # rows in each caller's own coordinate/provenance context.
        with self.cache_locks_guard:
            return self.cache_locks.setdefault(directory, Lock())

    def indices(self, selected: set[int] | None = None) -> list[int]:
        # Scheduling only: aggregation and every line number retain input order.
        indices = range(1, len(self.partitions) + 1) if selected is None else selected
        return sorted(indices, key=lambda i: (
            -sum(len(sequence) for _name, sequence in self.partitions[i - 1]), i))

    def partition_size(self, index):
        return self.gate.sizes[index - 1]


class ScopedMummerExecution:
    """A chromosome's view of the ONE shared execution over selected D0 partitions.

    Local partition numbers (1..k) index this view; the shared pool, memory
    gate and prepared inputs keep their global numbering, so raw MUMmer cache
    keys (query SHA-256 + target partition SHA-256) are unchanged.
    """

    def __init__(self, base, selected):
        self._base = base
        self._global = {local: index for local, index in enumerate(selected, start=1)}
        self.partitions = [base.partitions[index - 1] for index in selected]
        self.manifest = mummer_partition_manifest(self.partitions)
        self.inputs = {local: base.inputs[index] for local, index in self._global.items()}

    def __getattr__(self, name):
        return getattr(self._base, name)

    def indices(self, selected=None):
        indices = range(1, len(self.partitions) + 1) if selected is None else selected
        return sorted(indices, key=lambda i: (
            -sum(len(sequence) for _name, sequence in self.partitions[i - 1]), i))

    def partition_size(self, index):
        return self._base.partition_size(self._global[index])

    def submit_part(self, index, query_bp, fn, *args, **kwargs):
        return self._base.submit_part(self._global[index], query_bp, fn, *args, **kwargs)


@dataclass(frozen=True)
class DonorScope:
    """``safe_donor_pool_v2``: per-chromosome D0 record pools over ONE global frozen D0."""

    pools: dict  # chromosome -> frozenset(record names); absent chromosome => global D0
    primary: dict  # record name -> primary locality chromosome rank (packing only)
    packing_policy: str = "chr_sorted_small_v1"
    policy: str = "safe_donor_pool_v2"

    def order_key(self, name):
        return self.primary.get(name, (1 << 30))

    def digest(self, chromosome=None):
        if chromosome is not None:
            pool = self.pools.get(chromosome)
            return json_hash(None if pool is None else sorted(pool))
        return json_hash({chrom: sorted(pool) for chrom, pool in sorted(self.pools.items())})

    def identity(self):
        return {"policy": self.policy, "packing_policy": self.packing_policy, "donor_pool_digest": self.digest()}


def scoped_partitions(partitions, pool):
    """Global 1-based indices of partitions holding >= 1 pool member (input order)."""
    if pool is None:
        return list(range(1, len(partitions) + 1))
    return [index for index, part in enumerate(partitions, start=1) if any(name in pool for name, _ in part)]


def donor_scope_mode():
    """``GPM_LGZ_DONOR_POOL_SCOPE=global`` opts a pinned v2 run out (paired comparison/ablation)."""
    value = os.environ.get("GPM_LGZ_DONOR_POOL_SCOPE", "")
    if value not in ("", "global", "safe_donor_pool_v2"):
        fail("GPM_LGZ_DONOR_POOL_SCOPE must be 'global' or 'safe_donor_pool_v2'")
    return value


def build_donor_scope(policy, donor_members, chromosome_order, input_paths=None):
    """SafeDonorPool(chr) over the ONE global frozen D0 (None => global D0, v1 bytes).

    Only a workspace whose frozen recipe pins ``safe_donor_pool_v2`` is scoped;
    the environment can opt such a run out, never opt a legacy run in.
    """
    from collections import defaultdict as _defaultdict

    if policy is None or getattr(policy, "scope", None) != "safe_donor_pool_v2":
        return None
    locality = policy.locality()
    assigned = policy.assigned_targets()
    by_source = _defaultdict(list)
    for member in donor_members:
        by_source[member["dataset_name"], member["contig_name"]].append(member["fasta_record_name"])
    rank = {chromosome: index for index, chromosome in enumerate(locality.axes)}
    primary = {}
    for key, names in by_source.items():
        chromosome = locality.primary_chr(key)
        for name in names:
            primary[name] = rank.get(chromosome, len(rank))
    pools = {}
    for chromosome in chromosome_order:
        if chromosome not in rank:
            continue  # not a reference axis: keep the global D0 for this record
        witnesses = {(segment["dataset_name"], segment["contig_name"])
                     for segment in (input_paths or {}).get(chromosome, ())
                     if segment.get("segment_kind") == "source"}
        keys = locality.safe_donor_pool(chromosome, assigned=assigned, donor_policy=policy.name, witnesses=witnesses)
        pools[chromosome] = frozenset(
            name for key, names in by_source.items() if key in keys or key not in locality.profiles for name in names)
    return DonorScope(pools, primary)


def mummer_partition_manifest(partitions: list[list[tuple[str, str]]]) -> list[dict[str, object]]:
    return [
        {"partition": index, "records": [
            {"name": name, "length": len(sequence),
             "sha256": sha256_ascii(sequence)}
            for name, sequence in partition]}
        for index, partition in enumerate(partitions, start=1)
    ]



def verify_partition_bytes(path, expected):
    if uncached_sha256_file(path) != expected:
        fail(f"MUMmer target bytes differ from partition digest: {path}")


def indexed_targets(server_dir, target_set):
    path = workspace_join(server_dir, target_set["fasta_relpath"])
    store = IndexedSourceCatalog([("target", path, None)] if path.stat().st_size else [])
    return {name: store[key, name] for key, name in store}


def materialize_partition(directory, emit, *, shared_dir=None):
    """Read source records once. Publish only bytes verified after the writer closes.

    A prewarmer owns only its scratch directory; never chmod or repair a
    workspace target there. Reuse a valid read-only target without replacing
    its inode (other workers may already have it bound).
    """
    fd, name = tempfile.mkstemp(dir=directory, prefix=".partition-")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            digest = emit(handle)
            handle.flush()
            os.fsync(handle.fileno())
        written = _partition_stamp(temporary)
        verify_partition_bytes(temporary, digest)
        if _partition_stamp(temporary) != written:
            fail(f"partition changed during closed-file verification: {temporary}")
        temporary.chmod(0o444)
        sealed = _partition_stamp(temporary)
        if sealed[1][:-1] != written[1][:-1]:  # chmod may advance ctime
            fail(f"partition replaced while sealing: {temporary}")
        destination = directory / f"{digest}.fa"
        for candidate in ([shared_dir / destination.name, destination] if shared_dir else [destination]):
            if not candidate.exists():
                continue
            before = _partition_stamp(candidate)
            valid = uncached_sha256_file(candidate) == digest
            if before != _partition_stamp(candidate):
                fail(f"prepared partition changed while hashing: {candidate}")
            if valid and stat.S_IMODE(candidate.stat().st_mode) == 0o444:
                return PreparedMummerInput(candidate, digest, before)
            if not valid and candidate != destination:
                fail(f"corrupt shared prepared partition: {candidate}")
            # Repair corrupt owned entries and upgrade writable legacy entries
            # by replacing them, never by mutating a shared or linked inode.
        if _partition_stamp(temporary) != sealed:
            fail(f"sealed partition changed before publication: {temporary}")
        os.replace(temporary, destination)
        published = _partition_stamp(destination)
        # rename can advance ctime; bind its new value on the verified inode.
        if published[1][:-1] != sealed[1][:-1]:
            fail(f"prepared partition replaced during publication: {destination}")
        return PreparedMummerInput(destination, digest, published)
    finally:
        temporary.unlink(missing_ok=True)


def prepare_mummer_inputs(
    server_dir: Path, partitions: list[list[tuple[str, str]]],
    members_by_record: dict[str, dict[str, str]] | None = None,
) -> dict[int, PreparedMummerInput]:
    """Materialize content-addressed FASTA once; verify existing bytes each run.

    Workers only read these files. Never hard-link mutable workspace artifacts.
    The numerical raw-cache key remains identical to the baseline key.
    """
    parent = workspace_join(server_dir, "grt/cache/step12/inputs/v1")
    parent.mkdir(parents=True, exist_ok=True)
    inputs = {}
    for index, partition in enumerate(partitions, start=1):
        prepared = materialize_partition(parent, partial(wrapped_fasta_sha256, partition))
        path, digest = prepared.path, prepared.sha256
        if members_by_record is not None:
            descriptor, name = tempfile.mkstemp(prefix=f".{digest}.manifest.", dir=parent)
            os.close(descriptor)
            temporary = Path(name)
            try:
                write_tsv(temporary, DONOR_MEMBER_FIELDS,
                          [members_by_record[name] for name, _sequence in partition])
                os.replace(temporary, path.with_suffix(".manifest.tsv"))
            finally:
                temporary.unlink(missing_ok=True)
        inputs[index] = prepared
    return inputs



def mummer_screen_windows(
    chromosome: str,
    stage: str,
    sequence: str, gaps=None,
) -> tuple[list[tuple[str, str]], dict[str, dict[str, int]]]:
    if gaps is None:
        gaps = gap_objects(chromosome, "q0" if stage == "step1" else "q1", sequence)
    windows = screen_geometry(stage, len(sequence), ((g["start0"], g["end0"]) for g in gaps))
    return [(name, sequence[w["start"]-1:w["end"]]) for name, w in windows.items()], windows


def screen_geometry(stage, length, gaps):
    """Ordered zero-based half-open gaps -> merged one-based closed query windows."""
    margin = {"step1": PATCH_MAX_ANCHOR_DISTANCE + STEP1_SCREEN_GUARD_BP,
              "step2": CORRECTION_SEARCH_RANGE + MUMMER_MIN_ALIGNMENT}[stage]
    merged = []
    for start0, end0 in gaps:
        start, end = max(1, start0 + 1 - margin), min(length, end0 + margin)
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = merged[-1][0], max(merged[-1][1], end)
        else:
            merged.append((start, end))
    return {f"screen_{i:04d}_{s}_{e}": {"start": s, "end": e}
            for i, (s, e) in enumerate(merged, 1)}


def step2_mummer_screen_windows(
    chromosome: str,
    sequence: str,
) -> tuple[list[tuple[str, str]], dict[str, dict[str, int]]]:
    """Compatibility wrapper for the original Step2-only screen helper."""
    return mummer_screen_windows(chromosome, "step2", sequence)



def parse_mummer_screen_coords(
    path: Path,
    windows: dict[str, dict[str, int]],
    members_by_record: dict[str, dict[str, str]],
    donor_lengths: dict[str, int],
) -> list[dict[str, object]]:
    # The prewarmer only validates a numerical key; it has no chromosome authority.
    members = {name: {"member_id": "", "dataset_name": "", "contig_name": "", **member}
               for name, member in members_by_record.items()}
    return parse_mummer_window_coords(path, "", "", max((w["end"] for w in windows.values()), default=0),
                                      members, donor_lengths, windows)


def step2_screen_partition_relevant(
    gaps: list[dict[str, object]],
    rows: list[dict[str, object]],
) -> bool:
    """Preserve crossing hits and every anchor that can affect window choice.

    The structural controller stops at the first window containing *any* left
    and *any* right anchor, before checking whether they share a donor record.
    A one-sided partition can therefore block a more distant pair in another
    partition. It must not be dropped just because it cannot make a pair alone.
    """
    for gap in gaps:
        gap_pos = (int(gap["start0"]) + int(gap["end0"]) + 1) // 2
        for row in rows:
            query_min = int(row["query_min"])
            query_max = int(row["query_max"])
            if query_min <= gap_pos <= query_max:
                return True
            if min(abs(query_min - gap_pos), abs(query_max - gap_pos)) <= CORRECTION_SEARCH_RANGE:
                return True
    return False



def step1_screen_partition_relevant(
    gaps: list[dict[str, object]],
    rows: list[dict[str, object]],
) -> bool:
    """Classify full rows; a negative is not evidence of strategy equivalence."""
    for gap in gaps:
        pos = int(gap["start0"]) + 1
        left, right = {}, {}
        for row in rows:
            ref = row["ref_record"]
            lo, hi = int(row["query_min"]), int(row["query_max"])
            if hi <= pos + 10:
                left[ref] = max(left.get(ref, hi), hi)
            if lo >= pos - 10:
                right[ref] = min(right.get(ref, lo), lo)
        if any(right[k] - left[k] <= PATCH_MAX_ANCHOR_DISTANCE for k in left.keys() & right.keys()):
            return True
        if step2_screen_partition_relevant([gap], rows):
            return True
    return False



def mummer_memory_sample():
    envelopes, reason = cgroup_envelopes()
    sample = job_headroom.sample(envelopes, reason)
    # A finite cgroup maximum is a hard ceiling. Its available bytes are NOT.
    for row in envelopes:
        cap = row.get('limit_bytes')
        if cap and (not sample.cgroup_limit or cap < sample.cgroup_limit):
            sample = sample._replace(cgroup_limit=cap, grant_detail=f"{row['source']} {sample.grant_detail}")
    return sample


def mummer_available_memory() -> tuple[int | None, str]:
    """Live additional bytes available to this job, never node RAM alone."""
    return mummer_memory_sample().effective()


def _gib(value):
    return 'unknown' if value is None else f'{value / 2**30:.2f}'


def _job_reserve(room):
    return min(32 << 30, room * 30 // 100, max(8 << 30, room * 15 // 100))


_cache_only = ContextVar('mummer_cache_only', default=None)
_cap_warning_lock = Lock()
_warned_caps = set()


def _probe_cache(future, sample, charge, fn, args):
    if not future.set_running_or_notify_cancel():
        return
    token = _cache_only.set((sample, charge))
    try:
        future.set_result(fn(*args))
    except BaseException as exc:
        future.set_exception(exc)
    finally:
        _cache_only.reset(token)


def _total_cap(sample):
    return min((cap for cap in (sample.limit, sample.cgroup_limit) if cap), default=None)


def native_cap_error(sample, charge):
    """Only a verified total can prove permanent no-fit, never live free RAM."""
    cap = _total_cap(sample)
    if cap is None or cap <= 0 or charge + _job_reserve(cap) <= cap:
        return None
    detail = (f"effective cap={cap / 2**20:g} MiB ({sample.own_source}) "
              f"{sample.grant_detail}; native minimum + reserve="
              f"{(charge + _job_reserve(cap)) / 2**20:.1f} MiB; resubmit with explicit mem=")
    if cap < 256 << 20:
        with _cap_warning_lock:
            if cap not in _warned_caps:
                _warned_caps.add(cap)
                print(f"WARNING LGZ MUMmer: {detail}", file=sys.stderr, flush=True)
    return RuntimeError(f"LGZ MUMmer cannot fit uncached work: {detail}")


_legacy_worker = ContextVar("legacy_mummer_worker", default=None)


@dataclass
class WorkerCharge:
    size: int
    base: int
    group: int | None = None
    rss: int = 0
    peak: int = 0
    admitted_reserve: int = 0
    pilot_reserve: int = 0
    query_scope: object = None
    work_class: str = "nucmer"
    cache_probe: bool = False


def _growth_debt(history, now, used, window, interval):
    """Maximum recent net growth rate projected one window ahead, in bytes."""
    while len(history) >= 2 and history[1][0] <= now - window:
        history.pop(0)
    if not history or now > history[-1][0]:
        history.append((now, used))
    return max((int((used - old) * window / (now - at)) for at, old in history
                if used > old and now - at >= interval), default=0)


class MemoryGate:
    """Reserve bytes before submission, gated by both calibrated estimates and live headroom."""

    LIVE_REFRESH_SECONDS = 5.0
    WARMUP_SECONDS = 30.0
    SURGE_WINDOW_SECONDS = 120.0
    GIANT_TARGET_BP = 1 << 27  # bit-length band 28 and up
    GIANT_POOL_SURGE_FACTOR = 24  # ordinary native peaks also exceeded 18x base
    TAIL_PILOT_COMPLETIONS = 3
    MAX_UNCALIBRATED_WIDTH = 8
    THROTTLE_LOG_SECONDS = 60.0

    def __init__(self, pool, capacity, sizes, room):
        self.pool, self.capacity, self.sizes = pool, capacity, sizes
        self.budget = self.initial_room = self.initial_own = self.host_floor = None
        self.reserve = 0
        self.job_limit = None
        self.own_source = None
        self.own_history = []
        self.history_source = None
        self.growth_reserve = self.pool_debt = self.live_pool_rss = 0
        self.pool_history = []
        self.pressure = self.braked = False
        self.class_scale = {}
        self.resolver_scale = {}  # minimap2 high-water ratios, never nucmer pilot votes
        self.mm2_scale = {}  # minimap2 screen high-water ratios, never nucmer pilot votes
        self.tail_completions = {}
        self.query_pilots = {}
        self.tail_admitted_at = None
        self._set_sample(room)
        now = time.monotonic()
        self.live_checked_at = now
        self.retry_at = now + job_headroom.RETRY_SECONDS
        self.probing = False
        self.last_throttle_log = 0.0
        self.lock = Lock()
        self.pending = []
        self.running = {}
        self.started_at = {}
        self.failure = None
        # A single giant target must not prevent representative native tasks
        # from calibrating the much larger ordinary population. Every outlier
        # is still priced with its own full target/query size and measured peak.
        ordered = sorted(sizes)
        # One gate spans all chromosomes. Cheap exits on one query cannot
        # retire reservations for a different, repeat-rich query. Reserve for
        # ordinary peers too, even if queued before the first giant arrives.
        self.surge_factor = self.GIANT_POOL_SURGE_FACTOR if ordered[-1] >= self.GIANT_TARGET_BP else 1
        if self.surge_factor > 1:
            print(f"LGZ MUMmer giant-pool admission: unmeasured worker estimates >= {self.surge_factor}x base "
                  f"(max_target_bp={ordered[-1]})", flush=True)
        self.heavy = ordered[(3 * len(sizes) - 1) // 4]
        # Only *outliers* occupy scarce tail slots. A uniform wheat population
        # must not all be labelled heavy merely because P90 equals the median.
        self.tail = max(2 * ordered[(len(sizes)-1)//2] + 1, ordered[(9*len(sizes)-1)//10])
        self.burst_cap = min(capacity, 2)
        self.burst_at = now
        self.calibrated = False
        self.observed_heavy = 0
        self._wake_timer = None
        self.observed_scale = self.wave_scale = 1024
        self.high_concurrency = 0

    @property
    def scale(self):
        return self.observed_scale if self.calibrated else max(self.observed_scale, self.wave_scale)

    def _set_sample(self, sample):
        if not isinstance(sample, job_headroom.Sample):
            sample = job_headroom.Sample(sample, 'supplied', None, None, '')
        # Completed light partitions do not bound the unfinished repeat-heavy
        # siblings. Project their recent *job-only* net growth one wave ahead.
        # This is temporary admission debt, never a native-RSS measurement.
        now = time.monotonic()
        if sample.own is not None:
            if sample.own_source != self.history_source:
                self.own_history.clear()
                self.history_source = sample.own_source
            self.growth_reserve = _growth_debt(self.own_history, now, -sample.own,
                                               self.SURGE_WINDOW_SECONDS, self.WARMUP_SECONDS)
        if sample.limit is not None:
            self.job_limit = sample.limit
        self.sample = sample
        if sample.bound is not None:
            self.initial_room = max(self.initial_room or 0, sample.bound)
            self.reserve = max(self.reserve, _job_reserve(self.job_limit or self.initial_room))
            self.budget = max(0, self.initial_room - self.reserve)
        if sample.host is not None:
            floor = min(16 << 30, (self.job_limit or self.initial_room or sample.host) * 15 // 100)
            self.host_floor = max(self.host_floor or 0, floor)
        if sample.own is not None and self.initial_own is None:
            self.initial_own, self.own_source = sample.own, sample.own_source

    def _cancel_wake(self):
        timer = self._wake_timer
        if timer is not None:
            self._wake_timer = None
            timer.cancel()

    def _arm_wake(self, delay):
        if self._wake_timer is not None or self.failure is not None:
            return
        timer = Timer(max(0.05, delay), self._wake)
        timer.daemon = True
        self._wake_timer = timer
        timer.start()

    def _wake(self):
        self._refresh_live(force=True)
        with self.lock:
            self._wake_timer = None
            if self.failure is None and (self.running or self.pending):
                self.dispatch()

    @staticmethod
    def base(size, query):
        return max(512 << 20, 32 * size + 4 * query)

    def _estimate(self, charge):
        band = charge.size.bit_length()
        if charge.work_class == "mm2_screen":
            factor = max(self.mm2_scale.get(band, 1024), 1024)
            if not self.calibrated:
                factor = max(factor, self.wave_scale)
            return max(charge.admitted_reserve, charge.peak,
                       (charge.base * factor + 1023) // 1024)
        if charge.work_class == "resolver":
            # Resolver completions may raise their own floor, never retire a blind nucmer pilot.
            factor = max(self.surge_factor * 1024, self.wave_scale, self.resolver_scale.get(band, 1024))
            return max(charge.admitted_reserve, charge.pilot_reserve, self._pilot_reserve(charge),
                       charge.peak, (charge.base * factor + 1023) // 1024)
        scale = self.class_scale.get(band, 1024)
        measured = self.tail_completions.get(band, 0) >= self.TAIL_PILOT_COMPLETIONS
        # Do not lend a cheap chromosome's measurements to a blind query.
        if charge.query_scope is not None:
            measured = measured and self.query_pilots.get((band, charge.query_scope), 0) >= self.TAIL_PILOT_COMPLETIONS
        factor = max(scale, (5 * scale + 3) // 4 if measured and self.surge_factor > 1 else self.surge_factor * 1024)
        if not self.calibrated:
            factor = max(factor, self.wave_scale)
        return max(charge.admitted_reserve, charge.pilot_reserve, self._pilot_reserve(charge), charge.peak,
                   (charge.base * factor + 1023) // 1024)

    def _pilot_reserve(self, charge):
        # An unseen rare long target can grow long after cheap workers finish.
        # Price only actual candidates, not an idle blanket reserve. Once
        # admitted, siblings finishing cheaply cannot refund its pilot credit.
        if charge.work_class == "mm2_screen":
            return 0
        if (self.job_limit and charge.size >= self.tail and
                (charge.work_class == "resolver" or
                 self.tail_completions.get(charge.size.bit_length(), 0) < self.TAIL_PILOT_COMPLETIONS)):
            return self.job_limit // 3
        return 0

    def _learn(self, size, base, peak, work_class):
        band = size.bit_length()
        factor = (1024 * peak + base - 1) // base
        if work_class == "mm2_screen":
            self.mm2_scale[band] = max(self.mm2_scale.get(band, 1024), factor)
            return
        if work_class == "resolver":
            self.resolver_scale[band] = max(self.resolver_scale.get(band, 1024), factor)
            return
        self.class_scale[band] = max(self.class_scale.get(band, 1024), factor)
        self.observed_scale = max(self.observed_scale, factor)

    def observe(self, size, query, peak):
        if peak:
            with self.lock:
                worker = _legacy_worker.get()
                work_class = worker.work_class if worker is not None else "nucmer"
                learn_size = worker.size if worker is not None else size
                learn_base = worker.base if worker is not None else self.base(size, query)
                self._learn(learn_size, learn_base, peak, work_class)
                if work_class in {"resolver", "mm2_screen"}:
                    return
                if size >= self.tail:
                    band = size.bit_length()
                    key = (band, worker.query_scope if worker is not None else query)
                    self.query_pilots[key] = self.query_pilots.get(key, 0) + 1
                    self.tail_completions[band] = self.tail_completions.get(band, 0) + 1
                if size * 2 >= self.heavy:
                    self.observed_heavy += 1
                    self.calibrated = True

    def _register(self, future, group):
        with self.lock:
            charge = self.running[future]
            charge.group, charge.rss = group, 0
            if group is None:
                self.live_pool_rss = sum(c.rss for c in self.running.values())

    def _apply_native(self, readings, now):
        for future, group, reading in readings:
            charge = self.running.get(future)
            if charge is None or charge.group != group:
                continue  # command or partition exited while the sample was read
            charge.rss, peak = reading or (0, 0)  # unknown gets NO residual credit
            if peak > charge.peak:
                charge.peak = peak
                self._learn(charge.size, charge.base, peak, charge.work_class)
        self.live_pool_rss = sum(c.rss for c in self.running.values())
        self.pool_debt = _growth_debt(self.pool_history, now, self.live_pool_rss,
                                      self.SURGE_WINDOW_SECONDS, self.WARMUP_SECONDS)

    def _refresh_live(self, force=False):
        now = time.monotonic()
        with self.lock:
            if self.probing:
                return
            if not force:
                if self.budget is None:
                    if now < self.retry_at:
                        return
                elif now - self.live_checked_at < self.LIVE_REFRESH_SECONDS:
                    return
            self.probing = True
            groups = [(f, c.group) for f, c in self.running.items() if c.group is not None]
        sample = None
        readings = []
        try:
            sample = mummer_memory_sample()
            readings = [(f, g, mummer_rss.group_memory(g)) for f, g in groups]
        finally:
            with self.lock:
                self.probing = False
                self.live_checked_at = time.monotonic()
                self.retry_at = self.live_checked_at + job_headroom.RETRY_SECONDS
                if sample is not None:
                    self._set_sample(sample)
                    self._apply_native(readings, self.live_checked_at)

    def submit(self, size, query, fn, args, *, query_scope=None, work_class="nucmer", base=None, cache_probe=False):
        if work_class not in {"nucmer", "resolver", "mm2_screen"}:
            raise ValueError(f"unknown native work class: {work_class}")
        self._refresh_live()
        future = Future()
        with self.lock:
            if self.failure is None:
                charge = WorkerCharge(size, self.base(size, query) if base is None else base,
                                      query_scope=query_scope or query, work_class=work_class, cache_probe=cache_probe)
                self.pending.append((charge, future, fn, args))
                self.dispatch()
            else:
                future.set_exception(self.failure)
        return future

    def _wave_width(self, now):
        if self.sample.bound is None:
            return 1
        # An early representative completion may open a small pilot, never a
        # wide pool. Beyond eight, require several completions AND a full
        # fresh wave without dangerous growth. Add at most eight workers.
        if self.calibrated and self.burst_cap < min(4, self.capacity):
            self.burst_cap = min(4, self.capacity)
            self.burst_at = now
        wide = self.burst_cap >= self.MAX_UNCALIBRATED_WIDTH
        maximum = self.capacity if self.calibrated else min(self.capacity, self.MAX_UNCALIBRATED_WIDTH)
        settle = self.SURGE_WINDOW_SECONDS if wide or not self.calibrated else self.WARMUP_SECONDS
        if (self.braked or not self.pending or self.burst_cap >= maximum or len(self.running) < self.burst_cap or
                self.live_checked_at < self.burst_at + settle):
            return self.burst_cap
        if wide and (self.observed_heavy < 3 or (self.history_source and self.sample.own is None) or
                     max(self.pool_debt, self.growth_reserve) * 4 > max(0, self.sample.bound - self.reserve)):
            return self.burst_cap
        if (not self.calibrated and self.sample.own is not None and self.sample.own_source == self.own_source
                and self.initial_own is not None):
            reserved = sum(c.base for c in self.running.values())
            growth = max(0, self.initial_own - self.sample.own)
            self.wave_scale = max(1024, (1024 * growth + reserved - 1) // reserved)
        self.burst_cap = min(maximum, self.burst_cap + min(8, self.burst_cap))
        self.burst_at = now
        return self.burst_cap

    def dispatch(self):
        # Called under lock. Reprice in-flight reservations and brake on live headroom.
        if self.probing or self.failure is not None:
            return
        now = time.monotonic()
        if self.sample.bound is None and now >= self.retry_at:
            self._set_sample(mummer_memory_sample())
            self.live_checked_at = now
            self.retry_at = now + job_headroom.RETRY_SECONDS
        # A verified cap can appear on any refresh, even after queuing.
        # Only partition callbacks have fenced misses. Run them off-lock
        # without admission, retaining the sample that proved no-fit.
        sample = self.sample._replace(limit=self.job_limit)
        cap = _total_cap(sample)
        if cap and self.pending:
            pending, self.pending = self.pending, []
            for charge, future, fn, args in pending:
                if charge.cache_probe and charge.base + _job_reserve(cap) > cap:
                    params = future, sample, charge.base, fn, args
                    if self.pool is None:
                        Timer(0, _probe_cache, params).start()
                    else:
                        self.pool.submit(_probe_cache, *params)
                else:
                    self.pending.append((charge, future, fn, args))
        if (self.pending and not self.running and (self.job_limit or self.sample.cgroup_limit)
                and all(c.work_class != 'resolver' for c, *_ in self.pending)):
            sample = self.sample._replace(limit=self.job_limit)
            error = native_cap_error(sample, min(c.base for c, *_ in self.pending))
            if error:
                self.failure = error
                for _, future, *_ in self.pending:
                    if not future.done():
                        future.set_exception(error)
                self.pending.clear()
                return
        width = self._wave_width(now)
        reserved = sum(self._estimate(c) for c in self.running.values())
        residual = sum(max(0, self._estimate(c) - c.rss) for c in self.running.values())
        tail_count = sum(c.work_class != "mm2_screen" and c.size >= self.tail for c in self.running.values())
        bound = self.sample.bound
        if self.running and self.sample.own is None and self.own_history and bound is not None:
            bound = min(bound, -self.own_history[-1][1])
        limit = self.job_limit or self.initial_room
        if limit and (self.sample.own is not None or self.live_pool_rss):
            used = max(limit - self.sample.own if self.sample.own is not None else 0, self.live_pool_rss)
            self.pressure = used * 100 >= limit * (55 if self.pressure else 65)
        debt = max(self.pool_debt, self.growth_reserve) if self.running else 0
        climbing = bound is not None and debt * 4 > max(0, bound - self.reserve)
        lost_own = self.history_source is not None and self.sample.own is None
        self.braked = self.pressure or climbing or lost_own
        if self.braked:
            # Do not keep a permit for a formerly full node. As workers drain,
            # ratchet down: release from the brake must itself be a paced ramp.
            ceiling = max(2, len(self.running)) + (0 if self.pressure else 8)
            if self.pressure or ceiling < self.burst_cap:
                self.burst_cap = min(self.burst_cap, ceiling)
                self.burst_at = now
            width = min(width, self.burst_cap)
        while self.pending and len(self.running) < width:
            paused = self.running and self.braked
            for i, (charge, future, fn, args) in enumerate(() if paused else self.pending):
                est = self._estimate(charge)
                if charge.work_class == "resolver" and self.budget is not None and est > self.budget:
                    if self.running:
                        continue
                    break  # An oversized resolver must not use the single blind MUMmer pilot.
                # Ordinary partitions may already have opened every global slot.
                # Above two tails, require measured peers in this band AND a
                # fresh warmup sample since the last tail admission. No saved
                # permits accumulate while the tail queue is empty or braked.
                if charge.work_class != "mm2_screen" and charge.size >= self.tail and tail_count >= 2:
                    if (self.tail_completions.get(charge.size.bit_length(), 0) < self.TAIL_PILOT_COMPLETIONS or
                            self.live_checked_at < self.tail_admitted_at + self.WARMUP_SECONDS):
                        continue
                if self.running and self.budget is not None and reserved + est > self.budget:
                    continue
                # Nothing can finish to disprove a band extrapolation larger
                # than the entire pool budget. Allow one pilot, never a second,
                # and never waive the actual job/host floors.
                solo_probe = (not self.running and self.budget is not None and est > self.budget
                              and est > max(charge.base, self._pilot_reserve(charge)))
                needed = residual + debt + (0 if solo_probe else est)
                if ((bound is not None and bound - needed < self.reserve)
                        or (self.sample.host is not None and self.sample.host - needed < self.host_floor)):
                    continue
                break
            else:
                if now - self.last_throttle_log >= self.THROTTLE_LOG_SECONDS:
                    self.last_throttle_log = now
                    print(
                        f"LGZ MUMmer memory gate: throttling dispatch "
                        f"(running={len(self.running)} pending={len(self.pending)} "
                        f"job_avail_gib={_gib(self.sample.bound)} host_avail_gib={_gib(self.sample.host)} "
                        f"residual_gib={_gib(residual)} pool_rss_gib={_gib(self.live_pool_rss)} "
                        f"growth_reserve_gib={_gib(debt)} soft_brake={self.braked} "
                        f"reserve_gib={self.reserve / 2**30:.2f} "
                        f"scale={self.scale / 1024:.2f}x)",
                        flush=True,
                    )
                break
            self.pending.pop(i)
            if not future.set_running_or_notify_cancel():
                continue
            if charge.work_class == "resolver" and self.budget is not None and est > self.budget:
                future.set_exception(RuntimeError("resolver reservation exceeds collection memory budget"))
                continue
            charge.admitted_reserve = est
            charge.pilot_reserve = self._pilot_reserve(charge)
            self.running[future] = charge
            self.started_at[future] = now
            reserved += est
            residual += est
            if charge.work_class != "mm2_screen" and charge.size >= self.tail:
                tail_count += 1
                self.tail_admitted_at = now
                if tail_count > 2:
                    print(f"LGZ MUMmer tail admission: tail_in_flight={tail_count} band={charge.size.bit_length()} "
                          f"measured={self.tail_completions[charge.size.bit_length()]} "
                          f"job_avail_gib={_gib(bound)} host_avail_gib={_gib(self.sample.host)} "
                          f"residual_gib={_gib(residual)} growth_reserve_gib={_gib(debt)} "
                          f"soft_brake={self.braked}", flush=True)
            self.pool.submit(self.run, future, fn, args)
        if len(self.running) > self.high_concurrency:
            self.high_concurrency = len(self.running)
            if self.high_concurrency >= self.burst_cap:
                self.burst_at = now
            if self.high_concurrency in (2, 4, 8, 16, 24, 32, 48, 64):
                print(f"LGZ MUMmer admission: in_flight={self.high_concurrency} scale={self.scale/1024:.2f}x "
                      f"calibrated={self.calibrated} job_avail_gib={_gib(self.sample.bound)} "
                      f"host_avail_gib={_gib(self.sample.host)}", flush=True)
        if self.running or self.pending:
            self._arm_wake(self.LIVE_REFRESH_SECONDS if self.sample.bound is not None else job_headroom.RETRY_SECONDS)
        else:
            self._cancel_wake()

    def run(self, future, fn, args):
        scope_token = _legacy_worker.set(self.running[future])
        token = active_group_observer.set(partial(self._register, future))
        try:
            result = fn(*args)
        except BaseException as exc:
            with self.lock:
                self.failure = exc
                self._cancel_wake()
                for _, waiting, _, _ in self.pending:
                    if waiting.set_running_or_notify_cancel():
                        waiting.set_exception(exc)
                self.pending.clear()
            future.set_exception(exc)
        else:
            future.set_result(result)
        finally:
            active_group_observer.reset(token)
            _legacy_worker.reset(scope_token)
            self._refresh_live()
            with self.lock:
                self.running.pop(future, None)
                self.live_pool_rss = sum(c.rss for c in self.running.values())
                self.started_at.pop(future, None)
                self.dispatch()


def configured_gate(pool, capacity, sizes, sample, cancel, stack):
    mode = os.environ.get("GPM_MUMMER_GATE_MODE", "legacy")
    gate = MemoryGate(pool, capacity, sizes, sample)
    if mode == "legacy": return gate
    if mode == "auto": mode = "adaptive"
    if mode not in {"shadow", "adaptive"}: raise ValueError("invalid GPM_MUMMER_GATE_MODE")
    grant = (sample.own, sample.own_source, sample.limit)
    fast = mummer_controller.bounded_read(lambda: job_headroom.fast_job_sample(grant))
    if fast is None and job_headroom.retryable_meter(sample):
        # One bounded cold-start retry, never poll the scheduler per partition.
        time.sleep(1)
        grant = job_headroom.scheduler_headroom(include_limit=True)
        fast = mummer_controller.bounded_read(lambda: job_headroom.fast_job_sample(grant))
    if grant[2] and (not gate.job_limit or grant[2] < gate.job_limit):
        gate.job_limit = grant[2]
    if mode == "adaptive" and (not fast or not mummer_attempt.capable()):
        print("LGZ MUMmer adaptive unavailable: no verified job cgroup/lease; using legacy", flush=True)
        return gate
    if mode == "shadow" and not fast and sample.limit and sample.own is not None:
        # Advisory-only scheduler snapshot. Never used for admission or signals.
        fast = job_headroom.FastSample(time.monotonic(), sample.limit, sample.own,
                                      sample.bound or 0, sample.host or 0, 0, "audit-only")
    if fast and mode == "adaptive":
        print(f"LGZ MUMmer gate: adaptive meter={type(fast).__name__} eviction={not isinstance(fast, job_headroom.AdmissionSample)}", flush=True)
    controller = mummer_controller.Controller(gate, cancel, mode, grant, fast, _job_reserve(fast.limit if fast else sample.limit or 0))
    stack.callback(controller.close)
    return controller


class RecoveringAdmission:
    """Only used after an unknown first sample. Waiting callers share one retry clock."""
    def __init__(self, admit):
        self.admit = admit
        self.limit = 1
        self.active = {'chromosome': 0, 'partition': 0}
        self.changed = Condition()
        self.retry_at = time.monotonic() + job_headroom.RETRY_SECONDS

    def run(self, kind, fn, *args):
        with self.changed:
            while self.active[kind] >= self.limit:
                timeout = None
                if self.retry_at is not None:
                    timeout = self.retry_at - time.monotonic()
                    if timeout <= 0:
                        room, source = mummer_available_memory()
                        if room is not None:
                            self.limit = self.admit(room, source)
                            self.retry_at = None
                            self.changed.notify_all()
                        else:
                            self.retry_at = time.monotonic() + job_headroom.RETRY_SECONDS
                        continue
                self.changed.wait(timeout)
            self.active[kind] += 1
        try:
            return fn(*args)
        finally:
            with self.changed:
                self.active[kind] -= 1
                self.changed.notify_all()


def mummer_partition_workers(
    threads: int, partition_sizes: list[int], query_size: int,
    *, available_memory: int | None = None,
) -> int:
    if not partition_sizes:
        return 1
    sample = mummer_available_memory() if available_memory is None else (available_memory, "supplied")
    return _partition_admission(threads, partition_sizes, query_size, *sample)


def _partition_admission(threads, partition_sizes, query_size, available, source):
    cpu_count = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    budget = min(execution_threads(threads), cpu_count)
    # Admission estimate, not a hard RSS guarantee.
    per_job = max(512 * 1024**2, 32 * max(partition_sizes) + 4 * query_size)
    memory_workers = max(1, (available - _job_reserve(available)) // per_job) if available is not None else 1
    workers = max(1, min(budget, len(partition_sizes), memory_workers))
    gib = "unknown" if available is None else f"{available / 2**30:.2f}"
    note = " reason=job_memory_unknown" if available is None else ""
    print(f"LGZ MUMmer admission: threads={budget} pending={len(partition_sizes)} memory_source={source} "
          f"available_gib={gib} per_worker_gib={per_job / 2**30:.2f} workers={workers}{note}", flush=True)
    return workers


def collect_full_chromosomes(order, align, execution, capacity, reserve, collected):
    """Keep enough queries resident to feed the shared pool, plus a tail overlap."""
    partitions = len(execution.partitions)
    events = Queue()
    execution.partition_tail = lambda chromosome: events.put((chromosome, 'tail'))
    waiting = iter(order)
    active = {}
    with ThreadPoolExecutor(max_workers=min(capacity, len(order))) as coordinators:
        def launch():
            chromosome = next(waiting, None)
            if chromosome is None:
                return
            future = coordinators.submit(align, chromosome)
            active[chromosome] = future
            future.add_done_callback(lambda _: events.put((chromosome, 'done')))

        def fill():
            width = (execution.admitted_workers + partitions - 1) // partitions
            for _ in range(width - len(active)):
                launch()

        try:
            fill()
            while active:
                chromosome, event = events.get()
                if event == 'done':
                    collected[chromosome] = active.pop(chromosome).result()
                    fill()
                elif (len(active) == 1 and execution.admitted_workers > 1
                      and len(collected) + len(active) < len(order)):
                    room, _ = mummer_available_memory()
                    if room is not None and room * 7 // 10 >= reserve:
                        launch()
        except BaseException:
            execution.cancel_event.set()
            raise
        finally:
            execution.partition_tail = None


def valid_mummer_cache(directory: Path, fingerprint: str, names: list[str]) -> bool:
    try:
        checkpoint = json.loads((directory / "cache.json").read_text(encoding="utf-8"))
        if not isinstance(checkpoint, dict):
            return False
        hashes = checkpoint.get("output_hashes", {})
        stamps = checkpoint.get("output_stamps") or {}
        return (
            isinstance(hashes, dict)
            and checkpoint.get("status") == "success"
            and checkpoint.get("input_fingerprint") == fingerprint
            and set(hashes) == set(names)
            and all(
                verify_sealed_file(
                    directory / name,
                    expected,
                    stamp=stamps.get(name),
                    check_header=True,
                    hasher=sha256_file,
                )
                for name, expected in hashes.items()
            )
        )
    except (OSError, TypeError, ValueError):
        return False



def raw_recipe(query_sha256, target_sha256, tools, *, screen):
    payload = {
        "raw_alignment_version": 1,
        "query_sha256": query_sha256,
        "target_sha256": target_sha256,
        "tools": {name: command_identity(value) for name, value in tools.items()},
        "parameters": lgz_mummer_parameters(1),
    }
    if screen:
        payload["screen_version"] = 1
    return payload


def raw_mummer_cache_identity(
    server_dir: Path,
    partition: list[tuple[str, str]],
    query_sha256: str,
    tools: dict[str, dict[str, str]],
    prepared_input: PreparedMummerInput | None = None,
    *, screen=False, screen_aligner: str = "nucmer", minimap_tool: dict[str, str] | None = None,
) -> tuple[dict[str, object], str, Path, list[str]]:
    """Numerical identity; a screen version never aliases a full-query key."""
    target_sha256 = prepared_input.sha256 if prepared_input is not None else wrapped_fasta_sha256(partition)
    if screen and screen_aligner == "minimap2":
        if minimap_tool is None:
            fail("minimap2 screen aligner requires minimap_tool identity")
        payload = raw_minimap2_screen_recipe(query_sha256, target_sha256, minimap_tool)
    else:
        payload = raw_recipe(query_sha256, target_sha256, tools, screen=screen)
    namespace = "raw_mummer_screen" if screen else "raw_mummer"
    fingerprint = json_hash(payload)
    cache_dir = workspace_join(server_dir, f"grt/cache/step12/{namespace}/v1", fingerprint)
    return payload, fingerprint, cache_dir, ["result.coords", *MUMMER_LOG_NAMES]



def raw_locations(primary, execution=None, screen=False):
    root = getattr(execution, "screen_root" if screen else "raw_root", None)
    extra = getattr(execution, "extra_screen" if screen else "extra_raw", ())
    roots = [root or primary.parent, *extra, *raw_cache.extra_roots(screen)]
    return [raw_cache.namespace_root(p, screen) / primary.name for p in dict.fromkeys(roots)]


def partition_members(partition, index, execution, members):
    # A record known elsewhere in D0 is not valid in this target partition.
    records = partition or (execution.partitions[index-1] if execution else ())
    return {name: members[name] for name, _ in records}


def read_permit(path):
    """A native hit discovered after dispatch is re-admitted at its actual read cost."""
    attempt = mummer_attempt.current.get()
    if attempt:
        coords = path / "result.coords"
        budget = max(512 << 20, 128 * coords.lstat().st_size)
        if attempt.task.evictions:
            if budget > attempt.admit_price:
                fail("protected MUMmer retry has insufficient cache read budget")
            return
        if attempt.io_budget < budget or getattr(attempt, "hinted_path", None) != coords:
            raise mummer_attempt.NeedsNativePermit(coords, budget)


def verify_raw_entry(path, payload, names, parse=None):
    if (not raw_cache.regular_entry(path, names) or not valid_mummer_cache(path, json_hash(payload), names)
            or json.loads((path / 'cache.json').read_bytes()).get('fingerprint_payload') != payload):
        fail(f"invalid immutable raw MUMmer entry: {path}")
    if parse:
        parse(path / 'result.coords')


def entry_exists(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def find_raw_entry(locations, payload, names, parse=None):
    for path in locations:
        if entry_exists(path):
            try:
                read_permit(path)
                verify_raw_entry(path, payload, names, parse)
            except FileNotFoundError:
                if entry_exists(path):
                    fail(f"incomplete immutable raw MUMmer entry: {path}")
                continue
            return path
    return None


def complete_raw_mummer_cache(
    server_dir: Path,
    chromosome: str,
    q_sequence: str,
    target_partitions: list[list[tuple[str, str]]],
    tools: dict[str, dict[str, str]],
    execution: MummerExecution | None = None,
) -> bool:
    """Return true only when every full-query partition cache is validated."""
    query_sha256 = wrapped_fasta_sha256([(chromosome, q_sequence)])
    for index, partition in enumerate(target_partitions, start=1):
        _payload, fingerprint, cache_dir, names = raw_mummer_cache_identity(
            server_dir, partition, query_sha256, tools,
            execution.inputs[index] if execution is not None else None,
        )
        locations = raw_locations(cache_dir, execution)
        def verify(_server):
            return find_raw_entry(locations, _payload, names) is not None
        # One outstanding verification per coordinator; use the same adaptive
        # reader/size guard as parsing rather than hashing on a coordinator thread.
        present = (execution.submit_part(index, len(q_sequence), verify, server_dir,
                                         kind="full", query_digest=query_sha256, tools=tools).result()
                   if execution else verify(server_dir))
        if not present:
            return False
    return bool(target_partitions)



@contextmanager
def _attempt_key(execution, cache_dir):
    with execution.cache_lock(cache_dir) if execution is not None else nullcontext():
        try:
            yield
        except mummer_attempt.PreemptedForMemory:
            # The supervisor proved all descendants gone; log/output FDs are closed.
            try:
                mummer_attempt.current.get().cleanup()
            except BaseException:
                execution.cancel_event.set()
                raise
            raise
        except mummer_attempt.NeedsNativePermit:
            raise
        except BaseException:
            if mummer_attempt.current.get() is not None:
                execution.cancel_event.set()
            raise


def _verified_sample(controller):
    gate = getattr(controller, 'legacy', controller)
    if not isinstance(gate, MemoryGate):
        return None
    sample = gate.sample._replace(limit=gate.job_limit)
    if isinstance(controller, mummer_controller.Controller) and controller.policy:
        cap = controller.policy.sample.limit
        if cap and (not sample.limit or cap < sample.limit):
            return sample._replace(limit=cap, grant_detail='adaptive meter '+sample.grant_detail)
    return sample


def _require_native_capacity(execution, size, query, *, mm2=False):
    if _cache_only.get() is not None:
        sample, charge = _cache_only.get()
    else:
        sample = _verified_sample(getattr(execution, 'gate', None)) if execution else mummer_memory_sample()
        charge = (mm2_screen_base if mm2 else MemoryGate.base)(size, query)
    if sample and (error := native_cap_error(sample, charge)):
        raise error


def cached_mummer_partition(
    server_dir: Path, temporary: Path, stage: str, chromosome: str,
    index: int, total: int, partition: list[tuple[str, str]],
    query_sha256: str, query_length: int, target_kind: str,
    members_by_record: dict[str, dict[str, str]], donor_lengths: dict[str, int],
    tools: dict[str, dict[str, str]], cancel_event: Event,
    prepared_input: PreparedMummerInput | None = None,
    execution: MummerExecution | None = None,
    *, query_filename="query.fa",
) -> tuple[Path, bool, float]:
    """Cache numerical alignments independently of repair stage/provenance."""
    started = time.monotonic()
    label = f"part-{index:04d}"
    payload, fingerprint, cache_dir, names = raw_mummer_cache_identity(
        server_dir, partition, query_sha256, tools, prepared_input
    )
    locations = raw_locations(cache_dir, execution)
    cache_dir = locations[0]
    members_by_record = partition_members(partition, index, execution, members_by_record)
    parse = partial(parse_mummer_coords, stage=stage, chromosome=chromosome, chromosome_length=query_length,
                    members_by_record=members_by_record, donor_lengths=donor_lengths)
    with _attempt_key(execution, cache_dir):
        if cancel_event.is_set():
            fail("MUMmer partition cancelled")
        hit = find_raw_entry(locations, payload, names, parse)
        if hit is not None:
            elapsed = time.monotonic() - started
            print(f"LGZ {stage} MUMmer {chromosome} {index}/{total}: CACHE_HIT ({elapsed:.2f}s)", flush=True)
            return hit, True, elapsed
        _require_native_capacity(execution, sum(len(seq) for _, seq in partition), query_length)
        work = mummer_attempt.scratch(temporary, label)
        target_path = prepared_input.path if prepared_input is not None else work / "target.fa"
        if prepared_input is None:
            write_fasta(target_path, partition)
            verify_partition_bytes(target_path, payload["target_sha256"])
        if target_kind == "ordinary_donor" and prepared_input is None:
            write_tsv(target_path.with_suffix(".manifest.tsv"), DONOR_MEMBER_FIELDS,
                      [members_by_record[name] for name, _sequence in partition])
        delta = work / "result.delta"
        filtered = work / "filtered.delta"
        coords = work / "result.coords"
        nucmer_parameters = payload["parameters"]["nucmer"]
        commands = [
            ("nucmer", [tools["nucmer"]["resolved"], "--maxmatch", "-c", str(nucmer_parameters["min_cluster"]),
                        "-l", str(nucmer_parameters["min_match"]),
                        f"--batch={nucmer_parameters['batch']}", "-t", str(nucmer_parameters["threads"]),
                        "-p", str(work / "result"), str(target_path), str(temporary / query_filename)], None),
            ("delta_filter", [tools["delta-filter"]["resolved"], "-l",
                              str(payload["parameters"]["delta_filter"]["min_alignment"]), str(delta)], filtered),
            ("show_coords", [tools["show-coords"]["resolved"], "-r", "-l", str(filtered)], coords),
        ]
        print(f"LGZ {stage} MUMmer {chromosome} {index}/{total}: START", flush=True)
        if prepared_input is not None:
            prepared_input.check_native_input()
        peaks = {}
        header_only_delta = False
        for tool_name, command, output in commands:
            logs = [work / f"{tool_name}.{suffix}" for suffix in ("command.txt", "stdout.log", "stderr.log")]
            if tool_name == "delta_filter":
                if not delta.is_file() or delta.stat().st_size == 0:
                    fail(f"nucmer did not create a non-empty delta for {stage}:{chromosome}:{label}")
                header_only_delta = is_header_only_mummer_delta(delta)
            if tool_name != "nucmer" and header_only_delta:
                output.write_bytes(delta.read_bytes() if tool_name == "delta_filter" else b"")
                write_skipped_command_logs(command, *logs, "nucmer produced no alignments")
            else:
                peaks[tool_name] = run_logged(command, work, *logs, output, cancel_event=cancel_event)
        if not filtered.is_file() or not coords.is_file():
            fail(f"partitioned MUMmer did not create filtered coordinates for {stage}:{chromosome}:{label}")
        parse_mummer_coords(coords, stage, chromosome, query_length, members_by_record, donor_lengths)
        elapsed = time.monotonic() - started
        checkpoint = {
            "status": "success", "input_fingerprint": fingerprint,
            "fingerprint_payload": payload, "elapsed_seconds": elapsed, "peak_rss_bytes": peaks,
            "output_hashes": {name: sha256_file(work / name) for name in names},
        }
        if execution and execution.gate:
            execution.gate.observe(execution.partition_size(index), query_length, max((v or 0 for v in peaks.values()), default=0))
        # Publish only a fully validated partition. A failed neighbour never
        # removes this checkpoint; partial work remains in the stage diagnostics.
        if prepared_input is not None:
            prepared_input.check_native_input()
        for path in work.iterdir():
            if path.name not in names:
                path.unlink()
        (work / "cache.json").write_text(json.dumps(checkpoint, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        attempt = mummer_attempt.current.get()
        if attempt: attempt.commit()
        hit = raw_cache.publish(work, cache_dir, names, lambda p: verify_raw_entry(p, payload, names, parse))
        _rmtree_best_effort(work)  # private attempt only; never remove the canonical key
        elapsed = time.monotonic() - started
        status = "CACHE_HIT" if hit else "SUCCESS"
        print(f"LGZ {stage} MUMmer {chromosome} {index}/{total}: {status} ({elapsed:.2f}s)", flush=True)
        return cache_dir, hit, elapsed


def cached_mummer_screen_partition(
    server_dir: Path,
    temporary: Path,
    stage: str,
    chromosome: str,
    index: int,
    total: int,
    partition: list[tuple[str, str]],
    query_sha256: str,
    windows: dict[str, dict[str, int]],
    members_by_record: dict[str, dict[str, str]],
    donor_lengths: dict[str, int],
    tools: dict[str, dict[str, str]],
    cancel_event: Event,
    prepared_input: PreparedMummerInput | None = None,
    execution: MummerExecution | None = None,
    *, count_for_chromosome_length=None,
    minimap_tool: dict[str, str] | None = None,
) -> tuple[Path, bool, float, list[dict[str, object]] | int, bool]:
    """Publish or reuse the immutable window-domain numerical result."""
    started = time.monotonic()
    label = f"part-{index:04d}"
    records = partition or (execution.partitions[index - 1] if execution else ())
    partition_bp = sum(len(sequence) for _name, sequence in records)
    aligner = screen_aligner_for_partition(partition_bp, minimap_tool)
    payload, fingerprint, primary, names = raw_mummer_cache_identity(
        server_dir, partition, query_sha256, tools, prepared_input,
        screen=True, screen_aligner=aligner, minimap_tool=minimap_tool,
    )
    locations = raw_locations(primary, execution, True)
    cache_dir = locations[0]
    members_by_record = partition_members(partition, index, execution, members_by_record)
    def parse(path):
        if count_for_chromosome_length is not None:
            return sum(1 for _ in iter_mummer_coords(path, stage, chromosome, count_for_chromosome_length,
                       members_by_record, donor_lengths, windows))
        return parse_mummer_screen_coords(path, windows, members_by_record, donor_lengths)
    with _attempt_key(execution, cache_dir):
        if cancel_event.is_set():
            fail("MUMmer screen partition cancelled")
        hit = find_raw_entry(locations, payload, names)
        if hit is not None:
            rows = parse(hit / "result.coords")
            elapsed = time.monotonic() - started
            print(
                f"LGZ {stage} screen {chromosome} {index}/{total}: CACHE_HIT ({elapsed:.2f}s)",
                flush=True,
            )
            return hit, True, elapsed, rows, False
        _require_native_capacity(execution, partition_bp, sum(w['end']-w['start']+1 for w in windows.values()),
                                 mm2=aligner == 'minimap2')
        work = mummer_attempt.scratch(temporary, label)
        target_path = prepared_input.path if prepared_input is not None else work / "target.fa"
        if prepared_input is None:
            write_fasta(target_path, partition)
            verify_partition_bytes(target_path, payload["target_sha256"])
        coords = work / "result.coords"
        parameters = payload["parameters"]
        print(f"LGZ {stage} screen {chromosome} {index}/{total}: START", flush=True)
        if prepared_input is not None:
            prepared_input.check_native_input()
        peaks = {}
        if aligner == "minimap2":
            mm2_params = parameters["minimap2"]
            paf_path = work / "result.paf"
            query_path = temporary / "query.fa"
            mm2_cmd = [
                minimap_tool["resolved"],
                "-x", str(mm2_params["preset"]),
                *(["-c"] if mm2_params.get("base_alignment") else []),
                *(["-g", str(mm2_params["max_chain_gap"])] if mm2_params.get("max_chain_gap") else []),
                *(["-r", str(mm2_params["bandwidth"])] if mm2_params.get("bandwidth") else []),
                "-U", str(mm2_params["occ_bounds"]),
                "-f", str(mm2_params["repeat_fraction"]),
                "--secondary=yes" if mm2_params["secondary"] else "--secondary=no",
                "-N", str(mm2_params["max_secondary"]),
                "-p", str(mm2_params["sec_to_pri_ratio"]),
                "-t", str(mm2_params["threads"]),
                str(target_path),
                str(query_path),
            ]
            peaks["minimap2"] = run_logged(
                mm2_cmd,
                work,
                work / "minimap2.command.txt",
                work / "minimap2.stdout.log",
                work / "nucmer.stderr.log",
                paf_path,
                cancel_event=cancel_event,
            )
            if not paf_path.is_file():
                fail(
                    f"minimap2 did not create screen PAF for "
                    f"{stage}:{chromosome}:{label}"
                )
            with paf_path.open(encoding="utf-8") as paf_handle:
                paf_rows = sum(1 for raw in paf_handle if raw.strip())
            record_order = {name: pos for pos, (name, _sequence) in enumerate(records)}
            coords_rows = paf_to_mummer_coords(
                paf_path,
                coords,
                target_path,
                query_path,
                min_alignment=int(mm2_params["min_alignment"]),
                record_order=record_order,
            )
            (work / "nucmer.command.txt").write_text(
                f"skipped: screen_aligner=minimap2_v2\nminimap2: {shlex.join(mm2_cmd)}\n",
                encoding="utf-8",
                newline="",
            )
            (work / "nucmer.stdout.log").write_text(
                f"minimap2_screen_v2: paf_rows={paf_rows}, coords_rows={coords_rows}\n",
                encoding="utf-8",
                newline="",
            )
            write_skipped_command_logs(
                [
                    tools.get("delta-filter", {}).get("resolved", "delta-filter"),
                    "-l",
                    str(mm2_params["min_alignment"]),
                    str(work / "result.delta"),
                ],
                work / "delta_filter.command.txt",
                work / "delta_filter.stdout.log",
                work / "delta_filter.stderr.log",
                "screen_aligner=minimap2_v2",
            )
            write_skipped_command_logs(
                [
                    tools.get("show-coords", {}).get("resolved", "show-coords"),
                    "-r",
                    "-l",
                    str(work / "filtered.delta"),
                ],
                work / "show_coords.command.txt",
                work / "show_coords.stdout.log",
                work / "show_coords.stderr.log",
                "screen_aligner=minimap2_v2",
            )
            if not coords.is_file():
                fail(
                    f"minimap2 screen conversion did not create coordinates for "
                    f"{stage}:{chromosome}:{label}"
                )
        else:
            delta = work / "result.delta"
            filtered = work / "filtered.delta"
            commands = [
                (
                    "nucmer",
                    [
                        tools["nucmer"]["resolved"],
                        "--maxmatch",
                        "-c",
                        str(parameters["nucmer"]["min_cluster"]),
                        "-l",
                        str(parameters["nucmer"]["min_match"]),
                        f"--batch={parameters['nucmer']['batch']}",
                        "-t",
                        "1",
                        "-p",
                        str(work / "result"),
                        str(target_path),
                        str(temporary / "query.fa"),
                    ],
                    None,
                ),
                (
                    "delta_filter",
                    [
                        tools["delta-filter"]["resolved"],
                        "-l",
                        str(parameters["delta_filter"]["min_alignment"]),
                        str(delta),
                    ],
                    filtered,
                ),
                (
                    "show_coords",
                    [tools["show-coords"]["resolved"], "-r", "-l", str(filtered)],
                    coords,
                ),
            ]
            header_only_delta = False
            for tool_name, command, output in commands:
                logs = [
                    work / f"{tool_name}.{suffix}"
                    for suffix in ("command.txt", "stdout.log", "stderr.log")
                ]
                if tool_name == "delta_filter":
                    if not delta.is_file() or delta.stat().st_size == 0:
                        fail(
                            f"nucmer did not create a non-empty screen delta for "
                            f"{stage}:{chromosome}:{label}"
                        )
                    header_only_delta = is_header_only_mummer_delta(delta)
                if tool_name != "nucmer" and header_only_delta:
                    output.write_bytes(delta.read_bytes() if tool_name == "delta_filter" else b"")
                    write_skipped_command_logs(command, *logs, "nucmer screen produced no alignments")
                else:
                    peaks[tool_name] = run_logged(command, work, *logs, output, cancel_event=cancel_event)
            if not filtered.is_file() or not coords.is_file():
                fail(
                    f"partitioned MUMmer screen did not create filtered coordinates for "
                    f"{stage}:{chromosome}:{label}"
                )
        rows = parse(coords)
        if execution and execution.gate:
            query_bp = sum(w['end'] - w['start'] + 1 for w in windows.values())
            execution.gate.observe(execution.partition_size(index), query_bp, max((v or 0 for v in peaks.values()), default=0))
        elapsed = time.monotonic() - started
        checkpoint = {
            "status": "success",
            "input_fingerprint": fingerprint,
            "fingerprint_payload": payload,
            "elapsed_seconds": elapsed,
            "peak_rss_bytes": peaks,
            "output_hashes": {name: sha256_file(work / name) for name in names},
        }
        if prepared_input is not None:
            prepared_input.check_native_input()
        for path in work.iterdir():
            if path.name not in names:
                path.unlink()
        (work / "cache.json").write_text(
            json.dumps(checkpoint, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        attempt = mummer_attempt.current.get()
        if attempt: attempt.commit()
        def verify_publish(path):
            nonlocal rows
            verify_raw_entry(path, payload, names)
            if path == cache_dir:
                # The staged copy has the hashes of the context-validated private
                # result. On a race, only the actual winner's rows may escape.
                rows = None
                rows = parse(path / "result.coords")

        try:
            race = raw_cache.publish(work, cache_dir, names, verify_publish)
        finally:
            _rmtree_best_effort(work)
        elapsed = time.monotonic() - started
        if race:
            print(f"LGZ {stage} screen {chromosome} {index}/{total}: publication race", flush=True)
        print(
            f"LGZ {stage} screen {chromosome} {index}/{total}: SUCCESS ({elapsed:.2f}s)",
            flush=True,
        )
        return cache_dir, False, elapsed, rows, race



def wrapped_fasta_sha256(records, out=None):
    """Hash exactly the bytes write_fasta submits, without a second chromosome-sized buffer."""
    digest = hashlib.sha256()

    class Sink:
        def write(self, text):
            data = text.encode('utf-8')
            digest.update(data)
            if out is not None:
                out.write(data)

    write_fasta_records(Sink(), records)
    return digest.hexdigest()


def projection_header(stage, chromosome, source_hash, sequence, windows, query_digest, q0_cuts=None):
    return {**({"q0_deletions_1_based_closed": q0_cuts} if q0_cuts else {}),
            "schema_version": WINDOW_POLICY["projection"], "coordinate_system": "mummer_1_based_closed",
            "stage": stage, "chr": chromosome,
            "q_source_sha256": source_hash, "chromosome_length": len(sequence),
            "q_chromosome_sha256": sha256_ascii(sequence),
            "window_query_sha256": query_digest, "windows": windows,
            "geometry": {"search_range": PATCH_MAX_ANCHOR_DISTANCE if stage == "step1" else CORRECTION_SEARCH_RANGE,
                         "guard_bp": STEP1_SCREEN_GUARD_BP if stage == "step1" else MUMMER_MIN_ALIGNMENT}}


def parse_projected_wrapper(
    directory, header, partitions, members, lengths, sequence, tools, inputs=None,
    *, minimap_tool=None,
):
    """Decode by physical partition extent, never by guessing the query tag."""
    manifest = json.loads((directory / "screen_windows.json").read_text())
    if (any(manifest.get(k) != v for k, v in header.items()) or
            list(manifest['windows']) != list(header['windows']) or
            sha256_file(directory / 'query.fa') != header['window_query_sha256']):
        fail(f"invalid MUMmer window projection binding: {directory}")
    entries = manifest['partitions']
    if len(entries) != len(partitions):
        fail("invalid MUMmer projection partition count")
    full = directory / 'full_query.fa'
    mixed = any(e['kind'] == 'full' for e in entries)
    if full.exists() != mixed or manifest['full_query_sha256'] != (
            wrapped_fasta_sha256([(header['chr'], sequence)]) if mixed else '') or (
            mixed and sha256_file(full) != manifest['full_query_sha256']):
        fail("invalid MUMmer full query binding")
    rows, number, combined = [], 0, hashlib.sha256()
    path = directory / 'result.coords'
    with path.open('rb') as stream:
        for i, (entry, partition) in enumerate(zip(entries, partitions), 1):
            kind = entry['kind']
            if (entry['partition'] != i or kind not in ('gap_windows', 'full') or
                    entry['line_start'] != number+1 or entry['line_end'] < number or entry['byte_start0'] != stream.tell() or
                    bool(entry['trigger_key']) != (kind == 'full') or
                    bool(entry['escalation_reason']) != (kind == 'full')):
                fail("invalid MUMmer projection partition extent or kind")
            target_digest = inputs[i].sha256 if inputs else wrapped_fasta_sha256(partition)
            partition_bp = sum(len(seq) for _name, seq in partition)
            if screen_aligner_for_partition(partition_bp, minimap_tool) == "minimap2":
                screen_key = json_hash(
                    raw_minimap2_screen_recipe(header['window_query_sha256'], target_digest, minimap_tool)
                )
            else:
                screen_key = json_hash(raw_recipe(header['window_query_sha256'], target_digest, tools, screen=True))
            if kind == 'full':
                key = json_hash(raw_recipe(manifest['full_query_sha256'], target_digest, tools, screen=False))
                proof = entry.get('trigger_evidence')
                if (entry['trigger_key'] != screen_key or entry['escalation_reason'] != 'source_fence_clipped_anchor' or
                        not isinstance(proof, dict) or proof.get('key') != screen_key or not proof.get('window_rows') or
                        not proof.get('candidates') or not re.fullmatch('[0-9a-f]{64}', proof.get('coords_sha256', ''))):
                    fail('invalid MUMmer escalation provenance')
            else:
                key = screen_key
            if entry['input_key'] != key:
                fail('invalid MUMmer authoritative partition key')
            allowed = {name: members[name] for name, _ in partition}
            count, digest = 0, hashlib.sha256()
            while number < entry['line_end']:
                raw = stream.readline()
                if not raw or (i < len(entries) and not raw.endswith(b'\n')):
                    fail("incomplete MUMmer partition line")
                digest.update(raw)
                combined.update(raw)
                number += 1
                row = decode_mummer_line(raw.decode('utf-8'), path, number, header['stage'], header['chr'],
                                         len(sequence), allowed, lengths, header['windows'] if kind == 'gap_windows' else None)
                if row is not None:
                    row['partition'] = i
                    rows.append(row)
                    count += 1
            if (digest.hexdigest() != entry['coords_sha256'] or count != entry['alignment_count'] or
                    stream.tell() != entry['byte_end0']):
                fail("invalid MUMmer projection block hash or row count")
        if stream.read(1) or combined.hexdigest() != manifest.get("coords_sha256"):
            fail("MUMmer combined stream differs from projection map")
    return rows


@dataclass(frozen=True)
class PartitionResult:
    directory: Path
    cache_hit: bool
    elapsed: float
    alignment_count: int
    publication_race: bool | None = None  # Full worker reports hit, not distinct race status.


def assemble_parts(directory, results, triggers, *, direct):
    """Stream verbatim authoritative blocks in input order (including empty blocks)."""
    entries, number, combined = [], 0, hashlib.sha256()
    with ExitStack() as stack:
        coords = stack.enter_context((directory / 'result.coords').open('wb'))
        logs = {n: stack.enter_context((directory / n).open('wb')) for n in MUMMER_LOG_NAMES}
        for i, result in sorted(results.items()):
            part = result.directory
            trigger = triggers.get(i)
            start, byte_start, digest = number + 1, coords.tell(), hashlib.sha256()
            with (part / 'result.coords').open('rb') as src:
                if not direct:
                    # Full has no projection map and needs no per-line Python loop.
                    if i < len(results) and src.seek(0, os.SEEK_END):
                        src.seek(-1, os.SEEK_END)
                        if src.read(1) != b'\n':
                            fail(f"unterminated non-final MUMmer partition {i}")
                    src.seek(0)
                    shutil.copyfileobj(src, coords)
                else:
                    for raw in src:
                        if i != len(results) and not raw.endswith(b'\n'):
                            fail(f"unterminated non-final MUMmer partition {i}")
                        coords.write(raw)
                        digest.update(raw)
                        combined.update(raw)
                        number += 1
            for name, output in logs.items():
                output.write(f"# part-{i:04d}\n".encode())
                with (part / name).open('rb') as src:
                    shutil.copyfileobj(src, output)
            if not direct:
                continue
            entries.append(dict(partition=i, kind='gap_windows' if direct and not trigger else 'full',
                                input_key=part.name, coords_sha256=digest.hexdigest(), line_start=start,
                                line_end=number, byte_start0=byte_start, byte_end0=coords.tell(),
                                alignment_count=result.alignment_count, trigger_key=trigger['key'] if trigger else '',
                                trigger_evidence=trigger,
                                escalation_reason='source_fence_clipped_anchor' if trigger else ''))
    return entries, combined.hexdigest()


def cached_mummer_chromosome(
    server_dir: Path,
    stage: str,
    chromosome: str,
    q_source_sha256: str,
    q_sequence: str,
    q_segment_rows: list[dict[str, object]],
    donor_set: dict[str, str],
    members_by_record: dict[str, dict[str, str]],
    donor_lengths: dict[str, int],
    tools: dict[str, dict[str, str]],
    threads: int,
    should_align: bool,
    target_kind: str = "ordinary_donor",
    mummer_scope: str = DEFAULT_MUMMER_SCOPE,
    execution: MummerExecution | None = None,
    parsed_rows: list[dict[str, object]] | None = None,
    scope_receipt=None, *, gaps=None, q0_cuts=None, resolve_fences=None, resolution_context=None, partition_plan=None,
    scope_identity=None, minimap_tool=None,
) -> tuple[Path, bool, str]:
    if resolve_fences is not None and resolution_context is None:
        fail("source-fence resolver requires a fingerprinted authorization context")
    if mummer_scope not in MUMMER_SCOPES:
        fail(f"unsupported MUMmer scope: {mummer_scope}")
    if mummer_scope == "gap-screen" and stage not in {"step1", "step2"}:
        fail("gap-screen MUMmer scope is only supported for Step1/Step2")
    parameters = lgz_mummer_parameters(threads)
    if partition_plan is not None:
        target_partitions, partition_manifest = partition_plan
    elif execution is not None:
        target_partitions, partition_manifest = execution.partitions, execution.manifest
    else:
        target_partitions = partition_mummer_targets(indexed_targets(server_dir, donor_set))
        partition_manifest = mummer_partition_manifest(target_partitions)
    requested = mummer_scope
    reason = "requested" if should_align else "no_alignment_required"
    windows = {}
    records = []
    if requested == "gap-screen":
        records, windows = mummer_screen_windows(chromosome, stage, q_sequence, gaps)
        if should_align and list(windows.values()) == [{"start": 1, "end": len(q_sequence)}]:
            mummer_scope, reason = "full", "windows_cover_chromosome"
    window_bp = sum(len(seq) for _, seq in records)
    direct = mummer_scope == "gap-screen"
    queries = (records if should_align else []) if direct else [(chromosome, q_sequence)]
    query_sha256 = wrapped_fasta_sha256(queries)
    del records
    header = projection_header(stage, chromosome, q_source_sha256, q_sequence, windows, query_sha256, q0_cuts) if direct else None
    active = target_partitions if should_align else []
    mm2_screen_active = direct and any(
        screen_aligner_for_partition(sum(len(seq) for _name, seq in part), minimap_tool) == "minimap2"
        for part in active
    )
    mm2_screen_min_bp = effective_mm2_screen_min_bp() if mm2_screen_active else None
    def decode(directory):
        if direct:
            return parse_projected_wrapper(directory, header, active, members_by_record, donor_lengths, q_sequence,
                                           tools, execution.inputs if execution else None, minimap_tool=minimap_tool)
        return parse_mummer_coords(directory / 'result.coords', stage, chromosome, len(q_sequence), members_by_record, donor_lengths)
    def receipt(directory):
        if scope_receipt is not None:
            entries = json.loads((directory / 'screen_windows.json').read_text())['partitions'] if direct else []
            scope_receipt.update(requested_scope=requested, effective_scope=mummer_scope, scope_reason=reason,
                                 window_count=len(windows), window_bp=window_bp, chromosome_bp=len(q_sequence),
                                 escalated_partitions=[e['partition'] for e in entries if e['trigger_key']])
    fingerprint_payload = {
        "workflow": WORKFLOW,
        "engine_version": ENGINE_VERSION,
        "engine_sha256": ENGINE_SHA256,
        "stage": stage,
        "chr": chromosome,
        "q_source_sha256": q_source_sha256,
        "q_chromosome_sha256": header["q_chromosome_sha256"] if direct else sha256_ascii(q_sequence),
        "q_segments_sha256": json_hash(q_segment_rows),
        "query_artifact_sha256": query_sha256,
        "target_kind": target_kind,
        "member_manifest_sha256": json_hash(members_by_record),
        "target_id": donor_set["donor_set_id"],
        "target_sha256": donor_set["fasta_sha256"],
        "donor_fragment_index_sha256": (
            sha256_file(workspace_join(server_dir, "metadata/grt_donor_fragments.tsv"))
            if target_kind == "ordinary_donor"
            else ""
        ),
        "tools": {name: command_identity(value) for name, value in tools.items()},
        "parameters": parameters,
        "mummer_scope": mummer_scope,
        "requested_scope": requested,
        "window_policy": WINDOW_POLICY if requested == "gap-screen" else None,
        "window_projection": header,
        **({"q0_deletions_1_based_closed": q0_cuts} if q0_cuts else {}),
        "resolution_context": resolution_context if direct else None,
        "target_partitioning": {
            "large_record_min_bp": MUMMER_LARGE_TARGET_BP,
            "small_chunk_max_bp": MUMMER_SMALL_CHUNK_BP,
            "partitions": partition_manifest,
        },
        "should_align": should_align,
        # safe_donor_pool_v2 only: v1 wrapper fingerprints stay byte-identical.
        **({"donor_scope": scope_identity} if scope_identity is not None else {}),
        **(
            {
                "screen_aligner_v2": {
                    "aligner": "minimap2",
                    "min_bp": mm2_screen_min_bp,
                    "tool": command_identity(minimap_tool),
                    "parameters": minimap2_screen_parameters(),
                }
            }
            if mm2_screen_active
            else {}
        ),
    }
    fingerprint = json_hash(fingerprint_payload)
    chromosome_key = stable_id("chr", chromosome, 16)
    cache_parent = workspace_join(server_dir, f"grt/cache/step12/{stage}/mummer/{chromosome_key}")
    cache_dir = cache_parent / fingerprint
    checkpoint_path = cache_dir / "cache.json"
    output_names = ["query.fa", "result.coords", "target_partitions.json", *MUMMER_LOG_NAMES]
    if direct:
        output_names.extend(["screen_windows.json", "screen_partitions.tsv"])
    def load_winner():
        checkpoint = json.loads(checkpoint_path.read_text())
        hashes = checkpoint.get("output_hashes", {})
        stamps = checkpoint.get("output_stamps") or {}
        expected = set(output_names)
        if direct and (cache_dir / 'full_query.fa').exists():
            expected.add('full_query.fa')
        if (checkpoint.get("status") != "success" or checkpoint.get("input_fingerprint") != fingerprint or
                json_hash(checkpoint.get('fingerprint_payload')) != fingerprint or set(hashes) != expected or
                any(
                    not verify_sealed_file(
                        cache_dir / n, h, stamp=stamps.get(n), check_header=True, hasher=sha256_file
                    )
                    for n, h in hashes.items()
                )):
            fail(f"invalid MUMmer wrapper checkpoint: {cache_dir}")
        validated_rows = decode(cache_dir)
        if parsed_rows is not None:
            parsed_rows.extend(validated_rows)
        receipt(cache_dir)
        return cache_dir, True, chromosome_key

    if checkpoint_path.is_file():
        return load_winner()
    cache_parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{fingerprint}.", dir=cache_parent))
    try:
        write_fasta(temporary / "query.fa", queries)
        del queries
        (temporary / 'target_partitions.json').write_text(json.dumps([
            {**part, 'selected': bool(should_align)} for part in partition_manifest], indent=2) + '\n')
        cancel_event = execution.cancel_event if execution else Event()
        results, triggers = {}, {}
        def batch(indices, kind, digest, query_bp):
            def work(server, index):
                part = target_partitions[index-1]
                args = (server, temporary, stage, chromosome, index, len(active), part, digest)
                tail = (members_by_record, donor_lengths, tools, cancel_event,
                        execution.inputs[index] if execution else None, execution)
                if kind == 'screen':
                    directory, hit, elapsed, count, race = cached_mummer_screen_partition(
                        *args, windows, *tail, count_for_chromosome_length=len(q_sequence),
                        minimap_tool=minimap_tool)
                    return PartitionResult(directory, hit, elapsed, count, race)
                directory, hit, elapsed = cached_mummer_partition(*args, len(q_sequence), target_kind, *tail,
                    query_filename='full_query.fa' if direct else 'query.fa')
                # Only a projected wrapper needs per-block row counts.
                count = (sum(1 for _ in iter_mummer_coords(directory / 'result.coords', stage, chromosome, len(q_sequence),
                         {name: members_by_record[name] for name, _ in part}, donor_lengths)) if direct else 0)
                return PartitionResult(directory, hit, elapsed, count)
            if not indices:
                return
            with ExitStack() as stack:
                if not execution:
                    sizes = [sum(len(seq) for _, seq in target_partitions[i-1]) for i in indices]
                    pool = stack.enter_context(ThreadPoolExecutor(max_workers=mummer_partition_workers(threads, sizes, query_bp)))
                futures = {}
                try:
                    for i in execution.indices(indices) if execution else sorted(indices):
                        future = (execution.submit_part(i, query_bp, work, server_dir, i, kind=kind, query_digest=digest,
                                                        tools=tools, minimap_tool=minimap_tool)
                                  if execution else pool.submit(work, server_dir, i))
                        futures[future] = i
                    for finished, future in enumerate(as_completed(futures), 1):
                        results[futures[future]] = future.result()
                        if (execution and execution.partition_tail and len(futures) >= execution.admitted_workers and
                                len(futures) - finished == execution.admitted_workers - 1):
                            execution.partition_tail(chromosome)
                except BaseException:
                    cancel_event.set()
                    for future in futures:
                        future.cancel()
                    if execution and isinstance(execution.gate, mummer_controller.Controller):
                        for future in futures:
                            if not future.cancelled(): future.exception()
                    raise
        batch(set(range(1,len(active)+1)), 'screen' if direct else 'full', query_sha256,
              window_bp if direct else len(q_sequence))
        full_digest = ''
        while True:
            entries, combined = assemble_parts(temporary, results, triggers, direct=direct)
            if not active:
                for tool in ('nucmer', 'delta_filter', 'show_coords'):
                    (temporary / f'{tool}.command.txt').write_text(f'skipped: no remaining gap or {target_kind} target is empty\n')
            if direct:
                (temporary / 'screen_windows.json').write_text(json.dumps({**header, 'full_query_sha256': full_digest, 'coords_sha256': combined,
                    'partitions': entries}, indent=2) + '\n')
            validated_rows = decode(temporary)
            needed = set()
            if direct and resolve_fences:
                token = resolver_execution.set(execution)
                try:
                    needed = resolve_fences(chromosome, validated_rows)
                finally:
                    resolver_execution.reset(token)
            if not needed:
                break
            if not needed.keys() <= results.keys() - triggers.keys():
                fail('invalid repeated or unknown source-fence escalation')
            for i, candidates in needed.items():
                lines = {n for c in candidates for n in c['provisional_lines']}
                triggers[i] = {'key': results[i].directory.name, 'coords_sha256': entries[i-1]['coords_sha256'],
                               'candidates': candidates, 'window_rows': [
                                   {'line_in_raw_part': row['line_number'] - entries[i-1]['line_start'] + 1,
                                    'provisional_line': row['line_number'], 'raw_line': row['raw_line']}
                                   for row in validated_rows if row['partition'] == i and row['line_number'] in lines]}

            if not full_digest:
                full_digest = write_fasta_and_sha256(temporary / 'full_query.fa', [(chromosome, q_sequence)])
                output_names.append('full_query.fa')
            del validated_rows
            batch(needed, 'full', full_digest, len(q_sequence))
        if direct:
            stats = []
            for entry in entries:
                result = results[entry['partition']]
                screen = entry['kind'] == 'gap_windows'
                namespace = 'raw_mummer_screen' if screen else 'raw_mummer'
                primary = workspace_join(server_dir, f'grt/cache/step12/{namespace}/v1', entry['input_key'])
                slot = raw_locations(primary, execution, screen).index(result.directory)
                stats.append({**{k: v for k,v in entry.items() if k != 'trigger_evidence'},
                    'evidence_origin': ('screen' if screen else 'full') + ('_raw_hit' if result.cache_hit else '_native'),
                    'cache_hit': str(result.cache_hit).lower(), 'elapsed_seconds': f'{result.elapsed:.3f}',
                    'source_root': 'primary' if slot == 0 else f'extra_{slot}',
                    'coords_bytes': (result.directory / 'result.coords').stat().st_size,
                    'publication_race': '' if result.publication_race is None else str(result.publication_race).lower()})
            write_tsv(temporary / 'screen_partitions.tsv', ['partition', 'kind', 'input_key', 'alignment_count',
                'coords_sha256', 'line_start', 'line_end', 'byte_start0', 'byte_end0', 'escalation_reason', 'trigger_key', 'evidence_origin',
                'cache_hit', 'elapsed_seconds', 'source_root', 'coords_bytes', 'publication_race'], stats)
        checkpoint = {
            "workflow": WORKFLOW,
            "engine_version": ENGINE_VERSION,
            "engine_sha256": ENGINE_SHA256,
            "stage": stage,
            "chr": chromosome,
            "status": "success",
            "input_fingerprint": fingerprint,
            "fingerprint_payload": fingerprint_payload,
            "output_hashes": {name: sha256_file(temporary / name) for name in output_names},
        }
        (temporary / "cache.json").write_text(
            json.dumps(checkpoint, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="",
        )
        try:
            os.rename(temporary, cache_dir)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY) or not checkpoint_path.is_file():
                raise
            # A concurrent writer won. Never delete it under a live reader;
            # bind the caller to the winner, not our provisional logs/lines.
            del validated_rows
            winner = load_winner()
            _rmtree_best_effort(temporary)
            return winner
        if parsed_rows is not None:
            parsed_rows.extend(validated_rows)
        receipt(cache_dir)
        return cache_dir, False, chromosome_key
    except BaseException as error:
        if temporary.exists():
            failed_root = workspace_join(server_dir, "grt/failed")
            failed_root.mkdir(parents=True, exist_ok=True)
            failed_dir = failed_root / f"{stage}-mummer-{chromosome_key}-{os.getpid()}"
            if failed_dir.exists():
                shutil.rmtree(failed_dir)
            os.replace(temporary, failed_dir)
            if isinstance(error, SystemExit) and isinstance(error.code, str):
                relocated = error.code.replace(str(temporary), str(failed_dir))
                relocated = f"{relocated}; failed_artifacts={failed_dir}"
                error.code = relocated
                error.args = (relocated,)
            else:
                print(
                    f"ERROR: failed MUMmer artifacts preserved at {failed_dir}",
                    file=sys.stderr,
                    flush=True,
                )
        raise



def collect_mummer(
    server_dir: Path,
    temporary: Path,
    artifact_relpath: str,
    stage: str,
    q_source_sha256: str,
    chromosome_order: list[str],
    records: dict[str, str],
    q_rows: list[dict[str, object]],
    donor_set: dict[str, str],
    donor_members: list[dict[str, str]],
    tools: dict[str, dict[str, str]],
    threads: int,
    *,
    target_set: dict[str, str] | None = None,
    target_members: list[dict[str, str]] | None = None,
    target_kind: str = "ordinary_donor",
    loaded_target_records: dict[str, str] | None = None,
    mummer_scope: str = DEFAULT_MUMMER_SCOPE,
    execution_profile: str = DEFAULT_EXECUTION_PROFILE,
    resolve_fences=None, resolution_context=None, remaining_gaps=None, q0_cuts=None,
    donor_scope: DonorScope | None = None,
    minimap_tool: dict[str, str] | None = None,
) -> tuple[list[dict[str, object]], dict[str, dict[str, str]], list[dict[str, object]]]:
    started = time.monotonic()
    if execution_profile not in EXECUTION_PROFILES:
        fail(f"unsupported execution profile: {execution_profile}")
    optimized = execution_profile == "optimized"
    active_set = donor_set if target_set is None else target_set
    active_members = donor_members if target_members is None else target_members
    members_by_record = {row["fasta_record_name"]: row for row in active_members}
    donor_records = (loaded_target_records if loaded_target_records is not None else
                     indexed_targets(server_dir, active_set))
    if set(members_by_record) != set(donor_records):
        fail(f"{target_kind} FASTA records differ from its alignment target manifest")
    donor_lengths = {name: len(sequence) for name, sequence in donor_records.items()}
    target_partitions = partition_mummer_targets(
        donor_records, order_key=donor_scope.order_key if donor_scope is not None else None)
    input_started = time.monotonic()
    target_manifest = mummer_partition_manifest(target_partitions)
    execution = None
    input_seconds = time.monotonic() - input_started

    def align(chromosome: str):
        chromosome_rows = [row for row in q_rows if row["chr"] == chromosome]
        gaps = remaining_gaps.get(chromosome, ()) if remaining_gaps is not None else None
        deletions = q0_cuts.get(chromosome) if q0_cuts else None
        pool = donor_scope.pools.get(chromosome) if donor_scope is not None else None
        if pool is None:
            local_partitions, local_manifest, local_execution, scope_identity = (
                target_partitions, target_manifest, execution, None)
        else:
            # Schedule only global D0 partitions holding a SafeDonorPool(chr)
            # member, then keep only pool rows: results never depend on packing.
            selected = scoped_partitions(target_partitions, pool)
            local_partitions = [target_partitions[index - 1] for index in selected]
            local_manifest = mummer_partition_manifest(local_partitions)
            local_execution = ScopedMummerExecution(execution, selected) if execution is not None else None
            scope_identity = {**donor_scope.identity(), "chr_pool_digest": donor_scope.digest(chromosome),
                              "selected_global_partitions": selected}
        fence_resolver = resolve_fences
        if pool is not None and resolve_fences is not None:
            # Source-fence resolution sees the same chromosome pool.
            def fence_resolver(chrom, rows, _resolve=resolve_fences, _pool=pool):
                return _resolve(chrom, [row for row in rows if row["ref_record"] in _pool])
        should_align = bool(local_partitions) and (bool(gaps) if gaps is not None else has_n_run(records[chromosome]))
        chromosome_scope = mummer_scope
        parsed = [] if optimized else None
        receipt = {}
        cache_dir, cache_hit, chromosome_key = cached_mummer_chromosome(
            server_dir, stage, chromosome, q_source_sha256, records[chromosome],
            chromosome_rows, active_set, members_by_record, donor_lengths, tools,
            threads, should_align, target_kind, chromosome_scope, local_execution, parsed, receipt,
            partition_plan=(local_partitions, local_manifest),
            **({"gaps": gaps} if gaps is not None else {}),
            **({"q0_cuts": deletions} if deletions else {}),
            resolve_fences=fence_resolver, resolution_context=resolution_context,
            **({"scope_identity": scope_identity} if scope_identity is not None else {}),
            minimap_tool=minimap_tool,
        )
        print(f"LGZ {stage} MUMmer {chromosome}: {'cache hit' if cache_hit else 'computed'}")
        destination = temporary / "mummer" / "by_chr" / chromosome_key
        destination.parent.mkdir(parents=True, exist_ok=True)
        copy_started = time.monotonic()
        shutil.copytree(cache_dir, destination)
        copy_seconds = time.monotonic() - copy_started
        parse_started = time.monotonic()
        mapped = receipt['effective_scope'] == 'gap-screen'
        if parsed is not None:
            chromosome_alignments = parsed
        elif mapped:
            queries, windows = mummer_screen_windows(chromosome, stage, records[chromosome], gaps)
            h = projection_header(stage, chromosome, q_source_sha256, records[chromosome], windows,
                                  wrapped_fasta_sha256(queries if should_align else []), deletions)
            del queries
            chromosome_alignments = parse_projected_wrapper(destination, h, local_partitions if should_align else [],
                                                            members_by_record, donor_lengths, records[chromosome], tools,
                                                            minimap_tool=minimap_tool)
        else:
            chromosome_alignments = parse_mummer_coords(destination / 'result.coords', stage, chromosome,
                                                       len(records[chromosome]), members_by_record, donor_lengths)
        if pool is not None:
            chromosome_alignments = [row for row in chromosome_alignments if row["ref_record"] in pool]
        print(f"LGZ {stage} {chromosome} artifact metrics: copy_seconds={copy_seconds:.3f} "
              f"post_copy_parse_seconds={time.monotonic() - parse_started:.3f} "
              f"parse_reused={parsed is not None}", flush=True)
        identity = {
            "query_relpath": f"{artifact_relpath}/mummer/by_chr/{chromosome_key}/query.fa",
            "query_sha256": sha256_file(destination / "query.fa"),
            "coords_relpath": f"{artifact_relpath}/mummer/by_chr/{chromosome_key}/result.coords",
            "coords_sha256": sha256_file(destination / "result.coords"),
        }
        if mapped:
            path = destination / 'screen_windows.json'
            manifest = json.loads(path.read_text())
            identity['projection'] = (sha256_file(path), manifest['partitions'], manifest['full_query_sha256'])
            identity['partition_aligners'] = {
                entry['partition']: (
                    'nucmer'
                    if entry['kind'] != 'gap_windows'
                    else screen_aligner_for_partition(
                        sum(len(seq) for _name, seq in local_partitions[entry['partition'] - 1]),
                        minimap_tool,
                    )
                )
                for entry in manifest['partitions']
            }
        return chromosome_alignments, identity, {
            "chr": chromosome, "chromosome_key": chromosome_key,
            "cache_key": cache_dir.name, **{k:v for k,v in identity.items() if k not in ("projection", "partition_aligners")},
            **(receipt if mummer_scope == "gap-screen" else {}),
        }

    collected = {}
    if optimized and target_partitions and chromosome_order:
        inputs = prepare_mummer_inputs(
            server_dir, target_partitions,
            members_by_record if target_kind == "ordinary_donor" else None,
        )
        input_seconds = time.monotonic() - input_started
        sizes = [sum(len(seq) for _name, seq in part) for part in target_partitions]
        query_size = max(len(records[chromosome]) for chromosome in chromosome_order)
        sample = mummer_memory_sample()
        room, source = sample.effective()
        cpu = len(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else (os.cpu_count() or 1)
        capacity = min(cpu, execution_threads(threads), len(sizes) * len(chromosome_order))
        workers = capacity
        print(f"LGZ {stage} execution: profile=optimized shared_workers={workers} "
              f"chromosomes={len(chromosome_order)} order=largest-target-first", flush=True)
        cancel_event = Event()
        # Separate coordinators never execute nucmer. Only this shared pool does;
        # screen and full-query jobs together cannot exceed the global budget.
        with ThreadPoolExecutor(max_workers=capacity) as pool, ExitStack() as stack:
            gate = configured_gate(pool, capacity, sizes, sample, cancel_event, stack)
            execution = MummerExecution(donor_records, target_partitions, target_manifest,
                                        inputs, pool, workers, cancel_event, gate=gate)
            if stage == 'step1' and mummer_scope == 'full' and len(target_partitions) > 1:
                reserve = max(512 * 1024**2, 32 * max(sizes) + 4 * query_size)
                collect_full_chromosomes(chromosome_order, align, execution,
                                         capacity, reserve, collected)
            else:
                coordinator_cap = min(capacity, max(1, (room or 0) * 7 // (10 * max(512 << 20, 4 * query_size))))
                if mummer_scope == "gap-screen":
                    coordinator_cap = min(4, coordinator_cap)
                with ThreadPoolExecutor(max_workers=min(len(chromosome_order), coordinator_cap)) as coordinators:
                    remaining = iter(chromosome_order)
                    futures = {}
                    def fill():
                        while len(futures) < coordinator_cap:
                            chromosome = next(remaining, None)
                            if chromosome is None:
                                break
                            futures[coordinators.submit(align, chromosome)] = chromosome
                    try:
                        fill()
                        while futures:
                            done, _ = wait(futures, return_when=FIRST_COMPLETED)
                            for future in done:
                                collected[futures.pop(future)] = future.result()
                            fill()
                    except BaseException:
                        cancel_event.set()
                        for future in futures:
                            future.cancel()
                        raise
    else:
        for chromosome in chromosome_order:
            collected[chromosome] = align(chromosome)
    alignments: list[dict[str, object]] = []
    identities: dict[str, dict[str, str]] = {}
    tasks: list[dict[str, object]] = []
    # Publication order is independent of scheduling and completion order.
    for chromosome in chromosome_order:
        chromosome_alignments, identity, task = collected[chromosome]
        alignments.extend(chromosome_alignments)
        identities[chromosome] = identity
        tasks.append(task)
    print(f"LGZ {stage} execution metrics: profile={execution_profile} "
          f"input_seconds={input_seconds:.3f} collection_seconds={time.monotonic() - started:.3f}", flush=True)
    write_tsv(
        temporary / "mummer" / "chromosome_tasks.tsv",
        [
            "chr",
            "chromosome_key",
            "cache_key",
            "query_relpath",
            "query_sha256",
            "coords_relpath",
            "coords_sha256",
            *(SCOPE_FIELDS if mummer_scope == "gap-screen" else []),
        ],
        tasks,
    )
    write_tsv(
        temporary / "mummer" / "alignments.tsv",
        MUMMER_ALIGNMENT_FIELDS,
        (
            {
                **{field: row.get(field, "") for field in MUMMER_ALIGNMENT_FIELDS},
                "identity": f"{float(row['identity']):.9f}",
            }
            for row in alignments
        ),
    )
    return alignments, identities, tasks


def mummer_evidence(identity, candidate):
    if 'projection' not in identity:
        return identity, {}
    map_hash, entries, full_digest = identity['projection']
    lines = [int(candidate[k]) for k in ('left_line', 'right_line') if candidate.get(k)]
    entry = next((e for e in entries if lines and e['line_start'] <= min(lines) <= max(lines) <= e['line_end']), None)
    if entry is None:
        fail('MUMmer candidate witnesses do not belong to one authoritative partition')
    base = identity['query_relpath'].rsplit('/', 1)[0]
    binding = {'map_relpath': base+'/screen_windows.json', 'map_sha256': map_hash,
               'partition': entry['partition'], 'raw_query_kind': entry['kind'], 'lines': lines,
               'query_relpath': identity['query_relpath'], 'query_sha256': identity['query_sha256']}
    if entry['kind'] == 'full':
        binding.update(query_relpath=base+'/full_query.fa', query_sha256=full_digest)
    return {**identity, 'query_relpath': binding['query_relpath'], 'query_sha256': binding['query_sha256']}, {
        'mummer_window_projection': binding}


# Compatibility aliases for existing Python consumers.
grt_mummer_parameters = lgz_mummer_parameters
