"""Replay one diagnostic bridge into a new, isolated FASTA. Never publish a job result."""

import argparse
import json
from pathlib import Path

from DirectBridge import _core_anchor, _seek_record, project
from FamilyOverlap import read_sequence
from FamilyTools import content_hash
from TandemTail import evaluate_plan, genomic_unique, placed


def replay(plan, left, right, pool, baseline, edge):
    source = plan["source"]
    wings = (left[-(edge + 50000) :], right[: edge + 50000])
    strand = plan["strand"]
    if source["baseline_sha256"] != content_hash(baseline):
        raise ValueError("Original assembly digest mismatch")
    query = _seek_record(pool, source["record_offset"], source["id"], plan["inputs"][2])
    anchors = source["anchors"]
    unique = genomic_unique(baseline, {w for a in anchors for _, w in a["probes"]})
    cuts = []
    for side, wing, a in zip("LR", wings, anchors, strict=True):
        f = [
            source["id"],
            len(query),
            *a["query"],
            strand,
            side,
            len(wing),
            *a["target"],
            0,
            0,
            a["mapq"],
            "cg:Z:" + a["cigar"],
        ]
        strict = project(f, query, wing, side, edge, source["platform"])
        cert = _core_anchor(f, query, wing, side, edge, source["platform"], strict)
        if not cert or not placed(cert["probes"], unique):
            raise ValueError("Lost original locus placement")
        cert["unique_probes"] = [w for _, w in cert["probes"] if w in unique]
        if json.loads(json.dumps(cert)) != a:
            raise ValueError("Bridge anchor did not replay")
        cuts.append(cert["cut"])
    raw = cuts if strand == "+" else [len(query) - cuts[1], len(query) - cuts[0]]
    if raw != plan["raw"] or [a["trim"] for a in anchors] != [plan["left_trim"], plan["right_trim"]]:
        raise ValueError("Changed original-molecule splice coordinates")
    # Plans hash the mapping windows, not the exterior of a chromosome.
    middle = evaluate_plan(plan, *wings, query, isolated=True)
    return left[: len(left) - len(wings[0])] + middle + right[len(wings[1]) :]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "sha256", "left", "right", "pool", "baseline", "out"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--edge", type=int, default=500)
    parser.add_argument("--isolated-evaluation", action="store_true", required=True)
    args = parser.parse_args()
    data = json.loads(Path(args.manifest).read_text())
    plans = [p for p in data["tandem_alternatives"] if p["sha256"] == args.sha256]
    if not plans:
        raise ValueError("Unknown tandem replacement plan")
    text = replay(
        plans[0], read_sequence(args.left), read_sequence(args.right), args.pool, args.baseline, args.edge
    )
    with Path(args.out).open("x") as out:
        out.write(">isolated_tandem_evaluation\n" + text + "\n")


if __name__ == "__main__":
    main()
