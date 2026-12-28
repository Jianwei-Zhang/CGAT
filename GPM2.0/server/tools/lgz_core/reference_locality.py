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
import multiprocessing
import os
import re
import shlex
import stat
import tempfile
from bisect import bisect_left, bisect_right, insort
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from hashlib import sha256
from operator import itemgetter
from pathlib import Path

from .common import canonical_json
from .q0_backbone_prepare import MERGE_DIST, _trusted_hit, place_contig
from .q0_breakpoints import arms as certified_arms

SCHEMA = "reference_locality_v1"
KERNEL = "reference_locality_kernel_v1"
LOCALITY_CACHE_SCHEMA = "cgat.reference-locality-cache.v1"
LOCALITY_CACHE_RELPATH = "grt/cache/reference_locality.v1.json"
MAX_WORKERS = 16
PARALLEL_MIN_ROWS = 100_000
PARALLEL_MIN_CONTIGS = 8
WORKER_RESERVE_BYTES = 256 << 20  # 256 MiB per spawned worker
_CHAIN_BUCKET_THRESHOLD = 24
_CHAIN_BUCKET_SIZE = 1_000_000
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
TERMINAL_OVERHANG = "terminal_overhang_target_anchor"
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
_ROW_ORDER_KEY = itemgetter(QS, QE, T, ST, TS, TE, MQ, WIN, INV, BLOCK, ID)
_CHAIN_ROW_KEY = itemgetter(QS, QE, TS, TE, ST, MQ)
_WINDOW_ROW_KEY = itemgetter(T, QS, QE, TS)
_STRAND_BYTES = {b"+": "+", b"-": "-"}


def _tag(rest, name):
    at = rest.find(b"\t" + name)
    if at < 0:
        return None
    end = rest.find(b"\t", at + 1)
    return rest[at + 1 + len(name): end if end >= 0 else len(rest)]


def _tag_tail(tail, name, tab_name):
    if tail.startswith(name):
        start = len(name)
    else:
        at = tail.find(tab_name)
        if at < 0:
            return None
        start = at + len(tab_name)
    end = tail.find(b"\t", start)
    if end >= 0:
        return tail[start:end]
    val = tail[start:]
    if val and val[-1] in (10, 13):
        return val.rstrip(b"\r\n")
    return val


def parse_paf_row(raw):
    fields = raw.split(b"\t", 12)
    if len(fields) < 12:
        raise LocalityError("PAF requires twelve mandatory columns")
    matches, block = int(fields[9]), int(fields[10])
    ident = None
    if len(fields) > 12:
        tail = fields[12]
        value = _tag_tail(tail, b"de:f:", b"\tde:f:")
        if value is None:
            value = _tag_tail(tail, b"dv:f:", b"\tdv:f:")
        if value is not None:
            try:
                ident = 1.0 - float(value)
            except ValueError:
                ident = None
        tp = _tag_tail(tail, b"tp:A:", b"\ttp:A:")
        inv = tp == b"I"
        window = tail.startswith(b"zw:Z:gpm_window_") or (b"\tzw:Z:gpm_window_" in tail)
    else:
        inv = False
        window = False
    if ident is None:
        ident = matches / block if block > 0 else 0.0
    t_str = fields[5].decode()
    st_bytes = fields[4]
    st_str = _STRAND_BYTES.get(st_bytes)
    if st_str is None:
        st_str = st_bytes.decode()
    return (
        fields[0].decode(),
        int(fields[1]),
        (int(fields[2]), int(fields[3]), st_str, t_str, int(fields[7]),
         int(fields[8]), int(fields[11]), window, inv, block, int(round(max(0.0, min(1.0, ident)) * PPM))),
        t_str,
        int(fields[6]),
    )


def union_bp(intervals):
    total = right = 0
    for start, end in sorted(intervals):
        if end > right:
            total += end - (start if start > right else right)
            right = end
    return total


def merged(intervals):
    ordered = sorted(intervals)
    if not ordered:
        return []
    out = []
    cur_s, cur_e = ordered[0]
    for start, end in ordered[1:]:
        if start <= cur_e:
            if end > cur_e:
                cur_e = end
        else:
            out.append((cur_s, cur_e))
            cur_s, cur_e = start, end
    out.append((cur_s, cur_e))
    return out


def _intersection(a, b):
    """Shared intervals of two merged interval lists (linear two-pointer or bisect sweep)."""
    na, nb = len(a), len(b)
    if not na or not nb or a[0][0] >= b[-1][1] or b[0][0] >= a[-1][1]:
        return []
    if na == 1 and nb == 1:
        lo = a[0][0] if a[0][0] > b[0][0] else b[0][0]
        hi = a[0][1] if a[0][1] < b[0][1] else b[0][1]
        return [(lo, hi)] if lo < hi else []
    if na == 1 and nb > 8:
        alo, ahi = a[0]
        lo_idx, hi_idx = 0, nb
        while lo_idx < hi_idx:
            mid = (lo_idx + hi_idx) >> 1
            if b[mid][1] <= alo:
                lo_idx = mid + 1
            else:
                hi_idx = mid
        out = []
        j = lo_idx
        while j < nb and b[j][0] < ahi:
            b0, b1 = b[j]
            lo = alo if alo > b0 else b0
            hi = ahi if ahi < b1 else b1
            if lo < hi:
                out.append((lo, hi))
            j += 1
        return out
    if nb == 1 and na > 8:
        blo, bhi = b[0]
        lo_idx, hi_idx = 0, na
        while lo_idx < hi_idx:
            mid = (lo_idx + hi_idx) >> 1
            if a[mid][1] <= blo:
                lo_idx = mid + 1
            else:
                hi_idx = mid
        out = []
        i = lo_idx
        while i < na and a[i][0] < bhi:
            a0, a1 = a[i]
            lo = a0 if a0 > blo else blo
            hi = a1 if a1 < bhi else bhi
            if lo < hi:
                out.append((lo, hi))
            i += 1
        return out
    i = j = 0
    out = []
    while i < na and j < nb:
        a0, a1 = a[i]
        b0, b1 = b[j]
        lo = a0 if a0 > b0 else b0
        hi = a1 if a1 < b1 else b1
        if lo < hi:
            out.append((lo, hi))
        if a1 < b1:
            i += 1
        else:
            j += 1
    return out


def _intersect_bp(a, b):
    na, nb = len(a), len(b)
    if not na or not nb or a[0][0] >= b[-1][1] or b[0][0] >= a[-1][1]:
        return 0
    if na == 1 and nb == 1:
        lo = a[0][0] if a[0][0] > b[0][0] else b[0][0]
        hi = a[0][1] if a[0][1] < b[0][1] else b[0][1]
        return hi - lo if lo < hi else 0
    if na == 1 and nb > 8:
        alo, ahi = a[0]
        lo_idx, hi_idx = 0, nb
        while lo_idx < hi_idx:
            mid = (lo_idx + hi_idx) >> 1
            if b[mid][1] <= alo:
                lo_idx = mid + 1
            else:
                hi_idx = mid
        total = 0
        j = lo_idx
        while j < nb and b[j][0] < ahi:
            b0, b1 = b[j]
            lo = alo if alo > b0 else b0
            hi = ahi if ahi < b1 else b1
            if lo < hi:
                total += hi - lo
            j += 1
        return total
    if nb == 1 and na > 8:
        blo, bhi = b[0]
        lo_idx, hi_idx = 0, na
        while lo_idx < hi_idx:
            mid = (lo_idx + hi_idx) >> 1
            if a[mid][1] <= blo:
                lo_idx = mid + 1
            else:
                hi_idx = mid
        total = 0
        i = lo_idx
        while i < na and a[i][0] < bhi:
            a0, a1 = a[i]
            lo = a0 if a0 > blo else blo
            hi = a1 if a1 < bhi else bhi
            if lo < hi:
                total += hi - lo
            i += 1
        return total
    i = j = total = 0
    while i < na and j < nb:
        a0, a1 = a[i]
        b0, b1 = b[j]
        lo = a0 if a0 > b0 else b0
        hi = a1 if a1 < b1 else b1
        if lo < hi:
            total += hi - lo
        if a1 < b1:
            i += 1
        else:
            j += 1
    return total


class _SpanIndex:
    """O(log N) lookup of merged spans (bisect over sorted starts)."""

    def __init__(self, intervals, *, already_merged=False):
        self.intervals = list(intervals) if already_merged else merged(intervals)
        self.starts = [a for a, _ in self.intervals]

    def covers(self, lo, hi):
        i = bisect_right(self.starts, lo) - 1
        return i >= 0 and self.intervals[i][1] >= hi

    def overlap(self, lo, hi):
        intervals = self.intervals
        n_iv = len(intervals)
        if not n_iv:
            return 0
        i = bisect_right(self.starts, lo) - 1
        if i < 0:
            i = 0
        total = 0
        while i < n_iv and intervals[i][0] < hi:
            a, b = intervals[i]
            ov_lo = a if a > lo else lo
            ov_hi = b if b < hi else hi
            if ov_hi > ov_lo:
                total += ov_hi - ov_lo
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


class _StrandChainIndex:
    """Exact diagonal-bucketed block index for one (target, strand)."""

    __slots__ = ("is_plus", "entries", "bucketed", "buckets", "bucket_min_fqe", "keys", "global_min_fqe")

    def __init__(self, is_plus: bool):
        self.is_plus = is_plus
        # Entry format: [block, block_id, f_qe, diag, n_rows]
        self.entries = []
        self.bucketed = False
        self.buckets = {}
        self.bucket_min_fqe = {}
        self.keys = []
        self.global_min_fqe = 1 << 62

    def _enable_buckets(self):
        self.bucketed = True
        buckets = self.buckets
        min_fqe = self.bucket_min_fqe
        bsize = _CHAIN_BUCKET_SIZE
        for entry in self.entries:
            bk = entry[3] // bsize
            fqe = entry[2]
            if bk not in buckets:
                buckets[bk] = [entry]
                min_fqe[bk] = fqe
            else:
                buckets[bk].append(entry)
                if fqe < min_fqe[bk]:
                    min_fqe[bk] = fqe
        self.keys = sorted(buckets)

    def add_existing(self, block, block_id: int):
        last = block.frontier
        fqe = last[QE]
        diag = (last[TE] - fqe) if self.is_plus else (last[TS] + fqe)
        entry = [block, block_id, fqe, diag, len(block.rows)]
        self.entries.append(entry)
        if fqe < self.global_min_fqe:
            self.global_min_fqe = fqe
        if self.bucketed:
            bk = diag // _CHAIN_BUCKET_SIZE
            if bk not in self.buckets:
                self.buckets[bk] = [entry]
                self.bucket_min_fqe[bk] = fqe
                insort(self.keys, bk)
            else:
                self.buckets[bk].append(entry)
                if fqe < self.bucket_min_fqe[bk]:
                    self.bucket_min_fqe[bk] = fqe
        elif len(self.entries) > _CHAIN_BUCKET_THRESHOLD:
            self._enable_buckets()
        return entry

    def append_to_entry(self, entry, row):
        block = entry[0]
        block.rows.append(row)
        entry[4] = len(block.rows)
        if block.frontier is None or row[QE] > block.frontier[QE]:
            block.frontier = row
            new_fqe = row[QE]
            new_diag = (row[TE] - new_fqe) if self.is_plus else (row[TS] + new_fqe)
            old_diag = entry[3]
            entry[2] = new_fqe
            entry[3] = new_diag
            if new_fqe < self.global_min_fqe:
                self.global_min_fqe = new_fqe
            if self.bucketed:
                bsize = _CHAIN_BUCKET_SIZE
                old_bk = old_diag // bsize
                new_bk = new_diag // bsize
                if new_bk != old_bk:
                    old_list = self.buckets[old_bk]
                    old_list.remove(entry)
                    if not old_list:
                        del self.buckets[old_bk]
                        del self.bucket_min_fqe[old_bk]
                        del self.keys[bisect_left(self.keys, old_bk)]
                    if new_bk not in self.buckets:
                        self.buckets[new_bk] = [entry]
                        self.bucket_min_fqe[new_bk] = new_fqe
                        insort(self.keys, new_bk)
                    else:
                        self.buckets[new_bk].append(entry)
                        if new_fqe < self.bucket_min_fqe[new_bk]:
                            self.bucket_min_fqe[new_bk] = new_fqe
                elif new_fqe < self.bucket_min_fqe[old_bk]:
                    self.bucket_min_fqe[old_bk] = new_fqe

    def find_best(self, qs, qe, d_row, inv_len, best_jump, best_neg_len, best_id, best_entry, best_index):
        if not self.entries:
            return best_jump, best_neg_len, best_id, best_entry, best_index
        max_fqe = qs + MERGE_DIST
        jfloor = JUMP_FLOOR
        if not self.bucketed:
            for e in self.entries:
                f_qe = e[2]
                if f_qe > max_fqe:
                    continue
                jump = d_row - e[3]
                if jump < 0:
                    jump = -jump
                if best_entry is not None and jump > best_jump:
                    continue
                qgap = qs - f_qe
                limit = (qgap << 1) if qgap > 0 else 0
                if limit < jfloor:
                    limit = jfloor
                if inv_len > limit:
                    limit = inv_len
                if jump <= limit:
                    neg_len = -e[4]
                    bid = e[1]
                    if (best_entry is None
                            or jump < best_jump
                            or (jump == best_jump and (neg_len < best_neg_len or (neg_len == best_neg_len and bid < best_id)))):
                        best_jump, best_neg_len, best_id, best_entry, best_index = jump, neg_len, bid, e, self
            return best_jump, best_neg_len, best_id, best_entry, best_index

        max_qgap = qs - self.global_min_fqe
        global_limit = (max_qgap << 1) if max_qgap > 0 else 0
        if global_limit < jfloor:
            global_limit = jfloor
        if inv_len > global_limit:
            global_limit = inv_len
        bsize = _CHAIN_BUCKET_SIZE
        b0 = d_row // bsize
        keys = self.keys
        buckets = self.buckets
        min_fqe_map = self.bucket_min_fqe
        n_keys = len(keys)
        idx = bisect_left(keys, b0)

        # Scan right from b0 (including b0 if present).
        r = idx
        while r < n_keys:
            bk = keys[r]
            min_dist = (bk * bsize - d_row) if bk > b0 else 0
            if min_dist > global_limit or (best_entry is not None and min_dist > best_jump):
                break
            bk_fqe = min_fqe_map[bk]
            if bk_fqe <= max_fqe:
                bk_qgap = qs - bk_fqe
                bk_limit = (bk_qgap << 1) if bk_qgap > 0 else 0
                if bk_limit < jfloor:
                    bk_limit = jfloor
                if inv_len > bk_limit:
                    bk_limit = inv_len
                if min_dist <= bk_limit:
                    for e in buckets[bk]:
                        f_qe = e[2]
                        if f_qe > max_fqe:
                            continue
                        jump = d_row - e[3]
                        if jump < 0:
                            jump = -jump
                        if best_entry is not None and jump > best_jump:
                            continue
                        qgap = qs - f_qe
                        limit = (qgap << 1) if qgap > 0 else 0
                        if limit < jfloor:
                            limit = jfloor
                        if inv_len > limit:
                            limit = inv_len
                        if jump <= limit:
                            neg_len = -e[4]
                            bid = e[1]
                            if (best_entry is None
                                    or jump < best_jump
                                    or (jump == best_jump and (neg_len < best_neg_len or (neg_len == best_neg_len and bid < best_id)))):
                                best_jump, best_neg_len, best_id, best_entry, best_index = jump, neg_len, bid, e, self
            r += 1

        # Scan left from b0 - 1.
        left = idx - 1
        while left >= 0:
            bk = keys[left]
            min_dist = d_row - ((bk + 1) * bsize - 1)
            if min_dist > global_limit or (best_entry is not None and min_dist > best_jump):
                break
            bk_fqe = min_fqe_map[bk]
            if bk_fqe <= max_fqe:
                bk_qgap = qs - bk_fqe
                bk_limit = (bk_qgap << 1) if bk_qgap > 0 else 0
                if bk_limit < jfloor:
                    bk_limit = jfloor
                if inv_len > bk_limit:
                    bk_limit = inv_len
                if min_dist <= bk_limit:
                    for e in buckets[bk]:
                        f_qe = e[2]
                        if f_qe > max_fqe:
                            continue
                        jump = d_row - e[3]
                        if jump < 0:
                            jump = -jump
                        if best_entry is not None and jump > best_jump:
                            continue
                        qgap = qs - f_qe
                        limit = (qgap << 1) if qgap > 0 else 0
                        if limit < jfloor:
                            limit = jfloor
                        if inv_len > limit:
                            limit = inv_len
                        if jump <= limit:
                            neg_len = -e[4]
                            bid = e[1]
                            if (best_entry is None
                                    or jump < best_jump
                                    or (jump == best_jump and (neg_len < best_neg_len or (neg_len == best_neg_len and bid < best_id)))):
                                best_jump, best_neg_len, best_id, best_entry, best_index = jump, neg_len, bid, e, self
            left -= 1

        return best_jump, best_neg_len, best_id, best_entry, best_index


def chain_blocks(rows):
    """SV-tolerant collinear chaining (split on jumps > max(1 Mb, 2*qgap) or untagged strand flips)."""
    if not rows:
        return []
    blocks = []
    by_target = defaultdict(list)
    for row in rows:
        by_target[row[T]].append(row)
    for target in sorted(by_target):
        t_rows = by_target[target]
        t_rows.sort(key=_CHAIN_ROW_KEY)
        open_blocks = []
        plus_idx = _StrandChainIndex(True)
        minus_idx = _StrandChainIndex(False)
        for row in t_rows:
            qs = row[QS]
            qe = row[QE]
            st = row[ST]
            inv = row[INV]
            inv_len = (qe - qs) if inv else 0
            best_jump = best_neg_len = best_id = 0
            best_entry = best_index = None
            if st == "+" or inv:
                best_jump, best_neg_len, best_id, best_entry, best_index = plus_idx.find_best(
                    qs, qe, row[TS] - qs, inv_len, best_jump, best_neg_len, best_id, best_entry, best_index,
                )
            if st == "-" or inv:
                best_jump, best_neg_len, best_id, best_entry, best_index = minus_idx.find_best(
                    qs, qe, row[TE] + qs, inv_len, best_jump, best_neg_len, best_id, best_entry, best_index,
                )
            if best_entry is None:
                block = _Block(target, st, [row], row)
                bid = len(open_blocks)
                open_blocks.append(block)
                if st == "+":
                    plus_idx.add_existing(block, bid)
                else:
                    minus_idx.add_existing(block, bid)
            else:
                best_index.append_to_entry(best_entry, row)
        blocks.extend(open_blocks)
    return blocks


def attach_window_rows(blocks, window_rows):
    """Window rows may extend existing native arms, never mint a new arm."""
    if not window_rows or not blocks:
        return
    indices = {}
    for bid, block in enumerate(blocks):
        pair = indices.get(block.t)
        if pair is None:
            pair = (_StrandChainIndex(True), _StrandChainIndex(False))
            indices[block.t] = pair
        (pair[0] if block.strand == "+" else pair[1]).add_existing(block, bid)
    for row in sorted(window_rows, key=_WINDOW_ROW_KEY):
        pair = indices.get(row[T])
        if pair is None:
            continue
        qs = row[QS]
        qe = row[QE]
        st = row[ST]
        inv = row[INV]
        inv_len = (qe - qs) if inv else 0
        best_jump = best_neg_len = best_id = 0
        best_entry = best_index = None
        if st == "+" or inv:
            best_jump, best_neg_len, best_id, best_entry, best_index = pair[0].find_best(
                qs, qe, row[TS] - qs, inv_len, best_jump, best_neg_len, best_id, best_entry, best_index,
            )
        if st == "-" or inv:
            best_jump, best_neg_len, best_id, best_entry, best_index = pair[1].find_best(
                qs, qe, row[TE] + qs, inv_len, best_jump, best_neg_len, best_id, best_entry, best_index,
            )
        if best_entry is not None:
            best_index.append_to_entry(best_entry, row)


def _identity_merged(rows, merged_region):
    index = _SpanIndex(merged_region, already_merged=True)
    total = weight = 0
    for row in rows:
        w = index.overlap(row[QS], row[QE])
        if w > 0:
            total += w * row[ID]
            weight += w
    return (total // weight) if weight else 0


def _identity(rows, region=None):
    if region is None:
        total = weight = 0
        for row in rows:
            w = row[QE] - row[QS]
            if w > 0:
                total += w * row[ID]
                weight += w
        return (total // weight) if weight else 0
    index = _SpanIndex(region)
    total = weight = 0
    for row in rows:
        w = index.overlap(row[QS], row[QE])
        if w > 0:
            total += w * row[ID]
            weight += w
    return (total // weight) if weight else 0


def _arm_identity_in_region(arm, region):
    if len(region) == 1:
        rlo, rhi = region[0]
        if rlo <= arm.q_lo and arm.q_hi <= rhi:
            return arm.identity
        total = weight = 0
        for row in arm.rows:
            lo = row[QS]
            hi = row[QE]
            if lo < rlo:
                lo = rlo
            if hi > rhi:
                hi = rhi
            if hi > lo:
                w = hi - lo
                total += w * row[ID]
                weight += w
        return (total // weight) if weight else 0
    if len(region) == len(arm.intervals) and tuple(region) == arm.intervals:
        return arm.identity
    return _identity_merged(arm.rows, region)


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
    rows = block.rows
    if len(rows) == 1:
        r = rows[0]
        qs, qe = r[QS], r[QE]
        return Arm(
            block.t, block.strand, ((qs, qe),), (r,), qe - qs,
            r[ID] if qe > qs else 0, qs, qe, r[TS], r[TE], r[WIN],
        )
    ivs = []
    total_id = weight = 0
    r_lo = rows[0][TS]
    r_hi = rows[0][TE]
    win_only = True
    for r in rows:
        qs, qe = r[QS], r[QE]
        ivs.append((qs, qe))
        w = qe - qs
        if w > 0:
            total_id += w * r[ID]
            weight += w
        ts, te = r[TS], r[TE]
        if ts < r_lo:
            r_lo = ts
        if te > r_hi:
            r_hi = te
        if not r[WIN]:
            win_only = False
    intervals = tuple(merged(ivs))
    support = sum(b - a for a, b in intervals)
    return Arm(
        block.t, block.strand, intervals, tuple(rows), support,
        (total_id // weight) if weight else 0,
        intervals[0][0], intervals[-1][1], r_lo, r_hi, win_only,
    )


def _rank(arm):
    return (-arm.support, -arm.identity, arm.t, arm.q_lo, arm.strand)


def _compete(arms, shadows, multipart):
    """Paired-identity competition on shared query bases across chromosomes."""
    margin = int(COMP_ID_MARGIN * PPM)
    ties = []
    n_arms = len(arms)
    if n_arms > 1:
        is_sorted = n_arms > 16
        ordered = (
            sorted(enumerate(arms), key=lambda item: (item[1].q_lo, item[1].q_hi))
            if is_sorted
            else list(enumerate(arms))
        )
        raw_ties = []
        for i in range(n_arms - 1):
            ia, a = ordered[i]
            a_lo, a_hi, a_t, a_sup = a.q_lo, a.q_hi, a.t, a.support
            for j in range(i + 1, n_arms):
                ib, b = ordered[j]
                if is_sorted and b.q_lo >= a_hi:
                    break
                if a_t == b.t:
                    continue
                need = CO_MAPPING_OVERLAP * (a_sup if a_sup < b.support else b.support)
                ov_hi = a_hi if a_hi < b.q_hi else b.q_hi
                ov_lo = a_lo if a_lo > b.q_lo else b.q_lo
                if ov_hi - ov_lo < need:
                    continue
                region = _intersection(a.intervals, b.intervals)
                if not region:
                    continue
                shared = sum(hi - lo for lo, hi in region)
                if shared <= 0 or shared < need:
                    continue
                ida = _arm_identity_in_region(a, region)
                idb = _arm_identity_in_region(b, region)
                if ida - idb > margin:
                    b.status = "beaten"
                elif idb - ida > margin:
                    a.status = "beaten"
                else:
                    raw_ties.append((ia, ib, a, b) if ia < ib else (ib, ia, b, a))
        if raw_ties:
            if is_sorted:
                raw_ties.sort(key=itemgetter(0, 1))
            ties = [(a, b) for _, _, a, b in raw_ties]
    if multipart and shadows and arms:
        # A multi-part index only knows MAPQ within each part: an untrusted
        # row of comparable identity on another chromosome is a cross-part
        # repeat, so the region abstains instead of trusting the MAPQ.
        shadows_desc = sorted(shadows, key=lambda s: -s.support)
        for arm in arms:
            need = CO_MAPPING_OVERLAP * arm.support
            a_lo, a_hi, a_t = arm.q_lo, arm.q_hi, arm.t
            for shadow in shadows_desc:
                if shadow.support < need:
                    break
                if shadow.t == a_t:
                    continue
                ov_hi = a_hi if a_hi < shadow.q_hi else shadow.q_hi
                ov_lo = a_lo if a_lo > shadow.q_lo else shadow.q_lo
                if ov_hi - ov_lo < need:
                    continue
                region = _intersection(arm.intervals, shadow.intervals)
                if not region:
                    continue
                shared = sum(hi - lo for lo, hi in region)
                if shared and shared >= need:
                    if _arm_identity_in_region(shadow, region) >= _arm_identity_in_region(arm, region) - margin:
                        arm.status = "shadowed"
                        break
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


def _place_contig_target(rows, length, *, trusted_only=False):
    """Exact target chromosome selected by ``place_contig`` without collinear block merging."""
    by_target = defaultdict(list)
    by_target_strand = defaultdict(lambda: defaultdict(list))
    for r in rows:
        if not trusted_only:
            mq = r[MQ]
            if not ((10 <= mq < 255) or (mq == 255 and r[WIN])):
                continue
        iv = (r[QS], r[QE])
        t = r[T]
        by_target[t].append(iv)
        by_target_strand[t][r[ST]].append(iv)
    if not by_target:
        return None
    best_target = -1
    winner = None
    tie = False
    for t, ivs in by_target.items():
        score = union_bp(ivs)
        if score > best_target:
            best_target = score
            winner = t
            tie = False
        elif score == best_target:
            tie = True
    if tie or 2 * best_target <= length:
        return None
    best_strand = -1
    strand_tie = False
    for ivs in by_target_strand[winner].values():
        score = union_bp(ivs)
        if score > best_strand:
            best_strand = score
            strand_tie = False
        elif score == best_strand:
            strand_tie = True
    if strand_tie:
        return None
    return winner


def mount_targets(rows, length, cuts=(), *, _trusted_only=False):
    """Exactly ``place_contig`` per certified arm (query clipping only decides the target)."""
    if not rows:
        return []
    targets = set()
    if cuts:
        trusted_rows = rows if _trusted_only else [r for r in rows if (10 <= r[MQ] < 255) or (r[MQ] == 255 and r[WIN])]
        if not trusted_rows:
            return []
        for arm in certified_arms(length, list(cuts)):
            a_start, a_end = arm.start, arm.end
            clipped = []
            for r in trusted_rows:
                qs = r[QS] if r[QS] > a_start else a_start
                qe = r[QE] if r[QE] < a_end else a_end
                if qs < qe:
                    clipped.append((qs, qe, r[ST], r[T], r[TS], r[TE], r[MQ], r[WIN]))
            located = _place_contig_target(clipped, a_end - a_start, trusted_only=True)
            if located is not None:
                targets.add(located)
    else:
        located = _place_contig_target(rows, length, trusted_only=_trusted_only)
        if located is not None:
            targets.add(located)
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
    starts_at = defaultdict(list)
    ends_at = defaultdict(list)
    coord_set = {0, n}
    for i, locus in enumerate(loci):
        for a, b in locus["intervals"]:
            coord_set.add(a)
            coord_set.add(b)
            if a < b:
                starts_at[a].append(i)
                ends_at[b].append(i)
    events = sorted(coord_set)
    active = set()
    runs = []
    for k in range(len(events) - 1):
        lo = events[k]
        hi = events[k + 1]
        if lo in ends_at:
            for idx in ends_at[lo]:
                active.discard(idx)
        if lo in starts_at:
            for idx in starts_at[lo]:
                active.add(idx)
        if lo >= hi:
            continue
        n_act = len(active)
        label = next(iter(active)) if n_act == 1 else (None if n_act == 0 else -1)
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
    owned_idx = 0
    n_owned = len(owned)
    for zlo, zhi in zone_edges:
        while owned_idx < n_owned and owned[owned_idx][0] < zlo:
            owned_idx += 1
        first_run = None
        last_run = None
        scan = owned_idx
        while scan < n_owned and owned[scan][1] <= zhi:
            if first_run is None:
                first_run = owned[scan]
            last_run = owned[scan]
            scan += 1
        owned_idx = scan
        if first_run is None:
            continue
        owner = first_run[2]
        clo, chi = first_run[0], last_run[1]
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


def _build_pruned_shadows(untrusted_rows, live):
    """Build only shadow arms on chromosomes capable of meeting CO_MAPPING_OVERLAP for some live arm."""
    if not untrusted_rows or not live:
        return []
    by_chr = defaultdict(list)
    for r in untrusted_rows:
        by_chr[r[T]].append(r)
    shadows = []
    for chrom, c_rows in by_chr.items():
        min_other = None
        for arm in live:
            if arm.t != chrom:
                if min_other is None or arm.support < min_other:
                    min_other = arm.support
        if min_other is None:
            continue
        need = CO_MAPPING_OVERLAP * min_other
        raw_bp = 0
        for r in c_rows:
            raw_bp += r[QE] - r[QS]
        if raw_bp < need:
            continue
        if union_bp((r[QS], r[QE]) for r in c_rows) < need:
            continue
        for block in chain_blocks(c_rows):
            b_raw = 0
            for r in block.rows:
                b_raw += r[QE] - r[QS]
            if b_raw < need:
                continue
            shadow = _arm(block)
            if shadow.support >= need:
                shadows.append(shadow)
    return shadows


def classify_contig(dataset, contig, length, rows, *, multipart=False, cuts=()):
    if not rows:
        return LocalityProfile(dataset, contig, length, "unaligned", [], [], [], [], [], [], {})
    rows = sorted(rows, key=_ROW_ORDER_KEY)
    hit_chrs = sorted({r[T] for r in rows})
    trusted = []
    native = []
    window_trusted = []
    untrusted_native = [] if multipart else None
    for r in rows:
        mq = r[MQ]
        win = r[WIN]
        if (10 <= mq < 255) or (mq == 255 and win):
            trusted.append(r)
            if win:
                window_trusted.append(r)
            else:
                native.append(r)
        elif multipart and not win:
            untrusted_native.append(r)
    mount = mount_targets(trusted, length, cuts, _trusted_only=True)
    if native:
        blocks = chain_blocks(native)
        if window_trusted:
            attach_window_rows(blocks, window_trusted)
    else:
        blocks = chain_blocks(trusted)
    arms = sorted((_arm(b) for b in blocks), key=_rank)
    # Duplicate same-chromosome alignments of one locus are absorbed by the larger.
    survivors_by_chr = defaultdict(list)
    for a in arms:
        need = CO_MAPPING_OVERLAP * a.support
        a_lo, a_hi = a.q_lo, a.q_hi
        absorbed = False
        for b in survivors_by_chr[a.t]:
            ov_hi = a_hi if a_hi < b.q_hi else b.q_hi
            ov_lo = a_lo if a_lo > b.q_lo else b.q_lo
            if (need <= 0 or ov_hi - ov_lo >= need) and _intersect_bp(a.intervals, b.intervals) >= need:
                a.status = "absorbed"
                absorbed = True
                break
        if not absorbed:
            survivors_by_chr[a.t].append(a)
    live = [a for a in arms if a.status == "survivor"]
    shadows = _build_pruned_shadows(untrusted_native, live) if multipart else []
    groups = _compete(live, shadows, multipart)
    survivors = sorted((a for a in live if a.status == "survivor"), key=_rank)
    cls = None
    if not survivors or survivors[0].support < MIN_PRIMARY_ARM_BP:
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


def _unlocalized_contig(cls):
    reason = "repeat_abstained" if cls == "short_or_repeat_abstain" else "reference_absent"
    return IntervalDecision("fallback", reason, cls, False)


def group_targets(summary, length, coverage_percent):
    """v2 group rule (shared with adaptive screening): eligible+threshold, plus the mount."""
    out = {}
    for chrom, s in summary.items():
        if s.get("mount") or (s.get("eligible") and (s["support_bp"] * 100.0) / max(length, 1) >= coverage_percent):
            out[chrom] = s
    return out


def _same_axis_overlap(c, lo, hi, target):
    """Distinguish overlapping ownership from a gap, flip or reference jump.

    Arm hulls alone can hide holes. Require two actual exclusive owners on
    opposite sides, each continuously covering the entire disputed interval.
    Even a discarded foreign arm touching either boundary is a veto.
    """
    if lo >= hi:
        return False

    def touches(a):
        return a['q_lo'] <= hi and lo <= a['q_hi']

    arms = [a for a in c['arms'] if touches(a)]
    if (len(arms) != 2 or any(a['target'] != target or a['window_only'] for a in arms)
            or any(a['target'] != target and touches(a) for a in c['others'])):
        return False
    left, right = sorted(arms, key=lambda a: a['q_lo'])
    if not (left['q_lo'] < lo == right['q_lo'] < left['q_hi'] == hi < right['q_hi']
            and left['strand'] == right['strand'] in ('+', '-')):
        return False
    owners = [locus for locus in c['loci'] if locus['kind'] == 'exclusive'
              and locus['chrs'] == [target] and any(a <= lo and hi <= b for a, b in locus['intervals'])]
    if not (len(owners) == 2 and any(b == lo for o in owners for _, b in o['cores'])
            and any(a == hi for o in owners for a, _ in o['cores'])):
        return False
    if left['strand'] == '-':
        left, right = right, left
    # Same jump bound as the chain kernel, but permit a large query overlap.
    return (left['r_lo'] < right['r_lo'] and left['r_hi'] < right['r_hi']
            and abs(right['r_lo'] - left['r_hi'] + (hi - lo)) <= JUMP_FLOOR)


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
            return _unlocalized_contig(c["cls"])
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
            return _unlocalized_contig(c["cls"])
        overlap = False
        for lo, hi in c["junctions"]:
            crossing = (used_lo < hi and lo < used_hi) if lo < hi else (used_lo < lo < used_hi)
            if crossing:
                if overlap or role not in ('addition', 'guide') or not _same_axis_overlap(c, lo, hi, target_chr):
                    return IntervalDecision("rejected", "donor_crosses_suspected_junction", c["cls"], True)
                overlap = True
        # Partial overlap is not an unlocalized tail. Check all foreign cores
        # before accepting a target core, independent of their ordering.
        for locus in c["loci"]:
            if (locus["kind"] == "exclusive" and target_chr not in locus["chrs"]
                    and any(used_lo < hi and lo < used_hi for lo, hi in locus["cores"])):
                return IntervalDecision("rejected", "donor_in_foreign_arm", c["cls"], True)
        if overlap:
            return IntervalDecision("needs_proof", "same_axis_overlap_without_proof", c["cls"], True)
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
                    return IntervalDecision("fallback", "foreign_co_mapping_locus", c["cls"], True)
        return IntervalDecision("fallback", "unlocalized_interval", c["cls"], True)

    def terminal_overhang(self, candidate, target_chr, decisions, fallback):
        """Resolve a terminal fallback only AFTER the full relied hull passed all vetoes."""
        used = _pair(candidate, "used_source_start", "used_source_end")
        extract = _pair(candidate, "extract_source_start", "extract_source_end")
        if not used or not extract:  # preliminary screen has no splice yet
            return fallback
        if not fallback.localized:
            return IntervalDecision("rejected", "terminal_donor_not_localized", fallback.cls, False)
        if decisions[used].reason == "foreign_co_mapping_locus":
            return IntervalDecision("rejected", "ambiguous_assignment_single_terminal_anchor", fallback.cls, True)
        if decisions[used].reason != "unlocalized_interval":
            return fallback

        # Forward-source coordinates: the outer tip and extract must share
        # exactly one endpoint. Never borrow support from the wider screen hull.
        end, orientation = candidate.get("terminal"), candidate.get("orientation")
        if (end, orientation) in (("5prime", "+"), ("3prime", "-")) and extract[0] == used[0] < used[1] < extract[1]:
            lo, hi = used[1], extract[1]
        elif (end, orientation) in (("3prime", "+"), ("5prime", "-")) and extract[0] < used[0] < used[1] == extract[1]:
            lo, hi = extract[0], used[0]
        else:
            return IntervalDecision("rejected", "invalid_terminal_overhang", fallback.cls, True)

        profile = self.profiles[candidate["source_dataset"], candidate["source_contig"]]
        anchored = False
        ambiguous = False
        for locus in profile["loci"]:
            # As for a contained terminal interval, a minority or shared arm
            # cannot be promoted by just one flank, even with a perfect splice.
            if (locus["kind"] != "exclusive" or locus["chrs"] != [target_chr]
                    or "minor" in locus["roles"]):
                if any(a < extract[1] and extract[0] < b for a, b in locus["cores"]):
                    return IntervalDecision("rejected", "ambiguous_assignment_single_terminal_anchor", fallback.cls, True)
                ambiguous = True
            elif any(a < hi and lo < b for a, b in locus["cores"]):
                anchored = True
        if anchored:
            return IntervalDecision("allowed", TERMINAL_OVERHANG, fallback.cls, True)
        if ambiguous or not profile["loci"]:
            return IntervalDecision("rejected", "ambiguous_assignment_single_terminal_anchor", fallback.cls, True)
        return fallback  # a single-axis donor can still supply an independent flank proof


def build_document(profiles, axes, datasets):
    return dict(
        schema=SCHEMA,
        kernel=KERNEL,
        parameters=PARAMETERS,
        axes=list(axes),
        datasets={ds: datasets[ds] for ds in sorted(datasets)},
        contigs=[
            profiles[key].doc() if hasattr(profiles[key], "doc") else profiles[key]
            for key in sorted(profiles)
        ],
    )


def _parse_positive_int(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 1 else None


def _available_cpus():
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        return max(1, os.cpu_count() or 1)


def _resolve_workers(threads=None):
    avail = _available_cpus()
    if threads is not None:
        parsed = _parse_positive_int(threads)
        return max(1, min(parsed or 1, avail, MAX_WORKERS))
    for env_name in ("GPM_TASK_THREADS", "GPM_RUN_THREADS"):
        parsed = _parse_positive_int(os.environ.get(env_name))
        if parsed is not None:
            return max(1, min(parsed, avail, MAX_WORKERS))
    return 1


def _headroom_worker_cap(requested):
    """Bound spawned worker count using live cgroup/host headroom (256 MiB per worker)."""
    if requested < 2:
        return requested
    try:
        from . import job_headroom
        try:
            from long_cigar_recovery.ordinary_resource_grant import cgroup_envelopes
        except ModuleNotFoundError:
            from ..long_cigar_recovery.ordinary_resource_grant import cgroup_envelopes
        room, _ = job_headroom.live_headroom(*cgroup_envelopes())
        if room is None:
            if any(
                k in os.environ
                for k in ("CCS_JOB_ID", "GPM_JOB_MEMORY_PROBE", "SLURM_JOB_ID", "LSB_JOBID", "PBS_JOBID")
            ):
                return 1
            room = job_headroom.host_available()
    except Exception:
        return 1
    if room is None or room < WORKER_RESERVE_BYTES:
        return 1
    return max(1, min(requested, room // WORKER_RESERVE_BYTES))


def _classify_contig_batch(batch):
    return [
        (q, classify_contig(ds, q, length, q_rows, multipart=multipart, cuts=cuts).doc())
        for ds, q, length, q_rows, multipart, cuts in batch
    ]


def _stream_paf_rows(path, expected, axis_set, axis_lengths, ds, *, compute_digest=False, subset_only=False):
    """Stream one PAF file with pre-filtering, interned names, and optional exact SHA-256."""
    rows = defaultdict(list)
    observed = set()
    expected_b = {q.encode("utf-8"): (q, n) for q, n in expected.items()}
    if axis_set is not None:
        axis_b = {
            t.encode("utf-8"): (t, axis_lengths[t] if axis_lengths is not None else None)
            for t in axis_set
        }
        axis_cache = None
    else:
        axis_b = None
        axis_cache = {}
    strand_map = _STRAND_BYTES
    hasher = sha256() if compute_digest else None

    def process_line(raw):
        if not raw:
            return
        b0 = raw[0]
        if b0 == 35:
            return
        if b0 <= 32 and not raw.strip():
            return
        if subset_only:
            tab0 = raw.find(b"\t")
            if tab0 < 0:
                return
            q_info = expected_b.get(raw[:tab0])
            if q_info is None:
                return
            fields = raw.split(b"\t", 12)
            if len(fields) < 12:
                raise LocalityError("PAF requires twelve mandatory columns")
        else:
            fields = raw.split(b"\t", 12)
            if len(fields) < 12:
                raise LocalityError("PAF requires twelve mandatory columns")
            q_info = expected_b.get(fields[0])
            if q_info is None:
                return
        if axis_b is not None:
            t_info = axis_b.get(fields[5])
            if t_info is None:
                return
            t, expected_tl = t_info
        else:
            tb = fields[5]
            t = axis_cache.get(tb)
            if t is None:
                t = tb.decode()
                axis_cache[tb] = t
            expected_tl = None
        q, expected_ql = q_info
        observed.add(t)
        ql = int(fields[1])
        tl = int(fields[6])
        if ql != expected_ql or (expected_tl is not None and tl != expected_tl):
            raise LocalityError(f"PAF length differs from FASTA: {ds}:{q} vs {t}")
        st = strand_map.get(fields[4])
        if st is None:
            return
        qs = int(fields[2])
        qe = int(fields[3])
        if not (0 <= qs < qe <= ql):
            return
        ts = int(fields[7])
        te = int(fields[8])
        matches = int(fields[9])
        block = int(fields[10])
        mq = int(fields[11])
        ident = None
        if len(fields) > 12:
            tail = fields[12]
            value = _tag_tail(tail, b"de:f:", b"\tde:f:")
            if value is None:
                value = _tag_tail(tail, b"dv:f:", b"\tdv:f:")
            if value is not None:
                try:
                    ident = 1.0 - float(value)
                except ValueError:
                    ident = None
            tp = _tag_tail(tail, b"tp:A:", b"\ttp:A:")
            inv = tp == b"I"
            window = tail.startswith(b"zw:Z:gpm_window_") or (b"\tzw:Z:gpm_window_" in tail)
        else:
            inv = False
            window = False
        if ident is None:
            ident = matches / block if block > 0 else 0.0
        rows[q].append((
            qs, qe, st, t, ts, te, mq, window, inv, block,
            int(round(max(0.0, min(1.0, ident)) * PPM)),
        ))

    with Path(path).open("rb") as stream:
        if hasher is not None:
            buf = b""
            while True:
                chunk = stream.read(1 << 20)
                if not chunk:
                    break
                hasher.update(chunk)
                lines = (buf + chunk).split(b"\n")
                buf = lines.pop()
                for raw in lines:
                    process_line(raw)
            if buf:
                process_line(buf)
        else:
            for raw in stream:
                process_line(raw)
    return rows, observed, (hasher.hexdigest() if hasher is not None else None)


def _classify_dataset_contigs(ds, expected, rows, multipart, cuts, workers):
    """Classify all contigs of one dataset (serial or deterministic LPT multicore)."""
    profiles = {}
    non_empty = []
    total_rows = 0
    for q, length in expected.items():
        q_rows = rows.get(q)
        if not q_rows:
            profiles[q] = dict(
                dataset=ds, contig=q, length=length, cls="unaligned",
                arms=[], others=[], junctions=[], loci=[], mount=[], hit_chrs=[], summary={},
            )
        else:
            non_empty.append(q)
            total_rows += len(q_rows)
    if not non_empty:
        return profiles

    use_parallel = (
        workers > 1
        and total_rows >= PARALLEL_MIN_ROWS
        and len(non_empty) >= PARALLEL_MIN_CONTIGS
        and not multiprocessing.current_process().daemon
    )
    if use_parallel:
        pool_workers = _headroom_worker_cap(min(workers, len(non_empty)))
        if pool_workers >= 2:
            # LPT scheduling: heaviest contigs first to avoid straggler tails.
            non_empty.sort(key=lambda q: (-len(rows[q]), q))
            target_batch_rows = max(2_000, total_rows // (pool_workers * 4))
            batches = []
            cur_batch = []
            cur_rows = 0
            for q in non_empty:
                q_rows = rows.pop(q)
                n_q = len(q_rows)
                item = (ds, q, expected[q], q_rows, multipart, cuts.get((ds, q), ()))
                if cur_batch and (cur_rows + n_q > target_batch_rows or len(cur_batch) >= 256):
                    batches.append(cur_batch)
                    cur_batch = [item]
                    cur_rows = n_q
                else:
                    cur_batch.append(item)
                    cur_rows += n_q
            if cur_batch:
                batches.append(cur_batch)
            pool_workers = min(pool_workers, len(batches))
            if pool_workers >= 2:
                mp_ctx = multiprocessing.get_context("spawn")
                executor = None
                try:
                    executor = ProcessPoolExecutor(max_workers=pool_workers, mp_context=mp_ctx)
                    for batch_result in executor.map(_classify_contig_batch, batches):
                        for q, doc in batch_result:
                            profiles[q] = doc
                except (OSError, PermissionError, BrokenProcessPool, MemoryError, RuntimeError):
                    if executor is not None:
                        procs = list((getattr(executor, "_processes", None) or {}).values())
                        for proc in procs:
                            try:
                                if proc.is_alive():
                                    proc.kill()
                            except Exception:
                                pass
                        for proc in procs:
                            try:
                                proc.join(timeout=5)
                            except Exception:
                                pass
                finally:
                    if executor is not None:
                        try:
                            executor.shutdown(wait=True, cancel_futures=True)
                        except Exception:
                            pass
            for batch in batches:
                for ds_i, q, length, q_rows, mp_flag, q_cuts in batch:
                    if q not in profiles:
                        profiles[q] = classify_contig(
                            ds_i, q, length, q_rows, multipart=mp_flag, cuts=q_cuts,
                        ).doc()
            return profiles

    for q in sorted(non_empty):
        profiles[q] = classify_contig(
            ds, q, expected[q], rows.pop(q, ()),
            multipart=multipart, cuts=cuts.get((ds, q), ()),
        ).doc()
    return profiles


def build_reference_locality(
    pafs,
    lengths,
    axes,
    *,
    scopes=None,
    cuts=None,
    paf_digests=None,
    threads=None,
    computed_digests_out=None,
):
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
    workers = _resolve_workers(threads)
    profiles = {}
    datasets = {}
    by_dataset = defaultdict(dict)
    for (ds, q), n in lengths.items():
        by_dataset[ds][q] = n
    compute_digest = computed_digests_out is not None
    for ds in sorted(by_dataset):
        expected = by_dataset[ds]
        path = pafs.get(ds)
        if path is not None:
            rows, ds_observed, digest_hex = _stream_paf_rows(
                path, expected, axis_set, axis_lengths, ds, compute_digest=compute_digest,
            )
            observed.update(ds_observed)
            if compute_digest and digest_hex is not None:
                computed_digests_out[ds] = digest_hex
        else:
            rows = defaultdict(list)
        default_parts = _size_parts(sum(axis_lengths.values())) if axis_lengths else 1
        scope = scopes.get(ds) or _scope("unspecified", None, 0, default_parts, None, "no_receipt")
        datasets[ds] = dict(scope=scope, **({"paf_sha256": paf_digests[ds]} if paf_digests and ds in paf_digests else {}))
        ds_profiles = _classify_dataset_contigs(ds, expected, rows, bool(scope["multipart"]), cuts, workers)
        for q, doc in ds_profiles.items():
            profiles[ds, q] = doc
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


def _is_strict_verify():
    try:
        from runtime_verification import strict_verify
    except ModuleNotFoundError:
        try:
            from ..runtime_verification import strict_verify
        except (ImportError, ModuleNotFoundError):
            return os.environ.get("CGAT_STRICT_VERIFY") == "1"
    return strict_verify()


def _lengths_sha256(lengths):
    payload = canonical_json([[ds, q, int(n)] for (ds, q), n in sorted(lengths.items())]).encode("utf-8")
    return sha256(payload).hexdigest()


def _normalize_cuts(cuts):
    if not cuts:
        return []
    out = []
    for (ds, q), edges in sorted(cuts.items()):
        if edges:
            out.append([ds, q, [[int(a), int(b)] for a, b in edges]])
    return out


def locality_cache_path(root):
    from .stage_io import workspace_join

    return workspace_join(Path(root), LOCALITY_CACHE_RELPATH)


def write_locality_cache(root, locality, lengths, axes, paf_digests, scopes, *, cuts=None):
    """Atomically write a hash-bound workspace locality cache under grt/cache/ (skipped in strict mode)."""
    if _is_strict_verify() or axes is None:
        return None
    if not paf_digests or not scopes:
        return None
    try:
        dest = locality_cache_path(root)
    except Exception:
        return None
    if dest.is_symlink():
        return None
    ds_keys = sorted({ds for ds, _ in lengths})
    if any(ds not in paf_digests or ds not in scopes for ds in ds_keys):
        return None
    doc = dict(locality.document)
    doc["datasets"] = {ds: dict(scope=scopes[ds], paf_sha256=paf_digests[ds]) for ds in ds_keys}
    doc_bytes = (canonical_json(doc) + "\n").encode("utf-8")
    doc_sha = sha256(doc_bytes).hexdigest()
    axis_lengths = dict(axes) if isinstance(axes, dict) else None
    envelope = {
        "schema": LOCALITY_CACHE_SCHEMA,
        "kernel": KERNEL,
        "parameters": PARAMETERS,
        "axes": list(axes),
        "axis_lengths": axis_lengths,
        "lengths_sha256": _lengths_sha256(lengths),
        "datasets": {
            ds: {"paf_sha256": paf_digests[ds], "scope": scopes[ds]}
            for ds in ds_keys
        },
        "cuts": _normalize_cuts(cuts),
        "locality_sha256": doc_sha,
        "locality_document": doc,
    }
    tmp_path = None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.tmp.", dir=dest.parent)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                handle.write(canonical_json(envelope) + "\n")
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        os.replace(tmp_path, dest)
        tmp_path = None
        return dest
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return None


def _has_valid_base_cache(root, lengths, digests, scopes):
    """Return True only when an existing cache file is a valid base (cuts == []) cache for current inputs."""
    try:
        path = locality_cache_path(root)
        st = os.lstat(path)
    except Exception:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError, TypeError):
        return False
    if not isinstance(data, dict):
        return False
    if (
        data.get("schema") != LOCALITY_CACHE_SCHEMA
        or data.get("kernel") != KERNEL
        or data.get("parameters") != PARAMETERS
        or data.get("cuts") != []
        or data.get("lengths_sha256") != _lengths_sha256(lengths)
    ):
        return False
    ds_keys = sorted({ds for ds, _ in lengths})
    expected_ds = {ds: {"paf_sha256": digests[ds], "scope": scopes[ds]} for ds in ds_keys}
    if data.get("datasets") != expected_ds:
        return False
    doc = data.get("locality_document")
    expected_loc_sha = data.get("locality_sha256")
    if (
        not isinstance(doc, dict)
        or not isinstance(expected_loc_sha, str)
        or doc.get("schema") != SCHEMA
        or doc.get("kernel") != KERNEL
        or doc.get("parameters") != PARAMETERS
        or not isinstance(doc.get("contigs"), list)
    ):
        return False
    actual_sha = sha256((canonical_json(doc) + "\n").encode("utf-8")).hexdigest()
    return actual_sha == expected_loc_sha


def _load_locality_cache(root, lengths, axes, pafs, digests, scopes, *, cuts=None):
    """Load and cryptographically verify workspace locality cache; return None on any mismatch."""
    if _is_strict_verify() or axes is None:
        return None
    try:
        path = locality_cache_path(root)
    except Exception:
        return None
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    if (
        data.get("schema") != LOCALITY_CACHE_SCHEMA
        or data.get("kernel") != KERNEL
        or data.get("parameters") != PARAMETERS
    ):
        return None
    if data.get("lengths_sha256") != _lengths_sha256(lengths):
        return None
    req_axes = list(axes)
    cached_axes = data.get("axes")
    if (
        not isinstance(cached_axes, list)
        or len(cached_axes) != len(req_axes)
        or set(cached_axes) != set(req_axes)
    ):
        return None
    if isinstance(axes, dict) and data.get("axis_lengths") != dict(axes):
        return None
    ds_keys = sorted({ds for ds, _ in lengths})
    expected_ds = {ds: {"paf_sha256": digests[ds], "scope": scopes[ds]} for ds in ds_keys}
    if data.get("datasets") != expected_ds:
        return None
    doc = data.get("locality_document")
    expected_loc_sha = data.get("locality_sha256")
    if (
        not isinstance(doc, dict)
        or not isinstance(expected_loc_sha, str)
        or doc.get("schema") != SCHEMA
        or doc.get("kernel") != KERNEL
        or doc.get("parameters") != PARAMETERS
        or not isinstance(doc.get("contigs"), list)
    ):
        return None
    expected_keys = sorted(lengths.keys())
    try:
        doc_keys = [(c["dataset"], c["contig"]) for c in doc["contigs"]]
    except (KeyError, TypeError):
        return None
    if doc_keys != expected_keys:
        return None

    cached_cuts = data.get("cuts")
    req_cuts = _normalize_cuts(cuts)
    expected_doc_datasets = {ds: dict(scope=scopes[ds], paf_sha256=digests[ds]) for ds in ds_keys}

    if cached_cuts == req_cuts and doc.get("axes") == req_axes and doc.get("datasets") == expected_doc_datasets:
        try:
            locality = ReferenceLocality(doc)
        except (ValueError, LocalityError):
            return None
        if locality.digest != expected_loc_sha:
            return None
        return locality

    actual_cached_sha = sha256((canonical_json(doc) + "\n").encode("utf-8")).hexdigest()
    if actual_cached_sha != expected_loc_sha:
        return None

    if cached_cuts == req_cuts:
        doc = dict(doc)
        doc["axes"] = req_axes
        doc["datasets"] = expected_doc_datasets
        try:
            return ReferenceLocality(doc)
        except (ValueError, LocalityError):
            return None

    if cached_cuts == [] and req_cuts:
        cut_by_ds = defaultdict(dict)
        cut_edges = {}
        for ds, q, edges in req_cuts:
            if (ds, q) in lengths:
                cut_by_ds[ds][q] = lengths[ds, q]
                cut_edges[(ds, q)] = [tuple(e) for e in edges]
        updated = {}
        axis_set = set(req_axes)
        axis_lengths = dict(axes) if isinstance(axes, dict) else None
        for ds in sorted(cut_by_ds):
            sub_expected = cut_by_ds[ds]
            sub_rows, _, _ = _stream_paf_rows(
                pafs[ds], sub_expected, axis_set, axis_lengths, ds, subset_only=True,
            )
            multipart = bool(scopes[ds]["multipart"])
            for q in sorted(sub_expected):
                updated[(ds, q)] = classify_contig(
                    ds, q, sub_expected[q], sub_rows.pop(q, ()),
                    multipart=multipart, cuts=cut_edges[(ds, q)],
                ).doc()
        doc = dict(doc)
        doc["axes"] = req_axes
        doc["datasets"] = expected_doc_datasets
        if updated:
            doc["contigs"] = [
                updated.get((c["dataset"], c["contig"]), c) for c in doc["contigs"]
            ]
        try:
            return ReferenceLocality(doc)
        except (ValueError, LocalityError):
            return None

    return None


def workspace_locality(root, lengths, axes, inputs, *, cuts=None, threads=None):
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

    cached = _load_locality_cache(root, lengths, axes, pafs, digests, scopes, cuts=cuts)
    if cached is not None:
        return cached

    locality = build_reference_locality(
        pafs, lengths, axes, scopes=scopes, cuts=cuts, paf_digests=digests, threads=threads,
    )
    if not _is_strict_verify():
        # Populate reusable base cache on miss; only preserve an existing cache
        # when it is a valid base (cuts == []) cache for current (lengths, digests, scopes).
        if not _normalize_cuts(cuts):
            write_locality_cache(root, locality, lengths, axes, digests, scopes, cuts=None)
        elif not _has_valid_base_cache(root, lengths, digests, scopes):
            write_locality_cache(root, locality, lengths, axes, digests, scopes, cuts=cuts)
    return locality


def _pair(candidate, lo_key, hi_key):
    lo, hi = candidate.get(lo_key), candidate.get(hi_key)
    if lo in (None, "") or hi in (None, ""):
        return None
    return int(lo) - 1, int(hi)


def relied_intervals(candidate):
    """Forward-source half-open spans, including the complete supporting hull first."""
    used = _pair(candidate, "used_source_start", "used_source_end") or _pair(candidate, "source_start", "source_end")
    extract = _pair(candidate, "extract_source_start", "extract_source_end")
    pairs = [p for p in (used, extract) if p is not None]
    anchor = candidate.get("anchor_source_interval")
    if anchor is not None:
        # member_source_interval already normalized reverse members, 1-based closed.
        if not isinstance(anchor, (tuple, list)) or len(anchor) != 2:
            raise LocalityError("invalid donor anchor source interval")
        pairs.append((int(anchor[0]) - 1, int(anchor[1])))
    if not pairs:
        return ()
    hull = min(p[0] for p in pairs), max(p[1] for p in pairs)
    return tuple(dict.fromkeys((hull, *pairs)))


def relied_interval(candidate):
    return next(iter(relied_intervals(candidate)), None)
