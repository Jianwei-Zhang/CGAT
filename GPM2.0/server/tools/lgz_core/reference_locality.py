"""Unified, hash-bound arm-level reference locality kernel.

One deterministic ``LocalityProfile`` per source contig ``(dataset, contig)`` is
derived from the dataset-to-reference PAF and the mapper receipt. Every
consumer reads the SAME profile through nested projections:

* ``mount_projection``  -- exactly ``q0_backbone_prepare.place_contig`` (an
  exclusive single primary locus with ``2 * best > length``, per certified arm);
* ``group_projection``  -- inclusive whole-contig chromosome membership written
  as the unchanged 9-column ``chr_assignments.tsv`` (policy v2). It always
  contains the mount, suppresses beaten-homoeolog/secondary-only bloat and never
  emits a dual-partition chimera;
* ``safe_donor_pool``   -- the conservative per-chromosome donor working set;
  ``Mount(chr) <= Group(chr) <= Pool(chr)`` by construction;
* ``authorize_donor_interval`` -- interval-local edit authority for
  ``donor_locus_policy_v2``.

Suspected junction windows ``[lo, hi)`` are SOFT fences: they are never written
into Q0 ``forbidden_edges`` and never used to cut source FASTA.
"""

from __future__ import annotations

import json
import re
import shlex
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

from .common import canonical_json
from .q0_backbone_prepare import MERGE_DIST, _trusted_hit, place_contig
from .q0_breakpoints import arms as certified_arms

SCHEMA = "reference_locality_v1"
KERNEL = "reference_locality_kernel_v1"
JUMP_FLOOR = 1_000_000
COMP_ID_MARGIN = 0.01
CO_MAPPING_OVERLAP = 0.50
MIN_PRIMARY_ARM_BP = 1_000
MIN_MINOR_ARM_BP = 50_000
UNPLACED_FRACTION = 0.10
PARTIAL_FRACTION = 0.50
EDGE_SLACK_BP = 20_000
MAX_TIE_CHROMOSOMES = 3
PPM = 1_000_000
DEFAULT_INDEX_BATCH = 8_000_000_000  # minimap2 >= 2.x default ``-I 8G``
PRESET_BEST_N = {"asm5": 50, "asm10": 50, "asm20": 50}
DEFAULT_BEST_N = 5

CLASSES = (
    "unique_single_arm",
    "split_arm_inter_chr",
    "split_arm_intra_chr",
    "co_mapping_homoeolog",
    "ref_absent_partial",
    "ref_absent_unplaced",
    "short_or_repeat_abstain",
    "unaligned",
)
NON_LOCALIZED = frozenset({"unaligned", "ref_absent_unplaced", "short_or_repeat_abstain"})
PARAMETERS = {
    "merge_dist": MERGE_DIST,
    "jump_floor": JUMP_FLOOR,
    "comp_id_margin_ppm": int(COMP_ID_MARGIN * PPM),
    "co_mapping_overlap_pct": int(CO_MAPPING_OVERLAP * 100),
    "min_primary_arm_bp": MIN_PRIMARY_ARM_BP,
    "min_minor_arm_bp": MIN_MINOR_ARM_BP,
    "unplaced_fraction_pct": int(UNPLACED_FRACTION * 100),
    "partial_fraction_pct": int(PARTIAL_FRACTION * 100),
    "edge_slack_bp": EDGE_SLACK_BP,
    "max_tie_chromosomes": MAX_TIE_CHROMOSOMES,
}


class LocalityError(ValueError):
    pass


# --------------------------------------------------------------------------
# Mapper receipt / index scope
# --------------------------------------------------------------------------

_SIZE = re.compile(r"(\d+)([kKmMgG]?)")
_INDEX_LOAD = re.compile(r"loaded/built the index for ([0-9]+) target sequence")


def _size(value):
    m = _SIZE.fullmatch(str(value))
    if not m:
        return None
    return int(m[1]) * {"": 1, "k": 1000, "m": 1000_000, "g": 1000_000_000}[m[2].lower()]


def _size_parts(reference_bases, index_batch=DEFAULT_INDEX_BATCH):
    if not reference_bases or not index_batch or reference_bases < index_batch:
        return 1
    return max(2, reference_bases // index_batch + 1)


def _stderr_index_loads(run_dir, max_depth=6):
    loads = 0
    stack = [(Path(run_dir), 0)]
    while stack:
        cur, depth = stack.pop()
        try:
            entries = sorted(cur.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_file() and entry.name == "native.stderr":
                try:
                    loads = max(loads, len(_INDEX_LOAD.findall(entry.read_text(errors="replace"))))
                except OSError:
                    continue
            elif entry.is_dir() and depth < max_depth:
                stack.append((entry, depth + 1))
    return loads


def _scope(kind, preset, best_n, parts, batch, reason="", *, multipart=None):
    # Fail closed unless single-part whole-reference scope is positively verified.
    if multipart is None:
        multipart = parts > 1 or bool(reason)
    limit = 0 if (multipart or not best_n) else best_n
    return dict(kind=kind, preset=preset, best_n=best_n, index_part_count=parts,
                query_batch=batch, multipart=multipart, secondary_limit=limit, reason=reason)


def _direct_scope(args, reference_bases, ref_ok):
    """Parse one direct ``minimap2 -c`` invocation (legacy prepare)."""
    flags, positional = args[1:], []
    preset, best_n, index_batch, batch = None, None, DEFAULT_INDEX_BATCH, None
    floor = _size_parts(reference_bases)
    while flags:
        flag = flags.pop(0)
        if flag in (">", "2>", "|"):
            break
        if flag in ("-N", "-x", "-f", "-o", "-t", "-I", "-K") and flags:
            value = flags.pop(0)
            if flag == "-N":
                if not value.isdecimal():
                    return _scope("direct_minimap2", preset, 0, floor, batch, "invalid_best_n")
                best_n = int(value)
            elif flag == "-x":
                preset = value
            elif flag == "-I":
                index_batch = _size(value)
                if index_batch is None:
                    return _scope("direct_minimap2", preset, 0, floor, batch, "invalid_index_batch")
            elif flag == "-K":
                # Query minibatch size; it never splits the target index.
                batch = value
        elif flag in ("-c", "--secondary=yes"):
            pass
        elif flag in ("--secondary=no", "-P", "-X"):
            return _scope("direct_minimap2", preset, 0, floor, batch, "secondary_search_disabled")
        elif flag.startswith("-"):
            return _scope("direct_minimap2", preset, 0, floor, batch, "unknown_flag:" + flag)
        else:
            positional.append(flag)
    parts = _size_parts(reference_bases, index_batch)
    if preset not in PRESET_BEST_N:
        return _scope("direct_minimap2", preset, 0, parts, batch, "unsupported_preset")
    if len(positional) != 2 or not ref_ok(positional[0]):
        return _scope("direct_minimap2", preset, 0, parts, batch, "not_whole_reference")
    return _scope("direct_minimap2", preset, PRESET_BEST_N[preset] if best_n is None else best_n, parts, batch)


def _wrapper_scope(run_dir, reference_bases, receipt):
    parts = max(_size_parts(reference_bases), _stderr_index_loads(run_dir))
    if not isinstance(receipt, dict) or receipt.get("status") != "complete" or receipt.get("scope") != "initial_reference_asm10":
        return _scope("server_alignment", "asm10", 0, parts, None, "receipt_missing_or_incomplete")
    preset = "asm10"
    batches = set()
    explicit = receipt.get("index_part_count")
    if type(explicit) is int and explicit > 0:
        parts = max(parts, explicit)
    part_indices = set()
    best_n = PRESET_BEST_N[preset]
    native_sources = receipt.get("native_sources") or []
    window_sources = receipt.get("window_sources") or []
    for source in native_sources:
        options = source.get("options") or {}
        if options.get("preset") not in (None, preset):
            return _scope("server_alignment", options.get("preset"), 0, parts, None, "preset_mismatch")
        if options.get("query_batch") is not None:
            batches.add(str(options["query_batch"]))
        if source.get("part_index") is not None:
            part_indices.add(int(source["part_index"]))
    for source in window_sources:
        if source.get("part_index") is not None:
            part_indices.add(int(source["part_index"]))
    if part_indices:
        parts = max(parts, len(part_indices), max(part_indices) + 1)
    requested = (receipt.get("requested_options") or {}).get("minimap_batch")
    batch = requested if requested is not None else (sorted(batches)[0] if batches else None)
    if not native_sources and not window_sources and not (type(explicit) is int and explicit > 0):
        return _scope("server_alignment", preset, 0, parts, batch, "receipt_missing_sources")
    return _scope("server_alignment", preset, best_n, parts, batch)


def receipt_scope(run_dir, reference_path, reference_bases, *, paf_sha256=None):
    """Exact secondary-search scope of a ``runs/<ds>_vs_ref`` reference run.

    Understands both the legacy direct ``minimap2`` ``command.sh`` and the
    production ``exec python3 .../long_cigar_recovery/server_alignment.py``
    wrapper. ``-K`` (query minibatch) is NOT index splitting; a multi-part
    target index (``index_part_count > 1``) or any missing/unverified receipt
    fails closed (``multipart=True``, ``secondary_limit == 0``).
    """
    run_dir = Path(run_dir)
    floor = _size_parts(reference_bases)
    command = run_dir / "command.sh"
    if not command.is_file():
        return _scope("missing", None, 0, floor, None, "command_missing")
    reference_path = Path(reference_path)

    def ref_ok(value):
        return (command.parent / Path(value)).resolve() == reference_path.resolve()

    for line in command.read_text().splitlines():
        try:
            args = shlex.split(line, comments=True)
        except ValueError:
            continue
        if not args:
            continue
        if args[0] == "exec":
            args = args[1:]
        if not args:
            continue
        head = args[0].rsplit("/", 1)[-1]
        if head == "minimap2" and "-c" in args:
            return _direct_scope(args, reference_bases, ref_ok)
        if head.startswith("python") and len(args) > 1 and args[1].endswith("long_cigar_recovery/server_alignment.py"):
            target = args[args.index("--target") + 1] if "--target" in args[:-1] else None
            if target is None or not ref_ok(target):
                return _scope("server_alignment", "asm10", 0, floor, None, "not_whole_reference")
            path = run_dir / "result.alignment.json"
            try:
                receipt = json.loads(path.read_bytes())
            except (OSError, ValueError):
                receipt = None
            if paf_sha256 is not None and isinstance(receipt, dict) and receipt.get("output_sha256") != paf_sha256:
                return _scope("server_alignment", "asm10", 0, max(floor, _stderr_index_loads(run_dir)), None, "receipt_output_mismatch")
            return _wrapper_scope(run_dir, reference_bases, receipt)
    return _scope("unknown", None, 0, floor, None, "no_mapper_invocation")


# --------------------------------------------------------------------------
# PAF rows and the collinear arm model
# --------------------------------------------------------------------------

# Compact row: qs, qe, strand, t, ts, te, mq, window, inversion, block, ident_ppm
QS, QE, ST, T, TS, TE, MQ, WIN, INV, BLOCK, ID = range(11)


def _tag(rest, name):
    at = rest.find(b"\t" + name)
    if at < 0:
        return None
    end = rest.find(b"\t", at + 1)
    return rest[at + 1 + len(name): end if end >= 0 else len(rest)]


def parse_paf_row(raw):
    fields = raw.rstrip(b"\r\n").split(b"\t", 12)
    if len(fields) < 12:
        raise LocalityError("PAF requires twelve mandatory columns")
    rest = b"\t" + fields[12] if len(fields) > 12 else b""
    matches, block = int(fields[9]), int(fields[10])
    ident = None
    for name in (b"de:f:", b"dv:f:"):
        value = _tag(rest, name)
        if value is not None:
            try:
                ident = 1.0 - float(value)
            except ValueError:
                ident = None
            break
    if ident is None:
        ident = matches / block if block > 0 else 0.0
    tp = _tag(rest, b"tp:A:")
    window = b"\tzw:Z:gpm_window_" in rest
    return (
        fields[0].decode(),
        int(fields[1]),
        (int(fields[2]), int(fields[3]), fields[4].decode(), fields[5].decode(), int(fields[7]),
         int(fields[8]), int(fields[11]), window, tp == b"I", block, int(round(max(0.0, min(1.0, ident)) * PPM))),
        fields[5].decode(),
        int(fields[6]),
    )


def union_bp(intervals):
    total = right = 0
    for start, end in sorted(intervals):
        if end > right:
            total += end - max(start, right)
            right = end
    return total


def merged(intervals):
    out = []
    for start, end in sorted(intervals):
        if out and start <= out[-1][1]:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return [tuple(x) for x in out]


def _intersection(a, b):
    """Shared intervals of two merged interval lists (linear two-pointer sweep)."""
    i = j = 0
    out = []
    while i < len(a) and j < len(b):
        lo, hi = max(a[i][0], b[j][0]), min(a[i][1], b[j][1])
        if lo < hi:
            out.append((lo, hi))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


def _intersect_bp(a, b):
    return sum(hi - lo for lo, hi in _intersection(a, b))


class _SpanIndex:
    """O(log N) lookup of merged spans (bisect over sorted starts)."""

    def __init__(self, intervals):
        self.intervals = merged(intervals)
        self.starts = [a for a, _ in self.intervals]

    def covers(self, lo, hi):
        i = bisect_right(self.starts, lo) - 1
        return i >= 0 and self.intervals[i][1] >= hi

    def overlap(self, lo, hi):
        i = max(0, bisect_right(self.starts, lo) - 1)
        total = 0
        while i < len(self.intervals) and self.intervals[i][0] < hi:
            a, b = self.intervals[i]
            total += max(0, min(b, hi) - max(a, lo))
            i += 1
        return total


@dataclass
class _Block:
    t: str
    strand: str
    rows: list = field(default_factory=list)
    frontier: tuple = None

    def jump(self, row):
        last = self.frontier
        qgap = row[QS] - last[QE]
        if self.strand == "+":
            expected, observed = last[TE] + qgap, row[TS]
        else:
            expected, observed = last[TS] - qgap, row[TE]
        return abs(observed - expected), qgap

    def add(self, row):
        self.rows.append(row)
        if self.frontier is None or row[QE] > self.frontier[QE]:
            self.frontier = row


def _compatible(block, row):
    if row[T] != block.t or (row[ST] != block.strand and not row[INV]):
        return None
    jump, qgap = block.jump(row)
    if qgap < -MERGE_DIST:
        return None
    limit = max(JUMP_FLOOR, 2 * max(qgap, 0))
    if row[INV]:
        limit = max(limit, row[QE] - row[QS])
    return jump if jump <= limit else None


def chain_blocks(rows):
    """SV-tolerant collinear chaining (split on jumps > max(1 Mb, 2*qgap) or untagged strand flips)."""
    blocks = []
    by_target = defaultdict(list)
    for row in sorted(rows, key=lambda r: (r[T], r[QS], r[QE], r[TS], r[TE], r[ST], r[MQ])):
        by_target[row[T]].append(row)
    for target in sorted(by_target):
        open_blocks = []
        for row in by_target[target]:
            best = None
            for block in open_blocks:
                jump = _compatible(block, row)
                if jump is not None:
                    key = (jump, -len(block.rows))
                    if best is None or key < best[0]:
                        best = (key, block)
            if best is None:
                block = _Block(target, row[ST])
                block.add(row)
                open_blocks.append(block)
            else:
                best[1].add(row)
        blocks.extend(open_blocks)
    return blocks


def attach_window_rows(blocks, window_rows):
    """Window rows may extend existing native arms, never mint a new arm."""
    for row in sorted(window_rows, key=lambda r: (r[T], r[QS], r[QE], r[TS])):
        best = None
        for block in blocks:
            jump = _compatible(block, row)
            if jump is not None and (best is None or (jump, -len(block.rows)) < best[0]):
                best = ((jump, -len(block.rows)), block)
        if best is not None:
            best[1].add(row)


def _identity(rows, region=None):
    index = _SpanIndex(region) if region is not None else None
    total = weight = 0
    for row in rows:
        if index is None:
            w = row[QE] - row[QS]
        else:
            w = index.overlap(row[QS], row[QE])
        if w > 0:
            total += w * row[ID]
            weight += w
    return (total // weight) if weight else 0


@dataclass
class Arm:
    t: str
    strand: str
    intervals: tuple
    rows: tuple
    support: int
    identity: int
    q_lo: int
    q_hi: int
    r_lo: int
    r_hi: int
    window_only: bool
    status: str = "survivor"  # survivor | beaten | shadowed | absorbed | sub_floor
    role: str = ""
    tie_group: int = -1

    def doc(self):
        return dict(target=self.t, strand=self.strand, q_lo=self.q_lo, q_hi=self.q_hi, r_lo=self.r_lo,
                    r_hi=self.r_hi, support_bp=self.support, identity_ppm=self.identity,
                    window_only=self.window_only, status=self.status, role=self.role)


def _arm(block):
    intervals = tuple(merged((r[QS], r[QE]) for r in block.rows))
    return Arm(block.t, block.strand, intervals, tuple(block.rows), sum(b - a for a, b in intervals),
               _identity(block.rows), min(r[QS] for r in block.rows), max(r[QE] for r in block.rows),
               min(r[TS] for r in block.rows), max(r[TE] for r in block.rows), all(r[WIN] for r in block.rows))


def _rank(arm):
    return (-arm.support, -arm.identity, arm.t, arm.q_lo, arm.strand)


def _compete(arms, shadows, multipart):
    """Paired-identity competition on shared query bases across chromosomes."""
    margin = int(COMP_ID_MARGIN * PPM)
    ties = []
    for i, a in enumerate(arms):
        for b in arms[i + 1:]:
            if a.t == b.t:
                continue
            shared = _intersect_bp(a.intervals, b.intervals)
            if shared <= 0 or shared < CO_MAPPING_OVERLAP * min(a.support, b.support):
                continue
            region = _intersection(a.intervals, b.intervals)
            ida, idb = _identity(a.rows, region), _identity(b.rows, region)
            if ida - idb > margin:
                b.status = "beaten"
            elif idb - ida > margin:
                a.status = "beaten"
            else:
                ties.append((a, b))
    if multipart:
        # A multi-part index only knows MAPQ within each part: an untrusted
        # row of comparable identity on another chromosome is a cross-part
        # repeat, so the region abstains instead of trusting the MAPQ.
        for arm in arms:
            for shadow in shadows:
                if shadow.t == arm.t:
                    continue
                shared = _intersect_bp(arm.intervals, shadow.intervals)
                if shared and shared >= CO_MAPPING_OVERLAP * arm.support:
                    region = _intersection(arm.intervals, shadow.intervals)
                    if _identity(shadow.rows, region) >= _identity(arm.rows, region) - margin:
                        arm.status = "shadowed"
    groups = []
    parent = {}

    def find(x):
        while parent.get(x, x) != x:
            x = parent[x]
        return x

    for a, b in ties:
        if a.status == "survivor" and b.status == "survivor":
            parent[find(id(b))] = find(id(a))
    members = defaultdict(list)
    for a, b in ties:
        for x in (a, b):
            if x.status == "survivor":
                members[find(id(x))].append(x)
    for root in sorted(members, key=lambda r: min(_rank(x) for x in members[r])):
        uniq = sorted({id(x): x for x in members[root]}.values(), key=_rank)
        if len({x.t for x in uniq}) > 1:
            for x in uniq:
                x.tie_group = len(groups)
            groups.append(uniq)
    return groups


@dataclass
class LocalityProfile:
    dataset: str
    contig: str
    length: int
    cls: str
    arms: list
    others: list
    junctions: list
    loci: list
    mount: list
    hit_chrs: list
    summary: dict

    def doc(self):
        return dict(
            dataset=self.dataset, contig=self.contig, length=self.length, cls=self.cls,
            arms=[a.doc() for a in self.arms], others=[a.doc() for a in self.others],
            junctions=[list(j) for j in self.junctions], loci=self.loci, mount=self.mount,
            hit_chrs=self.hit_chrs, summary=self.summary,
        )


def _weighted_median(values):
    ordered = sorted(values, key=lambda v: v[0])
    total = sum(max(0, w) for _, w in ordered)
    if total <= 0:
        return ordered[len(ordered) // 2][0]
    threshold = total // 2 + 1
    cumulative = 0
    for position, weight in ordered:
        cumulative += max(0, weight)
        if cumulative >= threshold:
            return position
    return ordered[-1][0]


def _chr_summary(rows, n):
    support = union_bp((r[QS], r[QE]) for r in rows)
    plus = sum(r[BLOCK] for r in rows if r[ST] == "+")
    minus = sum(r[BLOCK] for r in rows if r[ST] == "-")
    qualified = [r for r in rows if r[BLOCK] >= 1000 or r[BLOCK] * 100.0 / max(n, 1) >= 25.0] or rows
    anchors = [((r[TS] - r[QS] + 1) if r[ST] == "+" else (r[TS] + 1 - n + r[QE]), r[BLOCK]) for r in qualified]
    return dict(support_bp=support, orientation="-" if minus > plus else "+",
                anchor_start=_weighted_median(anchors))


def mount_targets(rows, length, cuts=()):
    """Exactly ``place_contig`` per certified arm (query clipping only decides the target)."""
    hits = [(r[QS], r[QE], r[ST], r[T], r[TS], r[TE], r[MQ], r[WIN]) for r in rows]
    targets = set()
    for arm in certified_arms(length, list(cuts)) if cuts else ():
        clipped = [(max(h[0], arm.start), min(h[1], arm.end), *h[2:]) for h in hits
                   if max(h[0], arm.start) < min(h[1], arm.end)]
        located = place_contig(clipped, arm.end - arm.start)
        if located:
            targets.add(located[0])
    if not cuts:
        located = place_contig(hits, length)
        if located:
            targets.add(located[0])
    return sorted(targets)


def _loci_and_junctions(survivors, groups, n):
    """Ownership sweep: junction windows wherever ownership changes between loci."""
    loci = []
    grouped = set()
    for g in groups:
        ivs = merged(iv for a in g for iv in a.intervals)
        loci.append(dict(chrs=sorted({a.t for a in g}), kind="co_mapping", intervals=ivs,
                         roles=sorted({a.role for a in g})))
        grouped.update(id(a) for a in g)
    for a in survivors:
        if id(a) not in grouped:
            loci.append(dict(chrs=[a.t], kind="exclusive", intervals=list(a.intervals), roles=[a.role]))
    events = sorted({0, n, *(p for locus in loci for iv in locus["intervals"] for p in iv)})
    indexes = [_SpanIndex(locus["intervals"]) for locus in loci]
    runs = []
    for lo, hi in zip(events, events[1:]):
        if lo >= hi:
            continue
        owners = [i for i, index in enumerate(indexes) if index.covers(lo, hi)]
        label = owners[0] if len(owners) == 1 else (None if not owners else -1)
        if runs and runs[-1][2] == label:
            runs[-1][1] = hi
        else:
            runs.append([lo, hi, label])
    junctions = []
    owned = [r for r in runs if r[2] is not None and r[2] >= 0]
    for left, right in zip(owned, owned[1:]):
        if left[2] != right[2]:
            junctions.append((left[1], right[0]))
    # Zones lie between junctions; a core is bounded by its locus's owned runs
    # (extended to a contig end only across a short unaligned flank).
    for locus in loci:
        locus["cores"] = []
    bounds = [0, *[p for j in junctions for p in j], n]
    zone_edges = [(bounds[k], bounds[k + 1]) for k in range(0, len(bounds), 2)]
    for zlo, zhi in zone_edges:
        inside = [r for r in owned if zlo <= r[0] and r[1] <= zhi]
        if not inside:
            continue
        owner = inside[0][2]
        clo, chi = inside[0][0], inside[-1][1]
        if clo - zlo <= EDGE_SLACK_BP and zlo == 0:
            clo = 0
        if zhi - chi <= EDGE_SLACK_BP and zhi == n:
            chi = n
        loci[owner]["cores"].append([clo, chi])
        loci[owner].setdefault("zones", []).append([zlo, zhi])
    for locus in loci:
        locus.setdefault("zones", [])
        locus["intervals"] = [list(iv) for iv in locus["intervals"]]
    return loci, junctions


def classify_contig(dataset, contig, length, rows, *, multipart=False, cuts=()):
    rows = sorted(rows, key=lambda r: (r[QS], r[QE], r[T], r[ST], r[TS], r[TE], r[MQ], r[WIN], r[INV], r[BLOCK], r[ID]))
    hit_chrs = sorted({r[T] for r in rows})
    mount = mount_targets(rows, length, cuts)
    trusted = [r for r in rows if _trusted_hit(r[MQ], r[WIN])]
    native = [r for r in trusted if not r[WIN]]
    if native:
        blocks = chain_blocks(native)
        attach_window_rows(blocks, [r for r in trusted if r[WIN]])
    else:
        blocks = chain_blocks(trusted)
    arms = sorted((_arm(b) for b in blocks), key=_rank)
    shadows = [_arm(b) for b in chain_blocks([r for r in rows if not r[WIN] and not _trusted_hit(r[MQ], False)])] if multipart else []
    # Duplicate same-chromosome alignments of one locus are absorbed by the larger.
    for i, a in enumerate(arms):
        for b in arms[:i]:
            if b.status == "survivor" and a.t == b.t and _intersect_bp(a.intervals, b.intervals) >= CO_MAPPING_OVERLAP * a.support:
                a.status = "absorbed"
                break
    live = [a for a in arms if a.status == "survivor"]
    groups = _compete(live, shadows, multipart)
    survivors = sorted((a for a in live if a.status == "survivor"), key=_rank)
    cls = None
    if not rows:
        cls = "unaligned"
    elif not survivors or survivors[0].support < MIN_PRIMARY_ARM_BP:
        cls = "short_or_repeat_abstain"
    primary = survivors[0] if survivors else None
    if primary is not None:
        primary.role = "primary"
        kept = [primary]
        for a in survivors[1:]:
            tied = a.tie_group >= 0 and a.tie_group == primary.tie_group
            if tied or a.support >= MIN_MINOR_ARM_BP:
                a.role = "co_mapping" if tied else ("minor" if a.t != primary.t else "intra")
                kept.append(a)
            else:
                a.status = "sub_floor"
        survivors = kept
        groups = [[a for a in g if a.status == "survivor"] for g in groups]
        groups = [g for g in groups if len({a.t for a in g}) > 1]
        for a in survivors:
            if a.tie_group >= 0 and a.role != "primary" and a.role != "co_mapping":
                a.role = "co_mapping"
    covered = union_bp(iv for a in survivors for iv in a.intervals) if survivors else 0
    primary_group = next((g for g in groups if primary is not None and primary in g), None)
    if cls is None:
        if primary_group is not None and len({a.t for a in primary_group}) > MAX_TIE_CHROMOSOMES:
            cls = "short_or_repeat_abstain"
        elif covered < UNPLACED_FRACTION * length:
            cls = "ref_absent_unplaced"
        elif primary_group is not None:
            cls = "co_mapping_homoeolog"
        elif len({a.t for a in survivors}) > 1:
            cls = "split_arm_inter_chr"
        elif len(survivors) > 1:
            cls = "split_arm_intra_chr"
        elif covered < PARTIAL_FRACTION * length:
            cls = "ref_absent_partial"
        else:
            cls = "unique_single_arm"
    if cls == "split_arm_inter_chr" and primary is not None and 2 * primary.support <= length:
        # Exact 50/50 or sub-majority inter-chr chimera: treat all arms
        # symmetrically (no proof-free pass for the lexicographically first chr).
        for a in survivors:
            if a.role != "co_mapping":
                a.role = "minor"
    localized = cls not in NON_LOCALIZED
    if not localized:
        for a in survivors:
            a.role = a.role or "abstained"
    loci, junctions = (_loci_and_junctions(survivors, groups, length) if localized else ([], []))
    # Per-chromosome group evidence (survivor rows; mount-only targets use all trusted rows).
    summary = {}
    if localized:
        by_chr = defaultdict(list)
        for a in survivors:
            by_chr[a.t].extend(a.rows)
        eligible = set()
        if cls in ("unique_single_arm", "split_arm_intra_chr", "ref_absent_partial"):
            eligible = {primary.t}
        elif cls == "co_mapping_homoeolog":
            eligible = {a.t for a in primary_group}
        elif cls == "split_arm_inter_chr":
            if 2 * union_bp((r[QS], r[QE]) for r in by_chr[primary.t]) > length:
                eligible = {primary.t}
        for chrom, chr_rows in sorted(by_chr.items()):
            summary[chrom] = dict(_chr_summary(chr_rows, length), eligible=chrom in eligible, mount=chrom in mount)
    for chrom in mount:
        if chrom not in summary:
            chr_rows = [r for r in trusted if r[T] == chrom]
            summary[chrom] = dict(_chr_summary(chr_rows, length), eligible=False, mount=True)
    others = sorted((a for a in arms if a.status != "survivor"), key=_rank)
    return LocalityProfile(dataset, contig, length, cls, survivors, others, junctions, loci, mount, hit_chrs, summary)


# --------------------------------------------------------------------------
# Projections and authorization
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class IntervalDecision:
    status: str  # allowed | rejected | needs_proof | fallback
    reason: str
    cls: str
    localized: bool

    def doc(self):
        return dict(status=self.status, reason=self.reason, cls=self.cls, localized=self.localized)


def group_targets(summary, length, coverage_percent):
    """v2 group rule (shared with adaptive screening): eligible+threshold, plus the mount."""
    out = {}
    for chrom, s in summary.items():
        if s.get("mount") or (s.get("eligible") and (s["support_bp"] * 100.0) / max(length, 1) >= coverage_percent):
            out[chrom] = s
    return out


class ReferenceLocality:
    def __init__(self, document):
        if document.get("schema") != SCHEMA or document.get("kernel") != KERNEL:
            raise LocalityError("unsupported reference locality snapshot")
        self.document = document
        self.payload = (canonical_json(document) + "\n").encode("utf-8")
        self.digest = sha256(self.payload).hexdigest()
        self.axes = tuple(document["axes"])
        self.profiles = {(c["dataset"], c["contig"]): c for c in document["contigs"]}
        self._starts = {}

    @classmethod
    def from_bytes(cls, payload):
        locality = cls(json.loads(payload))
        if locality.payload != payload:
            raise LocalityError("reference locality snapshot is not canonical")
        return locality

    # -- projections ------------------------------------------------------
    def mount_projection(self):
        out = defaultdict(set)
        for key, c in self.profiles.items():
            for chrom in c["mount"]:
                out[chrom].add(key)
        return {chrom: frozenset(v) for chrom, v in out.items()}

    def group_projection(self, coverage_percent):
        out = defaultdict(set)
        for key, c in self.profiles.items():
            for chrom in group_targets(c["summary"], c["length"], coverage_percent):
                out[chrom].add(key)
        return {chrom: frozenset(v) for chrom, v in out.items()}

    def group_rows(self, coverage_percent, order=None):
        """Exact 9-column ``chr_assignments.tsv`` rows (v2), in v1 output order."""
        keys = order if order is not None else sorted(self.profiles)
        rank = {chrom: i for i, chrom in enumerate(self.axes)}
        rows = []
        for key in keys:
            c = self.profiles.get(key)
            if c is None:
                continue
            for chrom, s in sorted(group_targets(c["summary"], c["length"], coverage_percent).items(),
                                   key=lambda item: rank.get(item[0], len(rank))):
                n = max(c["length"], 1)
                rows.append(dict(
                    dataset_name=key[0], seq_name=key[1], seq_length_bp=n, assigned_chr_name=chrom,
                    source_orientation=s["orientation"], orientation_source="ref_alignment",
                    support_bp=s["support_bp"], support_percent=f"{(s['support_bp'] * 100.0) / n:.3f}",
                    anchor_start=s["anchor_start"],
                ))
        return rows

    def arm_rows(self, order=None):
        keys = order if order is not None else sorted(self.profiles)
        rows = []
        for key in keys:
            c = self.profiles.get(key)
            if c is None:
                continue
            for index, arm in enumerate(c["arms"]):
                rows.append(dict(dataset_name=key[0], seq_name=key[1], locality_class=c["cls"], arm_index=index,
                                 target_chr=arm["target"], strand=arm["strand"], q_start=arm["q_lo"],
                                 q_end=arm["q_hi"], support_bp=arm["support_bp"], role=arm["role"],
                                 junctions_json=json.dumps(c["junctions"], separators=(",", ":"))))
            if not c["arms"]:
                rows.append(dict(dataset_name=key[0], seq_name=key[1], locality_class=c["cls"], arm_index="",
                                 target_chr="", strand="", q_start="", q_end="", support_bp=0, role="",
                                 junctions_json="[]"))
        return rows

    def primary_chr(self, key):
        c = self.profiles.get(key)
        if not c or not c["arms"]:
            return None
        return c["arms"][0]["target"]

    def safe_donor_pool(self, chrom, *, assigned=None, donor_policy="donor_locus_policy_v2",
                        coverage_percent=None, witnesses=()):
        """Conservative per-chromosome working set: Mount <= Group <= Pool.

        ``assigned`` maps each source to the chromosomes of the frozen
        ``chr_assignments.tsv`` snapshot the donor policy reads. Every source
        that ANY policy branch could authorize for ``chrom`` is included:
        sources with a row on ``chrom`` (winning, competitive/beaten, split,
        sub-floor, abstained or MAPQ-0 hits), the mount and group, assigned
        sources, broadcast non-localized sources, and certified witnesses.
        """
        pool = set(witnesses)
        assigned = assigned or {}
        for key, c in self.profiles.items():
            targets = assigned.get(key)
            if chrom in c["hit_chrs"] or chrom in c["mount"]:
                pool.add(key)
            elif coverage_percent is not None and chrom in group_targets(c["summary"], c["length"], coverage_percent):
                pool.add(key)
            elif targets is not None and chrom in targets:
                pool.add(key)
            elif not targets:
                # A source without frozen assignment rows may receive a
                # promoted (proof-free) decision for any chromosome.
                if donor_policy != "donor_locus_policy_v2" or c["cls"] in NON_LOCALIZED:
                    pool.add(key)
        for key, targets in assigned.items():
            if key not in self.profiles and (chrom in targets or not targets):
                pool.add(key)
        return frozenset(pool)

    # -- authorization ------------------------------------------------------
    def contig_gate(self, dataset, contig, target_chr):
        """Preliminary (interval-free) gate: allow/reject only when the whole contig is one locus."""
        c = self.profiles.get((dataset, contig))
        if c is None:
            return IntervalDecision("fallback", "locality_unknown_source", "unknown", False)
        localized = c["cls"] not in NON_LOCALIZED
        if not localized:
            return IntervalDecision("fallback", "unlocalized_contig", c["cls"], False)
        loci = c["loci"]
        if (len(loci) == 1 and loci[0]["kind"] == "exclusive" and loci[0]["cores"] == [[0, c["length"]]]
                and not c["junctions"]):
            if loci[0]["chrs"] == [target_chr]:
                return IntervalDecision("allowed", "arm_local_target", c["cls"], True)
            return IntervalDecision("rejected", "donor_in_foreign_arm", c["cls"], True)
        return IntervalDecision("defer", "mixed_contig_requires_interval", c["cls"], True)

    def authorize_donor_interval(self, dataset, contig, used_lo, used_hi, target_chr, role):
        """Strict interval-local authorization on 0-based half-open source coordinates."""
        c = self.profiles.get((dataset, contig))
        if c is None:
            return IntervalDecision("fallback", "locality_unknown_source", "unknown", False)
        n = c["length"]
        if not 0 <= used_lo < used_hi <= n:
            raise LocalityError("donor interval exceeds its source contig")
        localized = c["cls"] not in NON_LOCALIZED
        if not localized:
            return IntervalDecision("fallback", "unlocalized_contig", c["cls"], False)
        for lo, hi in c["junctions"]:
            crossing = (used_lo < hi and lo < used_hi) if lo < hi else (used_lo < lo < used_hi)
            if crossing:
                return IntervalDecision("rejected", "donor_crosses_suspected_junction", c["cls"], True)
        for locus in c["loci"]:
            for clo, chi in locus["cores"]:
                if clo <= used_lo and used_hi <= chi:
                    if target_chr in locus["chrs"]:
                        minority = locus["kind"] == "co_mapping" or "minor" in locus["roles"]
                        if not minority:
                            return IntervalDecision("allowed", "arm_local_target", c["cls"], True)
                        if role == "terminal_addition":
                            return IntervalDecision("rejected", "ambiguous_assignment_single_terminal_anchor", c["cls"], True)
                        return IntervalDecision("needs_proof", "minority_arm_without_two_flanks", c["cls"], True)
                    if locus["kind"] == "exclusive":
                        return IntervalDecision("rejected", "donor_in_foreign_arm", c["cls"], True)
                    return IntervalDecision("fallback", "foreign_co_mapping_locus", c["cls"], True)
        return IntervalDecision("fallback", "unlocalized_interval", c["cls"], True)


def build_document(profiles, axes, datasets):
    return dict(
        schema=SCHEMA,
        kernel=KERNEL,
        parameters=PARAMETERS,
        axes=list(axes),
        datasets={ds: datasets[ds] for ds in sorted(datasets)},
        contigs=[profiles[key].doc() for key in sorted(profiles)],
    )


def build_reference_locality(pafs, lengths, axes, *, scopes=None, cuts=None, paf_digests=None):
    """Stream each dataset PAF once; classify every frozen source contig.

    ``pafs``: {dataset: Path}; ``lengths``: {(dataset, contig): length};
    ``axes``: ordered reference record names (or {name: length});
    ``scopes``: {dataset: receipt_scope(...)}; ``cuts``: {(ds, q): [(a, b), ...]}.
    """
    axis_lengths = dict(axes) if isinstance(axes, dict) else None
    axis_names = list(axes) if axes is not None else None
    axis_set = set(axis_names) if axis_names is not None else None
    observed = set()
    scopes = scopes or {}
    cuts = cuts or {}
    profiles = {}
    datasets = {}
    by_dataset = defaultdict(dict)
    for (ds, q), n in lengths.items():
        by_dataset[ds][q] = n
    for ds in sorted(by_dataset):
        expected = by_dataset[ds]
        rows = defaultdict(list)
        path = pafs.get(ds)
        if path is not None:
            with Path(path).open("rb") as stream:
                for raw in stream:
                    if not raw.strip() or raw.startswith(b"#"):
                        continue
                    q, ql, row, t, tl = parse_paf_row(raw)
                    if q not in expected or (axis_set is not None and t not in axis_set):
                        continue
                    observed.add(t)
                    if ql != expected[q] or (axis_lengths is not None and tl != axis_lengths[t]):
                        raise LocalityError(f"PAF length differs from FASTA: {ds}:{q} vs {t}")
                    if row[ST] not in ("+", "-") or not 0 <= row[QS] < row[QE] <= ql:
                        continue
                    rows[q].append(row)
        default_parts = _size_parts(sum(axis_lengths.values())) if axis_lengths else 1
        scope = scopes.get(ds) or _scope("unspecified", None, 0, default_parts, None, "no_receipt")
        datasets[ds] = dict(scope=scope, **({"paf_sha256": paf_digests[ds]} if paf_digests and ds in paf_digests else {}))
        for q in sorted(expected):
            profiles[ds, q] = classify_contig(ds, q, expected[q], rows.pop(q, ()), multipart=bool(scope["multipart"]),
                                              cuts=cuts.get((ds, q), ()))
    return ReferenceLocality(build_document(profiles, axis_names if axis_names is not None else sorted(observed), datasets))


def reference_lengths(path):
    """Record lengths from the ``.fai`` when present, else one streaming pass (no sequence kept)."""
    path = Path(path)
    fai = path.with_name(path.name + ".fai")
    lengths = {}
    if fai.is_file():
        for line in fai.read_text().splitlines():
            if line.strip():
                name, length = line.split("\t")[:2]
                lengths[name] = int(length)
        return lengths
    name = None
    with path.open("rb") as stream:
        for raw in stream:
            if raw.startswith(b">"):
                name = raw[1:].split()[0].decode()
                lengths[name] = 0
            elif name is not None:
                lengths[name] += len(raw.strip())
    return lengths


def reference_length_total(path):
    return sum(reference_lengths(path).values())


def workspace_locality(root, lengths, axes, inputs, *, cuts=None):
    """Recompute the locality from hash-bound prepare inputs (never from unbound files)."""
    from .q0_sources import Q0EvidenceError
    from .stage_io import read_single, sha256_file, workspace_join
    try:
        from runtime_verification import load_donor_freeze_seal, verify_sealed_file
    except ModuleNotFoundError:
        from ..runtime_verification import load_donor_freeze_seal, verify_sealed_file

    bound = {workspace_join(root, row["path"]): row["sha256"] for row in inputs}
    seal = load_donor_freeze_seal(root, hasher=sha256_file)
    stamps = seal["input_stamps"] if seal is not None else {}
    refpath = workspace_join(root, read_single(workspace_join(root, "metadata/reference.tsv"))["fasta_relpath"])
    total = reference_length_total(refpath)
    pafs, digests, scopes = {}, {}, {}
    for ds in sorted({ds for ds, _ in lengths}):
        paf = workspace_join(root, f"runs/{ds}_vs_ref/result.paf")
        digest = bound.get(paf)
        if digest is None or not verify_sealed_file(
            paf, digest, stamp=stamps.get(paf.resolve()), check_header=True, hasher=sha256_file
        ):
            raise Q0EvidenceError(f"reference locality input PAF is unbound or changed: {ds}")
        for name in ("command.sh", "result.alignment.json"):
            path = paf.with_name(name)
            if path in bound and sha256_file(path) != bound[path]:
                raise Q0EvidenceError(f"reference mapper receipt changed: {ds}/{name}")
        receipt = paf.with_name("result.alignment.json")
        if receipt.exists() and receipt not in bound:
            raise Q0EvidenceError(f"reference mapper receipt is not bound by prepare: {ds}")
        scopes[ds] = receipt_scope(paf.parent, refpath, total, paf_sha256=digest)
        pafs[ds], digests[ds] = paf, digest
    return build_reference_locality(pafs, lengths, axes, scopes=scopes, cuts=cuts, paf_digests=digests)


def _pair(candidate, lo_key, hi_key):
    lo, hi = candidate.get(lo_key), candidate.get(hi_key)
    if lo in (None, "") or hi in (None, ""):
        return None
    return int(lo) - 1, int(hi)


def relied_interval(candidate):
    """Actual relied-on source interval, 0-based half-open; ``None`` if the candidate has none.

    The used interval (``used_source_*``, else ``source_*``) joined with the
    extraction actually anchored on (``extract_source_*``) -- never a broad
    search window.
    """
    used = _pair(candidate, "used_source_start", "used_source_end") or _pair(candidate, "source_start", "source_end")
    extract = _pair(candidate, "extract_source_start", "extract_source_end")
    pairs = [p for p in (used, extract) if p is not None]
    if not pairs:
        return None
    return min(p[0] for p in pairs), max(p[1] for p in pairs)
