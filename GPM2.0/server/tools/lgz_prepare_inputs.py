#!/usr/bin/env python3

"""Build the locked LGZ recipe, q0, ordinary donor set, and telomere donor set."""

from __future__ import annotations

try:
    from workspace_layout import WorkspaceLayout, workspace_join, canonical_relative
except ModuleNotFoundError:
    from .workspace_layout import WorkspaceLayout, workspace_join, canonical_relative


try:
    from run_resources import execution_threads, execution_qc_memory
except ModuleNotFoundError:  # Imported through server.tools.
    from .run_resources import execution_threads, execution_qc_memory

import argparse
import csv
import hashlib
import io
import json
import os
import sys
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Iterable, Mapping

try:
    from runtime_verification import strict_verify
except ModuleNotFoundError:
    from .runtime_verification import strict_verify


try:
    from lgz_core.donor_assignment_policy import AssignmentPolicy, snapshot, locality_pins, prepare_binding
    from lgz_core.common import *
    from lgz_core.q0_freeze_workers import scheduling
    from lgz_core.q0_sources import Q0EvidenceError, SourceKey
    from lgz_core.q0_backbone_prepare import build_backbone, secondary_refs
    from lgz_core.q0_breakpoints import HYBRID_CONSTRUCTION
    from lgz_core.q0_chimera_assay import (
        analyze_workspace_pafs,
        discover_hifi_reads,
        discover_ont_reads,
        generate_q0_breakpoints_certificate,
    )
    from lgz_core.q0_publication import (PACKAGE_SCHEMA_VERSION, publication_identity, source_occupancy,
        HYBRID_FREEZE, LEGACY_FREEZE, donor_exclusions, review, source_profile, unoccupied, stage_selection, freeze_manifest, validate_prepared_q0)
except ModuleNotFoundError:  # Imported as server.tools.grt_prepare_inputs.
    from .lgz_core.donor_assignment_policy import AssignmentPolicy, snapshot, locality_pins, prepare_binding
    from .lgz_core.common import *
    from .lgz_core.q0_freeze_workers import scheduling
    from .lgz_core.q0_sources import Q0EvidenceError, SourceKey
    from .lgz_core.q0_backbone_prepare import build_backbone, secondary_refs
    from .lgz_core.q0_breakpoints import HYBRID_CONSTRUCTION
    from .lgz_core.q0_chimera_assay import (
        analyze_workspace_pafs,
        discover_hifi_reads,
        discover_ont_reads,
        generate_q0_breakpoints_certificate,
    )
    from .lgz_core.q0_publication import (PACKAGE_SCHEMA_VERSION, publication_identity, source_occupancy,
        HYBRID_FREEZE, LEGACY_FREEZE, donor_exclusions, review, source_profile, unoccupied, stage_selection, freeze_manifest, validate_prepared_q0)


# Q0 evidence and this producer consume some of the same files. Share a digest
# only after a stable byte read; modified files still require a fresh digest.
try:
    from run_orchestration import sha256_file
except ModuleNotFoundError:
    from .run_orchestration import sha256_file


def _stat_signature(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _scan_fasta_lengths(path: Path) -> tuple[list[str], dict[str, int]]:
    """Stream FASTA record order and lengths without retaining sequence bases in RAM."""
    if not path.is_file():
        fail(f"FASTA is missing: {path}")
    order: list[str] = []
    lengths: dict[str, int] = {}
    name: str | None = None
    cur_len = 0
    with path.open(encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith(">"):
                if name is not None:
                    order.append(name)
                    lengths[name] = cur_len
                name = line[1:].split()[0]
                if not name or name in lengths:
                    fail(f"empty or duplicate FASTA ID at {path}:{line_number}: {name!r}")
                cur_len = 0
            else:
                if name is None:
                    fail(f"sequence appears before FASTA header at {path}:{line_number}")
                cur_len += len(line)
    if name is not None:
        order.append(name)
        lengths[name] = cur_len
    if not order:
        fail(f"FASTA has no records: {path}")
    return order, lengths


def read_reference_lengths(
    server_dir: Path,
    reference: Mapping[str, str],
    reference_fasta: Path,
) -> tuple[list[str], dict[str, int]]:
    """Read reference chromosome order and lengths in O(1) from a fresh .fai, else stream FASTA."""
    if not reference_fasta.is_file():
        fail(f"FASTA is missing: {reference_fasta}")
    candidates: list[Path] = []
    fai_rel = reference.get("fai_relpath")
    if fai_rel:
        candidates.append(workspace_join(server_dir, fai_rel))
    sidecar = reference_fasta.with_name(reference_fasta.name + ".fai")
    if sidecar not in candidates:
        candidates.append(sidecar)
    try:
        ref_stat = reference_fasta.stat()
    except OSError:
        return _scan_fasta_lengths(reference_fasta)
    for fai_path in candidates:
        if not fai_path.is_file():
            continue
        try:
            fai_stat = fai_path.stat()
            if fai_stat.st_size <= 0 or fai_stat.st_mtime_ns < ref_stat.st_mtime_ns:
                continue
            order: list[str] = []
            lengths: dict[str, int] = {}
            valid = True
            with fai_path.open(encoding="utf-8") as handle:
                for raw_line in handle:
                    line = raw_line.rstrip("\r\n")
                    if not line:
                        valid = False
                        break
                    parts = line.split("\t")
                    if len(parts) < 5:
                        valid = False
                        break
                    name = parts[0]
                    length = int(parts[1])
                    offset = int(parts[2])
                    linebases = int(parts[3])
                    linewidth = int(parts[4])
                    if (
                        not name
                        or any(ch.isspace() for ch in name)
                        or name in lengths
                        or length <= 0
                        or offset < 0
                        or linebases <= 0
                        or linewidth < linebases
                    ):
                        valid = False
                        break
                    order.append(name)
                    lengths[name] = length
            if valid and order:
                return order, lengths
        except (OSError, UnicodeError, ValueError):
            continue
    return _scan_fasta_lengths(reference_fasta)


def _hash_unique_paths(
    paths: Iterable[Path],
    *,
    max_workers: int = 1,
    precomputed: Mapping[Path, str] | None = None,
) -> dict[Path, str]:
    """Hash unique resolved paths once, bounded-parallel when multiple files need hashing."""
    digests: dict[Path, str] = {}
    if precomputed:
        for key, digest in precomputed.items():
            digests[Path(key).resolve()] = digest
    pending: list[tuple[Path, Path]] = []
    seen: set[Path] = set(digests)
    for path in paths:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            pending.append((resolved, path))
    if not pending:
        return digests
    workers = min(max(1, int(max_workers)), 8, len(pending))
    if workers == 1:
        for resolved, path in pending:
            digests[resolved] = sha256_file(path)
        return digests
    pool = ThreadPoolExecutor(max_workers=workers)
    futures = {}
    try:
        futures = {pool.submit(sha256_file, path): resolved for resolved, path in pending}
        for future in as_completed(futures):
            digests[futures[future]] = future.result()
    except BaseException:
        for future in futures:
            future.cancel()
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    return digests


def path_hashes(
    paths: Iterable[Path],
    root: Path,
    *,
    precomputed_hashes: Mapping[Path, str] | None = None,
    max_workers: int = 1,
) -> dict[str, str]:
    ordered = sorted(paths, key=lambda value: value.as_posix())
    digests = _hash_unique_paths(ordered, max_workers=max_workers, precomputed=precomputed_hashes)
    return {
        path.relative_to(root).as_posix(): digests[path.resolve()]
        for path in ordered
    }


def parse_merqury_qv(path: Path) -> dict[str, float]:
    scores: dict[str, float] = {}
    with path.open(encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            fields = line.split()
            if len(fields) < 4:
                fail(f"invalid Merqury QV row at {path}:{line_number}")
            value = float(fields[3])
            if fields[0] in scores:
                fail(f"duplicate Merqury contig score in {path}: {fields[0]}")
            scores[fields[0]] = value
    return scores


def parse_craq_report(path: Path) -> dict[str, float]:
    scores: dict[str, float] = {}
    started = False
    with path.open(encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("#Chr") or "Avg.CRE(R-AQI)" in line:
                started = True
                continue
            if not started or line.startswith("#"):
                continue
            fields = re.split(r"\s+", line)
            if len(fields) < 6 or fields[0] in {"Genome", "Total", "Summary"}:
                continue
            match = re.search(r"\(([^)]+)\)", fields[-2])
            if match is None:
                fail(f"invalid CRAQ score at {path}:{line_number}")
            if fields[0] in scores:
                fail(f"duplicate CRAQ contig score in {path}: {fields[0]}")
            scores[fields[0]] = float(match.group(1))
    return scores


LGZ_STAGE_STATUS_FIELDS = [
    "stage",
    "q_input_version",
    "q_input_sha256",
    "q_output_version",
    "q_output_sha256",
    "donor_set_id",
    "status",
    "checkpoint_relpath",
    "checkpoint_sha256",
]


DONOR_CHECKPOINT = "grt/checkpoints/donor_freeze.json"
STAGE_STATUS = "metadata/grt_stage_status.tsv"
FREEZE_MANIFEST = "metadata/grt_q0_freeze.json"
SELECTION_MANIFEST = "metadata/grt_q0_selection.json"


def published_stage_rows(layout):
    """None means provably unprepared; a partial publication is not a cache miss."""
    status = layout.path(STAGE_STATUS)
    markers = [layout.path(name) for name in (FREEZE_MANIFEST, SELECTION_MANIFEST, DONOR_CHECKPOINT,
                                              "metadata/grt_recipe.tsv", "grt/q/q0.fa")]
    if any(p.is_symlink() for p in [status, *markers]):
        fail("symlink in published Q0 receipts")
    rows = read_tsv(status, LGZ_STAGE_STATUS_FIELDS) if status.exists() else []
    donors = [r for r in rows if r["stage"] == "donor_freeze"]
    if not any(p.exists() for p in markers) and not donors and not any(r["status"] == "success" for r in rows):
        return None
    if not all(p.is_file() for p in markers) or len(donors) != 1:
        fail("incomplete published Q0: expected freeze, selection, donor checkpoint and stage receipt")
    return rows


def bound_donor_checkpoint(layout, rows, stamp):
    path = layout.path(DONOR_CHECKPOINT)
    row = next(r for r in rows if r["stage"] == "donor_freeze")
    if row["checkpoint_relpath"] != DONOR_CHECKPOINT or row["checkpoint_sha256"] != sha256_file(path):
        fail("invalid published donor freeze checkpoint binding")
    cp = json.loads(path.read_bytes())
    recipe, = read_tsv(layout.path("metadata/grt_recipe.tsv"))
    q0_digest = stamp["artifacts"]["grt/q/q0.fa"]
    if (cp["workflow"] != WORKFLOW or cp["stage"] != "donor_freeze" or cp["status"] != "success"
            or row["status"] != "success" or row["q_input_version"] != "q0" or row["q_output_version"] != "q0"
            or not row["q_input_sha256"] == row["q_output_sha256"] == cp["q0_sha256"] == q0_digest
            or not row["donor_set_id"] == cp["donor_set_id"] == recipe["donor_set_id"]
            or cp["tel_donor_set_id"] != recipe["tel_donor_set_id"] or cp["recipe_id"] != recipe["recipe_id"]
            or sha256_bytes(canonical_json(cp["fingerprint_payload"]).encode()) != cp["input_fingerprint"]):
        fail("invalid published donor freeze checkpoint")
    return cp


def legacy_craq_links(layout, stamp, payload, outputs):
    """Recognize only inventoried, hash-bound CRAQ input links; never follow output links."""
    qc = layout.path("grt/qc")
    if qc.is_symlink():
        fail("unexpected published QC directory symlink")
    links = [p for p in qc.rglob("*") if p.is_symlink()]
    if not links:
        return set()
    datasets = stamp["source_fastas"]
    inputs = payload["inputs"]
    # Older recipes record reads after the mapper version files, followed
    # only by the optional assembly report and telomere rules (in that order).
    versions = {layout.path(f"runs/{ds}_vs_ref/tool_version.txt") for ds in datasets}
    last = max((i for i, r in enumerate(inputs) if layout.root / r["path"] in versions), default=-1)
    if last < 0 or payload["reads_qc_mode"] != "full" or payload["reads_qc_enabled"] is not True:
        fail("published QC links are not bound to a full reads-QC recipe")
    tail = inputs[last + 1:]
    for optional in (layout.path("tel/rules.tsv"), layout.root / "assembly_report.txt"):
        if tail and layout.root / tail[-1]["path"] == optional:
            tail = tail[:-1]
    reads = {layout.root / r["path"]: r["sha256"] for r in tail}
    input_hashes = {layout.root / r["path"]: r["sha256"] for r in inputs}
    for p in links:
        parts = p.relative_to(qc).parts
        if (len(parts) != 4 or parts[0] not in datasets or parts[1:3] != ("craq_output", parts[0])
                or p not in outputs or p.suffix in {".qv", ".Report"}):
            fail(f"unexpected published QC symlink: {p}")
        target = p.resolve(strict=True)
        genome = layout.path(datasets[parts[0]])
        digest = input_hashes.get(genome) if target == genome.resolve() else reads.get(target)
        if p.name != target.name or digest != outputs[p] or sha256_file(target) != digest:
            fail(f"published CRAQ link does not match its original input: {p}")
    return set(links)


def verified_donor_outputs(layout, cp, stamp, *, allow_qc_repair, legacy_delivery):
    """Check the prior inventory before comparing recipes or changing any bytes."""
    outputs = {layout.path(k): v for k, v in cp["output_hashes"].items()}
    required = {layout.path(k): v for k, v in stamp["artifacts"].items()}
    freeze = layout.path(FREEZE_MANIFEST)
    required[freeze] = sha256_file(freeze)
    if len(outputs) != len(cp["output_hashes"]) or not required.items() <= outputs.items():
        fail("published donor checkpoint differs from the frozen output inventory")
    links = legacy_craq_links(layout, stamp, cp["fingerprint_payload"], outputs)
    qc = layout.path("grt/qc")
    stale_qc = set()
    # Portable v2 deliveries omit producer-only matrix caches. All artifacts
    # actually used by the old selector are checked by validate_prepared_q0.
    legacy_cache = layout.path("grt/evidence/q0_prepare")

    def check(path, ok):
        if path.is_symlink():
            fail(f"unexpected symlink in donor freeze outputs: {path}")
        if ok:
            return
        if (legacy_delivery and not path.exists()
                and (path.is_relative_to(legacy_cache) or path == layout.path("metadata/grt_q0_evidence.json"))):
            return
        if allow_qc_repair and not links and path.is_relative_to(qc):
            stale_qc.add(path)
            return
        fail(f"published donor freeze output missing or changed: {path}")

    for rel in cp["required_directories"]:
        path = layout.path(rel)
        check(path, path.is_dir())
    for path, expected in outputs.items():
        if path not in links:
            check(path, not path.is_symlink() and path.is_file() and sha256_file(path) == expected)
    return links, stale_qc


def migrate_legacy_qc_symlinks(layout, checkpoint, rows, links):
    """Install the verified receipt pair; restore both receipts and links on error."""
    if not links:
        return
    cp = layout.path(DONOR_CHECKPOINT)
    status = layout.path(STAGE_STATUS)
    updated = dict(checkpoint, output_hashes={k: v for k, v in checkpoint["output_hashes"].items()
                                               if layout.path(k) not in links})
    with tempfile.TemporaryDirectory(prefix=".qc-migration-", dir=layout.root) as tmp:
        tmp = Path(tmp)
        staged_cp, staged_status = tmp / "checkpoint", tmp / "status"
        staged_cp.write_text(json.dumps(updated, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        write_tsv(staged_status, LGZ_STAGE_STATUS_FIELDS,
                  [dict(r, checkpoint_sha256=sha256_file(staged_cp)) if r["stage"] == "donor_freeze" else r for r in rows])
        if (read_tsv(status, LGZ_STAGE_STATUS_FIELDS) != rows or sha256_file(cp) !=
                next(r["checkpoint_sha256"] for r in rows if r["stage"] == "donor_freeze")):
            fail("donor freeze receipts changed during QC link verification")
        undo = []
        try:
            # The stage receipt is the commit point. Until its last rename,
            # readers see the old tree or a checkpoint/stage mismatch, never a hit.
            os.link(cp, tmp / "checkpoint.old")
            os.replace(staged_cp, cp)
            undo.append((tmp / "checkpoint.old", cp))
            for i, link in enumerate(sorted(links)):
                saved = tmp / f"link-{i}"
                os.replace(link, saved)
                undo.append((saved, link))
            os.replace(staged_status, status)
        except BaseException:
            for saved, path in reversed(undo):
                os.replace(saved, path)
            raise
    print("Removed legacy external CRAQ input links from the LGZ checkpoint: "
          + ", ".join(str(p.relative_to(layout.root)) for p in links))


def reads_qc_thread_plan(threads: int, dataset_count: int) -> tuple[int, list[int], int]:
    cpu_count = (
        len(os.sched_getaffinity(0))
        if hasattr(os, "sched_getaffinity")
        else (os.cpu_count() or 1)
    )
    thread_budget = max(1, min(threads, cpu_count))
    workers = max(1, min(dataset_count, thread_budget))
    base_threads, extra_threads = divmod(thread_budget, workers)
    allocations = [
        base_threads + (1 if index < extra_threads else 0)
        for index in range(dataset_count)
    ]
    return workers, allocations, thread_budget


def dataset_qc_scores(
    dataset_root: Path,
    dataset_name: str,
    contig_names: list[str],
    run_craq: bool,
) -> tuple[dict[str, float], dict[str, float], Path, Path | None]:
    merqury_root = dataset_root / "merqury"
    expected_qv = merqury_root / "merqury_out.contigs.qv"
    qv_candidates = sorted(merqury_root.rglob("*.qv"))
    if expected_qv.is_file():
        qv_path = expected_qv
    elif len(qv_candidates) == 1:
        qv_path = qv_candidates[0]
    elif not qv_candidates:
        fail(f"Merqury produced no QV file for dataset {dataset_name}")
    else:
        fail(f"Merqury produced ambiguous QV files for dataset {dataset_name}: {qv_candidates}")
    parsed_qv = parse_merqury_qv(qv_path)

    report_path: Path | None = None
    parsed_craq: dict[str, float] = {}
    if run_craq:
        reports = sorted(
            (dataset_root / "craq_output").rglob("*.Report"),
            key=lambda path: (0 if path.name == "out_final.Report" else 1, path.as_posix()),
        )
        if not reports:
            fail(f"CRAQ produced no report for dataset {dataset_name}")
        report_path = reports[0]
        parsed_craq = parse_craq_report(report_path)

    missing_qv = sorted(set(contig_names) - set(parsed_qv))
    missing_craq = sorted(set(contig_names) - set(parsed_craq)) if run_craq else []
    if missing_qv or missing_craq:
        fail(
            f"incomplete reads QC for {dataset_name}: "
            f"missing Merqury={missing_qv}, missing CRAQ={missing_craq}"
        )
    return parsed_qv, parsed_craq, qv_path, report_path


def link_or_copy_file(source: str, target: str) -> str:
    try:
        os.link(source, target)
        return target
    except OSError:
        return shutil.copy2(source, target)


def reuse_dataset_qc_cache(
    source_root: Path,
    target_root: Path,
    fingerprint: str,
    dataset_name: str,
    contig_names: list[str],
    run_craq: bool,
) -> tuple[dict[str, float], dict[str, float]] | None:
    cache_path = workspace_join(source_root, "cache.json")
    if not cache_path.is_file():
        return None
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        if cache.get("schema_version") != 1 or cache.get("fingerprint") != fingerprint:
            return None
        expected_hashes = cache.get("output_hashes")
        if not isinstance(expected_hashes, dict) or not expected_hashes:
            return None
        source_resolved = source_root.resolve()
        for relpath, expected_hash in expected_hashes.items():
            if not isinstance(relpath, str) or not isinstance(expected_hash, str):
                return None
            path = (workspace_join(source_root, relpath)).resolve()
            path.relative_to(source_resolved)
            if not path.is_file() or sha256_file(path) != expected_hash:
                return None
        shutil.copytree(
            source_root,
            target_root,
            symlinks=True,
            copy_function=link_or_copy_file,
        )
        parsed_qv, parsed_craq, _qv_path, _report_path = dataset_qc_scores(
            target_root, dataset_name, contig_names, run_craq
        )
        return parsed_qv, parsed_craq
    except (OSError, RuntimeError, TypeError, ValueError, SystemExit):
        shutil.rmtree(target_root, ignore_errors=True)
        return None


def run_parallel_dataset_qc(
    datasets: list[dict[str, str]],
    workers: int,
    job: Callable[[dict[str, str]], tuple[dict[str, float], dict[str, float]]],
) -> dict[str, tuple[dict[str, float], dict[str, float]]]:
    results: dict[str, tuple[dict[str, float], dict[str, float]]] = {}
    pool = ThreadPoolExecutor(max_workers=workers)
    futures = {}
    try:
        futures = {pool.submit(job, dataset): dataset["dataset_name"] for dataset in datasets}
        for future in as_completed(futures):
            results[futures[future]] = future.result()
    except BaseException:
        for future in futures:
            future.cancel()
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    return results


def run_reads_qc(
    stage_grt: Path,
    server_dir: Path,
    datasets: list[dict[str, str]],
    sequences: dict[tuple[str, str], str],
    reads: list[Path],
    tools: dict[str, dict[str, str]],
    threads: int,
    memory_gb: int,
    kmer_size: int,
    run_craq: bool,
    input_sha256: dict[Path, str],
    skip_cache: set[str],
) -> tuple[dict[tuple[str, str], float], dict[tuple[str, str], float]]:
    qc_root = stage_grt / "qc"
    qc_root.mkdir(parents=True, exist_ok=True)
    meryl_db = qc_root / f"reads_{kmer_size}mer.meryl"
    qv_scores: dict[tuple[str, str], float] = {}
    craq_scores: dict[tuple[str, str], float] = {}
    reads_argument = " ".join(str(path) for path in reads)
    cache_fingerprint_by_name: dict[str, str] = {}
    results: dict[str, tuple[dict[str, float], dict[str, float]]] = {}
    pending_datasets: list[dict[str, str]] = []

    for dataset in datasets:
        dataset_name = dataset["dataset_name"]
        dataset_fasta = (workspace_join(server_dir, dataset["fasta_relpath"])).resolve()
        contig_names = [name for ds, name in sequences if ds == dataset_name]
        cache_payload = {
            "schema_version": 1,
            "dataset_name": dataset_name,
            "dataset_fasta_sha256": input_sha256[dataset_fasta],
            "reads": [
                {"path": str(path), "sha256": input_sha256[path]} for path in reads
            ],
            "kmer_size": kmer_size,
            "run_craq": run_craq,
            "tools": tools,
        }
        cache_fingerprint = sha256_bytes(
            canonical_json(cache_payload).encode("utf-8")
        )
        cache_fingerprint_by_name[dataset_name] = cache_fingerprint
        cached = None if dataset_name in skip_cache else reuse_dataset_qc_cache(
            workspace_join(server_dir, "grt/qc", dataset_name),
            qc_root / dataset_name,
            cache_fingerprint,
            dataset_name,
            contig_names,
            run_craq,
        )
        if cached is None:
            pending_datasets.append(dataset)
        else:
            results[dataset_name] = cached
            print(f"Reads QC {dataset_name}: CACHE_HIT", flush=True)

    if not pending_datasets:
        print(
            f"Reads QC: datasets={len(datasets)}, cached={len(datasets)}, "
            f"CRAQ={'enabled' if run_craq else 'disabled'}",
            flush=True,
        )
    else:
        workers, thread_allocations, thread_budget = reads_qc_thread_plan(
            threads, len(pending_datasets)
        )
        run_command(
            [
                tools["meryl"]["resolved"],
                f"k={kmer_size}",
                "count",
                f"memory={memory_gb}G",
                f"threads={thread_budget}",
                "output",
                str(meryl_db),
                *[str(path) for path in reads],
            ],
            qc_root,
            qc_root / "meryl_count",
        )
        if not meryl_db.exists():
            fail(f"Meryl completed without producing database: {meryl_db}")
        print(
            f"Reads QC: datasets={len(datasets)}, cached={len(results)}, "
            f"workers={workers}, thread_budget={thread_budget}, "
            f"threads_per_dataset={','.join(map(str, thread_allocations))}, "
            f"CRAQ={'enabled' if run_craq else 'disabled'}",
            flush=True,
        )

    dataset_threads_by_name = (
        {
            dataset["dataset_name"]: thread_allocations[index]
            for index, dataset in enumerate(pending_datasets)
        }
        if pending_datasets
        else {}
    )

    def run_dataset(
        dataset: dict[str, str],
    ) -> tuple[dict[str, float], dict[str, float]]:
        dataset_name = dataset["dataset_name"]
        dataset_threads = dataset_threads_by_name[dataset_name]
        thread_env = {
            "OMP_NUM_THREADS": str(dataset_threads),
            "OMP_THREAD_LIMIT": str(dataset_threads),
        }
        dataset_fasta = (workspace_join(server_dir, dataset["fasta_relpath"])).resolve()
        dataset_root = qc_root / dataset_name
        contig_names = [name for ds, name in sequences if ds == dataset_name]
        print(
            f"Reads QC {dataset_name}: START threads={dataset_threads}", flush=True
        )
        merqury_root = dataset_root / "merqury"
        merqury_root.mkdir(parents=True, exist_ok=True)
        os.symlink(os.path.relpath(meryl_db, merqury_root), merqury_root / "reads.meryl")
        os.symlink(dataset_fasta, merqury_root / "contigs.fasta")
        run_command(
            [tools["merqury"]["resolved"], "reads.meryl", "contigs.fasta", "merqury_out"],
            merqury_root,
            dataset_root / "merqury",
            thread_env,
        )
        (merqury_root / "reads.meryl").unlink()
        (merqury_root / "contigs.fasta").unlink()

        if run_craq:
            craq_root = dataset_root / "craq_output"
            craq_root.mkdir(parents=True, exist_ok=True)
            run_command(
                [
                    tools["craq"]["resolved"],
                    "-g",
                    str(dataset_fasta),
                    "-sms",
                    reads_argument,
                    "-t",
                    str(dataset_threads),
                    "-o",
                    str(craq_root / dataset_name),
                ],
                dataset_root,
                dataset_root / "craq",
                thread_env,
            )
            # CRAQ can leave input links in its per-dataset working directory.
            for target in (dataset_fasta, *reads):
                link = craq_root / dataset_name / target.name
                if link.is_symlink() and link.resolve() == target and link.suffix not in {".qv", ".Report"}:
                    link.unlink()
            if any(p.is_symlink() and not p.resolve().is_relative_to(stage_grt) for p in craq_root.rglob("*")):
                fail("unexpected external symlink in staged CRAQ outputs")

        parsed_qv, parsed_craq, qv_path, report_path = dataset_qc_scores(
            dataset_root, dataset_name, contig_names, run_craq
        )
        output_paths = [qv_path]
        if report_path is not None:
            output_paths.append(report_path)
        cache = {
            "schema_version": 1,
            "fingerprint": cache_fingerprint_by_name[dataset_name],
            "output_hashes": path_hashes(output_paths, dataset_root),
        }
        (dataset_root / "cache.json").write_text(
            json.dumps(cache, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="",
        )
        print(f"Reads QC {dataset_name}: SUCCESS", flush=True)
        return parsed_qv, parsed_craq

    if pending_datasets:
        results.update(
            run_parallel_dataset_qc(pending_datasets, workers, run_dataset)
        )
    for dataset in datasets:
        dataset_name = dataset["dataset_name"]
        parsed_qv, parsed_craq = results[dataset_name]
        contig_names = [name for ds, name in sequences if ds == dataset_name]
        for contig_name in contig_names:
            qv_scores[(dataset_name, contig_name)] = parsed_qv[contig_name]
            if run_craq:
                craq_scores[(dataset_name, contig_name)] = parsed_craq[contig_name]
    return qv_scores, craq_scores


def build_telomere_rules(server_dir: Path) -> list[dict[str, object]]:
    try:
        from annotation_library import verify_snapshot
    except ModuleNotFoundError:  # Imported through server.tools.
        from .annotation_library import verify_snapshot
    verify_snapshot(server_dir)
    rules_path = workspace_join(server_dir, "tel", "rules.tsv")
    rules: list[dict[str, object]] = []
    if rules_path.is_file():
        rows = read_tsv(rules_path)
        for row in rows:
            motif = row["motif"].upper()
            rules.append(
                {
                    "rule_id": row["rule_id"],
                    "motif": motif,
                    "chromosome_min_repeat": int(row["min_repeat"]),
                    "donor_min_repeat": int(row["min_repeat"]),
                    "source": ",".join(sorted({entry["source"] for entry in json.loads(row.get("provenance") or "[]")})) or "user",
                    "provenance": row.get("provenance") or "[]",
                }
            )
            if row["reverse_complement"].lower() == "true":
                rules.append(
                    {
                        "rule_id": f"{row['rule_id']}-rc",
                        "motif": reverse_complement(motif),
                        "chromosome_min_repeat": int(row["min_repeat"]),
                        "donor_min_repeat": int(row["min_repeat"]),
                        "source": ",".join(sorted({entry["source"] for entry in json.loads(row.get("provenance") or "[]")})) or "user_reverse_complement",
                        "provenance": row.get("provenance") or "[]",
                    }
                )
    else:
        for index, motif in enumerate(("TTTAGGG", "CCCTAAA", "TTAGGG", "CCCTAA"), start=1):
            rules.append(
                {
                    "rule_id": f"grt-default-{index}",
                    "motif": motif,
                    "chromosome_min_repeat": 5,
                    "donor_min_repeat": 20,
                    "source": "grt_default",
                }
            )
    unique: dict[tuple[str, int, int], dict[str, object]] = {}
    for rule in rules:
        key = (str(rule["motif"]), int(rule["chromosome_min_repeat"]), int(rule["donor_min_repeat"]))
        if key not in unique:
            unique[key] = rule
        else:
            prior = unique[key]
            entries = {json.dumps(entry, sort_keys=True): entry
                       for entry in json.loads(prior.get("provenance", "[]")) + json.loads(rule.get("provenance", "[]"))}
            prior["provenance"] = json.dumps(list(entries.values()), ensure_ascii=False, sort_keys=True)
            prior["source"] = ",".join(sorted(set(str(prior["source"]).split(",")) | set(str(rule["source"]).split(","))))
    return list(unique.values())



def has_telomere_signal(sequence: str, rules: list[dict[str, object]]) -> bool:
    for rule in rules:
        motif = str(rule["motif"])
        minimum = int(rule["donor_min_repeat"])
        pattern = re.compile(f"(?:{re.escape(motif)}){{{minimum},}}")
        if motif and minimum >= 0 and MIN_TELOMERE_BP > 0:
            required = max(minimum, (MIN_TELOMERE_BP + len(motif) - 1) // len(motif))
            required_bp = required * len(motif)
            if required_bp > len(sequence):
                continue
            # Negative long contigs need only a fast literal search. Bound the
            # allocation for custom rules; retain the regex for positive cases
            # because overlapping motifs can affect its non-overlapping matches.
            if required_bp <= 4096 and motif * required not in sequence:
                continue
        for match in pattern.finditer(sequence):
            if match.end() - match.start() >= MIN_TELOMERE_BP:
                return True
    return False


def quality_rank(
    key: tuple[str, str],
    sequence: str,
    qv_scores: dict[tuple[str, str], float],
    craq_scores: dict[tuple[str, str], float],
    source_rank: dict[tuple[str, str], tuple[str, str]],
    reads_qc_enabled: bool,
    n_fraction: float,
) -> tuple[object, ...]:
    stable = source_rank[key]
    if reads_qc_enabled:
        return (-qv_scores[key], -craq_scores.get(key, 0.0), n_fraction, -len(sequence), *stable)
    return (-len(sequence), n_fraction, *stable)


def _publish_groups(live, staged, root, protected):
    """Descend only to namespace boundaries; never list a producer-owned tree."""
    children = {p.name for base in (live, staged) if (base / root).is_dir()
                for p in (base / root).iterdir()}
    for name in sorted(children):
        child = root / name
        if child in protected:
            if (staged / child).exists():
                fail(f"staged LGZ outputs overlap reserved input: {child}")
        elif any(child in keep.parents for keep in protected):
            yield from _publish_groups(live, staged, child, protected)
        else:
            yield child


def _numbered_stage(stage_grt):
    converted = stage_grt.parent / "numbered_outputs"
    converted.mkdir()
    for path in sorted(stage_grt.rglob("*")):
        relative = "grt/" + path.relative_to(stage_grt).as_posix()
        target = converted / canonical_relative(relative)
        if path.is_dir() and not path.is_symlink():
            target.mkdir(parents=True, exist_ok=True)
        elif path.is_file() or path.is_symlink():
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(path, target)
        else:
            fail(f"unsupported staged LGZ artifact: {path}")
    return converted


def commit_prepared_outputs(stage_grt: Path, stage_metadata: Path, server_dir: Path) -> None:
    """Replace Step 20 and old downstream products; leave Step 19 in place."""
    numbered = WorkspaceLayout.detect(server_dir).version == 2
    converted = _numbered_stage(stage_grt) if numbered else stage_grt.parent
    root = Path("03_lgz" if numbered else "grt")
    upstream = "grt/evidence/q0_prepare"
    protected = {Path(canonical_relative(upstream) if numbered else upstream)}
    if numbered:
        protected.add(Path(canonical_relative("tel")).parent)
    groups = list(_publish_groups(server_dir, converted, root, protected))
    if numbered:
        groups.extend((".runtime/checkpoints/lgz", ".runtime/cache/lgz", ".runtime/history/lgz_failed"))
    backup = stage_grt.parent / "previous"
    backup.mkdir()
    metadata = workspace_join(server_dir, "metadata")
    metadata.mkdir(parents=True, exist_ok=True)
    staged_names = {path.name for path in stage_metadata.iterdir() if path.is_file()}
    old_names = {path.name for path in metadata.glob("grt_*") if path.is_file()} | staged_names
    old_names.discard('grt_q0_evidence.json')  # Never replace unrelated artifacts from previous runs.
    moved, installed, saved_metadata, installed_metadata = [], [], [], []
    try:
        for relative in groups:
            current, saved, incoming = server_dir / relative, backup / relative, converted / relative
            if current.exists():
                saved.parent.mkdir(parents=True, exist_ok=True)
                os.replace(current, saved)
                moved.append(relative)
            if incoming.exists():
                current.parent.mkdir(parents=True, exist_ok=True)
                os.replace(incoming, current)
                installed.append(relative)
        for name in sorted(old_names):
            current = metadata / name
            if current.exists():
                saved = backup / "metadata" / name
                saved.parent.mkdir(parents=True, exist_ok=True)
                os.replace(current, saved)
                saved_metadata.append(name)
        for name in sorted(staged_names):
            os.replace(stage_metadata / name, metadata / name)
            installed_metadata.append(name)
    except BaseException:
        for name in installed_metadata:
            (metadata / name).unlink(missing_ok=True)
        for name in saved_metadata:
            os.replace(backup / "metadata" / name, metadata / name)
        for relative in reversed(installed):
            path = server_dir / relative
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        for relative in reversed(moved):
            os.replace(backup / relative, server_dir / relative)
        raise


def published_recipe_matches(previous, requested, mapper_commands, reordered_catalog):
    """Match the request against the producer that froze it, not today's selector."""
    # Compare everything except implementation identity. Resource options from
    # the command line still belong to the prepare recipe; runtime grants don't.
    implementation = {"q0_publication_identity", "builder_version"}
    previous = {k: v for k, v in previous.items() if k not in implementation}
    current = {k: v for k, v in requested.items() if k not in implementation}
    # Pre-assignment-policy producers did not bind command.sh or the repair
    # matrix. Never grant these new authorities retroactively to their freeze.
    if "assignment_policy" not in previous:
        current.pop("assignment_policy")
        current.pop("repair_matrix_manifest_sha256")
        current["inputs"] = [item for item in current["inputs"] if item["path"] not in mapper_commands]
    if previous == current or not reordered_catalog:
        return previous == current
    path, digest = reordered_catalog
    current["inputs"] = [dict(item, sha256=digest) if item["path"] == path else item for item in current["inputs"]]
    return previous == current


def prepare(args: argparse.Namespace) -> None:
    with scheduling(execution_threads(args.threads)) as workers:
        _prepare(args, workers)


def _prepare(args: argparse.Namespace, workers) -> None:
    server_dir = args.server_dir.resolve()
    metadata_dir = workspace_join(server_dir, "metadata")
    if not server_dir.is_dir():
        fail(f"server directory does not exist: {server_dir}")

    # Preparing an already published historical workspace must not reinterpret
    # the old selection under the installed selector. Validate the immutable run.
    cert_path = getattr(args, 'q0_breakpoints', None)
    no_auto_breakpoints = bool(getattr(args, 'no_auto_q0_breakpoints', False))
    explicit_hifi = list(getattr(args, 'hifi', None) or ())
    explicit_minimap2 = getattr(args, 'minimap2', None)
    layout = WorkspaceLayout.detect(server_dir)
    stage_rows = published_stage_rows(layout)
    published = stage_rows is not None
    skip_cache = set()
    if published:
        stamp = validate_prepared_q0(server_dir, workers=workers)
        selection = json.loads(layout.path(SELECTION_MANIFEST).read_bytes())["construction"]
        existing = selection.get("certificate")
        # validate_prepared_q0 reviewed the stored document against the frozen
        # evidence. Exact JSON value identity transfers that check to the request
        # (object order is immaterial, but JSON true is not the number 1).
        if cert_path is not None:
            supplied = json.loads(cert_path.read_bytes())
            if (not isinstance(supplied, dict) or stamp["schema"] == LEGACY_FREEZE
                    or canonical_json(supplied) != canonical_json(existing)):
                fail("changing a frozen Q0 certificate requires a new workspace")
        checkpoint = bound_donor_checkpoint(layout, stage_rows, stamp)
        previous = checkpoint["fingerprint_payload"]
        locked = stamp["schema"] in {LEGACY_FREEZE, HYBRID_FREEZE} or existing is not None
        allow_qc_repair = (not locked and previous["reads_qc_enabled"] is True
                           and stamp["publication_identity"] == previous["q0_publication_identity"] == publication_identity())
        legacy_delivery = stamp["schema"] == LEGACY_FREEZE and any(
            r["stage"] == "finalize" and r["status"] == "success" for r in stage_rows)
        links, stale_qc = verified_donor_outputs(layout, checkpoint, stamp, allow_qc_repair=allow_qc_repair,
                                                legacy_delivery=legacy_delivery)
        if locked:
            print('Preserved validated frozen Q0; no selector replay')
            return
        # A changed recipe may rebuild, but must not copy old links or a
        # damaged per-dataset cache into the replacement publication.
        for ds in stamp["source_fastas"]:
            ds_root = layout.path(f"grt/qc/{ds}")
            if any(p.is_relative_to(ds_root) or ds_root.is_relative_to(p) for p in links | stale_qc):
                skip_cache.add(ds)
    package_rows = read_tsv(
        metadata_dir / "package.tsv",
        [
            "workflow",
            "schema_version",
            "package_mode",
            "sequence_layout",
            "preassigned_chr",
            "self_alignment_scope",
            "cross_alignment_scope",
            "chr_assignment_min_coverage_percent",
            "grt_precompute_enabled",
            "recipe_locked",
            "final_path_schema_version",
            "reads_qc_enabled",
        ],
    )
    if len(package_rows) != 1:
        fail("package.tsv must contain exactly one row")
    package = package_rows[0]
    if (
        package["workflow"] != WORKFLOW
        or package["schema_version"] != PACKAGE_SCHEMA_VERSION
        or package["final_path_schema_version"] != FINAL_PATH_SCHEMA_VERSION
    ):
        fail(
            f"unsupported package workflow/schema: "
            f"{package['workflow']} schema={package['schema_version']} "
            f"final_path={package['final_path_schema_version']}"
        )
    if package["grt_precompute_enabled"] != "true" or package["recipe_locked"] != "true":
        fail("package must enable locked LGZ precompute")

    datasets = read_tsv(
        metadata_dir / "datasets.tsv",
        [
            "dataset_name",
            "assembler",
            "assembler_version",
            "fasta_relpath",
            "fai_relpath",
            "self_alignment_available",
        ],
    )
    if not datasets:
        fail("at least one initial dataset is required")
    reference_rows = read_tsv(
        metadata_dir / "reference.tsv",
        ["reference_name", "species_name", "assembly_label", "fasta_relpath", "fai_relpath"],
    )
    if len(reference_rows) != 1:
        fail("reference.tsv must contain exactly one row")
    reference = reference_rows[0]
    options = read_key_values(metadata_dir / "prepare_options.tsv")
    pins = locality_pins(options)
    assignments = read_tsv(
        metadata_dir / "chr_assignments.tsv",
        CHR_ASSIGNMENT_FIELDS,
    )
    member_orders = read_tsv(
        metadata_dir / "track_member_orders.tsv",
        ["target_track", "target_chr", "member_dataset", "member_ctg", "member_order"],
    )
    source_locators = read_tsv(
        metadata_dir / "source_seq_locator.tsv",
        ["dataset_name", "seq_name", "fasta_relpath"],
    )

    # Catalog presentation order may change after publication. Only treat the
    # reordered table as identical if its original serialized digest matches.
    reordered_catalog = None
    if published:
        recipe = read_tsv(metadata_dir / "grt_recipe.tsv")[0]
        order = [recipe["primary_dataset"], *json.loads(recipe["support_datasets_json"])]
        by_name = {row["dataset_name"]: row for row in datasets}
        if len(datasets) != len(order) or set(by_name) != set(order):
            fail("changing the frozen Q0 dataset set requires a new workspace")
        if list(by_name) != order:
            datasets = [by_name[name] for name in order]
            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=list(datasets[0]), delimiter="\t", lineterminator="\n")
            writer.writeheader()
            writer.writerows(datasets)
            reordered_catalog = ((metadata_dir / "datasets.tsv").relative_to(server_dir).as_posix(),
                                 sha256_bytes(buf.getvalue().encode("utf-8")))
    dataset_order = [row["dataset_name"] for row in datasets]
    primary_dataset = dataset_order[0]
    support_datasets = dataset_order[1:]
    sequences: dict[tuple[str, str], str] = {}
    source_rank: dict[tuple[str, str], tuple[str, str]] = {}
    for dataset_index, dataset in enumerate(datasets):
        fasta_path = workspace_join(server_dir, dataset["fasta_relpath"])
        for contig_index, (contig_name, sequence) in enumerate(read_fasta(fasta_path)):
            key = (dataset["dataset_name"], contig_name)
            if key in sequences:
                fail(f"duplicate source identity: {key[0]}:{key[1]}")
            sequences[key] = sequence
            source_rank[key] = key

    locator_keys: set[tuple[str, str]] = set()
    locator_relpaths: dict[str, list[tuple[str, str]]] = {}
    for row in source_locators:
        key = (row["dataset_name"], row["seq_name"])
        if key in locator_keys or key not in sequences:
            fail(f"duplicate or unknown source locator: {key[0]}:{key[1]}")
        locator_keys.add(key)
        locator_relpaths.setdefault(row["fasta_relpath"], []).append(key)
    if locator_keys != set(sequences):
        missing = sorted(set(sequences) - locator_keys)
        fail(f"source locators do not cover every initial source: {missing}")

    if strict_verify():
        for relpath, keys_for_file in locator_relpaths.items():
            records = dict(read_fasta(workspace_join(server_dir, relpath)))
            for key in keys_for_file:
                if records.get(key[1]) != sequences[key]:
                    fail(f"source locator sequence differs from dataset FASTA: {key[0]}:{key[1]}")
            del records
    else:
        for relpath in locator_relpaths:
            loc_path = workspace_join(server_dir, relpath)
            try:
                st = loc_path.stat()
            except OSError:
                fail(f"FASTA is missing: {loc_path}")
            if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
                fail(f"source locator FASTA is missing or empty: {loc_path}")

    reference_fasta = workspace_join(server_dir, reference["fasta_relpath"])
    chromosome_order, reference_lengths = read_reference_lengths(server_dir, reference, reference_fasta)
    reads = [path.resolve() for path in args.reads]
    for path in reads:
        if not path.is_file() or not os.access(path, os.R_OK):
            fail(f"reads file is unavailable: {path}")
    reads_qc_enabled = bool(reads)
    reads_qc_full = args.reads_qc == "full"
    if reads_qc_full and not reads_qc_enabled:
        fail("--reads-qc full requires at least one --reads input")
    if package["reads_qc_enabled"] != str(reads_qc_enabled).lower():
        fail(
            "package.tsv reads_qc_enabled disagrees with generated LGZ prepare command: "
            f"package={package['reads_qc_enabled']}, command={str(reads_qc_enabled).lower()}"
        )
    tools: dict[str, dict[str, str]] = {}
    if reads_qc_enabled:
        tools = {
            "meryl": executable_identity(args.meryl),
            "merqury": executable_identity(args.merqury),
        }
        if reads_qc_full:
            tools["craq"] = executable_identity(args.craq)

    paf_paths: dict[str, Path] = {}
    alignment_versions: dict[str, str] = {}
    for dataset in datasets:
        dataset_name = dataset["dataset_name"]
        paf_path = workspace_join(server_dir, "runs", f"{dataset_name}_vs_ref", "result.paf")
        version_path = paf_path.parent / "tool_version.txt"
        if not paf_path.is_file():
            fail(f"global ds-vs-ref PAF is missing: {paf_path}")
        if not version_path.is_file() or not version_path.read_text(encoding="utf-8").strip():
            fail(f"global ds-vs-ref tool version is missing: {version_path}")
        paf_paths[dataset_name] = paf_path
        alignment_versions[dataset_name] = version_path.read_text(encoding="utf-8").strip().splitlines()[0]


    input_files = [
        metadata_dir / "package.tsv",
        metadata_dir / "datasets.tsv",
        metadata_dir / "reference.tsv",
        metadata_dir / "prepare_options.tsv",
        metadata_dir / "chr_assignments.tsv",
        metadata_dir / "track_member_orders.tsv",
        metadata_dir / "source_seq_locator.tsv",
        reference_fasta,
        *[workspace_join(server_dir, row["fasta_relpath"]) for row in datasets],
        *[workspace_join(server_dir, relpath) for relpath in locator_relpaths],
        *paf_paths.values(),
        *[p.parent/"command.sh" for p in paf_paths.values() if (p.parent/"command.sh").is_file()],
        # Locality-pinned recipes also bind the production wrapper receipt.
        *([p.parent/"result.alignment.json" for p in paf_paths.values() if (p.parent/"result.alignment.json").is_file()]
          if pins.get("donor_policy") == "donor_locus_policy_v2" or pins.get("donor_scope_policy") == "safe_donor_pool_v2"
          else []),
        *[path.parent / "tool_version.txt" for path in paf_paths.values()],
        *reads,
    ]
    if (server_dir / 'assembly_report.txt').is_file():
        input_files.append(server_dir / 'assembly_report.txt')
    if (workspace_join(server_dir, "tel", "rules.tsv")).is_file():
        input_files.append(workspace_join(server_dir, "tel", "rules.tsv"))
    del locator_relpaths
    input_identity = []
    input_stamps = {}
    hash_workers = min(max(1, execution_threads(args.threads)), 8)
    input_sha256 = _hash_unique_paths(input_files, max_workers=hash_workers)
    for path in input_files:
        resolved_path = path.resolve()
        label = path.relative_to(server_dir).as_posix() if path.is_relative_to(server_dir) else str(path)
        digest = input_sha256[resolved_path]
        input_identity.append({"path": label, "sha256": digest})
        st = path.stat()
        input_stamps[label] = [st.st_size, st.st_mtime_ns]
    dataset_fasta_hashes = {
        row["dataset_name"]: input_sha256[workspace_join(server_dir, row["fasta_relpath"]).resolve()]
        for row in datasets
    }
    dataset_hashes = dict(dataset_fasta_hashes)
    dataset_paf_hashes = {ds: input_sha256[p.resolve()] for ds, p in paf_paths.items()}
    hybrid_enabled = bool(getattr(args, "hybrid_span_replacement", False)) or (
        options.get("q0_hybrid_span_replacement", "").strip().lower() == "true"
    )
    certificate = None
    assay_diagnostics = None
    seam_assays: dict[str, dict[str, object]] = {}
    assay_reads_present = False
    if cert_path is not None:
        certificate = json.loads(cert_path.read_text())
    elif not no_auto_breakpoints and not published:
        hifi_reads: list[Path] = []
        try:
            hifi_reads = discover_hifi_reads(server_dir, explicit_hifi)
        except Q0EvidenceError as exc:
            print(f"LGZ prepare phase: auto HiFi chimera assay skipped: {exc}", flush=True)
        ont_reads = discover_ont_reads(server_dir)
        if hifi_reads or (hybrid_enabled and ont_reads):
            assay_reads_present = True
            planned_seams: dict[str, tuple[str, ...]] = {}
            if hybrid_enabled:
                try:
                    ds_lens = defaultdict(dict)
                    for (ds_k, ctg_k), seq_k in sequences.items():
                        ds_lens[ds_k][ctg_k] = len(seq_k)
                    stage12_plan = analyze_workspace_pafs(
                        server_dir,
                        datasets=datasets,
                        reference_lengths=reference_lengths,
                        paf_paths=paf_paths,
                        dataset_lengths=ds_lens,
                        fasta_hashes=dataset_fasta_hashes,
                    )
                    plan_reviews = [
                        {
                            "dataset": a.candidate.dataset,
                            "contig": a.candidate.contig,
                            "status": "protected",
                            "junctions": [
                                {
                                    "kind": a.candidate.kind,
                                    "left": {"edge": int(a.candidate.left_edge)},
                                    "right": {"edge": int(a.candidate.right_edge)},
                                }
                            ],
                        }
                        for a in stage12_plan["assessments"]
                        if a.candidate.is_internal_collapse
                    ]
                    valid_plan = {k for k, v in sequences.items() if v and v.strip("N")}
                    build_backbone(
                        server_dir,
                        reference_lengths,
                        paf_paths,
                        sequences,
                        valid_plan,
                        cuts={},
                        reviews=plan_reviews,
                        hybrid=dict(reads_present=True, fasta_hashes=dataset_fasta_hashes, seams={}),
                        seam_panel=planned_seams,
                    )
                except (Q0EvidenceError, OSError, ValueError) as exc:
                    print(f"LGZ prepare phase: hybrid seam pre-enumeration skipped: {exc}", flush=True)
                    planned_seams.clear()
            auto_work_dir = Path(tempfile.mkdtemp(prefix=".lgz_chimera_assay.", dir=server_dir.parent))
            try:
                generated_cert, assay_report = generate_q0_breakpoints_certificate(
                    server_dir,
                    hifi_reads,
                    datasets=datasets,
                    reference_fasta=reference_fasta,
                    reference_lengths=reference_lengths,
                    reference_sha256=input_sha256[reference_fasta.resolve()],
                    fasta_paths={
                        row["dataset_name"]: workspace_join(server_dir, row["fasta_relpath"]) for row in datasets
                    },
                    fai_paths={
                        row["dataset_name"]: (
                            workspace_join(server_dir, row["fai_relpath"]) if row.get("fai_relpath") else None
                        )
                        for row in datasets
                    },
                    fasta_hashes=dataset_fasta_hashes,
                    paf_paths=paf_paths,
                    paf_hashes=dataset_paf_hashes,
                    sequences=sequences,
                    library_hashes=input_sha256,
                    preset="map-hifi",
                    threads=execution_threads(args.threads),
                    memory_gb=execution_qc_memory(args.memory_gb),
                    work_dir=auto_work_dir,
                    short_circuit_no_opposing=True,
                    minimap2_bin=explicit_minimap2,
                    ont_reads=ont_reads,
                    seam_panel=planned_seams if planned_seams else None,
                )
            except (Q0EvidenceError, OSError, ValueError) as exc:
                print(f"LGZ prepare phase: auto HiFi chimera assay skipped: {exc}", flush=True)
            else:
                seam_assays = dict(assay_report.get("seam_assays") or {})
                assay_diagnostics = assay_report.get("assay_diagnostics")
                if generated_cert is not None and generated_cert["junctions"]:
                    certificate = generated_cert
                    print(
                        f"LGZ prepare phase: auto HiFi chimera assay: "
                        f"proposed={assay_report['proposed_count']} "
                        f"admitted_contigs={len(assay_report['admitted_contigs'])}",
                        flush=True,
                    )
            finally:
                shutil.rmtree(auto_work_dir, ignore_errors=True)
    excluded_refs = secondary_refs(server_dir, reference_lengths)
    primary_reference_lengths = {
        t: n for t, n in reference_lengths.items() if t not in excluded_refs
    }
    cuts, reviews = review(
        certificate,
        input_sha256[reference_fasta.resolve()],
        dataset_fasta_hashes,
        dataset_paf_hashes,
        {k: len(v) for k, v in sequences.items()},
        primary_reference_lengths,
    )
    assignment_policy = AssignmentPolicy(snapshot(assignments, {k: len(v) for k,v in sequences.items()}, reference_lengths))
    fingerprint_payload = {
        "repair_matrix_manifest_sha256": sha256_file(metadata_dir / "grt_q0_evidence.json")
        if (metadata_dir / "grt_q0_evidence.json").is_file()
        else None,
        "assignment_policy": prepare_binding(assignment_policy, sorted(reference_lengths), pins),
        # Absent for every legacy/unpinned recipe, so their payload is byte-identical.
        **({"locality_policy": pins} if pins else {}),
        "breakpoint_certificate": certificate,
        "q0_strategy": "dataset_backbone",
        "workflow": WORKFLOW,
        "builder_version": 5,
        "q0_publication_identity": publication_identity(),
        "inputs": input_identity,
        "reads_qc_enabled": reads_qc_enabled,
        "reads_qc_mode": args.reads_qc,
        "tools": tools,
        "threads": args.threads,
        "memory_gb": args.memory_gb,
        "kmer_size": args.kmer_size,
        "min_qv": MIN_QV,
        "min_qc_length": MIN_QC_LENGTH,
        "min_donor_length": MIN_DONOR_LENGTH,
        "q_gap_length": Q_GAP_LENGTH,
    }
    fingerprint = sha256_bytes(canonical_json(fingerprint_payload).encode("utf-8"))
    if published and not stale_qc:
        commands = {p.with_name("command.sh").relative_to(server_dir).as_posix() for p in paf_paths.values()}
        if published_recipe_matches(previous, fingerprint_payload, commands, reordered_catalog):
            migrate_legacy_qc_symlinks(layout, checkpoint, stage_rows, links)
            print(f"LGZ prepare inputs are current: {layout.path(DONOR_CHECKPOINT)}")
            return

    stage_root = Path(tempfile.mkdtemp(prefix=".lgz_prepare.", dir=server_dir.parent))
    try:
        stage_grt = workspace_join(stage_root, "grt")
        stage_metadata = workspace_join(stage_root, "metadata")
        stage_metadata.mkdir(parents=True)
        # Step 19 owns its published manifest and evidence tree. Read them in place.
        stage_grt.mkdir(parents=True)
        qv_scores: dict[tuple[str, str], float] = {}
        craq_scores: dict[tuple[str, str], float] = {}
        if reads_qc_enabled:
            qv_scores, craq_scores = run_reads_qc(
                stage_grt,
                server_dir,
                datasets,
                sequences,
                reads,
                tools,
                execution_threads(args.threads),
                execution_qc_memory(args.memory_gb),
                args.kmer_size,
                reads_qc_full,
                input_sha256,
                skip_cache,
            )

        telomere_rules = build_telomere_rules(server_dir)
        qc_pass: dict[tuple[str, str], bool] = {}
        valid_sequence: dict[tuple[str, str], bool] = {}
        tel_signal: dict[tuple[str, str], bool] = {}
        def progress(message):
            print(f"LGZ prepare phase: {message}", flush=True)

        def metrics(key):
            sequence = sequences[key]
            valid, digest, spans = source_profile(key, sequence)
            return valid, digest, spans, sequence.count("N") / max(len(sequence), 1), valid and has_telomere_signal(sequence, telomere_rules)

        # These immutable ASCII payloads are inherited read-only. Exclude the
        # first page (object header/refcount) and boundary pages from the credit.
        page_slack = 2 * os.sysconf("SC_PAGE_SIZE") if sys.platform == "linux" else 0
        workers.immutable_bytes = sum(max(0, len(seq) - page_slack) for seq in sequences.values())
        # A source profile can materialize normalized, sliced and encoded bases.
        workers.scratch_bytes = 3 * max(map(len, sequences.values()), default=0)
        digests, informative, n_fraction = {}, {}, {}
        for values, key in zip(workers.ordered(list(sequences), metrics, progress, "source metrics"), sequences):
            valid_sequence[key], digests[key], informative[key], n_fraction[key], tel_signal[key] = values
            qc_pass[key] = not reads_qc_enabled or len(sequences[key]) >= MIN_QC_LENGTH or qv_scores[key] >= MIN_QV

        try:
            progress('selecting chromosome backbones from existing reference PAFs')
            eligible = {key for key in sequences if valid_sequence[key] and qc_pass[key]}
            hybrid_policy = (
                {
                    "version": "hybrid_span_replacement_v1",
                    "reads_present": bool(assay_reads_present),
                    "fasta_hashes": dict(dataset_fasta_hashes),
                    "seams": dict(seam_assays),
                }
                if hybrid_enabled
                else None
            )
            construction = build_backbone(
                server_dir,
                reference_lengths,
                paf_paths,
                sequences,
                eligible,
                informative,
                cuts=cuts,
                reviews=reviews,
                certificate=certificate,
                hybrid=hybrid_policy,
            )
            if hybrid_enabled and assay_diagnostics is not None:
                construction.decisions["assay_diagnostics"] = assay_diagnostics
            if construction.decisions.get("schema") == HYBRID_CONSTRUCTION:
                fingerprint_payload["hybrid_decision_sha256"] = sha256_bytes(
                    canonical_json(construction.decisions).encode("utf-8")
                )
                fingerprint = sha256_bytes(canonical_json(fingerprint_payload).encode("utf-8"))
        except Q0EvidenceError as exc:
            fail(f"q0 selection failed: {exc}")
        progress("writing Q0 and freezing ordinary and telomere donors")
        q_records = list(construction.records.items())
        q0_path = stage_grt / "q" / "q0.fa"
        q0_hash = write_fasta_and_sha256(q0_path, q_records)
        q0_sig = _stat_signature(q0_path)
        stage_precomputed: dict[Path, tuple[tuple[int, int, int, int, int] | None, str]] = {
            path: (_stat_signature(path), digest) for path, digest in input_sha256.items()
        }
        stage_precomputed[q0_path.resolve()] = (q0_sig, q0_hash)
        q_rows, evidence_rows = stage_selection(
            server_dir,
            stage_root,
            construction,
            datasets,
            assignments,
            precomputed_hashes=stage_precomputed,
        )
        occupied = source_occupancy(construction)
        available = unoccupied(informative, occupied, cuts, donor_exclusions(construction.decisions))
        q_used_keys = {(source.dataset, source.contig) for source, intervals in occupied.items() if intervals}
        assignment_engine = options.get("alignment_engine", "minimap2")

        role_rows: list[dict[str, object]] = []
        quality_rows: list[dict[str, object]] = []
        ordinary_keys: list[tuple[str, str]] = []
        telomere_keys: list[tuple[str, str]] = []
        for key in sorted(sequences, key=lambda value: source_rank[value]):
            sequence = sequences[key]
            if not valid_sequence[key]:
                q_rejection = "invalid_sequence"
            elif not qc_pass[key]:
                q_rejection = "failed_reads_qc"
            elif key not in q_used_keys:
                q_rejection = "not_selected_by_evidence_guided_q0"
            else:
                q_rejection = ""
            q_eligible = key in q_used_keys

            if not valid_sequence[key]:
                donor_rejection = "invalid_sequence"
            elif len(sequence) < MIN_DONOR_LENGTH:
                donor_rejection = "length_lt_1000"
            elif not qc_pass[key]:
                donor_rejection = "failed_reads_qc"
            else:
                donor_rejection = ""
            donor_eligible = not donor_rejection
            if donor_eligible:
                ordinary_keys.append(key)

            if not valid_sequence[key]:
                tel_rejection = "invalid_sequence"
            elif not qc_pass[key]:
                tel_rejection = "failed_reads_qc"
            elif not tel_signal[key]:
                tel_rejection = "no_reliable_telomere_repeat"
            else:
                tel_rejection = ""
            tel_eligible = not tel_rejection
            if tel_eligible:
                telomere_keys.append(key)
            role_rows.append(
                {
                    "dataset_name": key[0],
                    "contig_name": key[1],
                    "q_eligible": str(q_eligible).lower(),
                    "donor_eligible": str(donor_eligible).lower(),
                    "tel_donor_eligible": str(tel_eligible).lower(),
                    "q_rejection_reason": q_rejection,
                    "donor_rejection_reason": donor_rejection,
                    "tel_rejection_reason": tel_rejection,
                }
            )
            quality_rows.append(
                {
                    "dataset_name": key[0],
                    "contig_name": key[1],
                    "length_bp": len(sequence),
                    "n_fraction": f"{n_fraction[key]:.9f}",
                    "qv": "" if not reads_qc_enabled else f"{qv_scores[key]:.6f}",
                    "craq": "" if not reads_qc_full else f"{craq_scores[key]:.6f}",
                    "reads_qc_pass": "not_run" if not reads_qc_enabled else str(qc_pass[key]).lower(),
                }
            )

        ordinary_keys.sort(
            key=lambda key: quality_rank(
                key, sequences[key], qv_scores, craq_scores, source_rank, reads_qc_enabled, n_fraction[key]
            )
        )
        telomere_keys.sort(key=lambda key: source_rank[key])

        def build_donor_set(kind: str, keys: list[tuple[str, str]]) -> tuple[dict[str, object], list[dict[str, object]]]:
            identity = [
                {
                    "dataset": key[0],
                    "contig": key[1],
                    "start": 1,
                    "end": len(sequences[key]),
                    "orientation": "+",
                    "sequence_sha256": digests[key],
                }
                for key in keys
            ]
            prefix = "d0" if kind == "ordinary" else "dtel"
            donor_set_id = stable_id(prefix, {"kind": kind, "members": identity,
                "available_source_intervals": [[key[0], key[1], [[i.start, i.end] for i in available[key]]] for key in keys]})
            member_rows: list[dict[str, object]] = []
            fasta_records: list[tuple[str, str]] = []
            for entry, key in zip(identity, keys):
                member_id = stable_id("member", entry, 20)
                fasta_record = f"grt_{member_id}"
                member_rows.append(
                    {
                        "donor_set_id": donor_set_id,
                        "member_id": member_id,
                        "dataset_name": key[0],
                        "contig_name": key[1],
                        "source_start": 1,
                        "source_end": len(sequences[key]),
                        "orientation": "+",
                        "fasta_record_name": fasta_record,
                        "sequence_sha256": entry["sequence_sha256"],
                    }
                )
                fasta_records.append((fasta_record, sequences[key]))
            fasta_relpath = f"grt/donors/{donor_set_id}.fa"
            manifest_relpath = f"grt/donors/{donor_set_id}.manifest.tsv"
            fasta_path = workspace_join(stage_root, fasta_relpath)
            manifest_path = workspace_join(stage_root, manifest_relpath)
            fasta_sha256 = write_fasta_and_sha256(fasta_path, fasta_records)
            write_tsv(manifest_path, DONOR_MEMBER_FIELDS, member_rows)
            return (
                {
                    "donor_set_id": donor_set_id,
                    "donor_kind": kind,
                    "manifest_relpath": manifest_relpath,
                    "fasta_relpath": fasta_relpath,
                    "fasta_sha256": fasta_sha256,
                    "member_count": len(member_rows),
                },
                member_rows,
            )

        (stage_root / "grt" / "donors").mkdir(parents=True, exist_ok=True)
        if execution_threads(args.threads) >= 2:
            with ThreadPoolExecutor(max_workers=2) as donor_pool:
                ordinary_future = donor_pool.submit(build_donor_set, "ordinary", ordinary_keys)
                telomere_future = donor_pool.submit(build_donor_set, "telomere", telomere_keys)
                ordinary_set, ordinary_members = ordinary_future.result()
                telomere_set, telomere_members = telomere_future.result()
        else:
            ordinary_set, ordinary_members = build_donor_set("ordinary", ordinary_keys)
            telomere_set, telomere_members = build_donor_set("telomere", telomere_keys)
        donor_sets = [ordinary_set, telomere_set]
        donor_members = ordinary_members + telomere_members
        ordinary_fragments = donor_fragment_rows(
            str(ordinary_set["donor_set_id"]), ordinary_members, sequences
        )

        q0_selection_path = stage_metadata / "grt_q0_selection.json"
        q0_selection_hash = sha256_file(q0_selection_path)
        stage_precomputed[q0_selection_path.resolve()] = (_stat_signature(q0_selection_path), q0_selection_hash)
        for donor_set in donor_sets:
            donor_fasta_path = workspace_join(stage_root, str(donor_set["fasta_relpath"]))
            stage_precomputed[donor_fasta_path.resolve()] = (
                _stat_signature(donor_fasta_path),
                str(donor_set["fasta_sha256"]),
            )
        recipe_id = stable_id(
            "recipe",
            {
                "primary": primary_dataset,
                "support": support_datasets,
                "dataset_hashes": dataset_hashes,
                "reads_qc_enabled": reads_qc_enabled,
                "donor_set_id": ordinary_set["donor_set_id"],
                "tel_donor_set_id": telomere_set["donor_set_id"],
                "q0_sha256": q0_hash,
                "q0_selection_sha256": q0_selection_hash,
            },
        )

        metadata_outputs: list[Path] = []
        write_tsv(
            stage_metadata / "grt_recipe.tsv",
            [
                "recipe_id",
                "primary_dataset",
                "support_datasets_json",
                "reads_qc_enabled",
                "donor_set_id",
                "tel_donor_set_id",
                "q0_relpath",
                "final_q_relpath",
            ],
            [
                {
                    "recipe_id": recipe_id,
                    "primary_dataset": primary_dataset,
                    "support_datasets_json": canonical_json(support_datasets),
                    "reads_qc_enabled": str(reads_qc_enabled).lower(),
                    "donor_set_id": ordinary_set["donor_set_id"],
                    "tel_donor_set_id": telomere_set["donor_set_id"],
                    "q0_relpath": "grt/q/q0.fa",
                    "final_q_relpath": "grt/q/q3.fa",
                }
            ],
        )
        write_tsv(
            stage_metadata / "grt_contig_roles.tsv",
            [
                "dataset_name",
                "contig_name",
                "q_eligible",
                "donor_eligible",
                "tel_donor_eligible",
                "q_rejection_reason",
                "donor_rejection_reason",
                "tel_rejection_reason",
            ],
            role_rows,
        )
        write_tsv(stage_metadata / "grt_q_segments.tsv", Q_SEGMENT_FIELDS, q_rows)
        write_tsv(
            stage_metadata / "grt_donor_sets.tsv",
            [
                "donor_set_id",
                "donor_kind",
                "manifest_relpath",
                "fasta_relpath",
                "fasta_sha256",
                "member_count",
            ],
            donor_sets,
        )
        write_tsv(stage_metadata / "grt_donor_members.tsv", DONOR_MEMBER_FIELDS, donor_members)
        write_tsv(
            stage_metadata / "grt_donor_fragments.tsv",
            DONOR_FRAGMENT_FIELDS,
            ordinary_fragments,
        )
        write_tsv(stage_metadata / "grt_evidence_registry.tsv", EVIDENCE_FIELDS, evidence_rows)
        write_tsv(
            stage_metadata / "grt_contig_quality.tsv",
            ["dataset_name", "contig_name", "length_bp", "n_fraction", "qv", "craq", "reads_qc_pass"],
            quality_rows,
        )
        write_tsv(
            stage_metadata / "grt_telomere_rules.tsv",
            [
                "rule_id",
                "motif",
                "chromosome_min_repeat",
                "donor_min_repeat",
                "min_telomere_bp",
                "source",
                "provenance",
            ],
            [
                {
                    **rule,
                    "min_telomere_bp": MIN_TELOMERE_BP,
                    "provenance": rule.get("provenance", "[]"),
                }
                for rule in telomere_rules
            ],
        )
        tool_rows = [
            {
                "tool": "lgz_prepare_inputs",
                "version": "3",
                "executable": ".prepare_lib/tools/lgz_prepare_inputs.py",
            },
            {
                "tool": assignment_engine,
                "version": alignment_versions[primary_dataset],
                "executable": assignment_engine,
            },
        ]
        for name, identity in tools.items():
            tool_rows.append(
                {"tool": name, "version": identity["version"], "executable": identity["resolved"]}
            )
        write_tsv(
            stage_metadata / "grt_tool_versions.tsv",
            ["tool", "version", "executable"],
            tool_rows,
        )
        frozen_payload = freeze_manifest(
            stage_root,
            construction,
            sequences,
            datasets,
            donor_sets,
            donor_members,
            available,
            evidence_rows,
            digests,
            informative,
            precomputed_hashes=stage_precomputed,
        )
        try:
            validate_prepared_q0(
                stage_root,
                source_root=server_dir,
                expected=construction,
                workers=workers,
                log=progress,
                source_lengths={k: len(v) for k, v in sequences.items()},
            )
        except Q0EvidenceError as exc:
            fail(f"q0/donor freeze validation failed: {exc}")
        if publication_identity() != fingerprint_payload["q0_publication_identity"]:
            fail("q0 publication implementation changed during preparation")

        mutable_stage_metadata = {
            "grt_q_segments.tsv",
            "grt_evidence_registry.tsv",
            "grt_stage_status.tsv",
            "grt_tool_versions.tsv",
        }
        metadata_outputs.extend(
            path
            for path in stage_metadata.iterdir()
            if path.name not in mutable_stage_metadata
        )

        owned = sorted(stage_grt.rglob("*"))
        output_precomputed: dict[Path, str] = {
            q0_path.resolve(): q0_hash,
            q0_selection_path.resolve(): q0_selection_hash,
        }
        for rel, digest in frozen_payload.get("artifacts", {}).items():
            output_precomputed[workspace_join(stage_root, rel).resolve()] = str(digest)
        output_hashes = path_hashes(
            [*metadata_outputs, *(p for p in owned if p.is_file())],
            stage_root,
            precomputed_hashes=output_precomputed,
            max_workers=hash_workers,
        )
        required_directories = [p.relative_to(stage_root).as_posix() for p in owned if p.is_dir()]
        checkpoint = {
            "workflow": WORKFLOW,
            "stage": "donor_freeze",
            "status": "success",
            "input_fingerprint": fingerprint,
            "fingerprint_payload": fingerprint_payload,
            "input_stamps": input_stamps,
            "recipe_id": recipe_id,
            "donor_set_id": ordinary_set["donor_set_id"],
            "tel_donor_set_id": telomere_set["donor_set_id"],
            "q0_sha256": q0_hash,
            "output_hashes": output_hashes,
            "required_directories": required_directories,
        }
        stage_checkpoint = stage_grt / "checkpoints" / "donor_freeze.json"
        stage_checkpoint.parent.mkdir(parents=True, exist_ok=True)
        stage_checkpoint.write_text(
            json.dumps(checkpoint, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="",
        )
        write_tsv(
            stage_metadata / "grt_stage_status.tsv",
            LGZ_STAGE_STATUS_FIELDS,
            [
                {
                    "stage": "donor_freeze",
                    "q_input_version": "q0",
                    "q_input_sha256": q0_hash,
                    "q_output_version": "q0",
                    "q_output_sha256": q0_hash,
                    "donor_set_id": ordinary_set["donor_set_id"],
                    "status": "success",
                    "checkpoint_relpath": "grt/checkpoints/donor_freeze.json",
                    "checkpoint_sha256": sha256_file(stage_checkpoint),
                }
            ],
        )

        commit_prepared_outputs(stage_grt, stage_metadata, server_dir)
        print(
            f"Prepared LGZ q0/D0/Dtel: recipe={recipe_id}, "
            f"q_chromosomes={len(q_records)}, D0={len(ordinary_members)}, Dtel={len(telomere_members)}"
        )
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-dir", required=True, type=Path)
    parser.add_argument("--q0-breakpoints", type=Path, help="Reviewed hash-bound junction certificate JSON; fresh workspace only")
    parser.add_argument(
        "--no-auto-q0-breakpoints",
        action="store_true",
        help="Disable default automatic HiFi Q0 chimera assay on fresh workspaces",
    )
    parser.add_argument(
        "--hifi",
        nargs="+",
        action="extend",
        default=[],
        type=Path,
        help="HiFi read file(s) for automatic Q0 chimera assay on fresh workspaces (overrides .runtime/refinement/config.json)",
    )
    parser.add_argument(
        "--minimap2",
        default=None,
        help="Optional minimap2 executable path for automatic Q0 chimera assay",
    )
    parser.add_argument(
        "--hybrid-span-replacement",
        action="store_true",
        help="Enable bounded, evidence-gated Q0 hybrid span replacement and placement trims (schema v3/v4)",
    )
    parser.add_argument("--reads", action="append", default=[], type=Path)
    parser.add_argument(
        "--reads-qc",
        choices=("standard", "full"),
        default="standard",
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--meryl", default="meryl")
    parser.add_argument("--merqury", default="merqury.sh")
    parser.add_argument("--craq", default="craq")
    parser.add_argument("--threads", type=int, default=10)
    parser.add_argument("--memory-gb", type=int, default=80)
    parser.add_argument("--kmer-size", type=int, default=21)
    args = parser.parse_args()
    if args.threads < 1 or args.memory_gb < 1 or args.kmer_size < 1:
        fail("threads, memory-gb, and kmer-size must be positive integers")
    prepare(args)



# Compatibility constants; persisted values remain unchanged.
GRT_STAGE_STATUS_FIELDS = LGZ_STAGE_STATUS_FIELDS

if __name__ == "__main__":
    main()
