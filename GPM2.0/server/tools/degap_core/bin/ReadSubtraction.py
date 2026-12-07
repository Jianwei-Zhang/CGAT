"""Experimental whole-library routing; shadow never changes the evidence pool."""

from array import array
from bisect import bisect_left
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import lru_cache
import gzip
import json
import math
import os
from pathlib import Path
import re
import shutil
from statistics import median
import subprocess
import sys
import tempfile

from FamilyTools import content_hash
from ReadStore import FaiReadStore, iter_fasta_range

SCHEMA = "degap.read-subtraction.v1"
BIN = 10_000
EXPECTED_TAG_TYPES = {"tp": "A", "s1": "i", "s2": "i", "dv": "f", "cm": "i", "rl": "i"}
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
)
_FLAG_SEEN = 1
_FLAG_BAD_COORD = 2
_FLAG_SPLIT_OR_AMBIG = 4
_FLAG_BAD_TAG = 8
_FLAG_SEC_BAD_S1 = 16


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
                if name is None or re.search(rb"\s", seq):
                    raise ValueError("Invalid baseline FASTA")
                pos = lengths[name]
                for match in re.finditer(b"[Nn]+", seq):
                    lo, hi = pos + match.start(), pos + match.end()
                    if gaps[name] and gaps[name][-1][1] == lo:
                        lo = gaps[name].pop()[0]
                    gaps[name].append((lo, hi))
                lengths[name] += len(seq)
            beginning = block.endswith(b"\n")
    if not lengths:
        raise ValueError("Empty baseline")
    return lengths, gaps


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


def _valid(r, lengths):
    return (
        lengths.get(r["t"]) == r["tl"]
        and 0 <= r["ts"] < r["te"] <= r["tl"]
        and 0 <= r["qs"] < r["qe"] <= r["ql"]
        and r["strand"] in ("+", "-")
        and 0 <= r["mq"] <= 255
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


def context(baseline, alignments, *, baseline_targets=None):
    lengths, gaps = baseline_targets if baseline_targets is not None else targets(baseline)
    bins = {t: [0] * ((n + BIN - 1) // BIN) for t, n in lengths.items()}
    dvs = Counter()
    for r in paf(alignments):
        if not _valid(r, lengths):
            raise ValueError("Invalid alignment coordinates/target: " + r["q"])
        if _record_tp(r) != "P":
            continue
        t, lo, hi = r["t"], r["ts"], r["te"]
        for i in range(lo // BIN, (hi - 1) // BIN + 1):
            bins[t][i] += min(hi, (i + 1) * BIN) - max(lo, i * BIN)
        dv = r["tags"].get("dv")
        if _tag_type_ok(r, "dv") and _is_finite_number(dv) and 0 <= dv <= 1:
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
    return dict(
        lengths=lengths,
        gaps=gaps,
        protected=protected,
        summary=summary,
        ont_dv=min(0.04, max(0.015, m + 2 * mad)) if n >= 100 else 0.025,
        dv_summary=dict(count=n, median=m, mad=mad),
    )


def thresholds(platform, ctx, seed_len, edge, min_gap_dist, motif, tel_n=100, tel_r=0.6, tel_mm=0):
    hifi = platform == "hifi"
    floor = 100000 if hifi else 300000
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
        score_ratio=0.80,
        max_secondaries=5,
        depth_bin=BIN,
        depth_low=0.5,
        depth_high=1.5,
        short_scaffold=200000,
    )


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


def _run_motif_scan_worker_stdio():
    header = sys.stdin.buffer.readline()
    if not header:
        raise ValueError("Empty motif scan worker payload")
    cfg = json.loads(header.decode("utf-8"))
    mask = sys.stdin.buffer.read()
    flagged = _telomere_motif_chunk_worker(
        (cfg["parent"], cfg["start_byte"], cfg["end_byte"], cfg["start_ord"], mask, cfg["limits"])
    )
    sys.stdout.write(json.dumps(flagged))
    sys.stdout.flush()


def _dispatch_motif_chunk(args):
    parent_str, start_byte, end_byte, start_ord, slice_bytes, limits = args
    header = json.dumps(
        {
            "parent": parent_str,
            "start_byte": start_byte,
            "end_byte": end_byte,
            "start_ord": start_ord,
            "limits": limits,
        },
        separators=(",", ":"),
    ).encode("utf-8") + b"\n"
    proc = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve()), "--motif-scan-worker"],
        input=header + slice_bytes,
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
    step = max(1, (count + workers - 1) // workers)
    chunks = []
    start_byte = 0
    start_ord = 0
    for i, row in enumerate(store._rows.values()):
        if i % step == 0:
            start_byte = row[0]
            start_ord = i
        if (i + 1) % step == 0 or i + 1 == count:
            end_byte = row[2]
            slice_bytes = bytes(paf_ok_mask[start_ord : i + 1])
            if any(slice_bytes):
                chunks.append((str(parent), start_byte, end_byte, start_ord, slice_bytes, limits))
    if not chunks:
        return set()
    flagged = set()
    with ThreadPoolExecutor(max_workers=min(workers, len(chunks))) as pool:
        for part in pool.map(_dispatch_motif_chunk, chunks):
            flagged.update(part)
    return flagged


class PAFAccumulator:
    """Bounded O(1)-per-read streaming state for arbitrary/interleaved PAF ordering."""

    def __init__(self, read_lengths, ctx, limits):
        n = len(read_lengths)
        self._ordinal = {key: i for i, key in enumerate(read_lengths)}
        self._lengths = array("Q", read_lengths.values())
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


def verify(receipt, *, platform, output=None, baseline=None, parent=None):
    if (
        receipt["schema"] != SCHEMA
        or receipt["platform"] != platform
        or receipt["mode"] not in ("shadow", "auto")
    ):
        raise ValueError("Invalid subtraction receipt")
    for key, expected in [
        ("baseline_fasta", baseline),
        ("parent_fasta", parent),
        ("output_fasta", output),
        ("output_fai", None),
        ("subtracted_ids", None),
    ]:
        info = receipt[key]
        if key == "output_fai" and info is None and receipt["mode"] == "shadow":
            continue
        if expected and Path(info["path"]).resolve() != Path(expected).resolve():
            raise ValueError("Mismatched subtraction binding: " + key)
        if artifact(info["path"]) != info:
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
):
    if mode == "off":
        return parent
    if min_gap_dist is not None and min_gap_dist < 0 or int(edge) < 0 or int(seed_len) < 0:
        raise ValueError("Distances must be nonnegative")
    if mode not in ("auto", "shadow") or platform not in ("ont", "hifi") or not baseline:
        raise ValueError("Subtraction requires a whole-genome baseline and known platform/mode")
    if motif and not re.fullmatch("[ACGT]+", motif.upper()):
        raise ValueError("Invalid subtraction motif")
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
    if directory.exists():
        receipt = json.loads((directory / "read-subtraction.json").read_text())
        if receipt["mode"] != mode or receipt["options"] != opts:
            raise ValueError("Subtraction settings changed; use a fresh output")
        return verify(receipt, platform=platform, parent=parent, baseline=baseline)
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as work:
        tmp = Path(work)
        publish = tmp / "publish"
        publish.mkdir()
        parent_info, baseline_info = artifact(parent), artifact(baseline)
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
            "-t",
            str(threads),
            str(baseline),
            str(parent),
        ]
        alignments = tmp / "whole.paf"
        baseline_lengths, baseline_gaps = targets(baseline)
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
            context(baseline, alignments, baseline_targets=(baseline_lengths, baseline_gaps))
            if single_part_ok
            else dict(summary={}, dv_summary={"count": 0}, ont_dv=0.025)
        )
        lim = thresholds(platform, ctx, seed_len, edge, min_gap_dist, motif, tel_n, tel_r, tel_mm)
        reasons = Counter()
        total = total_bp = sub = sub_bp = 0
        output = publish / ("filtered_" + platform + ".fa")
        audit = publish / "subtracted_ids.txt.gz"
        with ExitStack() as stack:
            store = stack.enter_context(FaiReadStore(parent, directory=tmp))
            accumulator = None
            tel_motif_ordinals = None
            if single_part_ok:
                read_lengths = {key: row[3] for key, row in store._rows.items()}
                accumulator = PAFAccumulator(read_lengths, ctx, lim)
                for rec in paf(alignments):
                    accumulator.add(rec)
                if lim["motif"] and int(threads) > 1 and parent.stat().st_size >= _PARALLEL_MOTIF_MIN_BYTES:
                    tel_motif_ordinals = _scan_telomere_motifs_parallel(
                        parent, store, accumulator.paf_ok_mask(), lim, int(threads)
                    )
            dest = stack.enter_context(output.open("w", buffering=4 << 20)) if mode == "auto" else None
            audit_stream = stack.enter_context(audit.open("wb", buffering=1 << 20))
            ids = stack.enter_context(gzip.GzipFile(filename="", fileobj=audit_stream, mode="wb", mtime=0))
            for idx, (key, desc, seq) in enumerate(iter_fasta_range(parent, 0, parent.stat().st_size)):
                if len(seq) != store.record_length(key):
                    raise ValueError("Parent index length mismatch: " + key)
                if single_part_ok:
                    if tel_motif_ordinals is not None:
                        if accumulator._ordinal.get(key) != idx:
                            raise ValueError("Parent index order mismatch: " + key)
                        yes, why = accumulator.paf_verdict_idx(idx)
                        if yes and idx in tel_motif_ordinals:
                            yes, why = False, "telomere_motif"
                    else:
                        yes, why = accumulator.verdict(key, seq)
                else:
                    yes, why = False, fail_closed_reason
                total += 1
                total_bp += len(seq)
                if yes:
                    sub += 1
                    sub_bp += len(seq)
                    ids.write((key + "\n").encode())
                else:
                    reasons[why] += 1
                    if dest:
                        dest.write(">" + desc + "\n" + seq + "\n")
            if total != len(store):
                raise ValueError("Inconsistent parent library size during subtraction")
        if mode == "auto":
            with FaiReadStore(output, directory=publish):
                pass
            out_info = artifact(output, directory / output.name)
            fai = Path(str(output) + ".fai")
            fai_info = artifact(fai, directory / fai.name)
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
        if artifact(parent) != parent_info or artifact(baseline) != baseline_info:
            raise ValueError("Inputs changed during subtraction")
        retained_bp = total_bp - sub_bp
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
        )
        (publish / "read-subtraction.json").write_text(json.dumps(receipt, sort_keys=True, indent=2) + "\n")
        os.rename(publish, directory)
        print(
            f"Read subtraction ({mode}, {platform}): {sub}/{total} classified interior; "
            f"{receipt['counts']['output_reads']} reads in effective pool. Receipt: {directory}/read-subtraction.json"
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
