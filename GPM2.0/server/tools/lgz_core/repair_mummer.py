"""Shared MUMmer partitioning, numerical caches and bounded task execution."""

from __future__ import annotations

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
from . import raw_cache, job_headroom, mummer_rss, mummer_attempt, mummer_controller
from contextlib import ExitStack, contextmanager
from .mummer import active_group_observer
from threading import Condition, Timer
from queue import Queue
from concurrent.futures import FIRST_COMPLETED, Future, wait
from functools import partial


MUMMER_LOG_NAMES = [
    f"{tool}.{suffix}"
    for tool in ("nucmer", "delta_filter", "show_coords")
    for suffix in ("command.txt", "stdout.log", "stderr.log")
]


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
) -> list[list[tuple[str, str]]]:
    """Mirror upstream LGZ's target partitions before alignment filtering.

    Upstream aligns every >=1 Mb record independently and packs smaller
    records into <=10 Mb chunks.  It then retains every alignment of at least
    10 kb; notably, its effective command does not apply reference-best
    filtering.  Both the partition boundary and the retained repeat hits are
    therefore part of the observed repair semantics.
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
        key=lambda row: -len(row[1]),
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



@dataclass(frozen=True)
class PreparedMummerInput:
    path: Path
    sha256: str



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

    def submit_part(self, index, query_bp, fn, *args, kind=None, query_digest=None, tools=None):
        if self.gate is None:
            return self.submit(fn, *args)
        size = self.gate.sizes[index - 1]
        if isinstance(self.gate, mummer_controller.Controller):
            recipe = {"tools": {n: command_identity(v) for n,v in tools.items()},
                      "parameters": lgz_mummer_parameters(1)}
            screen = kind == "screen"
            _, _, key, directory, _ = raw_mummer_cache_identity(
                args[0], [], query_digest, tools, self.inputs[index], screen=screen)
            probe = ()
            if self.gate.mode == 'adaptive':
                paths = tuple(location / "result.coords" for location in raw_locations(directory, self, screen))
                probe = (kind, key, paths)
            return self.gate.submit_task(size, query_bp, fn, args, key,
                                         (kind, json_hash(recipe), query_digest, size.bit_length()), probe=probe)
        return self.gate.submit(size, query_bp, fn, args)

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



def mummer_partition_manifest(partitions: list[list[tuple[str, str]]]) -> list[dict[str, object]]:
    return [
        {"partition": index, "records": [
            {"name": name, "length": len(sequence),
             "sha256": sha256_bytes(sequence.encode("ascii"))}
            for name, sequence in partition]}
        for index, partition in enumerate(partitions, start=1)
    ]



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
        payload = fasta_bytes(partition)
        digest = sha256_bytes(payload)
        path = parent / f"{digest}.fa"
        if not path.is_file() or sha256_file(path) != digest:
            descriptor, name = tempfile.mkstemp(prefix=f".{digest}.", dir=parent)
            temporary = Path(name)
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(payload)
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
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
        inputs[index] = PreparedMummerInput(path, digest)
    return inputs



def mummer_screen_windows(
    chromosome: str,
    stage: str,
    sequence: str,
) -> tuple[list[tuple[str, str]], dict[str, dict[str, int]]]:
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
    """Parse window-query coords and project them into whole-Q1 coordinates."""
    rows: list[dict[str, object]] = []
    with path.open(encoding="utf-8") as handle:
        for line_number, raw in enumerate(handle, start=1):
            line = raw.rstrip("\n")
            stripped = line.strip()
            if (
                not stripped
                or stripped.startswith("/")
                or stripped.startswith("NUCMER")
                or stripped.startswith("[")
                or stripped.startswith("=")
            ):
                continue
            fields = [value for value in stripped.split() if value != "|"]
            if len(fields) < 11:
                fail(f"invalid MUMmer screen coords row at {path}:{line_number}")
            try:
                ref_start, ref_end, query_start, query_end = map(int, fields[:4])
                ref_aligned, query_aligned = map(int, fields[4:6])
                identity = float(fields[6])
                ref_length, query_length = map(int, fields[7:9])
            except ValueError:
                fail(f"non-numeric MUMmer screen coords row at {path}:{line_number}")
            ref_record, query_record = fields[-2:]
            if ref_record not in members_by_record:
                fail(f"MUMmer screen references unknown D0 member at {path}:{line_number}")
            if query_record not in windows:
                fail(f"MUMmer screen references unknown query window at {path}:{line_number}")
            window = windows[query_record]
            expected_query_length = int(window["end"]) - int(window["start"]) + 1
            if ref_length != donor_lengths[ref_record] or query_length != expected_query_length:
                fail(f"MUMmer screen length columns disagree with FASTA at {path}:{line_number}")
            if not (
                1 <= min(ref_start, ref_end) <= max(ref_start, ref_end) <= ref_length
                and 1 <= min(query_start, query_end) <= max(query_start, query_end) <= query_length
                and ref_aligned >= 1
                and query_aligned >= 1
                and 0 <= identity <= 100
            ):
                fail(f"MUMmer screen has invalid coordinates at {path}:{line_number}")
            offset = int(window["start"]) - 1
            query_start += offset
            query_end += offset
            rows.append(
                {
                    "line_number": line_number,
                    "ref_record": ref_record,
                    "ref_start": ref_start,
                    "ref_end": ref_end,
                    "ref_min": min(ref_start, ref_end),
                    "ref_max": max(ref_start, ref_end),
                    "query_start": query_start,
                    "query_end": query_end,
                    "query_min": min(query_start, query_end),
                    "query_max": max(query_start, query_end),
                    "identity": identity / 100.0,
                    "ref_aligned": ref_aligned,
                    "query_aligned": query_aligned,
                    "raw_line": line,
                }
            )
    return rows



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
    return job_headroom.sample(*cgroup_envelopes())


def mummer_available_memory() -> tuple[int | None, str]:
    """Live additional bytes available to this job, never node RAM alone."""
    return mummer_memory_sample().effective()


def _gib(value):
    return 'unknown' if value is None else f'{value / 2**30:.2f}'


def _job_reserve(room):
    return min(32 << 30, room * 30 // 100, max(8 << 30, room * 15 // 100))


@dataclass
class WorkerCharge:
    size: int
    base: int
    group: int | None = None
    rss: int = 0
    peak: int = 0
    pilot_reserve: int = 0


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
        self.tail_completions = {}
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
            print(f"LGZ MUMmer giant-pool admission: all worker estimates >= {self.surge_factor}x base "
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
        factor = max(self.class_scale.get(band, 1024), self.surge_factor * 1024)
        if not self.calibrated:
            factor = max(factor, self.wave_scale)
        return max(charge.pilot_reserve, self._pilot_reserve(charge), charge.peak,
                   (charge.base * factor + 1023) // 1024)

    def _pilot_reserve(self, charge):
        # An unseen rare long target can grow long after cheap workers finish.
        # Price only actual candidates, not an idle blanket reserve. Once
        # admitted, siblings finishing cheaply cannot refund its pilot credit.
        if (self.job_limit and charge.size >= self.tail and
                self.tail_completions.get(charge.size.bit_length(), 0) < self.TAIL_PILOT_COMPLETIONS):
            return self.job_limit // 3
        return 0

    def _learn(self, size, base, peak):
        band = size.bit_length()
        factor = (1024 * peak + base - 1) // base
        self.class_scale[band] = max(self.class_scale.get(band, 1024), factor)
        self.observed_scale = max(self.observed_scale, factor)

    def observe(self, size, query, peak):
        if peak:
            with self.lock:
                self._learn(size, self.base(size, query), peak)
                if size >= self.tail:
                    band = size.bit_length()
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
                self._learn(charge.size, charge.base, peak)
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

    def submit(self, size, query, fn, args):
        self._refresh_live()
        future = Future()
        with self.lock:
            if self.failure is None:
                self.pending.append((WorkerCharge(size, self.base(size, query)), future, fn, args))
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
        width = self._wave_width(now)
        reserved = sum(self._estimate(c) for c in self.running.values())
        residual = sum(max(0, self._estimate(c) - c.rss) for c in self.running.values())
        tail_count = sum(c.size >= self.tail for c in self.running.values())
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
                # Ordinary partitions may already have opened every global slot.
                # Above two tails, require measured peers in this band AND a
                # fresh warmup sample since the last tail admission. No saved
                # permits accumulate while the tail queue is empty or braked.
                if charge.size >= self.tail and tail_count >= 2:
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
            charge.pilot_reserve = self._pilot_reserve(charge)
            self.running[future] = charge
            self.started_at[future] = now
            reserved += est
            residual += est
            if charge.size >= self.tail:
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
    if fast is None and sample.own_source == 'scheduler_unavailable' and job_headroom.resources._donau_job_id(Path('/proc')):
        # One bounded cold-start retry, never poll djob per partition.
        time.sleep(1)
        grant = job_headroom.scheduler_headroom(include_limit=True)
        fast = mummer_controller.bounded_read(lambda: job_headroom.fast_job_sample(grant))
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
        return (
            isinstance(hashes, dict)
            and checkpoint.get("status") == "success"
            and checkpoint.get("input_fingerprint") == fingerprint
            and set(hashes) == set(names)
            and all((directory / name).is_file() and sha256_file(directory / name) == expected
                    for name, expected in hashes.items())
        )
    except (OSError, TypeError, ValueError):
        return False



def raw_mummer_cache_identity(
    server_dir: Path,
    partition: list[tuple[str, str]],
    query_sha256: str,
    tools: dict[str, dict[str, str]],
    prepared_input: PreparedMummerInput | None = None,
    *, screen=False,
) -> tuple[bytes | None, dict[str, object], str, Path, list[str]]:
    """Numerical identity; a screen version never aliases a full-query key."""
    target_payload = None if prepared_input is not None else fasta_bytes(partition)
    target_sha256 = prepared_input.sha256 if prepared_input is not None else sha256_bytes(target_payload)
    payload = {
        "raw_alignment_version": 1,
        "query_sha256": query_sha256,
        "target_sha256": target_sha256,
        "tools": {name: command_identity(value) for name, value in tools.items()},
        "parameters": lgz_mummer_parameters(1),
    }
    if screen:
        payload["screen_version"] = 1
    namespace = "raw_mummer_screen" if screen else "raw_mummer"
    fingerprint = json_hash(payload)
    cache_dir = workspace_join(server_dir, f"grt/cache/step12/{namespace}/v1", fingerprint)
    return target_payload, payload, fingerprint, cache_dir, ["result.coords", *MUMMER_LOG_NAMES]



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
    query_sha256 = sha256_bytes(fasta_bytes([(chromosome, q_sequence)]))
    for index, partition in enumerate(target_partitions, start=1):
        _target, _payload, fingerprint, cache_dir, names = raw_mummer_cache_identity(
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


def cached_mummer_partition(
    server_dir: Path, temporary: Path, stage: str, chromosome: str,
    index: int, total: int, partition: list[tuple[str, str]],
    query_sha256: str, query_length: int, target_kind: str,
    members_by_record: dict[str, dict[str, str]], donor_lengths: dict[str, int],
    tools: dict[str, dict[str, str]], cancel_event: Event,
    prepared_input: PreparedMummerInput | None = None,
    execution: MummerExecution | None = None,
    *, require_hit=False,
) -> tuple[Path, bool, float]:
    """Cache numerical alignments independently of repair stage/provenance."""
    started = time.monotonic()
    label = f"part-{index:04d}"
    target_payload, payload, fingerprint, cache_dir, names = raw_mummer_cache_identity(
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
        if require_hit:
            fail(f"pinned full raw entry unavailable: {fingerprint}")
        work = mummer_attempt.scratch(temporary, label)
        target_path = prepared_input.path if prepared_input is not None else work / "target.fa"
        if prepared_input is None:
            target_path.write_bytes(target_payload)
        del target_payload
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
                        "-p", str(work / "result"), str(target_path), str(temporary / "query.fa")], None),
            ("delta_filter", [tools["delta-filter"]["resolved"], "-l",
                              str(payload["parameters"]["delta_filter"]["min_alignment"]), str(delta)], filtered),
            ("show_coords", [tools["show-coords"]["resolved"], "-r", "-l", str(filtered)], coords),
        ]
        print(f"LGZ {stage} MUMmer {chromosome} {index}/{total}: START", flush=True)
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
            execution.gate.observe(execution.gate.sizes[index - 1], query_length, max((v or 0 for v in peaks.values()), default=0))
        # Publish only a fully validated partition. A failed neighbour never
        # removes this checkpoint; partial work remains in the stage diagnostics.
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
) -> tuple[Path, bool, float, list[dict[str, object]], bool]:
    """Cache a local-window screen used only to select exact full-Q1 reruns."""
    started = time.monotonic()
    label = f"part-{index:04d}"
    target_payload, payload, fingerprint, primary, names = raw_mummer_cache_identity(
        server_dir, partition, query_sha256, tools, prepared_input, screen=True)
    locations = raw_locations(primary, execution, True)
    cache_dir = locations[0]
    members_by_record = partition_members(partition, index, execution, members_by_record)
    def parse(path):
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
        work = mummer_attempt.scratch(temporary, label)
        target_path = prepared_input.path if prepared_input is not None else work / "target.fa"
        if prepared_input is None:
            target_path.write_bytes(target_payload)
        del target_payload
        delta = work / "result.delta"
        filtered = work / "filtered.delta"
        coords = work / "result.coords"
        parameters = payload["parameters"]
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
        print(f"LGZ {stage} screen {chromosome} {index}/{total}: START", flush=True)
        peaks = {}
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
        rows = parse_mummer_screen_coords(coords, windows, members_by_record, donor_lengths)
        if execution and execution.gate:
            query_bp = sum(w['end'] - w['start'] + 1 for w in windows.values())
            execution.gate.observe(execution.gate.sizes[index - 1], query_bp, max((v or 0 for v in peaks.values()), default=0))
        elapsed = time.monotonic() - started
        checkpoint = {
            "status": "success",
            "input_fingerprint": fingerprint,
            "fingerprint_payload": payload,
            "elapsed_seconds": elapsed,
            "peak_rss_bytes": peaks,
            "output_hashes": {name: sha256_file(work / name) for name in names},
        }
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
                rows.clear()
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



SCREEN_FIELDS = ["partition", "selected", "alignment_count", "cache_hit", "elapsed_seconds",
                 "evidence_origin", "input_key", "query_kind", "publication_race", "coords_bytes", "source_root"]


def pin_source_plan(server, identity, choices, make):
    """Only the first writer chooses sources; subsequent raw hits cannot change science."""
    root = workspace_join(server, "grt/cache/step12/step1_screen_plans/v1")
    path = root / json_hash(identity)
    if not entry_exists(path):
        plan = make()
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=root) as tmp:
            tmp.write(canonical_json({"entries": plan, "digest": json_hash(plan)}).encode())
            tmp.flush()
            os.fsync(tmp.fileno())
            try:
                os.link(tmp.name, path)
            except FileExistsError:
                pass
            else:
                fd = os.open(root, os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
    if path.is_symlink() or not path.is_file():
        fail("invalid Step1 source plan")
    seal = json.loads(path.read_bytes())
    plan = seal["entries"]
    if (json_hash(plan) != seal["digest"] or len(plan) != len(choices) or
            any(entry not in options for entry, options in zip(plan, choices))):
        fail("invalid Step1 source plan identity")
    return plan


def screen_mummer_partitions(
    server_dir: Path,
    temporary: Path,
    stage: str,
    chromosome: str,
    q_sequence: str,
    target_partitions: list[list[tuple[str, str]]],
    members_by_record: dict[str, dict[str, str]],
    donor_lengths: dict[str, int],
    tools: dict[str, dict[str, str]],
    threads: int,
    execution: MummerExecution | None = None,
    source_plan=None,
) -> tuple[set[int], list[dict[str, object]], list[tuple[str, str]]]:
    """Select partitions, then let the caller rerun them against the full Q."""
    query_records, windows = mummer_screen_windows(chromosome, stage, q_sequence)
    if not query_records:
        return set(), [], []
    query_payload = fasta_bytes(query_records)
    screen_root = temporary / "screen"
    screen_root.mkdir()
    (screen_root / "query.fa").write_bytes(query_payload)
    q_version = "q0" if stage == "step1" else "q1"
    gaps = gap_objects(chromosome, q_version, q_sequence)
    workers = execution.admitted_workers if execution is not None else mummer_partition_workers(
        threads,
        [sum(len(sequence) for _name, sequence in part) for part in target_partitions],
        sum(len(sequence) for _name, sequence in query_records),
    )
    print(
        f"LGZ {stage} screen {chromosome}: {len(target_partitions)} partitions, "
        f"windows={len(query_records)}, workers={workers}",
        flush=True,
    )
    cancel_event = execution.cancel_event if execution is not None else Event()
    results = {}
    pool = execution.pool if execution is not None else ThreadPoolExecutor(max_workers=workers)
    indices = execution.indices() if execution is not None else range(1, len(target_partitions) + 1)
    futures = {}
    query_bp = sum(len(seq) for _, seq in query_records)
    query_digest = sha256_bytes(query_payload)
    full_digest = sha256_bytes(fasta_bytes([(chromosome, q_sequence)])) if source_plan else None

    def classify(server, index, full):
        prepared = execution.inputs[index] if execution else None
        partition = target_partitions[index-1]
        race = False
        if full:
            started = time.monotonic()
            _, payload, key, primary, names = raw_mummer_cache_identity(server, partition, full_digest, tools, prepared)
            hit = find_raw_entry(raw_locations(primary, execution), payload, names)
            if hit is None:
                fail(f"pinned full raw entry unavailable: {key}")
            rows = parse_mummer_coords(hit / "result.coords", stage, chromosome, len(q_sequence),
                                       partition_members(partition, index, execution, members_by_record), donor_lengths)
            selected = step1_screen_partition_relevant(gaps, rows)
            directory = hit
            reused, elapsed, origin, kind = True, time.monotonic()-started, "full_raw_hit", "full_q0"
        else:
            result = cached_mummer_screen_partition(server, screen_root, stage, chromosome, index,
                    len(target_partitions), partition, query_digest, windows, members_by_record,
                    donor_lengths, tools, cancel_event, prepared, execution)
            directory, reused, elapsed, rows, race = result
            key, kind = directory.name, "gap_windows"
            origin = "screen_raw_hit" if reused else "screen_native"
            # Every retained projected span intersects its own padded window, including
            # a fragment ending in the guard. The full rerun alone supplies decision rows.
            selected = bool(rows) if stage == "step1" else step2_screen_partition_relevant(gaps, rows)
        namespace = "raw_mummer" if full else "raw_mummer_screen"
        primary = workspace_join(server, f"grt/cache/step12/{namespace}/v1", key)
        slot = raw_locations(primary, execution, not full).index(directory)
        return {"coords_bytes": str((directory / "result.coords").stat().st_size),
                "source_root": "primary" if slot == 0 else f"extra_{slot}",
                "partition": str(index), "selected": str(selected).lower(), "alignment_count": str(len(rows)),
                "cache_hit": str(reused).lower(), "elapsed_seconds": f"{elapsed:.3f}", "evidence_origin": origin,
                "input_key": key, "query_kind": kind, "publication_race": str(race).lower()}

    try:
        for index in indices:
            full = source_plan and source_plan[index-1][0] == "full_q0"
            submit = partial(execution.submit_part, index, len(q_sequence) if full else query_bp,
                             kind="full" if full else "screen", query_digest=full_digest if full else query_digest,
                             tools=tools) if execution else pool.submit
            futures[submit(classify, server_dir, index, full)] = index
        for future in as_completed(futures):
            results[futures[future]] = future.result()
    except BaseException:
        cancel_event.set()
        for future in futures:
            future.cancel()
        if execution and isinstance(execution.gate, mummer_controller.Controller):
            for future in futures:
                if not future.cancelled(): future.exception()
        raise
    finally:
        if execution is None:
            pool.shutdown(wait=True, cancel_futures=True)
    rows = [results[index] for index in sorted(results)]
    selected = {i for i, r in results.items() if r["selected"] == "true"}
    print(
        f"LGZ {stage} screen {chromosome}: selected={len(selected)}/{len(target_partitions)}",
        flush=True,
    )
    _rmtree_best_effort(screen_root)
    return selected, rows, query_records



def screen_step2_mummer_partitions(
    server_dir: Path,
    temporary: Path,
    chromosome: str,
    q_sequence: str,
    target_partitions: list[list[tuple[str, str]]],
    members_by_record: dict[str, dict[str, str]],
    donor_lengths: dict[str, int],
    tools: dict[str, dict[str, str]],
    threads: int,
) -> tuple[set[int], list[dict[str, object]], list[tuple[str, str]]]:
    """Compatibility wrapper for the original Step2-only screen helper."""
    return screen_mummer_partitions(
        server_dir,
        temporary,
        "step2",
        chromosome,
        q_sequence,
        target_partitions,
        members_by_record,
        donor_lengths,
        tools,
        threads,
    )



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
    scope_receipt=None,
) -> tuple[Path, bool, str]:
    if mummer_scope not in MUMMER_SCOPES:
        fail(f"unsupported MUMmer scope: {mummer_scope}")
    if mummer_scope == "gap-screen" and stage not in {"step1", "step2"}:
        fail("gap-screen MUMmer scope is only supported for Step1/Step2")
    query_payload = fasta_bytes([(chromosome, q_sequence)])
    query_sha256 = sha256_bytes(query_payload)
    parameters = lgz_mummer_parameters(threads)
    target_records = execution.records if execution is not None else dict(
        read_fasta_allow_empty(workspace_join(server_dir, donor_set["fasta_relpath"]))
    )
    target_partitions = execution.partitions if execution is not None else partition_mummer_targets(target_records)
    partition_manifest = execution.manifest if execution is not None else mummer_partition_manifest(target_partitions)
    requested = mummer_scope
    reason = "requested" if should_align else "no_alignment_required"
    plan = None
    if stage == "step1" and mummer_scope == "gap-screen" and should_align and target_partitions:
        records, windows = mummer_screen_windows(chromosome, stage, q_sequence)
        if list(windows.values()) == [{"start": 1, "end": len(q_sequence)}]:
            mummer_scope, reason = "full", "windows_cover_chromosome"
        else:
            window_digest = sha256_bytes(fasta_bytes(records))
            choices, locations = [], []
            for i, partition in enumerate(target_partitions, 1):
                prepared = execution.inputs[i] if execution else None
                _, _, full_key, primary, _ = raw_mummer_cache_identity(server_dir, partition, query_sha256, tools, prepared)
                _, _, window_key, _, _ = raw_mummer_cache_identity(server_dir, partition, window_digest, tools, prepared, screen=True)
                choices.append([["full_q0", full_key], ["gap_windows", window_key]])
                locations.append(raw_locations(primary, execution))
            plan = pin_source_plan(server_dir, [ENGINE_SHA256, q_source_sha256, chromosome, donor_set, choices], choices,
                                   lambda: [options[0 if any(entry_exists(p) for p in paths) else 1]
                                            for options, paths in zip(choices, locations)])
            if all(kind == "full_q0" for kind, key in plan):
                if not complete_raw_mummer_cache(server_dir, chromosome, q_sequence, target_partitions, tools, execution):
                    fail("pinned full-query cache is incomplete")
                mummer_scope, reason = "full", "verified_full_cache"
            else:
                reason = "pinned_partition_sources"
                for (kind,key), paths in zip(plan, locations):
                    if kind == "full_q0" and not any(entry_exists(p) for p in paths):
                        fail(f"pinned full raw entry unavailable: {key}")
        del records, windows
    if scope_receipt is not None:
        scope_receipt.update(requested_scope=requested, effective_scope=mummer_scope, scope_reason=reason,
                             source_plan_sha256=json_hash(plan) if plan else "")
    fingerprint_payload = {
        "workflow": WORKFLOW,
        "engine_version": ENGINE_VERSION,
        "engine_sha256": ENGINE_SHA256,
        "stage": stage,
        "chr": chromosome,
        "q_source_sha256": q_source_sha256,
        "q_chromosome_sha256": sha256_bytes(q_sequence.encode("ascii")),
        "q_segments_sha256": json_hash(q_segment_rows),
        "query_artifact_sha256": query_sha256,
        "target_kind": target_kind,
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
        "screen_parameters": (
            {
                "search_range": (
                    PATCH_MAX_ANCHOR_DISTANCE
                    if stage == "step1"
                    else CORRECTION_SEARCH_RANGE
                ),
                "guard_bp": STEP1_SCREEN_GUARD_BP if stage == "step1" else MUMMER_MIN_ALIGNMENT,
                "selection": (
                    "step1_v2_padded_intersection_or_full_row_extrema_structural"
                    if stage == "step1"
                    else "crossing_or_any_window_affecting_anchor"
                ),
                "final_alignment": f"selected_partitions_against_full_{'q0' if stage == 'step1' else 'q1'}",
            }
            if mummer_scope == "gap-screen"
            else None
        ),
        "target_partitioning": {
            "large_record_min_bp": MUMMER_LARGE_TARGET_BP,
            "small_chunk_max_bp": MUMMER_SMALL_CHUNK_BP,
            "partitions": partition_manifest,
        },
        "should_align": should_align,
    }
    if plan and mummer_scope == "gap-screen":
        fingerprint_payload["screen_parameters"]["source_plan"] = plan
    fingerprint = json_hash(fingerprint_payload)
    chromosome_key = stable_id("chr", chromosome, 16)
    cache_parent = workspace_join(server_dir, f"grt/cache/step12/{stage}/mummer/{chromosome_key}")
    cache_dir = cache_parent / fingerprint
    checkpoint_path = cache_dir / "cache.json"
    output_names = [
        "query.fa",
        "result.coords",
        "target_partitions.json",
        "nucmer.command.txt",
        "nucmer.stdout.log",
        "nucmer.stderr.log",
        "delta_filter.command.txt",
        "delta_filter.stdout.log",
        "delta_filter.stderr.log",
        "show_coords.command.txt",
        "show_coords.stdout.log",
        "show_coords.stderr.log",
    ]
    if mummer_scope == "gap-screen":
        output_names.extend(["screen_query.fa", "screen_partitions.tsv"])
    if checkpoint_path.is_file():
        try:
            checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            hashes = checkpoint.get("output_hashes", {})
            if (
                checkpoint.get("status") == "success"
                and checkpoint.get("input_fingerprint") == fingerprint
                and set(hashes) == set(output_names)
                and all(
                    (cache_dir / name).is_file()
                    and sha256_file(cache_dir / name) == expected
                    for name, expected in hashes.items()
                )
            ):
                validated_rows = parse_mummer_coords(
                    cache_dir / "result.coords",
                    stage,
                    chromosome,
                    len(q_sequence),
                    members_by_record,
                    donor_lengths,
                )
                if parsed_rows is not None:
                    parsed_rows.extend(validated_rows)
                return cache_dir, True, chromosome_key
        except (OSError, TypeError, ValueError, json.JSONDecodeError, SystemExit):
            pass
    cache_parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{fingerprint}.", dir=cache_parent))
    try:
        (temporary / "query.fa").write_bytes(query_payload)
        del query_payload
        coords = temporary / "result.coords"
        if should_align:
            selected_partitions = set(range(1, len(target_partitions) + 1))
            if mummer_scope == "gap-screen":
                selected_partitions, screen_rows, screen_query_records = (
                    screen_mummer_partitions(
                        server_dir,
                        temporary,
                        stage,
                        chromosome,
                        q_sequence,
                        target_partitions,
                        members_by_record,
                        donor_lengths,
                        tools,
                        threads,
                        execution, plan,
                    )
                )
                (temporary / "screen_query.fa").write_bytes(
                    fasta_bytes(screen_query_records)
                )
                write_tsv(
                    temporary / "screen_partitions.tsv",
                    SCREEN_FIELDS,
                    screen_rows,
                )
            partition_manifest = [
                {**row, "selected": index in selected_partitions}
                for index, row in enumerate(partition_manifest, start=1)
            ]
            (temporary / "target_partitions.json").write_text(
                json.dumps(partition_manifest, ensure_ascii=False, indent=2, sort_keys=True)
                + "\n",
                encoding="utf-8",
                newline="",
            )
            aggregate: dict[str, list[bytes]] = {
                f"{tool_name}.{suffix}": []
                for tool_name in ("nucmer", "delta_filter", "show_coords")
                for suffix in ("command.txt", "stdout.log", "stderr.log")
            }
            workers = execution.admitted_workers if execution is not None else mummer_partition_workers(
                threads,
                [
                    sum(len(seq) for _name, seq in target_partitions[index - 1])
                    for index in sorted(selected_partitions)
                ],
                len(q_sequence),
            )
            print(f"LGZ {stage} MUMmer {chromosome}: {len(selected_partitions)}/"
                  f"{len(target_partitions)} partitions, "
                  f"workers={workers}, nucmer_threads=1, thread_budget={execution_threads(threads)}", flush=True)
            cancel_event = execution.cancel_event if execution is not None else Event()
            results: dict[int, tuple[Path, bool, float]] = {}
            pool = execution.pool if execution is not None else ThreadPoolExecutor(max_workers=workers)
            indices = execution.indices(selected_partitions) if execution is not None else sorted(selected_partitions)
            futures = {}
            try:
                futures = {
                    (partial(execution.submit_part, index, len(q_sequence), kind="full", query_digest=query_sha256, tools=tools) if execution else pool.submit)(
                        (partial(cached_mummer_partition, require_hit=True)
                         if plan and plan[index-1][0] == "full_q0" else cached_mummer_partition),
                        server_dir, temporary, stage, chromosome,
                        index, len(target_partitions), target_partitions[index - 1], query_sha256,
                        len(q_sequence), target_kind, members_by_record, donor_lengths,
                        tools, cancel_event,
                        execution.inputs[index] if execution is not None else None,
                        execution,
                    ): index
                    for index in indices
                }
                for future in as_completed(futures):
                    results[futures[future]] = future.result()
                    if (execution is not None and execution.partition_tail is not None
                            and len(futures) - len(results) == execution.admitted_workers - 1
                            and len(futures) >= execution.admitted_workers):
                        execution.partition_tail(chromosome)
            except BaseException:
                cancel_event.set()
                for future in futures:
                    future.cancel()
                if execution and isinstance(execution.gate, mummer_controller.Controller):
                    for future in futures:
                        if not future.cancelled(): future.exception()
                raise
            finally:
                if execution is None:
                    pool.shutdown(wait=True, cancel_futures=True)
            # Completion order must never change coordinate line numbers or
            # candidate tie breaking. Aggregate in the original partition order.
            with coords.open("wb") as handle:
                for index in sorted(selected_partitions):
                    part_dir, _hit, _elapsed = results[index]
                    with (part_dir / "result.coords").open("rb") as part_handle:
                        shutil.copyfileobj(part_handle, handle)
                    marker = f"# part-{index:04d}\n".encode("utf-8")
                    for name in aggregate:
                        aggregate[name].extend([marker, (part_dir / name).read_bytes()])
            for name, parts in aggregate.items():
                (temporary / name).write_bytes(b"".join(parts))
        else:
            (temporary / "target_partitions.json").write_text(
                json.dumps(partition_manifest, ensure_ascii=False, indent=2, sort_keys=True)
                + "\n",
                encoding="utf-8",
                newline="",
            )
            coords.write_bytes(b"")
            for prefix in ("nucmer", "delta_filter", "show_coords"):
                (temporary / f"{prefix}.command.txt").write_text(
                    f"skipped: no remaining gap or {target_kind} target is empty\n",
                    encoding="utf-8",
                    newline="",
                )
                (temporary / f"{prefix}.stdout.log").write_text("", encoding="utf-8")
                (temporary / f"{prefix}.stderr.log").write_text("", encoding="utf-8")
            if mummer_scope == "gap-screen":
                (temporary / "screen_query.fa").write_bytes(b"")
                write_tsv(
                    temporary / "screen_partitions.tsv",
                    SCREEN_FIELDS,
                    [],
                )
        validated_rows = parse_mummer_coords(
            coords,
            stage,
            chromosome,
            len(q_sequence),
            members_by_record,
            donor_lengths,
        )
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
        if cache_dir.exists():
            shutil.rmtree(cache_dir)
        os.replace(temporary, cache_dir)
        if parsed_rows is not None:
            parsed_rows.extend(validated_rows)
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
) -> tuple[list[dict[str, object]], dict[str, dict[str, str]], list[dict[str, object]]]:
    started = time.monotonic()
    if execution_profile not in EXECUTION_PROFILES:
        fail(f"unsupported execution profile: {execution_profile}")
    optimized = execution_profile == "optimized"
    active_set = donor_set if target_set is None else target_set
    active_members = donor_members if target_members is None else target_members
    members_by_record = {row["fasta_record_name"]: row for row in active_members}
    donor_records = (loaded_target_records if loaded_target_records is not None else
                     dict(read_fasta_allow_empty(workspace_join(server_dir, active_set["fasta_relpath"]))))
    if set(members_by_record) != set(donor_records):
        fail(f"{target_kind} FASTA records differ from its alignment target manifest")
    donor_lengths = {name: len(sequence) for name, sequence in donor_records.items()}
    target_partitions = partition_mummer_targets(donor_records)
    q0_records: dict[str, str] = {}
    if stage == "step2" and mummer_scope == "gap-screen":
        q0_records = dict(read_fasta(workspace_join(server_dir, "grt/q/q0.fa")))
    execution = None
    input_seconds = 0.0

    def align(chromosome: str):
        chromosome_rows = [row for row in q_rows if row["chr"] == chromosome]
        should_align = bool(donor_records) and bool(gap_objects(chromosome, stage, records[chromosome]))
        chromosome_scope = mummer_scope
        if should_align and chromosome_scope == "gap-screen" and q0_records.get(chromosome) == records[chromosome]:
            if complete_raw_mummer_cache(
                server_dir, chromosome, records[chromosome], target_partitions, tools, execution
            ):
                chromosome_scope = "full"
                print(f"LGZ step2 MUMmer {chromosome}: Q1 unchanged from Q0; "
                      "all full-query partition caches validated", flush=True)
            else:
                print(f"LGZ step2 MUMmer {chromosome}: Q1 unchanged from Q0 but "
                      "full-query cache is incomplete; using gap-screen", flush=True)
        parsed = [] if optimized else None
        receipt = {}
        cache_dir, cache_hit, chromosome_key = cached_mummer_chromosome(
            server_dir, stage, chromosome, q_source_sha256, records[chromosome],
            chromosome_rows, active_set, members_by_record, donor_lengths, tools,
            threads, should_align, target_kind, chromosome_scope, execution, parsed, receipt,
        )
        print(f"LGZ {stage} MUMmer {chromosome}: {'cache hit' if cache_hit else 'computed'}")
        destination = temporary / "mummer" / "by_chr" / chromosome_key
        destination.parent.mkdir(parents=True, exist_ok=True)
        copy_started = time.monotonic()
        shutil.copytree(cache_dir, destination)
        copy_seconds = time.monotonic() - copy_started
        parse_started = time.monotonic()
        chromosome_alignments = parsed if parsed is not None else parse_mummer_coords(
            destination / "result.coords", stage, chromosome,
            len(records[chromosome]), members_by_record, donor_lengths,
        )
        print(f"LGZ {stage} {chromosome} artifact metrics: copy_seconds={copy_seconds:.3f} "
              f"post_copy_parse_seconds={time.monotonic() - parse_started:.3f} "
              f"parse_reused={parsed is not None}", flush=True)
        identity = {
            "query_relpath": f"{artifact_relpath}/mummer/by_chr/{chromosome_key}/query.fa",
            "query_sha256": sha256_file(destination / "query.fa"),
            "coords_relpath": f"{artifact_relpath}/mummer/by_chr/{chromosome_key}/result.coords",
            "coords_sha256": sha256_file(destination / "result.coords"),
        }
        return chromosome_alignments, identity, {
            "chr": chromosome, "chromosome_key": chromosome_key,
            "cache_key": cache_dir.name, **identity,
            **(receipt if stage == "step1" and mummer_scope == "gap-screen" else {}),
        }

    collected = {}
    if optimized and target_partitions and chromosome_order:
        input_started = time.monotonic()
        inputs = prepare_mummer_inputs(
            server_dir, target_partitions,
            members_by_record if target_kind == "ordinary_donor" else None,
        )
        manifest = mummer_partition_manifest(target_partitions)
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
            execution = MummerExecution(donor_records, target_partitions, manifest,
                                        inputs, pool, workers, cancel_event, gate=gate)
            if stage == 'step1' and mummer_scope == 'full' and len(target_partitions) > 1:
                reserve = max(512 * 1024**2, 32 * max(sizes) + 4 * query_size)
                collect_full_chromosomes(chromosome_order, align, execution,
                                         capacity, reserve, collected)
            else:
                coordinator_cap = min(capacity, max(1, (room or 0) * 7 // (10 * max(512 << 20, 4 * query_size))))
                if mummer_scope == "gap-screen":
                    coordinator_cap = min(2, coordinator_cap)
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
            *(["requested_scope", "effective_scope", "scope_reason", "source_plan_sha256"]
              if stage == "step1" and mummer_scope == "gap-screen" else []),
        ],
        tasks,
    )
    write_tsv(
        temporary / "mummer" / "alignments.tsv",
        MUMMER_ALIGNMENT_FIELDS,
        [
            {
                **{field: row.get(field, "") for field in MUMMER_ALIGNMENT_FIELDS},
                "identity": f"{float(row['identity']):.9f}",
            }
            for row in alignments
        ],
    )
    return alignments, identities, tasks


# Compatibility aliases for existing Python consumers.
grt_mummer_parameters = lgz_mummer_parameters
