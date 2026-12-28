import csv
import json
try:
    from workspace_layout import LayoutError, WorkspaceLayout
except ModuleNotFoundError:
    from ...workspace_layout import LayoutError, WorkspaceLayout
from collections import Counter, defaultdict
from pathlib import Path

from .artifacts import *
from .cross_reference import *
from .errors import *
from .final_path import *
from .schema import *
from .tables import *
from .validation_pass import ValidationPass, signature
from .step1_ledger import (checked_candidates, current_decision_policy, historical_splice_policy,
                           previous_decision_policy, validate_step1_ledger, validate_step2_receipt)


def validate_mummer_projection(bundle_root, row, evidence_parameters, mummer_maps, cached_validate_artifact):
    evidence_id = row['evidence_id']
    raw = Path(row['raw_artifact_relpath'])
    projection = evidence_parameters.get('mummer_window_projection')
    # Legacy full wrappers have no map. A direct/mixed wrapper must
    # never quietly lose its per-row binding during publication.
    neighbor = bundle_path(bundle_root, str(raw), 'MUMmer coords').with_name('screen_windows.json')
    if projection is not None or neighbor.is_file():
        if not isinstance(projection, dict):
            fail('INVALID_VALUE', f'evidence {evidence_id} missing MUMmer window projection')
        mp = str(raw.with_name('screen_windows.json'))
        if projection.get('map_relpath') != mp or not isinstance(projection.get('map_sha256'), str):
            fail('INVALID_VALUE', f'evidence {evidence_id} MUMmer map path mismatch')
        path = cached_validate_artifact(mp, projection.get('map_sha256', ''), 'MUMmer window projection')
        if path not in mummer_maps:
            mummer_maps[path] = parse_json(path.read_text(), 'MUMmer window projection', dict)
        manifest = mummer_maps[path]
        kind, number, lines = (projection.get(k) for k in ('raw_query_kind', 'partition', 'lines'))
        parts = manifest.get('partitions')
        if (manifest.get('schema_version') != 'grt_mummer_window_projection_v1' or
                manifest.get('stage') != row['stage'] or manifest.get('chr') != row['target_chr'] or
                manifest.get('q_source_sha256') != row['q_source_sha256'] or
                manifest.get('coords_sha256') != row['raw_artifact_sha256'] or
                not isinstance(parts, list) or type(number) != int or not 1 <= number <= len(parts)):
            fail('INVALID_VALUE', f'evidence {evidence_id} invalid MUMmer projection context')
        part = parts[number-1]
        query = raw.with_name('full_query.fa' if kind == 'full' else 'query.fa')
        digest = manifest.get('full_query_sha256' if kind == 'full' else 'window_query_sha256')
        if (kind not in ('full', 'gap_windows') or not isinstance(part, dict) or
                part.get('partition') != number or part.get('kind') != kind or
                type(part.get('line_start')) != int or type(part.get('line_end')) != int or
                not isinstance(lines, list) or not lines or
                not all(type(n) == int and part['line_start'] <= n <= part['line_end'] for n in lines) or
                projection.get('query_relpath') != str(query) or row['query_artifact_relpath'] != str(query) or
                projection.get('query_sha256') != digest or row['query_sha256'] != digest):
            fail('INVALID_VALUE', f'evidence {evidence_id} MUMmer partition/query binding mismatch')


def validate_contract(bundle_root, schema_path=DEFAULT_SCHEMA_PATH, *, capture=None, publication=False):
    root = Path(bundle_root).resolve()
    check = ValidationPass(root)
    schema = Path(schema_path)
    schema_stamp = signature(schema)
    with check.checking():
        summary = _validate_contract(root, schema, publication)
    if signature(schema) != schema_stamp:
        fail("INPUT_CHANGED", "contract schema changed during validation")
    # Legacy and migration-only entry points always keep full validation.
    if capture is not None and schema.resolve() == DEFAULT_SCHEMA_PATH.resolve() and WorkspaceLayout.detect(root).version == 2:
        capture.update(schema=schema_stamp, files={str(p.relative_to(root)): v for p, v in check.inputs.items()})
    return summary


def _validate_contract(bundle_root, schema_path, publication):
    bundle_root = Path(bundle_root).resolve()
    if not bundle_root.is_dir():
        fail("MISSING_BUNDLE", f"bundle directory does not exist: {bundle_root}")

    layout = WorkspaceLayout.detect(bundle_root)

    def artifact_role(value):
        try:
            return layout.relative(value)
        except (ValueError, TypeError):
            return None

    def same_artifact(left, right):
        role = artifact_role(left)
        return role is not None and role == artifact_role(right)

    artifact_hash_cache = {}
    fasta_records_cache = {}

    def cached_sha256_file(path):
        key = path
        if key not in artifact_hash_cache:
            artifact_hash_cache[key] = sha256_file(path)
        return artifact_hash_cache[key]

    def cached_read_fasta(path, label, allow_empty=False):
        key = (path, allow_empty)
        if key not in fasta_records_cache:
            fasta_records_cache[key] = read_fasta(
                path,
                label,
                allow_empty=allow_empty,
            )
        return fasta_records_cache[key]

    def cached_validate_artifact(relpath, expected_sha, label):
        validate_sha256(expected_sha, f"{label}.sha256")
        path = bundle_path(bundle_root, relpath, label)
        actual = cached_sha256_file(path)
        if actual != expected_sha:
            fail(
                "CHECKSUM_MISMATCH",
                f"{label} expected {expected_sha}, got {actual}",
            )
        return path
    try:
        with Path(schema_path).open("r", encoding="utf-8") as handle:
            schema = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        fail("INVALID_SCHEMA", f"cannot load contract schema: {exc}")

    package_rows = read_tsv(bundle_root, "metadata/package.tsv", schema["tables"]["metadata/package.tsv"])
    package = package_rows[0]
    extension = schema.get("package_schema_extensions", {}).get(package["schema_version"])
    if (package["workflow"] != schema["workflow"]
            or (package["schema_version"] != schema["schema_version"] and extension is None)):
        fail("UNSUPPORTED_SCHEMA", f"unsupported workflow/schema: {package['workflow']}/{package['schema_version']}")
    table_overrides = dict(extension.get("tables", {})) if extension else {}
    current = package["schema_version"] == "4"
    transitions = extension["stage_transitions"] if current else schema["stage_transitions"]
    table_paths = extension.get("table_paths", {}) if extension else {}
    final_version = "q3" if current else "q4"
    correction_stage = "step2" if current else "step3"
    terminal_stage = "step3" if current else "step4_telomere"
    q_versions = list(dict.fromkeys(version for _, before, after in transitions for version in (before, after)))
    table_overrides["metadata/grt_stage_status.tsv"] = {"min_rows": len(transitions), "max_rows": len(transitions)}
    for relpath in schema["required_files"]:
        if relpath.startswith("grt/q/") and Path(relpath).stem not in q_versions:
            continue
        bundle_path(bundle_root, table_paths.get(relpath, relpath), relpath)
    tables = {"metadata/package.tsv": package_rows}
    tables.update({
        relpath: read_tsv(bundle_root, table_paths.get(relpath, relpath), {**table_spec, **table_overrides.get(relpath, {})})
        for relpath, table_spec in schema["tables"].items() if relpath != "metadata/package.tsv"
    })
    observed = [(row["stage"], row["q_input_version"], row["q_output_version"])
                for row in tables["metadata/grt_stage_status.tsv"]]
    if observed != [tuple(value) for value in transitions]:
        fail("INVALID_VALUE", "grt_stage_status.tsv does not match the package schema stage transition order")
    enums = dict(schema["enums"])
    if current:
        enums["event_stage"] = ["step1", "step2", "step3"]
        enums["evidence_stage"] = [*enums["evidence_stage"], "step1"]

    q0_freeze = None
    if extension is not None:
        for relative in extension["required_files"]:
            bundle_path(bundle_root, relative, relative)
        enums = {**enums, **{name: [*enums[name], *extension[name]]
                            for name in ("evidence_stage", "coordinate_system")}}
        from ..q0_publication import validate_prepared_q0
        from ..q0_sources import Q0EvidenceError
        try:
            q0_freeze = validate_prepared_q0(bundle_root, verify_mode="strict")
        except (Q0EvidenceError, KeyError, TypeError, ValueError, OSError, SystemExit) as exc:
            fail("INVALID_Q0_SELECTION", f"invalid evidence-guided q0 freeze: {exc}")
    if package["final_path_schema_version"] != schema["final_path_schema_version"]:
        fail("UNSUPPORTED_SCHEMA", "unsupported final_path_schema_version")
    if not parse_bool(package["grt_precompute_enabled"], "package.grt_precompute_enabled"):
        fail("INVALID_VALUE", "package.grt_precompute_enabled must be true")
    if not parse_bool(package["recipe_locked"], "package.recipe_locked"):
        fail("INVALID_VALUE", "package.recipe_locked must be true")
    reads_qc_enabled = parse_bool(package["reads_qc_enabled"], "package.reads_qc_enabled")
    parse_bool(package["preassigned_chr"], "package.preassigned_chr")
    parse_float(
        package["chr_assignment_min_coverage_percent"],
        "package.chr_assignment_min_coverage_percent",
        0,
        100,
    )

    dataset_rows = tables["metadata/datasets.tsv"]
    dataset_names = set()
    datasets_by_name = {}
    for row_number, row in enumerate(dataset_rows, start=2):
        dataset_name = row["dataset_name"].strip()
        if not dataset_name or dataset_name in dataset_names:
            fail("DUPLICATE_ID", f"metadata/datasets.tsv:{row_number} has empty or duplicate dataset_name")
        dataset_names.add(dataset_name)
        datasets_by_name[dataset_name] = row
        bundle_path(bundle_root, row["fasta_relpath"], f"dataset {dataset_name} FASTA")
        bundle_path(bundle_root, row["fai_relpath"], f"dataset {dataset_name} FAI")
        parse_bool(row["self_alignment_available"], f"dataset {dataset_name}.self_alignment_available")

    reference = tables["metadata/reference.tsv"][0]
    reference_path = bundle_path(bundle_root, reference["fasta_relpath"], "reference FASTA")
    bundle_path(bundle_root, reference["fai_relpath"], "reference FAI")
    reference_records = cached_read_fasta(reference_path, "reference FASTA")
    sources = source_catalog(bundle_root, tables["metadata/source_seq_locator.tsv"])

    assignment_chromosomes = defaultdict(set)
    assignment_baselines = {}
    assignment_keys = set()
    for row_number, row in enumerate(tables["metadata/chr_assignments.tsv"], start=2):
        source_key = (row["dataset_name"], row["seq_name"])
        chromosome = row["assigned_chr_name"]
        assignment_key = (*source_key, chromosome)
        if source_key not in sources:
            fail("BROKEN_REFERENCE", f"chr assignment references unknown source {source_key}")
        if chromosome not in reference_records:
            fail("BROKEN_REFERENCE", f"chr assignment references unknown chromosome {chromosome}")
        if assignment_key in assignment_keys:
            fail("DUPLICATE_ID", f"duplicate chr assignment for {source_key[0]}:{source_key[1]}:{chromosome}")
        assignment_keys.add(assignment_key)
        if row["source_orientation"] not in enums["orientation"]:
            fail(
                "INVALID_VALUE",
                f"chr assignment row {row_number} has invalid source_orientation",
            )
        if row["orientation_source"] != "ref_alignment":
            fail(
                "INVALID_VALUE",
                f"chr assignment row {row_number}.orientation_source must be ref_alignment",
            )
        if parse_int(row["seq_length_bp"], f"chr assignment row {row_number}.seq_length_bp", 1) != len(
            sources[source_key]
        ):
            fail("COUNT_MISMATCH", f"chr assignment source length differs for {source_key}")
        support_bp = parse_int(row["support_bp"], f"chr assignment row {row_number}.support_bp", 1)
        if support_bp > len(sources[source_key]):
            fail("INVALID_COORDINATE", f"chr assignment support exceeds source length for {source_key}")
        parse_float(
            row["support_percent"],
            f"chr assignment row {row_number}.support_percent",
            0,
            100,
        )
        anchor_start = parse_int(
            row["anchor_start"], f"chr assignment row {row_number}.anchor_start"
        )
        assignment_baselines[assignment_key] = {
            "source_orientation": row["source_orientation"],
            "anchor_start": anchor_start,
        }
        assignment_chromosomes[source_key].add(chromosome)

    recipe = tables["metadata/grt_recipe.tsv"][0]
    if recipe["primary_dataset"] not in dataset_names:
        fail("BROKEN_REFERENCE", "recipe primary_dataset is absent from datasets.tsv")
    support_datasets = parse_json(recipe["support_datasets_json"], "recipe.support_datasets_json", list)
    if any(not isinstance(value, str) or value not in dataset_names for value in support_datasets):
        fail("BROKEN_REFERENCE", "recipe support_datasets_json references an unknown dataset")
    if recipe["primary_dataset"] in support_datasets or len(support_datasets) != len(set(support_datasets)):
        fail("INVALID_VALUE", "recipe support datasets must be unique and exclude primary")
    recipe_dataset_names = {recipe["primary_dataset"], *support_datasets}
    if parse_bool(recipe["reads_qc_enabled"], "recipe.reads_qc_enabled") != reads_qc_enabled:
        fail("INVALID_VALUE", "recipe and package reads_qc_enabled disagree")
    q0_path = bundle_path(bundle_root, recipe["q0_relpath"], "recipe.q0_relpath")
    q4_path = bundle_path(bundle_root, recipe["final_q_relpath"], "recipe.final_q_relpath")
    if not same_artifact(recipe["q0_relpath"], "grt/q/q0.fa") or not same_artifact(recipe["final_q_relpath"], f"grt/q/{final_version}.fa"):
        fail("INVALID_VALUE", "recipe q paths must match the package schema")

    role_keys = set()
    for row_number, row in enumerate(tables["metadata/grt_contig_roles.tsv"], start=2):
        key = (row["dataset_name"], row["contig_name"])
        if key not in sources:
            fail("BROKEN_REFERENCE", f"contig role references unknown source {key[0]}:{key[1]}")
        if key in role_keys:
            fail("DUPLICATE_ID", f"duplicate contig role for {key[0]}:{key[1]}")
        role_keys.add(key)
        for field in ("q_eligible", "donor_eligible", "tel_donor_eligible"):
            parse_bool(row[field], f"grt_contig_roles.tsv:{row_number}.{field}")
    expected_role_keys = {key for key in sources if key[0] in recipe_dataset_names}
    if role_keys != expected_role_keys:
        fail(
            "BROKEN_REFERENCE",
            "contig roles must cover every source from the locked initial recipe exactly once",
        )

    q_segment_rows = tables["metadata/grt_q_segments.tsv"]
    q_segment_ids = set()
    q_segments_by_record = defaultdict(list)
    q_segment_evidence = {}
    q0_segment_sources = {}
    for row_number, row in enumerate(q_segment_rows, start=2):
        q_version = row["q_version"]
        chr_name = row["chr"]
        segment_id = row["segment_id"]
        segment_kind = row["segment_kind"]
        if q_version not in q_versions:
            fail("BROKEN_REFERENCE", f"q segment {segment_id} references unknown q version")
        if not q_version or not chr_name or not segment_id:
            fail("INVALID_VALUE", f"grt_q_segments.tsv:{row_number} has empty identity")
        if segment_kind not in enums["q_segment_kind"]:
            fail("INVALID_VALUE", f"q segment {segment_id} has invalid segment_kind")
        if segment_id in q_segment_ids:
            fail("DUPLICATE_ID", f"duplicate q segment_id={segment_id}")
        q_segment_ids.add(segment_id)
        q_start, q_end = validate_interval(row["q_start"], row["q_end"], f"q segment {segment_id}.q")
        evidence_ids = parse_json(
            row["evidence_ids_json"], f"q segment {segment_id}.evidence_ids_json", list
        )
        if segment_kind == "gap":
            source_fields = [
                row["dataset_name"],
                row["contig_name"],
                row["source_start"],
                row["source_end"],
                row["orientation"],
                row["source_card_key"],
            ]
            if any(source_fields) or evidence_ids:
                fail("INVALID_VALUE", f"q gap segment {segment_id} cannot carry source/evidence")
            sequence = "N" * (q_end - q_start + 1)
        else:
            source_start, source_end = validate_interval(
                row["source_start"], row["source_end"], f"q segment {segment_id}.source"
            )
            source_key = (row["dataset_name"], row["contig_name"])
            if source_key not in sources:
                fail("BROKEN_REFERENCE", f"q segment {segment_id} references unknown source")
            if source_end > len(sources[source_key]) or q_end - q_start != source_end - source_start:
                fail("INVALID_COORDINATE", f"q segment {segment_id} q/source lengths differ")
            if row["orientation"] not in enums["orientation"]:
                fail("INVALID_VALUE", f"q segment {segment_id} has invalid orientation")
            if not row["source_card_key"]:
                fail("BROKEN_REFERENCE", f"q segment {segment_id} lacks source_card_key")
            if extension is not None:
                targets = assignment_chromosomes[source_key]
                mode = "normal" if chr_name in targets else ("cross_chr_grt_usage" if targets else "grt_promoted")
                if row["source_card_key"] != f"{source_key[0]}:{source_key[1]}:{chr_name}:{mode}":
                    fail("BROKEN_REFERENCE", f"q segment {segment_id} has a non-canonical source card key")
            if q_version == "q0":
                if extension is None:
                    if chr_name not in assignment_chromosomes[source_key]:
                        fail("BROKEN_REFERENCE", f"q0 segment {segment_id} source is not assigned to {chr_name}")
                    baseline = assignment_baselines[(*source_key, chr_name)]
                    if row["orientation"] != baseline["source_orientation"]:
                        fail(
                            "BROKEN_REFERENCE",
                            f"q0 segment {segment_id} orientation disagrees with chr_assignments.tsv",
                        )
                    if row["source_card_key"] != (
                        f"{source_key[0]}:{source_key[1]}:{chr_name}:normal"
                    ):
                        fail("BROKEN_REFERENCE", f"q0 segment {segment_id} has a non-canonical source card key")
                q0_segment_sources[segment_id] = (
                    source_key,
                    chr_name,
                    source_start,
                    source_end,
                    row["orientation"],
                )
            if not evidence_ids:
                fail("BROKEN_REFERENCE", f"q segment {segment_id} lacks source evidence")
            sequence = sources[source_key][source_start - 1 : source_end]
            if row["orientation"] == "-":
                sequence = reverse_complement(sequence)
        q_segment_evidence[segment_id] = evidence_ids
        q_segments_by_record[(q_version, chr_name)].append((q_start, q_end, sequence, segment_id))

    q_fasta_cache = {}
    for (q_version, chr_name), segments in q_segments_by_record.items():
        q_path = bundle_path(bundle_root, f"grt/q/{q_version}.fa", f"q segment version {q_version}")
        if q_version not in q_fasta_cache:
            q_fasta_cache[q_version] = cached_read_fasta(
                q_path, f"grt/q/{q_version}.fa"
            )
        if chr_name not in q_fasta_cache[q_version]:
            fail("BROKEN_REFERENCE", f"q segments reference missing {q_version}:{chr_name}")
        segments.sort(key=lambda value: value[0])
        expected_start = 1
        rebuilt = []
        for q_start, q_end, sequence, segment_id in segments:
            if q_start != expected_start:
                fail("INVALID_COORDINATE", f"q segment {segment_id} is not contiguous")
            expected_start = q_end + 1
            rebuilt.append(sequence)
        if "".join(rebuilt) != q_fasta_cache[q_version][chr_name]:
            fail("FINAL_PATH_MISMATCH", f"q segments do not reconstruct {q_version}:{chr_name}")
    q0_records = cached_read_fasta(q0_path, recipe["q0_relpath"])
    q0_segment_records = {chr_name for q_version, chr_name in q_segments_by_record if q_version == "q0"}
    if q0_segment_records != set(q0_records):
        fail("BROKEN_REFERENCE", "q0 segment mapping does not cover every q0 record")

    if extension is not None:
        from ..source_intervals import SourceAuthorization
        from ..stage_io import load_q_paths
        try:
            authorization = SourceAuthorization.load(bundle_root, sources, frozen=q0_freeze)
            for version in q_versions:
                _, paths, _ = load_q_paths(bundle_root, version, q_segment_rows, sources,
                                           record_map=q_fasta_cache.get(version))
                authorization.validate_paths(paths)
        except (Q0EvidenceError, KeyError, TypeError, ValueError, OSError, SystemExit) as exc:
            fail("INVALID_SOURCE_PATH", f"invalid live source mapping: {exc}")

    donor_sets = unique_index(tables["metadata/grt_donor_sets.tsv"], "donor_set_id", "metadata/grt_donor_sets.tsv")
    donor_kinds = Counter()
    donor_fasta_records = {}
    for donor_set_id, row in donor_sets.items():
        donor_kind = row["donor_kind"]
        if donor_kind not in enums["donor_kind"]:
            fail("INVALID_VALUE", f"unknown donor_kind={donor_kind}")
        donor_kinds[donor_kind] += 1
        parse_int(row["member_count"], f"donor set {donor_set_id}.member_count", 0)
        donor_fasta_path = cached_validate_artifact(
            row["fasta_relpath"],
            row["fasta_sha256"],
            f"donor set {donor_set_id} FASTA",
        )
        donor_fasta_records[donor_set_id] = cached_read_fasta(
            donor_fasta_path, f"donor set {donor_set_id} FASTA", allow_empty=True
        )
        bundle_path(bundle_root, row["manifest_relpath"], f"donor set {donor_set_id} manifest")
    if donor_kinds != Counter({"ordinary": 1, "telomere": 1}):
        fail("INVALID_VALUE", "contract requires exactly one ordinary and one telomere donor set")
    for field in ("donor_set_id", "tel_donor_set_id"):
        if recipe[field] not in donor_sets:
            fail("BROKEN_REFERENCE", f"recipe {field} references unknown donor set")
    if donor_sets[recipe["donor_set_id"]]["donor_kind"] != "ordinary":
        fail("BROKEN_REFERENCE", "recipe donor_set_id must reference ordinary donor set")
    if donor_sets[recipe["tel_donor_set_id"]]["donor_kind"] != "telomere":
        fail("BROKEN_REFERENCE", "recipe tel_donor_set_id must reference telomere donor set")

    member_rows = tables["metadata/grt_donor_members.tsv"]
    members = {}
    members_by_set = defaultdict(list)
    for row_number, row in enumerate(member_rows, start=2):
        donor_set_id = row["donor_set_id"]
        if donor_set_id not in donor_sets:
            fail("BROKEN_REFERENCE", f"donor member references unknown donor_set_id={donor_set_id}")
        member_id = row["member_id"]
        member_key = (donor_set_id, member_id)
        if not member_id or member_key in members:
            fail("DUPLICATE_ID", f"duplicate donor member {donor_set_id}:{member_id}")
        source_key = (row["dataset_name"], row["contig_name"])
        if source_key not in sources:
            fail("BROKEN_REFERENCE", f"donor member references unknown source {source_key[0]}:{source_key[1]}")
        start, end = validate_interval(row["source_start"], row["source_end"], f"donor member {member_id}")
        if end > len(sources[source_key]):
            fail("INVALID_COORDINATE", f"donor member {member_id} exceeds source length")
        if row["orientation"] not in enums["orientation"]:
            fail("INVALID_VALUE", f"donor member {member_id} has invalid orientation")
        validate_sha256(row["sequence_sha256"], f"donor member {member_id}.sequence_sha256")
        source_slice = sources[source_key][start - 1 : end]
        if row["orientation"] == "-":
            source_slice = reverse_complement(source_slice)
        if sha256_bytes(source_slice.encode("ascii")) != row["sequence_sha256"]:
            fail("CHECKSUM_MISMATCH", f"donor member {member_id} sequence_sha256 does not match source slice")
        fasta_record_name = row["fasta_record_name"]
        if fasta_record_name not in donor_fasta_records[donor_set_id]:
            fail("BROKEN_REFERENCE", f"donor member {member_id} FASTA record is missing")
        if donor_fasta_records[donor_set_id][fasta_record_name] != source_slice:
            fail("CHECKSUM_MISMATCH", f"donor member {member_id} FASTA sequence differs from source")
        members[member_key] = row
        members_by_set[donor_set_id].append(row)
    for donor_set_id, donor_set in donor_sets.items():
        expected_count = parse_int(donor_set["member_count"], f"donor set {donor_set_id}.member_count", 0)
        if len(members_by_set[donor_set_id]) != expected_count:
            fail("COUNT_MISMATCH", f"donor set {donor_set_id} member_count does not match metadata rows")
        manifest_path = bundle_path(bundle_root, donor_set["manifest_relpath"], f"donor set {donor_set_id} manifest")
        with manifest_path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            if list(reader.fieldnames or []) != schema["tables"]["metadata/grt_donor_members.tsv"]["header"]:
                fail("INVALID_TSV", f"donor set {donor_set_id} manifest header is invalid")
            manifest_rows = list(reader)
        if manifest_rows != members_by_set[donor_set_id]:
            fail("BROKEN_REFERENCE", f"donor set {donor_set_id} manifest differs from member registry")
        expected_records = {row["fasta_record_name"] for row in members_by_set[donor_set_id]}
        if set(donor_fasta_records[donor_set_id]) != expected_records:
            fail("BROKEN_REFERENCE", f"donor set {donor_set_id} FASTA records differ from manifest")

    fragment_ids = set()
    fragment_intervals = defaultdict(list)
    for row in tables["metadata/grt_donor_fragments.tsv"]:
        fragment_id = row["fragment_id"]
        if not fragment_id or fragment_id in fragment_ids:
            fail("DUPLICATE_ID", f"duplicate donor fragment {fragment_id}")
        member_key = (row["donor_set_id"], row["member_id"])
        member = members.get(member_key)
        if member is None or row["fasta_record_name"] != member["fasta_record_name"]:
            fail("BROKEN_REFERENCE", f"fragment {fragment_id} references an invalid donor member")
        start, end = validate_interval(
            row["fragment_start"], row["fragment_end"], f"fragment {fragment_id}"
        )
        sequence = donor_fasta_records[row["donor_set_id"]][row["fasta_record_name"]]
        if end > len(sequence) or parse_int(
            row["fragment_length"], f"fragment {fragment_id}.fragment_length", 1
        ) != end - start + 1:
            fail("INVALID_COORDINATE", f"fragment {fragment_id} length or coordinates are invalid")
        fragment_sequence = sequence[start - 1 : end]
        validate_sha256(row["sequence_sha256"], f"fragment {fragment_id}.sequence_sha256")
        if sha256_bytes(fragment_sequence.encode("ascii")) != row["sequence_sha256"]:
            fail("CHECKSUM_MISMATCH", f"fragment {fragment_id} sequence checksum differs from D0")
        if re.search(r"N{100,}", fragment_sequence):
            fail("INVALID_VALUE", f"fragment {fragment_id} crosses an unresolved N-run")
        parse_bool(row["left_boundary"], f"fragment {fragment_id}.left_boundary")
        parse_bool(row["right_boundary"], f"fragment {fragment_id}.right_boundary")
        fragment_ids.add(fragment_id)
        fragment_intervals[member_key].append((start, end))
    for member_key, intervals in fragment_intervals.items():
        ordered = sorted(intervals)
        if any(left[1] >= right[0] for left, right in zip(ordered, ordered[1:])):
            fail("INVALID_COORDINATE", f"donor fragments overlap for member {member_key[1]}")

    evidence_rows = tables["metadata/grt_evidence_registry.tsv"]
    evidence = unique_index(evidence_rows, "evidence_id", "metadata/grt_evidence_registry.tsv")
    mummer_maps = {}
    for evidence_id, row in evidence.items():
        if row["stage"] not in enums["evidence_stage"]:
            fail("INVALID_VALUE", f"evidence {evidence_id} has invalid stage")
        if row["status"] not in enums["evidence_status"]:
            fail("INVALID_VALUE", f"evidence {evidence_id} has invalid status")
        if row["coordinate_system"] not in enums["coordinate_system"]:
            fail("INVALID_VALUE", f"evidence {evidence_id} has invalid coordinate_system")
        if row["projection_status"] not in enums["projection_status"]:
            fail("INVALID_VALUE", f"evidence {evidence_id} has invalid projection_status")
        evidence_parameters = parse_json(row["parameters_json"], f"evidence {evidence_id}.parameters_json", dict)
        projection_path = evidence_parameters.get("flank_projection_relpath")
        projection_hash = evidence_parameters.get("flank_projection_sha256")
        if projection_path is not None or projection_hash is not None:
            if not isinstance(projection_path, str) or not isinstance(projection_hash, str) or not projection_path or not projection_hash:
                fail("INVALID_VALUE", f"evidence {evidence_id} has partial flank projection identity")
            cached_validate_artifact(projection_path, projection_hash, f"evidence {evidence_id}.flank_projection")
        if row['coordinate_system'] == 'mummer_1_based_closed':
            validate_mummer_projection(bundle_root, row, evidence_parameters, mummer_maps, cached_validate_artifact)
        source_fields = [row["source_dataset"], row["source_contig"], row["source_start"], row["source_end"]]
        if any(source_fields):
            if not all(source_fields):
                fail("INVALID_VALUE", f"evidence {evidence_id} has partial source identity")
            source_key = (row["source_dataset"], row["source_contig"])
            if source_key not in sources:
                fail("BROKEN_REFERENCE", f"evidence {evidence_id} references unknown source")
            start, end = validate_interval(row["source_start"], row["source_end"], f"evidence {evidence_id}.source")
            if end > len(sources[source_key]):
                fail("INVALID_COORDINATE", f"evidence {evidence_id} source exceeds source length")
            if row["orientation"] not in enums["orientation"]:
                fail("INVALID_VALUE", f"evidence {evidence_id} has invalid orientation")
        target_fields = [row["target_start"], row["target_end"]]
        if any(target_fields):
            if not all(target_fields) or not row["target_chr"]:
                fail("INVALID_VALUE", f"evidence {evidence_id} has partial target interval")
            validate_interval(row["target_start"], row["target_end"], f"evidence {evidence_id}.target")
        for path_field, hash_field in (
            ("query_artifact_relpath", "query_sha256"),
            ("target_artifact_relpath", "target_sha256"),
        ):
            if row[path_field] or row[hash_field]:
                if not row[path_field] or not row[hash_field]:
                    fail("INVALID_VALUE", f"evidence {evidence_id} has partial artifact identity")
                cached_validate_artifact(
                    row[path_field],
                    row[hash_field],
                    f"evidence {evidence_id}.{path_field}",
                )
        cached_validate_artifact(
            row["raw_artifact_relpath"],
            row["raw_artifact_sha256"],
            f"evidence {evidence_id}.raw_artifact",
        )
        if row["q_version"]:
            q_path = bundle_path(
                bundle_root,
                f"grt/q/{row['q_version']}.fa",
                f"evidence {evidence_id} q source",
            )
            validate_sha256(row["q_source_sha256"], f"evidence {evidence_id}.q_source_sha256")
            if cached_sha256_file(q_path) != row["q_source_sha256"]:
                fail("CHECKSUM_MISMATCH", f"evidence {evidence_id} q source hash mismatch")
        elif row["q_source_sha256"]:
            fail("INVALID_VALUE", f"evidence {evidence_id} has q hash without q_version")
        if row["donor_set_id"]:
            if row["donor_set_id"] not in donor_sets:
                fail("BROKEN_REFERENCE", f"evidence {evidence_id} references unknown donor set")
            if row["target_sha256"] != donor_sets[row["donor_set_id"]]["fasta_sha256"]:
                fail("CHECKSUM_MISMATCH", f"evidence {evidence_id} target hash differs from donor set")

    for segment_id, evidence_ids in q_segment_evidence.items():
        if any(evidence_id not in evidence for evidence_id in evidence_ids):
            fail("BROKEN_REFERENCE", f"q segment {segment_id} references unknown evidence")
    for segment_id, (source_key, chr_name, source_start, source_end, source_orientation) in q0_segment_sources.items():
        for evidence_id in q_segment_evidence[segment_id]:
            row = evidence[evidence_id]
            evidence_source_start = parse_int(
                row["source_start"], f"evidence {evidence_id}.source_start", 1
            )
            evidence_source_end = parse_int(
                row["source_end"], f"evidence {evidence_id}.source_end", 1
            )
            if extension is not None:
                primary = q0_freeze.get("primary_fallback_dataset")
                evidence_type = extension["q0_primary_evidence_type"] if primary else extension["q0_evidence_type"]
                if (primary and (source_key[0] != primary or (q0_freeze["schema"] not in {"lgz_q0_donor_freeze_v3", "lgz_q0_donor_freeze_v4"} and (source_start != 1 or source_end != len(sources[source_key])))
                                 or source_orientation != "+" or row["preset"] != "unlocalized_primary_scaffold")):
                    fail("BROKEN_REFERENCE", f"q0 primary scaffold {segment_id} is not a complete original source")
                if (row["stage"] != "q0_construction" or row["evidence_type"] != evidence_type
                        or row["status"] != "accepted"
                        or row["coordinate_system"] != "source_0_based_half_open"
                        or row["projection_status"] != ("native" if primary else "projected") or row["q_version"] != "q0"
                        or row["orientation"] != source_orientation
                        or not same_artifact(row["query_artifact_relpath"], q0_freeze["source_fastas"][source_key[0]])
                        or (row["source_dataset"], row["source_contig"]) != source_key
                        or row["target_chr"] != ("" if primary else chr_name)
                        or evidence_source_start != source_start or evidence_source_end != source_end
                        or not same_artifact(row["raw_artifact_relpath"], "metadata/grt_q0_selection.json")):
                    fail("BROKEN_REFERENCE", f"q0 segment {segment_id} is not backed by its frozen source selection")
                continue
            if (
                row["stage"] != "assignment"
                or row["status"] not in {"accepted", "background"}
                or (row["source_dataset"], row["source_contig"]) != source_key
                or row["target_chr"] != chr_name
                or evidence_source_start > source_start
                or evidence_source_end < source_end
                or row["raw_artifact_relpath"]
                != f"runs/{source_key[0]}_vs_ref/result.paf"
            ):
                fail(
                    "BROKEN_REFERENCE",
                    f"q0 segment {segment_id} is not backed by its assigned source/ref evidence",
                )

    usage_rows = tables["metadata/grt_donor_usage.tsv"]
    usage = unique_index(usage_rows, "usage_id", "metadata/grt_donor_usage.tsv")
    for usage_id, row in usage.items():
        member_key = (row["donor_set_id"], row["member_id"])
        if member_key not in members:
            fail("BROKEN_REFERENCE", f"usage {usage_id} references unknown donor member")
        if row["status"] not in enums["usage_status"]:
            fail("INVALID_VALUE", f"usage {usage_id} has invalid status")
        if row["stage"] not in enums["event_stage"]:
            fail("INVALID_VALUE", f"usage {usage_id} has invalid stage")
        start, end = validate_interval(row["source_start"], row["source_end"], f"usage {usage_id}.source")
        member = members[member_key]
        if (row["source_dataset"], row["source_contig"]) != (member["dataset_name"], member["contig_name"]):
            fail("BROKEN_REFERENCE", f"usage {usage_id} source identity differs from donor member")
        member_start = int(member["source_start"])
        member_end = int(member["source_end"])
        if start < member_start or end > member_end:
            fail("INVALID_COORDINATE", f"usage {usage_id} is outside donor member interval")
        if row["status"] in {"accepted", "consumed"} and not row["event_id"]:
            fail("BROKEN_REFERENCE", f"usage {usage_id} accepted/consumed row lacks event")

    # Repair strategies and objects belong to the verified working assembly, not necessarily the reference.
    working_records = q0_records if extension is not None else reference_records
    strategy_chromosomes = set()
    for row in tables["metadata/grt_step2_strategies.tsv"]:
        chromosome = row["chr"]
        if chromosome not in working_records or chromosome in strategy_chromosomes:
            fail("BROKEN_REFERENCE", f"invalid or duplicate Step2 strategy chromosome: {chromosome}")
        if row["strategy"] not in enums["step2_strategy"]:
            fail("INVALID_VALUE", f"Step2 strategy for {chromosome} has invalid strategy")
        if row["strategy_applied"] not in enums["step2_strategy_applied"]:
            fail("INVALID_VALUE", f"Step2 strategy for {chromosome} has invalid applied strategy")
        counts = {
            field: parse_int(row[field], f"Step2 strategy {chromosome}.{field}", 0)
            for field in (
                "gap_count",
                "patch_candidate_count",
                "validated_patch_count",
                "accepted_patch_count",
                "fallback_candidate_count",
                "accepted_fallback_count",
            )
        }
        if (
            counts["accepted_patch_count"] > counts["validated_patch_count"]
            or counts["validated_patch_count"] > counts["patch_candidate_count"]
            or counts["accepted_fallback_count"] > counts["fallback_candidate_count"]
        ):
            fail("COUNT_MISMATCH", f"Step2 strategy counts are inconsistent for {chromosome}")
        if row["reason"].startswith("per_gap_patch_then_fixer_v1:"):
            mixed = counts["accepted_fallback_count"] > 0
            if (not 0 < counts["accepted_patch_count"] < counts["gap_count"]
                    or counts["accepted_patch_count"] + counts["accepted_fallback_count"] > counts["gap_count"]
                    or row["strategy"] != "full_fixer_reuse_patches"
                    or row["strategy_applied"] != ("fixer_and_reused_patches" if mixed else "patcher_result")):
                fail("COUNT_MISMATCH", f"mixed strategy differs from applied edits for {chromosome}")
        strategy_chromosomes.add(chromosome)

    classification_rows = tables["metadata/grt_step3_classifications.tsv"]
    classification_candidates = set()
    for row in classification_rows:
        candidate_id = row["candidate_id"]
        if not candidate_id or candidate_id in classification_candidates:
            fail("DUPLICATE_ID", f"duplicate Step3 classification candidate {candidate_id}")
        if row["chr"] not in working_records or not row["object_id"]:
            fail("BROKEN_REFERENCE", f"Step3 classification {candidate_id} has invalid target")
        if row["error_type"] not in enums["step3_error_type"]:
            fail("INVALID_VALUE", f"Step3 classification {candidate_id} has invalid error type")
        features = parse_json(
            row["error_features_json"],
            f"Step3 classification {candidate_id}.error_features_json",
            list,
        )
        if any(not isinstance(value, str) or not value for value in features):
            fail("INVALID_JSON", f"Step3 classification {candidate_id} has invalid features")
        if row["confidence"] not in enums["step3_confidence"]:
            fail("INVALID_VALUE", f"Step3 classification {candidate_id} has invalid confidence")
        parse_float(
            row["confidence_score"],
            f"Step3 classification {candidate_id}.confidence_score",
            0,
            1,
        )
        parse_bool(
            row["gap_in_error_region"],
            f"Step3 classification {candidate_id}.gap_in_error_region",
        )
        if row["repair_mode"] not in enums["repair_mode"]:
            fail("INVALID_VALUE", f"Step3 classification {candidate_id} has invalid repair mode")
        if row["outcome"] not in enums["candidate_outcome"]:
            fail("INVALID_VALUE", f"Step3 classification {candidate_id} has invalid outcome")
        if row["fragment_id"] and row["fragment_id"] not in fragment_ids:
            fail("BROKEN_REFERENCE", f"Step3 classification {candidate_id} references unknown fragment")
        reused = parse_bool(
            row["donor_reuse"], f"Step3 classification {candidate_id}.donor_reuse"
        )
        if reused != bool(row["donor_reuse_of"]):
            fail("BROKEN_REFERENCE", f"Step3 classification {candidate_id} has invalid reuse lineage")
        classification_candidates.add(candidate_id)

    events = unique_index(read_jsonl(bundle_root, "metadata/grt_events.jsonl"), "event_id", "metadata/grt_events.jsonl")
    required_event_fields = set(schema["event_required_fields"])
    for event_id, event in events.items():
        missing = sorted(required_event_fields - set(event))
        if missing:
            fail("INVALID_JSON", f"event {event_id} is missing fields: {missing}")
        if event["status"] not in enums["event_status"]:
            fail("INVALID_VALUE", f"event {event_id} has invalid status")
        if event["stage"] not in enums["event_stage"]:
            fail("INVALID_VALUE", f"event {event_id} has invalid stage")
        if event["action"] not in enums["event_action"]:
            fail("INVALID_VALUE", f"event {event_id} has invalid action")
        strategy = event.get("strategy")
        if strategy is not None and strategy not in enums["step2_strategy"]:
            fail("INVALID_VALUE", f"event {event_id} has invalid Step2 strategy")
        repair_mode = event.get("repair_mode")
        if repair_mode is not None and repair_mode not in enums["repair_mode"]:
            fail("INVALID_VALUE", f"event {event_id} has invalid repair mode")
        classification = event.get("classification")
        if classification is not None:
            required_classification = {
                "error_type",
                "error_subtype",
                "features",
                "confidence",
                "confidence_score",
                "gap_in_error_region",
            }
            if not isinstance(classification, dict) or set(classification) != required_classification:
                fail("INVALID_JSON", f"event {event_id}.classification has invalid shape")
            if classification["error_type"] not in enums["step3_error_type"]:
                fail("INVALID_VALUE", f"event {event_id}.classification has invalid error type")
            if classification["confidence"] not in enums["step3_confidence"]:
                fail("INVALID_VALUE", f"event {event_id}.classification has invalid confidence")
            if not isinstance(classification["features"], list):
                fail("INVALID_JSON", f"event {event_id}.classification.features must be an array")
            parse_float(
                classification["confidence_score"],
                f"event {event_id}.classification.confidence_score",
                0,
                1,
            )
            if not isinstance(classification["gap_in_error_region"], bool):
                fail("INVALID_JSON", f"event {event_id}.classification gap flag must be boolean")
        fragment_id = event.get("fragment_id")
        if fragment_id and fragment_id not in fragment_ids:
            fail("BROKEN_REFERENCE", f"event {event_id} references unknown donor fragment")
        donor_reuse = event.get("donor_reuse")
        if donor_reuse is not None:
            if (
                not isinstance(donor_reuse, dict)
                or donor_reuse.get("reused") is not True
                or not donor_reuse.get("reused_from_candidate_id")
                or donor_reuse.get("policy") != "same_orientation_distinct_target"
            ):
                fail("INVALID_JSON", f"event {event_id}.donor_reuse has invalid shape")
        fallback = event.get("fallback")
        if fallback is not None:
            required_fallback = {
                "parent_candidate_id",
                "strategy",
                "error_type",
                "error_subtype",
                "repair_mode",
            }
            if not isinstance(fallback, dict) or set(fallback) != required_fallback:
                fail("INVALID_JSON", f"event {event_id}.fallback has invalid shape")
            if (
                not fallback["parent_candidate_id"]
                or fallback["error_type"] not in enums["step3_error_type"]
                or fallback["repair_mode"] not in enums["repair_mode"]
            ):
                fail("INVALID_VALUE", f"event {event_id}.fallback has invalid values")
        if not isinstance(event["evidence_ids"], list) or not isinstance(event["usage_ids"], list):
            fail("INVALID_JSON", f"event {event_id} evidence_ids and usage_ids must be arrays")
        for evidence_id in event["evidence_ids"]:
            if evidence_id not in evidence:
                fail("BROKEN_REFERENCE", f"event {event_id} references unknown evidence {evidence_id}")
        for usage_id in event["usage_ids"]:
            if usage_id not in usage:
                fail("BROKEN_REFERENCE", f"event {event_id} references unknown usage {usage_id}")
        for q_field in ("q_before", "q_after"):
            q_value = event[q_field]
            if not isinstance(q_value, dict) or set(q_value) != {"version", "start", "end", "sha256"}:
                fail("INVALID_JSON", f"event {event_id}.{q_field} has invalid shape")
            validate_interval(q_value["start"], q_value["end"], f"event {event_id}.{q_field}")
            validate_sha256(q_value["sha256"], f"event {event_id}.{q_field}.sha256")
            q_path = bundle_path(
                bundle_root,
                f"grt/q/{q_value['version']}.fa",
                f"event {event_id}.{q_field} q artifact",
            )
            if cached_sha256_file(q_path) != q_value["sha256"]:
                fail("CHECKSUM_MISMATCH", f"event {event_id}.{q_field} q hash mismatch")
            q_records = cached_read_fasta(
                q_path, f"event {event_id}.{q_field} q artifact"
            )
            if event["chr"] not in q_records or int(q_value["end"]) > len(q_records[event["chr"]]):
                fail("INVALID_COORDINATE", f"event {event_id}.{q_field} exceeds q chromosome")
        source = event["source"]
        if extension is not None and event["status"] == "accepted" and event_is_path_producing(event) and source is None:
            fail("BROKEN_REFERENCE", f"accepted path-producing event {event_id} requires source provenance")
        if source is not None:
            expected_source_fields = {
                "dataset",
                "contig",
                "start",
                "end",
                "orientation",
                "original_assignment",
            }
            if not isinstance(source, dict) or set(source) != expected_source_fields:
                fail("INVALID_JSON", f"event {event_id}.source has invalid shape")
            source_key = (source["dataset"], source["contig"])
            if source_key not in sources:
                fail("BROKEN_REFERENCE", f"event {event_id} references unknown source")
            start, end = validate_interval(source["start"], source["end"], f"event {event_id}.source")
            if end > len(sources[source_key]):
                fail("INVALID_COORDINATE", f"event {event_id} source exceeds source length")
            if (
                source["orientation"] not in enums["orientation"]
                or source["original_assignment"] not in enums["original_assignment"]
            ):
                fail("INVALID_VALUE", f"event {event_id} source enum is invalid")

    for row in classification_rows:
        if (
            not row["event_id"]
            or row["event_id"] not in events
            or events[row["event_id"]]["stage"] != correction_stage
        ):
            fail(
                "BROKEN_REFERENCE",
                f"Step3 classification {row['candidate_id']} references unknown event",
            )

    for usage_id, row in usage.items():
        if row["event_id"] and row["event_id"] not in events:
            fail("BROKEN_REFERENCE", f"usage {usage_id} references unknown event {row['event_id']}")

    for event_id, event in events.items():
        superseded_by = event.get("superseded_by_event_id")
        if event["status"] == "superseded":
            if not isinstance(superseded_by, str) or superseded_by not in events:
                fail("BROKEN_REFERENCE", f"superseded event {event_id} lacks its replacing event")
            replacement = events[superseded_by]
            if replacement["status"] != "accepted" or replacement["action"] not in {
                "filter_component",
                "delete",
                "replace",
                "correct_boundary",
                "patch",
                "refill",
                "extend_telomere",
            }:
                fail("BROKEN_REFERENCE", f"superseded event {event_id} has an invalid replacing event")
            if event_id not in replacement.get("superseded_event_ids", []):
                fail("BROKEN_REFERENCE", f"superseded event {event_id} is not linked bidirectionally")
        elif superseded_by is not None:
            fail("INVALID_VALUE", f"non-superseded event {event_id} declares superseded_by_event_id")
        superseded_ids = event.get("superseded_event_ids", [])
        if not isinstance(superseded_ids, list):
            fail("INVALID_JSON", f"event {event_id}.superseded_event_ids must be an array")
        for superseded_id in superseded_ids:
            if (
                superseded_id not in events
                or events[superseded_id].get("superseded_by_event_id") != event_id
            ):
                fail("BROKEN_REFERENCE", f"event {event_id} has an invalid superseded event link")

    final_path = read_json_file(bundle_root, "metadata/grt_final_path.json")
    if (
        final_path.get("workflow") != schema["workflow"]
        or str(final_path.get("schema_version")) != schema["final_path_schema_version"]
    ):
        fail("UNSUPPORTED_SCHEMA", "grt_final_path.json has unsupported workflow/schema")
    if not same_artifact(final_path.get("q4_relpath"), recipe["final_q_relpath"]):
        fail("BROKEN_REFERENCE", "grt_final_path q4_relpath differs from recipe")
    chromosomes = final_path.get("chromosomes")
    if not isinstance(chromosomes, list) or not chromosomes:
        fail("INVALID_JSON", "grt_final_path chromosomes must be a non-empty array")
    q4_records = cached_read_fasta(q4_path, recipe["final_q_relpath"])
    segment_ids = set()
    segment_event = {}
    segments_by_id = {}
    chromosome_names = set()
    root_card_segments = defaultdict(set)
    q4_source_rows = defaultdict(list)
    if extension is not None:
        for row in q_segment_rows:
            if row["q_version"] == final_version:
                q4_source_rows[row["chr"]].append(row)
        for rows in q4_source_rows.values():
            rows.sort(key=lambda row: int(row["q_start"]))
    q0_lineage = None
    if extension is not None:
        from ..q0_lineage import Q0Lineage, display_peer_keys
        q0_lineage = Q0Lineage(q_segment_rows)
    for chromosome in chromosomes:
        if not isinstance(chromosome, dict):
            fail("INVALID_JSON", "final path chromosome must be an object")
        chr_name = chromosome.get("chr")
        if not chr_name or chr_name in chromosome_names or chr_name not in q4_records:
            fail("BROKEN_REFERENCE", f"invalid or duplicate final path chromosome: {chr_name}")
        chromosome_names.add(chr_name)
        q4_sequence = q4_records[chr_name]
        if parse_int(chromosome.get("q4_length"), f"final path {chr_name}.q4_length", 1) != len(q4_sequence):
            fail("FINAL_PATH_MISMATCH", f"final path {chr_name} q4 length mismatch")
        validate_sha256(chromosome.get("q4_sha256"), f"final path {chr_name}.q4_sha256")
        if sha256_bytes(q4_sequence.encode("ascii")) != chromosome["q4_sha256"]:
            fail("CHECKSUM_MISMATCH", f"final path {chr_name} q4 sequence hash mismatch")
        segments = chromosome.get("segments")
        if not isinstance(segments, list) or not segments:
            fail("INVALID_JSON", f"final path {chr_name}.segments must be a non-empty array")
        if extension is not None and len(segments) != len(q4_source_rows[chr_name]):
            fail("FINAL_PATH_MISMATCH", f"Final Path {chr_name} differs from q4 source mapping")
        rebuilt = []
        for segment_index, segment in enumerate(segments):
            if not isinstance(segment, dict):
                fail("INVALID_JSON", f"final path {chr_name} segment must be an object")
            segment_id = segment.get("segment_id")
            kind = segment.get("kind")
            if not segment_id or segment_id in segment_ids:
                fail("DUPLICATE_ID", f"invalid or duplicate Final Path segment_id={segment_id}")
            segment_ids.add(segment_id)
            segments_by_id[segment_id] = segment
            if kind not in enums["segment_kind"]:
                fail("INVALID_VALUE", f"segment {segment_id} has invalid kind")
            length = parse_int(segment.get("length"), f"segment {segment_id}.length", 1)
            evidence_ids = segment.get("evidence_ids")
            if not isinstance(evidence_ids, list):
                fail("INVALID_JSON", f"segment {segment_id}.evidence_ids must be an array")
            for evidence_id in evidence_ids:
                if evidence_id not in evidence:
                    fail("BROKEN_REFERENCE", f"segment {segment_id} references unknown evidence {evidence_id}")
            if extension is not None:
                qrow = q4_source_rows[chr_name][segment_index]
                expected_source = None if qrow["segment_kind"] == "gap" else {
                    "dataset": qrow["dataset_name"], "contig": qrow["contig_name"],
                    "start": int(qrow["source_start"]), "end": int(qrow["source_end"]),
                    "orientation": qrow["orientation"],
                }
                if (segment.get("source") != expected_source
                        or (kind == "gap") != (expected_source is None)
                        or length != int(qrow["q_end"]) - int(qrow["q_start"]) + 1
                        or evidence_ids != json.loads(qrow["evidence_ids_json"])):
                    fail("FINAL_PATH_MISMATCH", f"Final Path segment {segment_id} differs from q4 source mapping")
            event_id = segment.get("event_id")
            if event_id:
                if event_id not in events:
                    fail("BROKEN_REFERENCE", f"segment {segment_id} references unknown event {event_id}")
                if events[event_id]["status"] != "accepted":
                    fail("BROKEN_REFERENCE", f"segment {segment_id} references a non-accepted event")
                segment_event[segment_id] = event_id
            if kind == "gap":
                if segment.get("source") is not None or event_id:
                    fail("INVALID_VALUE", f"gap segment {segment_id} cannot have source/event")
                rebuilt.append("N" * length)
                continue
            if segment.get("orientation") not in enums["orientation"]:
                fail("INVALID_VALUE", f"segment {segment_id} has invalid orientation")
            source = segment.get("source")
            if not isinstance(source, dict) or set(source) != {"dataset", "contig", "start", "end", "orientation"}:
                fail("INVALID_JSON", f"segment {segment_id}.source has invalid shape")
            source_key = (source["dataset"], source["contig"])
            if source_key not in sources:
                fail("BROKEN_REFERENCE", f"segment {segment_id} references unknown source")
            start, end = validate_interval(source["start"], source["end"], f"segment {segment_id}.source")
            if end > len(sources[source_key]) or end - start + 1 != length:
                fail("INVALID_COORDINATE", f"segment {segment_id} source interval does not match length")
            orientation = source["orientation"]
            if orientation not in enums["orientation"]:
                fail("INVALID_VALUE", f"segment {segment_id} has invalid source orientation")
            if segment["orientation"] != orientation:
                fail("INVALID_VALUE", f"segment {segment_id} orientation differs from source")
            if q0_lineage is not None and not event_id:
                if not q0_lineage.covers(chr_name, source, evidence_ids):
                    fail("BROKEN_REFERENCE", f"source segment {segment_id} lacks frozen q0 provenance")
                targets = assignment_chromosomes[source_key]
                mode = "normal" if chr_name in targets else ("cross_chr_grt_usage" if targets else "grt_promoted")
                card_key = f"{source_key[0]}:{source_key[1]}:{chr_name}:{mode}"
                root_card_segments[card_key].add(segment_id)
            sequence = sources[source_key][start - 1 : end]
            rebuilt.append(sequence if orientation == "+" else reverse_complement(sequence))
            if kind in {"patch", "correction", "telomere"} and not event_id:
                fail("BROKEN_REFERENCE", f"LGZ segment {segment_id} lacks accepted event")
        if "".join(rebuilt) != q4_sequence:
            fail("FINAL_PATH_MISMATCH", f"Final Path segments do not reconstruct q4 chromosome {chr_name}")
    if chromosome_names != set(q4_records):
        fail("FINAL_PATH_MISMATCH", "Final Path chromosome set differs from q4 FASTA")

    for event_id, event in events.items():
        segment_id = event["final_path_segment_id"]
        if event["status"] == "accepted" and segment_id:
            if segment_id not in segment_ids:
                fail("BROKEN_REFERENCE", f"accepted event {event_id} references an unknown Final Path segment")
            if segment_event.get(segment_id) != event_id:
                fail("BROKEN_REFERENCE", f"accepted event {event_id} and segment {segment_id} are not bidirectional")
            source = event["source"]
            segment_source = segments_by_id[segment_id].get("source")
            if source is None or not isinstance(segment_source, dict) or (
                source["dataset"],
                source["contig"],
                int(source["start"]),
                int(source["end"]),
                source["orientation"],
            ) != (
                segment_source.get("dataset"),
                segment_source.get("contig"),
                int(segment_source.get("start", 0)),
                int(segment_source.get("end", 0)),
                segment_source.get("orientation"),
            ):
                fail("BROKEN_REFERENCE", f"accepted event {event_id} and segment source intervals disagree")
        elif event["status"] == "accepted" and event_is_path_producing(event):
            fail("BROKEN_REFERENCE", f"accepted path-producing event {event_id} lacks a Final Path segment")

    for usage_id, row in usage.items():
        if row["final_path_segment_id"] and row["final_path_segment_id"] not in segment_ids:
            fail("BROKEN_REFERENCE", f"usage {usage_id} references unknown Final Path segment")
        if row["status"] in {"accepted", "consumed"}:
            event = events[row["event_id"]]
            if event_is_path_producing(event) and not row["final_path_segment_id"]:
                fail("BROKEN_REFERENCE", f"usage {usage_id} for a path-producing event lacks a segment")

    used_contigs = unique_index(
        tables["metadata/grt_used_contigs.tsv"],
        "source_card_key",
        "metadata/grt_used_contigs.tsv",
    )
    card_event_ids = {}
    card_segment_ids = {}
    for source_card_key, row in used_contigs.items():
        source_key = (row["dataset_name"], row["contig_name"])
        if source_key not in sources:
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} references unknown source")
        for field, enum_name in (
            ("original_assignment", "original_assignment"),
            ("placement_mode", "placement_mode"),
            ("ref_alignment_status", "ref_alignment_status"),
            ("orientation", "orientation"),
        ):
            if row[field] not in enums[enum_name]:
                fail("INVALID_VALUE", f"used contig {source_card_key} has invalid {field}")
        if not row["target_chr"]:
            fail("INVALID_VALUE", f"used contig {source_card_key} has empty target_chr")
        anchor_start = parse_int(
            row["anchor_start"],
            f"used contig {source_card_key}.anchor_start",
            None if row["placement_mode"] == "normal" else 1,
        )
        expected_card_key = (
            f"{row['dataset_name']}:{row['contig_name']}:{row['target_chr']}:"
            f"{row['placement_mode']}"
        )
        if source_card_key != expected_card_key:
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} has a non-canonical card key")
        expected_mode = {
            "assigned": "normal",
            "unplaced": "grt_promoted",
            "cross_chr": "cross_chr_grt_usage",
        }[row["original_assignment"]]
        if row["placement_mode"] != expected_mode:
            fail(
                "INVALID_VALUE",
                f"used contig {source_card_key} placement disagrees with original assignment",
            )
        assigned_targets = assignment_chromosomes[source_key]
        expected_original_assignment = (
            "assigned"
            if row["target_chr"] in assigned_targets
            else ("cross_chr" if assigned_targets else "unplaced")
        )
        if row["original_assignment"] != expected_original_assignment:
            fail(
                "BROKEN_REFERENCE",
                f"used contig {source_card_key} disagrees with chr_assignments.tsv",
            )
        if row["placement_mode"] == "normal":
            baseline = assignment_baselines.get((*source_key, row["target_chr"]))
            if baseline is None:
                fail(
                    "BROKEN_REFERENCE",
                    f"normal used contig {source_card_key} lacks an assignment baseline",
                )
            if row["orientation"] != baseline["source_orientation"]:
                fail(
                    "BROKEN_REFERENCE",
                    f"normal used contig {source_card_key} orientation disagrees with chr_assignments.tsv",
                )
            if anchor_start != baseline["anchor_start"]:
                fail(
                    "BROKEN_REFERENCE",
                    f"normal used contig {source_card_key} anchor disagrees with chr_assignments.tsv",
                )
        ref_ids = parse_json(
            row["ref_evidence_ids_json"],
            f"used contig {source_card_key}.ref_evidence_ids_json",
            list,
        )
        event_ids = parse_json(
            row["accepted_event_ids_json"],
            f"used contig {source_card_key}.accepted_event_ids_json",
            list,
        )
        final_segment_ids = parse_json(
            row["final_path_segment_ids_json"],
            f"used contig {source_card_key}.final_path_segment_ids_json",
            list,
        )
        pairwise_ids = parse_json(
            row["pairwise_evidence_ids_json"],
            f"used contig {source_card_key}.pairwise_evidence_ids_json",
            list,
        )
        for label, values in (
            ("ref evidence", ref_ids),
            ("accepted event", event_ids),
            ("Final Path segment", final_segment_ids),
            ("pairwise evidence", pairwise_ids),
        ):
            if len(values) != len(set(values)):
                fail("DUPLICATE_ID", f"used contig {source_card_key} duplicates {label} links")
        pairwise_required = (extension is None or bool(display_peer_keys(
            row, assignment_chromosomes, used_contigs.values())))
        if (not ref_ids or not final_segment_ids or (pairwise_required and not pairwise_ids)
                or (not event_ids and not root_card_segments.get(source_card_key))):
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} has an incomplete trace chain")
        card_event_ids[source_card_key] = set(event_ids)
        card_segment_ids[source_card_key] = set(final_segment_ids)
        if any(value not in events or events[value]["status"] != "accepted" for value in event_ids):
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} references invalid accepted event")
        if any(value not in segment_ids for value in final_segment_ids):
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} references unknown segment")
        if any(value not in evidence for value in pairwise_ids):
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} references unknown pairwise evidence")
        if any(value not in evidence for value in ref_ids):
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} references unknown ref evidence")
        if any(evidence[value]["stage"] != "display_pairwise" for value in pairwise_ids):
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} pairwise evidence has the wrong role")
        if any(evidence[value]["status"] != "accepted" for value in pairwise_ids):
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} pairwise evidence is not accepted")
        if any(evidence[value]["stage"] != "assignment" for value in ref_ids):
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} ref evidence has the wrong role")
        if any(evidence[value]["status"] != "accepted" for value in ref_ids):
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} ref evidence is not accepted")
        for evidence_id in [*ref_ids, *pairwise_ids]:
            evidence_row = evidence[evidence_id]
            if (
                evidence_row["source_dataset"],
                evidence_row["source_contig"],
                evidence_row["source_start"],
                evidence_row["source_end"],
            ) != (
                row["dataset_name"],
                row["contig_name"],
                "1",
                str(len(sources[source_key])),
            ):
                fail(
                    "BROKEN_REFERENCE",
                    f"used contig {source_card_key} evidence {evidence_id} is not full-source evidence",
                )
        pairwise_parameters = [
            parse_json(
                evidence[value]["parameters_json"],
                f"evidence {value}.parameters_json",
                dict,
            )
            for value in pairwise_ids
        ]
        if any(parameters.get("role") != "display_pairwise" for parameters in pairwise_parameters):
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} lacks display-pairwise role metadata")
        pairwise_provenance = {parameters.get("provenance") for parameters in pairwise_parameters}
        if row["placement_mode"] == "normal":
            if pairwise_ids and pairwise_provenance != {"existing_main_view"}:
                fail("BROKEN_REFERENCE", f"normal used contig {source_card_key} must reuse main-view PAF")
            expected_prefix = layout.relative(f"runs/chr_{row['target_chr']}") + "/"
            if any(
                not (artifact_role(evidence[value]["raw_artifact_relpath"]) or "").startswith(expected_prefix)
                for value in pairwise_ids
            ):
                fail("BROKEN_REFERENCE", f"normal used contig {source_card_key} points outside chr-local PAFs")
            for evidence_id, parameters in zip(pairwise_ids, pairwise_parameters):
                pairwise = evidence[evidence_id]
                source_role = parameters.get("source_paf_role")
                if source_role not in {"query", "target", "both"}:
                    fail("INVALID_VALUE", f"normal pairwise evidence {evidence_id} lacks source PAF role")
                artifact_field = (
                    "query_artifact_relpath"
                    if source_role == "query"
                    else "target_artifact_relpath"
                )
                source_records = cached_read_fasta(
                    bundle_path(
                        bundle_root,
                        pairwise[artifact_field],
                        f"evidence {evidence_id} source-side FASTA",
                    ),
                    f"evidence {evidence_id} source-side FASTA",
                )
                if source_records.get(row["contig_name"]) != sources[source_key]:
                    fail(
                        "BROKEN_REFERENCE",
                        f"normal pairwise evidence {evidence_id} omits the full source contig",
                    )
        else:
            if pairwise_ids and pairwise_provenance != {"grt_supplement"}:
                fail("BROKEN_REFERENCE", f"promoted/cross used contig {source_card_key} requires supplemental PAF")
            for evidence_id in pairwise_ids:
                pairwise = evidence[evidence_id]
                query_records = cached_read_fasta(
                    bundle_path(
                        bundle_root,
                        pairwise["query_artifact_relpath"],
                        f"evidence {evidence_id} supplemental query",
                    ),
                    f"evidence {evidence_id} supplemental query",
                )
                if query_records != {row["contig_name"]: sources[source_key]}:
                    fail(
                        "BROKEN_REFERENCE",
                        f"supplemental evidence {evidence_id} query is not the full original source",
                    )
                cached_read_fasta(
                    bundle_path(
                        bundle_root,
                        pairwise["target_artifact_relpath"],
                        f"evidence {evidence_id} supplemental target",
                    ),
                    f"evidence {evidence_id} supplemental target",
                )
        ref_profiles = [evidence[value] for value in ref_ids]
        profile_parameters = [
            parse_json(
                profile["parameters_json"],
                f"evidence {profile['evidence_id']}.parameters_json",
                dict,
            )
            for profile in ref_profiles
        ]
        if any(profile.get("role") != "source_ref_profile" for profile in profile_parameters):
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} lacks source ref-profile evidence")
        expected_ref_raw = f"runs/{row['dataset_name']}_vs_ref/result.paf"
        expected_dataset_fasta = datasets_by_name[row["dataset_name"]]["fasta_relpath"]
        if any(
            not same_artifact(profile["query_artifact_relpath"], expected_dataset_fasta)
            or not same_artifact(profile["target_artifact_relpath"], reference["fasta_relpath"])
            or not same_artifact(profile["raw_artifact_relpath"], expected_ref_raw)
            for profile in ref_profiles
        ):
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} ref profile does not reuse ds-vs-ref PAF")
        target_profiles = [
            profile
            for profile in ref_profiles
            if profile["target_chr"] == row["target_chr"] and profile["target_start"]
        ]
        hit_chromosomes = {
            chromosome
            for profile in profile_parameters
            for chromosome in profile.get("hit_chromosomes", [])
        }
        try:
            source_hit_counts = {
                int(profile["source_hit_count"]) for profile in profile_parameters
            }
            target_hit_counts = {
                int(profile["target_hit_count"]) for profile in profile_parameters
            }
        except (KeyError, TypeError, ValueError):
            fail("INVALID_VALUE", f"used contig {source_card_key} has invalid ref-hit counts")
        if (
            len(source_hit_counts) != 1
            or len(target_hit_counts) != 1
            or min(source_hit_counts | target_hit_counts) < 0
        ):
            fail("INVALID_VALUE", f"used contig {source_card_key} has inconsistent ref-hit counts")
        source_hit_count = next(iter(source_hit_counts))
        target_hit_count = next(iter(target_hit_counts))
        if target_hit_count > source_hit_count:
            fail("INVALID_VALUE", f"used contig {source_card_key} target hits exceed source hits")
        status = row["ref_alignment_status"]
        if status in {"hit", "weak_hit", "multi_hit"} and not target_profiles:
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} status requires a target-chr ref hit")
        if status in {"hit", "weak_hit", "multi_hit"} and target_hit_count < 1:
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} lacks counted target-chr hits")
        if status in {"other_chr_only", "no_hit"} and target_profiles:
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} status forbids a target-chr ref hit")
        if status in {"other_chr_only", "no_hit"} and target_hit_count != 0:
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} counts a forbidden target-chr hit")
        if status == "no_hit" and (hit_chromosomes or source_hit_count != 0):
            fail("BROKEN_REFERENCE", f"no-hit used contig {source_card_key} has ref-hit evidence")
        if status == "other_chr_only" and (
            not hit_chromosomes or row["target_chr"] in hit_chromosomes
        ):
            fail("BROKEN_REFERENCE", f"other-chr used contig {source_card_key} has invalid ref-hit semantics")
        if status == "multi_hit" and source_hit_count <= 1:
            fail("BROKEN_REFERENCE", f"multi-hit used contig {source_card_key} lacks multiple ref hits")
        if status in {"hit", "weak_hit"} and source_hit_count != 1:
            fail("BROKEN_REFERENCE", f"single-hit used contig {source_card_key} has invalid ref-hit count")
        if status == "hit" and row["original_assignment"] != "assigned":
            fail("BROKEN_REFERENCE", f"ref-hit used contig {source_card_key} is not target-assigned")
        if status == "weak_hit" and row["original_assignment"] == "assigned":
            fail("BROKEN_REFERENCE", f"weak-hit used contig {source_card_key} is target-assigned")
        anchor_sources = {profile.get("anchor_source") for profile in profile_parameters}
        if status in {"other_chr_only", "no_hit"} and anchor_sources != {"grt_final_path"}:
            fail(
                "BROKEN_REFERENCE",
                f"used contig {source_card_key} requires an explicit LGZ-derived target anchor",
            )

    for event_id, event in events.items():
        if (
            event["status"] != "accepted"
            or event["source"] is None
            or not event_is_path_producing(event)
        ):
            continue
        source_card_key = event["source_card_key"]
        if source_card_key not in used_contigs:
            fail("BROKEN_REFERENCE", f"accepted event {event_id} lacks a used-contig card")
        card = used_contigs[source_card_key]
        source = event["source"]
        if (card["dataset_name"], card["contig_name"], card["target_chr"]) != (
            source["dataset"],
            source["contig"],
            event["chr"],
        ):
            fail("BROKEN_REFERENCE", f"accepted event {event_id} and used-contig card disagree")
        # Card orientation places the full contig in the main view. A path
        # slice may be reversed independently; its exact orientation is checked
        # against its Final Path segment above, including q4 reconstruction.
        if card["original_assignment"] != source["original_assignment"]:
            fail("BROKEN_REFERENCE", f"accepted event {event_id} and used-contig card placement disagree")
        if event_id not in parse_json(
            card["accepted_event_ids_json"],
            f"used contig {source_card_key}.accepted_event_ids_json",
            list,
        ):
            fail("BROKEN_REFERENCE", f"used-contig card does not point back to event {event_id}")
        if event["final_path_segment_id"] not in parse_json(
            card["final_path_segment_ids_json"],
            f"used contig {source_card_key}.final_path_segment_ids_json",
            list,
        ):
            fail("BROKEN_REFERENCE", f"used-contig card does not point to event {event_id} segment")
        if not any(
            evidence[evidence_id]["stage"]
            not in {"assignment", "display_pairwise"}
            for evidence_id in event["evidence_ids"]
        ):
            fail("BROKEN_REFERENCE", f"accepted event {event_id} lacks LGZ-stage evidence")

    expected_card_events = defaultdict(set)
    expected_card_segments = defaultdict(set)
    for event_id, event in events.items():
        if (
            event["status"] == "accepted"
            and event["source"] is not None
            and event_is_path_producing(event)
        ):
            expected_card_events[event["source_card_key"]].add(event_id)
            expected_card_segments[event["source_card_key"]].add(event["final_path_segment_id"])
    for source_card_key, retained_segments in root_card_segments.items():
        expected_card_segments[source_card_key].update(retained_segments)
    if set(used_contigs) != set(expected_card_segments):
        fail("BROKEN_REFERENCE", "used-contig cards do not exactly match retained path sources")
    for source_card_key in used_contigs:
        if (
            card_event_ids[source_card_key] != expected_card_events[source_card_key]
            or card_segment_ids[source_card_key] != expected_card_segments[source_card_key]
        ):
            fail("BROKEN_REFERENCE", f"used contig {source_card_key} reverse links are not exact")

    for usage_id, row in usage.items():
        if row["status"] not in {"accepted", "consumed"}:
            continue
        event = events[row["event_id"]]
        if usage_id not in event["usage_ids"]:
            fail("BROKEN_REFERENCE", f"event {row['event_id']} does not point back to usage {usage_id}")
        if event["final_path_segment_id"] != row["final_path_segment_id"]:
            fail("BROKEN_REFERENCE", f"usage {usage_id} and event Final Path segments disagree")

    attempts = unique_index(tables["metadata/grt_gap_attempts.tsv"], "attempt_id", "metadata/grt_gap_attempts.tsv")
    for attempt_id, row in attempts.items():
        if row["stage"] not in enums["event_stage"]:
            fail("INVALID_VALUE", f"gap attempt {attempt_id} has invalid stage")
        if row["status"] not in enums["event_status"]:
            fail("INVALID_VALUE", f"gap attempt {attempt_id} has invalid status")
        parse_int(row["candidate_count"], f"gap attempt {attempt_id}.candidate_count", 0)
        if row["accepted_event_id"] and row["accepted_event_id"] not in events:
            fail("BROKEN_REFERENCE", f"gap attempt {attempt_id} references unknown event")

    stage_rows = tables["metadata/grt_stage_status.tsv"]
    for row in stage_rows:
        stage = row["stage"]
        if row["status"] not in enums["stage_status"]:
            fail("INVALID_VALUE", f"stage {stage} is not successful")
        q_input_path = bundle_path(bundle_root, f"grt/q/{row['q_input_version']}.fa", f"stage {stage} q input")
        q_output_path = bundle_path(bundle_root, f"grt/q/{row['q_output_version']}.fa", f"stage {stage} q output")
        for label, path, value in (
            ("input", q_input_path, row["q_input_sha256"]),
            ("output", q_output_path, row["q_output_sha256"]),
        ):
            validate_sha256(value, f"stage {stage} q {label} SHA-256")
            if cached_sha256_file(path) != value:
                fail("CHECKSUM_MISMATCH", f"stage {stage} q {label} hash mismatch")
        if stage == terminal_stage:
            expected_donor = recipe["tel_donor_set_id"]
        elif stage == "finalize":
            expected_donor = ""
        else:
            expected_donor = recipe["donor_set_id"]
        if row["donor_set_id"] != expected_donor:
            fail("BROKEN_REFERENCE", f"stage {stage} uses unexpected donor set")
        cached_validate_artifact(
            row["checkpoint_relpath"],
            row["checkpoint_sha256"],
            f"stage {stage} checkpoint",
        )

    if current and q0_freeze:
        try:
            validate_repair_policy(
                bundle_root, stage_rows, q0_freeze, tables, sources, reference_records, events, evidence, q_fasta_cache,
                publication=publication, donors=donor_fasta_records,
            )
        except (OSError, ValueError, KeyError, TypeError, IndexError, SystemExit) as exc:
            fail("INVALID_REPAIR_AUTHORITY", f"invalid repair authority: {exc}")

    counts = ({"used_contigs": len(used_contigs),
               "supplemented_contigs": sum(row["placement_mode"] in {"grt_promoted", "cross_chr_grt_usage"}
                                           for row in used_contigs.values())} if publication else {})
    return {
        **counts,
        "workflow": schema["workflow"],
        "schema_version": package["schema_version"],
        "datasets": len(dataset_names),
        "sources": len(sources),
        "donor_sets": len(donor_sets),
        "evidence": len(evidence),
        "events": len(events),
        "segments": len(segment_ids),
        "q0_sha256": cached_sha256_file(q0_path),
        "q4_sha256": cached_sha256_file(q4_path),
    }


def check_step1_lineage(chrom, before, after, edits):
    """Check retained Q0 source identity even when different donors spell identical DNA."""
    from ..stage_io import slice_path, slice_segment

    length = sum(s['length'] for s in before)
    expected = []
    cursor = 0
    for e in sorted(edits, key=lambda e: e['edit']['input_start']):
        edit = e['edit']
        start, end = edit['input_start'], edit['input_end']
        if (start, end) != (e['q_before']['start'], e['q_before']['end']):
            fail('INVALID_REPAIR_AUTHORITY', 'Step1 public input differs from edit')
        expected.extend(slice_path(before, cursor, start - 1))
        cursor = end
        if src := e['source']:
            expected.append(dict(segment_kind='source', dataset_name=src['dataset'], contig_name=src['contig'],
                                 length=src['end'] - src['start'] + 1, source_start=src['start'],
                                 source_end=src['end'], orientation=src['orientation'],
                                 evidence_ids=e['evidence_ids'], new_donor=True))
        elif edit['replacement_length']:
            expected.append(dict(segment_kind='gap', length=edit['replacement_length'], evidence_ids=[]))
    expected.extend(slice_path(before, cursor, length))
    # Segment boundaries may differ (for example around an unresolved internal N-run).
    j = offset = 0
    for seg in expected:
        used = 0
        while used < seg['length']:
            if j >= len(after):
                fail('INVALID_REPAIR_AUTHORITY', 'Step1 lineage ends early')
            other = after[j]
            n = min(seg['length'] - used, other['length'] - offset)
            left, right = slice_segment(seg, used, used + n), slice_segment(other, offset, offset + n)
            keys = ('segment_kind',) if seg['segment_kind'] == 'gap' else (
                'segment_kind', 'dataset_name', 'contig_name', 'source_start', 'source_end', 'orientation')
            if left.get('new_donor'):
                # An event also records rejected alternatives; only the accepted proof travels with the segment.
                linked = bool(right['evidence_ids']) and set(right['evidence_ids']) <= set(left['evidence_ids'])
            else:
                linked = (left['evidence_ids'] == right['evidence_ids'] and
                          left.get('source_card_key', '') == right.get('source_card_key', ''))
            if not linked or any(left.get(k) != right.get(k) for k in keys):
                fail('INVALID_REPAIR_AUTHORITY', f'Step1 source lineage differs on {chrom}')
            used += n
            offset += n
            if offset == other['length']:
                j += 1
                offset = 0
    if j != len(after) or offset:
        fail('INVALID_REPAIR_AUTHORITY', 'Step1 lineage ends late')


def validate_reference_locality(root, cps, prepare, lengths, refs, frozen, artifact, require):
    """A declared locality must be one bound, canonical snapshot shared by Step1-3.

    Missing or tampered snapshots are integrity errors (never a silent v1
    fallback). ``CGAT_STRICT_VERIFY=1`` recomputes it from the bound PAFs.
    """
    import os
    from ..donor_assignment_policy import locality_snapshot
    from ..reference_locality import LocalityError, ReferenceLocality, workspace_locality

    payloads = {stage: artifact(stage, locality_snapshot(stage)).read_bytes() for stage in ("step1", "step2", "step3")}
    require(len(set(payloads.values())) == 1, "stage reference locality snapshots differ")
    try:
        locality = ReferenceLocality.from_bytes(payloads["step1"])
    except (ValueError, LocalityError):
        require(False, "invalid reference locality snapshot")
    require(list(locality.axes) == sorted(refs), "reference locality axes differ from the recipe")
    require({key: c["length"] for key, c in locality.profiles.items()} == dict(lengths),
            "reference locality sources differ from the frozen donor sources")
    bound = {workspace_join(root, r["path"]): r["sha256"] for r in prepare["inputs"]}
    for ds, info in locality.document["datasets"].items():
        require(info.get("paf_sha256") == bound.get(workspace_join(root, f"runs/{ds}_vs_ref/result.paf")),
                "reference locality is not bound to the prepared PAF: " + ds)
    if os.environ.get("CGAT_STRICT_VERIFY") == "1":
        cuts = {(r["source"]["dataset"], r["source"]["contig"]): [tuple(e) for e in r["forbidden_edges"]]
                for r in frozen["sources"] if r.get("forbidden_edges")}
        try:
            recomputed = workspace_locality(root, lengths, sorted(refs), prepare["inputs"], cuts=cuts)
        except Exception as exc:  # any drift in bound inputs is an integrity error
            require(False, f"reference locality cannot be recomputed: {exc}")
        require(recomputed.payload == locality.payload, "reference locality differs from its bound inputs")
    return locality


def _validate_v3_refills(payload, events, evidence, members, donors, sources, artifact, require, *,
                         publication=False, assignment=None, step2_reads_assay=None):
    """Replay emitting pairs on the sealed working axis, once per chromosome/round."""
    from ..common import sha256_ascii, reverse_complement
    from ..stage_io import path_sequence, slice_path
    from ..stage_alignment import (REFILL_ADMISSION, REFILL_RANKING, build_flanks, iter_paf,
                                   refill_flank_rejection, _competition, _refill_pair, refill_consistency,
                                   member_source_interval, compose_orientation, FLANK_LENGTH,
                                   REANCHOR_POLICY, refill_support, guide_for_pair, wide_anchor_ok,
                                   refill_anchor_interval, dense_array, assay_trims, _rival_pairs)
    policy = payload.get('refill_parameters', {})
    if policy.get('admission', {}).get('policy') != 'paired_cigar_v3':
        return
    require(policy['admission'] == REFILL_ADMISSION and policy['ranking'] == REFILL_RANKING,
            'invalid paired CIGAR v3 recipe')
    legacy = not publication and previous_decision_policy('step2', payload)
    enhanced = 'reanchor' in policy
    require(not enhanced or (not legacy and policy['reanchor'] == REANCHOR_POLICY), 'invalid reanchor recipe')
    flank_trims = payload.get('reads_flank_trims', {})
    if enhanced and step2_reads_assay is not None:
        sealed = assay_trims(step2_reads_assay)
        require(sealed == step2_reads_assay.get('reads_flank_trims', sealed) and
                (not flank_trims or flank_trims == sealed), 'inconsistent Step2 reads trims')
        flank_trims = sealed
    historical = legacy and payload['correction_parameters']['source_structural_support']['decision_policy'] != 'repair_decisions_v22'
    from .fast import emitting_refills, refill_projection_path, check_refill_removal
    from ..source_intervals import retained_context, context_conflict, overlaps
    groups = defaultdict(list)
    writes, contexts = defaultdict(list), defaultdict(list)
    for event in emitting_refills(events.values(), require):
        records = [evidence[k] for k in event['evidence_ids'] if evidence[k]['evidence_type'] in
                   ('corrected_gap_flank_refill', 'post_filter_gap_flank_refill')]
        require(len(records) == 1, 'missing or ambiguous refill pair')
        record = records[0]
        params = json.loads(record['parameters_json'])
        require(all(params.get(k) == v for k,v in policy.items()), 'refill decision pin differs')
        groups[record['raw_artifact_relpath']].append((event, record, params))
    for raw, group in groups.items():
        first, rec, recipe = group[0]
        chrom, ds = first['chr'], rec['donor_set_id']
        second = rec['evidence_type'] == 'post_filter_gap_flank_refill'
        name = 'round2' if second else 'round1'
        version = 'q1_corrected_filtered' if second else 'q1_corrected'
        projection = artifact('step2', recipe['flank_projection_relpath'])
        require('/refill/'+name+'/' in raw and projection.parent == artifact('step2', raw).parent
                and sha256_file(projection) == recipe['flank_projection_sha256'], 'relocated refill projection')
        doc = json.loads(projection.read_bytes())
        path = refill_projection_path(doc, chrom, version, require)
        cursor = doc['q_length']
        work = {chrom: path_sequence(path, sources)}
        require(cursor == len(work[chrom]) and
                sha256_ascii(work[chrom]) == doc['q_chromosome_sha256'], 'changed refill working sequence')
        width = recipe.get('flank_width', FLANK_LENGTH)
        require(width == FLANK_LENGTH or (enhanced and width in REANCHOR_POLICY['flank_bp'] and
                f'/wide_{width}/' in raw), 'invalid refill width')
        flanks, gaps, mapping = build_flanks('q1_corrected_'+name, [chrom], work, width=width, paths={chrom: path})
        queries = dict(flanks)
        for gap in gaps:
            gap['refill_admission'] = True
        selected = {n for _,_,p in group for n in p['paf_lines']}
        objects = {e['corrected_object_id'] for e,_,_ in group}
        hits, observations = {}, defaultdict(list)
        for hit in iter_paf(artifact('step2', raw), mapping, {k:len(v) for k,v in donors[ds].items()}):
            if hit['object_id'] in objects:
                observations[hit['query']].append(hit)
            if hit['line_number'] in selected:
                hits[hit['line_number']] = hit
        for event, record, params in group:
            require(record['donor_set_id'] == ds and event['chr'] == chrom and
                    record['evidence_type'] == rec['evidence_type'] and
                    params['flank_projection_sha256'] == recipe['flank_projection_sha256'] and
                    params.get('flank_width', FLANK_LENGTH) == width and
                    params['working_query_space'] == ('q1_after_correction_round1_filter' if second else
                                                      'q1_after_mummer_corrections'), 'wrong refill frame')
            left, right = [hits[n] for n in params['paf_lines']]
            target = left['target']
            donor = donors[ds][target]
            gap = mapping[left['query']][0]
            dataset_by_target = {t: m["dataset_name"] for (d, t), m in members.items() if d == ds}
            axes = []
            for hit, side in zip((left,right),'LR'):
                require(hit['target'] == target and hit['strand'] == left['strand'] and hit['side'] == side
                        and hit['object_id'] == event['corrected_object_id'] and
                        not refill_flank_rejection(hit, queries[hit['query']], donor, strict=params['flush_required']),
                        'invalid refill cut transcript')
                axes.append(_competition([hit], observations[hit['query']], dataset_by_target, legacy=legacy))
            lower, upper = (left,right) if left['strand'] == '+' else (right,left)
            span = upper['tstart'] - lower['tend']
            start, stop = sorted([lower['tend'], upper['tstart']])
            k = max(0,-span)
            spans = [k, k]
            reference = not legacy and assignment is not None and chrom in assignment.axes
            consensus, guides, trim_proof = {}, {}, {}
            stats = dict(dense_array=enhanced and dense_array(*axes))
            if enhanced and not params['flush_required']:
                # Rebuild all voters from this same sealed PAF, including
                # competitors which did not themselves make the final cut.
                arms = []
                for chosen in (left, right):
                    observed = observations[chosen['query']]
                    valid = [dict(h) for h in observed]
                    valid = [h for h in valid if not refill_flank_rejection(
                        h, queries[h['query']], donors[ds][h['target']])]
                    _competition(valid, observed, dataset_by_target)
                    arms.append(valid)
                consensus, guides = refill_support(gap, *arms, queries,
                    {t: members[ds,t] for t in dataset_by_target}, donors[ds], work, path, stats, assignment)
            guide = guide_for_pair(guides, left, right, start, stop) if k else None
            require(wide_anchor_ok(left, right, width) and not stats.get('dense_array') and span and span <= policy['max_fill_length'] and
                    (not enhanced or _rival_pairs(left, right) <= REANCHOR_POLICY['max_copy_disambig_rivals']) and
                    k == params['overlap_bp'] and not (k and params['flush_required']) and
                    not (k and stats.get('guide_continuous_unique') and not guide) and
                    guide == params.get('guide_overlap'), 'unsafe refill splice')
            member = members[ds,target]
            if enhanced:
                require(tuple(params.get('anchor_source_interval', ())) == refill_anchor_interval(member, left, right, guide),
                        'wrong refill support interval')
            if guide:
                spans = guide['copy_spans']
            else:
                require(k <= REFILL_ADMISSION['max_overlap_bp'] and
                        not _refill_pair(left,right,gap,queries,donor,start,stop,k,work,historical=historical,
                                         legacy=legacy, reference=reference, spans=spans, consensus=consensus,
                                         flank_trim_overrides=flank_trims if enhanced else None,
                                         trim_proof=trim_proof), 'unsafe refill splice')
                if not legacy:
                    require(refill_consistency(left, right, gap, member, start, stop, spans,
                                               assignment if reference else None, path, policy['max_fill_length'],
                                               near_cut=enhanced, overlap=bool(k),
                                               local_copy_disambig=bool(left['rival'] or right['rival'])) is not None,
                            'ambiguous refill reference locus')
            require(trim_proof == params.get('trim_proof', {}), 'unverified refill trim authority')
            src = event['source']
            require((src['dataset'],src['contig'],src['orientation']) ==
                    (member['dataset_name'],member['contig_name'],compose_orientation(member['orientation'],left['strand']))
                    and (src['start'],src['end']) == member_source_interval(member,start+1,stop),
                    'refill donor slice differs from alignment')
            edit = event['edit']
            l,r = left['trim']+spans[0],right['trim']+spans[1]
            a,b = gap['start0']-l,gap['end0']+r
            seq = donor[start:stop]
            if left['strand'] == '-':
                seq = reverse_complement(seq)
            require((edit['input_start'],edit['input_end'],edit['trim_left'],edit['trim_right']) == (a+1,b,l,r)
                    and sha256_ascii(seq) == edit['replacement_sequence_sha256'], 'refill edit differs from proof')
            check_refill_removal(edit, path, require)
            key = chrom, version
            reads = retained_context((a,b)) if k else ()
            require(not any(overlaps((a,b), old) for old in writes[key]) and
                    not context_conflict((a,b), reads, writes[key], contexts[key]),
                    'refill retained context consumed by another edit')
            if reads:
                reservation = params.get('source_interval_authorization')
                if reservation is not None:
                    require(reservation.get('retained_context') == [list(pair) for pair in reads],
                            'refill reservation differs from retained arms')
                require(reads[0][0] >= 0 and reads[1][1] <= cursor and
                        all(len(parts)==1 and parts[0]['segment_kind']=='source' for parts in
                            (slice_path(path,reads[0][0],gap['start0']), slice_path(path,gap['end0'],reads[1][1]))),
                        'insufficient retained arms')
            if k:
                require(not any((s['dataset_name'],s['contig_name']) == (src['dataset'],src['contig']) for s in path),
                        'overlap donor live')
            writes[key].append((a,b))
            contexts[key].extend(reads)


def _validate_v4_terminals(payload, events, evidence, members, donors, records, artifact, require,
                           frozen, policy=None, step3_reads_assay=None):
    """Replay the selected raw screen and splice even for proof-free local donors."""
    try:
        import lgz_step3 as tel
    except ModuleNotFoundError:
        from ... import lgz_step3 as tel
    from ..mummer import iter_mummer_coords
    from ..common import wrapped_fasta_sha256, stable_id
    from ..reference_locality import TERMINAL_OVERHANG
    from ..source_intervals import SourceAuthorization, SourceKey

    if payload.get('engine_sha256') != tel.STEP3_PROTOCOL_SHA256:
        require(payload.get('parameters', {}).get('anchor_proof') != 'terminal_unique_anchor_v2',
                'inconsistent terminal protocol')
        return False
    q2, q3 = records['q2'], records['q3']
    require(set(q2) == set(q3), 'terminal chromosome set changed')
    ds, rules = payload['tel_donor_set_id'], payload['rules']
    member_map = {name: m for (key, name), m in members.items() if key == ds}
    lengths = {key: len(seq) for key, seq in donors[ds].items()}
    fences = {SourceKey(**s['source']): s['forbidden_edges'] for s in frozen['sources'] if s.get('forbidden_edges')}
    authorization = SourceAuthorization({}, {}, {}, fingerprint='', fences=fences)
    authorization.assignment_policy = policy
    accepted = {}
    if policy:
        audit = json.loads(artifact('step3', 'grt/evidence/step3/assignment_decisions.json').read_bytes())
        for row in audit:
            if row['outcome'] == 'accepted':
                require(row['event_id'] not in accepted, 'multiple accepted terminal candidates')
                accepted[row['event_id']] = row
    extensions = {}
    for event in events.values():
        if event['stage'] != 'step3' or event['status'] != 'accepted':
            continue
        chrom = event['chr']
        edit = event.get('edit') or {}
        end = edit.get('terminal')
        require(event['action'] == 'extend_telomere' and edit.get('operation') == 'replace_terminal' and
                end in ('5prime', '3prime') and (chrom, end) not in extensions and
                event['q_before']['version'] == 'q2' and event['q_after']['version'] == 'q3',
                'invalid terminal edit')
        left = end == '5prime'
        original = q2[chrom]
        offset = 0 if left else max(0, len(original)-tel.ALIGNMENT_QUERY_WINDOW)
        target = original[offset:offset+tel.ALIGNMENT_QUERY_WINDOW]
        name = f'{chrom}__{end}'
        def selected(kind):
            rows = [evidence[k] for k in event['evidence_ids'] if evidence[k]['evidence_type'] == kind
                    and evidence[k]['status'] == 'accepted']
            require(len(rows) == 1 and rows[0]['target_chr'] == chrom and rows[0]['q_version'] == 'q2'
                    and rows[0]['q_source_sha256'] == payload['q2_sha256'], 'missing or relocated terminal evidence')
            return rows[0], json.loads(rows[0]['parameters_json'])
        screen, sp = selected('mummer_telomere_anchor')
        mapping, params = selected('minimap2_terminal_overlap_validation')
        require(screen['donor_set_id'] == ds and screen['query_sha256'] == wrapped_fasta_sha256([(name, target)])
                and mapping['target_sha256'] == wrapped_fasta_sha256([(name+'__q2', target)]),
                'terminal screen on different Q2 end')
        hits = iter_mummer_coords(artifact('step3', screen['raw_artifact_relpath']), 'step3', name,
                                  len(target), member_map, lengths)
        hit = next((h for h in hits if h['line_number'] == sp['mummer_line']), None)
        require(hit is not None, 'missing terminal screen line')
        candidates = tel.extract_terminal_candidates(chrom, end, event['object_id'], [hit], member_map,
                                                     donors[ds], rules, authorization=authorization)
        require(len(candidates) == 1 and candidates[0]['outcome'] == 'candidate', 'invalid terminal extraction')
        c = candidates[0]
        cid = c['candidate_id']
        require(screen['evidence_id'] == stable_id('ev-step3-mummer', cid, 22) and
                mapping['evidence_id'] == stable_id('ev-step3-minimap', cid, 22) and
                mapping['query_sha256'] == wrapped_fasta_sha256([(cid, c['extract_sequence'])]),
                'terminal extraction differs from bound query')
        c.update(mummer_target_start=offset+hit['query_min'], mummer_target_end=offset+hit['query_max'])
        trials = [t for t in params['splice_trials'] if t['outcome'] == 'accepted']
        require(len(trials) == 1, 'missing selected terminal splice')
        trial = trials[0]
        rows = tel.parse_candidate_paf(artifact('step3', mapping['raw_artifact_relpath']), c, name+'__q2',
                                       len(target), offset, len(original))
        if isinstance(params.get('terminal_read_proof'), dict) and params['terminal_read_proof'].get('probe_id'):
            c['probe_id'] = params['terminal_read_proof']['probe_id']
        tel.validate_candidate_alignment(c, [r for r in rows if r['line_number'] == trial['minimap_line']],
                                         member_map[hit['ref_record']], lengths[hit['ref_record']], len(original),
                                         q2_sequence=original, rules=rules, reads_assay=step3_reads_assay)
        require(c['outcome'] == 'candidate', 'unsafe terminal splice: '+c['reason'])
        for record, prefix, axis in ((screen, 'extract_', 'mummer_'), (mapping, 'used_', '')):
            require(all(record[k] == c[k] for k in ('source_dataset', 'source_contig', 'orientation')) and
                    all(int(record[k]) == c[prefix+k] for k in ('source_start', 'source_end')) and
                    all(int(record[k]) == c[axis+k] for k in ('target_start', 'target_end')),
                    'terminal evidence differs from replay')
        cut = c['q2_cut_after']
        max_disp = (tel.MAX_VERIFIED_TERMINAL_DISPLACEMENT
                    if c.get('terminal_read_proof') else params['max_terminal_displacement'])
        require(all(trial[k] == c[k] for k in ('q2_cut_after','used_source_start','used_source_end')) and
                params['max_terminal_displacement'] == payload.get('parameters', {}).get('max_terminal_displacement', 500) and
                params['max_terminal_displacement'] in (500, tel.MAX_TERMINAL_DISPLACEMENT) and
                c['q2_displaced_bp'] <= max_disp and
                params['q2_displaced_bp'] == c['q2_displaced_bp'] and params['q2_cut_after'] == cut and
                edit['q2_cut_after'] == cut and edit['alignment_target_start'] == c['target_start'] and
                edit['alignment_target_end'] == c['target_end'] and
                edit['replacement_sequence_sha256'] == c['used_sequence_sha256'], 'terminal edit differs from splice')
        src = event['source']
        require((src['dataset'],src['contig'],src['orientation'],src['start'],src['end']) ==
                (c['source_dataset'],c['source_contig'],c['orientation'],c['used_source_start'],c['used_source_end']),
                'terminal source differs from splice')
        if policy and chrom in policy.axes:
            row = accepted.pop(event['event_id'], None)
            require(row and row['mummer_evidence_id'] == screen['evidence_id'] and
                    row['minimap_evidence_id'] == mapping['evidence_id'] and
                    all(row[k] == c[k] for k in ('candidate_id','chr','terminal','object_id','orientation',
                        'extract_source_start','extract_source_end','used_source_start','used_source_end',
                        'source_dataset','source_contig','minimap_line','target_start','target_end','q2_cut_after')),
                    'terminal assignment differs from splice')
            if row['assignment_decision'].get('reason') == TERMINAL_OVERHANG:
                require(row.get('anchor_source_interval') == list(c['anchor_source_interval']),
                        'terminal overhang screen hull differs from splice')
        start = c['used_record_start']-c['extract_record_start']
        used = c['extract_sequence'][start:start+src['end']-src['start']+1]
        expect = 1 if left else len(q3[chrom])-len(used)+1
        require((event['q_after']['start'], event['q_after']['end']) == (expect, expect+len(used)-1),
                'terminal placement differs from splice')
        extensions[chrom, end] = cut, used
    require(not accepted, 'orphan accepted terminal splice')
    for chrom, seq in q2.items():
        a, prefix = extensions.get((chrom, '5prime'), (0, ''))
        b, suffix = extensions.get((chrom, '3prime'), (len(seq), ''))
        out = q3[chrom]
        require(a <= b and len(out) == len(prefix)+b-a+len(suffix) and out[:len(prefix)] == prefix and
                out[len(out)-len(suffix):] == suffix and all(
                    seq[a+i:a+min(i+1048576,b-a)] == out[len(prefix)+i:len(prefix)+min(i+1048576,b-a)]
                    for i in range(0, b-a, 1048576)), 'terminal edits do not reconstruct Q3')
        for end in ('5prime', '3prime'):
            before = tel.terminal_signal(seq, end, rules)['present']
            after = tel.terminal_signal(out, end, rules)['present']
            require((not before and after) if (chrom, end) in extensions else before == after,
                    'terminal signal preflight failed')
    return True


def _replay_anchor_proof(locus, candidate, role, working, bound, require, *, historical=False):
    """Only a pinned, read-only legacy receipt may omit the v1 insert screen."""
    chrom = candidate['chr']
    legacy = historical and bound['schema'] == 'two_discriminating_target_flanks_v1'
    if role == 'addition' and not legacy:
        screen = bound.get('insert_screen') or {}
        require(screen.get('interval') == [candidate['source_start']-1, candidate['source_end']] and
                screen.get('target') == chrom, 'missing or relocated insert screen')
    # Recompute the entire record, including exclusive support and the digest
    # over all intersecting native rows, not just the locality classifier input.
    prove = locus._prove_v1 if legacy else locus.prove
    proof = prove(candidate, role, {chrom: working})
    require(proof and candidate['assignment_anchor_proof'] == bound, 'invalid or relocated donor anchor proof')
    return proof


def _replay_donor_decision(row, profile, local, proof, locus, require, *, historical=False):
    from ..donor_assignment_policy import ReadsSpliceProof, assess_donor, assess_donor_v2, screen_proof_free_addition

    recorded = row['assignment_decision']
    role, chrom = recorded['role'], row['chr']
    decision = (assess_donor_v2(profile, local, target_chr=chrom, role=role, anchor_proof=proof)
                if local is not None else assess_donor(profile, target_chr=chrom, role=role, anchor_proof=proof))
    if not historical and (proof is None or isinstance(proof, ReadsSpliceProof)):
        decision = screen_proof_free_addition(decision, locus, row, role)
    require(decision.status == recorded['status'] and decision.tier == recorded['tier']
            and decision.reason == recorded['reason'], 'invalid recorded donor policy decision')
    if row['outcome'] == 'accepted':
        require(decision.status == 'allowed', 'ineligible accepted donor')


def validate_repair_policy(root, stages, frozen, tables, sources, refs, events, evidence, q_records, *, publication=False, donors=None):
    """Replay new repair authority only when the producer declared it."""
    from ..donor_assignment_policy import (
        LocusAssignmentPolicy, LocusEvidence, SNAPSHOT, SCOPE_POLICY,
        locality_snapshot, policy_class, reads_splice_proof, snapshot,
    )
    from ..structural_support import DOVETAIL, verify_dovetail, forward_slice, paf_fields
    from ..reference_locality import TERMINAL_OVERHANG
    from ..stage_io import load_q_paths, slice_path, slice_segment, q_rows_for_paths, json_hash
    from ..repair_structural import guideless_inputs, matrix_pairs, rival_placements, rival_pair_index

    def require(test, msg):
        if not test:
            fail("INVALID_REPAIR_AUTHORITY", msg)

    def file(path):
        return bundle_path(root, path, "repair authority")

    def document(path):
        return json.loads(file(path).read_bytes())

    cps = {
        s["stage"]: document(s["checkpoint_relpath"])
        for s in stages
        if s["stage"] in ("donor_freeze", "step1", "step2", "step3")
    }
    validate_step2_receipt(root, cps["step2"], events.values(), require_current=publication)
    from .fast import validate_refill_storage
    archives = validate_refill_storage(root, cps["step2"], events.values())

    def artifact(stage, name):
        p = file(name)
        h = sha256_file(p)
        hashes = cps[stage]["output_hashes"]
        require(
            hashes.get(name, hashes.get(p.relative_to(root).as_posix())) == h,
            "unbound repair artifact: " + name,
        )
        return p

    def optional_assay(stage):
        rel = f"grt/evidence/{stage}/reads_assay.json"
        hashes = cps[stage].get("output_hashes", {})
        if rel not in hashes and not any(k.endswith(f"/evidence/{stage}/reads_assay.json") for k in hashes):
            return None
        return json.loads(artifact(stage, rel).read_bytes())

    step2_reads_assay = optional_assay("step2")
    step3_reads_assay = optional_assay("step3")

    members = {(m['donor_set_id'],m['fasta_record_name']):m for m in tables['metadata/grt_donor_members.tsv']}
    def replay_refills(assignment=None):
        _validate_v3_refills(cps['step2']['fingerprint_payload'], events, evidence, members, donors, sources,
                             artifact, require, publication=publication, assignment=assignment,
                             step2_reads_assay=step2_reads_assay)
    def replay_terminals(policy=None):
        return _validate_v4_terminals(cps['step3']['fingerprint_payload'], events, evidence, members, donors,
                                      q_records, artifact, require, frozen, policy, step3_reads_assay=step3_reads_assay)

    prepare = cps["donor_freeze"].get("fingerprint_payload", {})
    binding = prepare.get("assignment_policy")
    if binding is None and not cps["step1"].get("fingerprint_payload", {}).get("assignment_policy"):
        replay_refills()
        replay_terminals()
        validate_step1_ledger(root, cps["step1"], events.values(), require_current=publication)
        require(
            not workspace_join(root, SNAPSHOT).exists()
            and not any(e.get("reason") == DOVETAIL for e in events.values()),
            "undeclared repair policy",
        )
        return

    lengths = {(r["source"]["dataset"], r["source"]["contig"]): r["length"] for r in frozen["sources"]}
    cls = policy_class(binding)
    pins = prepare.get("locality_policy") or {}
    locality_active = cls is LocusAssignmentPolicy or pins.get("donor_scope_policy") == SCOPE_POLICY
    locality = None
    if locality_active:
        locality = validate_reference_locality(root, cps, prepare, lengths, refs, frozen, artifact, require)
    doc = snapshot(tables["metadata/chr_assignments.tsv"], lengths, refs)
    policy = cls(doc, lambda: locality) if cls is LocusAssignmentPolicy else cls(doc)
    if locality_active:
        policy.locality_loader = lambda: locality
    require(
        binding is None or binding == {**policy.binding, "axes": sorted(refs)},
        "assignment snapshot differs from prepare",
    )
    require(
        artifact("step1", SNAPSHOT).read_bytes() == policy.payload,
        "assignment snapshot differs from original recipe",
    )
    terminals_replayed = replay_terminals(policy)
    locus = LocusEvidence(root, sources, prepare["inputs"])
    locus.reference = refs
    locus.receipt_v2 = cls is LocusAssignmentPolicy
    policy.locus = locus
    replay_refills(policy)
    from ..stage_io import gap_objects, suppression_digest, STAGE0_BEFORE_MUMMER, stable_id
    from ..stage_replay import Stage0Cuts, boundary_after_edits, replay_round_records

    digests = {}
    early = [e for e in events.values() if e['reason'] == DOVETAIL and e['stage'] == 'step1']
    has_stage0 = cps['step1']['fingerprint_payload'].get('stage0_dovetail') == STAGE0_BEFORE_MUMMER
    require(not early or has_stage0, 'undeclared Stage-0 precedence')
    require(all(e['stage'] in ('step1', 'step2') for e in events.values() if e['reason'] == DOVETAIL),
            'invalid guideless stage')
    mask = [e['suppressed'] for e in early]
    cuts = Stage0Cuts(early)
    # Reconstruct gap identities on pristine Q0, never from candidate coordinates.
    # Scan each needed chromosome only once (including the closure check below).
    frozen_gap_loci = {}
    def gap_locus(chrom, object_id):
        if chrom not in frozen_gap_loci:
            frozen_gap_loci[chrom] = {g['object_id']: (g['start0'] + 1, g['end0'])
                                      for g in gap_objects(chrom, 'q0', q_records['q0'][chrom])}
        return frozen_gap_loci[chrom].get(object_id)

    bound_ids = set()
    historical_patch = historical_splice_policy('step1', cps['step1'])
    legacy_patch = historical_patch and not previous_decision_policy('step1', cps['step1']['fingerprint_payload'])
    for candidate in checked_candidates(root, cps['step1'], events.values(), require_current=publication or not historical_patch):
        chrom = candidate['chr']
        locus_q0 = tuple(cuts.frozen(chrom, int(candidate[k])) for k in ('target_start', 'target_end'))
        require(gap_locus(chrom, candidate['object_id']) == locus_q0,
                'ordinary Step1 target differs from frozen gap object')
        if candidate['event_id']:
            event = events.get(candidate['event_id'])
            require(event and (event['stage'], event['chr'], event['object_id']) == ('step1', chrom, candidate['object_id']),
                    'Step1 event and candidate identify different frozen objects')
            if candidate['action'] == 'patch' and event['source'] and not legacy_patch:
                from ..splice import conserved_ends
                from ..common import reverse_complement
                src = event['source']
                fill = sources[src['dataset'],src['contig']][src['start']-1:src['end']]
                if src['orientation'] == '-':
                    fill = reverse_complement(fill)
                q = q_records['q0'][chrom]
                a, b = (cuts.frozen(chrom, int(candidate[k])) for k in ('input_start','input_end'))
                require((a,b) == (event['edit']['input_start'],event['edit']['input_end']) and
                        conserved_ends(q[a-1:locus_q0[0]-1], q[locus_q0[1]:b], fill),
                        'unverified displaced Step1 tip')
        for field in ('input_start', 'input_end', 'target_start', 'target_end'):
            if 'q0_' + field in candidate:
                require(int(candidate['q0_' + field]) == cuts.frozen(chrom, int(candidate[field])),
                        'published candidate differs from projected Q0 locus')
        for kind in ('mummer', 'validation'):
            eid = stable_id('ev-step1-' + kind, candidate['candidate_id'], 22)
            if eid not in evidence and kind == 'validation':
                continue
            require(eid in evidence, 'missing ordinary Step1 evidence')
            row = evidence[eid]
            require(eid not in bound_ids and row['target_chr'] == chrom and row['q_version'] == 'q0'
                    and (int(row['target_start']), int(row['target_end'])) == locus_q0,
                    'ordinary Step1 evidence differs from projected candidate locus')
            bound_ids.add(eid)
    require(all(eid in bound_ids for eid, r in evidence.items() if r['stage'] in ('step1', 'candidate_validation')
                and r['evidence_type'] != DOVETAIL and r['q_version'] == 'q0'),
            'ordinary Step1 evidence has no bound candidate')
    if early:
        rows = tables['metadata/grt_q_segments.tsv']
        _, frozen_paths, frozen_records = load_q_paths(
            root, 'q0', rows, sources, record_map=q_records.get('q0'), verify_sequences=True
        )
        _, q1_paths, q1_records = load_q_paths(root, 'q1', rows, sources, record_map=q_records.get('q1'))
        stage1_events = [e for e in events.values() if e['stage'] == 'step1']
        intermediate = dict(frozen_paths)
        for chrom, intervals in cuts.by_chr.items():
            path = frozen_paths[chrom]
            retained = []
            cursor = 0
            for a, b, _ in intervals:
                require(any(e['chr'] == chrom and gap_locus(chrom, e['object_id']) == (a, a + 99) and
                            e['q_before']['start'] == a for e in early), 'wrong frozen gap object')
                retained.extend(slice_path(path, cursor, a - 1))
                cursor = b
            retained.extend(slice_path(path, cursor, len(frozen_records[chrom])))
            intermediate[chrom] = retained
        for chrom, sequence in frozen_records.items():
            edits = [e for e in stage1_events if e['chr'] == chrom and e.get('edit')
                     and e['status'] in ('accepted', 'superseded')]
            replayed = replay_round_records({chrom: sequence}, edits, sources)
            require(replayed[chrom] == q1_records[chrom], 'Step1 events do not replay from frozen Q0 to Q1')
            check_step1_lineage(chrom, frozen_paths[chrom], q1_paths[chrom], edits)
    for stage in ("step1", "step2", "step3"):
        historical = not publication and historical_splice_policy(stage, cps[stage])
        # v19 is read-only but its exact proofs already bind the insert screen.
        legacy_proof = historical and not previous_decision_policy(
            stage, cps[stage]['fingerprint_payload'], require_exact_screen=True)
        require(
            cps[stage]["fingerprint_payload"].get("assignment_policy") == policy.binding
            and cps[stage]["fingerprint_payload"].get("assignment_proof_inputs")
            == json_hash([prepare["inputs"], prepare.get("repair_matrix_manifest_sha256")]),
            "stage assignment authority differs",
        )
        if locality_active:
            declared_locality = cps[stage]["fingerprint_payload"].get("reference_locality") or {}
            require(
                declared_locality.get("donor_policy") == policy.name
                and declared_locality.get("kernel") == locality.document["kernel"]
                and declared_locality.get("donor_scope") in ("global", SCOPE_POLICY),
                "stage reference locality identity differs",
            )
        else:
            require("reference_locality" not in cps[stage]["fingerprint_payload"],
                    "undeclared reference locality authority")
        audit = json.loads(artifact(stage, f"grt/evidence/{stage}/assignment_decisions.json").read_bytes())
        def decisions():
            for item in audit:
                yield item, None
            if stage == "step2":
                from ..donor_assignment_policy import audit_rows
                for archive in archives:
                    for obj in archive.gaps:
                        for candidate, record, _ in archive.read(obj):
                            require(candidate["evidence_id"] not in evidence, "duplicate refill alternative")
                            if candidate["chr"] in policy.axes:
                                require("assignment_decision" in candidate, "missing refill alternative authority")
                                yield audit_rows([candidate])[0], record

        accepted = {}
        for row, alternative in decisions():
            c = row["assignment_decision"]
            role = c["role"]
            key = (row["source_dataset"], row["source_contig"])
            chrom = row["chr"]
            profile = policy.profiles[key]
            proof = None
            require(
                chrom == c["target"]
                and c["targets"] == profile["targets"]
                and all(c[k] == v for k, v in policy.binding.items()),
                "assignment audit identity mismatch",
            )
            local = None
            if cls is LocusAssignmentPolicy:
                local, interval, deferred = policy.locality_decision(row, role, chrom)
                # Older audits recorded the generic fallback even for a clean
                # overhang. Replay those read-only rejections or bound proofs,
                # never overriding a veto on an accepted edit.
                if (not publication and stage == 'step3' and role == 'terminal_addition'
                        and local.status != 'fallback' and c['locality']['status'] == 'fallback'
                        and (row['outcome'] != 'accepted' or
                             (local.reason == TERMINAL_OVERHANG and row.get('assignment_anchor_proof')))):
                    local, interval, deferred = policy.locality_decision(row, role, chrom, legacy_terminal=True)
                if local.reason == TERMINAL_OVERHANG and row['outcome'] == 'accepted':
                    require(stage == 'step3' and terminals_replayed, 'terminal overhang requires replayed splice')
                if c["status"] == "deferred":
                    require(deferred and c["locality"] == dict(local.doc(), interval=None)
                            and row["outcome"] != "accepted" and c["tier"] == 1 and c["reason"] == local.reason,
                            "invalid deferred donor locality decision")
                    continue
                if deferred:
                    local = locality.authorize_donor_interval(
                        row["source_dataset"], row["source_contig"], interval[0], interval[1], chrom, role)
                require(c.get("locality") == dict(local.doc(), interval=list(interval) if interval else None),
                        "recorded donor locality decision differs from frozen locality")
            if row.get("assignment_anchor_proof"):
                bound = row["assignment_anchor_proof"]
                kind = bound["schema"]
                flanks = bound["flanks"]
                require(
                    len(flanks) == (1 if role == "terminal_addition" else 2), "missing discriminating flank"
                )
                version = {"step1": "q0", "step2": "q1", "step3": "q2"}[stage]
                rows = tables["metadata/grt_q_segments.tsv"]
                erows = ([alternative] if alternative is not None else
                         [evidence[eid] for eid in row.get("evidence_ids", []) if eid in evidence])
                if stage == "step2" and role == "addition":
                    projections = [json.loads(e["parameters_json"]) for e in erows]
                    params = next((p for p in projections if "flank_projection_relpath" in p), None)
                    require(params, "missing actual refill input path")
                    p = artifact(stage, params["flank_projection_relpath"])
                    require(sha256_file(p) == params["flank_projection_sha256"], "flank input path changed")
                    rows = json.loads(p.read_bytes())["working_q_rows"]
                    version = rows[0]["q_version"]
                working = [
                    dict(
                        segment_kind=r["segment_kind"],
                        length=int(r["q_end"]) - int(r["q_start"]) + 1,
                        dataset_name=r["dataset_name"],
                        contig_name=r["contig_name"],
                        source_start=int(r["source_start"]) if r["source_start"] else None,
                        source_end=int(r["source_end"]) if r["source_end"] else None,
                        orientation=r["orientation"],
                        source_card_key=r["source_card_key"],
                        evidence_ids=json.loads(r["evidence_ids_json"]),
                    )
                    for r in sorted(rows, key=lambda r: int(r["q_start"]))
                    if r["chr"] == chrom and r["q_version"] == version
                ]
                if stage == "step1" and early:
                    working = intermediate[chrom]
                candidate = dict(row)
                if stage == "step3":
                    record = evidence[row["minimap_evidence_id"]]
                    raw = file(record["raw_artifact_relpath"]).read_text().splitlines()[row["minimap_line"] - 1]
                    require(
                        raw == bound["alignment"] and paf_fields(raw)["q"] == row["candidate_id"],
                        "terminal proof cites a different alignment",
                    )
                    require(
                        (int(record["target_start"]), int(record["target_end"]))
                        == (row["target_start"], row["target_end"]),
                        "terminal anchor projected on a different end",
                    )
                    candidate["terminal_alignment"] = raw
                if kind.endswith('_v2') and stage in ('step1', 'step2'):
                    payload = cps[stage]['fingerprint_payload']
                    require(current_decision_policy(stage, payload) or
                            (historical and previous_decision_policy(stage, payload)),
                            'gapped proof requires matching splice decision policy')
                    refill = stage == 'step2'
                    record = next(e for e in erows if refill or e['evidence_type'] == 'patch_flank_revalidation')
                    path = artifact(stage, record['raw_artifact_relpath'])
                    keys = ('left_paf_line','right_paf_line') if refill else ('validation_left_line','validation_right_line')
                    numbers = [row[k] for k in keys]
                    with path.open() as stream:
                        lines = {i: raw.rstrip('\n') for i, raw in enumerate(stream, 1) if i in numbers}
                    raw = [lines[n] for n in numbers]
                    prefix = ('flank__'+row['object_id'] if refill else 'validate__'+row['candidate_id'])
                    require(raw == bound['alignment'] and all(paf_fields(line)['q'] == prefix+'__'+side
                            for line, side in zip(raw, 'LR')), 'unbound splice proof alignment')
                    if refill:
                        require(numbers == params['paf_lines'], 'relocated splice proof')
                    candidate['anchor_lines'] = raw
                proof = _replay_anchor_proof(locus, candidate, role, working, bound, require, historical=legacy_proof)
            elif stage == "step2" and c.get("reason") == "reads_splice_proof":
                require(step2_reads_assay is not None, "missing sealed Step2 reads splice assay")
                proof = reads_splice_proof(step2_reads_assay, probe_id=row["candidate_id"], target_chr=chrom)
                require(proof is not None, "invalid or unsupported reads splice proof")
            _replay_donor_decision(row, profile, local, proof, locus, require, historical=historical)
            if row["outcome"] != "accepted":
                continue
            ids = [
                *row.get("evidence_ids", []),
                *(row.get(k) for k in ("evidence_id", "mummer_evidence_id", "minimap_evidence_id")),
            ]
            for eid in filter(None, ids):
                accepted[eid] = row
            if row.get("event_id"):
                accepted[row["event_id"]] = row
        for e in events.values():
            if (
                e["stage"] != stage
                or e["status"] not in ("accepted", "superseded")
                or e["chr"] not in policy.axes
            ):
                continue
            src = e["source"]
            role = ("terminal_addition" if stage == "step3" else "addition") if src else "guide"
            if not src and (e["action"] == "filter_component" or e["reason"] == DOVETAIL):
                continue
            # Some historical-style guidance events cite actual candidates rather than having a donor source.
            rows = [accepted[k] for k in [e["event_id"], *e["evidence_ids"]] if k in accepted]
            if parent_id := e.get("retained_from_event_id"):
                parent = events[parent_id].get("source")
                require(
                    parent
                    and src
                    and (parent["dataset"], parent["contig"], parent["orientation"])
                    == (src["dataset"], src["contig"], src["orientation"])
                    and parent["start"] <= src["start"] <= src["end"] <= parent["end"],
                    "retained segment is not part of authorized parent",
                )
                continue
            require(
                any(r["assignment_decision"]["role"] == role for r in rows),
                "accepted repair event lacks a policy decision: " + e["event_id"],
            )
            if src:
                prefix = 'used_' if role == 'terminal_addition' else ''
                require(
                    any(
                        r['assignment_decision']['role'] == role and (
                            r["chr"],
                            r["source_dataset"],
                            r["source_contig"],
                            r.get(prefix+'source_start', r.get('source_start')),
                            r.get(prefix+'source_end', r.get('source_end')),
                            r.get("orientation", src["orientation"]),
                        )
                        == (e["chr"], src["dataset"], src["contig"], src["start"], src["end"], src["orientation"])
                        for r in rows
                    ),
                    "donor edit differs from authorized source",
                )
                if mask:
                    require(
                        not any(
                            (r["dataset"], r["contig"]) == (src["dataset"], src["contig"])
                            and r["start"] < src["end"]
                            and src["start"] - 1 < r["end"]
                            for r in mask
                        ),
                        "addition uses a discarded overlap",
                    )
                for row_src in frozen.get("sources", ()):
                    if (
                        row_src.get("donor_exclusions")
                        and (row_src["source"]["dataset"], row_src["source"]["contig"])
                        == (src["dataset"], src["contig"])
                    ):
                        require(
                            not any(
                                ex["start"] < src["end"] and src["start"] - 1 < ex["end"]
                                for ex in row_src["donor_exclusions"]
                            ),
                            "addition uses an excluded donor interval",
                        )
        if stage == 'step3' or (stage == 'step1' and not has_stage0):
            continue
        mp = artifact(stage, f"grt/evidence/{stage}/suppressed_overlap_intervals.json")
        declared = json.loads(mp.read_bytes())
        digests[stage] = sha256_file(mp)
        stage_mask = []
        late = [e for e in events.values() if e["reason"] == DOVETAIL and e['stage'] == stage]
        q_from, q_to = ('q0', 'q1') if stage == 'step1' else ('q1', 'q2')
        if late:
            inputs, matrix = guideless_inputs(root, prepare)
            if stage == 'step1':
                paths, before_paths = {c: list(p) for c, p in intermediate.items()}, frozen_paths
            else:
                _, paths, _ = load_q_paths(root, q_to, tables["metadata/grt_q_segments.tsv"], sources)
                _, before_paths, _ = load_q_paths(root, q_from, tables["metadata/grt_q_segments.tsv"], sources)
            selection = document(frozen["selection"])["construction"]
            windows, endpoints = defaultdict(set), defaultdict(set)
            for event in late:
                ev = evidence[event['evidence_ids'][0]]
                witness = json.loads(artifact(stage, ev['raw_artifact_relpath']).read_bytes())
                for seg in (witness['left'], witness['right']):
                    endpoints[event['chr']].add((seg['dataset_name'], seg['contig_name']))
                for flank in witness['outer_flanks']:
                    a, b = sorted(flank['projected'])
                    windows[event['chr']].add((a, b + 1))
            incident = rival_pair_index(root, matrix, endpoints)
            rivals = rival_placements(root, selection, inputs, windows)
            pair_cache = {}
        for e in reversed(late):
            require(
                e["status"] in ("accepted", "superseded")
                and e["q_before"]["version"] == q_from and e["q_after"]["version"] == q_to
                and e["action"] == "correct_boundary"
                and e["source"] is None
                and not any((e["usage_ids"], e["source_card_key"], e["final_path_segment_id"]))
                and len(e["evidence_ids"]) == 1,
                "invalid guideless event",
            )
            ev = evidence[e["evidence_ids"][0]]
            p = artifact(stage, ev["raw_artifact_relpath"])
            w = json.loads(p.read_bytes())
            chrom = e["chr"]
            ds = w["source_dataset"]
            l, r = w["left"], w["right"]
            names = l["contig_name"], r["contig_name"]
            edit = e["edit"]
            start, end = w["working_cut"]
            require(
                w["schema"] == ev["evidence_type"] == DOVETAIL
                and w["chr"] == chrom
                and w["object_id"] == e["object_id"]
                and ds == l["dataset_name"] == r["dataset_name"]
                and names[0] != names[1]
                and names[1] == w["source_contig"],
                "dovetail axes differ",
            )
            orig = selection["searches"][chrom]["path"]
            a, b, j = w["origin"]
            require(
                any((a, b, j) == triple for triple in zip(orig["slices"], orig["slices"][1:], orig["joins"]))
                and j["kind"] == "reference_unknown"
                and j["n_bp"] == 100,
                "not an original reference gap",
            )
            for selected, seg, tail in ((a, l, True), (b, r, False)):
                require(
                    (selected["source"]["dataset"], selected["source"]["contig"], selected["orientation"])
                    == (seg["dataset_name"], seg["contig_name"], seg["orientation"]),
                    "guideless source differs from selected placement",
                )
                side = "end" if tail == (seg["orientation"] == "+") else "start"
                require(
                    selected["interval"][side] == seg["source_" + side] - (side == "start"),
                    "guideless edge differs from selected component",
                )
            route = w["route"]
            pair_key = chrom, ds, frozenset(names)
            if pair_key not in pair_cache:
                pr, routes = matrix_pairs(root, matrix, {(chrom, ds): {pair_key[-1]}})
                pair_cache[pair_key] = pr[pair_key], routes.get(pair_key)
            base, self_route = pair_cache[pair_key]
            pair = list(base)
            if route.get("kind") == "bound_self":
                require(route == self_route and base, "incomplete self-pair provenance")
                bounded = []
            else:
                raw = artifact(stage, str(Path(ev["raw_artifact_relpath"]).with_name("result.paf")))
                require(
                    route.get("kind")=="bounded" and route["mapper"]==cps[stage]["fingerprint_payload"]["tools"]["minimap2"] and sha256_file(raw) == route["paf_sha256"]
                    and route["flags"]
                    == ["-x", "asm5", "-c", "--secondary=yes", "-N", "32", "-p", "0.5", "-t", "1"],
                    "bounded mapper artifact changed",
                )
                bounded = raw.read_text().splitlines()
                require(0 < len(bounded) < 32, "incomplete bounded pair evidence")
            for line in bounded:
                fields = line.split("\t")
                h = paf_fields(line)
                require((h["q"], h["t"]) == ("left", "right"), "bounded pair axes differ")
                for idx, (offset, size, length), seg, tail in zip(
                    (0, 5), route["windows"], (l, r), (True, False)
                ):
                    require(
                        length == len(sources[ds, seg["contig_name"]])
                        and 0 < size <= min(seg["length"], 400000)
                        and forward_slice(
                            seg, seg["length"] - size if tail else 0, seg["length"] if tail else size
                        )
                        == (offset, offset + size)
                        and int(fields[idx + 1]) == size,
                        "invalid bounded coordinates",
                    )
                    fields[idx : idx + 4] = [
                        seg["contig_name"],
                        str(length),
                        str(offset + int(fields[idx + 2])),
                        str(offset + int(fields[idx + 3])),
                    ]
                pair.append("\t".join(fields))
            require(
                w["reference_sha256"] == inputs[locus.refpath]
                and w["full_reference_paf_sha256"] == inputs[file(selection["evidence"][ds]["artifact"])],
                "dovetail reference identity differs",
            )
            require(
                w["source_slices"]
                == [
                    dict(
                        source=[ds, s["contig_name"]],
                        domain=[s["source_start"] - 1, s["source_end"]],
                        sha256=sha256_bytes(
                            sources[ds, s["contig_name"]][s["source_start"] - 1 : s["source_end"]].encode(
                                "ascii"
                            )
                        ),
                    )
                    for s in (l, r)
                ],
                "dovetail source slice changed",
            )
            if stage == "step1":
                seam = boundary_after_edits(e, stage1_events)
            else:
                seam = start + 1 - sum(
                    v["edit"]["input_end"] - v["edit"]["input_start"] + 1
                    for v in late[late.index(e) + 1:] if v["chr"] == chrom
                )
            require(e["q_after"]["start"] == e["q_after"]["end"] == seam, "wrong public boundary projection")
            actual = verify_dovetail(
                l,
                r,
                pair_hits=pair,
                ref_hits={q: locus.alignments(ds, q) for q in names},
                sources=sources,
                reference=refs,
                chromosome=chrom, secondary_limit=locus.secondary_limit(ds), rival_hits=rivals[chrom],
                incident_hits=(*incident[chrom, (ds, names[0])], *incident[chrom, (ds, names[1])]),
            )
            require(
                actual
                and json_hash(actual) == json_hash({k: w[k] for k in actual})
                and w["pair_records"] == pair,
                "dovetail sequence or locus proof mismatch",
            )
            n = w["right_span"]
            require(
                edit["input_coordinate_space"] == ("q0_1_based_closed" if stage == "step1" else "after_refills_1_based_closed")
                and edit["input_start"] == start + 1
                and edit["input_end"] == end == start + 100 + n
                and edit["replacement_kind"] == "none"
                and edit["operation"] == "replace_interval"
                and edit["replacement_length"] == 0
                and edit["replacement_sequence_sha256"] == sha256_bytes(b""),
                "incorrect dovetail deletion",
            )
            path = paths[chrom]
            cur = 0
            i = None
            for idx, s in enumerate(path):
                cur += s["length"]
                if cur == start:
                    i = idx
                    break
            require(i is not None and i + 1 < len(path), "missing retained seam")

            def same(a, b):
                return all(
                    a.get(k) == b.get(k)
                    for k in (
                        "segment_kind",
                        "dataset_name",
                        "contig_name",
                        "length",
                        "source_start",
                        "source_end",
                        "orientation",
                        "source_card_key",
                        "evidence_ids",
                    )
                )

            require(
                same(path[i], l) and same(path[i + 1], slice_segment(r, n, r["length"])),
                "dovetail retained source mismatch",
            )
            path[i + 1 : i + 2] = [w["gap"], r]
            require(
                w["gap"]["segment_kind"] == "gap"
                and w["gap"]["length"] == 100
                and json_hash(q_rows_for_paths("late", [chrom], {chrom: path})) == w["pre_edit_path_sha256"],
                "pre-edit path digest mismatch",
            )
            qa = e["q_before"]
            pieces = slice_path(before_paths[chrom], qa["start"] - 1, qa["end"])
            require(
                len(pieces) == 2
                and pieces[0]["segment_kind"] == "gap"
                and pieces[0]["length"] == 100
                and same(pieces[1], slice_segment(r, 0, n)),
                "input projection differs from deletion",
            )
            removed = dict(dataset=ds, contig=names[1], start=w["discarded"][0], end=w["discarded"][1])
            require(removed == e["suppressed"], "wrong suppressed prefix")
            require(
                ev["stage"] == stage and ev["q_version"] == q_from and ev["target_chr"] == chrom
                and (int(ev["target_start"]), int(ev["target_end"])) == (qa["start"], qa["end"])
                and ev["q_source_sha256"] == qa["sha256"] and (stage != "step1" or
                    (qa["start"], qa["end"]) == (edit["input_start"], edit["input_end"])),
                "witness registry projection differs",
            )
            digest = sha256_file(p)
            require(p == file(f"grt/evidence/{stage}/dovetail/{e['object_id']}/witness.json")
                    and e['evidence_ids'] == [stable_id(f'ev-{stage}-dovetail', digest)]
                    and e['event_id'] == stable_id(f'{stage}-dovetail', [e['run_id'], e['object_id'], digest]),
                    'dovetail witness identity differs')
            stage_mask.append(dict(**removed, event_id=e["event_id"], witness_sha256=digest))
        require(stage_mask[::-1] == declared, 'suppression mask differs from verified deletions')
        if stage == 'step1':
            require(cps['step2']['fingerprint_payload'].get('stage0_mask_sha256') == digests[stage],
                    'Step2 mask differs from verified Stage-0 deletions')
        else:
            mask.extend(declared)
    require(cps['step3']['fingerprint_payload'].get('suppression_sha256') == suppression_digest(digests),
            'Step3 mask differs from verified suppression ledgers')
