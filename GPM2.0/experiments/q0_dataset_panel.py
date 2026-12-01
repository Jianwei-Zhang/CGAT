"""Compare legacy DS1 placement and conservative per-chromosome DS scaffolds on saved PAFs."""
import argparse
import csv
import re
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path


def union(intervals):
    result = []
    for s, e in sorted(intervals):
        if result and result[-1][1] >= s:
            result[-1] = result[-1][0], max(result[-1][1], e)
        else:
            result.append((s, e))
    return result


def width(intervals):
    return sum(e - s for s, e in union(intervals))


@dataclass
class Placement:
    name: str
    strand: str
    intervals: list
    order: int
    rank: tuple


def legacy(rows):
    def covers(b, a):
        return union(b.intervals + a.intervals) == b.intervals
    return sorted((a for a in rows if not any(
        a is not b and covers(b, a) and (b.intervals != a.intervals or b.rank < a.rank)
        for b in rows)), key=lambda a: a.order)


def chain(rows):
    # Disjoint target envelopes only: a whole contig cannot overlap another chosen one.
    rows = sorted(rows, key=lambda a: (a.intervals[-1][1], a.name))
    ends = [r.intervals[-1][1] for r in rows]
    scores, back = [(0, 0)], []
    for i, r in enumerate(rows):
        j = bisect_right(ends, r.intervals[0][0], 0, i)
        score = scores[j][0] + width(r.intervals), scores[j][1] - 1
        take = score > scores[i]
        scores.append(score if take else scores[i]); back.append(j if take else -1)
    chosen, i = [], len(rows)
    while i:
        j = back[i - 1]
        if j >= 0:
            chosen.append(rows[i - 1]); i = j
        else:
            i -= 1
    return chosen[::-1]


def dominant_chain(anchors, strand):
    """Diagnostic DP: longest nonoverlapping collinear support in query bases."""
    score, previous = [], []
    for i, b in enumerate(anchors):
        best, parent = 0, -1
        for j in range(i):
            a = anchors[j]
            if a[3] <= b[2] and (a[5] <= b[4] if strand == "+" else b[5] <= a[4]):
                if score[j] > best:
                    best, parent = score[j], j
        score.append(best + b[3] - b[2]); previous.append(parent)
    path = []
    if score:
        i = max(range(len(score)), key=score.__getitem__)
        while i != -1:
            path.append(anchors[i]); i = previous[i]
    return path[::-1]


def extending_path(rows):
    """Keep advancing reference envelopes. An overlap is not a source trim."""
    ordered = sorted(rows, key=lambda a: (a.intervals[0][0], -a.intervals[-1][1],
                                           -width(a.intervals), a.name))
    path = []
    for row in ordered:
        if not path or row.intervals[-1][1] > path[-1].intervals[-1][1]:
            path.append(row)
    return path


def reference_roles(root, refs):
    """NCBI assembly report beside the run, otherwise explicit FASTA id tokens only."""
    roles = {}
    report = root / "assembly_report.txt"
    if report.exists():
        with report.open() as f:
            for row in csv.reader((line for line in f if line.strip() and not line.startswith("#")), delimiter="\t"):
                for name in (row[0], row[4], row[6], row[9]):
                    if name != "na" and name in refs:
                        roles[name] = row[1]
    for name in refs:
        if name not in roles:
            tokens = re.split(r"[_.:-]+", name.lower())
            roles[name] = ("unplaced-scaffold" if {"un", "chrun", "unplaced"}.intersection(tokens)
                           else "alt-scaffold" if "alt" in tokens else "unspecified")
    return roles


SECONDARY = {"unplaced-scaffold", "alt-scaffold"}


def reference_chain(hits, length, roles):
    groups = defaultdict(list)
    for h in hits:
        if 30 <= h[6] < 255 and h[0] in roles and roles[h[0]] not in SECONDARY:
            groups[h[:2]].append(h)
    ranked = []
    for (target, strand), anchors in groups.items():
        path = dominant_chain(sorted(anchors, key=lambda x: (x[2], x[3], x[4], x[5])), strand)
        bp = sum(h[3] - h[2] for h in path)
        ranked.append((bp, target, strand, path, width((h[2], h[3]) for h in anchors)))
    if not ranked:
        return []
    ranked.sort(reverse=True)
    bp, _, _, path, aligned = ranked[0]
    if bp < max(.8 * length, .95 * aligned) or (len(ranked) > 1 and ranked[1][0] > .05 * bp):
        return []
    return path


def candidates(root, refs, rescue, roles=None):
    def table(name):
        with (root / ".runtime/metadata" / (name + ".tsv")).open() as f:
            return list(csv.DictReader(f, delimiter="\t"))
    datasets = [r["dataset_name"] for r in table("datasets")]
    assigns = defaultdict(list)
    for r in table("chr_assignments"):
        if r["assigned_chr_name"] in refs:
            assigns[r["dataset_name"], r["seq_name"]].append(r)
    orders = {(r["member_dataset"], r["member_ctg"], r["target_chr"]): int(r["member_order"])
              for r in table("track_member_orders") if r["target_track"] == r["member_dataset"]}
    quality = {(r["dataset_name"], r["contig_name"]): (i, r) for i, r in enumerate(table("grt_contig_quality"))}
    old, new = defaultdict(list), defaultdict(list)
    for ds in datasets:
        hits = defaultdict(list)
        with (root / "02_alignments" / (ds + "_vs_ref") / "result.paf").open() as f:
            for line in f:
                q, ql, qs, qe, st, t, _, ts, te, _, bl, mq = line.split(maxsplit=12)[:12]
                if int(bl) >= 1000 or 4 * int(bl) >= int(ql):
                    hits[q].append((t, st, int(qs), int(qe), int(ts), int(te), int(mq)))
        for q, h in hits.items():
            i, qc = quality[ds, q]
            if qc["reads_qc_pass"] == "false":
                continue
            if roles is not None:
                path = reference_chain(h, int(qc["length_bp"]), roles)
                if path:
                    target, strand = path[0][:2]
                    new[ds, target].append(Placement(q, strand, union((x[4], x[5]) for x in path), 0, ()))
            options = assigns[ds, q]
            if not options:
                continue
            r = min(options, key=lambda x: (-int(x["support_bp"]), -float(x["support_percent"]),
                                             list(refs).index(x["assigned_chr_name"])))
            t, st = r["assigned_chr_name"], r["source_orientation"]
            own = [x for x in h if x[0] == t]
            if not own:
                continue
            rank = (-int(qc["length_bp"]), float(qc["n_fraction"]), i)
            if qc["reads_qc_pass"] != "not_run":
                rank = (-float(qc["qv"]), -float(qc["craq"] or 0), rank[1], rank[0], i)
            order = orders[ds, q, t]
            if ds == datasets[0]:
                old[t].append(Placement(q, st, union((x[4], x[5]) for x in own), order, rank))
            if roles is not None:
                continue
            strong = [x for x in h if 30 <= x[6] < 255]
            anchors = sorted([x for x in strong if x[:2] == (t, st)], key=lambda x: x[2])
            aligned = width((x[2], x[3]) for x in anchors)
            conflict = width((x[2], x[3]) for x in strong if x[:2] != (t, st))
            if not anchors or aligned < 0.8 * int(qc["length_bp"]) or conflict > 0.05 * aligned:
                continue
            if any(a[3] > b[2] or (a[5] > b[4] if st == "+" else b[5] > a[4])
                   for a, b in zip(anchors, anchors[1:])):
                if not rescue:
                    continue
                anchors = dominant_chain(anchors, st)
                span = sum(x[3] - x[2] for x in anchors)
                if span < max(0.95 * aligned, 0.8 * int(qc["length_bp"])):
                    continue
            new[ds, t].append(Placement(q, st, union((x[4], x[5]) for x in anchors), order, rank))
    return datasets, old, new


def compare(root, out, rescue=False, role_aware=False, overlap=False):
    with (root / "01_inputs/01_reference/ref.fa.fai").open() as f:
        refs = {r[0]: int(r[1]) for r in csv.reader(f, delimiter="\t")}
    roles = reference_roles(root, refs) if role_aware else None
    datasets, old, new = candidates(root, refs, rescue, roles)
    for t, length in refs.items():
        def emit(label, ds, p):
            bp = width(iv for a in p for iv in a.intervals)
            out.writerow([root.name, t, length, label, ds if p else "", len(p), bp,
                          ",".join(a.name + ":" + a.strand for a in p)])
        emit("ds1_replay", datasets[0], legacy(old[t]))
        if roles is not None and roles[t] in SECONDARY:
            emit("excluded_" + roles[t], "", [])
            continue
        build = extending_path if overlap else chain
        paths = [build(new[ds, t]) for ds in datasets]
        bp = [width(iv for a in p for iv in a.intervals) for p in paths]
        for pct in (0, 1, 2):
            viable = [i for i, p in enumerate(paths) if p and max(bp) - bp[i] <= length * pct / 100]
            i = min(viable, key=lambda i: (len(paths[i]), -bp[i], i)) if viable else 0
            emit("single_ds_%dpct" % pct, datasets[i], paths[i])


if __name__ == "__main__":
    import sys
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role-aware", action="store_true", help="use strongest primary collinear placement, exclude un/alt")
    parser.add_argument("--overlap", action="store_true", help="allow advancing contigs to overlap; do not infer a source trim")
    parser.add_argument("--dominant-chain", action="store_true", help="compare a 95%% dominant-chain panel")
    parser.add_argument("runs", type=Path, nargs="+")
    out = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    out.writerow("run chr ref_bp strategy dataset components footprint_bp oriented_contigs".split())
    args = parser.parse_args()
    for run in args.runs:
        compare(run, out, args.dominant_chain, args.role_aware, args.overlap)
