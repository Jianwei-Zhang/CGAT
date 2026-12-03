#!/usr/bin/env python3
"""Read a retained benchmark BAM/proposal; write ONLY to a new private output directory."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from telomere_baseline import census, scan
from telomere_path import Genome, write_assembly
from telomere_admission import admit
from telomere_teloclip import TeloclipProjection
from telomere_recipes import bind_reads
from refinement_tools import fingerprint
from run_orchestration import sha256_file
from workspace_layout import WorkspaceLayout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("retained", "proposal", "bam", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    a = parser.parse_args()
    meta = json.loads((a.retained / "summary.json").read_text())
    parent = Path(meta["genome"])
    layout = WorkspaceLayout.detect(parent.parent.parent)
    if a.output.resolve().is_relative_to(a.retained.resolve()) or a.output.resolve().is_relative_to(
        layout.root
    ):
        raise ValueError("output must be isolated")
    a.output.mkdir(parents=True, exist_ok=False)
    conversions = {}
    for file in meta["conversion_receipts"]:
        p = Path(file)
        conv = json.loads(p.read_text())
        key = fingerprint(conv["binding"])
        if (
            key != p.parent.name
            or sha256_file(p.with_name("read_ids.tsv.gz")) != conv["outputs"]["read_ids.tsv.gz"]
        ):
            raise ValueError("modified conversion")
        kinds = [
            k for k, files in meta["reads"].items() if any(Path(f).is_relative_to(p.parent) for f in files)
        ]
        if len(kinds) != 1:
            raise ValueError("ambiguous conversion")
        conversions[kinds[0]] = dict(**conv, fasta=str(p.with_name("reads_" + key[:16] + ".fa")))
    with Genome(parent, a.output) as b, Genome(a.proposal, a.output) as p:
        rules, plan = census(layout, b, b)
        proof = TeloclipProjection(a.retained / "extend.txt", a.retained / "overhang.tsv").certificates(
            b, a.bam
        )
        bind_reads(proof, conversions)
        rows, adds = admit(b, p, proof, plan["targets"], rules)
        final = a.output / "assembly.fa"
        write_assembly(b, adds, final)
        with Genome(final, a.output) as g:
            sig = scan(g, rules)
            for c, (_, n, header) in b.records.items():
                off = len(adds.get(c + ".L", b""))
                assert g.records[c][2] == header and g.records[c][1] == n + off + len(adds.get(c + ".R", b""))
                for i in range(0, n, 1 << 20):
                    j = min(n, i + (1 << 20))
                    assert b.seq(c, i, j) == g.seq(c, i + off, j + off)
            assert all(v["present"] == rows[k]["after"]["present"] for k, v in sig.items())
        result = dict(
            parent_sha256=sha256_file(parent),
            proposal_sha256=sha256_file(a.proposal),
            assembly_sha256=sha256_file(final),
            chromosomes=len(b.records),
            parent_bp=sum(n for _, n, _ in b.records.values()),
            before=sum(x["present"] for x in plan["before"].values()),
            after=sum(x["present"] for x in sig.values()),
            accepted={k: len(v) for k, v in adds.items()},
            rejected={k: v["reason"] for k, v in rows.items() if v["decision"] == "rejected"},
        )
        (a.output / "receipt.json").write_text(json.dumps(result, indent=2) + "\n")
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
