"""Bounded terminal tandem search. All intervals are forward, zero-based, half-open.

A tract is not a locus certificate. Neither one authorizes replacing original DNA.
"""

from collections import Counter
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re

CAP = 20000
DNA = frozenset("ACGT")
POLICY = "terminal-tandem-v1"


def rc(s):
    return s.translate(str.maketrans("ACGT", "TGCA"))[::-1]


def digest(s):
    return sha256(s.encode()).hexdigest()


def seal(d):
    return digest(json.dumps(d, sort_keys=True, separators=(",", ":"), allow_nan=False))


def _distances(pattern, text):
    """Myers bit-vector global edit distance to each successive text prefix."""
    m = len(pattern)
    top = 1 << (m - 1)
    masks = {c: 0 for c in DNA}
    for i, c in enumerate(pattern):
        masks[c] |= 1 << i
    vp, vn, score = -1, 0, m
    for c in text:
        eq = masks.get(c, 0)
        x = eq | vn
        d = (((x & vp) + vp) ^ vp) | x
        plus, minus = vn | ~(d | vp), vp & d
        score += bool(plus & top) - bool(minus & top)
        plus = (plus << 1) | 1
        vp, vn = (minus << 1) | ~(d | plus), plus & d
        yield score


def _periods(s):
    # Short terminal tracts must not disappear into a longer nonperiodic tile.
    votes = Counter()
    for n in (192, 650, 1550, 3000):
        t = s[:n]
        k = 9
        last = {}
        hist = Counter()
        for i in range(len(t) - k + 1):
            w = t[i : i + k]
            prev = last.get(w)
            last[w] = i
            if prev is not None and 1 <= i - prev <= 500:
                hist[i - prev] += 1
        # Bit-parallel self-identity: scan every admissible lag, even when
        # substitutions destroy most exact 9-mers. Correct for base composition.
        if len(t) >= 120:
            masks = [int.from_bytes(bytes(ch == base for ch in t), "little") for base in "ACGT"]
            background = sum((t.count(base) / len(t)) ** 2 for base in "ACGT")
            lags = []
            for lag in range(1, min(500, len(t) // 3) + 1):
                ident = sum((mask & (mask >> (8 * lag))).bit_count() for mask in masks) / (len(t) - lag)
                if ident >= max(0.55, background + 0.15):
                    lags.append((ident, lag))
            for ident, lag in sorted(lags, key=lambda x: (-x[0], x[1]))[:6]:
                votes[lag] += ident
        for p, count in hist.most_common(8):
            if count >= max(4, len(t) // 80):
                votes[p] += count / len(t)
                # Copies with an occasional indel can nominate p+1 or 2p+1.
                for v in {p - 1, p + 1, p // 2, (p + 1) // 2}:
                    if 1 <= v <= 500:
                        votes[v] += 0.01
    return sorted(set(range(1, 10)).union(p for p, _ in votes.most_common(16)))


def _fit(s, motif):
    p = len(motif)
    block = motif * max(1, (36 + p - 1) // p)
    n = len(block)
    jitter = max(1, n // 9)
    pos = edits = copies = 0
    while pos + n - jitter <= len(s):
        if s.startswith(block, pos):
            end, err = n, 0
        else:
            choices = [
                (e, abs(i - n), i)
                for i, e in enumerate(_distances(block, s[pos : pos + n + jitter]), 1)
                if i >= n - jitter
            ]
            err, _, end = min(choices)
            if err > n * 0.24:
                break
        pos += end
        edits += err
        copies += n // p
    if copies < 3:
        return 0, 0
    # Resolve the last partial copy at base resolution, not the end of a tile.
    extra = 0
    while pos + extra < len(s) and extra < n and s[pos + extra] == block[extra]:
        extra += 1
    # A noisy last full block may include an unrelated suffix. Trim that suffix
    # to the last matching run, never infer a cut through an unknown base.
    if not extra and pos < len(s) and pos >= n:
        for off in range(min(n // 3, pos)):
            if s[pos - off - min(5, p) : pos - off] == block[-min(5, p) :]:
                pos -= off
                break
    end = pos + extra
    if edits and end > 2 * n:
        # If an otherwise exact array ends part way through the final fitted
        # block, the permissive full-copy edit budget can borrow complex bases.
        exact = 0
        while exact + n <= end and s.startswith(block, exact):
            exact += n
        while exact < end and s[exact] == motif[exact % p]:
            exact += 1
        if end - exact <= n:
            return exact, 1.0
    return end, 1 - edits / max(1, pos)


@lru_cache(maxsize=256)
def _terminal(tip, cap):
    s = re.match("[ACGT]*", tip).group()
    best = (0, 0.0, "")
    for p in _periods(s):
        if len(s) < max(120, 3 * p):
            continue
        # Use a phase-aligned interior copy as well as the (potentially noisy) tip.
        copies = [s[i * p : (i + 1) * p] for i in range(min(7, len(s) // p))]
        consensus = "".join(Counter(col).most_common(1)[0][0] for col in zip(*copies))
        motifs = list(dict.fromkeys([consensus, *copies[:3]]))
        for motif in motifs:
            if p > 1 and (motif + motif).find(motif, 1) < p:
                continue
            length, ident = _fit(s, motif)
            if length < max(120, 3 * p) or ident < 0.75:
                continue
            # Fitting one extra accidental copy must not beat the exact primitive
            # period over thousands of bases. Penalize copy edits in the score.
            if length * ident**2 > best[0] * best[1] ** 2 + 0.01:
                best = length, ident, motif
        if best[0] >= len(s) - 1 and best[1] >= 0.99:
            break
    length, ident, motif = best
    if not length:
        return ("indeterminate" if len(s) < min(120, len(tip)) else "none"), 0, 0.0, ""
    return (
        ("indeterminate" if length > cap or length == len(s) < len(tip) else "tract"),
        length,
        ident,
        motif,
    )


def terminal(seq, side, cap=CAP):
    """side L means a left boundary (prefix), R means a right boundary (suffix)."""
    if side not in ("L", "R") or not 0 < cap <= CAP:
        raise ValueError("Invalid tract search")
    tip = (seq[: cap + 1500] if side == "L" else seq[-cap - 1500 :][::-1]).upper()
    status, n, identity, m = _terminal(tip, cap)
    return dict(
        status=status,
        start=0 if side == "L" else len(seq) - n,
        end=n if side == "L" else len(seq),
        length=n,
        period=len(m),
        motif=m if side == "L" else m[::-1],
        identity=round(identity, 5),
    )


def homologous_tract(a, b):
    if any(not t["period"] for t in (a, b)):
        return False
    x, y = sorted((a["motif"], b["motif"]), key=len)
    mult = round(len(y) / len(x))
    x *= mult
    if not x or abs(len(x) - len(y)) > max(1, 0.12 * len(y)):
        return False
    if y in (x + x) and len(x) == len(y):
        return True
    # Only nominate phases with shared seeds for large divergent monomers.
    phases = (
        range(len(x))
        if len(x) <= 32
        else {
            (j - i) % len(x)
            for i in range(0, len(y) - 5, 5)
            for j in range(len(x))
            if (x + x).startswith(y[i : i + 5], j)
        }
    )
    return any(list(_distances(x[i:] + x[:i], y))[-1] <= 0.20 * max(len(x), len(y)) for i in phases)


def clean_core(seq):
    if len(seq) < 3000 or set(seq) - DNA:
        return False
    for i in range(0, len(seq) - 499, 500):
        part = seq[i : i + 1500]
        words = [part[j : j + 15] for j in range(len(part) - 14)]
        if len(set(words)) < 0.80 * len(words) or terminal(part, "L")["length"] >= 120:
            return False
    return True


def outer_probes(core, donor, *, identity, floor, mapq=None):
    if identity < floor or (mapq is not None and not 30 <= mapq < 255) or not clean_core(core):
        return []
    hits = []
    prev = -1
    for i in range(0, len(core) - 30, 251):
        word = core[i : i + 31]
        j = donor.find(word)
        if j <= prev or donor.find(word, j + 1) >= 0 or abs(j - i) > max(50, int(0.12 * len(core))):
            continue
        hits.append((i, word))
        prev = j
    return hits


def genomic_unique(path, words, chromosome=None, *, locations=False):
    """Both strands of the complete baseline, not a cropped mapping target."""
    words = set(words)
    if not path or not words:
        return {} if locations else set()
    path = Path(path).resolve()

    def stamp():
        st = path.stat()
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

    before = stamp()
    keys = tuple(sorted({min(w, rc(w)) for w in words if len(w) == 31 and not set(w) - DNA}))
    unique = _census(str(path), before, keys, chromosome)
    if before != stamp():
        raise ValueError("Baseline changed during locus census")
    if locations:
        # Coordinates are for the requested forward word, not its reverse copy.
        return {w: unique[k][1:] for w in words if (k := min(w, rc(w))) in unique and unique[k][0] == w}
    return {w for w in words if min(w, rc(w)) in unique}


@lru_cache(maxsize=12)
def _census(path, stamp, keys, chromosome):
    # Cache only bounded batches, not reference sequences. Chunk overlap is 30
    # bases, so each 31-mer start is counted exactly once, even at line wraps.
    counts = Counter()
    on_target = {}
    lookup = {s: w for w in keys for s in (w, rc(w))}
    active = set(lookup)

    def blocks():
        with Path(path).open() as f:
            buf = []
            size = 0
            carry = ""
            offset = 0
            at_line = True
            header = False
            name = None
            while True:
                chunk = f.readline(1 << 20)
                new_header = at_line and chunk.startswith(">")
                if at_line:
                    header = new_header
                at_line = chunk.endswith("\n")
                if not chunk or new_header or size >= 1 << 20:
                    if buf:
                        s = carry + "".join(buf)
                        yield name, offset - len(carry), s
                        offset += size
                        carry = s[-30:]
                        buf = []
                        size = 0
                    if not chunk:
                        break
                    if new_header:
                        carry = ""
                        offset = 0
                        name = chunk[1:].split()[0]
                        continue
                if not header:
                    text = chunk.strip().upper()
                    buf.append(text)
                    size += len(text)

    for name, start, s in blocks():
        for word in tuple(active):
            pos = s.find(word)
            if pos >= 0:
                key = lookup[word]
                counts[key] += 1 + int(s.find(word, pos + 1) >= 0)
                if chromosome is None or chromosome == name:
                    on_target[key] = (word, name, start + pos)
                if counts[key] >= 2:
                    active.difference_update((key, rc(key)))
        if not active:
            break
    return {w: coord for w, coord in on_target.items() if counts[w] == 1}


def placed(probes, unique):
    hits = [(i, w) for i, w in probes if w in unique]
    return len(hits) >= 3 and hits[-1][0] - hits[0][0] >= 2000


def replacement_plan(left, right, query, strand, q0, q1, l, r, *, source):
    if (
        strand not in ("+", "-")
        or not 0 <= q0 < q1 <= len(query)
        or not (0 <= l < len(left) and 0 <= r < len(right) and 0 < max(l, r) <= CAP)
    ):
        raise ValueError("Invalid tandem splice")
    a, b = (q0, q1) if strand == "+" else (len(query) - q1, len(query) - q0)
    payload = query[a:b] if strand == "+" else rc(query[a:b])
    if set(payload) - DNA:
        raise ValueError("Uncalled tandem splice")
    body = dict(
        schema="tandem-replacement-v1",
        mode="tandem_replacement",
        source=source,
        inputs=[digest(left), digest(right), digest(query)],
        strand=strand,
        raw=[a, b],
        left_trim=l,
        right_trim=r,
        payload_bp=len(payload),
        payload_sha256=digest(payload),
        net_added_vs_called=len(payload) - l - r,
        delivery="diagnostic_only",
    )
    return dict(body, sha256=seal(body))


def evaluate_plan(plan, left, right, query, *, isolated=False):
    if not isolated:
        raise ValueError("Changed-flank plan requires explicit isolated evaluation")
    a, b = plan["raw"]
    s = plan["strand"]
    x, y = (a, b) if s == "+" else (len(query) - b, len(query) - a)
    if (
        replacement_plan(
            left, right, query, s, x, y, plan["left_trim"], plan["right_trim"], source=plan["source"]
        )
        != plan
    ):
        raise ValueError("Changed tandem plan or inputs")
    return (
        left[: len(left) - plan["left_trim"]]
        + (query[a:b] if s == "+" else rc(query[a:b]))
        + right[plan["right_trim"] :]
    )


def backoff_plan(sequence, side, legacy):
    tract = terminal(sequence, side)
    if tract["status"] == "none":
        if not legacy or len(sequence) <= 3000:
            return None
        mode = "legacy"
        distance = 2000
    else:
        distance = tract["length"] + 100
        mode = "tandem"
        if tract["status"] != "tract" or distance > CAP or len(sequence) - distance < 5000:
            return None
        core = (
            sequence[distance : distance + 3000]
            if side == "L"
            else sequence[len(sequence) - distance - 3000 : len(sequence) - distance]
        )
        if not clean_core(core.upper()):
            return None
    trimmed = sequence[distance:] if side == "L" else sequence[:-distance]
    return dict(mode=mode, distance=distance, side=side, tract=tract, seed=digest(trimmed))


def mapped_tip(ref, donor, bounds, side, *, core_bp=3000, floor=0.97):
    """Locate the tract boundary on a co-oriented molecule. The MUMmer block
    bounds the search, but the two cuts are established by matching base-level
    landmarks, not by subtracting a clipped length from a show-coords endpoint.
    """
    rs, re, qs, qe = bounds
    if not (0 <= rs < re <= len(ref) and 0 <= qs < qe <= len(donor)):
        return None
    tract = terminal(ref, side)
    if tract["status"] != "tract":
        return None
    cut = tract["start"] if side == "R" else tract["end"]
    lo, hi = (cut - core_bp, cut) if side == "R" else (cut, cut + core_bp)
    if lo < rs or hi > re:
        return None
    core = ref[lo:hi]
    match = donor[qs:qe]
    # Both core endpoints must resolve uniquely within the actual mapped block.
    anchor = 31
    first, last = core[:anchor], core[-anchor:]
    a, b = match.find(first), match.find(last)
    if a < 0 or b <= a or match.find(first, a + 1) >= 0 or match.find(last, b + 1) >= 0:
        return None
    other = match[a : b + anchor]
    n = max(len(core), len(other))
    if abs(len(core) - len(other)) > n * (1 - floor):
        return None
    identity = 1 - list(_distances(core, other))[-1] / n if core != other else 1.0
    probes = outer_probes(core, other, identity=identity, floor=floor)
    if not probes:
        return None
    qcut = qs + (b + anchor if side == "R" else a)
    counterpart = terminal(donor[qcut:] if side == "R" else donor[:qcut], "L" if side == "R" else "R")
    if not homologous_tract(tract, counterpart):
        return None
    return dict(
        ref_cut=cut,
        query_cut=qcut,
        tract=tract,
        donor_tract=counterpart,
        probes=probes,
        core=[lo, hi],
        query_core=[qs + a, qs + b + anchor],
        identity=identity,
    )
