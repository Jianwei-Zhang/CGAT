"""Measured final-vs-anchor views, bounded independently of raw PAF size."""

import json
import os
import subprocess
import tempfile
from pathlib import Path

from backbone_entry import PRIVATE, entry, verify
from backbone_input import scan
from run_orchestration import atomic_write_json, fingerprint, sha256_file
from runtime_verification import (
    file_stat_stamp,
    load_stage_checkpoint_seal,
    resolve_sealed_sha256,
    verify_sealed_file,
)
from workspace_layout import workspace_join

INDEX = "metadata/backbone_comparison.json"
LIMIT = 2000


def overview(paf, queries, targets, limit=LIMIT):
    if limit < 1:
        raise ValueError("Invalid block budget")
    with paf.open("rb") as stream:
        total = sum(1 for line in stream if line.strip())
    blocks = []
    index = 0
    with paf.open() as stream:
        for line in stream:
            if not line.strip():
                continue
            f = line.rstrip().split("\t")
            q, n, a, b, strand, t, m, c, d, x, l, mq = f[:12]
            n, a, b, m, c, d, x, l, mq = map(int, (n, a, b, m, c, d, x, l, mq))
            if (
                queries.get(q) != n
                or targets.get(t) != m
                or not (
                    0 <= a < b <= n
                    and 0 <= c < d <= m
                    and strand in ("+", "-")
                    and 0 <= x <= l
                    and 0 <= mq <= 255
                )
            ):
                raise ValueError("Invalid comparison alignment or axis")
            # Equal-population bins in sealed mapper output order, with one real
            # representative (longest alignment, earliest on tie) per bin.
            slot = index * min(limit, total) // total
            index += 1
            if len(blocks) == slot:
                blocks.append(
                    dict(count=0, matches=0, aligned_bp=0, representative=None)
                )
            z = blocks[slot]
            z["count"] += 1
            z["matches"] += x
            z["aligned_bp"] += l
            if z["representative"] is None or l > z["representative"]["block_bp"]:
                z["representative"] = dict(
                    query=q,
                    start0=a,
                    end0=b,
                    target=t,
                    target_start0=c,
                    target_end0=d,
                    strand=strand,
                    mapq=mq,
                    block_bp=l,
                )
    return dict(
        blocks=blocks,
        total_blocks=total,
        aggregated=total > limit,
        aggregation="equal_population_longest_first_tie",
        limit=limit,
    )


def _default_threads(root) -> int:
    """Resolve workspace thread budget bounded by live scheduler CPU affinity."""
    avail = (
        len(os.sched_getaffinity(0))
        if hasattr(os, "sched_getaffinity")
        else (os.cpu_count() or 1)
    )
    avail = max(1, int(avail))
    try:
        opts = workspace_join(root, "metadata/prepare_options.tsv")
        if opts.is_file():
            for line in opts.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.rstrip("\r\n").split("\t")
                if len(parts) >= 2 and parts[0] == "threads":
                    return max(1, min(avail, int(parts[1]), 6))
    except Exception:
        pass
    return max(1, min(avail, 6))


def measure(root, query=None, version="baseline", *, output=None, threads=None):
    verify(root)
    eff_threads = _default_threads(root) if threads is None else max(1, int(threads))
    cfg = entry(root)
    home = workspace_join(root, PRIVATE)
    target = home / (
        "external.fa" if cfg["reference_mode"] == "external" else "targets.fa"
    )
    targets = scan(target, comparison=True)
    lengths = lambda records: {r["id"]: r["length"] for r in records}
    receipt = home / "comparison_receipt.json"
    q3_path = workspace_join(root, "grt/q/q3.fa")
    finalize_seal = load_stage_checkpoint_seal(root, "finalize", hasher=sha256_file)
    if query is None and receipt.is_file():
        saved_receipt = json.loads(receipt.read_bytes())
        if verify_sealed_file(
            q3_path,
            saved_receipt.get("assembly_sha256"),
            stamp=saved_receipt.get("assembly_stat"),
            check_header=True,
            hasher=sha256_file,
        ):
            validate_index(root)
            return json.loads(workspace_join(root, INDEX).read_bytes())
    views = []
    for name, fa in (
        [
            ("initial", home / "targets.fa"),
            (version, workspace_join(root, "grt/q/q3.fa")),
        ]
        if query is None
        else [(version, query)]
    ):
        records = scan(fa)
        qid = fingerprint(records)
        tid = fingerprint(targets)
        view = dict(
            query_records=records,
            version_id=name,
            query_axis_sha256=qid,
            target_axis_sha256=tid,
            coordinate_system="paf_0_based_half_open",
        )
        if cfg["reference_mode"] == "self_backbone" and qid == tid:
            view.update(
                status="identity_by_construction",
                blocks=[],
                total_blocks=0,
                aggregated=False,
            )
        else:
            work = workspace_join(root, "runs/backbone_comparison")
            work.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=work) as tmp:
                subprocess.run(
                    [
                        "minimap2",
                        "-t",
                        str(eff_threads),
                        "-x",
                        "asm10",
                        str(target),
                        str(fa),
                    ],
                    stdout=tmp,
                    check=True,
                )
                tmp.flush()
                path = Path(tmp.name)
                geometry = overview(path, lengths(records), lengths(targets))
                digest = sha256_file(path)
                raw = work / (digest + ".paf")
                if raw.exists() and not verify_sealed_file(
                    raw, digest, check_header=True, hasher=sha256_file
                ):
                    raise ValueError("Changed comparison evidence")
                if not raw.exists():
                    os.link(path, raw)
            view.update(
                status="measured" if geometry["total_blocks"] else "no_hits",
                alignment_artifact_sha256=digest,
                **geometry,
            )
        views.append(view)
    result = dict(
        schema="cgat.backbone-comparison.v1",
        reference_mode=cfg["reference_mode"],
        target_records=targets,
        views=views,
    )
    dest = output or workspace_join(root, INDEX)
    atomic_write_json(dest, result)
    if output is None:
        q3_sha = resolve_sealed_sha256(q3_path, seal=finalize_seal, hasher=sha256_file)
        atomic_write_json(
            home / "comparison_receipt.json",
            {
                "index_sha256": sha256_file(dest),
                "assembly_sha256": q3_sha,
                "assembly_stat": file_stat_stamp(q3_path),
            },
        )
    return result


def validate_index(root):
    index = workspace_join(root, INDEX)
    home = workspace_join(root, PRIVATE)
    receipt = json.loads((home / "comparison_receipt.json").read_bytes())
    result = json.loads(index.read_bytes())
    q3_path = workspace_join(root, "grt/q/q3.fa")
    if (
        receipt.get("index_sha256") != sha256_file(index)
        or not verify_sealed_file(
            q3_path,
            receipt.get("assembly_sha256"),
            stamp=receipt.get("assembly_stat"),
            check_header=True,
            hasher=sha256_file,
        )
    ):
        raise ValueError("Backbone comparison receipt changed")
    if result["reference_mode"] != entry(root)["reference_mode"]:
        raise ValueError("Comparison axis mismatch")
    for v in result["views"]:
        if v.get("alignment_artifact_sha256"):
            digest = v["alignment_artifact_sha256"]
            if not verify_sealed_file(
                workspace_join(root, "runs/backbone_comparison/" + digest + ".paf"),
                digest,
                check_header=True,
                hasher=sha256_file,
            ):
                raise ValueError("Raw comparison evidence changed")
