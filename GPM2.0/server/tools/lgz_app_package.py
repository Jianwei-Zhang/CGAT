#!/usr/bin/env python3
"""Build the minimal App delivery payload from a validated Server workdir.

The Server workdir is the audit/validation boundary.  This tool deliberately
projects only the files consumed by the App importer and chromosome views.
Raw LGZ FASTA, aligner evidence, cache, checkpoint, and Server tooling files
never cross that boundary; accepted alignments are reduced to compact display
evidence in the Final Path document.
"""

from __future__ import annotations

try:
    from workspace_layout import workspace_join, WorkspaceLayout, logical_relative
    from run_orchestration import sha256_file
except ModuleNotFoundError:
    from .workspace_layout import workspace_join, WorkspaceLayout, logical_relative
    from .run_orchestration import sha256_file


import argparse
import csv
import hashlib
import json
import os
import shutil
import socket
import stat
from pathlib import Path

from lgz_display_evidence import build_display_evidence


APP_WORKFLOW = "gpm_grt_app_precomputed_v2"
APP_SCHEMA_VERSION = "2"
Q0_APP_SCHEMA_VERSION = "3"
CURRENT_APP_SCHEMA_VERSION = "4"
SERVER_FINAL_PATH_SCHEMA_VERSION = "1"
FINAL_PATH_SCHEMA_VERSION = "3"
FASTA_SUFFIXES = {".fa", ".fasta"}

REQUIRED_METADATA = (
    "reference.tsv",
    "datasets.tsv",
    "source_seq_locator.tsv",
    "chr_assignments.tsv",
    "grt_recipe.tsv",
    "grt_used_contigs.tsv",
    "track_member_orders.tsv",
    "reference_chr_locator.tsv",
    "source_seq_n_regions.tsv",
)


def read_fai_lengths(path: Path) -> dict[str, int]:
    lengths: dict[str, int] = {}
    for line_number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        columns = raw.rstrip("\r").split("\t")
        if len(columns) < 2 or not columns[0]:
            raise ValueError(f"invalid FAI row {path}:{line_number}")
        length = int(columns[1])
        if length <= 0 or columns[0] in lengths:
            raise ValueError(f"invalid or duplicate FAI record {path}:{columns[0]}")
        lengths[columns[0]] = length
    if not lengths:
        raise ValueError(f"FAI contains no records: {path}")
    return lengths


def copy_to_projection(source: Path, target: Path) -> None:
    """Copy into fresh private staging; tables and indices may be rewritten there."""
    shutil.copy2(source, target)
    if target.suffix in {".tsv", ".json", ".fai"}:
        mode = stat.S_IMODE(target.stat().st_mode)
        if not mode & stat.S_IWUSR:
            target.chmod(mode | stat.S_IWUSR)


def copy_file(source_root: Path, staging_root: Path, relpath: str) -> None:
    source = workspace_join(source_root, relpath)
    if not source.is_file():
        raise FileNotFoundError(f"required App payload file is missing: {relpath}")
    target = workspace_join(staging_root, relpath)
    target.parent.mkdir(parents=True, exist_ok=True)
    copy_to_projection(source, target)


def copy_tree_filtered(source_root: Path, staging_root: Path, directory: str, include_fasta: bool) -> None:
    source_dir = workspace_join(source_root, directory)
    if not source_dir.is_dir():
        return
    for source in sorted(source_dir.rglob("*")):
        if not source.is_file():
            continue
        relpath = Path(directory) / source.relative_to(source_dir)
        if not include_fasta and source.suffix.lower() in FASTA_SUFFIXES:
            continue
        target = workspace_join(staging_root, relpath)
        target.parent.mkdir(parents=True, exist_ok=True)
        copy_to_projection(source, target)


def copy_annotation_tree(source_root: Path, staging_root: Path, directory: str) -> None:
    source_dir = workspace_join(source_root, directory)
    if not source_dir.is_dir():
        return
    for source in sorted(source_dir.rglob("*.tsv")):
        if not source.is_file():
            continue
        relpath = Path(directory) / source.relative_to(source_dir)
        target = workspace_join(staging_root, relpath)
        target.parent.mkdir(parents=True, exist_ok=True)
        copy_to_projection(source, target)



def project_locator_paths(staging_root: Path) -> None:
    """Never leak Server's physical numbering into portable App locators."""
    for name in ("reference.tsv", "datasets.tsv", "source_seq_locator.tsv", "reference_chr_locator.tsv", "grt_recipe.tsv"):
        path = staging_root / "metadata" / name
        fields, rows = None, []
        with path.open(newline="", encoding="utf-8") as stream:
            reader = csv.DictReader(stream, delimiter="\t")
            fields, rows = list(reader.fieldnames or []), list(reader)
        changed = False
        for row in rows:
            for key in fields:
                if key.endswith("_relpath") and row[key]:
                    value = logical_relative(row[key])
                    changed = changed or value != row[key]
                    row[key] = value
        if changed:
            with path.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.DictWriter(stream, fields, delimiter="\t", lineterminator="\n")
                writer.writeheader()
                writer.writerows(rows)

def project_package_table(source: Path, target: Path, package_mode: str) -> str:
    with source.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle, delimiter="\t"))
        if len(rows) != 1:
            raise ValueError("metadata/package.tsv must contain exactly one row")
        fieldnames = list(rows[0])
    source_schema = rows[0].get("schema_version")
    if rows[0].get("workflow") != "gpm_grt_precomputed_v2" or source_schema not in {APP_SCHEMA_VERSION, Q0_APP_SCHEMA_VERSION, CURRENT_APP_SCHEMA_VERSION, "6"}:
        raise ValueError("unsupported Server package schema for App projection")
    rows[0]["workflow"] = APP_WORKFLOW
    rows[0]["schema_version"] = source_schema
    rows[0]["package_mode"] = package_mode
    rows[0]["grt_precompute_enabled"] = "true"
    rows[0]["recipe_locked"] = "true"
    rows[0]["final_path_schema_version"] = FINAL_PATH_SCHEMA_VERSION
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        writer.writerow(rows[0])
    return source_schema


def project_recipe(source: Path, target: Path) -> None:
    with source.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        rows = list(reader)
        if len(rows) != 1:
            raise ValueError("metadata/grt_recipe.tsv must contain exactly one row")
        fieldnames = list(reader.fieldnames or [])
    # The App never reconstructs q0 or donor sets.  Keep the stable columns so
    # older catalog persistence code can consume the recipe row without making
    # those Server artifacts part of the delivery contract.
    for key in ("donor_set_id", "tel_donor_set_id", "q0_relpath"):
        rows[0][key] = ""
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        writer.writerow(rows[0])


def project_used_contigs(source: Path, target: Path) -> None:
    with source.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        rows = list(reader)
        fieldnames = list(reader.fieldnames or [])
    required = {
        "source_card_key",
        "dataset_name",
        "contig_name",
        "original_assignment",
        "target_chr",
        "placement_mode",
        "ref_alignment_status",
        "anchor_start",
        "orientation",
    }
    if not required.issubset(fieldnames):
        raise ValueError("metadata/grt_used_contigs.tsv is missing App source-card columns")
    trace_fields = {
        "ref_evidence_ids_json",
        "accepted_event_ids_json",
        "final_path_segment_ids_json",
        "pairwise_evidence_ids_json",
    }
    for row in rows:
        for key in trace_fields:
            if key in row:
                row[key] = "[]"
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def load_display_source_cards(source_root: Path) -> set[tuple[str, str, str]]:
    cards: set[tuple[str, str, str]] = set()
    table_specs = (
        (
            workspace_join(source_root, "metadata/chr_assignments.tsv"),
            ("dataset_name", "seq_name", "assigned_chr_name"),
        ),
        (
            workspace_join(source_root, "metadata/grt_used_contigs.tsv"),
            ("dataset_name", "contig_name", "target_chr"),
        ),
    )
    for path, columns in table_specs:
        with path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            fieldnames = set(reader.fieldnames or [])
            if not set(columns).issubset(fieldnames):
                raise ValueError(f"{path.relative_to(source_root)} is missing App display-card columns")
            for row_number, row in enumerate(reader, 2):
                values = tuple(str(row.get(column, "")).strip() for column in columns)
                if not all(values):
                    raise ValueError(
                        f"{path.relative_to(source_root)}:{row_number} has an empty App display-card identity"
                    )
                cards.add(values)
    return cards


def validate_display_final_path(
    payload: dict,
    source_lengths: dict[tuple[str, str], int],
    display_source_cards: set[tuple[str, str, str]],
) -> dict[str, int]:
    if payload.get("workflow") != "gpm_grt_precomputed_v2" or str(payload.get("schema_version")) != SERVER_FINAL_PATH_SCHEMA_VERSION:
        raise ValueError("metadata/grt_final_path.json has an unsupported Server workflow/schema")
    chromosomes = payload.get("chromosomes")
    if not isinstance(chromosomes, list) or not chromosomes:
        raise ValueError("metadata/grt_final_path.json chromosomes must be non-empty")

    q4_lengths: dict[str, int] = {}
    segment_ids: set[str] = set()
    for chromosome in chromosomes:
        if not isinstance(chromosome, dict):
            raise ValueError("Final Path chromosome must be an object")
        chr_name = str(chromosome.get("chr", "")).strip()
        if not chr_name or chr_name in q4_lengths:
            raise ValueError(f"invalid or duplicate Final Path chromosome: {chr_name or '<empty>'}")
        segments = chromosome.get("segments")
        if not isinstance(segments, list) or not segments:
            raise ValueError(f"Final Path chromosome {chr_name} must contain segments")
        total_length = 0
        for index, segment in enumerate(segments, 1):
            if not isinstance(segment, dict):
                raise ValueError(f"Final Path {chr_name} segment {index} must be an object")
            segment_id = str(segment.get("segment_id", "")).strip()
            if not segment_id or segment_id in segment_ids:
                raise ValueError(f"invalid or duplicate Final Path segment_id: {segment_id or '<empty>'}")
            segment_ids.add(segment_id)
            length = segment.get("length")
            if not isinstance(length, int) or isinstance(length, bool) or length <= 0:
                raise ValueError(f"Final Path segment {segment_id} has an invalid length")
            total_length += length
            if segment.get("kind") == "gap":
                continue
            orientation = segment.get("orientation")
            source = segment.get("source")
            if orientation not in {"+", "-"} or not isinstance(source, dict):
                raise ValueError(f"Final Path segment {segment_id} has an invalid source/orientation")
            dataset_name = str(source.get("dataset", "")).strip()
            contig_name = str(source.get("contig", "")).strip()
            start = source.get("start")
            end = source.get("end")
            if source.get("orientation") != orientation:
                raise ValueError(f"Final Path segment {segment_id} source orientation does not match")
            source_length = source_lengths.get((dataset_name, contig_name))
            if (
                not dataset_name
                or not contig_name
                or not isinstance(start, int)
                or isinstance(start, bool)
                or not isinstance(end, int)
                or isinstance(end, bool)
                or start <= 0
                or end < start
                or source_length is None
                or end > source_length
                or end - start + 1 != length
            ):
                raise ValueError(f"Final Path segment {segment_id} has an invalid App source interval")
            if (dataset_name, contig_name, chr_name) not in display_source_cards:
                raise ValueError(
                    f"Final Path segment {segment_id} has no App display source card for {dataset_name}:{contig_name}:{chr_name}"
                )
        q4_length = chromosome.get("q4_length")
        if not isinstance(q4_length, int) or isinstance(q4_length, bool) or q4_length != total_length:
            raise ValueError(f"Final Path chromosome {chr_name} q4_length does not match its segments")
        q4_lengths[chr_name] = q4_length
    return q4_lengths


def project_final_path(
    source_root: Path,
    source: Path,
    target: Path,
    source_lengths: dict[tuple[str, str], int],
    display_source_cards: set[tuple[str, str, str]],
) -> tuple[dict, dict[str, int]]:
    payload = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("metadata/grt_final_path.json has an invalid shape")
    q4_lengths = validate_display_final_path(payload, source_lengths, display_source_cards)
    display_evidence_by_chr = build_display_evidence(
        source_root,
        payload,
        source_lengths,
        display_source_cards,
    )
    payload["q4_relpath"] = logical_relative(payload["q4_relpath"])
    payload["workflow"] = APP_WORKFLOW
    payload["schema_version"] = FINAL_PATH_SCHEMA_VERSION
    # Reference assignments and Q0 work records are different namespaces. The
    # compact importer no longer has the full frozen selection, so carry just
    # the origin of non-reference records inside its hash-bound Final Path.
    origins = {}
    if any(name.startswith(("q0-primary-", "q0-piece-")) for name in q4_lengths):
        selection = workspace_join(source_root, "metadata/grt_q0_selection.json")
        if selection.is_file():
            decisions = json.loads(selection.read_text())["construction"]
            for row in decisions.get("primary_fallback", {}).get("records", ()):
                origins[row["record"]] = {"primary_contig": row["source"]["contig"]}
            for name, search in decisions["searches"].items():
                diag = search.get("diagnostics", {})  # Dataset backbones use explicit selection diagnostics.
                if "piece_index" in diag:
                    origins[name] = {k: diag[k] for k in ("reference_group", "piece_index", "path_id")}
    for chromosome in payload["chromosomes"]:
        if chromosome["chr"] in origins:
            chromosome["q0_origin"] = origins[chromosome["chr"]]
        chromosome["display_evidence"] = display_evidence_by_chr.get(
            str(chromosome.get("chr", "")),
            [],
        )
        for segment in chromosome.get("segments", []):
            if isinstance(segment, dict):
                # Schema 3 retains the accepted event identity solely so the
                # App importer can reject dangling display-evidence links. The
                # project read model still strips this trace field before the
                # Final Path reaches the frontend.
                for key in ("eventId", "evidence_ids", "evidenceIds", "source_card_key", "sourceCardKey"):
                    segment.pop(key, None)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return payload, q4_lengths


def validate_source_locators(source_root: Path) -> dict[tuple[str, str], int]:
    path = workspace_join(source_root, "metadata/source_seq_locator.tsv")
    dataset_fai: dict[str, dict[str, int]] = {}
    with (workspace_join(source_root, "metadata/datasets.tsv")).open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            dataset_fai[row["dataset_name"]] = read_fai_lengths(workspace_join(source_root, row["fai_relpath"]))
    lengths: dict[tuple[str, str], int] = {}
    with path.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            key = (row["dataset_name"], row["seq_name"])
            if key in lengths:
                raise ValueError(f"duplicate source locator: {key[0]}:{key[1]}")
            records = dataset_fai.get(row["dataset_name"])
            if records is None:
                raise ValueError(f"source locator references unknown dataset: {key[0]}:{key[1]}")
            if row["seq_name"] not in records:
                raise ValueError(f"source locator sequence is missing from FAI: {key[0]}:{key[1]}")
            lengths[key] = records[row["seq_name"]]
    return lengths


def write_manifest(staging_root: Path, package_mode: str, include_fasta: bool, final_path: dict, q4_artifact_sha256: str, q4_lengths: dict[str, int], *, schema_version: str = APP_SCHEMA_VERSION) -> None:
    manifest = {
        "workflow": APP_WORKFLOW,
        "schema_version": schema_version,
        "package_kind": "full" if include_fasta else "no_fasta",
        "fasta_available": include_fasta,
        "q4_relpath": final_path["q4_relpath"],
        "q4_artifact_sha256": q4_artifact_sha256,
        "q4_length_bp": sum(q4_lengths.values()),
        "q4_chromosome_lengths": q4_lengths,
        "final_path_sha256": hashlib.sha256(json.dumps(final_path, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
    }
    if schema_version in {"6", "7"}:
        from backbone_entry import origin
        manifest.update(origin(staging_root))
        rel = "metadata/backbone_comparison.json"
        manifest["backbone_comparison"] = {"relpath": rel, "sha256": sha256_file(workspace_join(staging_root, rel))}
    target = workspace_join(staging_root, "metadata/grt_app_manifest.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# Derived by prepare.sh from the reference FASTA. Delivery keeps it so the App
# can render reference N gaps without needing the FASTA payload.
OPTIONAL_METADATA = ("reference_segments.tsv", "annotation_library_snapshot.json", "degap_gapfill.json")


def _outer_ref_alignment_seals(source_root: Path) -> tuple[dict[Path, list[int]], dict[Path, str]]:
    """Collect (size, mtime_ns) stamps (and any recorded hashes) from succeeded outer ref:* checkpoints."""
    stamps: dict[Path, list[int]] = {}
    hashes: dict[Path, str] = {}
    cp_dir = workspace_join(source_root, ".run_all/checkpoints")
    if not cp_dir.is_dir() or cp_dir.is_symlink():
        return stamps, hashes
    for cp_path in sorted(cp_dir.glob("*.json")):
        if cp_path.is_symlink() or not cp_path.is_file():
            continue
        try:
            cp = json.loads(cp_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if not isinstance(cp, dict) or cp.get("status") != "success" or cp.get("kind") != "reference_alignment":
            continue
        outputs = cp.get("outputs")
        if not isinstance(outputs, list):
            continue
        for entry in outputs:
            if not isinstance(entry, dict):
                continue
            rel = entry.get("path")
            if not isinstance(rel, str) or not rel.endswith("result.paf"):
                continue
            target = (Path(rel) if Path(rel).is_absolute() else workspace_join(source_root, rel)).resolve()
            size = entry.get("size")
            mtime_ns = entry.get("mtime_ns")
            if (
                type(size) is int
                and type(mtime_ns) is int
                and size >= 0
            ):
                stamps.setdefault(target, [size, mtime_ns])
            sha = entry.get("sha256")
            if isinstance(sha, str) and len(sha) == 64:
                hashes.setdefault(target, sha)
    return stamps, hashes


def delivered_alignment_policy(
    sidecar: Path,
    staged_paf: Path,
    *,
    source_paf: Path | None = None,
    input_stamps=None,
    input_hashes=None,
) -> dict:
    """Keep optional execution policy, bound to the bytes actually delivered."""
    try:
        from runtime_verification import strict_verify, verify_sealed_file
    except ModuleNotFoundError:
        from .runtime_verification import strict_verify, verify_sealed_file
    limit = 64 * 1024 * 1024
    if sidecar.is_symlink() or not sidecar.is_file() or sidecar.stat().st_size > limit:
        raise ValueError("invalid/oversized alignment policy receipt")
    with sidecar.open("rb") as handle:raw = handle.read(limit + 1)
    if len(raw) > limit:raise ValueError("alignment policy receipt exceeded its size bound")
    value = json.loads(raw)
    if (not isinstance(value, dict) or value.get("schema") != 1 or value.get("status") != "complete"
            or value.get("scope") != "initial_reference_asm10"
            or not isinstance(value.get("policy"), str) or not value["policy"]):
        raise ValueError("alignment policy does not bind the delivered complete PAF")
    expected_sha = value.get("output_sha256")
    if strict_verify():
        if not verify_sealed_file(staged_paf, expected_sha, strict=True, check_header=True, hasher=sha256_file):
            raise ValueError("alignment policy does not bind the delivered complete PAF")
        return value
    source_resolved = source_paf.resolve() if source_paf is not None else None
    sealed_sha = input_hashes.get(source_resolved) if (input_hashes and source_resolved is not None) else None
    if sealed_sha is not None and sealed_sha != expected_sha:
        if not verify_sealed_file(staged_paf, expected_sha, strict=True, check_header=True, hasher=sha256_file):
            raise ValueError("alignment policy does not bind the delivered complete PAF")
        return value
    stamp = input_stamps.get(source_resolved) if (input_stamps and source_resolved is not None) else None
    if source_paf is not None and stamp is not None:
        if (
            not verify_sealed_file(source_paf, expected_sha, stamp=stamp, check_header=True, hasher=sha256_file)
            or staged_paf.stat().st_size != source_paf.stat().st_size
        ):
            raise ValueError("alignment policy does not bind the delivered complete PAF")
    elif not verify_sealed_file(staged_paf, expected_sha, check_header=True, hasher=sha256_file):
        raise ValueError("alignment policy does not bind the delivered complete PAF")
    return value

ADD_COMPATIBILITY_OPTIONS = ("alignment_engine", "minimap_preset", "skip_self", "tel_enabled", "cen_enabled")


def project_add_compatibility_options(source_root: Path, staging_root: Path) -> None:
    """Keep the policy the App checks for incremental imports, not private Server options."""
    source = workspace_join(source_root, "metadata/prepare_options.tsv")
    if not source.is_file():
        return
    with source.open(newline="", encoding="utf-8") as stream:
        rows = [(row["key"], row["value"]) for row in csv.DictReader(stream, delimiter="\t")
                if row.get("key") in ADD_COMPATIBILITY_OPTIONS]
    values = dict(rows)
    if len(rows) != len(values):
        raise ValueError("duplicate compatibility keys in Server prepare options")
    # Older prepared workspaces may have no complete incremental option set.
    # Leave them on the existing App legacy path rather than guessing flags.
    if set(values) != set(ADD_COMPATIBILITY_OPTIONS):
        return
    if (values["alignment_engine"] != "minimap2"
            or values["minimap_preset"] not in {"asm5", "asm10", "asm20"}
            or any(values[name] not in {"true", "false"} for name in ("skip_self", "tel_enabled", "cen_enabled"))):
        if WorkspaceLayout.detect(source_root).version == 1:
            return  # Do not change the legacy archive contract for other engines.
        raise ValueError("invalid incremental compatibility options in Server preparation")
    destination = staging_root / "metadata/prepare_options.tsv"
    with destination.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
        writer.writerow(("key", "value"))
        writer.writerows((name, values[name]) for name in ADD_COMPATIBILITY_OPTIONS)


def build(source_root: Path, staging_root: Path, include_fasta: bool, *, include_legacy_gapfill: bool = True, server_sources=None,
          standalone_delivery: bool = False) -> None:
    source_root = source_root.resolve()
    staging_root = staging_root.resolve()
    layout = WorkspaceLayout.detect(source_root)
    # A numbered LGZ delivery represents only the frozen baseline. In migrated
    # workspaces a legacy reads receipt can survive even when the old DEGAP
    # stage was intentionally never run. Keep its artifacts in the workspace,
    # but neither require nor attach them to 00_lgz.
    include_legacy_gapfill = include_legacy_gapfill and layout.version == 1
    with (workspace_join(source_root, "metadata/package.tsv")).open(newline="", encoding="utf-8") as handle:
        package_rows = list(csv.DictReader(handle, delimiter="\t"))
    if (len(package_rows) != 1 or package_rows[0].get("workflow") != "gpm_grt_precomputed_v2"
            or package_rows[0].get("schema_version") not in {APP_SCHEMA_VERSION, Q0_APP_SCHEMA_VERSION, CURRENT_APP_SCHEMA_VERSION, "6"}):
        raise ValueError("unsupported Server package schema for App projection")
    if standalone_delivery or package_rows[0]["schema_version"] in {Q0_APP_SCHEMA_VERSION, CURRENT_APP_SCHEMA_VERSION, "6"}:
        # One authority per build, before any staging is touched. The delivery CLI
        # also validates legacy v2; internal v2 projections keep their old contract.
        from lgz_contract import validate_contract
        from lgz_core.contract.validation_pass import CHANNEL_ENV, can_reuse_validation
        package_unit = os.environ.get("GPM_REPORT_UNIT_ID") in {"package_full", "package_light"}
        if not (package_unit and can_reuse_validation(os.environ.get(CHANNEL_ENV), source_root,
                                                      os.environ.get("GPM_REPORT_RUN_ID"))):
            if package_unit:
                validate_contract(source_root, runtime=True)
            else:
                validate_contract(source_root)
    if staging_root.exists():
        shutil.rmtree(staging_root)
    staging_root.mkdir(parents=True)

    if include_legacy_gapfill and (workspace_join(source_root, "metadata/degap_inputs.json")).is_file():
        from post_lgz_degap import validate_result
        valid, reason = validate_result(source_root)
        if not valid:
            raise ValueError(reason)
    source_lengths = validate_source_locators(source_root)
    display_source_cards = load_display_source_cards(source_root)
    for filename in REQUIRED_METADATA:
        if filename == "grt_recipe.tsv":
            project_recipe(workspace_join(source_root, "metadata/grt_recipe.tsv"), workspace_join(staging_root, "metadata/grt_recipe.tsv"))
        elif filename == "grt_used_contigs.tsv":
            project_used_contigs(workspace_join(source_root, "metadata/grt_used_contigs.tsv"), workspace_join(staging_root, "metadata/grt_used_contigs.tsv"))
        else:
            copy_file(source_root, staging_root, f"metadata/{filename}")
    project_add_compatibility_options(source_root, staging_root)
    for filename in OPTIONAL_METADATA:
        if filename == "degap_gapfill.json" and not include_legacy_gapfill:
            continue
        if (workspace_join(source_root, "metadata", filename)).is_file():
            copy_file(source_root, staging_root, f"metadata/{filename}")
            if filename == "degap_gapfill.json":
                report_path = workspace_join(staging_root, "metadata", filename)
                report = json.loads(report_path.read_text())
                report["fasta_available"] = include_fasta
                report_path.write_text(json.dumps(report, indent=2) + "\n")
    final_path, q4_lengths = project_final_path(
        source_root,
        workspace_join(source_root, "metadata/grt_final_path.json"),
        workspace_join(staging_root, "metadata/grt_final_path.json"),
        source_lengths,
        display_source_cards,
    )
    app_schema = project_package_table(workspace_join(source_root, "metadata/package.tsv"), workspace_join(staging_root, "metadata/package.tsv"), "full" if include_fasta else "no_fasta")

    if layout.version == 2:
        # The logical data subtree is physically split. Do not ship converted
        # raw reads or their ID maps as App source assemblies.
        for directory in ("data", "data/reference", "data/datasets"):
            copy_tree_filtered(source_root, staging_root, directory, include_fasta)
    else:
        copy_tree_filtered(source_root, staging_root, "data", include_fasta)
    # Keep compact output-bound policy, not private commands/logs/tool caches.
    # Legacy runs without a policy companion remain readable, not certified.
    try:
        from runtime_verification import (
            load_donor_freeze_seal,
            load_stage_checkpoint_seal,
            resolve_sealed_sha256,
            strict_verify,
        )
    except ModuleNotFoundError:
        from .runtime_verification import (
            load_donor_freeze_seal,
            load_stage_checkpoint_seal,
            resolve_sealed_sha256,
            strict_verify,
        )
    freeze_seal = load_donor_freeze_seal(source_root, hasher=sha256_file) if not strict_verify() else None
    finalize_seal = load_stage_checkpoint_seal(source_root, "finalize", hasher=sha256_file) if not strict_verify() else None
    in_stamps: dict[Path, list[int]] = {}
    in_hashes: dict[Path, str] = {}
    if not strict_verify():
        for seal in (freeze_seal, finalize_seal):
            if seal is None:
                continue
            in_stamps.update(seal["input_stamps"])
            in_stamps.update(seal["output_stamps"])
            in_hashes.update(seal["input_hashes"])
            in_hashes.update(seal["output_hashes"])
        outer_stamps, outer_hashes = _outer_ref_alignment_seals(source_root)
        for path_key, stamp in outer_stamps.items():
            in_stamps.setdefault(path_key, stamp)
        for path_key, sha in outer_hashes.items():
            in_hashes.setdefault(path_key, sha)
    alignment_policies = []
    for result in sorted((workspace_join(source_root, "runs")).rglob("result.paf")):
        relpath = Path("runs") / result.relative_to(workspace_join(source_root, "runs"))
        target = workspace_join(staging_root, relpath)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(result, target)
        sidecar = result.with_suffix(".alignment.json")
        if sidecar.exists() or sidecar.is_symlink():
            alignment_policies.append({
                "result_paf": relpath.as_posix(),
                "policy": delivered_alignment_policy(
                    sidecar,
                    target,
                    source_paf=result,
                    input_stamps=in_stamps,
                    input_hashes=in_hashes,
                ),
            })
    if alignment_policies:
        (workspace_join(staging_root, "metadata/alignment_provenance.json")).write_text(json.dumps(
            {"schema": 1, "scope": "recorded_initial_reference_alignments_only", "alignments": alignment_policies},
            indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    copy_annotation_tree(source_root, staging_root, "tel")
    copy_annotation_tree(source_root, staging_root, "cen")
    if include_fasta and (workspace_join(source_root, "cen/library.fa")).is_file():
        copy_file(source_root, staging_root, "cen/library.fa")

    final_relpath = final_path["q4_relpath"]
    q4_source = workspace_join(source_root, final_relpath)
    if include_fasta:
        copy_file(source_root, staging_root, final_relpath)
        if (workspace_join(source_root, final_relpath + ".fai")).is_file():
            copy_file(source_root, staging_root, final_relpath + ".fai")
    q4_hash = resolve_sealed_sha256(q4_source, seal=finalize_seal, hasher=sha256_file)
    project_locator_paths(staging_root)
    from server_source_identity import original_bindings, read_rows as read_source_rows, write_map
    if server_sources is not None:
        bindings = server_sources
    elif not strict_verify() and freeze_seal is not None:
        try:
            from workspace_layout import relative_path
        except ModuleNotFoundError:
            from .workspace_layout import relative_path
        cached_digests: dict[Path, str] = {}
        bindings = []
        for row in read_source_rows(layout.path("metadata/source_seq_locator.tsv")):
            key = row["dataset_name"], row["seq_name"]
            source = layout.path(relative_path(row["fasta_relpath"]))
            resolved_src = source.resolve(strict=True)
            digest_hex = cached_digests.get(resolved_src)
            if digest_hex is None:
                digest_hex = resolve_sealed_sha256(source, seal=freeze_seal, hasher=sha256_file)
                cached_digests[resolved_src] = digest_hex
            bindings.append({
                "dataset": key[0],
                "contig": key[1],
                "length": source_lengths[key],
                "fasta_sha256": digest_hex,
            })
    else:
        bindings = original_bindings(source_root, source_lengths)
    write_map(staging_root, bindings)
    if app_schema == "6":
        for rel in ("metadata/backbone_entry.json", "metadata/backbone_comparison.json"):
            copy_file(source_root, staging_root, rel)
    write_manifest(staging_root, "full" if include_fasta else "no_fasta", include_fasta, final_path, q4_hash, q4_lengths, schema_version=app_schema)


def _pair_inventory(root: Path) -> dict:
    # The generated App payload must contain ordinary files only. Never trust
    # a directory/file-name list from a bundle or reread the FASTA for this.
    if not root.is_dir() or root.is_symlink() or root.parent.is_symlink():
        raise ValueError("invalid full delivery staging directory")
    files = {}
    for path in root.rglob("*"):
        st = path.lstat()
        if stat.S_ISDIR(st.st_mode):
            continue
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"unexpected non-file in staged App payload: {path}")
        files[path.relative_to(root).as_posix()] = [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
    return files


def _pair_channel(source, full):
    path, run = os.environ.get("GPM_APP_PROJECTION_PAIR"), os.environ.get("GPM_REPORT_RUN_ID")
    if not path or not run or os.environ.get("GPM_REPORT_UNIT_ID") != ("package_full" if full else "package_light"):
        return None
    layout = WorkspaceLayout.detect(source)
    channel = Path(path)
    if layout.version != 2 or not channel.is_absolute() or channel.resolve().is_relative_to(source):
        return None
    owner = layout.path(".run_all/lock/owner.json")
    if not owner.is_file():
        return None
    lock = json.loads(owner.read_text(encoding="utf-8"))
    from run_all_runner import process_is_alive
    if (lock.get("run_id") != run or lock.get("workspace") != str(source)
            or lock.get("hostname") != socket.gethostname() or not isinstance(lock.get("pid"), int)
            or lock["pid"] < 1 or not process_is_alive(lock["pid"], lock.get("process_start", ""))):
        return None
    return channel


def _derive_light(full, light, files):
    if _pair_inventory(full) != files:
        raise ValueError("full App staging changed before light derivation; refusing inconsistent deliveries")
    manifest_name = "metadata/grt_app_manifest.json"
    manifest = json.loads((full / manifest_name).read_text(encoding="utf-8"))
    if manifest["workflow"] != APP_WORKFLOW or manifest["package_kind"] != "full" or manifest["fasta_available"] is not True:
        raise ValueError("expected a full App payload")
    final = manifest["q4_relpath"]
    # The light schema retains *source* FASTA indices, not the final-Q index.
    omit = {final, final + ".fai", "cen/library.fa"}
    light.mkdir(parents=True, exist_ok=False)
    for name in files:
        path = full / name
        if name in omit or (name.startswith("data/") and path.suffix.lower() in FASTA_SUFFIXES):
            continue
        target = light / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if name == manifest_name:
            manifest.update(package_kind="no_fasta", fasta_available=False)
            target.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        elif name == "metadata/package.tsv":
            with path.open(newline="", encoding="utf-8") as src, target.open("w", newline="", encoding="utf-8") as dst:
                reader = csv.DictReader(src, delimiter="\t")
                writer = csv.DictWriter(dst, fieldnames=reader.fieldnames, delimiter="\t", lineterminator="\n")
                writer.writeheader()
                for row in reader:
                    writer.writerow({**row, "package_mode": "no_fasta"})
        else:
            # Independent staging; neither report embedding nor edits to light
            # may mutate its full sibling through a hard link.
            shutil.copy2(path, target)
    if _pair_inventory(full) != files:
        raise ValueError("full App staging changed during light derivation")


def build_delivery(source, staging, full):
    source = source.resolve()
    channel = _pair_channel(source, full)
    run = os.environ.get("GPM_REPORT_RUN_ID")
    if not full and channel is not None and channel.is_file():
        from delivery_archive import delivery_staging_path
        receipt = json.loads(channel.read_text(encoding="utf-8"))
        if receipt["run"] == run and receipt["source"] == str(source):
            _derive_light(delivery_staging_path(source, "full"), staging, receipt["files"])
            print("Light App payload derived from this run's full projection")
            return
    # Standalone, legacy, resumed and unpaired steps always have a complete path.
    build(source, staging, full, standalone_delivery=True)
    if full and channel is not None:
        with channel.open("x", encoding="utf-8") as stream:
            json.dump({"run": run, "source": str(source), "files": _pair_inventory(staging)}, stream, separators=(",", ":"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--staging", type=Path, required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--include-fasta", action="store_true")
    group.add_argument("--no-fasta", action="store_true")
    args = parser.parse_args()
    build_delivery(args.source, args.staging, args.include_fasta)
    print(f"App payload staged at {args.staging}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
