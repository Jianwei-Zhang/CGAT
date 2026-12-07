"""Native calls share validated typed conversions and optional pre-filter SAM streams, never filtered alignments."""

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
from run_orchestration import sha256_file
from telomere_alignment_cache import CacheQuotaError, TelomereAlignmentCache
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


def _run_consumer_pipeline(*, cached, filt_cmd, sort_cmd, cwd, log_path, env):
    p_filt = None
    p_sort = None
    with log_path.open("ab") as log_out:
        header = (
            f"# [telomere-alignment-cache] consumer key={cached.key} reused={cached.reused}\n"
            + shlex.join(list(map(str, filt_cmd)))
            + " | "
            + shlex.join(list(map(str, sort_cmd)))
            + "\n"
        )
        log_out.write(header.encode("utf-8"))
        log_out.flush()
        try:
            p_filt = subprocess.Popen(
                filt_cmd,
                cwd=cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log_out,
                env=env,
            )
            p_sort = subprocess.Popen(
                sort_cmd,
                cwd=cwd,
                stdin=p_filt.stdout,
                stdout=log_out,
                stderr=log_out,
                env=env,
            )
            p_filt.stdout.close()
            broken_pipe = False
            try:
                with cached.open_stream() as sam_stream:
                    for chunk in sam_stream:
                        try:
                            p_filt.stdin.write(chunk)
                        except BrokenPipeError:
                            broken_pipe = True
                            break
            finally:
                try:
                    p_filt.stdin.close()
                except BrokenPipeError:
                    broken_pipe = True
            rc_sort = p_sort.wait()
            rc_filt = p_filt.wait()
        finally:
            for proc in (p_sort, p_filt):
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=5)
                    except (OSError, subprocess.TimeoutExpired):
                        try:
                            proc.kill()
                            proc.wait(timeout=5)
                        except (OSError, subprocess.SubprocessError):
                            pass
    if rc_filt != 0:
        raise subprocess.CalledProcessError(rc_filt, filt_cmd)
    if rc_sort != 0:
        raise subprocess.CalledProcessError(rc_sort, sort_cmd)
    if broken_pipe:
        raise RuntimeError("telomere alignment consumer filter closed stdin before reading complete SAM stream")


def execute(
    tool,
    layout,
    job,
    parent,
    census,
    groups,
    threads,
    *,
    alignment_cache=None,
    use_shared_cache=None,
    parent_lineage=None,
):
    runtime = resolve(tool)
    lock = load_lock()
    home = runtime_path(Path(sys.prefix), tool, lock)
    prepared = prepare_native_reads("degap", groups, shared_cache(layout), shared_degap=True)
    shutil.copyfile(parent.path, job / "ref.fa")
    motif = census["motif"]
    targets = census["targets"]
    policy = project_policy(layout.root)
    log = job / "commands.log"
    proc_env = {**os.environ, "MPLCONFIGDIR": str(job / "mpl"), "OPENBLAS_NUM_THREADS": "1"}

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
                env=proc_env,
            )

    if use_shared_cache is False:
        active_cache = None
    elif alignment_cache is not None:
        active_cache = (
            alignment_cache
            if isinstance(alignment_cache, TelomereAlignmentCache)
            else TelomereAlignmentCache(Path(alignment_cache))
        )
    elif use_shared_cache is True:
        active_cache = TelomereAlignmentCache(layout.path(".runtime/telomere/alignment_cache"))
    else:
        active_cache = None

    shared_alignment_producers = {}

    (job / "native-started").touch(exist_ok=False)
    if tool == "degap":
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
        effective_lineage = (
            dict(parent_lineage)
            if parent_lineage is not None
            else {
                "parent_path": str(Path(parent.path).resolve()),
                "assembly_sha256": sha256_file(Path(parent.path)),
            }
        )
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
            sort_cmd = [sam, "sort", "-m", "256M", "-o", bam, "-"]
            cached = None
            if active_cache is not None and tool in {"teloclip", "telocomp"}:
                try:
                    cached = active_cache.get_or_produce(
                        ref_fasta=job / "ref.fa",
                        ref_fai=job / "ref.fa.fai",
                        targets_bed=job / "targets.bed",
                        converted_fasta=Path(conv["fasta"]),
                        conversion_binding=conv["binding"],
                        platform=kind,
                        mapper=Path(mapper),
                        samtools=Path(sam),
                        mapper_policy=policy,
                        threads=max(1, threads - 3),
                        parent_lineage=effective_lineage,
                        target_ends=list(targets),
                        cwd=job,
                        log_path=log,
                        env=proc_env,
                    )
                except CacheQuotaError as exc:
                    with log.open("ab") as out:
                        out.write(
                            f"# [telomere-alignment-cache] quota fallback to direct stream: {exc}\n".encode("utf-8")
                        )
                    cached = None
            if cached is not None:
                _run_consumer_pipeline(
                    cached=cached,
                    filt_cmd=filt,
                    sort_cmd=sort_cmd,
                    cwd=job,
                    log_path=log,
                    env=proc_env,
                )
                try:
                    receipt_rel = cached.producer_receipt_path.resolve().relative_to(layout.root.resolve()).as_posix()
                except ValueError:
                    receipt_rel = str(cached.producer_receipt_path)
                shared_alignment_producers[kind] = {
                    "producer_receipt_relpath": receipt_rel,
                    "producer_receipt_sha256": cached.producer_receipt_sha256,
                    "uncompressed_sha256": cached.uncompressed_sha256,
                    "reused": cached.reused,
                }
            else:
                pipeline = [
                    [
                        mapper,
                        "-ax",
                        "map-" + kind,
                        "-I",
                        "8G",
                        *mapping_flags(policy),
                        "-t",
                        str(max(1, threads - 3)),
                        "ref.fa",
                        conv["fasta"],
                    ],
                    [sam, "view", "-h", "-L", "targets.bed", "-"],
                    filt,
                    sort_cmd,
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
    recipe_meta = dict(
        runtime_sha256=fingerprint(runtime),
        recipe=lock["tools"][tool]["recipe"],
        mapper_policy=policy,
        threads=threads,
        target_ends=targets,
        conversions={k: fingerprint(v["binding"]) for k, v in prepared["conversions"].items()},
    )
    if shared_alignment_producers:
        recipe_meta["shared_alignment_producers"] = shared_alignment_producers
    return proposal, status, evidence, recipe_meta
