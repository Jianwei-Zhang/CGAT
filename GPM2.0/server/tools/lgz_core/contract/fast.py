"""Publication check: inspect metadata, not genome sequences or alignments."""
import hashlib
import json
from pathlib import Path
from .step1_ledger import historical_splice_policy, validate_step1_ledger, validate_step2_receipt
from .schema import DEFAULT_SCHEMA_PATH, SHA256_RE
from .tables import bundle_path, fail, read_json_file, read_jsonl, read_tsv


def _validate_locality_fast(root, stage_cps):
    prepare_cp = stage_cps.get("donor_freeze")
    if not isinstance(prepare_cp, dict):
        return
    prepare = prepare_cp.get("fingerprint_payload") or {}
    binding = prepare.get("assignment_policy") or {}
    pins = prepare.get("locality_policy") or {}
    from ..donor_assignment_policy import LOCUS_POLICY, POLICY, SCOPE_POLICY, locality_snapshot
    from ..reference_locality import KERNEL, LocalityError, ReferenceLocality

    locality_active = binding.get("policy") == LOCUS_POLICY or pins.get("donor_scope_policy") == SCOPE_POLICY
    if not locality_active:
        return
    expected_policy = LOCUS_POLICY if binding.get("policy") == LOCUS_POLICY else POLICY
    allowed_scopes = ("global", SCOPE_POLICY) if pins.get("donor_scope_policy") == SCOPE_POLICY else ("global",)
    payloads = {}
    for stage in ("step1", "step2", "step3"):
        cp = stage_cps.get(stage)
        if not isinstance(cp, dict):
            continue
        identity = (cp.get("fingerprint_payload") or {}).get("reference_locality")
        if (
            not isinstance(identity, dict)
            or identity.get("kernel") != KERNEL
            or identity.get("donor_policy") != expected_policy
            or identity.get("donor_scope") not in allowed_scopes
        ):
            fail("INVALID_REPAIR_AUTHORITY", f"missing or invalid reference locality identity: {stage}")
        logical = locality_snapshot(stage)
        path = bundle_path(root, logical, f"{stage} reference locality")
        data = path.read_bytes()
        hashes = cp.get("output_hashes") or {}
        expected = hashes.get(path.relative_to(root).as_posix(), hashes.get(logical))
        if expected != hashlib.sha256(data).hexdigest():
            fail("INVALID_REPAIR_AUTHORITY", f"unbound or altered reference locality: {stage}")
        payloads[stage] = data
    if not payloads:
        fail("INVALID_REPAIR_AUTHORITY", "missing stage reference locality snapshots")
    if len(set(payloads.values())) != 1:
        fail("INVALID_REPAIR_AUTHORITY", "stage reference locality snapshots differ")
    try:
        ReferenceLocality.from_bytes(next(iter(payloads.values())))
    except (ValueError, LocalityError):
        fail("INVALID_REPAIR_AUTHORITY", "invalid reference locality snapshot")


def validate_contract_fast(root, schema_path=DEFAULT_SCHEMA_PATH, *, publication=False):
    root = Path(root).resolve()
    schema = json.loads(Path(schema_path).read_bytes())
    specs = schema["tables"]
    package = read_tsv(root, "metadata/package.tsv", specs["metadata/package.tsv"])[0]
    version = package["schema_version"]
    ext = schema["package_schema_extensions"].get(version, {})
    entry = None
    if version == "6":
        protocol = json.loads(Path(schema_path).with_name("user_backbone_v6.json").read_bytes())
        entry = read_json_file(root, protocol["entry"])
        if entry.get("gap_policy") != protocol["gap_policy"] or entry.get("entry_mode") not in protocol["modes"]:
            fail("INVALID_BACKBONE", "unsupported user backbone mode or gap policy")
        ext = {"stage_transitions": protocol["modes"][entry["entry_mode"]]}
        # The direct user-backbone profile need not contain repair-only registries.
        specs = {k:v for k,v in specs.items() if Path(k).name in {
            "package.tsv", "grt_recipe.tsv", "grt_stage_status.tsv", "grt_used_contigs.tsv", "grt_evidence_registry.tsv"}}
    if (package["workflow"] != schema["workflow"] or package["recipe_locked"] != "true"
            or version != schema["schema_version"] and not ext):
        fail("UNSUPPORTED_SCHEMA", "unsupported publication contract")
    transitions = ext.get("stage_transitions", schema["stage_transitions"])
    tables = {}
    for name, spec in specs.items():
        spec = {**spec, **ext.get("tables", {}).get(name, {})}
        if name == "metadata/grt_stage_status.tsv":
            spec.update(min_rows=len(transitions), max_rows=len(transitions))
        path = ext.get("table_paths", {}).get(name, name)
        if name == "metadata/grt_evidence_registry.tsv":
            evidence, evidence_count = _scan_registry(root, path, spec, ids=True)
        elif name == "metadata/grt_donor_usage.tsv":
            _scan_registry(root, path, spec)
        else:
            tables[Path(name).name] = read_tsv(root, path, spec)
    stages = tables["grt_stage_status.tsv"]
    if ([[r["stage"], r["q_input_version"], r["q_output_version"]] for r in stages] != transitions
            or any(r["status"] != "success" for r in stages)):
        fail("INCOMPLETE_STAGE", "stage transitions incomplete or unsuccessful")
    recipe = tables["grt_recipe.tsv"][0]
    final = read_json_file(root, "metadata/grt_final_path.json")
    if not isinstance(final, dict) or not isinstance(final.get("chromosomes"), list) or not final["chromosomes"]:
        fail("INVALID_JSON", "missing Final Path chromosomes")
    segments = {}
    for chrom in final["chromosomes"]:
        if not isinstance(chrom, dict) or not isinstance(chrom.get("segments"), list) or not chrom["segments"]:
            fail("INVALID_JSON", "missing Final Path segments")
        total = 0
        for segment in chrom["segments"]:
            sid = segment.get("segment_id")
            if not sid or sid in segments or int(segment.get("length", 0)) < 1:
                fail("INVALID_VALUE", "invalid Final Path segment")
            segments[sid] = segment
            total += int(segment["length"])
        if total != chrom.get("q4_length"):
            fail("FINAL_PATH_MISMATCH", "segment lengths differ from chromosome length")
    events = read_jsonl(root, "metadata/grt_events.jsonl")
    event_ids = {r["event_id"] for r in events}
    if len(evidence) != evidence_count or len(events) != len(event_ids):
        fail("DUPLICATE_ID", "duplicate evidence or event ID")
    for row in tables["grt_used_contigs.tsv"]:
        for field, allowed in (("final_path_segment_ids_json", segments), ("accepted_event_ids_json", event_ids),
                               ("pairwise_evidence_ids_json", evidence), ("ref_evidence_ids_json", evidence)):
            values = json.loads(row[field])
            if not isinstance(values, list) or any(not isinstance(v,str) or v not in allowed for v in values):
                fail("BROKEN_REFERENCE", f"invalid source card {field}")
    mode_b = entry is not None and entry["entry_mode"] == "B"
    repair_ledger_required = mode_b
    stage_cps = {}
    for row in stages:
        raw = bundle_path(root, row["checkpoint_relpath"], "stage checkpoint").read_bytes()
        if hashlib.sha256(raw).hexdigest() != row["checkpoint_sha256"]:
            fail("CHECKSUM_MISMATCH", f"stage checkpoint: {row['stage']}")
        cp = json.loads(raw)
        if not isinstance(cp, dict) or cp.get("stage", row["stage"]) != row["stage"] or cp.get("status", "success" if version == "2" else None) != "success":
            fail("INCOMPLETE_STAGE", row["stage"])
        stage_cps[row["stage"]] = cp
        if version == "4" and row["stage"] == "donor_freeze":
            repair_ledger_required = "assignment_policy" in cp.get("fingerprint_payload", {})
        if (version == "4" or mode_b) and row["stage"] == "step2":
            validate_step2_receipt(root, cp, events, require_current=publication or not historical_splice_policy('step2', cp))
            validate_refill_storage(root, cp, events)
        if (version == "4" or mode_b) and row["stage"] == "step1":
            validate_step1_ledger(root, cp, events, required=repair_ledger_required,
                                  require_current=publication or not historical_splice_policy('step1', cp))
    if version == "4" or mode_b:
        _validate_locality_fast(root, stage_cps)
    for rel in ext.get("required_files", []):
        if rel.endswith(".json"):
            read_json_file(root, rel)
    if (bundle_path(root, recipe["q0_relpath"], "q0") != bundle_path(root, "grt/q/q0.fa", "q0")
            or bundle_path(root, recipe["final_q_relpath"], "final assembly") != bundle_path(root, "grt/q/" + stages[-1]["q_output_version"] + ".fa", "final assembly")
            or bundle_path(root, final.get("q4_relpath"), "Final Path assembly") != bundle_path(root, recipe["final_q_relpath"], "final assembly")):
        fail("BROKEN_REFERENCE", "recipe or Final Path points at a different assembly")
    for rel in (recipe["q0_relpath"], recipe["final_q_relpath"]):
        with bundle_path(root, rel, rel).open("rb") as f:
            if f.read(1) != b">":
                fail("INVALID_FASTA", rel)
    first, last = stages[0]["q_input_sha256"], stages[-1]["q_output_sha256"]
    if not all(SHA256_RE.fullmatch(x) for x in (first, last)):
        fail("INVALID_VALUE", "missing stage digest")
    if entry is not None:
        return dict(workflow=package["workflow"], schema_version=version, q0_sha256=first, q4_sha256=last,
                    entry_mode=entry["entry_mode"], reference_mode=entry["reference_mode"])
    counts = {k:len(tables[v]) for k,v in (("datasets", "datasets.tsv"), ("sources", "source_seq_locator.tsv"),
              ("donor_sets", "grt_donor_sets.tsv"))}
    counts["evidence"] = evidence_count
    if publication:
        cards = tables["grt_used_contigs.tsv"]
        counts.update(used_contigs=len(cards), supplemented_contigs=sum(r["placement_mode"] in
                      {"grt_promoted", "cross_chr_grt_usage"} for r in cards))
    return dict(counts, workflow=package["workflow"], schema_version=version, q0_sha256=first, q4_sha256=last,
                events=len(events), segments=len(segments))


def emitting_refills(events, require):
    """Identify winners before reading edit. Retained children are patch events."""
    for event in events:
        if (event['stage'] != 'step2' or event['action'] != 'refill' or
                event['status'] not in ('accepted', 'superseded')):
            continue
        edit, src = event.get('edit'), event.get('source')
        require(not event.get('retained_from_event_id') and isinstance(edit, dict) and
                edit.get('operation') == 'replace_interval' and edit.get('replacement_kind') == 'source' and
                isinstance(src, dict) and type(src.get('start')) is int and type(src.get('end')) is int and
                1 <= src['start'] <= src['end'] and
                edit.get('replacement_length', src['end']-src['start']+1) == src['end']-src['start']+1 and
                event['q_before']['version'] == 'q1' and
                event['q_after']['version'] == 'q2' and
                all(obj.get(key, 'step2_corrected_1_based_closed') == 'step2_corrected_1_based_closed'
                    for obj, key in ((edit, 'input_coordinate_space'), (event, 'edit_coordinate_space'))) and
                all(type(edit.get(k)) is int for k in ('input_start', 'input_end', 'trim_left', 'trim_right')) and
                1 <= edit['input_start'] <= edit['input_end'] and min(edit['trim_left'], edit['trim_right']) >= 0 and
                isinstance(edit.get('replacement_sequence_sha256'), str) and
                SHA256_RE.fullmatch(edit['replacement_sequence_sha256']), 'invalid emitting refill edit')
        parts = edit.get('replaced_source_segments')
        require(isinstance(parts, list) and all(
            isinstance(p, dict) and p.get('segment_kind') == 'source' and p.get('orientation') in ('+', '-') and
            all(type(p.get(k)) is int for k in ('length', 'source_start', 'source_end')) and
            p['length'] == p['source_end']-p['source_start']+1 > 0 and isinstance(p.get('evidence_ids'), list)
            and all(isinstance(k, str) and k for k in p['evidence_ids'])
            for p in parts) and sum(p['length'] for p in parts) == edit['trim_left']+edit['trim_right'],
            'invalid refill removal lineage')
        yield event


def validate_refill_storage(root, checkpoint, events):
    """Public v2 rows are unchanged. Only producers declaring compact storage owe sidecars."""
    from ..common import sha256_file, stable_id
    from ..flank_pairs import PAIR_SCHEMA
    from ..stage_io import RefillArchive, BASELINE_FILES, RECONCILED_SCHEMA

    def require(ok, message):
        if not ok:
            fail('INVALID_REPAIR_AUTHORITY', message)

    payload = checkpoint.get('fingerprint_payload', {})
    if payload.get('refill_parameters', {}).get('admission', {}).get('policy') == 'paired_cigar_v3':
        events = list(events)
        for _ in emitting_refills(events, require):
            pass
    policy = payload.get('refill_storage')
    if policy is None:
        return []

    def sealed(name):
        logical = 'grt/evidence/step2/' + name
        path = bundle_path(root, logical, 'refill audit')
        hashes = checkpoint['output_hashes']
        require(hashes.get(logical, hashes.get(path.relative_to(root).as_posix())) == sha256_file(path),
                'unsealed refill audit: ' + name)
        return path

    require(policy == 'indexed_alternatives_v1', 'unknown refill storage policy')
    baseline = checkpoint.get('reconciled', {})
    require(baseline.get('schema') == RECONCILED_SCHEMA, 'missing post-Step2 baseline')
    for name in BASELINE_FILES:
        path = bundle_path(root, 'grt/evidence/step2/reconciled/' + name, 'reconciled baseline')
        require(sha256_file(path) == baseline['hashes'][name], 'changed post-Step2 baseline')
    with sealed('refill_rejections.tsv').open('rb') as stream:
        require(stream.readline() == PAIR_SCHEMA, 'invalid refill rejection schema')
    expected = {e['event_id']: e for e in events if e['stage'] == 'step2' and e['action'] == 'refill' and e['usage_ids']
                and 'corrected_object_id' in e}
    archives = []
    try:
        for name in ('round1', 'round2'):
            prefix = 'refill/' + name + '/alternatives.'
            directory = sealed(prefix + 'json').parent
            sealed(prefix + 'bin')
            archive = RefillArchive(directory)
            archives.append(archive)
            for obj, entry in archive.gaps.items():
                event = expected.pop(entry['event_id'], None)
                cid = entry['public']
                eid = stable_id('ev-step2-refill' if name == 'round1' else 'ev-step2-refill-round2', cid, 22)
                require(event and event['corrected_object_id'] == obj and eid in event['evidence_ids']
                        and event['usage_ids'] == [stable_id(k, ['step2', cid], 22)
                                                   for k in ('usage-candidate', 'usage-outcome')],
                        'refill alternative index differs from public links')
        require(not expected, 'missing refill alternative coverage')
    except (ValueError, KeyError, TypeError, OSError) as exc:
        fail('INVALID_REPAIR_AUTHORITY', f'invalid refill index: {exc}')
    return archives


def _scan_registry(root, path, spec, *, ids=False):
    import csv
    keys = set()
    count = 0
    try:
        with bundle_path(root, path, path).open(encoding='utf-8', newline='') as handle:
            reader = csv.DictReader(handle, delimiter='\t')
            if reader.fieldnames != spec['header']:
                fail('INVALID_TSV', f'{path} header mismatch')
            for row in reader:
                count += 1
                if ids:
                    keys.add(row['evidence_id'])
    except UnicodeDecodeError as exc:
        fail('INVALID_TSV', f'{path} is not UTF-8: {exc}')
    if count < spec.get('min_rows', 0) or (spec.get('max_rows') is not None and count > spec['max_rows']):
        fail('INVALID_TSV', f'{path} row count mismatch')
    return keys, count
