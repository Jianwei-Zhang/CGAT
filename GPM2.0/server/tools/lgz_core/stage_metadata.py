from __future__ import annotations

try:
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from ..workspace_layout import workspace_join


import os
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from pathlib import Path

from .common import *
from .stage_schema import *
from .stage_io import *
from .source_store import IndexedSourceCatalog

def stage_status_row(server_dir: Path, result: dict[str, object]) -> dict[str, object]:
    stage = str(result["stage"])
    checkpoint_relpath = f"grt/checkpoints/{stage}.json"
    checkpoint_path = workspace_join(server_dir, checkpoint_relpath)
    if not checkpoint_path.is_file():
        fail(f"stage checkpoint is missing: {checkpoint_path}")
    if os.environ.get("GPM_REPORT_RUN_ID"):
        from server_report import record_lgz_result
        record_lgz_result(server_dir, result)
    return {
        "stage": stage,
        "q_input_version": result["q_input_version"],
        "q_input_sha256": result["q_input_sha256"],
        "q_output_version": result["q_output_version"],
        "q_output_sha256": result["q_output_sha256"],
        "donor_set_id": result["donor_set_id"],
        "status": "success",
        "checkpoint_relpath": checkpoint_relpath,
        "checkpoint_sha256": sha256_file(checkpoint_path),
    }

def read_donor_fragments(
    server_dir: Path,
    donor_set: dict[str, str],
    donor_members: list[dict[str, str]],
    donor_records: dict[str, str],
) -> list[dict[str, str]]:
    path = workspace_join(server_dir, "metadata/grt_donor_fragments.tsv")
    rows = [
        row
        for row in read_tsv(path, DONOR_FRAGMENT_FIELDS)
        if row["donor_set_id"] == donor_set["donor_set_id"]
    ]
    members_by_id = {row["member_id"]: row for row in donor_members}
    actual_by_record: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for row in rows:
        member = members_by_id.get(row["member_id"])
        if member is None or row["fasta_record_name"] != member["fasta_record_name"]:
            fail("D0 fragment references an unknown or mismatched donor member")
        sequence = donor_records[row["fasta_record_name"]]
        start, end = int(row["fragment_start"]), int(row["fragment_end"])
        if not (1 <= start <= end <= len(sequence)):
            fail("D0 fragment has invalid member coordinates")
        if (
            int(row["fragment_length"]) != end-start+1
            or row["sequence_sha256"] != sha256_interval(sequence, start-1, end)
        ):
            fail("D0 fragment content or checksum is invalid")
        actual_by_record[row["fasta_record_name"]].append((start, end))
    for record_name, sequence in donor_records.items():
        expected: list[tuple[int, int]] = []
        cursor = 0
        for start0, end0 in iter_n_runs(sequence):
            if cursor < start0:
                expected.append((cursor + 1, start0))
            cursor = end0
        if cursor < len(sequence):
            expected.append((cursor + 1, len(sequence)))
        if sorted(actual_by_record.get(record_name, [])) != expected:
            fail(f"D0 fragment index does not exactly cover non-gap sequence: {record_name}")
    return rows

try:
    from runtime_verification import (
        FAST_STAT_MIN_BYTES,
        stat_stamp_matches,
        strict_verify,
        trust_upstream,
        verify_sealed_file,
    )
except ModuleNotFoundError:
    from ..runtime_verification import (
        FAST_STAT_MIN_BYTES,
        stat_stamp_matches,
        strict_verify,
        trust_upstream,
        verify_sealed_file,
    )


def _donor_checkpoint_stamps(server_dir: Path) -> tuple[dict, dict]:
    cp_path = workspace_join(server_dir, "grt/checkpoints/donor_freeze.json")
    if not cp_path.is_file():
        return {}, {}
    try:
        cp = json.loads(cp_path.read_bytes())
    except (OSError, ValueError):
        return {}, {}
    if not isinstance(cp, dict):
        return {}, {}
    return cp.get("input_stamps") or {}, cp.get("output_stamps") or {}


def verify_donor_freeze(
    server_dir: Path,
    recipe: dict[str, str],
    *, verify_fragments: bool = True,
) -> tuple[dict[str, str], list[dict[str, str]], dict[str, str]]:
    donor_sets = read_tsv(
        workspace_join(server_dir, "metadata/grt_donor_sets.tsv"),
        [
            "donor_set_id",
            "donor_kind",
            "manifest_relpath",
            "fasta_relpath",
            "fasta_sha256",
            "member_count",
        ],
    )
    ordinary = [
        row
        for row in donor_sets
        if row["donor_set_id"] == recipe["donor_set_id"] and row["donor_kind"] == "ordinary"
    ]
    if len(ordinary) != 1:
        fail("recipe ordinary donor_set_id does not resolve exactly once")
    donor_set = ordinary[0]
    donor_path = workspace_join(server_dir, donor_set["fasta_relpath"])
    _, output_stamps = _donor_checkpoint_stamps(server_dir)
    donor_stamp = output_stamps.get(donor_set["fasta_relpath"])
    if not donor_path.is_file():
        fail("frozen ordinary donor FASTA checksum mismatch")
    if not trust_upstream() and not verify_sealed_file(
        donor_path,
        donor_set["fasta_sha256"],
        stamp=donor_stamp,
        check_header=True,
        hasher=sha256_file,
    ):
        fail("frozen ordinary donor FASTA checksum mismatch")
    if trust_upstream() and donor_stamp is not None and not stat_stamp_matches(donor_path, donor_stamp):
        if sha256_file(donor_path) != donor_set["fasta_sha256"]:
            fail("frozen ordinary donor FASTA checksum mismatch")
    member_rows = [
        row
        for row in read_tsv(
            workspace_join(server_dir, "metadata/grt_donor_members.tsv"),
            [
                "donor_set_id",
                "member_id",
                "dataset_name",
                "contig_name",
                "source_start",
                "source_end",
                "orientation",
                "fasta_record_name",
                "sequence_sha256",
            ],
        )
        if row["donor_set_id"] == donor_set["donor_set_id"]
    ]
    if len(member_rows) != int(donor_set["member_count"]):
        fail("frozen ordinary donor member count mismatch")
    manifest_rows = read_tsv(workspace_join(server_dir, donor_set["manifest_relpath"]), list(member_rows[0]) if member_rows else [
        "donor_set_id",
        "member_id",
        "dataset_name",
        "contig_name",
        "source_start",
        "source_end",
        "orientation",
        "fasta_record_name",
        "sequence_sha256",
    ])
    if manifest_rows != member_rows:
        fail("frozen ordinary donor manifest differs from member registry")
    donor_size = donor_path.stat().st_size
    if verify_fragments and (strict_verify() or (not trust_upstream() and donor_size < FAST_STAT_MIN_BYTES)):
        files = [("D0", donor_path, None)] if donor_size else []
        with IndexedSourceCatalog(files) as frozen:
            read_donor_fragments(server_dir, donor_set, member_rows, {name: frozen[ds, name] for ds, name in frozen})
    return donor_set, member_rows, published_stage_row(server_dir, "donor_freeze", recipe["donor_set_id"])


def _verify_repair_sources(sources, rows, threads):
    todo, lock = iter(rows), Lock()
    def worker():
        while True:
            with lock:
                row = next(todo, None)
            if row is None:
                return
            key = row["source"]["dataset"], row["source"]["contig"]
            digest = sources.sha256(key) if isinstance(sources, IndexedSourceCatalog) else sha256_ascii(sources[key])
            if digest != row["sequence_sha256"]:
                fail(f"LGZ repair original source differs from frozen sequence: {key}")

    slots = min(threads, len(rows))
    if slots < 2:
        return worker()
    with ThreadPoolExecutor(max_workers=slots) as pool:
        for task in [pool.submit(worker) for _ in range(slots)]:
            task.result()


def published_repair_freeze(root, stage_row, recipe, q0_rows, sources, threads, *, telomere=False):
    """Bind the inputs this stage consumes; raw alignment trees belong to Q0 publication."""
    from .q0_publication import FREEZE, FREEZE_SCHEMAS, SELECTION, row_hash

    checkpoint = json.loads(workspace_join(root, stage_row["checkpoint_relpath"]).read_bytes())
    freeze_path = workspace_join(root, FREEZE)
    payload = freeze_path.read_bytes()
    outputs = checkpoint["output_hashes"]
    if (checkpoint["status"] != "success" or checkpoint["stage"] != "donor_freeze"
            or checkpoint["recipe_id"] != recipe["recipe_id"] or checkpoint["donor_set_id"] != recipe["donor_set_id"]
            or (telomere and checkpoint["tel_donor_set_id"] != recipe["tel_donor_set_id"])
            or outputs.get(FREEZE, outputs.get(freeze_path.relative_to(root).as_posix())) != sha256_bytes(payload)):
        fail("LGZ repair requires the published donor freeze for this recipe")
    frozen = json.loads(payload)
    if frozen["schema"] not in FREEZE_SCHEMAS or frozen["selection"] != SELECTION:
        fail("unsupported LGZ repair donor freeze")
    input_stamps = checkpoint.get("input_stamps") or {}
    output_stamps = checkpoint.get("output_stamps") or {}
    resolved_in_stamps = {
        workspace_join(root, rel).resolve(): stamp
        for rel, stamp in input_stamps.items()
        if isinstance(rel, str)
    }
    if trust_upstream():
        resolved_in_hashes = {
            workspace_join(root, r["path"]).resolve(): r["sha256"]
            for r in (checkpoint.get("fingerprint_payload") or {}).get("inputs", ())
            if isinstance(r, dict) and isinstance(r.get("path"), str) and isinstance(r.get("sha256"), str)
        }
        for rel in frozen["source_fastas"].values():
            p = workspace_join(root, rel)
            stamp = resolved_in_stamps.get(p.resolve())
            if stamp is not None and not stat_stamp_matches(p, stamp):
                expected_sha = resolved_in_hashes.get(p.resolve())
                if expected_sha is None or sha256_file(p) != expected_sha:
                    fail(f"LGZ repair frozen source changed: {rel}")
        for row in frozen["sources"]:
            key = row["source"]["dataset"], row["source"]["contig"]
            if key not in sources or len(sources[key]) != row["length"]:
                fail(f"LGZ repair original source differs from frozen sequence: {key}")
            if isinstance(sources, IndexedSourceCatalog):
                sources[key].record.check()
        return frozen
    # Immutable consumer inputs only. The per-version rows live in two mutable
    # registries: Q1/Q2 may already exist on resume, so bind only their Q0 rows.
    stage_inputs = ("metadata/grt_telomere_rules.tsv",) if telomere else ("metadata/grt_donor_fragments.tsv", "grt/q/q0.fa")
    for name in (SELECTION, "metadata/grt_recipe.tsv", "metadata/grt_donor_sets.tsv",
                 "metadata/grt_donor_members.tsv", *stage_inputs):
        target = workspace_join(root, name)
        if not verify_sealed_file(
            target,
            frozen["artifacts"][name],
            stamp=output_stamps.get(name),
            check_header=True,
            hasher=sha256_file,
        ):
            fail(f"LGZ repair frozen input changed: {name}")
    evidence = [r for r in read_tsv(workspace_join(root, "metadata/grt_evidence_registry.tsv"), EVIDENCE_FIELDS)
                if r["stage"] == "q0_construction"]
    if row_hash(q0_rows, Q_SEGMENT_FIELDS) != frozen["q0_rows_sha256"] or row_hash(evidence, EVIDENCE_FIELDS) != frozen["q0_evidence_sha256"]:
        fail("LGZ repair frozen Q0 segment or evidence rows changed")
    domains = {recipe["primary_dataset"], *json.loads(recipe["support_datasets_json"])}
    frozen_paths = {name: workspace_join(root, path) for name, path in frozen["source_fastas"].items()}
    current_paths = {r["dataset_name"]: workspace_join(root, r["fasta_relpath"])
                     for r in read_tsv(workspace_join(root, "metadata/datasets.tsv")) if r["dataset_name"] in domains}
    if (set(current_paths) != domains or current_paths != frozen_paths
            or {(r["source"]["dataset"], r["source"]["contig"]) for r in frozen["sources"]}
                != {key for key in sources if key[0] in domains}):
        fail("LGZ repair original source inventory differs from frozen recipe")
    if strict_verify():
        _verify_repair_sources(sources, frozen["sources"], threads)
    else:
        small_datasets = set()
        resolved_in_hashes = {
            workspace_join(root, r["path"]).resolve(): r["sha256"]
            for r in (checkpoint.get("fingerprint_payload") or {}).get("inputs", ())
            if isinstance(r, dict) and isinstance(r.get("path"), str) and isinstance(r.get("sha256"), str)
        }
        for ds, path in frozen_paths.items():
            stamp = resolved_in_stamps.get(path.resolve())
            if stamp is not None and not stat_stamp_matches(path, stamp):
                expected_sha = resolved_in_hashes.get(path.resolve())
                if expected_sha is None or sha256_file(path) != expected_sha:
                    fail(f"LGZ repair original source changed: {ds}")
            if not path.is_file() or path.stat().st_size < FAST_STAT_MIN_BYTES:
                small_datasets.add(ds)
        for row in frozen["sources"]:
            key = row["source"]["dataset"], row["source"]["contig"]
            if key not in sources or len(sources[key]) != row["length"]:
                fail(f"LGZ repair original source differs from frozen sequence: {key}")
            if isinstance(sources, IndexedSourceCatalog):
                sources[key].record.check()
        if small_datasets:
            small_rows = [r for r in frozen["sources"] if r["source"]["dataset"] in small_datasets]
            _verify_repair_sources(sources, small_rows, threads)
    return frozen


def published_stage_row(server_dir: Path, stage: str, donor_set_id: str) -> dict[str, str]:
    rows = [r for r in read_tsv(workspace_join(server_dir, "metadata/grt_stage_status.tsv"), STAGE_FIELDS)
            if r["stage"] == stage]
    if len(rows) != 1:
        fail(f"{stage} stage row is missing or duplicated")
    row = rows[0]
    checkpoint = workspace_join(server_dir, f"grt/checkpoints/{stage}.json")
    if (row["status"] != "success" or row["donor_set_id"] != donor_set_id
            or workspace_join(server_dir, row["checkpoint_relpath"]) != checkpoint
            or not checkpoint.is_file() or sha256_file(checkpoint) != row["checkpoint_sha256"]):
        fail(f"{stage} checkpoint identity is invalid")
    return row
