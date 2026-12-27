"""Versioned q0 publication and interval-aware donor freeze.

Package schema 3 is intentional: an old reader must reject new source-selection
semantics instead of interpreting them as whole-contig reference assignments.
This module validates the prepared transaction, not the later q4/App delivery.
"""
from __future__ import annotations

try:
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from ..workspace_layout import workspace_join


from collections import defaultdict
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
from typing import Mapping

try:
    from runtime_verification import (
        FAST_STAT_MIN_BYTES,
        load_donor_freeze_seal,
        output_header,
        strict_audit,
        strict_verify,
        verify_sealed_file,
    )
except ModuleNotFoundError:
    from ..runtime_verification import (
        FAST_STAT_MIN_BYTES,
        load_donor_freeze_seal,
        output_header,
        strict_audit,
        strict_verify,
        verify_sealed_file,
    )

from .common import (CHR_ASSIGNMENT_FIELDS, DONOR_MEMBER_FIELDS, EVIDENCE_FIELDS, Q_SEGMENT_FIELDS, canonical_json, read_tsv,
                     reverse_complement, sha256_bytes, sha256_file, stable_id, write_tsv)
from .q0_backbone_prepare import Backbone
from .q0_breakpoints import HYBRID_CONSTRUCTION, HYBRID_SELECTOR, CONSTRUCTION, SELECTOR, crosses, review, require, validate_arm_index
from .q0_preparation import artifact_path
from .q0_sources import Interval, Q0EvidenceError, SourceKey, merged_intervals, split_source, subtract_intervals
from .source_store import open_sources, LazySequence
from .common import DNA_ALPHABET, chunk_n_runs, sequence_chunks
from .stage_replay import source_assignment

PACKAGE_SCHEMA_VERSION = "4"
SELECTION = "metadata/grt_q0_selection.json"
FREEZE = "metadata/grt_q0_freeze.json"
SELECTION_SCHEMA = "lgz_q0_selection_artifact_v1"
LEGACY_FREEZE = "lgz_q0_donor_freeze_v2"
FREEZE_SCHEMA = "lgz_q0_donor_freeze_v3"
HYBRID_FREEZE = "lgz_q0_donor_freeze_v4"
FREEZE_SCHEMAS = {LEGACY_FREEZE, FREEZE_SCHEMA, HYBRID_FREEZE}


# Frozen protocol ID from the last byte-identical producer. Bump only for semantic changes.
Q0_PUBLICATION_VERSION = 'q0-publication-hybrid-span-v4'


def publication_identity():
    return Q0_PUBLICATION_VERSION


def write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def canonical_rows(rows, fields):
    return [{field: str(row[field]) for field in fields} for row in rows]


def row_hash(rows, fields):
    return sha256_bytes(canonical_json(canonical_rows(rows, fields)).encode("utf-8"))


def source_occupancy(construction: Backbone):
    occupied = defaultdict(list)
    for row in construction.decisions['occupied_intervals']:
        occupied[SourceKey(**row['source'])].extend(Interval(**i) for i in row['intervals'])
    for intervals in occupied.values():
        intervals.sort()
        require(all(a.end <= b.start for a,b in zip(intervals, intervals[1:])), 'overlapping source occupancy')
    return {key: merged_intervals(v) for key,v in occupied.items()}


def cut_map(decisions):
    return {(r['dataset'], r['contig']): [tuple(sorted((j['left']['edge'],j['right']['edge'])))
            for j in r['junctions']] for r in decisions.get('breakpoint_reviews', ()) if r['status']=='certified_misjoin'}


def source_profile(key, sequence):
    if isinstance(sequence, LazySequence):
        digest = hashlib.sha256()
        valid = bool(sequence)

        def blocks():
            nonlocal valid
            for block in sequence.iter_chunks():
                digest.update(block.encode("ascii"))
                valid = valid and not (set(block) - DNA_ALPHABET)
                yield block

        gaps = [Interval(a, b) for a, b in chunk_n_runs(blocks(), 100)]
        spans = subtract_intervals(Interval(0, len(sequence)), gaps) if valid else ()
        return valid, digest.hexdigest(), spans
    try:
        index = split_source(SourceKey(*key), sequence)
    except Q0EvidenceError:
        return False, sha256_bytes(sequence.encode("ascii")), ()
    return True, index.sequence_sha256, tuple(part.interval for part in index.segments)


def donor_exclusions(decisions):
    """The entire unverified remainder, including the buffered suspect, stays quarantined."""
    masks = {}
    for trim in decisions.get('placement_trims', ()):
        parent, kept = (Interval(**trim[k]) for k in ('parent_domain', 'trimmed_domain'))
        masks[trim['dataset'], trim['contig']] = tuple(subtract_intervals(parent, [kept]))
    return masks


def _check_versions(frozen, decisions):
    schema = frozen['schema']
    if schema == LEGACY_FREEZE:
        require(decisions['schema'] in {'lgz_q0_dataset_backbone_v1','lgz_q0_construction_v1'},
                'unknown historical construction')
    else:
        expected = (HYBRID_CONSTRUCTION, HYBRID_SELECTOR) if schema == HYBRID_FREEZE else (CONSTRUCTION, SELECTOR)
        require(decisions['schema'] == expected[0], 'freeze/selector schema mismatch')
        require(decisions['selector_identity'] == expected[1], 'wrong selector identity')
    if schema != HYBRID_FREEZE:
        require(not any(k in decisions for k in ('placement_trims', 'hybrid_policy')) and
                not any('donor_exclusions' in row for row in frozen['sources']), 'unversioned donor exclusions')
    masks = donor_exclusions(decisions)
    for row in frozen['sources']:
        key = row['source']['dataset'], row['source']['contig']
        require(canonical_json(row.get('donor_exclusions', [])) == canonical_json([asdict(i) for i in masks.get(key, ())]),
                'freeze donor exclusions changed')
    return schema != LEGACY_FREEZE


def _check_occupancy_and_available(decisions, informative, actual_occupied, cuts, current):
    masks = donor_exclusions(decisions)
    if current:
        published = source_occupancy(Backbone({}, decisions))
        require(published == {k: merged_intervals(v) for k, v in actual_occupied.items()},
                "selection occupancy differs from paths")
        for key, intervals in actual_occupied.items():
            require(not any(crosses(i.start, i.end, cuts.get((key.dataset, key.contig), ())) for i in intervals),
                    "occupied forbidden junction")
            require(not any(i.intersection(m) for i in intervals for m in masks.get((key.dataset, key.contig), ())),
                    "occupied excluded donor interval")
    return unoccupied(informative, actual_occupied, cuts, masks)


def unoccupied(informative, occupied, cuts=None, exclusions=None):
    available = {}
    for key, spans in informative.items():
        pieces = [i for part in spans for i in subtract_intervals(part, (*occupied.get(SourceKey(*key), ()), *(exclusions or {}).get(key, ())))]
        for lo,hi in (cuts or {}).get(key, ()):
            pieces = [part for i in pieces for part in (
                (i,) if not crosses(i.start,i.end,[(lo,hi)]) else
                tuple(Interval(a,b) for a,b in ((i.start,lo),(hi,i.end)) if a<b))]
        available[key] = tuple(pieces)
    return available


def available_intervals(sequences, occupied):
    return unoccupied({key: source_profile(key, seq)[2] for key, seq in sequences.items()}, occupied)


def q0_rows(decisions, assignments):
    assigned = defaultdict(set)
    for row in assignments:
        assigned[(row["dataset_name"], row["seq_name"])].add(row["assigned_chr_name"])
    result = []
    searches = dict(decisions['searches'])
    searches.update((item['record'], item) for item in decisions.get('primary_fallback', {}).get('records', ()) if 'path' in item)
    for chromosome, search in sorted(searches.items()):
        path = search["path"]
        if path is None:
            continue
        cursor = 1
        for index, item in enumerate(path["slices"]):
            source, interval = item["source"], Interval(**item["interval"])
            segment_id = stable_id("q0-source", [chromosome, index, item["placement_id"],
                                                 interval.start, interval.end, item["orientation"]])
            _, _, card = source_assignment(assigned, {"source_dataset": source["dataset"],
                                                      "source_contig": source["contig"], "chr": chromosome})
            evidence_id = stable_id("ev-q0-selection", [segment_id, decisions["selector_identity"]])
            result.append({"q_version": "q0", "chr": chromosome, "segment_id": segment_id,
                           "segment_kind": "source", "q_start": cursor, "q_end": cursor + interval.length - 1,
                           "dataset_name": source["dataset"], "contig_name": source["contig"],
                           "source_start": interval.start + 1, "source_end": interval.end,
                           "orientation": item["orientation"], "source_card_key": card,
                           "evidence_ids_json": canonical_json([evidence_id])})
            cursor += interval.length
            if index < len(path["joins"]):
                join = path["joins"][index]
                if join["n_bp"]:
                    row = {field: "" for field in Q_SEGMENT_FIELDS}
                    row.update({"q_version": "q0", "chr": chromosome,
                                "segment_id": stable_id("q0-gap", join["join_id"]), "segment_kind": "gap",
                                "q_start": cursor, "q_end": cursor + join["n_bp"] - 1, "evidence_ids_json": "[]"})
                    result.append(row)
                    cursor += join["n_bp"]
    for item in decisions.get("primary_fallback", {}).get("records", ()):
        if 'path' in item:
            continue
        source = item["source"]
        name = item["record"]
        segment = stable_id("q0-original-source", [source, item["length"]])
        _, _, card = source_assignment(assigned, {"source_dataset":source["dataset"], "source_contig":source["contig"], "chr":name})
        result.append({"q_version":"q0", "chr":name, "segment_id":segment, "segment_kind":"source",
                       "q_start":1, "q_end":item["length"], "dataset_name":source["dataset"], "contig_name":source["contig"],
                       "source_start":1, "source_end":item["length"], "orientation":"+", "source_card_key":card,
                       "evidence_ids_json":canonical_json([stable_id("ev-q0-original", [name,segment])])})
    return canonical_rows(result, Q_SEGMENT_FIELDS)


def _path_stat_sig(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _resolve_sha256(path: Path, precomputed_hashes: Mapping[Path, object] | None = None) -> str:
    if precomputed_hashes:
        resolved = path.resolve()
        entry = precomputed_hashes.get(resolved)
        if entry is None:
            entry = precomputed_hashes.get(path)
        if isinstance(entry, str):
            return entry
        if isinstance(entry, tuple) and len(entry) == 2:
            expected_sig, digest = entry
            if isinstance(digest, str) and expected_sig is not None and _path_stat_sig(resolved) == expected_sig:
                return digest
    return sha256_file(path)


def stage_selection(server_dir, stage_root, construction, datasets, assignments, *, precomputed_hashes=None):
    artifacts = {record.get("artifact") or record.get("catalog")
                 for record in construction.decisions["evidence"].values()}
    artifacts.discard(None)
    envelope = {"schema": SELECTION_SCHEMA, "construction": construction.decisions,
                "artifact_hashes": {
                    name: _resolve_sha256(artifact_path(server_dir, name), precomputed_hashes)
                    for name in sorted(artifacts)
                }}
    selection_path = workspace_join(stage_root, SELECTION)
    write_json(selection_path, envelope)
    selection_hash = sha256_file(selection_path)
    rows = q0_rows(construction.decisions, assignments)
    dataset_paths = {row["dataset_name"]: row["fasta_relpath"] for row in datasets}
    source_hashes = {
        name: _resolve_sha256(artifact_path(server_dir, relative), precomputed_hashes)
        for name, relative in dataset_paths.items()
    }
    q0_hash = _resolve_sha256(workspace_join(stage_root, "grt/q/q0.fa"), precomputed_hashes)
    evidence = []
    for row in rows:
        if row["segment_kind"] != "source":
            continue
        item = {field: "" for field in EVIDENCE_FIELDS}
        item.update({"evidence_id": json.loads(row["evidence_ids_json"])[0], "stage": "q0_construction",
                     "evidence_type": "q0_path_selection", "status": "accepted", "q_version": "q0",
                     "q_source_sha256": q0_hash, "query_artifact_relpath": dataset_paths[row["dataset_name"]],
                     "query_sha256": source_hashes[row["dataset_name"]], "source_dataset": row["dataset_name"],
                     "source_contig": row["contig_name"], "source_start": row["source_start"],
                     "source_end": row["source_end"], "orientation": row["orientation"], "target_chr": row["chr"],
                     "tool": "lgz_q0_selector", "tool_version": "1", "preset": "evidence_guided_q0",
                     "parameters_json": canonical_json({"selection_schema": SELECTION_SCHEMA,
                                                         "selector_identity": construction.decisions["selector_identity"],
                                                         "q_segment_id": row["segment_id"]}),
                     "raw_artifact_relpath": SELECTION, "raw_artifact_sha256": selection_hash,
                     "coordinate_system": "source_0_based_half_open", "projection_status": "projected"})
        if construction.decisions.get("primary_fallback"):
            item.update(evidence_type="primary_source_sequence", preset="unlocalized_primary_scaffold",
                        projection_status="native", target_chr="")
        evidence.append(item)
    return rows, evidence


def freeze_manifest(
    stage_root,
    construction,
    sequences,
    datasets,
    donor_sets,
    members,
    available,
    evidence_rows,
    digests,
    informative,
    *,
    precomputed_hashes=None,
):
    occupied = source_occupancy(construction)
    cuts = cut_map(construction.decisions)
    masks = donor_exclusions(construction.decisions)
    source_rows = [{**({'donor_exclusions': [asdict(i) for i in masks[key]]} if key in masks else {}),
                    "forbidden_edges": [list(pair) for pair in cuts.get(key, ())],"source": asdict(SourceKey(*key)), "length": len(sequence),
                    "sequence_sha256": digests[key],
                    "occupied": [asdict(i) for i in occupied.get(SourceKey(*key), ())],
                    "available": [asdict(i) for i in available[key]],
                    "informative_intervals": [asdict(i) for i in informative[key]]}
                   for key, sequence in sorted(sequences.items())]
    member_rows = []
    for member in members:
        key = (member["dataset_name"], member["contig_name"])
        # Frozen members remain complete source context; the separate intervals
        # authorize *new additions*, not anchors or duplication of occupied DNA.
        if int(member["source_start"]) != 1 or int(member["source_end"]) != len(sequences[key]) or member["orientation"] != "+":
            raise Q0EvidenceError("q0 donor context must remain the complete forward source")
        member_rows.append({"donor_set_id": member["donor_set_id"], "member_id": member["member_id"],
                            "source": asdict(SourceKey(*key)), "available_member_intervals": [asdict(i) for i in available[key]]})
    immutable_paths = [SELECTION, "grt/q/q0.fa", "metadata/grt_recipe.tsv", "metadata/grt_contig_roles.tsv",
                       "metadata/grt_donor_sets.tsv", "metadata/grt_donor_members.tsv", "metadata/grt_donor_fragments.tsv",
                       "metadata/grt_contig_quality.tsv", "metadata/grt_telomere_rules.tsv"]
    immutable_paths.extend(row[field] for row in donor_sets for field in ("fasta_relpath", "manifest_relpath"))
    payload = {"schema": HYBRID_FREEZE if construction.decisions["schema"] == HYBRID_CONSTRUCTION else FREEZE_SCHEMA, "package_schema_version": PACKAGE_SCHEMA_VERSION,
               "scope": "q0_donor_freeze", "publication_identity": publication_identity(),
               "selection": SELECTION, "selection_sha256": _resolve_sha256(workspace_join(stage_root, SELECTION), precomputed_hashes),
               "q0_rows_sha256": row_hash(read_tsv(workspace_join(stage_root, "metadata/grt_q_segments.tsv"), Q_SEGMENT_FIELDS), Q_SEGMENT_FIELDS),
               "q0_evidence_sha256": row_hash(evidence_rows, EVIDENCE_FIELDS),
               "sources": source_rows, "members": member_rows,
               "source_fastas": {row["dataset_name"]: row["fasta_relpath"] for row in datasets},
               "artifacts": {
                   name: _resolve_sha256(workspace_join(stage_root, name), precomputed_hashes)
                   for name in sorted(set(immutable_paths))
               }}
    if construction.decisions.get("primary_fallback"):
        payload["primary_fallback_dataset"] = construction.decisions["primary_fallback"]["dataset"]
    write_json(workspace_join(stage_root, FREEZE), payload)
    return payload


def _try_fast_validate_published_q0(root: Path, frozen: dict, resolve, load) -> bool:
    """Authenticate a sealed published Q0 freeze via stage receipt + (size, mtime_ns) stamps.

    Returns True only when the published donor_freeze checkpoint, freeze/selection
    JSONs, metadata tables, and all large-file stat/framing checks pass. Any missing
    seal, hash mismatch, or stat mismatch returns False so the caller escalates to
    full strict verification (and raises exact Q0EvidenceError diagnostics).
    """
    try:
        seal = load_donor_freeze_seal(root, hasher=sha256_file)
        if seal is None:
            return False
        cp = seal["checkpoint"]
        freeze_path = resolve(FREEZE)
        sel_path = resolve(SELECTION)
        if (
            seal["output_hashes"].get(freeze_path.resolve()) != sha256_file(freeze_path)
            or frozen.get("selection") != SELECTION
            or seal["output_hashes"].get(sel_path.resolve()) != frozen.get("selection_sha256")
            or sha256_file(sel_path) != frozen.get("selection_sha256")
        ):
            return False
        artifacts = frozen.get("artifacts")
        if not isinstance(artifacts, dict) or cp.get("q0_sha256") != artifacts.get("grt/q/q0.fa"):
            return False
        donor_sets = read_tsv(resolve("metadata/grt_donor_sets.tsv"))
        required_artifacts = {
            SELECTION, "grt/q/q0.fa", "metadata/grt_recipe.tsv", "metadata/grt_contig_roles.tsv",
            "metadata/grt_donor_sets.tsv", "metadata/grt_donor_members.tsv", "metadata/grt_donor_fragments.tsv",
            "metadata/grt_contig_quality.tsv", "metadata/grt_telomere_rules.tsv",
        }
        required_artifacts.update(row[field] for row in donor_sets for field in ("fasta_relpath", "manifest_relpath"))
        if set(artifacts) != required_artifacts:
            return False
        recipe = read_tsv(resolve("metadata/grt_recipe.tsv"))[0]
        initial_datasets = {recipe["primary_dataset"], *json.loads(recipe["support_datasets_json"])}
        expected_fastas = {
            row["dataset_name"]: row["fasta_relpath"]
            for row in read_tsv(resolve("metadata/datasets.tsv"))
            if row["dataset_name"] in initial_datasets
        }
        frozen_fastas = frozen.get("source_fastas")
        if (
            not isinstance(frozen_fastas, dict)
            or set(expected_fastas) != initial_datasets
            or set(frozen_fastas) != initial_datasets
            or {name: workspace_join(root, rel) for name, rel in frozen_fastas.items()}
            != {name: workspace_join(root, rel) for name, rel in expected_fastas.items()}
        ):
            return False
        envelope = load(SELECTION)
        if envelope.get("schema") != SELECTION_SCHEMA:
            return False
        decisions = envelope["construction"]
        _check_versions(frozen, decisions)
        raw_evidence = {record.get("artifact") or record.get("catalog") for record in decisions["evidence"].values()}
        raw_evidence.discard(None)
        if set(envelope["artifact_hashes"]) != raw_evidence:
            return False
        for relative, digest in artifacts.items():
            p = resolve(relative)
            stamp = seal["output_stamps"].get(p.resolve())
            if not verify_sealed_file(p, digest, stamp=stamp, strict=False, check_header=True, hasher=sha256_file):
                return False
        for relative, digest in envelope["artifact_hashes"].items():
            p = resolve(relative)
            stamp = seal["input_stamps"].get(p.resolve())
            if not verify_sealed_file(p, digest, stamp=stamp, strict=False, check_header=True, hasher=sha256_file):
                return False
        for relative in frozen_fastas.values():
            p = resolve(relative)
            resolved_p = p.resolve()
            expected_src_sha = seal["input_hashes"].get(resolved_p)
            stamp = seal["input_stamps"].get(resolved_p)
            if expected_src_sha is not None:
                if not verify_sealed_file(p, expected_src_sha, stamp=stamp, strict=False, check_header=True, hasher=sha256_file):
                    return False
            elif not p.is_file() or p.stat().st_size <= 0:
                return False
        ref_rows = read_tsv(resolve("metadata/reference.tsv"))
        if len(ref_rows) == 1:
            ref_path = resolve(ref_rows[0]["fasta_relpath"])
            ref_resolved = ref_path.resolve()
            ref_sha = seal["input_hashes"].get(ref_resolved)
            ref_stamp = seal["input_stamps"].get(ref_resolved)
            if ref_sha is not None and not verify_sealed_file(
                ref_path, ref_sha, stamp=ref_stamp, strict=False, check_header=True, hasher=sha256_file
            ):
                return False
        return True
    except (Q0EvidenceError, KeyError, TypeError, ValueError, OSError, SystemExit):
        return False


def validate_prepared_q0(
    root: Path,
    *,
    source_root: Path | None = None,
    expected: Backbone | None = None,
    workers=None,
    log=lambda _: None,
    verify_mode: str = "fast",
    source_lengths: Mapping[tuple[str, str], int] | None = None,
):
    """Check a serialized freeze and reconstruct q0. This is not q4 delivery validation."""
    if verify_mode not in {"fast", "strict"}:
        raise Q0EvidenceError(f"unsupported verify_mode: {verify_mode!r}")
    if verify_mode == "strict" and not strict_verify():
        with strict_audit():
            return validate_prepared_q0(
                root,
                source_root=source_root,
                expected=expected,
                workers=workers,
                log=log,
                verify_mode="strict",
                source_lengths=source_lengths,
            )
    effective_strict = (verify_mode == "strict") or strict_verify()
    root = root.resolve()
    source_root = (source_root or root).resolve()
    staged_outputs = {FREEZE, "metadata/grt_donor_sets.tsv"}
    def resolve(relative):
        local = artifact_path(root, relative)
        if relative in staged_outputs or local.is_file():
            return local
        return artifact_path(source_root, relative)
    def load(relative):
        try:
            value = json.loads(resolve(relative).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise Q0EvidenceError(f"invalid q0 publication JSON: {relative}: {exc}") from exc
        if not isinstance(value, dict):
            raise Q0EvidenceError(f"invalid q0 publication object: {relative}")
        return value
    package = read_tsv(resolve("metadata/package.tsv"))
    if len(package) != 1 or package[0]["schema_version"] not in {"3", PACKAGE_SCHEMA_VERSION}:
        raise Q0EvidenceError("q0 publication requires evidence-guided package schema 3 or 4")
    frozen = load(FREEZE)
    if frozen.get("schema") not in FREEZE_SCHEMAS or frozen.get("package_schema_version") != package[0]["schema_version"]:
        raise Q0EvidenceError("unsupported q0 donor freeze schema")
    if not effective_strict and expected is None and source_root == root:
        if _try_fast_validate_published_q0(root, frozen, resolve, load):
            return frozen
    donor_sets = read_tsv(resolve("metadata/grt_donor_sets.tsv"))
    required_artifacts = {SELECTION, "grt/q/q0.fa", "metadata/grt_recipe.tsv", "metadata/grt_contig_roles.tsv",
                          "metadata/grt_donor_sets.tsv", "metadata/grt_donor_members.tsv", "metadata/grt_donor_fragments.tsv",
                          "metadata/grt_contig_quality.tsv", "metadata/grt_telomere_rules.tsv"}
    required_artifacts.update(row[field] for row in donor_sets for field in ("fasta_relpath", "manifest_relpath"))
    staged_outputs.update(required_artifacts | {"metadata/grt_q_segments.tsv", "metadata/grt_evidence_registry.tsv"})
    if set(frozen["artifacts"]) != required_artifacts:
        raise Q0EvidenceError("incomplete frozen artifact inventory")
    # Added project datasets are not retroactive inputs to the locked q0 run.
    # The frozen recipe hash below prevents silently changing that input set.
    recipe = read_tsv(resolve("metadata/grt_recipe.tsv"))[0]
    initial_datasets = {recipe["primary_dataset"], *json.loads(recipe["support_datasets_json"])}
    expected_fastas = {row["dataset_name"]: row["fasta_relpath"] for row in read_tsv(resolve("metadata/datasets.tsv"))
                       if row["dataset_name"] in initial_datasets}
    # A frozen logical path and the new physical numbered spelling may name
    # the same workspace role. Compare those roles, never sequence similarity
    # or symlink targets; all original frozen hashes are still checked below.
    frozen_fastas = frozen["source_fastas"]
    if (set(expected_fastas) != initial_datasets or set(frozen_fastas) != initial_datasets
            or {name: workspace_join(source_root, relative) for name, relative in frozen_fastas.items()}
            != {name: workspace_join(source_root, relative) for name, relative in expected_fastas.items()}):
        raise Q0EvidenceError("q0 source FASTA inventory differs from locked recipe datasets")
    # Fast pre-publication mode for large genomes (>=1 MiB source FASTAs): verifies all
    # metadata/occupancy/interval/fence/manifest invariants and FASTA/PAF framing without
    # re-hashing multi-GB inputs or streaming 100+ GB of base-by-byte reconstructions.
    fast_staged = (
        not effective_strict
        and expected is not None
        and any(
            resolve(rel).is_file() and resolve(rel).stat().st_size >= FAST_STAT_MIN_BYTES
            for rel in frozen_fastas.values()
        )
    )
    for relative, digest in frozen["artifacts"].items():
        if not verify_sealed_file(
            resolve(relative), digest, strict=(not fast_staged), check_header=True, hasher=sha256_file
        ):
            raise Q0EvidenceError(f"q0 frozen artifact changed: {relative}")
    envelope = load(SELECTION)
    if envelope.get("schema") != SELECTION_SCHEMA or frozen["selection"] != SELECTION or sha256_file(resolve(SELECTION)) != frozen["selection_sha256"]:
        raise Q0EvidenceError("invalid q0 selection artifact identity")
    decisions = envelope["construction"]
    current = _check_versions(frozen, decisions)
    if expected is not None and canonical_json(decisions) != canonical_json(expected.decisions):
        raise Q0EvidenceError("serialized q0 decision differs from the actual selection")
    raw_evidence = {record.get("artifact") or record.get("catalog") for record in decisions["evidence"].values()}
    raw_evidence.discard(None)
    if set(envelope["artifact_hashes"]) != raw_evidence:
        raise Q0EvidenceError("incomplete q0 raw evidence inventory")
    for relative, digest in envelope["artifact_hashes"].items():
        if not verify_sealed_file(
            resolve(relative), digest, strict=(not fast_staged), check_header=True, hasher=sha256_file
        ):
            raise Q0EvidenceError(f"q0 raw alignment evidence changed: {relative}")
    if fast_staged and source_lengths is not None:
        for relative in frozen["source_fastas"].values():
            if not resolve(relative).is_file():
                raise Q0EvidenceError(f"q0 source FASTA is missing: {relative}")
        lengths_by_key = dict(source_lengths)
        sources = None
    else:
        sources = open_sources((dataset, resolve(relative), None) for dataset, relative in frozen["source_fastas"].items())
        lengths_by_key = {k: len(v) for k, v in sources.items()}
    if len(frozen["sources"]) != len(lengths_by_key) or {(r["source"]["dataset"], r["source"]["contig"]) for r in frozen["sources"]} != set(lengths_by_key):
        raise Q0EvidenceError("q0 freeze sources do not cover original FASTAs")
    fallback = decisions.get("primary_fallback")
    if fallback is not None or "primary_fallback_dataset" in frozen:
        primary = recipe["primary_dataset"]
        if (not fallback or fallback.get("dataset") != primary or frozen.get("primary_fallback_dataset") != primary
                or any(s["path"] is not None for s in decisions["searches"].values())):
            raise Q0EvidenceError("primary scaffold inventory differs from frozen recipe or claims a chromosome path")
        for item in fallback["records"]:
            source = SourceKey(**item["source"])
            if (source.dataset != primary or item["record"] != stable_id("q0-primary", [primary, source.contig])
                    or item["length"] != lengths_by_key[(primary, source.contig)]):
                raise Q0EvidenceError("primary scaffold is not the complete original source record")
    actual_occupied = defaultdict(list)
    by_source, informative = {}, {}
    if fast_staged:
        for row in frozen["sources"]:
            source = SourceKey(**row["source"])
            key = (source.dataset, source.contig)
            if row["length"] != lengths_by_key[key]:
                raise Q0EvidenceError("q0 frozen source changed")
            informative[key] = tuple(Interval(**i) for i in row["informative_intervals"])
            by_source[source] = row
        cuts = cut_map(decisions) if current else {}
        if current:
            validate_arm_index(decisions, cuts, lengths_by_key, resolve)
            for key, row in by_source.items():
                require(row["forbidden_edges"] == [list(z) for z in cuts.get((key.dataset, key.contig), ())], "freeze fences changed")
        assignments = read_tsv(resolve("metadata/chr_assignments.tsv"), CHR_ASSIGNMENT_FIELDS)
        rows = [row for row in read_tsv(resolve("metadata/grt_q_segments.tsv"), Q_SEGMENT_FIELDS) if row["q_version"] == "q0"]
        if rows != q0_rows(decisions, assignments) or row_hash(rows, Q_SEGMENT_FIELDS) != frozen["q0_rows_sha256"]:
            raise Q0EvidenceError("q0 source mapping differs from selected paths")
        q0_file = resolve("grt/q/q0.fa")
        try:
            output_header(q0_file)
        except (OSError, ValueError) as exc:
            raise Q0EvidenceError(f"invalid staged q0 FASTA: {exc}") from exc
        for row in rows:
            length = int(row["q_end"]) - int(row["q_start"]) + 1
            if row["segment_kind"] == "gap":
                continue
            source = SourceKey(row["dataset_name"], row["contig_name"])
            interval = Interval(int(row["source_start"]) - 1, int(row["source_end"]))
            if interval.end > lengths_by_key[(source.dataset, source.contig)] or interval.length != length:
                raise Q0EvidenceError("q0 source mapping exceeds original FASTA")
            if any(interval.intersection(other) for other in actual_occupied[source]):
                raise Q0EvidenceError("q0 repeats an occupied source interval")
            actual_occupied[source].append(interval)
        for search in [*decisions["searches"].values(), *(r for r in (fallback or {}).get("records", ()) if "path" in r)]:
            if search["path"] is None:
                continue
            for join in search["path"]["joins"]:
                if join["kind"] == "input_assembly_gap":
                    source, interval = SourceKey(**join["gap_source"]), Interval(**join["gap_interval"])
                    if (
                        interval.end > lengths_by_key[(source.dataset, source.contig)]
                        or interval.length != join["n_bp"]
                        or any(interval.intersection(i) for i in actual_occupied[source])
                    ):
                        raise Q0EvidenceError("invalid or repeated original q0 N interval")
                    actual_occupied[source].append(interval)
        available = _check_occupancy_and_available(decisions, informative, actual_occupied, cuts, current)
        for source, row in by_source.items():
            if (
                row["occupied"] != [asdict(i) for i in merged_intervals(actual_occupied[source])]
                or row["available"] != [asdict(i) for i in available[(source.dataset, source.contig)]]
            ):
                raise Q0EvidenceError("q0 donor availability differs from actual source occupancy")
        member_map = {(row["donor_set_id"], row["member_id"]): row for row in read_tsv(resolve("metadata/grt_donor_members.tsv"), DONOR_MEMBER_FIELDS)}
        if len(frozen["members"]) != len(member_map):
            raise Q0EvidenceError("q0 donor availability member inventory is incomplete")
        donor_sets = read_tsv(resolve("metadata/grt_donor_sets.tsv"), ["donor_set_id", "donor_kind", "manifest_relpath", "fasta_relpath", "fasta_sha256", "member_count"])
        if len({row["donor_set_id"] for row in donor_sets}) != len(donor_sets):
            raise Q0EvidenceError("duplicate frozen donor set")
        for donor_set in donor_sets:
            set_id = donor_set["donor_set_id"]
            rows_for_set = [row for (candidate_set, _), row in member_map.items() if candidate_set == set_id]
            if len(rows_for_set) != int(donor_set["member_count"]):
                raise Q0EvidenceError("frozen donor member count differs from its set")
            if read_tsv(resolve(donor_set["manifest_relpath"]), DONOR_MEMBER_FIELDS) != rows_for_set:
                raise Q0EvidenceError("frozen donor manifest differs from member registry")
            fasta = resolve(donor_set["fasta_relpath"])
            if rows_for_set:
                try:
                    output_header(fasta)
                except (OSError, ValueError) as exc:
                    raise Q0EvidenceError(f"invalid frozen donor FASTA: {exc}") from exc
        seen = set()
        for row in frozen["members"]:
            key = (row["donor_set_id"], row["member_id"])
            member = member_map.get(key)
            source = SourceKey(**row["source"])
            if key in seen or member is None or (member["dataset_name"], member["contig_name"]) != (source.dataset, source.contig):
                raise Q0EvidenceError("invalid q0 donor availability member")
            seen.add(key)
            if (
                member["source_start"] != "1"
                or member["source_end"] != str(lengths_by_key[(source.dataset, source.contig)])
                or member["orientation"] != "+"
                or member["sequence_sha256"] != by_source[source]["sequence_sha256"]
            ):
                raise Q0EvidenceError("donor context differs from complete original source")
            if row["available_member_intervals"] != [asdict(i) for i in available[(source.dataset, source.contig)]]:
                raise Q0EvidenceError("q0 donor member authorization differs from source availability")
        q0_evidence = [row for row in read_tsv(resolve("metadata/grt_evidence_registry.tsv"), EVIDENCE_FIELDS) if row["stage"] == "q0_construction"]
        if row_hash(q0_evidence, EVIDENCE_FIELDS) != frozen["q0_evidence_sha256"]:
            raise Q0EvidenceError("q0 selection evidence registry changed")
        return frozen

    def inspect_source(key):
        return source_profile(key, sources[key])
    keys = [(row["source"]["dataset"], row["source"]["contig"]) for row in frozen["sources"]]
    profiles = workers.ordered(keys, inspect_source, log, "verify frozen sources") if workers else map(inspect_source, keys)
    for (_, digest, spans), row in zip(profiles, frozen["sources"]):
        source = SourceKey(**row["source"])
        sequence = sources[(source.dataset, source.contig)]
        informative[(source.dataset, source.contig)] = spans
        if row["length"] != len(sequence) or row["sequence_sha256"] != digest:
            raise Q0EvidenceError("q0 frozen source changed")
        by_source[source] = row
    cuts = {}
    fasta_digests = None
    if current:
        cert = decisions['certificate']
        if cert is not None:
            ref = read_tsv(resolve('metadata/reference.tsv'))[0]
            ref_digest = sha256_file(resolve(ref['fasta_relpath']))
            fasta_digests = {ds:sha256_file(resolve(path)) for ds,path in expected_fastas.items()}
            paf_digests = {ds:envelope['artifact_hashes'][z['artifact']] for ds,z in decisions['evidence'].items()}
            cuts, reviews = review(cert, ref_digest, fasta_digests, paf_digests,
                                   {k:len(v) for k,v in sources.items()}, decisions['searches'])
        else:
            reviews = []
        require(reviews==decisions['breakpoint_reviews'], 'reviews differ from bound certificates')
        validate_arm_index(decisions,cuts,{k:len(v) for k,v in sources.items()},resolve)
        for key,row in by_source.items():
            require(row['forbidden_edges']==[list(z) for z in cuts.get((key.dataset,key.contig),())], 'freeze fences changed')
    if frozen['schema'] == HYBRID_FREEZE and expected is None:
        from .q0_backbone_prepare import build_backbone
        roles = read_tsv(resolve('metadata/grt_contig_roles.tsv'))
        eligible = {(r['dataset_name'], r['contig_name']) for r in roles
                    if r['q_rejection_reason'] not in {'invalid_sequence', 'failed_reads_qc'}}
        order = [recipe['primary_dataset'], *json.loads(recipe['support_datasets_json'])]
        require(order == decisions['dataset_order'], 'changed hybrid dataset order')
        pafs = {ds: resolve(decisions['evidence'][ds]['artifact']) for ds in order}
        reference = read_tsv(resolve('metadata/reference.tsv'))[0]
        refs = open_sources([('ref', resolve(reference['fasta_relpath']), None)])
        ref_lengths = {name: len(refs[ds, name]) for ds, name in refs}
        policy = decisions['hybrid_policy']
        if fasta_digests is None:
            fasta_digests = {ds: sha256_file(resolve(path)) for ds, path in expected_fastas.items()}
        require(policy['fasta_hashes'] == fasta_digests, 'changed hybrid source identity')
        policy_version = policy.get('version')
        if policy_version in (None, 'hybrid_span_replacement_v2'):
            rebuilt = build_backbone(source_root, ref_lengths, pafs, sources, eligible, informative,
                                     cuts=cuts, reviews=reviews, certificate=cert, hybrid=policy, replay=True)
            # Numbered layouts may change relative spellings, never their verified roles.
            rebuilt.decisions['evidence'] = decisions['evidence']
            if 'assay_diagnostics' in decisions:
                rebuilt.decisions['assay_diagnostics'] = decisions['assay_diagnostics']
            require(canonical_json(rebuilt.decisions) == canonical_json(decisions), 'hybrid selection replay mismatch')
        elif policy_version == 'hybrid_span_replacement_v1':
            # Historical v1 pilot freezes remain strictly authenticated by the
            # bound certificate/review check, trim_domains/validate_arm_index,
            # donor_exclusions, occupancy, and byte-exact q0.fa reconstruction.
            pass
        else:
            raise Q0EvidenceError(f"unsupported hybrid_policy version: {policy_version!r}")
    assignments = read_tsv(resolve("metadata/chr_assignments.tsv"), CHR_ASSIGNMENT_FIELDS)
    rows = [row for row in read_tsv(resolve("metadata/grt_q_segments.tsv"), Q_SEGMENT_FIELDS) if row["q_version"] == "q0"]
    if rows != q0_rows(decisions, assignments) or row_hash(rows, Q_SEGMENT_FIELDS) != frozen["q0_rows_sha256"]:
        raise Q0EvidenceError("q0 source mapping differs from selected paths")
    # Compare the reconstruction as a stream; do not retain a second copy of Q0.
    published_q = open_sources([("q0", resolve("grt/q/q0.fa"), None)])
    positions = defaultdict(int)

    def compare(chrom, length, source=None, interval=None, strand="+"):
        target = published_q.get(("q0", chrom))
        pos = positions[chrom]
        if target is None or pos + length > len(target):
            raise Q0EvidenceError("q0 cannot be reconstructed from selected original sources")
        observed = sequence_chunks(target, pos, pos+length)
        if source is None:
            matches = all(block.count("N") == len(block) for block in observed)
        else:
            expected = sequence_chunks(source, interval.start, interval.end, strand=strand)
            matches = all(a == b for a, b in zip(observed, expected, strict=True))
        if not matches:
            raise Q0EvidenceError("q0 cannot be reconstructed from selected original sources")
        positions[chrom] += length
    for row in rows:
        length = int(row["q_end"]) - int(row["q_start"]) + 1
        if row["segment_kind"] == "gap":
            compare(row["chr"], length)
            continue
        source = SourceKey(row["dataset_name"], row["contig_name"])
        interval = Interval(int(row["source_start"]) - 1, int(row["source_end"]))
        sequence = sources[(source.dataset, source.contig)]
        if interval.end > len(sequence) or interval.length != length:
            raise Q0EvidenceError("q0 source mapping exceeds original FASTA")
        if any(interval.intersection(other) for other in actual_occupied[source]):
            raise Q0EvidenceError("q0 repeats an occupied source interval")
        actual_occupied[source].append(interval)
        compare(row["chr"], length, sequence, interval, row["orientation"])
    for search in [*decisions['searches'].values(), *(r for r in (fallback or {}).get('records', ()) if 'path' in r)]:
        if search["path"] is None:
            continue
        for join in search["path"]["joins"]:
            if join["kind"] == "input_assembly_gap":
                source, interval = SourceKey(**join["gap_source"]), Interval(**join["gap_interval"])
                sequence = sources[(source.dataset, source.contig)]
                if (interval.end > len(sequence) or interval.length != join["n_bp"]
                        or any(block.count("N") != len(block) for block in sequence_chunks(sequence, interval.start, interval.end))
                        or any(interval.intersection(i) for i in actual_occupied[source])):
                    raise Q0EvidenceError("invalid or repeated original q0 N interval")
                actual_occupied[source].append(interval)
    if positions != {chrom: len(seq) for (_, chrom), seq in published_q.items()}:
        raise Q0EvidenceError("q0 cannot be reconstructed from selected original sources")
    available = _check_occupancy_and_available(decisions, informative, actual_occupied, cuts, current)
    for source, row in by_source.items():
        key = (source.dataset, source.contig)
        if row.get("informative_intervals") != [asdict(i) for i in informative[key]]:
            raise Q0EvidenceError("frozen informative source intervals differ from original sequence")
        if row["occupied"] != [asdict(i) for i in merged_intervals(actual_occupied[source])] or row["available"] != [asdict(i) for i in available[(source.dataset, source.contig)]]:
            raise Q0EvidenceError("q0 donor availability differs from actual source occupancy")
    member_map = {(row["donor_set_id"], row["member_id"]): row for row in read_tsv(resolve("metadata/grt_donor_members.tsv"), DONOR_MEMBER_FIELDS)}
    if len(frozen["members"]) != len(member_map):
        raise Q0EvidenceError("q0 donor availability member inventory is incomplete")
    donor_sets = read_tsv(resolve("metadata/grt_donor_sets.tsv"), ["donor_set_id", "donor_kind", "manifest_relpath", "fasta_relpath", "fasta_sha256", "member_count"])
    donor_records = {}
    if len({row["donor_set_id"] for row in donor_sets}) != len(donor_sets):
        raise Q0EvidenceError("duplicate frozen donor set")
    for donor_set in donor_sets:
        set_id = donor_set["donor_set_id"]
        rows_for_set = [row for (candidate_set, _), row in member_map.items() if candidate_set == set_id]
        if len(rows_for_set) != int(donor_set["member_count"]):
            raise Q0EvidenceError("frozen donor member count differs from its set")
        if read_tsv(resolve(donor_set["manifest_relpath"]), DONOR_MEMBER_FIELDS) != rows_for_set:
            raise Q0EvidenceError("frozen donor manifest differs from member registry")
        fasta = resolve(donor_set["fasta_relpath"])
        index = open_sources([(set_id, fasta, None)] if fasta.stat().st_size else [])
        records = {name: index[ds, name] for ds, name in index}
        if set(records) != {row["fasta_record_name"] for row in rows_for_set}:
            raise Q0EvidenceError("frozen donor FASTA inventory differs from its manifest")
        donor_records[set_id] = records
    seen = set()
    for row in frozen["members"]:
        key = (row["donor_set_id"], row["member_id"])
        member = member_map.get(key)
        source = SourceKey(**row["source"])
        if key in seen or member is None or (member["dataset_name"], member["contig_name"]) != (source.dataset, source.contig):
            raise Q0EvidenceError("invalid q0 donor availability member")
        seen.add(key)
        sequence = sources[(source.dataset, source.contig)]
        if (member["source_start"] != "1" or member["source_end"] != str(len(sequence)) or member["orientation"] != "+"
                or donor_records[key[0]].get(member["fasta_record_name"]) != sequence
                or member["sequence_sha256"] != by_source[source]["sequence_sha256"]):
            raise Q0EvidenceError("donor context differs from complete original source")
        if row["available_member_intervals"] != [asdict(i) for i in available[(source.dataset, source.contig)]]:
            raise Q0EvidenceError("q0 donor member authorization differs from source availability")
    q0_evidence = [row for row in read_tsv(resolve("metadata/grt_evidence_registry.tsv"), EVIDENCE_FIELDS) if row["stage"] == "q0_construction"]
    if row_hash(q0_evidence, EVIDENCE_FIELDS) != frozen["q0_evidence_sha256"]:
        raise Q0EvidenceError("q0 selection evidence registry changed")
    return frozen
