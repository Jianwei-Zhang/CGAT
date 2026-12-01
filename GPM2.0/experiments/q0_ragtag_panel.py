"""Replay RagTag 2.1.0 placement on frozen PAFs; compare whole-dataset paths, not assemblies."""
import argparse
import csv
from collections import defaultdict
from dataclasses import dataclass
from importlib.metadata import distribution
from pathlib import Path
import runpy
import sys

from q0_dataset_panel import SECONDARY, reference_roles, width


@dataclass(frozen=True)
class PathScore:
    ds: str
    components: tuple
    footprint: int
    oriented: int


def select(paths, ref_length):
    base = paths[0]
    viable = [p for p in paths if p.components and p.footprint >= base.footprint and p.oriented >= base.oriented
              and (not base.components or len(p.components) <= len(base.components))]
    if not viable:
        return base
    best = max(p.oriented for p in viable)
    return min((p for p in viable if (best - p.oriented) * 100 <= ref_length),
               key=lambda p: (len(p.components), -p.oriented, -p.footprint))


def replay(root, ds, roles, api):
    paf = root / "02_alignments" / (ds + "_vs_ref") / "result.paf"
    black = {t for t, role in roles.items() if role in SECONDARY}
    query = api["read_genome_alignments"](str(paf), set(), black)
    placed = defaultdict(list)
    strands = {}
    for q, aln in query.items():
        aln = aln.unique_anchor_filter(1000, keep_small=True)
        if aln is None:
            continue
        aln = aln.filter_mapq(10)
        if aln is None:
            continue
        aln = aln.merge_alns(merge_dist=100000, careful_merge=True)
        if aln.grouping_confidence > .2 and aln.location_confidence > 0 and aln.orientation_confidence > 0:
            placed[aln.best_ref_header].append((*aln.get_best_ref_pos(), q))
            strands[q] = aln.orientation
    paths = {t: tuple((q, strands[q]) for _, _, q in sorted(api["remove_contained"](rows)))
             for t, rows in placed.items()}
    owners = {q: (t, st) for t, path in paths.items() for q, st in path}
    raw, oriented = defaultdict(list), defaultdict(list)
    with paf.open() as f:
        for line in f:
            q, _, _, _, st, t, _, s, e, _, _, mq = line.split(maxsplit=12)[:12]
            if q in owners and owners[q][0] == t:
                interval = int(s), int(e)
                raw[t].append(interval)
                if owners[q][1] == st and 10 <= int(mq) < 255:
                    oriented[t].append(interval)
    return {t: PathScore(ds, paths.get(t, ()), width(raw[t]), width(oriented[t])) for t in roles}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", nargs="+", type=Path)
    args = parser.parse_args()
    dist = distribution("RagTag")
    if dist.version != "2.1.0":
        parser.error("this baseline requires RagTag 2.1.0")
    script, = (p for p in dist.files if p.name == "ragtag_scaffold.py")
    api = runpy.run_path(str(dist.locate_file(script)))
    out = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    out.writerow("run chr strategy dataset components raw_ref_bp oriented_mq10_ref_bp unknown_joins oriented_contigs".split())
    for root in args.runs:
        with (root / "01_inputs/01_reference/ref.fa.fai").open() as f:
            refs = {r[0]: int(r[1]) for r in csv.reader(f, delimiter="\t")}
        roles = reference_roles(root, refs)
        with (root / ".runtime/metadata/datasets.tsv").open() as f:
            pools = [replay(root, r["dataset_name"], roles, api) for r in csv.DictReader(f, delimiter="\t")]
        for t, length in refs.items():
            if roles[t] in SECONDARY:
                out.writerow([root.name, t, "excluded_" + roles[t], "", 0, 0, 0, 0, ""])
                continue
            paths = [pool[t] for pool in pools]
            for label, p in [("ragtag", p) for p in paths] + [("selected", select(paths, length))]:
                out.writerow([root.name, t, label, p.ds, len(p.components), p.footprint, p.oriented,
                              max(0, len(p.components) - 1), ",".join(q + ":" + st for q, st in p.components)])


if __name__ == "__main__":
    main()
