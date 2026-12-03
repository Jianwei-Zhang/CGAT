"""Native calls share only validated typed conversions, never filtered alignments."""

import csv
import gzip
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from project_minimap import project_policy, mapping_flags
from refinement_reads import shared_cache
from refinement_recipes import prepare_native_reads
from refinement_tools import fingerprint
from telomere_tools import resolve, load_lock, runtime_path, python_command


def bind_reads(evidence, conversions):
    wanted = {r for c in evidence.values() for r in c["reads"]}
    found = {}
    for kind, conv in conversions.items():
        if not wanted:
            break
        with gzip.open(Path(conv["fasta"]).with_name("read_ids.tsv.gz"), "rt") as f:
            for row in csv.DictReader(f, delimiter="\t"):
                r = row["converted_id"]
                if r not in wanted:
                    continue
                if r in found:
                    raise ValueError("ambiguous converted molecule")
                raw = conv["binding"]["inputs"][int(row["input_index"]) - 1]
                found[r] = dict(
                    input_sha256=raw["sha256"],
                    original_id=row["original_id"],
                    converted_id=r,
                    record_index=int(row["record_index"]),
                    platform=kind,
                    conversion=fingerprint(conv["binding"]),
                )
    if wanted != found.keys():
        raise ValueError("unbound winning read(s)")
    for c in evidence.values():
        c["bindings"] = [found[r] for r in c["reads"]]


def execute(tool, layout, job, parent, census, groups, threads):
    runtime = resolve(tool)
    lock = load_lock()
    home = runtime_path(Path(sys.prefix), tool, lock)
    prepared = prepare_native_reads("degap", groups, shared_cache(layout), shared_degap=True)
    shutil.copyfile(parent.path, job / "ref.fa")
    motif = census["motif"]
    targets = census["targets"]
    log = job / "commands.log"

    def run(*cmd):
        with log.open("ab") as out:
            out.write((shlex.join(list(map(str, cmd))) + "\n").encode())
            out.flush()
            subprocess.run(
                cmd,
                cwd=job,
                check=True,
                stdout=out,
                stderr=subprocess.STDOUT,
                env={**os.environ, "MPLCONFIGDIR": str(job / "mpl"), "OPENBLAS_NUM_THREADS": "1"},
            )

    (job / "native-started").touch(exist_ok=False)
    if tool == "telseeker":
        from telomere_telseeker import execute as seek

        proposal, status, evidence = seek(layout.root, job, parent, motif, targets, prepared, threads)
    else:
        from telomere_teloclip import TeloclipProjection

        if sum(n for _, n, _ in parent.records.values()) >= 8_000_000_000:
            raise ValueError("single-part mapper index not guaranteed")
        sam = str(Path(sys.prefix) / "bin/samtools")
        mapper = str(Path(sys.prefix) / "bin/minimap2")
        run(sam, "faidx", "ref.fa")
        with (job / "targets.bed").open("x") as out:
            for k in targets:
                c, s = k.rsplit(".", 1)
                n = parent.records[c][1]
                a, b = (0, min(n, 50000)) if s == "L" else (max(0, n - 50000), n)
                out.write(f"{c}\t{a}\t{b}\n")
        bams = {}
        clip = python_command(home, tool, "from teloclip.cli import main; main()")
        for kind, conv in prepared["conversions"].items():
            bam = kind + ".bam"
            bams[kind] = bam
            filt = (
                [*clip, "filter", "--ref-idx", "ref.fa.fai", "--motifs", motif]
                if tool == "teloclip"
                else python_command(
                    home,
                    tool,
                    "from telocomp_Filter_1 import processSamlines, read_fai; processSamlines(sys.stdin, read_fai('ref.fa.fai'))",
                )
            )
            pipeline = [
                [
                    mapper,
                    "-ax",
                    "map-" + kind,
                    "-I",
                    "8G",
                    *mapping_flags(project_policy(layout.root)),
                    "-t",
                    str(max(1, threads - 3)),
                    "ref.fa",
                    conv["fasta"],
                ],
                [sam, "view", "-h", "-L", "targets.bed", "-"],
                filt,
                [sam, "sort", "-m", "256M", "-o", bam, "-"],
            ]
            run("bash", "-o", "pipefail", "-c", " | ".join(shlex.join(v) for v in pipeline))
            run(sam, "quickcheck", bam)
            run(sam, "index", bam)
        (job / "mapping.json").write_text(json.dumps(dict(bams=bams, motif=motif, targets=targets)))
        if tool == "teloclip":
            bam = next(iter(bams.values()))
            if len(bams) > 1:
                bam = "combined.bam"
                run(sam, "merge", "-o", bam, *bams.values())
                run(sam, "index", bam)
            run(
                *clip,
                "extend",
                bam,
                "ref.fa",
                "--count-motifs",
                motif,
                "--output-fasta",
                "proposal.fa",
                "--stats-report",
                "extend.txt",
                "--overhang-log",
                "overhang.tsv",
            )
            evidence = TeloclipProjection(job / "extend.txt", job / "overhang.tsv").certificates(
                parent, job / bam
            )
        else:
            driver = Path(__file__).with_name("telomere_telocomp.py").resolve()
            run(*python_command(home, tool, "import runpy; runpy.run_path(sys.argv[1])['build']()", driver))
            evidence = json.loads((job / "max-evidence.json").read_text())
            for c in evidence.values():
                c["extension"] = c["extension"].encode()
        proposal, status = job / "proposal.fa", "completed"
    bind_reads(evidence, prepared["conversions"])
    return (
        proposal,
        status,
        evidence,
        dict(
            runtime_sha256=fingerprint(runtime),
            recipe=lock["tools"][tool]["recipe"],
            mapper_policy=project_policy(layout.root),
            threads=threads,
            target_ends=targets,
            conversions={k: fingerprint(v["binding"]) for k, v in prepared["conversions"].items()},
        ),
    )
