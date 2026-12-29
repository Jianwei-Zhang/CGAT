"""Experimental whole-library routing; shadow never changes the evidence pool."""

from array import array
from bisect import bisect_left, bisect_right
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import lru_cache
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
from statistics import median
import struct
import subprocess
import sys
import tempfile

from FamilyTools import content_hash, file_stat_identity_from_stat, strict_hashing
from ReadStore import FaiReadStore, _header as _store_header, _strip_eol as _store_strip_eol, identity as _store_identity, iter_fasta_range

SCHEMA = "degap.read-subtraction.v1"
BIN = 10_000
TERMINAL_SAFE_DIST = 200_000
EXPECTED_TAG_TYPES = {"tp": "A", "s1": "i", "s2": "i", "dv": "f", "cm": "i", "rl": "i"}
_EXPECTED_TAG_TYPES_B = {b"tp": b"A", b"s1": b"i", b"s2": b"i", b"dv": b"f", b"cm": b"i", b"rl": b"i"}
_VALID_TAG_TYPES_B = frozenset((b"i", b"f", b"A", b"Z", b"H", b"B"))
_N_RUN_RE = re.compile(rb"[Nn]+")
_WS_RE = re.compile(rb"\s")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_FILTER_NUM_RE = re.compile(r"^(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?$")
_FAST_VERIFY_FULL_HASH_MAX_BYTES = 64 << 20
_MAX_SAFE_S1 = (1 << 62) - 1
_PRIM_OK = 0
_PRIM_CLIPPED = 1
_PRIM_INDEL = 2
_PRIM_MAPQ = 3
_PRIM_CHAIN = 4
_PRIM_DIVERGENCE = 5
_PRIM_CHR_END = 6
_PRIM_GAP = 7
_PRIM_DEPTH = 8
_PRIM_TARGET_FLANK = 9
_PRIM_REASONS = (
    "interior",
    "clipped",
    "indel",
    "mapq",
    "chain_competition",
    "divergence",
    "chromosome_end",
    "gap",
    "depth",
    "target_flank",
)
FLANK_WINDOW_BP = 20_000
MAX_FLANK_HITS = 64
MAX_FLANK_MAP_HITS = 32
_RC_TABLE = bytes.maketrans(b"ACGTNacgtn", b"TGCANtgcan")
_FLAG_SEEN = 1
_FLAG_BAD_COORD = 2
_FLAG_SPLIT_OR_AMBIG = 4
_FLAG_BAD_TAG = 8
_FLAG_SEC_BAD_S1 = 16
_FLAG_TERM_HIT = 32
_FLAG_LOW_MAPQ_OR_CHAIN = 64


def targets(path):
    lengths, gaps = {}, {}
    # A chromosome may occupy a single unwrapped line. Do not allocate it.
    name = None
    beginning = True
    with open(path, "rb") as stream:
        while block := stream.readline(1 << 20):
            if beginning and block.startswith(b">"):
                if not block.endswith(b"\n") and len(block) == 1 << 20:
                    raise ValueError("Oversized reference header")
                name = block[1:].split()[0].decode()
                if name in lengths:
                    raise ValueError("Duplicate baseline target: " + name)
                lengths[name], gaps[name] = 0, []
            else:
                seq = block.rstrip(b"\r\n")
                if name is None or _WS_RE.search(seq):
                    raise ValueError("Invalid baseline FASTA")
                if b"N" in seq or b"n" in seq:
                    pos = lengths[name]
                    for match in _N_RUN_RE.finditer(seq):
                        lo, hi = pos + match.start(), pos + match.end()
                        if gaps[name] and gaps[name][-1][1] == lo:
                            lo = gaps[name].pop()[0]
                        gaps[name].append((lo, hi))
                lengths[name] += len(seq)
            beginning = block.endswith(b"\n")
    if not lengths:
        raise ValueError("Empty baseline")
    return lengths, gaps


def _rc_bytes(seq):
    return seq.translate(_RC_TABLE)[::-1]


def _read_flank_window(path, side, window_bp=FLANK_WINDOW_BP):
    """Stream only the gap-facing terminal window of a single-record flank FASTA."""
    if side not in ("left", "right"):
        raise ValueError("Invalid flank side: " + repr(side))
    if not _is_exact_int(window_bp) or window_bp <= 0:
        raise ValueError("window_bp must be a positive integer")
    headers = 0
    buf = bytearray()
    total_len = 0
    beginning = True
    with open(path, "rb") as stream:
        while block := stream.readline(1 << 20):
            if beginning and block.startswith(b">"):
                headers += 1
                if headers > 1:
                    raise ValueError("Expected single-record flank FASTA: " + str(path))
            else:
                seq = block.rstrip(b"\r\n")
                if not seq:
                    beginning = block.endswith(b"\n")
                    continue
                if headers != 1 or _WS_RE.search(seq):
                    raise ValueError("Invalid flank FASTA: " + str(path))
                total_len += len(seq)
                if side == "right":
                    if len(buf) < window_bp:
                        need = window_bp - len(buf)
                        buf.extend(seq[:need].upper())
                else:
                    up = seq.upper()
                    if len(up) >= window_bp:
                        buf = bytearray(up[-window_bp:])
                    else:
                        buf.extend(up)
                        if len(buf) > window_bp:
                            del buf[: len(buf) - window_bp]
            beginning = block.endswith(b"\n")
    if headers != 1 or total_len == 0:
        raise ValueError("Empty or invalid flank FASTA: " + str(path))
    raw = bytes(buf)
    if side == "left":
        trimmed = raw.rstrip(b"N")
        return trimmed, len(raw) - len(trimmed)
    trimmed = raw.lstrip(b"N")
    return trimmed, len(raw) - len(trimmed)


def _exact_flank_hits(baseline, flank_windows, baseline_lengths):
    """Streaming O(1)-memory exact C-level bytes.find() scan for gap-facing flank windows."""
    queries = []
    for side, (seq, pad_n) in flank_windows.items():
        if not seq:
            continue
        queries.append((side, "+", seq, pad_n))
        queries.append((side, "-", _rc_bytes(seq), pad_n))
    hits = {side: set() for side in flank_windows}
    if not queries:
        return hits
    max_qlen = max(len(q) for _, _, q, _ in queries)
    overlap = max(0, max_qlen - 1)
    chunk_bytes = max(4 << 20, max_qlen * 4)

    def scan_chunk(chrom, buf, chrom_pos, tail_len):
        tl = baseline_lengths[chrom]
        data = bytes(buf)
        for side, strand, q, pad_n in queries:
            if len(hits[side]) >= MAX_FLANK_HITS:
                continue
            qlen = len(q)
            pos = data.find(q, max(0, tail_len - qlen + 1))
            while pos != -1:
                h_start = chrom_pos + pos
                h_end = h_start + qlen
                if (side == "left" and strand == "+") or (side == "right" and strand == "-"):
                    lo, hi = h_end, min(tl, h_end + pad_n)
                else:
                    lo, hi = max(0, h_start - pad_n), h_start
                hits[side].add((chrom, lo, hi))
                if len(hits[side]) >= MAX_FLANK_HITS:
                    break
                pos = data.find(q, pos + 1)

    name = None
    buf = bytearray()
    chrom_pos = 0
    tail_len = 0
    beginning = True
    with open(baseline, "rb") as stream:
        while block := stream.readline(1 << 20):
            if beginning and block.startswith(b">"):
                if name is not None and buf:
                    scan_chunk(name, buf, chrom_pos, tail_len)
                name = block[1:].split()[0].decode()
                buf = bytearray()
                chrom_pos = 0
                tail_len = 0
            else:
                seq = block.rstrip(b"\r\n")
                if name is None or _WS_RE.search(seq):
                    raise ValueError("Invalid baseline FASTA")
                if seq:
                    buf.extend(seq.upper())
                    if len(buf) >= chunk_bytes:
                        scan_chunk(name, buf, chrom_pos, tail_len)
                        keep = min(len(buf), overlap)
                        chrom_pos += len(buf) - keep
                        buf = bytearray(buf[-keep:]) if keep else bytearray()
                        tail_len = keep
            beginning = block.endswith(b"\n")
    if name is not None and buf:
        scan_chunk(name, buf, chrom_pos, tail_len)
    return hits


def _map_flank_hits(baseline, unmatched_windows, baseline_lengths, *, threads=1, mapper=None):
    """Lightweight minimap2 fallback for flanks edited/diverged relative to baseline."""
    hits = {side: set() for side in unmatched_windows}
    active = {side: pair for side, pair in unmatched_windows.items() if pair[0]}
    if not active:
        return hits
    exe = mapper or shutil.which("minimap2")
    if not exe:
        return hits
    queries_by_name = {f"flank_{side}": (side, seq, pad_n) for side, (seq, pad_n) in active.items()}
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        qfa = tmp_dir / "flanks.fa"
        with qfa.open("wb") as out:
            for qname, (_, seq, _) in queries_by_name.items():
                out.write(b">" + qname.encode("ascii") + b"\n" + seq + b"\n")
        paf_file = tmp_dir / "flanks.paf"
        argv = [
            exe,
            "-x",
            "asm20",
            "--secondary=yes",
            "-N",
            "20",
            "-I",
            str(max(8, math.ceil(Path(baseline).stat().st_size / 1e9) + 1)) + "G",
            "-t",
            str(max(1, int(threads))),
            str(baseline),
            str(qfa),
        ]
        with paf_file.open("wb") as out, (tmp_dir / "flanks.log").open("wb") as err:
            subprocess.run(argv, stdout=out, stderr=err, check=True)
        by_side = {side: [] for side in active}
        for r in paf(paf_file):
            spec = queries_by_name.get(r["q"])
            if spec is None:
                continue
            side, seq, pad_n = spec
            if r["ql"] != len(seq) or not _valid(r, baseline_lengths):
                continue
            aligned_q = r["qe"] - r["qs"]
            if aligned_q < min(500, max(1, r["ql"] // 2)):
                continue
            s1 = r["tags"].get("s1")
            score = s1 if (_is_exact_int(s1) and s1 > 0) else aligned_q
            by_side[side].append((score, _record_tp(r) == "P", r, pad_n))
        for side, items in by_side.items():
            if not items:
                continue
            best = max(score for score, _, _, _ in items)
            kept = [
                (score, r, pad_n)
                for score, is_prim, r, pad_n in items
                if is_prim or score >= 0.80 * best
            ]
            kept.sort(key=lambda item: (-item[0], item[1]["t"], item[1]["ts"], item[1]["te"], item[1]["strand"]))
            for _, r, pad_n in kept[:MAX_FLANK_MAP_HITS]:
                t = r["t"]
                tl = baseline_lengths[t]
                if side == "left":
                    unaligned = (r["ql"] - r["qe"]) + pad_n
                    if r["strand"] == "+":
                        lo, hi = r["te"], min(tl, r["te"] + unaligned)
                    else:
                        lo, hi = max(0, r["ts"] - unaligned), r["ts"]
                else:
                    unaligned = r["qs"] + pad_n
                    if r["strand"] == "+":
                        lo, hi = max(0, r["ts"] - unaligned), r["ts"]
                    else:
                        lo, hi = r["te"], min(tl, r["te"] + unaligned)
                hits[side].add((t, lo, hi))
    return hits


def canonicalize_extra_protected(extra, baseline_lengths, baseline_gaps):
    """Canonicalize extra protected intervals and drop any already covered by native N-gaps or contig ends.

    If every target-flank boundary already coincides with a native N-gap or contig end, this
    collapses to {}, preserving exact cache-key parity with standard whole-genome ReadSubtraction.
    """
    if not extra:
        return {}
    if not isinstance(extra, dict):
        raise ValueError("extra_protected_intervals must be a mapping of target -> [[lo, hi], ...]")
    canonical = {}
    for chrom in sorted(extra):
        if chrom not in baseline_lengths:
            raise ValueError("Extra protected target missing from baseline: " + str(chrom))
        tl = baseline_lengths[chrom]
        raw_intervals = extra[chrom]
        if not raw_intervals:
            continue
        cleaned = []
        for item in raw_intervals:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise ValueError("Invalid extra protected interval: " + repr(item))
            lo, hi = item
            if not (_is_exact_int(lo) and _is_exact_int(hi)) or not (0 <= lo <= hi <= tl):
                raise ValueError(f"Out-of-range extra protected interval on {chrom}: {item!r}")
            cleaned.append((lo, hi))
        cleaned.sort()
        merged = []
        for lo, hi in cleaned:
            if merged and lo <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
            else:
                merged.append((lo, hi))
        native_gaps = baseline_gaps.get(chrom, ())
        kept = []
        for lo, hi in merged:
            if (lo == 0 and hi == 0) or (lo == tl and hi == tl):
                continue
            if native_gaps:
                idx = bisect_right(native_gaps, (lo, tl + 1))
                if idx and native_gaps[idx - 1][0] <= lo and hi <= native_gaps[idx - 1][1]:
                    continue
            kept.append([lo, hi])
        if kept:
            canonical[chrom] = kept
    return canonical


def locate_protected_flanks(
    baseline,
    protected_flanks,
    *,
    baseline_targets=None,
    threads=1,
    mapper=None,
    window_bp=FLANK_WINDOW_BP,
):
    """Locate gap-facing ends of seqleft/seqright on baseline and return canonical extra protected intervals."""
    if not protected_flanks:
        return {}
    items = list(protected_flanks.items()) if isinstance(protected_flanks, dict) else list(protected_flanks)
    flank_windows = {}
    for side, flank_path in items:
        if not flank_path:
            continue
        flank_windows[side] = _read_flank_window(flank_path, side, window_bp=window_bp)
    if not flank_windows:
        return {}
    lengths, gaps = baseline_targets if baseline_targets is not None else targets(baseline)
    hits = _exact_flank_hits(baseline, flank_windows, lengths)
    unmatched = {side: flank_windows[side] for side in flank_windows if not hits.get(side)}
    if unmatched:
        mapped = _map_flank_hits(baseline, unmatched, lengths, threads=threads, mapper=mapper)
        for side, side_hits in mapped.items():
            hits[side].update(side_hits)
    raw_by_chrom = {}
    for side_hits in hits.values():
        for chrom, lo, hi in side_hits:
            raw_by_chrom.setdefault(chrom, []).append((lo, hi))
    return canonicalize_extra_protected(raw_by_chrom, lengths, gaps)


def _is_exact_int(value):
    return type(value) is int


def _is_finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _tag_type_ok(r, key):
    tag_types = r.get("tag_types")
    if tag_types is None:
        return True
    return key not in tag_types or tag_types[key] == EXPECTED_TAG_TYPES[key]


def _record_tp(r):
    if not _tag_type_ok(r, "tp"):
        return None
    tp = r["tags"].get("tp")
    return tp if isinstance(tp, str) and tp in ("P", "S") else None


def _record_tags_valid(r):
    if r.get("tag_invalid"):
        return False
    tags = r["tags"]
    for key in ("tp", "s1", "s2", "dv", "cm", "rl"):
        if key in tags and not _tag_type_ok(r, key):
            return False
    for key in ("cm", "rl"):
        if key in tags and (not _is_exact_int(tags[key]) or tags[key] < 0):
            return False
    return True


def paf(path):
    with open(path) as stream:
        for line in stream:
            if not line.strip():
                continue
            f = line.rstrip("\r\n").split("\t")
            if len(f) < 12:
                raise ValueError("Truncated PAF line")
            q, ql, qs, qe, strand, t, tl, ts, te, _, _, mq = f[:12]
            tags = {}
            tag_types = {}
            tag_invalid = False
            for tag in f[12:]:
                parts = tag.split(":", 2)
                if len(parts) != 3:
                    tag_invalid = True
                    continue
                k, typ, v = parts
                if k in tags:
                    raise ValueError("Duplicate PAF tag: " + k)
                tag_types[k] = typ
                if typ == "i":
                    try:
                        tags[k] = int(v)
                    except ValueError:
                        tags[k] = v
                        tag_invalid = True
                elif typ == "f":
                    try:
                        tags[k] = float(v)
                    except ValueError:
                        tags[k] = v
                        tag_invalid = True
                elif typ == "A":
                    tags[k] = v
                    if len(v) != 1:
                        tag_invalid = True
                elif typ in ("Z", "H", "B"):
                    tags[k] = v
                else:
                    tags[k] = v
                    tag_invalid = True
            yield dict(
                q=q,
                ql=int(ql),
                qs=int(qs),
                qe=int(qe),
                strand=strand,
                t=t,
                tl=int(tl),
                ts=int(ts),
                te=int(te),
                mq=int(mq),
                tags=tags,
                tag_types=tag_types,
                tag_invalid=tag_invalid,
            )


def _iter_paf_fast(path, *, context_only=False):
    """Bytes-level PAF stream avoiding per-record dict and unused-tag allocations."""
    t_cache = {}
    colon = ord(":")
    with open(path, "rb", buffering=4 << 20) as stream:
        for line in stream:
            if not line or line.isspace():
                continue
            f = line.rstrip(b"\r\n").split(b"\t")
            if len(f) < 12:
                raise ValueError("Truncated PAF line")
            q = f[0].decode("utf-8")
            ql = int(f[1])
            qs = int(f[2])
            qe = int(f[3])
            strand = f[4]
            tb = f[5]
            t = t_cache.get(tb)
            if t is None:
                t = tb.decode("utf-8")
                t_cache[tb] = t
            tl = int(f[6])
            ts = int(f[7])
            te = int(f[8])
            mq = int(f[11])
            seen = set()
            tag_invalid = False
            has_sa = False
            tp = None
            tp_valid = True
            s1 = None
            s2 = None
            has_dv = False
            dv = None
            dv_valid = True
            for i in range(12, len(f)):
                tag = f[i]
                # Common minimap2 tags have two-byte names and one-byte types.
                # Still detect duplicates of ALL keys in both passes, including
                # unknown and malformed-type tags, before projecting tp/dv.
                if (len(tag) >= 5 and tag[2] == colon and tag[4] == colon and tag[3] != colon
                        and tag[0] != colon and tag[1] != colon):
                    k, p1, p2 = tag[:2], 2, 4
                else:
                    p1 = tag.find(b":")
                    p2 = tag.find(b":", p1 + 1) if p1 > 0 else -1
                    if p1 <= 0 or p2 <= p1 + 1:
                        tag_invalid = True
                        continue
                    k = tag[:p1]
                if k in seen:
                    raise ValueError("Duplicate PAF tag: " + k.decode("utf-8", errors="replace"))
                seen.add(k)
                if context_only and k not in (b"tp", b"dv"):
                    continue
                typ = tag[p1 + 1 : p2]
                if typ not in _VALID_TAG_TYPES_B:
                    tag_invalid = True
                    continue
                if k == b"SA":
                    has_sa = True
                exp = _EXPECTED_TAG_TYPES_B.get(k)
                if exp is not None and typ != exp:
                    tag_invalid = True
                    if k == b"tp":
                        tp_valid = False
                    elif k == b"dv":
                        has_dv = True
                        dv_valid = False
                    continue
                if typ not in (b"i", b"f", b"A"):
                    continue
                v = tag[p2 + 1 :]
                if typ == b"i":
                    try:
                        iv = int(v)
                    except ValueError:
                        tag_invalid = True
                        continue
                    if k == b"s1":
                        s1 = iv
                    elif k == b"s2":
                        s2 = iv
                    elif (k == b"cm" or k == b"rl") and iv < 0:
                        tag_invalid = True
                elif typ == b"f":
                    try:
                        fv = float(v)
                    except ValueError:
                        tag_invalid = True
                        if k == b"dv":
                            has_dv = True
                            dv_valid = False
                        continue
                    if k == b"dv":
                        has_dv = True
                        dv = fv
                elif typ == b"A":
                    if len(v) != 1:
                        tag_invalid = True
                        if k == b"tp":
                            tp_valid = False
                    elif k == b"tp":
                        tp = v
            if not tp_valid or tp not in (b"P", b"S"):
                tp = None
            yield q, ql, qs, qe, strand, t, tl, ts, te, mq, tp, s1, s2, has_dv, dv, dv_valid, has_sa, tag_invalid


def _valid(r, lengths):
    return (
        lengths.get(r["t"]) == r["tl"]
        and 0 <= r["ts"] < r["te"] <= r["tl"]
        and 0 <= r["qs"] < r["qe"] <= r["ql"]
        and r["strand"] in ("+", "-")
        and 0 <= r["mq"] <= 255
    )


def _valid_fast(ql, qs, qe, strand, t, tl, ts, te, mq, lengths):
    return (
        lengths.get(t) == tl
        and 0 <= ts < te <= tl
        and 0 <= qs < qe <= ql
        and (strand == b"+" or strand == b"-")
        and 0 <= mq <= 255
    )


def _weighted_median(histogram):
    """Exact order statistics without a Python float allocation per primary read."""
    n = sum(histogram.values())
    seen = 0
    middle = []
    for value, weight in sorted(histogram.items()):
        for rank in ((n - 1) // 2, n // 2):
            if seen <= rank < seen + weight:
                middle.append(value)
        seen += weight
        if len(middle) == 2:
            return sum(middle) / 2
    return 0.0


def context(baseline, alignments, *, baseline_targets=None, extra_protected=None):
    lengths, gaps = baseline_targets if baseline_targets is not None else targets(baseline)
    bins = {t: [0] * ((n + BIN - 1) // BIN) for t, n in lengths.items()}
    dvs = Counter()
    for q, ql, qs, qe, strand, t, tl, ts, te, mq, tp, _s1, _s2, has_dv, dv, dv_valid, _sa, _bad in _iter_paf_fast(
        alignments, context_only=True
    ):
        if not _valid_fast(ql, qs, qe, strand, t, tl, ts, te, mq, lengths):
            raise ValueError("Invalid alignment coordinates/target: " + q)
        if tp != b"P":
            continue
        t_bins = bins[t]
        for i in range(ts // BIN, (te - 1) // BIN + 1):
            t_bins[i] += min(te, (i + 1) * BIN) - max(ts, i * BIN)
        if has_dv and dv_valid and _is_finite_number(dv) and 0 <= dv <= 1:
            dvs[dv] += 1
    for t, depths in bins.items():
        for i, n in enumerate(depths):
            depths[i] = n / min(BIN, lengths[t] - i * BIN)
    genome = median([d for depths in bins.values() for d in depths if d] or [0])
    summary, protected = {}, {}
    for t, depths in bins.items():
        nz = [v for v in depths if v]
        m = median(nz) if nz else genome
        mask = bytearray(lengths[t] < 200_000 or v > 1.5 * m or v < 0.5 * m or not m for v in depths)
        protected[t] = mask
        summary[t] = dict(
            median=m, mad=median([abs(v - m) for v in nz] or [0]), protected=sum(mask), bins=len(mask)
        )
    m = _weighted_median(dvs)
    deviations = Counter()
    for value, weight in dvs.items():
        deviations[abs(value - m)] += weight
    mad = _weighted_median(deviations)
    n = sum(dvs.values())
    ctx = dict(
        lengths=lengths,
        gaps=gaps,
        protected=protected,
        summary=summary,
        ont_dv=min(0.04, max(0.015, m + 2 * mad)) if n >= 100 else 0.025,
        dv_summary=dict(count=n, median=m, mad=mad),
    )
    if extra_protected:
        canonical = canonicalize_extra_protected(extra_protected, lengths, gaps)
        if canonical:
            ctx["extra_protected"] = {t: [(lo, hi) for lo, hi in ivs] for t, ivs in canonical.items()}
    return ctx


def _normalize_minimap_filter(value):
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Invalid minimap_filter value")
    s = str(value).strip()
    if not s or not _FILTER_NUM_RE.fullmatch(s):
        raise ValueError("Invalid minimap_filter value: " + repr(value))
    parsed = float(s)
    if not math.isfinite(parsed) or parsed <= 0:
        raise ValueError("minimap_filter must be positive: " + repr(value))
    return s


def _normalize_mid_occ_bounds(platform, minimap_filter_norm, min_mid_occ, max_mid_occ):
    if min_mid_occ is None and max_mid_occ is None:
        if platform == "ont" and minimap_filter_norm is not None:
            return (50, 500)
        return None
    lo = 50 if min_mid_occ is None else min_mid_occ
    hi = 500 if max_mid_occ is None else max_mid_occ
    if not (_is_exact_int(lo) and _is_exact_int(hi)) or lo < 1 or hi < lo:
        raise ValueError("mid_occ bounds must be positive integers with min <= max")
    return (lo, hi)


def _normalize_score_ratio(score_ratio):
    if score_ratio is None:
        return None
    if not _is_finite_number(score_ratio) or not (0.0 < float(score_ratio) < 1.0):
        raise ValueError("score_ratio must be strictly between 0 and 1")
    return float(score_ratio)


def thresholds(platform, ctx, seed_len, edge, min_gap_dist, motif, tel_n=100, tel_r=0.6, tel_mm=0, score_ratio=None):
    hifi = platform == "hifi"
    floor = 100000 if hifi else 300000
    ratio = 0.80 if score_ratio is None else _normalize_score_ratio(score_ratio)
    return dict(
        coverage=0.99 if hifi else 0.97,
        clip=200 if hifi else 1000,
        indel=50 if hifi else 150,
        divergence=0.005 if hifi else ctx["ont_dv"],
        min_distance=max(floor, min_gap_dist or 0),
        seed_len=int(seed_len),
        edge=int(edge),
        motif=motif,
        tel_n=tel_n,
        tel_r=tel_r,
        tel_mm=tel_mm,
        mapq=60,
        score_ratio=ratio,
        max_secondaries=5,
        depth_bin=BIN,
        depth_low=0.5,
        depth_high=1.5,
        short_scaffold=200000,
    )


def _eval_primary_code_fast(qs, qe, t, tl, lo, hi, mq, s1, s2, has_dv, dv, dv_valid, n, ctx, limits):
    aligned = qe - qs
    if aligned / n < limits["coverage"] or max(qs, n - qe) > limits["clip"]:
        return _PRIM_CLIPPED
    if abs(aligned - (hi - lo)) > limits["indel"]:
        return _PRIM_INDEL
    if not limits["mapq"] <= mq < 255:
        return _PRIM_MAPQ
    if (
        not (_is_exact_int(s1) and _is_exact_int(s2))
        or s1 <= 0
        or s1 > _MAX_SAFE_S1
        or not 0 <= s2 <= limits["score_ratio"] * s1
    ):
        return _PRIM_CHAIN
    if not (has_dv and dv_valid and _is_finite_number(dv) and 0 <= dv <= limits["divergence"]):
        return _PRIM_DIVERGENCE
    dist = max(limits["min_distance"], limits["seed_len"] + limits["edge"] + 50000 + n)
    if min(lo, tl - hi) < dist:
        return _PRIM_CHR_END
    gaps = ctx["gaps"][t]
    i = bisect_left(gaps, (hi + dist,))
    if i and gaps[i - 1][1] > lo - dist:
        return _PRIM_GAP
    extra = ctx.get("extra_protected")
    if extra:
        flanks = extra.get(t)
        if flanks:
            j = bisect_left(flanks, (hi + dist,))
            if j and flanks[j - 1][1] > lo - dist:
                return _PRIM_TARGET_FLANK
    if any(ctx["protected"][t][lo // BIN : (hi - 1) // BIN + 1]):
        return _PRIM_DEPTH
    return _PRIM_OK


def _eval_primary_code(r, n, ctx, limits):
    tag = r["tags"]
    aligned = r["qe"] - r["qs"]
    t, lo, hi = r["t"], r["ts"], r["te"]
    if aligned / n < limits["coverage"] or max(r["qs"], n - r["qe"]) > limits["clip"]:
        return _PRIM_CLIPPED
    if abs(aligned - (hi - lo)) > limits["indel"]:
        return _PRIM_INDEL
    if not limits["mapq"] <= r["mq"] < 255:
        return _PRIM_MAPQ
    s1, s2 = tag.get("s1"), tag.get("s2")
    if (
        not (_is_exact_int(s1) and _is_exact_int(s2))
        or s1 <= 0
        or s1 > _MAX_SAFE_S1
        or not 0 <= s2 <= limits["score_ratio"] * s1
    ):
        return _PRIM_CHAIN
    dv = tag.get("dv")
    if not (_is_finite_number(dv) and 0 <= dv <= limits["divergence"]):
        return _PRIM_DIVERGENCE
    dist = max(limits["min_distance"], limits["seed_len"] + limits["edge"] + 50000 + n)
    if min(lo, r["tl"] - hi) < dist:
        return _PRIM_CHR_END
    gaps = ctx["gaps"][t]
    i = bisect_left(gaps, (hi + dist,))
    if i and gaps[i - 1][1] > lo - dist:
        return _PRIM_GAP
    extra = ctx.get("extra_protected")
    if extra:
        flanks = extra.get(t)
        if flanks:
            j = bisect_left(flanks, (hi + dist,))
            if j and flanks[j - 1][1] > lo - dist:
                return _PRIM_TARGET_FLANK
    if any(ctx["protected"][t][lo // BIN : (hi - 1) // BIN + 1]):
        return _PRIM_DEPTH
    return _PRIM_OK


@lru_cache(maxsize=32)
def _telomere_motif_spec(motif, tel_mm):
    from TelSeekerPart1 import (
        _strand_patterns,
        _one_mismatch_units,
        classify_read_by_terminal_telomere,
    )

    upper_motif = motif.upper()
    width = len(upper_motif)
    strands = tuple(tuple(sorted(pats)) for pats in _strand_patterns(upper_motif))
    matchers = tuple(_one_mismatch_units(pats, width) for pats in strands) if tel_mm else None
    return upper_motif, width, strands, matchers, classify_read_by_terminal_telomere


def _has_telomere_motif(seq, limits):
    motif = limits["motif"]
    if not motif:
        return False
    upper_motif, width, strands, matchers, classify_terminal = _telomere_motif_spec(
        motif, limits["tel_mm"]
    )
    if classify_terminal(seq, upper_motif, limits["tel_n"], limits["tel_r"], limits["tel_mm"])[
        "passed"
    ]:
        return True
    # An interstitial tract may contain either orientation or imperfect units.
    # Retain even a pair of units separated by one damaged unit.
    upper = seq.upper()
    if matchers is None:
        # Exact mathematical equivalent to leftmost non-overlapping _exact_units().finditer(upper)
        # using C str.find() across fixed-width cyclic rotations.
        for pats in strands:
            hits = []
            for p in pats:
                pos = upper.find(p)
                while pos != -1:
                    hits.append(pos)
                    pos = upper.find(p, pos + 1)
            if len(hits) < 2:
                continue
            hits.sort()
            cur_end = 0
            previous = -len(upper) - width - 1
            for pos in hits:
                if pos < cur_end:
                    continue
                if pos - previous <= width:
                    return True
                previous = pos + width
                cur_end = pos + width
        return False
    for matcher in matchers:
        previous = -len(upper) - width - 1
        for hit in matcher.finditer(upper):
            if hit.start() - previous <= width:
                return True
            previous = hit.end()
    return False


_PARALLEL_MOTIF_MIN_BYTES = 32 << 20


def _extract_seq_bytes(seq_raw, length, bases, width):
    """Return unwrapped ASCII sequence bytes (fast zero-split path for single-line LF FASTA)."""
    if (
        bases == length
        and width == length + 1
        and length > 0
        and len(seq_raw) == length + 1
        and seq_raw[-1:] == b"\n"
        and b"\r" not in seq_raw
        and b">" not in seq_raw
        and b" " not in seq_raw
        and b"\t" not in seq_raw
    ):
        return seq_raw[:-1], seq_raw
    chunks = []
    for line in seq_raw.splitlines(True):
        raw = _store_strip_eol(line)
        chunks.append(b"".join(raw.split()))
    seq_bytes = b"".join(chunks)
    if len(seq_bytes) != length or b">" in seq_bytes:
        raise ValueError("Invalid FASTA sequence length or content during read subtraction")
    return seq_bytes, seq_bytes + b"\n"


_PARENT_BATCH_BYTES = 4 << 20


def _read_parent_batch(fd, pending):
    """Read exactly one contiguous span; authenticate every constituent header."""
    start = pending[0][1][0]
    size = pending[-1][1][2] - start
    block = os.pread(fd, size, start)
    if len(block) != size:
        raise ValueError("Truncated FASTA record during subtraction: " + pending[-1][0])
    for key, row, ok, why, terminal in pending:
        lo, seq, end, length, bases, width = row
        actual_key, desc = _store_header(block[lo - start : seq - start])
        if actual_key != key:
            raise ValueError("Parent index header mismatch: " + key)
        seq_bytes, seq_line = _extract_seq_bytes(block[seq - start : end - start], length, bases, width)
        yield key, length, ok, why, terminal, desc, seq_bytes, seq_line


def _parent_records(rows, fd, accumulator, failure, emit, serial_motif, motif_hits):
    """Ordered, bounded read-ahead. Do not fetch skipped reads to bridge holes."""
    pending = []
    for idx, (key, row) in enumerate(rows.items()):
        if accumulator is None:
            ok, why, terminal = False, failure, True
        else:
            ok, why = accumulator.paf_verdict_idx(idx)
            terminal = accumulator.is_terminal_safe_idx(idx)
        if ok and motif_hits is not None and idx in motif_hits:
            ok, why = False, "telomere_motif"
        need_record = serial_motif if ok else emit
        if pending and (not need_record or row[0] != pending[-1][1][2] or len(pending) >= 4096
                        or row[2] - pending[0][1][0] > _PARENT_BATCH_BYTES):
            yield from _read_parent_batch(fd, pending)
            pending.clear()
        if need_record:
            pending.append((key, row, ok, why, terminal))
        else:
            yield key, row[3], ok, why, terminal, None, None, None
    if pending:
        yield from _read_parent_batch(fd, pending)


def _telomere_motif_chunk_worker(args):
    parent_str, start_byte, end_byte, start_ord, paf_ok_slice, limits = args
    flagged = []
    seen = 0
    for local_i, (_, _, seq) in enumerate(iter_fasta_range(Path(parent_str), start_byte, end_byte)):
        if local_i >= len(paf_ok_slice):
            raise ValueError("FASTA chunk exceeded expected record count during motif scan")
        if paf_ok_slice[local_i] and _has_telomere_motif(seq, limits):
            flagged.append(start_ord + local_i)
        seen = local_i + 1
    if seen != len(paf_ok_slice):
        raise ValueError("FASTA chunk record count mismatch during motif scan")
    return flagged


def _telomere_motif_spans_worker(parent_str, spans_bytes, limits):
    """Read ONLY paf_ok sequence spans via os.pread with before/after file identity fence."""
    path = Path(parent_str)
    if len(spans_bytes) % 40 != 0:
        raise ValueError("Malformed motif scan span payload")
    link_before = _store_identity(os.lstat(path))
    flagged = []
    with open(path, "rb") as handle:
        fd = handle.fileno()
        fd_before = _store_identity(os.fstat(fd))
        if _store_identity(os.stat(path)) != fd_before:
            raise ValueError("FASTA changed before motif scan")
        for ord_idx, seq_off, end_off, length, bases in struct.iter_unpack("<QQQQq", spans_bytes):
            raw = os.pread(fd, end_off - seq_off, seq_off)
            if len(raw) != end_off - seq_off:
                raise ValueError("Truncated FASTA read during motif scan")
            width = (length + 1) if bases == length and length > 0 and raw[-1:] == b"\n" else -1
            seq_bytes, _ = _extract_seq_bytes(raw, length, bases, width)
            if _has_telomere_motif(seq_bytes.decode("ascii"), limits):
                flagged.append(ord_idx)
        if (
            _store_identity(os.lstat(path)) != link_before
            or _store_identity(os.stat(path)) != fd_before
            or _store_identity(os.fstat(fd)) != fd_before
        ):
            raise ValueError("FASTA changed during motif scan")
    return flagged


def _run_motif_scan_worker_stdio():
    header = sys.stdin.buffer.readline()
    if not header:
        raise ValueError("Empty motif scan worker payload")
    cfg = json.loads(header.decode("utf-8"))
    payload = sys.stdin.buffer.read()
    if cfg.get("mode") == "spans":
        flagged = _telomere_motif_spans_worker(cfg["parent"], payload, cfg["limits"])
    else:
        flagged = _telomere_motif_chunk_worker(
            (cfg["parent"], cfg["start_byte"], cfg["end_byte"], cfg["start_ord"], payload, cfg["limits"])
        )
    sys.stdout.write(json.dumps(flagged))
    sys.stdout.flush()


def _dispatch_motif_spans(args):
    parent_str, spans_bytes, limits = args
    header = json.dumps(
        {"mode": "spans", "parent": parent_str, "limits": limits},
        separators=(",", ":"),
    ).encode("utf-8") + b"\n"
    proc = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve()), "--motif-scan-worker"],
        input=header + spans_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return json.loads(proc.stdout.decode("utf-8"))


def _scan_telomere_motifs_parallel(parent, store, paf_ok_mask, limits, threads):
    workers = min(max(1, int(threads)), 16)
    count = len(store._rows)
    if workers <= 1 or count == 0:
        return None
    spans = []
    for i, row in enumerate(store._rows.values()):
        if paf_ok_mask[i]:
            spans.append((i, row[1], row[2], row[3], row[4]))
    if not spans:
        return set()
    step = max(1, (len(spans) + workers - 1) // workers)
    chunks = []
    pack = struct.Struct("<QQQQq").pack
    for offset in range(0, len(spans), step):
        part = spans[offset : offset + step]
        buf = bytearray(len(part) * 40)
        pos = 0
        for item in part:
            buf[pos : pos + 40] = pack(*item)
            pos += 40
        chunks.append((str(parent), bytes(buf), limits))
    flagged = set()
    with ThreadPoolExecutor(max_workers=min(workers, len(chunks))) as pool:
        for part in pool.map(_dispatch_motif_spans, chunks):
            flagged.update(part)
    return flagged


class PAFAccumulator:
    """Bounded O(1)-per-read streaming state for arbitrary/interleaved PAF ordering."""

    def __init__(self, read_lengths, ctx, limits):
        pairs = read_lengths.items() if hasattr(read_lengths, "items") else read_lengths
        self._ordinal = {}
        self._lengths = array("Q")
        for i, (key, length) in enumerate(pairs):
            self._ordinal[key] = i
            self._lengths.append(length)
        n = len(self._lengths)
        self._ctx = ctx
        self._limits = limits
        self._prim_count = bytearray(n)
        self._sec_count = bytearray(n)
        self._flags = bytearray(n)
        self._prim_fail = bytearray(n)
        self._prim_s1 = array("q", [-1]) * n
        self._max_sec_s1 = array("q", [-1]) * n

    def add(self, r):
        idx = self._ordinal.get(r["q"])
        if idx is None:
            raise ValueError("PAF query missing from parent library: " + r["q"])
        self._flags[idx] |= _FLAG_SEEN
        n = self._lengths[idx]
        if r["ql"] != n or not _valid(r, self._ctx["lengths"]):
            self._flags[idx] |= _FLAG_BAD_COORD
            return
        if r["ts"] < TERMINAL_SAFE_DIST or (r["tl"] - r["te"]) < TERMINAL_SAFE_DIST:
            self._flags[idx] |= _FLAG_TERM_HIT
        if "SA" in r["tags"]:
            self._flags[idx] |= _FLAG_SPLIT_OR_AMBIG
        tp = _record_tp(r)
        if tp is None:
            self._flags[idx] |= _FLAG_SPLIT_OR_AMBIG
        if not _record_tags_valid(r):
            self._flags[idx] |= _FLAG_BAD_TAG
        if tp == "P":
            if self._prim_count[idx] == 0:
                self._prim_count[idx] = 1
                self._prim_fail[idx] = _eval_primary_code(r, n, self._ctx, self._limits)
                s1 = r["tags"].get("s1")
                s2 = r["tags"].get("s2")
                if (
                    not (self._limits["mapq"] <= r["mq"] < 255)
                    or not (_is_exact_int(s1) and _is_exact_int(s2))
                    or s1 <= 0
                    or s1 > _MAX_SAFE_S1
                    or not 0 <= s2 <= self._limits["score_ratio"] * s1
                ):
                    self._flags[idx] |= _FLAG_LOW_MAPQ_OR_CHAIN
                if _is_exact_int(s1) and 0 < s1 <= _MAX_SAFE_S1:
                    self._prim_s1[idx] = s1
            else:
                self._prim_count[idx] = 2
                self._flags[idx] |= _FLAG_SPLIT_OR_AMBIG
        elif tp == "S":
            if self._sec_count[idx] <= self._limits["max_secondaries"]:
                self._sec_count[idx] += 1
            if self._sec_count[idx] > self._limits["max_secondaries"]:
                self._flags[idx] |= _FLAG_SPLIT_OR_AMBIG
            if "dv" in r["tags"] and not _is_finite_number(r["tags"]["dv"]):
                self._flags[idx] |= _FLAG_BAD_TAG
            s_s1 = r["tags"].get("s1")
            if not _is_exact_int(s_s1) or not 0 <= s_s1 <= _MAX_SAFE_S1:
                self._flags[idx] |= _FLAG_SEC_BAD_S1
            elif s_s1 > self._max_sec_s1[idx]:
                self._max_sec_s1[idx] = s_s1

    def add_fast(self, q, ql, qs, qe, strand, t, tl, ts, te, mq, tp, s1, s2, has_dv, dv, dv_valid, has_sa, tag_invalid):
        idx = self._ordinal.get(q)
        if idx is None:
            raise ValueError("PAF query missing from parent library: " + q)
        self._flags[idx] |= _FLAG_SEEN
        n = self._lengths[idx]
        if ql != n or not _valid_fast(ql, qs, qe, strand, t, tl, ts, te, mq, self._ctx["lengths"]):
            self._flags[idx] |= _FLAG_BAD_COORD
            return
        if ts < TERMINAL_SAFE_DIST or (tl - te) < TERMINAL_SAFE_DIST:
            self._flags[idx] |= _FLAG_TERM_HIT
        if has_sa:
            self._flags[idx] |= _FLAG_SPLIT_OR_AMBIG
        if tp is None:
            self._flags[idx] |= _FLAG_SPLIT_OR_AMBIG
        if tag_invalid:
            self._flags[idx] |= _FLAG_BAD_TAG
        if tp == b"P":
            if self._prim_count[idx] == 0:
                self._prim_count[idx] = 1
                self._prim_fail[idx] = _eval_primary_code_fast(
                    qs, qe, t, tl, ts, te, mq, s1, s2, has_dv, dv, dv_valid, n, self._ctx, self._limits
                )
                if (
                    not (self._limits["mapq"] <= mq < 255)
                    or not (_is_exact_int(s1) and _is_exact_int(s2))
                    or s1 <= 0
                    or s1 > _MAX_SAFE_S1
                    or not 0 <= s2 <= self._limits["score_ratio"] * s1
                ):
                    self._flags[idx] |= _FLAG_LOW_MAPQ_OR_CHAIN
                if _is_exact_int(s1) and 0 < s1 <= _MAX_SAFE_S1:
                    self._prim_s1[idx] = s1
            else:
                self._prim_count[idx] = 2
                self._flags[idx] |= _FLAG_SPLIT_OR_AMBIG
        elif tp == b"S":
            if self._sec_count[idx] <= self._limits["max_secondaries"]:
                self._sec_count[idx] += 1
            if self._sec_count[idx] > self._limits["max_secondaries"]:
                self._flags[idx] |= _FLAG_SPLIT_OR_AMBIG
            if has_dv and (not dv_valid or not _is_finite_number(dv)):
                self._flags[idx] |= _FLAG_BAD_TAG
            if not _is_exact_int(s1) or not 0 <= s1 <= _MAX_SAFE_S1:
                self._flags[idx] |= _FLAG_SEC_BAD_S1
            elif s1 > self._max_sec_s1[idx]:
                self._max_sec_s1[idx] = s1

    def is_terminal_safe_idx(self, idx):
        """Return True iff read must be kept for lossless terminal alignment (teloclip/telocomp)."""
        flags = self._flags[idx]
        if flags & (
            _FLAG_TERM_HIT
            | _FLAG_BAD_COORD
            | _FLAG_SPLIT_OR_AMBIG
            | _FLAG_BAD_TAG
            | _FLAG_SEC_BAD_S1
            | _FLAG_LOW_MAPQ_OR_CHAIN
        ):
            return True
        if not (flags & _FLAG_SEEN):
            return True
        if self._prim_count[idx] != 1 or self._sec_count[idx] > self._limits["max_secondaries"]:
            return True
        if self._sec_count[idx] > 0 and self._max_sec_s1[idx] >= self._limits["score_ratio"] * self._prim_s1[idx]:
            return True
        return False

    def paf_verdict_idx(self, idx):
        flags = self._flags[idx]
        if not (flags & _FLAG_SEEN):
            return False, "unmapped"
        if flags & _FLAG_BAD_COORD:
            return False, "length_or_coordinates"
        if (
            (flags & _FLAG_SPLIT_OR_AMBIG)
            or self._prim_count[idx] != 1
            or self._sec_count[idx] > self._limits["max_secondaries"]
        ):
            return False, "split_or_ambiguous"
        if flags & _FLAG_BAD_TAG:
            return False, "invalid_tags"
        pf = self._prim_fail[idx]
        if 1 <= pf <= _PRIM_CHAIN:
            return False, _PRIM_REASONS[pf]
        if (flags & _FLAG_SEC_BAD_S1) or (
            self._sec_count[idx] > 0
            and self._max_sec_s1[idx] >= self._limits["score_ratio"] * self._prim_s1[idx]
        ):
            return False, "chain_competition"
        if pf != _PRIM_OK:
            return False, _PRIM_REASONS[pf]
        return True, "interior"

    def paf_ok_mask(self):
        return bytearray(1 if self.paf_verdict_idx(i)[0] else 0 for i in range(len(self._lengths)))

    def verdict(self, key_or_idx, seq):
        idx = self._ordinal[key_or_idx] if isinstance(key_or_idx, str) else key_or_idx
        ok, reason = self.paf_verdict_idx(idx)
        if not ok:
            return False, reason
        if _has_telomere_motif(seq, self._limits):
            return False, "telomere_motif"
        return True, "interior"


def is_safely_interior_explained(read_id, seq, records, ctx, limits, index_parts=1):
    """Return (decision, first failed predicate). Unavailable evidence never votes yes."""
    if index_parts != 1:
        return False, "multipart_index_detected"
    if not records:
        return False, "unmapped"
    n = len(seq)
    if any(r["q"] != read_id or r["ql"] != n or not _valid(r, ctx["lengths"]) for r in records):
        return False, "length_or_coordinates"
    prim = [r for r in records if _record_tp(r) == "P"]
    sec = [r for r in records if _record_tp(r) == "S"]
    if (
        len(prim) != 1
        or len(sec) > limits["max_secondaries"]
        or len(records) != 1 + len(sec)
        or any("SA" in r["tags"] for r in records)
    ):
        return False, "split_or_ambiguous"
    if any(not _record_tags_valid(r) for r in records) or any(
        "dv" in s["tags"] and not _is_finite_number(s["tags"]["dv"]) for s in sec
    ):
        return False, "invalid_tags"
    pf = _eval_primary_code(prim[0], n, ctx, limits)
    if 1 <= pf <= _PRIM_CHAIN:
        return False, _PRIM_REASONS[pf]
    s1 = prim[0]["tags"]["s1"]
    if any(
        not _is_exact_int(s["tags"].get("s1")) or not 0 <= s["tags"]["s1"] < limits["score_ratio"] * s1
        for s in sec
    ):
        return False, "chain_competition"
    if pf != _PRIM_OK:
        return False, _PRIM_REASONS[pf]
    if _has_telomere_motif(seq, limits):
        return False, "telomere_motif"
    return True, "interior"


def _verify_single_part_diagnostics(stderr_text, expected_seqs, expected_bp):
    """Verify minimap2 stderr proves exactly one complete index covering the full baseline."""
    load_lines = 0
    load_seqs = []
    stat_header_lines = 0
    stat_seqs = []
    stat_length_lines = 0
    stat_bp = []
    idx_gen_collected = 0
    idx_gen_sorted = 0
    mid_occ_lines = 0
    contradictory = False

    for raw in stderr_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if re.search(r"\bloaded/built\b.*\bindex\b|\bindex\s+for\s+\d+\s+target\s+sequence", line, re.I):
            load_lines += 1
            m = re.search(r"\bfor\s+(\d+)\s+target\s+sequence", line, re.I)
            if m:
                load_seqs.append(int(m.group(1)))
            else:
                contradictory = True
            continue
        if re.search(r"\[M::mm_idx_gen\b", line):
            if "collected minimizers" in line:
                idx_gen_collected += 1
            elif "sorted minimizers" in line:
                idx_gen_sorted += 1
            continue
        if re.search(r"\[M::mm_mapopt_update\b", line) and "mid_occ" in line:
            mid_occ_lines += 1
            continue
        if "mm_idx_stat" in line:
            m_hdr = re.search(r"\bkmer\s+size:\s*\d+.*?#seq:\s*(\d+)\b", line)
            m_len = re.search(r"\btotal\s+length:\s*(\d+)\b", line)
            if m_hdr and not m_len:
                stat_header_lines += 1
                stat_seqs.append(int(m_hdr.group(1)))
            elif m_len and not m_hdr:
                stat_length_lines += 1
                stat_bp.append(int(m_len.group(1)))
            elif m_hdr and m_len:
                stat_header_lines += 1
                stat_seqs.append(int(m_hdr.group(1)))
                stat_length_lines += 1
                stat_bp.append(int(m_len.group(1)))
            else:
                contradictory = True

    observed_parts = max(
        load_lines,
        stat_header_lines,
        stat_length_lines,
        idx_gen_collected,
        idx_gen_sorted,
        mid_occ_lines,
    )
    single_part_ok = (
        not contradictory
        and observed_parts == 1
        and load_lines == 1
        and load_seqs == [expected_seqs]
        and stat_header_lines == 1
        and stat_seqs == [expected_seqs]
        and stat_length_lines == 1
        and stat_bp == [expected_bp]
        and idx_gen_collected <= 1
        and idx_gen_sorted <= 1
        and mid_occ_lines <= 1
    )
    if single_part_ok:
        return True, 1, None
    reason = "multipart_index_detected" if observed_parts != 1 else "index_inventory_mismatch"
    return False, observed_parts, reason


def artifact(path, final=None):
    return dict(
        path=str(Path(final or path).resolve()), size=Path(path).stat().st_size, sha256=content_hash(path)
    )


def parent_digest_identity(path, st):
    """Bind a trusted converter's byte SHA to its final, flushed output fd stat.

    Pass this alongside parent_sha256, not a stat token or a re-stat taken
    later when consuming an old receipt. No on-disk cache is trusted here.
    """
    return dict(realpath=str(Path(path).resolve()), **file_stat_identity_from_stat(st))


def _parent_digest(path, st, digest, binding):
    if (not isinstance(digest, str) or not _HEX64_RE.fullmatch(digest)
            or binding != parent_digest_identity(path, st)):
        return None
    # A conversion receipt's fast verification token is not a byte digest.
    for token in (f"stat-v1:{st.st_size}:{st.st_mtime_ns}",
                  f"stat-v2:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_dev}:{st.st_ino}"):
        if digest == hashlib.sha256(token.encode()).hexdigest():
            return None
    return digest


def _artifact_matches(info, *, strict=True, verified_sha256=None, parent_identity=None):
    expected_core = {"path": info["path"], "size": info["size"], "sha256": info["sha256"]}
    path = Path(info["path"])
    if not path.is_file() or path.is_symlink():
        return False
    st = path.stat()
    if st.st_size != info["size"]:
        return False
    if not strict and parent_identity is not None:
        verified_sha256 = _parent_digest(path, st, verified_sha256, parent_identity)
        strict = verified_sha256 is None
    if not strict:
        if verified_sha256 is not None and _HEX64_RE.fullmatch(str(verified_sha256)):
            return str(verified_sha256) == info["sha256"]
        if st.st_size > _FAST_VERIFY_FULL_HASH_MAX_BYTES:
            return True
    return artifact(path) == expected_core


def verify(
    receipt,
    *,
    platform,
    output=None,
    baseline=None,
    parent=None,
    strict=True,
    verified_parent_sha256=None,
    parent_identity=None,
    verified_baseline_sha256=None,
):
    if (
        receipt["schema"] != SCHEMA
        or receipt["platform"] != platform
        or receipt["mode"] not in ("shadow", "auto")
    ):
        raise ValueError("Invalid subtraction receipt")
    strict = strict or strict_hashing()
    checks = [
        ("baseline_fasta", baseline, strict, verified_baseline_sha256),
        ("parent_fasta", parent, strict, verified_parent_sha256),
        ("output_fasta", output, strict, verified_parent_sha256 if receipt["mode"] == "shadow" else None),
        ("output_fai", None, True, None),
        ("subtracted_ids", None, True, None),
    ]
    if receipt.get("terminal_safe") is not None:
        checks.append(("terminal_safe", None, True, None))
    for key, expected, item_strict, item_sha in checks:
        info = receipt[key]
        if key == "output_fai" and info is None and receipt["mode"] == "shadow":
            continue
        if expected and Path(info["path"]).resolve() != Path(expected).resolve():
            raise ValueError("Mismatched subtraction binding: " + key)
        is_parent = key == "parent_fasta" or (key == "output_fasta" and receipt["mode"] == "shadow")
        if is_parent and item_sha is not None and parent_identity is None:
            item_strict = True  # Legacy bare digest: never downgrade to size-only verification.
        if not _artifact_matches(info, strict=item_strict, verified_sha256=item_sha,
                                 parent_identity=parent_identity if is_parent else None):
            raise ValueError("Changed subtraction artifact: " + key)
    path = Path(receipt["output_fasta"]["path"])
    if receipt["mode"] == "auto" and (
        receipt["output_fai"]["path"] != str(path) + ".fai" or path.name != "filtered_" + platform + ".fa"
    ):
        raise ValueError("Invalid subtraction FASTA/index pair")
    if receipt["mode"] == "shadow" and receipt["output_fasta"] != receipt["parent_fasta"]:
        raise ValueError("Shadow receipt must return full parent")
    return str(path)


def run(
    parent,
    baseline,
    platform,
    directory,
    *,
    mode="off",
    threads=1,
    seed_len=0,
    edge=500,
    motif=None,
    min_gap_dist=None,
    tel_n=100,
    tel_r=0.6,
    tel_mm=0,
    minimap_filter=None,
    min_mid_occ=None,
    max_mid_occ=None,
    score_ratio=None,
    parent_sha256=None,
    parent_identity=None,
    baseline_sha256=None,
    strict=True,
    protected_flanks=None,
    extra_protected_intervals=None,
):
    if mode == "off":
        return parent
    if min_gap_dist is not None and min_gap_dist < 0 or int(edge) < 0 or int(seed_len) < 0:
        raise ValueError("Distances must be nonnegative")
    if mode not in ("auto", "shadow") or platform not in ("ont", "hifi") or not baseline:
        raise ValueError("Subtraction requires a whole-genome baseline and known platform/mode")
    if motif and not re.fullmatch("[ACGT]+", motif.upper()):
        raise ValueError("Invalid subtraction motif")
    minimap_filter_norm = _normalize_minimap_filter(minimap_filter)
    mid_occ_bounds = _normalize_mid_occ_bounds(platform, minimap_filter_norm, min_mid_occ, max_mid_occ)
    score_ratio_norm = _normalize_score_ratio(score_ratio)
    strict = strict or strict_hashing()
    directory = Path(directory).resolve()
    parent, baseline = Path(parent).resolve(strict=True), Path(baseline).resolve(strict=True)
    opts = dict(
        seed_len=int(seed_len),
        edge=int(edge),
        motif=motif,
        min_gap_dist=min_gap_dist,
        tel_n=tel_n,
        tel_r=tel_r,
        tel_mm=tel_mm,
    )
    if minimap_filter_norm is not None:
        opts["minimap_filter"] = minimap_filter_norm
    if mid_occ_bounds is not None:
        opts["mid_occ_bounds"] = [mid_occ_bounds[0], mid_occ_bounds[1]]
    if score_ratio_norm is not None:
        opts["score_ratio"] = score_ratio_norm
    baseline_targets = None
    baseline_targets_stat = None
    extra_canonical = {}
    if protected_flanks or extra_protected_intervals:
        baseline_targets_stat = _store_identity(os.stat(baseline))
        baseline_targets = targets(baseline)
        combined = {}
        if protected_flanks:
            for chrom, ivs in locate_protected_flanks(
                baseline, protected_flanks, baseline_targets=baseline_targets, threads=threads
            ).items():
                combined.setdefault(chrom, []).extend(ivs)
        if extra_protected_intervals:
            if not isinstance(extra_protected_intervals, dict):
                raise ValueError("extra_protected_intervals must be a mapping of target -> [[lo, hi], ...]")
            for chrom, ivs in extra_protected_intervals.items():
                combined.setdefault(chrom, []).extend(ivs)
        extra_canonical = canonicalize_extra_protected(combined, *baseline_targets)
        if extra_canonical:
            opts["extra_protected_intervals"] = extra_canonical
    if directory.exists():
        receipt = json.loads((directory / "read-subtraction.json").read_text())
        if receipt["mode"] != mode or receipt["options"] != opts:
            raise ValueError("Subtraction settings changed; use a fresh output")
        return verify(
            receipt,
            platform=platform,
            parent=parent,
            baseline=baseline,
            strict=bool(strict),
            verified_parent_sha256=parent_sha256,
            parent_identity=parent_identity,
            verified_baseline_sha256=baseline_sha256,
        )
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as work:
        tmp = Path(work)
        publish = tmp / "publish"
        publish.mkdir()
        parent_link_before = _store_identity(os.lstat(parent))
        parent_stat = os.stat(parent)
        parent_stat_before = _store_identity(parent_stat)
        baseline_link_before = _store_identity(os.lstat(baseline))
        baseline_stat_before = _store_identity(os.stat(baseline))
        if baseline_targets_stat is not None and baseline_stat_before != baseline_targets_stat:
            raise ValueError("Inputs changed during subtraction")
        digest = None if strict else _parent_digest(parent, parent_stat, parent_sha256, parent_identity)
        if digest is None:
            parent_info = artifact(parent)
        else:
            parent_info = dict(path=str(parent), size=parent_stat.st_size, sha256=digest)
        if (
            not strict
            and baseline_sha256 is not None
            and _HEX64_RE.fullmatch(str(baseline_sha256))
        ):
            baseline_info = dict(path=str(baseline), size=baseline_stat_before[2], sha256=str(baseline_sha256))
        else:
            baseline_info = artifact(baseline)
        mapper = shutil.which("minimap2")
        if not mapper:
            raise FileNotFoundError("minimap2")
        version = subprocess.check_output([mapper, "--version"], text=True).strip()
        argv = [
            mapper,
            "-x",
            "map-" + platform,
            "--secondary=yes",
            "-N",
            "5",
            "-I",
            str(max(8, math.ceil(baseline.stat().st_size / 1e9) + 1)) + "G",
        ]
        if minimap_filter_norm is not None:
            argv.extend(["-f", minimap_filter_norm])
        if mid_occ_bounds is not None:
            argv.extend(["-U", f"{mid_occ_bounds[0]},{mid_occ_bounds[1]}"])
        argv.extend(["-t", str(threads), str(baseline), str(parent)])
        alignments = tmp / "whole.paf"
        baseline_lengths, baseline_gaps = (
            baseline_targets if baseline_targets is not None else targets(baseline)
        )
        with alignments.open("wb") as out, (tmp / "mapper.log").open("w+b") as log:
            subprocess.run(argv, stdout=out, stderr=log, check=True)
            log.seek(0)
            lines = log.read().decode("utf-8", errors="replace")
        single_part_ok, parts, fail_closed_reason = _verify_single_part_diagnostics(
            lines, len(baseline_lengths), sum(baseline_lengths.values())
        )
        # Per-part or unverified-inventory alignments have no global uniqueness
        # evidence. Do not parse them as a depth profile or authorize subtraction.
        ctx = (
            context(
                baseline,
                alignments,
                baseline_targets=(baseline_lengths, baseline_gaps),
                extra_protected=extra_canonical or None,
            )
            if single_part_ok
            else dict(summary={}, dv_summary={"count": 0}, ont_dv=0.025)
        )
        lim = thresholds(
            platform,
            ctx,
            seed_len,
            edge,
            min_gap_dist,
            motif,
            tel_n,
            tel_r,
            tel_mm,
            score_ratio=score_ratio_norm,
        )
        reasons = Counter()
        total = total_bp = sub = sub_bp = term_safe = term_safe_bp = 0
        output = publish / ("filtered_" + platform + ".fa")
        output_fai = publish / ("filtered_" + platform + ".fa.fai")
        audit = publish / "subtracted_ids.txt.gz"
        term_audit = publish / "terminal_safe_ids.txt.gz"
        out_hasher = hashlib.sha256()
        fai_hasher = hashlib.sha256()
        out_offset = 0
        fai_bytes_written = 0
        inline_fai_uniform = True
        with ExitStack() as stack:
            store = stack.enter_context(FaiReadStore(parent, directory=tmp))
            accumulator = None
            tel_motif_ordinals = None
            if single_part_ok:
                accumulator = PAFAccumulator(store.iter_record_lengths(), ctx, lim)
                add = accumulator.add_fast
                for row_fields in _iter_paf_fast(alignments):
                    add(*row_fields)
                if lim["motif"] and int(threads) > 1 and parent.stat().st_size >= _PARALLEL_MOTIF_MIN_BYTES:
                    tel_motif_ordinals = _scan_telomere_motifs_parallel(
                        parent, store, accumulator.paf_ok_mask(), lim, int(threads)
                    )
            dest = stack.enter_context(output.open("wb", buffering=4 << 20)) if mode == "auto" else None
            fai_dest = stack.enter_context(output_fai.open("wb", buffering=1 << 20)) if mode == "auto" else None
            audit_stream = stack.enter_context(audit.open("wb", buffering=1 << 20))
            ids = stack.enter_context(gzip.GzipFile(filename="", fileobj=audit_stream, mode="wb", mtime=0))
            term_stream = stack.enter_context(term_audit.open("wb", buffering=1 << 20))
            term_ids = stack.enter_context(gzip.GzipFile(filename="", fileobj=term_stream, mode="wb", mtime=0))
            need_serial_motif = bool(single_part_ok and lim["motif"] and tel_motif_ordinals is None)
            need_parent_read = (mode == "auto") or need_serial_motif
            store._check()
            parent_reader = (
                stack.enter_context(parent.open("rb", buffering=4 << 20)) if need_parent_read else None
            )
            parent_fd = parent_reader.fileno() if parent_reader is not None else -1
            if parent_reader is not None and _store_identity(os.fstat(parent_fd)) != parent_stat_before:
                raise ValueError("Inputs changed before subtraction write pass")
            records = _parent_records(store._rows, parent_fd, accumulator, fail_closed_reason,
                                      dest is not None, need_serial_motif, tel_motif_ordinals)
            for key, length, yes, why, is_term, desc, seq_bytes, seq_line in records:
                if yes and need_serial_motif and _has_telomere_motif(seq_bytes.decode("ascii"), lim):
                    yes, why = False, "telomere_motif"
                total += 1
                total_bp += length
                key_line = (key + "\n").encode("utf-8")
                if is_term:
                    term_safe += 1
                    term_safe_bp += length
                    term_ids.write(key_line)
                if yes:
                    sub += 1
                    sub_bp += length
                    ids.write(key_line)
                else:
                    reasons[why] += 1
                    if dest is not None:
                        hdr_line = (">" + desc + "\n").encode("utf-8")
                        dest.write(hdr_line)
                        dest.write(seq_line)
                        out_hasher.update(hdr_line)
                        out_hasher.update(seq_line)
                        seq_start_out = out_offset + len(hdr_line)
                        out_offset = seq_start_out + len(seq_line)
                        if length > 0:
                            fai_line = f"{key}\t{length}\t{seq_start_out}\t{length}\t{length + 1}\n".encode("utf-8")
                            fai_dest.write(fai_line)
                            fai_hasher.update(fai_line)
                            fai_bytes_written += len(fai_line)
                        else:
                            inline_fai_uniform = False
            store._check()
            if total != len(store._rows):
                raise ValueError("Inconsistent parent library size during subtraction")
        if mode == "auto":
            if not inline_fai_uniform:
                output_fai.unlink(missing_ok=True)
                with FaiReadStore(output, directory=publish):
                    pass
                out_info = artifact(output, directory / output.name)
                fai_info = artifact(output_fai, directory / output_fai.name)
            else:
                out_info = dict(
                    path=str((directory / output.name).resolve()),
                    size=out_offset,
                    sha256=out_hasher.hexdigest(),
                )
                fai_info = dict(
                    path=str((directory / output_fai.name).resolve()),
                    size=fai_bytes_written,
                    sha256=fai_hasher.hexdigest(),
                )
        else:
            out_info = parent_info
            fai = Path(str(parent) + ".fai")
            if fai.is_file():
                fai_info = artifact(fai)
            elif (tmp / fai.name).is_file():
                (tmp / fai.name).rename(publish / fai.name)
                fai_info = artifact(publish / fai.name, directory / fai.name)
            else:
                fai_info = None  # Irregular wrapping cannot be encoded by a standard FAI.
        if (
            _store_identity(os.lstat(parent)) != parent_link_before
            or _store_identity(os.stat(parent)) != parent_stat_before
            or _store_identity(os.lstat(baseline)) != baseline_link_before
            or _store_identity(os.stat(baseline)) != baseline_stat_before
        ):
            raise ValueError("Inputs changed during subtraction")
        if strict and (artifact(parent) != parent_info or artifact(baseline) != baseline_info):
            raise ValueError("Inputs changed during subtraction")
        retained_bp = total_bp - sub_bp
        term_art = artifact(term_audit, directory / term_audit.name)
        receipt = dict(
            schema=SCHEMA,
            mode=mode,
            platform=platform,
            options=opts,
            parent_fasta=parent_info,
            baseline_fasta=baseline_info,
            minimap2=dict(path=mapper, version=version, argv=argv, sha256=content_hash(mapper)),
            index_parts=parts,
            fail_closed_reason=fail_closed_reason,
            thresholds=lim,
            depth_summary=ctx["summary"],
            dv_summary=ctx["dv_summary"],
            counts=dict(
                total=total,
                retained=total - sub,
                subtracted=sub,
                output_reads=total if mode == "shadow" else total - sub,
                output_bp=total_bp if mode == "shadow" else retained_bp,
                retention_reasons=dict(reasons),
                total_bp=total_bp,
                retained_bp=retained_bp,
                retained_bp_fraction=retained_bp / total_bp if total_bp else 1,
            ),
            output_fasta=out_info,
            output_fai=fai_info,
            subtracted_ids=artifact(audit, directory / audit.name),
            terminal_safe=dict(
                **term_art,
                distance_bp=TERMINAL_SAFE_DIST,
                reads=term_safe,
                bp=term_safe_bp,
                bp_fraction=term_safe_bp / total_bp if total_bp else 1,
            ),
        )
        (publish / "read-subtraction.json").write_text(json.dumps(receipt, sort_keys=True, indent=2) + "\n")
        os.rename(publish, directory)
        print(
            f"Read subtraction ({mode}, {platform}): {sub}/{total} classified interior; "
            f"{receipt['counts']['output_reads']} reads in effective pool; "
            f"terminal_safe={term_safe}/{total} ({receipt['terminal_safe']['bp_fraction']:.1%} bp). "
            f"Receipt: {directory}/read-subtraction.json"
        )
        return out_info["path"]


def route(options, parent, platform, root, seed_len):
    mode = options.get("read_subtraction", "off")
    directory = Path(root) / "read-subtraction" / platform
    if mode == "off":
        if directory.exists():
            raise ValueError("Existing subtraction pool; use matching settings or a fresh output")
        return parent
    if (
        mode == "auto"
        and not directory.exists()
        and any(
            (Path(root) / name).exists()
            for name in (
                "reads.idx",
                platform + "_reads.idx",
                platform + "_reads_part",
                "families.json",
                "part1.telo.reads",
            )
        )
    ):
        raise ValueError("Cannot change the pool underneath existing artifacts; use a fresh output")
    effective = run(
        parent,
        options.get("baseline"),
        platform,
        directory,
        mode=mode,
        threads=options.get("thread") or 1,
        seed_len=seed_len,
        edge=500 if options.get("edge") is None else options["edge"],
        min_gap_dist=options.get("read_subtraction_min_gap_dist_" + platform),
        motif=options.get("read_subtraction_motif") or options.get("motif"),
        tel_n=options.get("tel_n", 100),
        tel_r=options.get("tel_r", 0.6),
        tel_mm=options.get("tel_mm", 0),
        protected_flanks=options.get("protected_flanks"),
        extra_protected_intervals=options.get("extra_protected_intervals"),
    )
    parts = Path(root) / (platform + "_reads_part")
    if mode == "auto" and parts.is_dir() and any(parts.glob("*.fa*")):
        verify_parts(effective, parts)
    return effective


def parts_binding(pool, parts):
    """Bind local rough-screen input to precisely the classified pool, not its parent."""
    receipt = Path(pool).resolve().parent / "read-subtraction.json"
    return {
        "receipt_sha256": content_hash(receipt),
        "pool_sha256": content_hash(pool),
        "files": {part.name: content_hash(part) for part in sorted(Path(parts).glob("*.fa*"))},
    }


def verify_parts(pool, parts):
    marker = Path(parts) / "subtraction-parts.json"
    if not marker.is_file() or json.loads(marker.read_text()) != parts_binding(pool, parts):
        raise ValueError("Changed or unbound subtracted FASTA parts: " + str(parts))


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "--motif-scan-worker":
        _run_motif_scan_worker_stdio()
        sys.exit(0)
    raise SystemExit("Usage: ReadSubtraction.py --motif-scan-worker")
