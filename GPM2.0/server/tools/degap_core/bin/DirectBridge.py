"""Nominate bridges from original molecules, never from a composed draft.

Coordinates in the evidence are zero-based half-open, including on reverse hits.
The reference of a PAF is the set of original gap-facing windows.
"""

import difflib
import hashlib
import re
import subprocess
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

MAX_REPEAT_CLIP = 20000
MAX_NEGATIVE_GAP_OVERLAP = 25000
REPEAT_BOUNDARY_BP = 1000
REPEAT_TOP_KMER_FRAC = 0.60
REPEAT_COSINE_FLOOR = 0.85
# Cap minimap2 mid_occ on short (50 kb) wings so pure-satellite flanks cannot
# escalate quantile(1-f) to the default 500 ceiling and livelock chaining.
WING_MINIMIZER_BOUNDS = "40,50"
_CIGAR_RE = re.compile(r"(\d+)([=XID])")


def homologous_overlap(left_seq, right_seq, *, k=21, min_identity=0.94, min_span_frac=0.80):
    """Fast O(N) collinear unique-kmer chain homology check for biological negative-gap overlaps."""
    a, b = left_seq.upper(), right_seq.upper()
    if not a or not b:
        return False
    if a == b:
        return True
    la, lb = len(a), len(b)
    if min(la, lb) < k * 2:
        return _short_clip_similarity(a, b) >= min_identity
    if abs(la - lb) > max(120, int(0.12 * max(la, lb))):
        return False
    ca = Counter(a[i : i + k] for i in range(la - k + 1))
    cb = Counter(b[i : i + k] for i in range(lb - k + 1))
    pos_b = {mer: i for i in range(lb - k + 1) if cb[(mer := b[i : i + k])] == 1 and ca.get(mer) == 1}
    anchors = [(i, pos_b[mer]) for i in range(la - k + 1) if (mer := a[i : i + k]) in pos_b]
    if not anchors:
        return _short_clip_similarity(a, b) >= min_identity if max(la, lb) <= 2500 else False
    # Collinear banded chaining on unique k-mers.
    dp = []
    parent = []
    for idx, (ia, ib) in enumerate(anchors):
        best_score, best_prev = k, -1
        # Check recent predecessors (unique anchors are sparse and monotone).
        for j in range(idx - 1, max(-1, idx - 64), -1):
            ja, jb = anchors[j]
            da, db = ia - ja, ib - jb
            if da <= 0 or db <= 0:
                continue
            if abs(da - db) <= max(80, int(0.08 * max(da, db))):
                cand = dp[j] + min(k, da, db)
                if cand > best_score:
                    best_score, best_prev = cand, j
        dp.append(best_score)
        parent.append(best_prev)
    end_idx = max(range(len(dp)), key=dp.__getitem__)
    chain = []
    cur = end_idx
    while cur >= 0:
        chain.append(anchors[cur])
        cur = parent[cur]
    chain.reverse()
    span_a = (chain[-1][0] + k) - chain[0][0]
    span_b = (chain[-1][1] + k) - chain[0][1]
    if span_a < la * min_span_frac or span_b < lb * min_span_frac:
        return False
    # Measure base identity across chained intervals.
    matched = total = 0
    for (a0, b0), (a1, b1) in zip(chain, chain[1:]):
        sa, sb = a[a0:a1], b[b0:b1]
        seg = max(len(sa), len(sb))
        if seg == 0:
            continue
        total += seg
        if len(sa) == len(sb):
            matched += sum(x == y for x, y in zip(sa, sb))
        else:
            matched += int(round(_short_clip_similarity(sa, sb) * seg))
    matched += k
    total += k
    return (matched / total if total else 0.0) >= min_identity


def _project_donor_to_right_wing(donor_pos, r_anchor, qlen):
    """Project oriented donor cut position onto wing_R using exact --eqx CIGAR."""
    qs, qe = r_anchor["query"]
    ts, te = r_anchor["target"]
    q = qs if r_anchor["strand"] == "+" else qlen - qe
    t = ts
    if donor_pos < q:
        if donor_pos >= q - ts:
            return ts - (q - donor_pos)
        return None
    for n, op in re.findall(r"(\d+)([=XID])", r_anchor["cigar"]):
        n = int(n)
        if op in ("=", "X"):
            if q <= donor_pos <= q + n:
                return t + (donor_pos - q)
            q += n
            t += n
        elif op == "I":
            if q <= donor_pos <= q + n:
                return t
            q += n
        else:
            t += n
    return te if donor_pos == q else None


def _project_donor_to_left_wing(donor_pos, l_anchor, qlen):
    """Project oriented donor cut position onto wing_L using exact --eqx CIGAR."""
    qs, qe = l_anchor["query"]
    ts, te = l_anchor["target"]
    q = qs if l_anchor["strand"] == "+" else qlen - qe
    t = ts
    if donor_pos < q:
        return None
    for n, op in re.findall(r"(\d+)([=XID])", l_anchor["cigar"]):
        n = int(n)
        if op in ("=", "X"):
            if q <= donor_pos <= q + n:
                return t + (donor_pos - q)
            q += n
            t += n
        elif op == "I":
            if q <= donor_pos <= q + n:
                return t
            q += n
        else:
            t += n
    if q <= donor_pos <= q + l_anchor["clip"]:
        return te + (donor_pos - q)
    return None


def _prune_dominated_anchors(anchors, side, wing_len):
    """Drop gap-edge repeat monomer echoes strictly dominated by a deep unique-interior anchor."""
    if len(anchors) <= 1:
        return anchors

    def reach(a):
        return (wing_len - a["target"][0]) if side == "L" else a["target"][1]

    out = []
    for a in anchors:
        ra, bpa = reach(a), a["bp"]
        if any(
            b is not a
            and b["strand"] == a["strand"]
            and reach(b) >= ra + 3000
            and b["bp"] >= bpa * 1.5
            for b in anchors
        ):
            continue
        out.append(a)
    return out


def _short_clip_similarity(a, b):
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def _top_kmer_fraction(seq, k=5, top=10):
    if len(seq) < k:
        return 0.0
    counts = Counter(seq[i : i + k] for i in range(len(seq) - k + 1))
    total = sum(counts.values())
    if not total:
        return 0.0
    return sum(n for _, n in counts.most_common(top)) / total


def _has_unique_region(seq, window=1000):
    if len(seq) < window:
        return _top_kmer_fraction(seq) < REPEAT_TOP_KMER_FRAC
    return any(
        _top_kmer_fraction(seq[i : i + window]) < REPEAT_TOP_KMER_FRAC
        for i in range(0, len(seq) - window + 1, window)
    )


@lru_cache(maxsize=256)
def _wing_kmer_profile(wing, block=1000, k=5, top=10):
    """Precompute memoized uniqueness flag and exact block-sum upper bounds for a wing.

    Because the sum of any `top` k-mer counts across disjoint blocks is bounded
    above by the sum of each block's own top-`top` counts (plus `k - 1` boundary
    k-mers per block edge), any slice whose upper bound is < REPEAT_TOP_KMER_FRAC
    is mathematically guaranteed to have exact _top_kmer_fraction < REPEAT_TOP_KMER_FRAC
    without rescanning tens of thousands of 5-mers per alignment.
    """
    has_unique = _has_unique_region(wing, window=block)
    if not has_unique:
        return False, ()
    prefix = [0]
    n = len(wing)
    for start in range(0, n - block + 1, block):
        blk = wing[start : start + block]
        counts = Counter(blk[i : i + k] for i in range(block - k + 1))
        top_sum = sum(c for _, c in counts.most_common(top))
        prefix.append(prefix[-1] + top_sum + (k - 1))
    return True, tuple(prefix)


def _wing_slice_is_repetitive(wing, ts, te, *, block=1000, k=5, top=10):
    """Exact equivalent of _top_kmer_fraction(wing[ts:te]) >= REPEAT_TOP_KMER_FRAC and _has_unique_region(wing)."""
    has_unique, prefix = _wing_kmer_profile(wing, block=block, k=k, top=top)
    if not has_unique:
        return False
    span = te - ts
    total = span - k + 1
    if total <= 0:
        return False
    b0 = (ts + block - 1) // block
    b1 = te // block
    if b1 > b0 and b1 < len(prefix):
        cap_left = b0 * block - ts
        cap_right = te - b1 * block
        upper = cap_left + (prefix[b1] - prefix[b0]) + cap_right + (k - 1)
        if upper / total < REPEAT_TOP_KMER_FRAC:
            return False
    return _top_kmer_fraction(wing[ts:te], k=k, top=top) >= REPEAT_TOP_KMER_FRAC


@lru_cache(maxsize=256)
def _cached_terminal(wing, face_side):
    from TandemTail import terminal
    return terminal(wing, face_side)


def _kmer_cosine(a, b, k=7):
    if len(a) < k or len(b) < k:
        return 0.0
    ca = Counter(a[i : i + k] for i in range(len(a) - k + 1))
    cb = Counter(b[i : i + k] for i in range(len(b) - k + 1))
    dot = sum(v * cb.get(m, 0) for m, v in ca.items())
    na = sum(v * v for v in ca.values()) ** 0.5
    nb = sum(v * v for v in cb.values()) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def fasta(path):
    name, pieces = None, []
    with open(path) as stream:
        for line in stream:
            if line.startswith(">"):
                if name is not None:
                    yield name, "".join(pieces).upper()
                name, pieces = line[1:].split()[0], []
            elif line.strip():
                if name is None:
                    raise ValueError("Invalid bridge FASTA")
                pieces.append(line.strip())
    if name is not None:
        yield name, "".join(pieces).upper()


def located_fasta(path):
    with open(path, "rb") as stream:
        line = stream.readline()
        while line:
            offset = stream.tell() - len(line)
            if not line.startswith(b">"):
                raise ValueError("Invalid bridge FASTA header")
            name = line[1:].split()[0].decode()
            pieces = []
            line = stream.readline()
            while line and not line.startswith(b">"):
                pieces.append(line.strip())
                line = stream.readline()
            yield name, b"".join(pieces).decode().upper(), offset


def rc(seq):
    return seq.translate(str.maketrans("ACGTRYSWKMBDHVN", "TGCAYRSWMKVHDBN"))[::-1]


def sha(seq):
    return hashlib.sha256(seq.encode()).hexdigest()


def project(fields, query, wing, side, edge, platform):
    qlen, qs, qe = map(int, fields[1:4])
    strand = fields[4]
    tlen, ts, te, _, _, mq = map(int, fields[6:12])
    if (
        qlen != len(query)
        or tlen != len(wing)
        or strand not in ("+", "-")
        or not 20 <= mq < 255
        or min(qe - qs, te - ts) < 2000
    ):
        return
    a, b = (qs, qe) if strand == "+" else (qlen - qe, qlen - qs)
    if side == "L":
        clip = tlen - te
        cut = b + clip
        if cut > qlen:
            return
    else:
        clip = ts
        cut = a - clip
        if cut < 0:
            return
    if clip > MAX_REPEAT_CLIP or (clip > edge and mq < 30):
        return
    cg = next((f[5:] for f in fields[12:] if f.startswith("cg:Z:")), "")
    ops = [(int(n), op) for n, op in _CIGAR_RE.findall(cg)]
    if not ops or "".join(f"{n}{op}" for n, op in ops) != cg:
        return
    if (
        sum(n for n, o in ops if o != "D") != qe - qs
        or sum(n for n, o in ops if o != "I") != te - ts
    ):
        raise ValueError("Bridge CIGAR disagrees with PAF")
    aligned = sum(n for n, o in ops if o in "=X")
    bases = sum(n for n, o in ops)
    if aligned < 2000:
        return
    floor = 0.90 if platform == "ont" else 0.95
    ident = sum(n for n, o in ops if o == "=") / bases
    terminal = ops[::-1] if side == "L" else ops
    if terminal[0][1] not in "=X" or ident < floor:
        return
    used = matches = 0
    for n, o in terminal:
        take = min(n, 200 - used)
        used += take
        matches += take * (o == "=")
        if used == 200:
            break
    if matches < used * floor:
        return
    if _wing_slice_is_repetitive(wing, ts, te):
        return

    def subseq(x, y):
        return query[x:y] if strand == "+" else rc(query[qlen - y : qlen - x])

    if side == "L":
        wing_tail = wing[te:]
        read_tail = subseq(b, cut)
    else:
        wing_tail = wing[:ts]
        read_tail = subseq(cut, a)

    clip_mode = "exact"
    if clip > 0:
        if clip <= edge:
            if read_tail != wing_tail:
                min_sim = max(0.80, floor - 0.05)
                if _short_clip_similarity(read_tail, wing_tail) < min_sim:
                    return
                clip_mode = "tolerant_clip"
        elif clip <= MAX_REPEAT_CLIP and aligned >= 3000 and mq >= 30:
            boundary = (
                wing_tail[:REPEAT_BOUNDARY_BP]
                if side == "L"
                else wing_tail[-REPEAT_BOUNDARY_BP:]
            )
            if (
                _top_kmer_fraction(boundary) < REPEAT_TOP_KMER_FRAC
                or _top_kmer_fraction(wing_tail) < REPEAT_TOP_KMER_FRAC
                or _top_kmer_fraction(read_tail) < REPEAT_TOP_KMER_FRAC
                or _kmer_cosine(wing_tail, read_tail) < REPEAT_COSINE_FLOOR
            ):
                return
            clip_mode = "repeat_tail"
        else:
            return
    return dict(
        cut=cut,
        strand=strand,
        bp=aligned,
        mapq=mq,
        identity=ident,
        query=[qs, qe],
        target=[ts, te],
        clip=clip,
        clip_mode=clip_mode,
        cigar=cg,
        **({"wing_len": tlen} if tlen <= 3500 else {}),
    )


def rank(c):
    l, r = c["anchors"]
    return (
        (l["identity"] + r["identity"]) / 2,
        l["bp"] + r["bp"],
        l["mapq"] + r["mapq"],
    )


def _dedup_side_anchors(anchors):
    best = {}
    for a in anchors:
        key = (a["strand"], a["cut"], a["target"][0], a["target"][1])
        score = (a["identity"], a["bp"], a["mapq"])
        if key not in best or score > (best[key]["identity"], best[key]["bp"], best[key]["mapq"]):
            best[key] = a
    return list(best.values())


def _core_anchor(f, seq, wing, side, edge, platform, strict):
    """Walk an eqx alignment on the oriented molecule. No linear repeat projection."""
    from TandemTail import terminal, homologous_tract, outer_probes

    qlen, qs, qe = map(int, f[1:4])
    strand = f[4]
    tlen, ts, te = map(int, f[6:9])
    mq = int(f[11])
    if not (
        qlen == len(seq)
        and tlen == len(wing)
        and 30 <= mq < 255
        and strand in ("+", "-")
        and 0 <= qs < qe <= qlen
        and 0 <= ts < te <= tlen
    ):
        return None
    left = side == "L"
    tract = _cached_terminal(wing, "R" if left else "L")
    length = tract["length"]
    if strict and strict["clip_mode"] != "repeat_tail":
        trim = 0
    elif tract["status"] == "tract" and length:
        trim = length
    else:
        return None
    # A strict opposite-side anchor can align into its own repeat. Its qualifying
    # placement is still measured on the inward non-tandem portion, not the repeat.
    face = min(te, tlen - length) if left else max(ts, length)
    lo, hi = (face - 3000, face) if left else (face, face + 3000)
    if lo < ts or hi > te or (trim and face != (tlen - trim if left else trim)):
        return None
    query = seq if strand == "+" else rc(seq)
    q, stop = (qs, qe) if strand == "+" else (qlen - qe, qlen - qs)
    t = ts
    path = []
    cigar = next((str(v)[5:] for v in f[12:] if str(v).startswith("cg:Z:")), "")
    for n, op in _CIGAR_RE.findall(cigar):
        n = int(n)
        dq = n if op != "D" else 0
        dt = n if op != "I" else 0
        if (
            not n
            or (op == "=" and query[q : q + n] != wing[t : t + n])
            or (op == "X" and any(a == b for a, b in zip(query[q : q + n], wing[t : t + n])))
        ):
            return None
        path.append((t, q, n, op))
        t += dt
        q += dq
    if not path or "".join(str(n) + op for _, _, n, op in path) != cigar or (t, q) != (te, stop):
        return None
    cuts = {}
    matches = columns = terminal_matches = terminal_columns = 0
    endlo, endhi = (hi - 200, hi) if left else (lo, lo + 200)
    for t, q, n, op in path:
        if op == "I":
            if t in (lo, hi):
                return None
            if lo < t < hi:
                columns += n
            if endlo <= t <= endhi:
                terminal_columns += n
            continue
        u, v = max(t, lo), min(t + n, hi)
        span = max(0, v - u)
        term = max(0, min(t + n, endhi) - max(t, endlo))
        columns += span
        terminal_columns += term
        if op == "=":
            matches += span
            terminal_matches += term
        if op in "=X":
            for boundary in (lo, hi):
                if (t <= boundary < t + n if boundary == lo else t < boundary <= t + n) and op == "=":
                    cuts[boundary] = q + boundary - t
    floor = 0.90 if platform == "ont" else 0.95
    if set(cuts) != {lo, hi} or terminal_matches < floor * terminal_columns:
        return None
    probes = outer_probes(
        wing[lo:hi], query[cuts[lo] : cuts[hi]], identity=matches / columns, floor=floor, mapq=mq
    )
    if not probes:
        return None
    cut = cuts[face] if trim else strict["cut"]
    if trim:
        tract2 = terminal(query[cut:] if left else query[:cut], "L" if left else "R")
        if not homologous_tract(tract, tract2):
            return None
    return dict(
        cut=cut,
        trim=trim,
        tract=tract,
        probes=probes,
        core=[lo, hi],
        oriented_core=[cuts[lo], cuts[hi]],
        identity=matches / columns,
        mapq=mq,
        strand=strand,
        cigar=cigar,
        query=[qs, qe],
        target=[ts, te],
    )


def _replacement_candidates(fields, names, seq, platform, edge, budget, source, pending, *, groups=None):
    from TandemTail import replacement_plan

    if groups is None:
        groups = defaultdict(lambda: defaultdict(list))
        for f in fields:
            gap, side, wing = names[f[5]]
            strict = project(f, seq, wing, side, edge, platform)
            groups[gap][side].append((f, wing, strict))
    for gap, sides in groups.items():
        if (
            not sides["L"]
            or not sides["R"]
            or all(a and a["clip_mode"] != "repeat_tail" for rows in sides.values() for _, _, a in rows)
        ):
            continue
        # At least one wing must have a tandem tract to produce a nonzero trim plan.
        if (
            _cached_terminal(sides["L"][0][1], "R")["status"] != "tract"
            and _cached_terminal(sides["R"][0][1], "L")["status"] != "tract"
        ):
            continue
        anchors = {
            k: [a for f, w, st in rows if (a := _core_anchor(f, seq, w, k, edge, platform, st))]
            for k, rows in sides.items()
        }
        for l in anchors["L"]:
            for r in anchors["R"]:
                n = r["cut"] - l["cut"]
                if (
                    l["strand"] != r["strand"]
                    or not (l["trim"] or r["trim"])
                    or n <= 0
                    or (budget is not None and n > budget)
                ):
                    continue
                if set((seq if l["strand"] == "+" else rc(seq))[l["cut"] : r["cut"]]) - set("ACGT"):
                    continue
                plan = replacement_plan(
                    sides["L"][0][1],
                    sides["R"][0][1],
                    seq,
                    l["strand"],
                    l["cut"],
                    r["cut"],
                    l["trim"],
                    r["trim"],
                    source={**source, "anchors": [l, r]},
                )
                pending[gap][plan["sha256"]] = plan


def scan(pool, wings, platform, edge, budget, threads, work, *, baseline=None, alternatives=None):
    """Side-independent two-pass mapping + HOR-faithful & negative-gap overlap resolution."""
    found = defaultdict(list)
    seen = set()
    pending = defaultdict(dict)
    if not wings:
        for name, _seq, _offset in located_fasta(pool):
            if name in seen:
                raise ValueError("Duplicate bridge molecule ID: " + name)
            seen.add(name)
        return found
    preset = {"external": "asm20", "ont": "map-ont", "hifi": "map-hifi"}[platform]
    with TemporaryDirectory(dir=work) as tmp:
        tmp_dir = Path(tmp)
        targets = {"L": tmp_dir / "wings_L.fa", "R": tmp_dir / "wings_R.fa"}
        names = {}
        for i, (gap, pair) in enumerate(sorted(wings.items())):
            for side, seq in zip("LR", pair):
                key = f"w{i}{side}"
                names[key] = (gap, side, seq)
        for side in ("L", "R"):
            with targets[side].open("w") as out:
                for key, (gap, s, seq) in names.items():
                    if s == side:
                        out.write(f">{key}\n{seq}\n")

        # Pass 1: map L and R wing sets independently so overlapping/paralogous flanks
        # of the SAME gap never compete against each other and zero out MAPQ.
        side_seen = defaultdict(lambda: defaultdict(dict))
        one_side_strong = set()
        for side in ("L", "R"):
            screen_paf = tmp_dir / f"screen_{side}.paf"
            with screen_paf.open("w") as out:
                subprocess.run(
                    ["minimap2", "-x", preset, "-U", WING_MINIMIZER_BOUNDS, "--secondary=no", "-t", str(threads), str(targets[side]), str(pool)],
                    stdout=out,
                    check=True,
                )
            with screen_paf.open() as stream:
                for line in stream:
                    f = line.rstrip().split("\t")
                    qlen, qs, qe = int(f[1]), int(f[2]), int(f[3])
                    strand = f[4]
                    tlen, ts, te = int(f[6]), int(f[7]), int(f[8])
                    mq = int(f[11])
                    span = min(qe - qs, te - ts)
                    if 10 <= mq < 255 and span >= 1800:
                        gap, _, _ = names[f[5]]
                        prev_mq = side_seen[f[0]][(gap, strand)].get(side, 0)
                        if mq > prev_mq:
                            side_seen[f[0]][(gap, strand)][side] = mq
                    if (
                        platform != "external"
                        and 45 <= mq < 255
                        and span >= 4500
                        and qlen >= 12000
                    ):
                        near_gap = (tlen - te <= edge) if side == "L" else (ts <= edge)
                        overhang = (
                            (qlen - qe if strand == "+" else qs)
                            if side == "L"
                            else (qs if strand == "+" else qlen - qe)
                        )
                        if near_gap and overhang >= 4500:
                            one_side_strong.add(f[0])

        dual_ids = {
            q
            for q, gap_sides in side_seen.items()
            if any(len(sides) == 2 and max(sides.values()) >= 20 for sides in gap_sides.values())
        } | one_side_strong
        if not dual_ids:
            # Still validate no duplicate IDs in pool for external/read integrity.
            for name, _seq, _offset in located_fasta(pool):
                if name in seen:
                    raise ValueError("Duplicate bridge molecule ID: " + name)
                seen.add(name)
            return found

        # Stream pool once: validate IDs, cache candidate records, and write exact-CIGAR subset.
        dual_records = {}
        subset = tmp_dir / "dual.fa"
        with subset.open("w") as out:
            for name, seq, offset in located_fasta(pool):
                if name in seen:
                    raise ValueError("Duplicate bridge molecule ID: " + name)
                seen.add(name)
                if name in dual_ids:
                    dual_records[name] = (seq, offset)
                    out.write(f">{name}\n{seq}\n")

        # Pass 2: exact base-level CIGAR (--eqx) on candidate subset.
        # For ONT, run both map-ont and asm20 so divergent satellite chaining in map-ont
        # never suppresses a high-identity (>=95%) HOR-specific haplotype anchor.
        presets_pass2 = [preset, "asm20"] if platform == "ont" else [preset]
        hits = defaultdict(list)
        for p2 in presets_pass2:
            for side in ("L", "R"):
                paf = tmp_dir / f"align_{p2}_{side}.paf"
                with paf.open("w") as out:
                    subprocess.run(
                        ["minimap2", "-x", p2, "-U", WING_MINIMIZER_BOUNDS, "--secondary=no", "-c", "--eqx", "-t", str(threads), str(targets[side]), str(subset)],
                        stdout=out,
                        check=True,
                    )
                with paf.open() as stream:
                    for line in stream:
                        f = line.rstrip().split("\t")
                        mq = int(f[11])
                        if not (20 <= mq < 255):
                            continue
                        qs, qe = int(f[2]), int(f[3])
                        tlen, ts, te = int(f[6]), int(f[7]), int(f[8])
                        if min(qe - qs, te - ts) < 1800:
                            continue
                        clip = (tlen - te) if side == "L" else ts
                        if clip > MAX_REPEAT_CLIP:
                            continue
                        hits[f[0]].append(f)

        grouped_by_mol = {}
        collect_alt = bool(baseline and alternatives is not None)
        for name, (seq, _offset) in dual_records.items():
            grouped = defaultdict(lambda: defaultdict(list))
            raw_groups = defaultdict(lambda: defaultdict(list)) if collect_alt else None
            fields = hits.pop(name, [])
            for f in fields:
                gap, side, wing = names[f[5]]
                anchor = project(f, seq, wing, side, edge, platform)
                if collect_alt:
                    raw_groups[gap][side].append((f, wing, anchor))
                if anchor and (anchor['clip_mode']!='repeat_tail' or _exact_projected_tail(anchor,seq,wing,side)):
                    grouped[gap][side].append(anchor)
            if collect_alt and raw_groups:
                _replacement_candidates(
                    (),
                    names,
                    seq,
                    platform,
                    edge,
                    budget,
                    dict(id=name, platform=platform, record_offset=_offset),
                    pending,
                    groups=raw_groups,
                )
            for gap, sides in grouped.items():
                for side_idx, side in enumerate("LR"):
                    if sides[side]:
                        sides[side] = _prune_dominated_anchors(
                            _dedup_side_anchors(sides[side]), side, len(wings[gap][side_idx])
                        )
            grouped_by_mol[name] = grouped

        # Pass 2B (Asymmetric unique-to-HOR terminal 10 kb window recovery):
        # When one side of a gap is a >50 kb pericentromeric HOR array (causing 50 kb wing
        # alignments to chain divergent paralogous monomers at MAPQ < 20), if a molecule
        # already has a strong unique outer anchor on the opposite side (bp >= 5000, MAPQ >= 45,
        # identity >= 0.96, clip <= edge), test the 10 kb gap-edge HOR window with asm20 across all gaps.
        hor_queries = defaultdict(set)  # side -> set of molecule names
        gaps_with_dual = {
            gap
            for grouped in grouped_by_mol.values()
            for gap, sides in grouped.items()
            if sides["L"] and sides["R"]
        }
        for name, grouped in grouped_by_mol.items():
            for gap, sides in grouped.items():
                if gap in gaps_with_dual:
                    continue
                for strong_side, missing_side in (("L", "R"), ("R", "L")):
                    if sides[strong_side] and not sides[missing_side]:
                        if any(
                            a["bp"] >= 5000
                            and a["mapq"] >= 45
                            and a["identity"] >= 0.96
                            and a["clip"] <= edge
                            and a["clip_mode"] != "repeat_tail"
                            for a in sides[strong_side]
                        ):
                            hor_queries[missing_side].add(name)

        hor_window_bp = edge + 10000
        for missing_side, qnames in hor_queries.items():
            if not qnames:
                continue
            hor_target = tmp_dir / f"wings_10k_{missing_side}.fa"
            hor_sub = tmp_dir / f"dual_10k_{missing_side}.fa"
            hor_meta = {}
            side_idx = 0 if missing_side == "L" else 1
            with hor_target.open("w") as out:
                for i, (gap, pair) in enumerate(sorted(wings.items())):
                    full_wing = pair[side_idx]
                    sub_wing = full_wing[-hor_window_bp:] if missing_side == "L" else full_wing[:hor_window_bp]
                    win_offset = (len(full_wing) - len(sub_wing)) if missing_side == "L" else 0
                    key = f"h{i}{missing_side}"
                    hor_meta[key] = (gap, full_wing, sub_wing, win_offset)
                    out.write(f">{key}\n{sub_wing}\n")
            with hor_sub.open("w") as out:
                for qn in sorted(qnames):
                    out.write(f">{qn}\n{dual_records[qn][0]}\n")
            hor_paf = tmp_dir / f"align_10k_{missing_side}.paf"
            with hor_paf.open("w") as out:
                subprocess.run(
                    ["minimap2", "-x", "asm20", "-U", WING_MINIMIZER_BOUNDS, "--secondary=no", "-c", "--eqx", "-t", str(threads), str(hor_target), str(hor_sub)],
                    stdout=out,
                    check=True,
                )
            with hor_paf.open() as stream:
                for line in stream:
                    f = line.rstrip().split("\t")
                    mq = int(f[11])
                    if not (20 <= mq < 255):
                        continue
                    qn = f[0]
                    seq, _ = dual_records[qn]
                    gap, full_wing, sub_wing, win_offset = hor_meta[f[5]]
                    if gap in gaps_with_dual:
                        continue
                    opposite = "R" if missing_side == "L" else "L"
                    if not any(
                        a["bp"] >= 5000
                        and a["mapq"] >= 45
                        and a["identity"] >= 0.96
                        and a["clip"] <= edge
                        and a["clip_mode"] != "repeat_tail"
                        and a["strand"] == f[4]
                        for a in grouped_by_mol[qn][gap][opposite]
                    ):
                        continue
                    # Translate 10 kb window coordinates back to full_wing coordinates so
                    # CIGAR & anchor offsets remain 100% consistent with full_wing.
                    f_full = list(f)
                    f_full[6] = str(len(full_wing))
                    f_full[7] = str(int(f[7]) + win_offset)
                    f_full[8] = str(int(f[8]) + win_offset)
                    anchor = project(f_full, seq, full_wing, missing_side, edge, platform)
                    if (
                        anchor
                        and anchor["bp"] >= 4500
                        and anchor["identity"] >= 0.96
                        and anchor["clip"] <= edge
                        and anchor["clip_mode"] != "repeat_tail"
                    ):
                        grouped_by_mol[qn][gap][missing_side].append(anchor)
            for qn in qnames:
                for gap, sides in grouped_by_mol[qn].items():
                    if sides[missing_side]:
                        sides[missing_side] = _prune_dominated_anchors(
                            _dedup_side_anchors(sides[missing_side]), missing_side, len(wings[gap][side_idx])
                        )

        for name, (seq, offset) in dual_records.items():
            grouped = grouped_by_mol.get(name, {})
            for gap, sides in grouped.items():
                pairs = {}
                for l in sides["L"]:
                    for r in sides["R"]:
                        a, b = l["cut"], r["cut"]
                        strand = l["strand"]
                        if (
                            strand != r["strand"]
                            or b == a
                            or budget is not None
                            and max(0, b - a) > budget
                        ):
                            continue
                        lo, hi = sorted((a, b))
                        text = (
                            seq[lo:hi]
                            if strand == "+"
                            else rc(seq[len(seq) - hi : len(seq) - lo])
                        )
                        if not re.fullmatch("[ACGT]+", text):
                            continue
                        right_trim = None
                        left_overlap = None
                        if b < a:
                            if (
                                l.get("clip_mode") == "repeat_tail"
                                or r.get("clip_mode") == "repeat_tail"
                            ):
                                continue
                            if (
                                a - b <= edge
                                and wings[gap][0].endswith(text)
                                and wings[gap][1].startswith(text)
                            ):
                                pass
                            elif a - b <= MAX_NEGATIVE_GAP_OVERLAP:
                                r_trim = _project_donor_to_right_wing(a, r, len(seq))
                                l_pos = _project_donor_to_left_wing(b, l, len(seq))
                                l_ov = (len(wings[gap][0]) - l_pos) if l_pos is not None else None
                                if (
                                    r_trim is None
                                    or l_ov is None
                                    or not (500 <= r_trim <= len(wings[gap][1]))
                                    or not (500 <= l_ov <= len(wings[gap][0]))
                                    or not homologous_overlap(
                                        wings[gap][0][-l_ov:], wings[gap][1][:r_trim]
                                    )
                                ):
                                    continue
                                right_trim = r_trim
                                left_overlap = l_ov
                            else:
                                continue
                        start, end = (
                            (min(a, b), max(a, b))
                            if strand == "+"
                            else (len(seq) - max(a, b), len(seq) - min(a, b))
                        )
                        c = dict(
                            id=name,
                            platform=platform,
                            start=start,
                            end=end,
                            strand=strand,
                            seq=text,
                            length=b - a,
                            **(
                                {"right_trim": right_trim, "left_overlap": left_overlap}
                                if right_trim is not None
                                else {}
                            ),
                            sha256=sha(text),
                            anchors=[l, r],
                            **(
                                {"record_offset": offset}
                                if platform == "external"
                                else {
                                    "record_offset": offset,
                                    "molecule_sha256": sha(seq),
                                    "molecule_length": len(seq),
                                }
                            ),
                            source_called_ppm=(
                                10**6 * (len(seq) - seq.count("N")) // len(seq)
                            )
                            if platform == "external"
                            else None,
                        )
                        key = (a, b, strand)
                        if key not in pairs or rank(c) > rank(pairs[key]):
                            pairs[key] = c
                # Anti-chimera guardrail: if a verified negative-gap overlap exists on this
                # molecule, never prefer an ectopic positive insertion on the same molecule.
                neg_pairs = {k: v for k, v in pairs.items() if v["length"] < 0}
                if len(neg_pairs) == 1 and len(pairs) > 1:
                    pairs = neg_pairs
                if len(pairs) == 1:
                    found[gap].append(next(iter(pairs.values())))
    if pending:
        from TandemTail import genomic_unique, placed, seal
        from FamilyTools import content_hash

        words = {
            w
            for plans in pending.values()
            for plan in plans.values()
            for a in plan["source"]["anchors"]
            for _, w in a["probes"]
        }
        unique = genomic_unique(baseline, words)
        baseline_hash = content_hash(baseline)
        for gap, plans in pending.items():
            for plan in plans.values():
                anchors = plan["source"]["anchors"]
                if all(placed(a["probes"], unique) for a in anchors):
                    for a in anchors:
                        a["unique_probes"] = [w for _, w in a["probes"] if w in unique]
                    plan["source"]["baseline_sha256"] = baseline_hash
                    plan.pop("sha256")
                    plan["sha256"] = seal(plan)
                    alternatives.setdefault(gap, []).append(plan)
    if baseline:
        # A byte-identical projected tail can still preserve both originals,
        # but only retain it in a full-baseline run if the core-to-core replay
        # certified the same molecule and both *physical* cuts. A changed-tail
        # alternative is never fed into the ordinary winner selection.
        for gap, rows in found.items():
            plans = (alternatives or {}).get(gap, [])
            proven = {
                (
                    p["source"]["id"],
                    p["strand"],
                    p["source"]["anchors"][0]["cut"] + p["left_trim"],
                    p["source"]["anchors"][1]["cut"] - p["right_trim"],
                )
                for p in plans
            }
            rows[:] = [
                row
                for row in rows
                if not any(a.get("clip_mode") == "repeat_tail" for a in row["anchors"])
                or (row["id"], row["strand"], *(a["cut"] for a in row["anchors"])) in proven
            ]
    return found


def _exact_projected_tail(anchor, seq, wing, side):
    oriented = seq if anchor["strand"] == "+" else rc(seq)
    c = anchor["cut"]
    n = anchor["clip"]
    return oriented[c - n : c] == wing[-n:] if side == "L" else oriented[c : c + n] == wing[:n]


def summary(c):
    return {k: v for k, v in c.items() if k != "seq"}


def external_winners(found):
    """Maximum-cardinality, then maximum-weight bipartite allocation. Sorted IDs break ties."""
    # Independent competition components avoid a dense whole-genome matrix.
    by_id = defaultdict(set)
    for gap, rows in found.items():
        for c in rows:
            by_id[c["id"]].add(gap)
    pending = set(found)
    result = {}
    while pending:
        todo = [min(pending)]
        component = set()
        ids = set()
        while todo:
            g = todo.pop()
            if g in component:
                continue
            component.add(g)
            pending.discard(g)
            for c in found[g]:
                if c["id"] not in ids:
                    ids.add(c["id"])
                    todo.extend(by_id[c["id"]] - component)
        gaps = sorted(component)
        ids = sorted(ids)
        lookup = {(g, c["id"]): c for g in gaps for c in found[g]}
        # Successive minimum-cost augmenting paths; reverse edges can reassign
        # a previous winner. Integer costs avoid platform-dependent float ties.
        edges = {}
        max_bp = max(rank(c)[1] for c in lookup.values())
        for key, c in sorted(lookup.items()):
            identity, bp, mq = rank(c)
            edges[key] = (
                round(identity * 10**6)
                * (1 + len(gaps) * max_bp * (1 + len(gaps) * 510))
                + bp * (1 + len(gaps) * 510)
                + mq
            ) * (1 + len(gaps) * 10**6) + c.get("source_called_ppm", 0)
        match = {}
        owned = {}
        while True:
            dist = {("g", g): 0 for g in gaps if g not in match}
            prev = {}
            for _ in range(len(gaps) + len(ids)):
                changed = False
                for (g, k), weight in edges.items():
                    a, b, cost = (
                        (("c", k), ("g", g), weight)
                        if match.get(g) == k
                        else (("g", g), ("c", k), -weight)
                    )
                    if a in dist and (b not in dist or dist[b] > dist[a] + cost):
                        dist[b] = dist[a] + cost
                        prev[b] = a
                        changed = True
                if not changed:
                    break
            ends = [
                (dist["c", k], k) for k in ids if k not in owned and ("c", k) in dist
            ]
            if not ends:
                break
            node = ("c", min(ends)[1])
            chain = []
            while node in prev:
                parent = prev[node]
                if parent[0] == "g":
                    chain.append((parent[1], node[1]))
                node = parent
            for g, k in chain:
                match[g] = k
                owned[k] = g
        for g, k in match.items():
            c = lookup[g, k]
            result[g] = (
                c,
                dict(
                    bridge_method="external_contig_bridge",
                    support_reads=0,
                    confidence_tier="assembly_dual_anchor",
                    source=summary(c),
                    alternative_candidates=[
                        summary(v)
                        for v in sorted(found[g], key=lambda v: v["id"])
                        if v is not c
                    ],
                    competing_gaps=sorted(by_id[c["id"]] - {g}),
                    selection_reason="maximum cardinality, aggregate dual-anchor identity/bp/MAPQ, source called fraction, stable gap and contig ID",
                ),
            )
    return result


def windows(left, right, edge):
    n = edge + 50000
    return next(fasta(left))[1][-n:], next(fasta(right))[1][:n]


def plan_winner(plan, wings, edge, budget):
    if plan.get("schema") != "degap-external-bridge-plan-v2":
        raise ValueError("Bridge plan policy changed; generate a new plan")
    if plan["wings"] != list(map(sha, wings)):
        raise ValueError("Bridge plan flank mismatch")
    if not plan["winner"]:
        return None
    c, evidence = plan["winner"]
    source = evidence["source"]
    with open(plan["pool"], "rb") as f:
        f.seek(source["record_offset"])
        header = f.readline()
        if (
            not header.startswith(b">")
            or header[1:].split()[0].decode() != source["id"]
        ):
            raise ValueError("Changed bridge donor")
        seq = b"".join(line.strip() for line in _record_lines(f)).decode().upper()
    oriented = seq if source["strand"] == "+" else rc(seq)
    cuts = []
    for side, anchor, wing in zip("LR", source["anchors"], wings):
        qs, qe = anchor["query"]
        ts, te = anchor["target"]
        a = qs if source["strand"] == "+" else len(seq) - qe
        t = ts
        q = a
        for n, op in re.findall(r"(\d+)([=XID])", anchor["cigar"]):
            n = int(n)
            if op == "=" and oriented[q : q + n] != wing[t : t + n]:
                raise ValueError("Source no longer reproduces CIGAR match")
            if op == "X" and any(
                x == y for x, y in zip(oriented[q : q + n], wing[t : t + n])
            ):
                raise ValueError("Invalid bridge mismatch")
            if op != "D":
                q += n
            if op != "I":
                t += n
        fields = [
            source["id"],
            len(seq),
            qs,
            qe,
            source["strand"],
            side,
            len(wing),
            ts,
            te,
            0,
            0,
            anchor["mapq"],
            "cg:Z:" + anchor["cigar"],
        ]
        checked = project(fields, seq, wing, side, edge, "external")
        if checked != anchor:
            raise ValueError("Unverified bridge anchor")
        cuts.append(checked["cut"])
    a, b = cuts
    source_interval = sorted(
        (a, b) if source["strand"] == "+" else (len(seq) - a, len(seq) - b)
    )
    if source_interval != [source["start"], source["end"]]:
        raise ValueError("Invalid original donor coordinates")
    text = oriented[min(a, b) : max(a, b)]
    expected_right_trim = c.get("right_trim")
    if b < a and expected_right_trim is not None:
        checked_trim = _project_donor_to_right_wing(a, source["anchors"][1], len(seq))
        l_pos = _project_donor_to_left_wing(b, source["anchors"][0], len(seq))
        l_ov = (len(wings[0]) - l_pos) if l_pos is not None else None
        if (
            checked_trim != expected_right_trim
            or l_ov != c.get("left_overlap")
            or l_ov is None
            or not (500 <= checked_trim <= len(wings[1]))
            or not (500 <= l_ov <= len(wings[0]))
            or not homologous_overlap(wings[0][-l_ov:], wings[1][:checked_trim])
        ):
            raise ValueError("Unverified negative-gap bridge overlap")
    if (
        not re.fullmatch("[ACGT]+", text)
        or c["seq"] != text
        or source["sha256"] != sha(text)
        or b - a != c["length"]
        or budget is not None
        and b - a > budget
        or summary(c) != source
    ):
        raise ValueError("Unverified bridge interval")
    return c, evidence


def _record_lines(stream):
    for line in stream:
        if line.startswith(b">"):
            break
        yield line


def batch_plan(jobs, pool, edge, budget, threads, directory, *, baseline=None):
    from ExtensionFamilies import atomic_json

    wings = {
        j["job_name"]: windows(
            Path(j["job_dir"]) / "seqleft.fasta",
            Path(j["job_dir"]) / "seqright.fasta",
            edge,
        )
        for j in jobs
    }
    alternatives={}
    found = (
        scan(pool, wings, "external", edge, budget, threads, directory, baseline=baseline,alternatives=alternatives) if wings else {}
    )
    winners = external_winners(found)
    for j in jobs:
        g = j["job_name"]
        atomic_json(
            Path(j["job_dir"]) / "bridge-input.json",
            dict(
                schema="degap-external-bridge-plan-v2", pool=str(Path(pool).resolve()),
                wings=list(map(sha, wings[g])),
                winner=winners.get(g), tandem_alternatives=alternatives.get(g,[]),
            ),
        )
    return set(winners)


def choose_reads(rows):
    """Fixed complete-link 5% length bands, never chain adjacent lengths across modes."""
    clusters = []
    for c in sorted(rows, key=lambda c: (c["length"], c["platform"], c["id"])):
        if (
            not clusters
            or c["length"] - clusters[-1][0]["length"]
            > max(5, abs(clusters[-1][0]["length"]) * 0.05)
            or (c["length"] > 0) != (clusters[-1][0]["length"] > 0)
        ):
            clusters.append([])
        clusters[-1].append(c)

    def priority(group):
        scores = list(zip(*(rank(c) for c in group)))
        # Prefer genuine negative-gap overlap deduplication over single-read ectopic insertion;
        # otherwise prefer HiFi support, cluster size, mean identity, bp, and MAPQ.
        is_overlap = all(c["length"] < 0 for c in group)
        return (
            not is_overlap and not any(c["platform"] == "hifi" for c in group),
            -len(group),
            not is_overlap,
            *[-sum(s) / len(s) for s in scores],
            tuple(sorted((c["platform"], c["id"]) for c in group)),
        )

    def _anchor_strong(a):
        if a["mapq"] < 30:
            return False
        if a["bp"] >= 3000:
            return True
        wlen = a.get("wing_len")
        return bool(
            wlen
            and 2200 <= wlen <= 3500
            and a["bp"] >= max(2200, int(0.85 * wlen))
            and a.get("identity", 0) >= 0.95
            and a.get("clip", 999) <= 100
        )

    eligible = [
        g
        for g in clusters
        if len(g) > 1
        or all(_anchor_strong(a) for a in g[0]["anchors"])
    ]
    if not eligible:
        return None
    best = min(eligible, key=priority)
    median = sorted(c["length"] for c in best)[(len(best) - 1) // 2]
    seed = min(
        best,
        key=lambda c: (abs(c["length"] - median), tuple(-n for n in rank(c)), c["id"]),
    )
    return (
        seed,
        best,
        [
            dict(lengths=[c["length"] for c in g], molecules=[c["id"] for c in g],
                 **({"molecule_ids": [c["molecule_id"] for c in g]} if "molecule_id" in g[0] else {}))
            for g in clusters
            if g is not best
        ],
    )


def polish(seed, group, local, threads, work, rejected=()):
    """Polish the isolated insertion only. Independent fragments must map uniquely.

    The seed vote breaks ties. Without racon use a reference-guided partial order
    alignment: reference columns, deletion edges and alternative insertion paths.
    """
    from collections import Counter
    import shutil

    others = {(c["platform"], c["id"]): c["seq"] for c in group if c is not seed}
    if seed["length"] <= 0:
        return seed["seq"], "overlap_not_polished"
    seq = seed["seq"]
    participants = {c["id"] for c in group} | set(rejected)
    if others and all(s == seq for s in others.values()):
        return seq, "unanimous_full_span_consensus"
    with TemporaryDirectory(dir=work) as tmp:
        d = Path(tmp)
        ref = d / "ref.fa"
        q = d / "queries.fa"
        paf = d / "reads.paf"
        ref.write_text(">bridge\n" + seq + "\n")
        queries = list(others.values()) + [
            s for (_, k), s in local.items() if k not in participants
        ]
        if not queries:
            return seq, "no_independent_polishing_reads"
        if _top_kmer_fraction(seq) >= REPEAT_TOP_KMER_FRAC:
            return seq, "low_complexity_not_polished"
        with q.open("w") as out:
            for i, s in enumerate(queries):
                out.write(f">m{i}\n{s}\n")
        # Pass 1: fast screen without base-level CIGAR DP to pick unique polishing reads.
        screen = d / "screen.paf"
        with screen.open("w") as out:
            subprocess.run(
                [
                    "minimap2",
                    "-x",
                    "map-ont",
                    "-U",
                    WING_MINIMIZER_BOUNDS,
                    "-t",
                    str(threads),
                    str(ref),
                    str(q),
                ],
                stdout=out,
                check=True,
            )
        pre = defaultdict(list)
        for line in screen.read_text().splitlines():
            f = line.split("\t")
            i = int(f[0][1:])
            a, b = map(int, f[7:9])
            if (
                20 <= int(f[11]) < 255
                and (i >= len(others) or (b - a) >= 0.8 * len(seq))
            ):
                pre[i].append(f)
        chosen = sorted(
            (i for i, v in pre.items() if len(v) == 1),
            key=lambda i: (i >= len(others), -int(pre[i][0][10]), i),
        )[:60]
        if not chosen:
            return seq, "no_unique_polishing_alignments"
        q_sub = d / "queries_sub.fa"
        with q_sub.open("w") as out:
            for i in chosen:
                out.write(f">m{i}\n{queries[i]}\n")
        with paf.open("w") as out:
            subprocess.run(
                [
                    "minimap2",
                    "-x",
                    "map-ont",
                    "-U",
                    WING_MINIMIZER_BOUNDS,
                    "-c",
                    "--eqx",
                    "-t",
                    str(threads),
                    str(ref),
                    str(q_sub),
                ],
                stdout=out,
                check=True,
            )
        aligned = defaultdict(list)
        for line in paf.read_text().splitlines():
            f = line.split("\t")
            i = int(f[0][1:])
            a, b = map(int, f[7:9])
            if (
                20 <= int(f[11]) < 255
                and (i >= len(others) or (b - a) >= 0.8 * len(seq))
            ):
                aligned[i].append(f)
        hits = [(i, v[0]) for i, v in aligned.items() if len(v) == 1]
        if not hits:
            return seq, "no_unique_polishing_alignments"
        mapper = shutil.which("racon")
        if mapper:
            paf.write_text("".join("\t".join(f) + "\n" for _, f in hits))
            out = d / "consensus.fa"
            with out.open("w") as stream:
                res = subprocess.run(
                    [mapper, "-t", str(threads), str(q_sub), str(paf), str(ref)],
                    stdout=stream,
                )
            polished = list(fasta(out)) if res.returncode == 0 else []
            if (
                len(polished) == 1
                and re.fullmatch("[ACGT]+", polished[0][1])
                and 0.85 * len(seq) <= len(polished[0][1]) <= 1.15 * len(seq)
                and _short_clip_similarity(polished[0][1][:64], seq[:64]) >= 0.80
                and _short_clip_similarity(polished[0][1][-64:], seq[-64:]) >= 0.80
            ):
                return polished[0][1], "racon"
        # A target-anchored partial order graph. An insertion is ONE allele
        # node regardless of its length, and deletions are edges. Choose only
        # paths actually connected by observations; clipped reads never vote
        # for deletion of a draft end. Prefer the backbone for an exact tie.
        from math import log

        start = (-1, 0, "")
        end = (len(seq) + 1, 0, "")
        edges = defaultdict(Counter)
        draft = [start] + [(i, 1, b) for i, b in enumerate(seq)] + [end]
        for a, b in zip(draft, draft[1:]):
            edges[a][b] += 1
        for i, f in hits:
            s = queries[i] if f[4] == "+" else rc(queries[i])
            qi = int(f[2]) if f[4] == "+" else len(s) - int(f[3])
            ti = int(f[7])
            path = [start] if ti == 0 else []
            cigar = next(x[5:] for x in f[12:] if x.startswith("cg:Z:"))
            for n, op in re.findall(r"(\d+)([=XID])", cigar):
                n = int(n)
                if op == "I":
                    path.append((ti, 0, s[qi : qi + n]))
                    qi += n
                elif op == "D":
                    ti += n
                else:
                    path.extend((ti + j, 1, s[qi + j]) for j in range(n))
                    ti += n
                    qi += n
            if ti == len(seq):
                path.append(end)
            for a, b in zip(path, path[1:]):
                edges[a][b] += 1
        score = {start: (0.0, 0)}
        prev = {}
        for a in sorted(edges):
            if a not in score:
                continue
            total = sum(edges[a].values())
            for b, n in sorted(edges[a].items()):
                is_draft = b == end or b[1] == 1 and b[2] == seq[b[0]]
                value = (score[a][0] + log(n / total), score[a][1] + int(is_draft))
                if b not in score or value > score[b]:
                    score[b] = value
                    prev[b] = a
        path = []
        node = end
        while node != start:
            path.append(node[2])
            node = prev[node]
        text = "".join(reversed(path))
        return (
            (text, "anchored_poa")
            if re.fullmatch("[ACGT]+", text)
            else (seq, "invalid_consensus")
        )


def original_molecules(rows, base):
    """Resolve selected normalized IDs only; two captures of a molecule are one vote."""
    import csv
    import gzip
    import json

    ids = {}
    prepared = Path(base.out) / "processed_reads"
    receipt = prepared / "manifest.json"
    prefixes = (
        json.loads(receipt.read_text()).get("normalized_ids", {})
        if receipt.exists()
        else {}
    )
    for platform in ("hifi", "ont"):
        wanted = {r["id"] for r in rows if r["platform"] == platform}
        prefix = prefixes.get(platform)
        if not prefix or not wanted:
            continue
        parent = (prepared / (platform + "_reads.fa")).resolve().parent
        mapping = parent / "read_ids.tsv.gz"
        with gzip.open(mapping, "rt") as stream:
            for entry in csv.DictReader(stream, delimiter="\t"):
                key = entry["converted_id"]
                if key in wanted:
                    ids[platform, key] = entry["original_id"].split()[0]
                    wanted.remove(key)
                    if not wanted:
                        break
        if wanted:
            raise ValueError("Selected bridge reads absent from original ID map")
    unique = {}
    for row in sorted(
        rows,
        key=lambda c: (c["platform"] != "hifi", tuple(-n for n in rank(c)), c["id"]),
    ):
        molecule = ids.get((row["platform"], row["id"]), row["id"])
        row["molecule_id"] = molecule
        unique.setdefault(molecule, row)
    return list(unique.values())


def _platform_from_filename(name, default_platform):
    if name.startswith("hifi."):
        return "hifi"
    if name.startswith("ont."):
        return "ont"
    return default_platform if default_platform in ("hifi", "ont") else "ont"


def _seek_record(pool_path, offset, expected_id, expected_sha=None):
    with open(pool_path, "rb") as f:
        f.seek(offset)
        header = f.readline()
        if not header.startswith(b">") or header[1:].split()[0].decode() != expected_id:
            raise ValueError("Changed read-bridge donor: " + expected_id)
        seq = b"".join(line.strip() for line in _record_lines(f)).decode().upper()
    if expected_sha and sha(seq) != expected_sha:
        raise ValueError("Changed read-bridge molecule sequence: " + expected_id)
    return seq


def _recruit_polishing_pointers(pools, drafts, exclude_ids_by_gap, threads, work):
    """Recruit up to 60 unique MAPQ>=20 polishing read pointers per gap in one batched pass."""
    result = defaultdict(list)
    active = {g: seq for g, seq in drafts.items() if seq and _top_kmer_fraction(seq) < REPEAT_TOP_KMER_FRAC}
    if not active or not pools:
        return result
    with TemporaryDirectory(dir=work) as tmp:
        tmp_dir = Path(tmp)
        ref = tmp_dir / "drafts.fa"
        names = {}
        with ref.open("w") as out:
            for i, (g, seq) in enumerate(sorted(active.items())):
                key = f"b{i}"
                names[key] = (g, len(seq))
                out.write(f">{key}\n{seq}\n")
        for platform, pool in pools:
            preset = "map-hifi" if platform == "hifi" else "map-ont"
            paf = tmp_dir / f"polish_{platform}.paf"
            with paf.open("w") as out:
                subprocess.run(
                    ["minimap2", "-x", preset, "-U", WING_MINIMIZER_BOUNDS, "--secondary=no", "-t", str(threads), str(ref), str(pool)],
                    stdout=out,
                    check=True,
                )
            by_read = defaultdict(list)
            with paf.open() as stream:
                for line in stream:
                    f = line.rstrip().split("\t")
                    mq = int(f[11])
                    if 20 <= mq < 255:
                        g, blen = names[f[5]]
                        by_read[f[0]].append((g, int(f[10]), mq))
            wanted_by_gap = defaultdict(list)
            for rid, hits in by_read.items():
                gaps_hit = {g for g, _, _ in hits}
                if len(gaps_hit) == 1:
                    g, span, mq = max(hits, key=lambda x: (x[1], x[2]))
                    if rid not in exclude_ids_by_gap.get(g, set()):
                        wanted_by_gap[g].append((span, mq, rid))
            wanted_ids = set()
            chosen_per_gap = {}
            for g, items in wanted_by_gap.items():
                top = [rid for _, _, rid in sorted(items, reverse=True)[:60]]
                chosen_per_gap[g] = set(top)
                wanted_ids.update(top)
            if not wanted_ids:
                continue
            offsets = {}
            for rid, seq, off in located_fasta(pool):
                if rid in wanted_ids:
                    offsets[rid] = (off, sha(seq))
                    if len(offsets) == len(wanted_ids):
                        break
            for g, rset in chosen_per_gap.items():
                for rid in sorted(rset):
                    if rid in offsets and len(result[g]) < 60:
                        off, digest = offsets[rid]
                        result[g].append(
                            dict(platform=platform, id=rid, record_offset=off, sha256=digest)
                        )
    return result


def _resolve_read_pool(base, directory, platform):
    wpath = (getattr(base, "reads_info", None) or {}).get("working_" + platform)
    if wpath:
        return Path(wpath).resolve()
    return (Path(directory) / "processed_reads" / f"{platform}_reads.fa").resolve()


def batch_read_plan(jobs, preproc_dir, edge, budget, threads, directory, *, skip_gaps=(), baseline=None):
    """Scan prepared HiFi/ONT libraries once across all gaps and seal compact per-job plans."""
    from ExtensionFamilies import atomic_json

    if not jobs:
        return
    preproc = Path(preproc_dir) / "processed_reads"
    pools = [
        (p, (preproc / f"{p}_reads.fa").resolve())
        for p in ("hifi", "ont")
        if (preproc / f"{p}_reads.fa").is_file() and (preproc / f"{p}_reads.fa").stat().st_size > 0
    ]
    if not pools:
        return
    all_wings = {
        j["job_name"]: windows(
            Path(j["job_dir"]) / "seqleft.fasta",
            Path(j["job_dir"]) / "seqright.fasta",
            edge,
        )
        for j in jobs
    }
    target_wings = {g: w for g, w in all_wings.items() if g not in set(skip_gaps)}
    found = defaultdict(list)
    alternatives={}
    if target_wings:
        for platform, pool in pools:
            res = scan(pool, target_wings, platform, edge, budget, threads, directory, baseline=baseline,alternatives=alternatives)
            for g, rows in res.items():
                found[g].extend(rows)

    # Nominate draft bridges to recruit library-wide polishing reads in one batched pass.
    drafts = {}
    exclude_ids = defaultdict(set)
    for j in jobs:
        g = j["job_name"]
        rows = found.get(g, [])
        if not rows:
            continue
        exclude_ids[g] = {r["id"] for r in rows}
        # Rough preview choice for polishing target selection.
        choice = choose_reads([dict(r) for r in rows])
        if choice and choice[0]["length"] > 0:
            drafts[g] = choice[0]["seq"]
    polish_ptrs = _recruit_polishing_pointers(pools, drafts, exclude_ids, threads, directory)
    locus_cache = _batch_locus_census(jobs, found, all_wings, dict(pools), baseline)
    pool_meta = {p: {"size": path.stat().st_size} for p, path in pools}
    for j in jobs:
        g = j["job_name"]
        atomic_json(
            Path(j["job_dir"]) / "read-bridge-plan.json",
            dict(
                schema="degap-read-bridge-plan-v2", tandem_alternatives=alternatives.get(g,[]),
                wings=list(map(sha, all_wings[g])),
                pools=pool_meta,
                candidates=[summary(c) for c in found.get(g, [])],
                polishing_reads=polish_ptrs.get(g, []),
                **({"locus_census": locus_cache[g]} if g in locus_cache else {}),
            ),
        )


CONSENSUS_METHODS = {"racon", "anchored_poa", "unanimous_full_span_consensus"}
SLIPPAGE_REASON = "repeat_slippage_unresolved_length"


def _sequence_digest(seq):
    return hashlib.sha256(seq.upper().encode('ascii')).hexdigest()


def _wing_no_complex_block(wing):
    measured = False
    for start in range(0, len(wing) - 999, 1000):
        block = wing[start:start + 1000].upper()
        if re.fullmatch("[ACGT]+", block):
            measured = True
            if _top_kmer_fraction(block) < REPEAT_TOP_KMER_FRAC:
                return False
    return True if measured else None


def _severely_dispersed(n, w, k, s, lo, hi):
    return n >= 12 and 5 * w <= n and k >= 6 and 2 * s >= k and hi >= 10 * lo


def _read_decision(metrics, method):
    proof = metrics["locus_proof"]
    withheld = (metrics["severe_dispersion"] and method not in CONSENSUS_METHODS
                and (method == "low_complexity_not_polished" or metrics["seed_top10_5mer_fraction"] >= 0.60)
                and (metrics["wing_no_complex_block"] == [True, True] or metrics["best_paired_mapq"] < 55)
                and (not proof or len(proof["molecules"]) < 2))
    return dict(decision="diagnostic_only" if withheld else "pass", reason=SLIPPAGE_REASON if withheld else None)


def assess_read_bridge(seed, group, alternatives, wings, proposal, method, locus_proof=None):
    """Pure delivery policy over the final original-ID-deduplicated selection."""
    clusters = [[m["length"] for m in group]] + [a["lengths"] for a in alternatives if a["lengths"][0] > 0]
    lengths = [n for cluster in clusters for n in cluster]
    n, w, k, s = len(lengths), len(group), len(clusters), sum(len(c) == 1 for c in clusters)
    lo, hi = min(lengths), max(lengths)
    if lo <= 0:
        raise ValueError("Expected a positive-length read winner")
    metrics = dict(policy="read-slippage-v1", positive_voters=n, winner_votes=w, positive_clusters=k,
                   singleton_clusters=s, min_bp=lo, max_bp=hi, severe_dispersion=_severely_dispersed(n,w,k,s,lo,hi),
                   seed_top10_5mer_fraction=_top_kmer_fraction(seed["seq"].upper()),
                   wing_no_complex_block=[_wing_no_complex_block(wing) for wing in wings],
                   best_paired_mapq=max(min(a["mapq"] for a in m["anchors"]) for m in group),
                   proposal_sha256=_sequence_digest(proposal), wing_sha256=[_sequence_digest(wing) for wing in wings],
                   locus_proof=locus_proof)
    return dict(metrics, **_read_decision(metrics, method))


def _outer_side(anchor, wing, read, origin, strand):
    """Nominate exact words only inside clean aligned exterior cores. Positions on
    the read are in gap orientation (also for reverse-strand PAF records)."""
    from bisect import bisect_right
    from TandemTail import outer_probes

    if (anchor["bp"] < 3000 or not 50 <= anchor["mapq"] <= 254 or anchor["identity"] < .95
            or anchor["clip"] > 100 or anchor["clip_mode"] == "repeat_tail" or anchor["strand"] != strand):
        return
    start, end = anchor["target"]
    qa, qb = anchor["query"]
    if strand == "-":
        qa, qb = len(read) - qb, len(read) - qa
    if not (0 <= start < end <= len(wing) and 0 <= qa < qb <= len(read)):
        raise ValueError("Invalid locus anchor interval")
    # Map reference coordinates through the full eqx alignment, never interpolate
    # across indels or use substring search as evidence of placement.
    q, t = qa, start
    runs, starts = [], []
    ops = _CIGAR_RE.findall(anchor["cigar"])
    if ''.join(n + op for n, op in ops) != anchor["cigar"]:
        raise ValueError("Invalid locus anchor CIGAR")
    for n, op in ops:
        n = int(n)
        if n <= 0:
            raise ValueError("Invalid zero-length locus CIGAR operation")
        if op == '=' and wing[t:t + n] != read[q:q + n]:
            return
        if op != 'I':
            starts.append(t)
            runs.append((t, t + n, q, op))
            t += n
        if op != 'D':
            q += n
    if (q, t) != (qb, end):
        raise ValueError("Locus anchor CIGAR disagrees with intervals")
    aligned = sum(int(n) for n, op in ops if op in '=X')
    identity = sum(int(n) for n, op in ops if op == '=') / sum(int(n) for n, _ in ops)
    if aligned != anchor['bp'] or identity < .95 or abs(identity - anchor['identity']) > 1e-9:
        return

    def read_pos(t):
        if t == end:
            return qb
        a, _, q, op = runs[bisect_right(starts, t) - 1]
        return q if op == 'D' else q + t - a

    probes = {}
    # A repetitive inner tip does not disqualify a clean outer 3-kb core.
    for a in sorted(set(range(start, end - 2999, 3000)) | {end - 3000}):
        if a < start:
            continue
        core = wing[a:a + 3000]
        donor = read[read_pos(a):read_pos(a + 3000)]
        for i, word in outer_probes(core, donor, identity=anchor["identity"], floor=.95, mapq=anchor["mapq"]):
            t = a + i
            _, run_end, _, op = runs[bisect_right(starts, t) - 1]
            j = read_pos(t)
            if op == '=' and t + 31 <= run_end and read[j:j + 31] == word:
                probes[t] = dict(word=word, baseline_start0=origin + t, oriented_read_start0=j)
    if probes:
        # Absolute extent of the mapping window; PAF target offsets are relative to it.
        return dict(wing_interval0=[origin, origin + len(wing)], anchors_bp=anchor["bp"], mapq=anchor["mapq"],
                    identity=anchor["identity"], probes=[probes[t] for t in sorted(probes)])


def _nominate_molecule(row, raw, wings, span):
    if sha(raw) != row["molecule_sha256"]:
        # Attempt-selected reads may store the reverse complement of a prepared record.
        raw = rc(raw)
        if sha(raw) != row["molecule_sha256"]:
            raise ValueError("Locus molecule differs from its source")
    if len(raw) != row['molecule_length'] or row['strand'] not in {'+', '-'}:
        raise ValueError('Invalid locus molecule length or orientation')
    if span[0] < len(wings[0]):
        return
    read = raw if row["strand"] == '+' else rc(raw)
    a, b = row['start'], row['end']
    if row['strand'] == '-':
        a, b = len(read) - b, len(read) - a
    if (read[a:b] != row['seq'] or len(row['anchors']) != 2
            or [h['cut'] for h in row['anchors']] != [a, b]):
        raise ValueError('Locus anchors disagree with winning insert')
    for i, (h, wing) in enumerate(zip(row['anchors'], wings)):
        qs, qe = h['query']
        if row['strand'] == '-':
            qs, qe = len(read) - qe, len(read) - qs
        clip = h['target'][0] if i else len(wing) - h['target'][1]
        if clip != h['clip'] or (qs - clip if i else qe + clip) != h['cut']:
            return
    sides = [_outer_side(a, w, read, origin, row["strand"]) for a, w, origin in
             zip(row["anchors"], wings, (span[0] - len(wings[0]), span[1]))]
    if all(sides):
        return dict(molecule_id=row.get("molecule_id", row["id"]), molecule_sha256=_sequence_digest(read), sides=sides)


def _probe_words(molecules):
    return {p['word'] for m in molecules for side in m['sides'] for p in side['probes']}


def _batch_locus_census(jobs, found, wings, pools, baseline):
    """Share one census across potential rescues/merged jobs. This is a word
    location cache, not a vote, certificate, or change to the polishing plan.
    Final winners (including late attempt reads) must still replay their CIGARs.
    """
    from types import SimpleNamespace
    from FamilyTools import content_hash
    from TandemTail import genomic_unique, seal

    if not baseline:
        return {}
    by_job = {}
    for job in jobs:
        name, directory = job['job_name'], Path(job['job_dir'])
        rows = found.get(name, [])
        info = job.get('gap_info') or {}
        if not rows or not job.get('chromosome') or 'start' not in info:
            continue
        requested = info.get('internal_islands') or job.get('certify_locus')
        if not requested and sum(r['length'] > 0 for r in rows) < 12:
            continue
        choice = choose_reads(original_molecules([dict(r) for r in rows], SimpleNamespace(out=directory)))
        if not choice or choice[0]['length'] <= 0:
            continue
        seed, group, alternatives = choice
        if not requested:
            # Only non-unanimous repetitive seeds can be withheld. Ordinary jobs
            # contribute no words and incur no full-baseline lookup.
            if (all(r['seq'] == seed['seq'] for r in group) and len(group) > 1
                    or _top_kmer_fraction(seed['seq']) < REPEAT_TOP_KMER_FRAC):
                continue
            originals = tuple(next(fasta(directory / f'seq{s}.fasta'))[1] for s in ('left','right'))
            if assess_read_bridge(seed, group, alternatives, originals, seed['seq'],
                                  'low_complexity_not_polished')['decision'] == 'pass':
                continue
        span = [info['start'] - 1, info['end']]
        words = set()
        for row in group:
            raw = _seek_record(pools[row['platform']], row['record_offset'], row['id'], row['molecule_sha256'])
            nomination = _nominate_molecule(row, raw, wings[name], span)
            if nomination:
                words.update(_probe_words([nomination]))
        if words:
            by_job[name] = words
    if not by_job:
        return {}
    digest = content_hash(baseline)
    locations = genomic_unique(baseline, set.union(*by_job.values()), locations=True)
    if content_hash(baseline) != digest:
        raise ValueError('Baseline changed during batched probe census')
    result = {}
    for name, words in by_job.items():
        cache = dict(baseline_sha256=digest, locations={w: locations.get(w) for w in words})
        result[name] = dict(cache, sha256=seal(cache))
    return result


def _certify_locus(base, wings, group, local, cache):
    from FamilyTools import content_hash
    from TandemTail import genomic_unique, placed

    path = base.tandem_baseline
    span, chrom = base.gap_span0, base.chromosome
    if not (len(span) == 2 and 0 <= span[0] < span[1] and chrom):
        raise ValueError("Invalid gap locus")
    digest = content_hash(path)
    if getattr(base, 'locus_baseline_sha256', digest) != digest:
        raise ValueError("Baseline changed since search preparation")
    nominations = [m for row in group if (m := _nominate_molecule(row, local[row['platform'], row['id']], wings, span))]
    words = _probe_words(nominations)
    if cache is not None and cache['baseline_sha256'] != digest:
        raise ValueError('Changed read bridge locus census')
    cached = cache['locations'] if cache is not None else {}
    locations = {w: cached[w] for w in words & cached.keys()}
    missing = words - locations.keys()
    if missing:
        locations.update(genomic_unique(path, missing, locations=True))
    if content_hash(path) != digest:
        raise ValueError("Baseline changed during locus proof")
    certified = []
    for m in nominations:
        for side in m['sides']:
            side['probes'] = hits = [p for p in side['probes'] if tuple(locations.get(p['word']) or ()) ==
                                     (chrom, p['baseline_start0'])]
            if not all(placed([(p[key], p['word']) for p in hits], locations)
                       for key in ('oriented_read_start0', 'baseline_start0')):
                break
        else:
            certified.append(m)
    return dict(policy='outer-probes-v1', baseline_sha256=digest, chromosome=chrom,
                gap_span0=list(span), molecules=certified)


def read_bridge(search, base, wings):
    from ExtensionFamilies import read_json

    if search.winner or search.status not in {
        "exhausted",
        "round_limit",
        "length_limit",
        "terminal",
    }:
        return None
    directory = Path(base.out)
    local = {}
    source_locations = {}
    default_platform = getattr(base, "data_type", "ont")
    patterns = (
        "*.extensionReads.*.fa",
        "extensionReads.*.fa",
        "*.minimumThresholdExtensionReads.*.fa",
        "minimumThresholdExtensionReads.*.fa",
        "*.kmer.Reads.*.fa",
        "kmer.Reads.*.fa",
    )
    for family in search.families.values():
        for n in range(1, family.attempts + 1):
            attempt = directory / "attempts" / str(search.order[family.key]) / str(n)
            reads = attempt / "reads"
            reads_stage = reads / "stage.json"
            if not reads_stage.is_file():
                continue
            receipt = read_json(reads_stage)
            seen_files = set()
            for pattern in patterns:
                for file in sorted(reads.glob(pattern)):
                    if file in seen_files or not file.is_file() or file.stat().st_size == 0:
                        continue
                    seen_files.add(file)
                    from FamilyTools import content_hash

                    expected = receipt.get("files", {}).get(file.name)
                    if expected != content_hash(file):
                        raise ValueError("Changed selected reads")
                    platform = _platform_from_filename(file.name, default_platform)
                    for k, s, offset in located_fasta(file):
                        if (platform, k) in local and local[platform, k] not in (
                            s,
                            rc(s),
                        ):
                            raise ValueError("Conflicting molecule sequences: " + k)
                        source_locations.setdefault((platform, k), (str(file.relative_to(directory)), offset))
                        local.setdefault((platform, k), s)

    budget = search.max_length
    if wings is None:
        wings = windows(base.seqleft, base.seqright, int(base.edge))

    alternatives = {}
    baseline = getattr(base,"tandem_baseline",None)
    plan_rows = []
    cache = None
    read_plan_path = getattr(base, "read_bridge_plan", None)
    if read_plan_path and Path(read_plan_path).is_file():
        rplan = read_json(Path(read_plan_path))
        if rplan.get("schema") != "degap-read-bridge-plan-v2" or rplan.get("wings") != list(map(sha, wings)):
            raise ValueError("Read bridge plan flank mismatch")
        cache = rplan.get('locus_census') if baseline else None
        if cache is not None:
            from FamilyTools import content_hash
            from TandemTail import seal
            if (cache['sha256'] != seal({k:v for k,v in cache.items() if k != 'sha256'})
                    or cache['baseline_sha256'] != content_hash(baseline)):
                raise ValueError('Changed read bridge locus census')
        pools = rplan.get("pools", {})
        pool_paths = {}
        for p, meta in pools.items():
            ppath = _resolve_read_pool(base, directory, p)
            if not ppath.is_file() or ppath.stat().st_size != meta["size"]:
                raise ValueError("Changed prepared read pool: " + p)
            pool_paths[p] = ppath
        for cand in rplan.get("candidates", []):
            p = cand["platform"]
            ppath = pool_paths[p]
            full_seq = _seek_record(ppath, cand["record_offset"], cand["id"], cand["molecule_sha256"])
            if (p, cand["id"]) in local and local[p, cand["id"]] not in (full_seq, rc(full_seq)):
                raise ValueError("Conflicting molecule sequences: " + cand["id"])
            source_locations.setdefault((p, cand["id"]), (str(ppath), cand["record_offset"]))
            local.setdefault((p, cand["id"]), full_seq)
            oriented = full_seq if cand["strand"] == "+" else rc(full_seq)
            lo, hi = (
                (cand["start"], cand["end"])
                if cand["strand"] == "+"
                else (len(full_seq) - cand["end"], len(full_seq) - cand["start"])
            )
            text = oriented[lo:hi]
            if sha(text) != cand["sha256"] or not re.fullmatch("[ACGT]+", text):
                raise ValueError("Unverified planned read bridge interval")
            plan_rows.append(dict(cand, seq=text))
        for ptr in rplan.get("polishing_reads", []):
            p = ptr["platform"]
            ppath = pool_paths[p]
            pseq = _seek_record(ppath, ptr["record_offset"], ptr["id"], ptr["sha256"])
            if (p, ptr["id"]) in local and local[p, ptr["id"]] not in (pseq, rc(pseq)):
                raise ValueError("Conflicting molecule sequences: " + ptr["id"])
            source_locations.setdefault((p, ptr["id"]), (str(ppath), ptr["record_offset"]))
            local.setdefault((p, ptr["id"]), pseq)

    with TemporaryDirectory(dir=directory) as tmp:
        rows = []
        if local:
            # Scan attempt-selected reads not already reconstructed from read_bridge_plan.
            planned_keys = {(r["platform"], r["id"]) for r in plan_rows}
            for platform in ("hifi", "ont"):
                path = Path(tmp) / (platform + ".fa")
                with path.open("w") as out:
                    for (p, k), s in sorted(local.items()):
                        if p == platform and (p, k) not in planned_keys:
                            out.write(f">{k}\n{s}\n")
                if path.stat().st_size:
                    rows += scan(
                        path,
                        {"gap": wings},
                        platform,
                        int(base.edge),
                        budget,
                        base.thread,
                        tmp, baseline=baseline, alternatives=alternatives,
                    ).get("gap", [])
        # The selected-read pool above is temporary. Seal the offset and path
        # of the retained evidence record, not an offset into a deleted subset.
        from TandemTail import seal
        for row in rows:
            source, row['record_offset'] = source_locations[row['platform'], row['id']]
            if not Path(source).is_absolute():  # prepared pool is identified by platform
                row['record_path'] = source
        for plan in alternatives.get('gap', ()):
            source = plan['source']
            source['record_path'], source['record_offset'] = source_locations[source['platform'],source['id']]
            plan['sha256'] = seal({k:v for k,v in plan.items() if k!='sha256'})
        rows.extend(plan_rows)

        # Standalone single-gap fallback (when run without AutoGapfiller batch_read_plan):
        # scan working_hifi / working_ont directly if no spanning candidate was found yet.
        reads_info = getattr(base, "reads_info", None) or {}
        if not rows and not read_plan_path and reads_info:
            direct_pools = []
            for platform in ("hifi", "ont"):
                wpath = reads_info.get("working_" + platform)
                if wpath and Path(wpath).is_file() and Path(wpath).stat().st_size > 0:
                    direct_pools.append((platform, Path(wpath).resolve()))
            for platform, wpath in direct_pools:
                found_direct = scan(
                    wpath, {"gap": wings}, platform, int(base.edge), budget, base.thread, tmp, baseline=baseline, alternatives=alternatives
                ).get("gap", [])
                for cand in found_direct:
                    full_seq = _seek_record(wpath, cand["record_offset"], cand["id"], cand["molecule_sha256"])
                    local.setdefault((platform, cand["id"]), full_seq)
                rows.extend(found_direct)
            if rows and direct_pools:
                preview = choose_reads([dict(r) for r in rows])
                if preview and preview[0]["length"] > 0:
                    ptrs = _recruit_polishing_pointers(
                        direct_pools,
                        {"gap": preview[0]["seq"]},
                        {"gap": {r["id"] for r in rows}},
                        base.thread,
                        tmp,
                    ).get("gap", [])
                    pool_map = dict(direct_pools)
                    for ptr in ptrs:
                        pseq = _seek_record(pool_map[ptr["platform"]], ptr["record_offset"], ptr["id"], ptr["sha256"])
                        local.setdefault((ptr["platform"], ptr["id"]), pseq)

        search.tandem_alternatives = alternatives.get('gap',[])
        if not rows:
            return None
        choice = choose_reads(original_molecules(rows, base))
        if not choice:
            return None
        seed, group, alt = choice
        text, method = polish(
            seed,
            group,
            local,
            base.thread,
            tmp,
            [k for a in alt for k in a["molecules"]],
        )
        if budget is not None and len(text) > budget:
            text, method = seed["seq"], "over_budget_consensus"
        done = method in CONSENSUS_METHODS
        candidate = dict(seed, seq=text)
        evidence = dict(
            bridge_method="spanning_read_consensus"
            if len(group) > 1 and done
            else "spanning_read_single",
            confidence_tier="multi_molecule"
            if len(group) > 1
            else "single_strong_anchor",
            support_reads=len(group),
            source=summary(seed),
            supporting_molecules=[summary(c) for c in group],
            alternative_clusters=alt,
            polish_method=method,
            delivered_insert_sha256=sha(text if seed["length"] > 0 else ""),
            selection_reason="HiFi support, independent molecules, mean identity, anchor bp, MAPQ, stable identifier",
        )
        if seed["length"] > 0:
            # Mapping may use cropped gap-facing windows; assess/hash the original inputs.
            originals = tuple(next(fasta(path))[1] for path in (base.seqleft, base.seqright))
            assessment = assess_read_bridge(seed, group, alt, originals, text, method)
            if (baseline and getattr(base, 'chromosome', None) and getattr(base, 'gap_span0', None)
                    and (assessment['decision'] == 'diagnostic_only' or getattr(base, 'internal_islands', False)
                         or getattr(base, 'certify_locus', False))):
                assessment['locus_proof'] = _certify_locus(base, wings, group, local, cache)
                assessment.update(_read_decision(assessment, method))
            evidence['assessment'] = assessment
            if assessment['decision'] == 'diagnostic_only':
                del evidence['delivered_insert_sha256']
                search.diagnostic_bridge = evidence
                return None
        return candidate, evidence
