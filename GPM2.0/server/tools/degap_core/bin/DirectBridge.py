"""Nominate bridges from original molecules, never from a composed draft.

Coordinates in the evidence are zero-based half-open, including on reverse hits.
The reference of a PAF is the set of original gap-facing windows.
"""

import difflib
import hashlib
import re
import subprocess
from collections import Counter, defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

MAX_REPEAT_CLIP = 20000
REPEAT_BOUNDARY_BP = 1000
REPEAT_TOP_KMER_FRAC = 0.60
REPEAT_COSINE_FLOOR = 0.85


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
    cg = next((f[5:] for f in fields[12:] if f.startswith("cg:Z:")), "")
    ops = [(int(n), op) for n, op in re.findall(r"(\d+)([=XID])", cg)]
    if (
        not ops
        or "".join(f"{n}{op}" for n, op in ops) != cg
        or qlen != len(query)
        or tlen != len(wing)
        or strand not in ("+", "-")
        or not 20 <= mq < 255
    ):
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
    if (
        _top_kmer_fraction(wing[ts:te]) >= REPEAT_TOP_KMER_FRAC
        and _has_unique_region(wing)
    ):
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

    def subseq(x, y):
        return query[x:y] if strand == "+" else rc(query[qlen - y : qlen - x])

    a, b = (qs, qe) if strand == "+" else (qlen - qe, qlen - qs)
    if side == "L":
        clip = tlen - te
        cut = b + clip
        if cut > qlen:
            return
        wing_tail = wing[te:]
        read_tail = subseq(b, cut)
    else:
        clip = ts
        cut = a - clip
        if cut < 0:
            return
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
    )


def rank(c):
    l, r = c["anchors"]
    return (
        (l["identity"] + r["identity"]) / 2,
        l["bp"] + r["bp"],
        l["mapq"] + r["mapq"],
    )


def scan(pool, wings, platform, edge, budget, threads, work):
    """Two-pass mapping (fast dual-flank screen, then exact CIGAR only on dual-flank hits)."""
    found = defaultdict(list)
    seen = set()
    preset = {"external": "asm20", "ont": "map-ont", "hifi": "map-hifi"}[platform]
    with TemporaryDirectory(dir=work) as tmp:
        target = Path(tmp) / "wings.fa"
        screen_paf = Path(tmp) / "screen.paf"
        paf = Path(tmp) / "align.paf"
        names = {}
        with target.open("w") as out:
            for i, (gap, pair) in enumerate(sorted(wings.items())):
                for side, seq in zip("LR", pair):
                    key = f"w{i}{side}"
                    names[key] = (gap, side, seq)
                    out.write(f">{key}\n{seq}\n")
        # Pass 1: fast PAF screen without expensive base-level CIGAR DP.
        with screen_paf.open("w") as out:
            subprocess.run(
                [
                    "minimap2",
                    "-x",
                    preset,
                    "-t",
                    str(threads),
                    str(target),
                    str(pool),
                ],
                stdout=out,
                check=True,
            )
        side_seen = defaultdict(lambda: defaultdict(set))
        with screen_paf.open() as stream:
            for line in stream:
                f = line.rstrip().split("\t")
                if (
                    20 <= int(f[11]) < 255
                    and min(int(f[3]) - int(f[2]), int(f[8]) - int(f[7])) >= 1800
                ):
                    gap, side, _ = names[f[5]]
                    side_seen[f[0]][(gap, f[4])].add(side)
        dual_ids = {
            q
            for q, gap_sides in side_seen.items()
            if any(len(sides) == 2 for sides in gap_sides.values())
        }
        if not dual_ids:
            # Still validate no duplicate IDs in pool for external/read integrity.
            for name, _seq, _offset in located_fasta(pool):
                if name in seen:
                    raise ValueError("Duplicate bridge molecule ID: " + name)
                seen.add(name)
            return found

        # Stream pool once: validate IDs, cache dual-flank records, and write exact-CIGAR subset.
        dual_records = {}
        subset = Path(tmp) / "dual.fa"
        with subset.open("w") as out:
            for name, seq, offset in located_fasta(pool):
                if name in seen:
                    raise ValueError("Duplicate bridge molecule ID: " + name)
                seen.add(name)
                if name in dual_ids:
                    dual_records[name] = (seq, offset)
                    out.write(f">{name}\n{seq}\n")

        # Pass 2: exact base-level CIGAR (--eqx) only on molecules hitting both flanks.
        with paf.open("w") as out:
            subprocess.run(
                [
                    "minimap2",
                    "-x",
                    preset,
                    "-c",
                    "--eqx",
                    "-t",
                    str(threads),
                    str(target),
                    str(subset),
                ],
                stdout=out,
                check=True,
            )
        hits = defaultdict(list)
        with paf.open() as stream:
            for line in stream:
                f = line.rstrip().split("\t")
                if (
                    20 <= int(f[11]) < 255
                    and min(int(f[3]) - int(f[2]), int(f[8]) - int(f[7])) >= 1800
                ):
                    hits[f[0]].append(f)
        for name, (seq, offset) in dual_records.items():
            grouped = defaultdict(lambda: defaultdict(list))
            for f in hits.pop(name, []):
                gap, side, wing = names[f[5]]
                anchor = project(f, seq, wing, side, edge, platform)
                if anchor:
                    grouped[gap][side].append(anchor)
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
                        if b < a and (
                            l.get("clip_mode") == "repeat_tail"
                            or r.get("clip_mode") == "repeat_tail"
                            or not (
                                a - b <= edge
                                and wings[gap][0].endswith(text)
                                and wings[gap][1].startswith(text)
                            )
                        ):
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
                            sha256=sha(text),
                            anchors=[l, r],
                            **(
                                {"record_offset": offset}
                                if platform == "external"
                                else {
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
                if len(pairs) == 1:
                    found[gap].append(next(iter(pairs.values())))
    return found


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


def batch_plan(jobs, pool, edge, budget, threads, directory):
    from ExtensionFamilies import atomic_json

    wings = {
        j["job_name"]: windows(
            Path(j["job_dir"]) / "seqleft.fasta",
            Path(j["job_dir"]) / "seqright.fasta",
            edge,
        )
        for j in jobs
    }
    found = (
        scan(pool, wings, "external", edge, budget, threads, directory) if wings else {}
    )
    winners = external_winners(found)
    for j in jobs:
        g = j["job_name"]
        atomic_json(
            Path(j["job_dir"]) / "bridge-input.json",
            dict(
                pool=str(Path(pool).resolve()),
                wings=list(map(sha, wings[g])),
                winner=winners.get(g),
            ),
        )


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
        return (
            not any(c["platform"] == "hifi" for c in group),
            -len(group),
            *[-sum(s) / len(s) for s in scores],
            tuple(sorted((c["platform"], c["id"]) for c in group)),
        )

    eligible = [
        g
        for g in clusters
        if len(g) > 1
        or all(a["bp"] >= 3000 and a["mapq"] >= 30 for a in g[0]["anchors"])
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
            dict(lengths=[c["length"] for c in g], molecules=[c["id"] for c in g])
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
                    for k, s in fasta(file):
                        if (platform, k) in local and local[platform, k] not in (
                            s,
                            rc(s),
                        ):
                            raise ValueError("Conflicting molecule sequences: " + k)
                        local.setdefault((platform, k), s)
    if not local:
        return None
    budget = search.max_length
    if wings is None:
        wings = windows(base.seqleft, base.seqright, int(base.edge))
    with TemporaryDirectory(dir=directory) as tmp:
        rows = []
        for platform in ("hifi", "ont"):
            path = Path(tmp) / (platform + ".fa")
            with path.open("w") as out:
                for (p, k), s in sorted(local.items()):
                    if p == platform:
                        out.write(f">{k}\n{s}\n")
            if path.stat().st_size:
                rows += scan(
                    path,
                    {"gap": wings},
                    platform,
                    int(base.edge),
                    budget,
                    base.thread,
                    tmp,
                ).get("gap", [])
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
        done = method in (
            "racon",
            "anchored_poa",
            "unanimous_full_span_consensus",
        )
        candidate = dict(seed, seq=text)
        return candidate, dict(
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
