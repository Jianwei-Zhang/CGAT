"""Build the schema-5 App view of an actual admitted refined Final Path.

No tool runs, native whole-genome substitutions or fabricated reference hits.
The old LGZ projection supplies unchanged source views; this module explicitly
adds patch datasets and projects the authoritative accepted path over that view.
"""
from __future__ import annotations

import copy
import csv
import hashlib
import json
from pathlib import Path
import re
import shutil
import stat
import tempfile

try:
    from workspace_layout import WorkspaceLayout, TOOL_DIRECTORIES, workspace_join, relative_path
    from run_orchestration import sha256_file as digest
    from runtime_verification import (
        FAST_STAT_MIN_BYTES,
        fast_digest,
        load_donor_freeze_seal,
        load_stage_checkpoint_seal,
        output_header,
        stat_stamp_matches,
        strict_verify,
        verify_sealed_file,
    )
    from refinement_tools import fingerprint
    from refinement_reports import safe_file, read_bound, stat_key
    from refinement_path import write_assembly, segment_blocks, inspect_baseline
    from refinement_sources import FastaCatalog
    from refinement_source_payload import write_source_fasta
    from post_lgz_degap import IndexedFasta
    import lgz_app_package
except ModuleNotFoundError:
    from .workspace_layout import WorkspaceLayout, TOOL_DIRECTORIES, workspace_join, relative_path
    from .run_orchestration import sha256_file as digest
    from .runtime_verification import (
        FAST_STAT_MIN_BYTES,
        fast_digest,
        load_donor_freeze_seal,
        load_stage_checkpoint_seal,
        output_header,
        stat_stamp_matches,
        strict_verify,
        verify_sealed_file,
    )
    from .refinement_tools import fingerprint
    from .refinement_reports import safe_file, read_bound, stat_key
    from .refinement_path import write_assembly, segment_blocks, inspect_baseline
    from .refinement_sources import FastaCatalog
    from .refinement_source_payload import write_source_fasta
    from .post_lgz_degap import IndexedFasta
    from . import lgz_app_package

PACKAGE_VERSION = "5"
PATH_VERSION = "4"
FINAL_FASTA = "data/refinement/final.fa"
MANIFEST = "metadata/refinement/manifest.json"
SERVER_PATH = "metadata/refinement/final_path.json"
SCHEMA = "cgat.refinement-app-delivery"
STRIP_SEGMENT = ("evidence_ids", "evidenceIds", "eventId", "source_card_key", "sourceCardKey")
FAST_VERIFY_MIN_BYTES = 16 * 1024 * 1024
_SEQUENCE_SUFFIXES = frozenset({".fa", ".fasta", ".fna", ".fq", ".fastq"})
def _stat_v1_digest(path: Path) -> str | None:
    if path.is_symlink():
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size < FAST_STAT_MIN_BYTES:
        return None
    return hashlib.sha256(f"stat-v1:{st.st_size}:{st.st_mtime_ns}".encode()).hexdigest()


def _matches_legacy_stat_v1(path: Path, expected: str) -> bool:
    token = _stat_v1_digest(path)
    if token is None or token != expected:
        return False
    try:
        output_header(path)
    except (OSError, ValueError):
        return False
    return True


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _expected_assembly_fasta_bytes(server: dict) -> int:
    """Exact byte length written by write_assembly() (60-bp wrapped FASTA)."""
    total = 0
    for chromosome in server["chromosomes"]:
        length = chromosome["length"]
        total += 1 + len(chromosome["chr"].encode("utf-8")) + 1 + length + (length + 59) // 60
    return total


def _copy_and_sha256(source: Path, output: Path, chunk_size: int = 1024 * 1024) -> str:
    output.parent.mkdir(parents=True, exist_ok=True)
    hasher = hashlib.sha256()
    with source.open("rb") as src, output.open("wb") as dst:
        while chunk := src.read(chunk_size):
            hasher.update(chunk)
            dst.write(chunk)
    return hasher.hexdigest()


def _collect_copied_known_hashes(root: Path, layout: WorkspaceLayout, target: Path, catalog: FastaCatalog, known_hashes: dict[str, str]) -> None:
    """Reuse already-verified SHA-256 digests for unmodified files copied into target."""
    freeze_seal = load_donor_freeze_seal(root, hasher=digest)
    data_dir = target / "data"
    if data_dir.is_dir():
        for dest in data_dir.rglob("*"):
            if not dest.is_file() or dest.is_symlink():
                continue
            if dest.suffix.lower() not in _SEQUENCE_SUFFIXES:
                continue
            rel = dest.relative_to(target).as_posix()
            if rel in known_hashes or rel.startswith("data/refinement/"):
                continue
            src = layout.path(rel)
            if not src.is_file() or src.is_symlink():
                continue
            resolved = src.resolve()
            dest_size = dest.stat().st_size
            info = catalog.files.get(resolved)
            if info is not None and stat_key(resolved) == info["identity"] and dest_size == resolved.stat().st_size:
                known_hashes[rel] = info["sha256"]
            elif freeze_seal is not None:
                sealed_sha = freeze_seal["output_hashes"].get(resolved) or freeze_seal["input_hashes"].get(resolved)
                sealed_stamp = freeze_seal["output_stamps"].get(resolved) or freeze_seal["input_stamps"].get(resolved)
                if (
                    sealed_sha
                    and sealed_stamp
                    and _SHA256_RE.fullmatch(sealed_sha)
                    and stat_stamp_matches(resolved, sealed_stamp, allow_symlink=False)
                    and dest_size == resolved.stat().st_size
                ):
                    known_hashes[rel] = sealed_sha
    align_prov = target / "metadata/alignment_provenance.json"
    if align_prov.is_file() and not align_prov.is_symlink():
        try:
            doc = json.loads(align_prov.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            doc = {}
        for entry in doc.get("alignments", ()):
            rel = entry.get("result_paf")
            sha = entry.get("policy", {}).get("output_sha256")
            if not isinstance(rel, str) or not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha) or rel in known_hashes:
                continue
            dest = target / rel
            src = layout.path(rel)
            if dest.is_file() and not dest.is_symlink() and src.is_file() and dest.stat().st_size == src.stat().st_size:
                known_hashes[rel] = sha


class BundleError(ValueError):
    pass


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")


def read_table(path):
    with path.open(newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream, delimiter="\t")
        return list(reader.fieldnames or []), list(reader)


def write_table(path, fields, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fields, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def project_path(server, baseline_view):
    projected = copy.deepcopy(server)
    projected.update(workflow=lgz_app_package.APP_WORKFLOW, schema_version=PATH_VERSION, q4_relpath=FINAL_FASTA)
    previous = {row["chr"]: row for row in baseline_view["chromosomes"]}
    retained, dropped = 0, 0
    for chromosome in projected["chromosomes"]:
        original = previous[chromosome["chr"]]
        known = {row["segment_id"]: row for row in original["segments"]}
        accepted = {}
        for segment in chromosome["segments"]:
            old = known.get(segment["segment_id"])
            if old and all(old.get(key) == segment.get(key) for key in ("kind", "length", "orientation", "source", "event_id")):
                accepted[segment["segment_id"]] = segment
            for key in STRIP_SEGMENT:
                segment.pop(key, None)
        evidence = [row for row in original.get("display_evidence", [])
                    if row["final_path_segment_id"] in accepted
                    and accepted[row["final_path_segment_id"]].get("event_id") == row["event_id"]]
        chromosome["display_evidence"] = evidence
        retained += len(evidence)
        dropped += len(original.get("display_evidence", [])) - len(evidence)
        chromosome["q4_length"] = chromosome.pop("length")
        chromosome["q4_sha256"] = chromosome.pop("sha256")
    return projected, {"retained": retained, "omitted_changed_or_split_segment": dropped,
                       "new_patch_alignments": "not_inferred", "coordinate_domain": "original source intervals"}


def verify_projection(server, projected):
    expected = copy.deepcopy(server)
    expected.update(workflow=lgz_app_package.APP_WORKFLOW, schema_version=PATH_VERSION, q4_relpath=FINAL_FASTA)
    actual = copy.deepcopy(projected)
    for row in expected["chromosomes"]:
        row["q4_length"], row["q4_sha256"] = row.pop("length"), row.pop("sha256")
        for segment in row["segments"]:
            for key in STRIP_SEGMENT:
                segment.pop(key, None)
    for row in actual["chromosomes"]:
        row.pop("display_evidence", None)
    if expected != actual:
        raise BundleError("App Final Path differs from the authoritative admitted Server path")


def close_source_payload(root, target, private):
    """Whitelist original sequence files and generate each locator's own FAI."""
    needed = set()
    for name in ("reference.tsv", "datasets.tsv", "reference_chr_locator.tsv", "source_seq_locator.tsv"):
        for row in read_table(target / "metadata" / name)[1]:
            for key in ("fasta_relpath", "fai_relpath"):
                if row.get(key):
                    needed.add(relative_path(row[key]))
    for name in sorted(needed):
        output = target / name
        if not output.is_file():
            source = WorkspaceLayout.detect(root).path(name)
            if not source.is_file():
                raise BundleError("original sequence payload is missing: " + name)
            output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, output)
    for path in list((target / "data").rglob("*")):
        if path.is_file() and path.relative_to(target).as_posix() not in needed:
            path.unlink()
    for relative in sorted({row["fasta_relpath"] for row in read_table(target / "metadata/source_seq_locator.tsv")[1]}):
        file = safe_file(target, relative)
        # Never use the complete dataset FAI's offsets for a chromosome partition.
        index_link = private / ("locator-" + fingerprint(relative) + ".fa")
        IndexedFasta(file, index_link)
        shutil.copyfile(Path(str(index_link) + ".fai"), Path(str(file) + ".fai"))
    (target / "metadata/degap_gapfill.json").unlink(missing_ok=True)

def _load_catalog(root, result, private):
    final_dir = Path(result["staging"]).resolve()
    layout = WorkspaceLayout.detect(root)
    if not final_dir.is_relative_to(root):
        raise BundleError("refinement staging is outside its workspace")
    provenance = json.loads((final_dir / "provenance.json").read_text())
    tool, run_id = result["tool"], result["run_id"]
    marker = json.loads(safe_file(root, layout.relative(f"04_refinement/{TOOL_DIRECTORIES[tool]}/02_jobs/{run_id}/invocation.json")).read_text())
    if (marker.get("status") not in {"staged", "published"} or marker.get("tool") != tool or marker.get("run_id") != run_id
            or provenance.get("tool") != tool or provenance.get("run_id") != run_id
            or digest(final_dir / "provenance.json") != marker.get("provenance_sha256")
            or provenance.get("execution", {}).get("status") != "success"):
        raise BundleError("refinement bundle requires a completed content-bound attempt")
    strict = strict_verify()
    for name, expected in provenance["artifacts"].items():
        artifact_path = safe_file(final_dir, name)
        if strict or artifact_path.stat().st_size < FAST_VERIFY_MIN_BYTES:
            matched = digest(artifact_path) == expected
        else:
            matched = verify_sealed_file(
                artifact_path,
                expected,
                min_bytes=FAST_VERIFY_MIN_BYTES,
                check_header=True,
                allow_symlink=False,
                hasher=digest,
            )
        if not matched:
            raise BundleError("admitted refinement artifact changed: " + name)
    final = json.loads((final_dir / "final_path.json").read_text())
    if (final.get("schema") != "cgat.refined-final-path" or final.get("schema_version") != 1
            or final.get("tool") != tool or final.get("baseline") != provenance.get("baseline")):
        raise BundleError("unsupported admitted refinement path")
    if not strict and "assembly.fa" in provenance["artifacts"]:
        admitted_fasta = safe_file(final_dir, "assembly.fa")
        if admitted_fasta.stat().st_size != _expected_assembly_fasta_bytes(final):
            raise BundleError("admitted refinement artifact changed: assembly.fa")
    baseline_path = layout.path("metadata/grt_final_path.json")
    baseline = json.loads(baseline_path.read_text())
    baseline_fasta = layout.path(baseline["q4_relpath"])
    if strict or baseline_fasta.stat().st_size < FAST_VERIFY_MIN_BYTES:
        baseline_matched = digest(baseline_fasta) == final["baseline"]["assembly_sha256"]
    else:
        finalize_seal = load_stage_checkpoint_seal(root, "finalize", hasher=digest)
        stamp = (
            (finalize_seal["output_stamps"].get(baseline_fasta.resolve()) or finalize_seal["input_stamps"].get(baseline_fasta.resolve()))
            if finalize_seal is not None
            else None
        )
        baseline_matched = verify_sealed_file(
            baseline_fasta,
            final["baseline"]["assembly_sha256"],
            stamp=stamp,
            min_bytes=FAST_VERIFY_MIN_BYTES,
            check_header=True,
            allow_symlink=False,
            hasher=digest,
        )
    if fingerprint(baseline) != final["baseline"]["final_path_sha256"] or not baseline_matched:
        raise BundleError("current LGZ baseline differs from the admitted refinement")
    for relative, sha in provenance["execution"].get("artifacts", {}).items():
        ev_path = safe_file(root, relative)
        if strict or ev_path.stat().st_size < FAST_VERIFY_MIN_BYTES:
            matched = digest(ev_path) == sha
        else:
            matched = verify_sealed_file(
                ev_path,
                sha,
                min_bytes=FAST_VERIFY_MIN_BYTES,
                check_header=True,
                allow_symlink=False,
                hasher=digest,
            )
        if not matched:
            raise BundleError("native refinement evidence changed before delivery")
    for row in provenance["execution"].get("recipe", {}).get("reads", []):
        if not row.get("not_consumed"):
            read_path = Path(row["path"])
            if strict:
                matched = digest(read_path) == row["sha256"] or _matches_legacy_stat_v1(read_path, row["sha256"])
            else:
                matched = fast_digest(read_path) == row["sha256"] or digest(read_path) == row["sha256"]
            if not matched:
                raise BundleError("consumed refinement reads changed before delivery")
    _, rows = read_table(final_dir / "sources.tsv")
    catalog = FastaCatalog(root, private / "source-indexes")
    for row in rows:
        path = layout.path(row["fasta_path"]) if row["path_scope"] == "workspace" else Path(row["fasta_path"])
        catalog.register(row["dataset"], row["contig"], path, origin=row["origin"])
        if catalog.files[path.resolve()]["sha256"] != row["fasta_sha256"]:
            raise BundleError("refinement source changed before delivery")
        row["length"] = int(row["length"])
        if catalog.length(row["dataset"], row["contig"]) != row["length"]:
            raise BundleError("refinement source length changed")
    return final_dir, provenance, final, rows, catalog


def build_full(root, result, report, target, *, file_stats=None):
    """Create a genuine full App payload; callers later derive its light view."""
    root, target = Path(root).resolve(), Path(target).absolute()
    layout = WorkspaceLayout.detect(root)
    if layout.version != 2 or result["tool"] not in TOOL_DIRECTORIES:
        raise BundleError("refined App delivery requires a numbered workspace")
    if target.exists() or not target.resolve().is_relative_to(root / ".runtime"):
        raise BundleError("refinement delivery needs fresh private workspace staging")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".bundle-indexes-", dir=target.parent) as private:
        final_dir, provenance, server, sources, catalog = _load_catalog(root, result, Path(private))
        artifact_identities = {name: stat_key(safe_file(final_dir, name)) for name in provenance["artifacts"]}
        # Exhaustive LGZ validation happens in this repository-owned builder.
        from server_source_identity import write_map
        original_sources = [{"dataset": dataset, "contig": contig, "length": catalog.length(dataset, contig),
                             "fasta_sha256": catalog.files[source["resolved"]]["sha256"]}
                            for (dataset, contig), source in sorted(catalog.sources.items()) if source["origin"] == "lgz"]
        lgz_app_package.build(root, target, True, include_legacy_gapfill=False, server_sources=original_sources)
        close_source_payload(root, target, Path(private))
        metadata = target / "metadata"
        baseline_view = json.loads((metadata / "grt_final_path.json").read_text())
        version = "7" if baseline_view.get("backbone_mode") == "user_supplied" else PACKAGE_VERSION
        if version == "7":
            from backbone_comparison import measure, INDEX
            measure(root, final_dir / "assembly.fa", result["tool"], output=target / INDEX)
        projected, evidence = project_path(server, baseline_view)
        fields, datasets = read_table(metadata / "datasets.tsv")
        locator_fields, locators = read_table(metadata / "source_seq_locator.tsv")
        order_fields, orders = read_table(metadata / "track_member_orders.tsv")
        n_fields, n_rows = read_table(metadata / "source_seq_n_regions.tsv")
        card_fields, cards = read_table(metadata / "grt_used_contigs.tsv")
        assignments = read_table(metadata / "chr_assignments.tsv")[1]
        known = {(row["dataset_name"], row["seq_name"]) for row in locators}
        dataset_names = {row["dataset_name"] for row in datasets}
        added = {}
        for row in sources:
            key = row["dataset"], row["contig"]
            if key not in known:
                if row["dataset"] in dataset_names or not row["origin"].startswith("refinement:"):
                    raise BundleError("refinement source collides with an original dataset or has unknown origin")
                added.setdefault(row["dataset"], []).append(row)
        for dataset, rows in sorted(added.items()):
            relative = "data/refinement/sources/" + hashlib.sha256(dataset.encode()).hexdigest()[:24] + ".fa"
            write_source_fasta(target / relative, rows, catalog)
            datasets.append({"dataset_name": dataset, "assembler": "CGAT accepted " + result["tool"], "assembler_version": "1",
                             "fasta_relpath": relative, "fai_relpath": relative + ".fai", "self_alignment_available": "false"})
            for row in rows:
                locators.append({"dataset_name": dataset, "seq_name": row["contig"], "fasta_relpath": relative})
            index = IndexedFasta(target / relative, Path(private) / (fingerprint(dataset) + ".fa"))
            for name, start, end in index.gaps():
                n_rows.append({"dataset_name": dataset, "seq_name": name, "start_bp": str(start + 1),
                               "end_bp": str(end), "length_bp": str(end - start)})
        write_table(metadata / "datasets.tsv", fields, datasets)
        write_table(metadata / "source_seq_locator.tsv", locator_fields, locators)
        write_table(metadata / "source_seq_n_regions.tsv", n_fields, n_rows)
        measured = None
        if result.get("source_evidence"):
            try:
                from refinement_source_delivery import apply_to_bundle
            except ModuleNotFoundError:
                from .refinement_source_delivery import apply_to_bundle
            measured = apply_to_bundle(result["source_evidence"], target, root=root)
            if measured["recipe"]["provenance_sha256"] != digest(final_dir / "provenance.json"):
                raise BundleError("source evidence belongs to a different accepted result")
        measurements = {(row["dataset"], row["contig"], row["chromosome"]): row for row in measured["sources"]} if measured else {}
        # New patch cards are contextual placements, never fake homology hits.
        original_cards = {(row["dataset_name"], row["seq_name"], row["assigned_chr_name"]): row for row in assignments}
        card_lookup = {(row["dataset_name"], row["contig_name"], row["target_chr"]): row for row in cards}
        context = []
        for chromosome in projected["chromosomes"]:
            name = chromosome["chr"]
            neighbors = []
            for index, segment in enumerate(chromosome["segments"]):
                source = segment.get("source")
                if source:
                    key = source["dataset"], source["contig"], name
                    row = card_lookup.get(key) or original_cards.get(key)
                    if row:
                        neighbors.append((index, row))
            for index, segment in enumerate(chromosome["segments"]):
                source = segment.get("source") or segment.get("refinement_source")
                if not source or source["dataset"] not in added:
                    continue
                key = source["dataset"], source["contig"], name
                if key in card_lookup:
                    continue
                neighbor = min(neighbors, key=lambda row: abs(row[0] - index))[1] if neighbors else None
                anchor = max(1, int(neighbor["anchor_start"])) if neighbor else 1
                row = {field: "" for field in card_fields}
                row.update(source_card_key=":".join((*key, "refinement")), dataset_name=key[0], contig_name=key[1],
                           target_chr=name, placement_mode="refinement", original_assignment="unplaced",
                           ref_alignment_status=measurements[key]["ref_alignment_status"] if measured else "not_measured",
                           anchor_start=str(anchor), orientation=source["orientation"])
                for field in card_fields:
                    if field.endswith("_json"):
                        row[field] = "[]"
                cards.append(row)
                card_lookup[key] = row
                context.append({"source_card_key": row["source_card_key"], "placement_basis": "adjacent_lgz_source_context" if neighbor else "chromosome_context_only",
                                "anchor_start": anchor, "homology_evidence": False,
                                "annotations": measurements[key]["annotations"] if measured else "not_scanned",
                                "reference_measurement": measurements.get(key)})
                # Context-only patch cards are materialized by the App card
                # initializer, not the reference-assignment ordering table.
        write_table(metadata / "grt_used_contigs.tsv", card_fields, cards)
        write_table(metadata / "track_member_orders.tsv", order_fields, orders)
        recipe_fields, recipes = read_table(metadata / "grt_recipe.tsv")
        support = json.loads(recipes[0]["support_datasets_json"])
        recipes[0]["support_datasets_json"] = json.dumps([*support, *sorted(added)])
        recipes[0]["final_q_relpath"] = FINAL_FASTA
        recipes[0]["recipe_id"] += ":refinement:" + result["tool"] + ":" + result["run_id"]
        write_table(metadata / "grt_recipe.tsv", recipe_fields, recipes)
        package_fields, packages = read_table(metadata / "package.tsv")
        packages[0].update(schema_version=version, final_path_schema_version=PATH_VERSION)
        write_table(metadata / "package.tsv", package_fields, packages)
        (target / SERVER_PATH).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(final_dir / "final_path.json", target / SERVER_PATH)
        write_json(metadata / "grt_final_path.json", projected)
        output = target / FINAL_FASTA
        output.parent.mkdir(parents=True, exist_ok=True)
        strict = strict_verify()
        admitted_fasta = final_dir / "assembly.fa"
        if (
            not strict
            and not server.get("edits")
            and admitted_fasta.is_file()
            and not admitted_fasta.is_symlink()
            and stat_key(admitted_fasta) == artifact_identities["assembly.fa"]
        ):
            shutil.copyfile(admitted_fasta, output)
            if stat_key(admitted_fasta) != artifact_identities["assembly.fa"] or output.stat().st_size != admitted_fasta.stat().st_size:
                raise BundleError("admitted result changed during delivery construction")
            if output.stat().st_size < FAST_VERIFY_MIN_BYTES:
                output_sha = digest(output)
                if output_sha != provenance["artifacts"]["assembly.fa"]:
                    raise BundleError("delivery reconstruction differs from the admitted refined FASTA")
            else:
                output_sha = provenance["artifacts"]["assembly.fa"]
        else:
            write_assembly(server, catalog, output)
            output_sha = digest(output)
            if output_sha != provenance["artifacts"]["assembly.fa"]:
                raise BundleError("delivery reconstruction differs from the admitted refined FASTA")
        # The legacy projected final genome is not the current result and does
        # not need to be carried a second time into a refined package.
        old_relative = baseline_view["q4_relpath"]
        for suffix in ("", ".fai"):
            (target / (old_relative + suffix)).unlink(missing_ok=True)
        lengths = {row["chr"]: row["length"] for row in server["chromosomes"]}
        lgz_app_package.write_manifest(target, "full", True, projected, output_sha, lengths, schema_version=version)
        report_directory = Path(report["directory"])
        if digest(safe_file(report_directory, "manifest.json")) != report["manifest_sha256"]:
            raise BundleError("portable refinement report changed before delivery")
        shutil.copytree(report_directory, target / "report")
        all_sources = {(row["dataset"], row["contig"]): row for row in original_sources}
        all_sources.update({(row["dataset"], row["contig"]): {key: row[key] for key in ("dataset", "contig", "length", "fasta_sha256")}
                            for row in sources})
        write_map(target, [all_sources[key] for key in sorted(all_sources)])
        verify_projection(server, projected)
        # Recheck all admitted artifacts (including Final Path) at the same
        # boundary, after every source read and projection has completed.
        catalog.verify_unchanged()
        for name, expected in provenance["artifacts"].items():
            artifact_path = final_dir / name
            if strict or stat_key(artifact_path) != artifact_identities[name]:
                if digest(artifact_path) != expected:
                    raise BundleError("admitted result changed during delivery construction")
        provenance_sha = digest(final_dir / "provenance.json")
        source_evidence_sha = digest(target / "metadata/refinement/source_evidence.json") if measured else None
        manifest = {"schema": SCHEMA, "schema_version": 1, "tool": result["tool"], "run_id": result["run_id"],
                    "package_version": version, "final_path_version": PATH_VERSION, "package_mode": "full",
                    "server_final_path_sha256": provenance["artifacts"]["final_path.json"],
                    "provenance_sha256": provenance_sha, "baseline": server["baseline"],
                    "sources": [{k: v for k, v in row.items() if k not in {"fasta_path", "path_scope"}} for row in sources],
                    "display_evidence": evidence, "patch_placements": context,
                    "annotation_policy": measured["recipe"]["annotation_policy"] if measured else "unchanged source coordinates retained; new patches not yet scanned",
                    "source_evidence": {"file": "metadata/refinement/source_evidence.json", "sha256": source_evidence_sha} if measured else None,
                    "biological_accuracy_validated": False}
        shutil.copyfile(final_dir / "provenance.json", target / "metadata/refinement/provenance.json")
        known_hashes = {
            FINAL_FASTA: output_sha,
            SERVER_PATH: provenance["artifacts"]["final_path.json"],
            "metadata/refinement/provenance.json": provenance_sha,
        }
        if source_evidence_sha is not None:
            known_hashes["metadata/refinement/source_evidence.json"] = source_evidence_sha
        if not strict:
            _collect_copied_known_hashes(root, layout, target, catalog, known_hashes)
        seal_manifest(target, manifest, known_hashes=known_hashes)
        if file_stats is not None:
            file_stats.clear()
            for rel, sha in manifest["files"].items():
                file_stats[rel] = (sha, stat_key(target / rel))
        return manifest


def seal_manifest(root, manifest, *, known_hashes=None):
    reuse = known_hashes if (known_hashes and not strict_verify()) else {}
    files = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel == MANIFEST:
            continue
        known = reuse.get(rel)
        if isinstance(known, str) and _SHA256_RE.fullmatch(known):
            files[rel] = known
        else:
            files[rel] = digest(path)
    manifest["files"] = files
    write_json(root / MANIFEST, manifest)


def build_light(full, target):
    full, target = Path(full), Path(target)
    if target.exists():
        raise BundleError("light payload must use a fresh staging directory")
    manifest = json.loads(safe_file(full, MANIFEST).read_text())
    if manifest.get("schema") != SCHEMA or manifest.get("package_mode") != "full":
        raise BundleError("light derivation requires a sealed full refinement payload")
    target.mkdir(parents=True)
    copied_hashes = {}
    for name, sha in manifest["files"].items():
        source = safe_file(full, name)
        if source.suffix.lower() in _SEQUENCE_SUFFIXES:
            continue
        output = target / name
        if _copy_and_sha256(source, output) != sha:
            raise BundleError("full refinement payload changed before light derivation")
        copied_hashes[name] = sha
    fields, rows = read_table(target / "metadata/package.tsv")
    rows[0]["package_mode"] = "no_fasta"
    write_table(target / "metadata/package.tsv", fields, rows)
    copied_hashes.pop("metadata/package.tsv", None)
    app = json.loads((target / "metadata/grt_app_manifest.json").read_text())
    app.update(package_kind="no_fasta", fasta_available=False)
    write_json(target / "metadata/grt_app_manifest.json", app)
    copied_hashes.pop("metadata/grt_app_manifest.json", None)
    manifest["package_mode"] = "light"
    seal_manifest(target, manifest, known_hashes=copied_hashes)
    return manifest
