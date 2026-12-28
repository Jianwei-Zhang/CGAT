"""Cumulative automatic refinement patch; immutable versions, not edits to the working path.

v1 (legacy layouts without project delivery staging): Gap-only schema-5 Light projections.
v2 (project_delivery layouts): unified Gap + Telomere automatic generation descriptor D
(`cgat.refinement-generation.v2`) with anchor-relative Tel certificates and portable proofs.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
from pathlib import Path
import tempfile
import zipfile

from lgz_app_package import load_display_source_cards, project_final_path, validate_source_locators
from refinement_bundle import MANIFEST
from refinement_bundle_validate import validate_payload
from refinement_commit import PublicationError, current_publication, inventory, layout_and_lock, read_json, targets
from refinement_delivery import _extract
from refinement_policy import (
    DEFAULT_POLICY_ID,
    GENERATION_SCHEMA,
    SHA256_RE,
    canonical_sha256,
    canonical_utf8_json,
    generation_id,
    policy_order,
)
from refinement_reports import safe_file
from refinement_tools import fingerprint
from run_orchestration import sha256_file
from telomere_anchor import (
    ANCHOR_SCHEMA,
    CANDIDATE_ROWS_SCHEMA,
    VERSION_SCHEMA,
    build_tel_version_descriptor,
    validate_tel_patch_fasta,
)
from workspace_layout import TOOL_DIRECTORIES
from workspace_migration import durable_json, ensure_directory, sync_directories

SCHEMA = 'cgat.project-auto-refinement-patch'
INDEX = 'auto_refinement.json'
RECEIPT = '.runtime/refinement/project-delivery/auto-patch.json'


def _checked(path, expected):
    if path.is_symlink() or not path.is_file() or sha256_file(path) != expected:
        raise PublicationError(f'automatic patch input changed or is unavailable: {path}')
    return path


def _published_gap(layout):
    rows = {}
    for tool in TOOL_DIRECTORIES:
        proof = current_publication(layout.root, tool, verify=False)
        if proof is None:
            continue
        paths = targets(layout, tool)
        files = proof['areas']['delivery']['new']['files']
        definition = read_json(_checked(paths['delivery'] / 'delivery.json', files['delivery.json']))
        if layout.project_delivery:
            manifest = 'light/' + MANIFEST
            if (definition.get('schema') != 'cgat.project-tool-projection' or definition['tool'] != tool
                    or definition['run_id'] != proof['run_id'] or files.get(manifest) != definition['light_manifest']):
                raise PublicationError('automatic patch got a mismatched project tool projection')
            _checked(paths['delivery'] / manifest, files[manifest])
            rows[tool] = (proof, paths['delivery'] / 'light', files[manifest])
            continue
        light = definition['archives']['light']
        if (definition['tool'] != tool or definition['run_id'] != proof['run_id']
                or files.get(light['file']) != light['sha256']):
            raise PublicationError('automatic patch got a mismatched published Light archive')
        rows[tool] = (proof, _checked(safe_file(paths['delivery'], light['file']), light['sha256']), light['sha256'])
    return rows


# Preserve symbol for callers/tests inspecting _published.
_published = _published_gap


def _gap_attempts(layout, gap_rows, *, batch=None):
    """Collect latest Gap batch attempt diagnostics without altering published truth."""
    tools = {
        tool: {'status': 'published', 'run_id': row[0]['run_id']}
        for tool, row in sorted(gap_rows.items())
    }
    if batch is None:
        try:
            from report_overview_data import current_completion
            rel = current_completion(layout)
        except (ImportError, OSError, ValueError, KeyError):
            rel = None
        if not rel:
            return {'batch_id': None, 'status': 'published' if tools else None, 'tools': tools}
        try:
            comp = read_json(layout.path(rel))
            bid = comp.get('batch_id')
            if not bid:
                return {'batch_id': None, 'status': 'published' if tools else None, 'tools': tools}
            batch = read_json(layout.path(f'.runtime/refinement/batches/{bid}.json'))
        except (OSError, ValueError, KeyError, PublicationError):
            return {'batch_id': None, 'status': 'published' if tools else None, 'tools': tools}
    else:
        bid = batch.get('batch_id')
        if not bid:
            return {'batch_id': None, 'status': 'published' if tools else None, 'tools': tools}
    batch_tools = {}
    for tool, rec in sorted((batch.get('tools') or {}).items()):
        batch_tools[tool] = {
            'status': str(rec.get('status', 'unknown')),
            'run_id': rec.get('run_id'),
        }
    for tool, info in tools.items():
        batch_tools.setdefault(tool, info)
    return {
        'batch_id': bid,
        'status': str(batch.get('status')) if batch.get('status') is not None else None,
        'tools': batch_tools,
    }


def _parent_is_current(layout, parent):
    pid = parent.get('parent_id')
    if pid == 'lgz':
        receipt = read_json(layout.path('.runtime/refinement/lgz_baseline.json'))
        return (
            receipt.get('state') == 'committed'
            and receipt.get('binding', {}).get('final_path_sha256') == parent.get('parent_tx')
            and receipt.get('binding', {}).get('assembly_sha256') == parent.get('assembly_sha256')
        )
    if pid in TOOL_DIRECTORIES:
        pub = current_publication(layout.root, pid, verify=False)
        return bool(
            pub
            and pub.get('transaction') == parent.get('parent_tx')
            and pub['areas']['final']['new']['files'].get('assembly.fa') == parent.get('assembly_sha256')
        )
    return False


def _load_immutable_tel_variant(layout, key, imm_dir_rel, expected_inv, expected_patch_sha):
    imm_dir = layout.path(imm_dir_rel)
    if imm_dir.is_symlink() or not imm_dir.is_dir():
        raise PublicationError(f'missing immutable telomere publication directory: {imm_dir_rel}')
    if inventory(imm_dir) != expected_inv:
        raise PublicationError(f'immutable telomere publication changed: {key}')
    files = expected_inv['files']
    for req in ('portable_version.json', 'candidate_rows.json', 'anchor_certificate.json'):
        if req not in files:
            raise PublicationError(f'telomere publication {key} lacks required certified artifact: {req}')
    ver_path = _checked(imm_dir / 'portable_version.json', files['portable_version.json'])
    cert_path = _checked(imm_dir / 'anchor_certificate.json', files['anchor_certificate.json'])
    rows_path = _checked(imm_dir / 'candidate_rows.json', files['candidate_rows.json'])
    ver_obj = json.loads(ver_path.read_bytes().decode('utf-8'))
    cert_obj = json.loads(cert_path.read_bytes().decode('utf-8'))
    rows_obj = json.loads(rows_path.read_bytes().decode('utf-8'))
    if (
        ver_obj.get('schema') != VERSION_SCHEMA
        or cert_obj.get('schema') != ANCHOR_SCHEMA
        or rows_obj.get('schema') != CANDIDATE_ROWS_SCHEMA
        or ver_obj.get('original_key') != key
        or rows_obj.get('original_key') != key
        or rows_obj.get('tool') != ver_obj.get('tool')
        or rows_obj.get('batch') != ver_obj.get('batch')
        or rows_obj.get('attempt') != ver_obj.get('attempt')
        or rows_obj.get('rule_set_sha256') != ver_obj.get('rule_set_sha256')
    ):
        raise PublicationError(f'inconsistent portable telomere artifacts for {key}')
    additions = ver_obj.get('additions') or []
    patch_path_obj = None
    if additions:
        if expected_patch_sha is None or 'patches.fa' not in files or files['patches.fa'] != expected_patch_sha:
            raise PublicationError(f'missing or mismatched telomere patch FASTA for {key}')
        patch_path_obj = imm_dir / 'patches.fa'
        expected_records = {a['record_id']: (int(a['length']), a['dna_sha256']) for a in additions}
        if len(expected_records) != len(additions):
            raise PublicationError(f'duplicate telomere addition record id in {key}')
        for a in additions:
            if a.get('fasta_object_sha256') != expected_patch_sha:
                raise PublicationError(f'telomere addition references wrong patch FASTA in {key}')
        try:
            validate_tel_patch_fasta(patch_path_obj, expected_records, expected_patch_sha)
        except ValueError as exc:
            raise PublicationError(str(exc)) from exc
    else:
        if expected_patch_sha is not None or 'patches.fa' in files:
            raise PublicationError(f'unexpected telomere patch FASTA on unchanged variant {key}')
    return {
        'key': key,
        'version_object': ver_obj,
        'version_path': ver_path,
        'version_sha': files['portable_version.json'],
        'anchor_path': cert_path,
        'anchor_sha': files['anchor_certificate.json'],
        'rows_path': rows_path,
        'rows_sha': files['candidate_rows.json'],
        'patch_path': patch_path_obj,
        'patch_sha': expected_patch_sha,
    }


def _published_tel(layout, baseline):
    """Collect committed Tel batch publications and attempt diagnostics (v2 only)."""
    from telomere_config import HOME as TEL_HOME
    from telomere_catalog import current as current_tel

    if not layout.project_delivery:
        return None
    pending = layout.path(TEL_HOME + '/publishing.json')
    if pending.exists() or pending.is_symlink():
        raise PublicationError('telomere transaction requires recovery before building automatic patch')
    try:
        proof = current_tel(layout)
    except ValueError as exc:
        raise PublicationError(str(exc)) from exc
    if proof is None:
        return None
    if proof.get('schema') != 'cgat.telomere-batch.v2':
        raise PublicationError('historical v1 telomere batch requires explicit v2 conversion before project publishing')
    if inventory(layout.path(proof['report'])) != proof['report_files']:
        raise PublicationError('telomere report changed since batch commit')
    parent = proof['parent']
    if parent.get('lgz_sha256') != baseline['assembly_sha256']:
        raise PublicationError('telomere batch belongs to another LGZ baseline')

    parent_current = _parent_is_current(layout, parent)
    batch_id = proof['batch']
    loaded_variants = {}
    active_tel = {}
    attempt_tools = {}
    imm_map = proof.get('immutable_variants') or {}
    publications = proof.get('publications') or {}

    # 1. Current batch tools (published, failed, skipped_*)
    for tool, rec in sorted((proof.get('tools') or {}).items()):
        key = f"tel-{parent['parent_id']}-{tool}"
        status = str(rec.get('status', 'unknown'))
        attempt_id = rec.get('attempt')
        if status == 'published':
            if key not in imm_map:
                raise PublicationError(f'missing immutable telomere record for published tool {tool}')
            imm = imm_map[key]
            loaded = _load_immutable_tel_variant(
                layout, key, imm['dir'], imm['inventory'], imm.get('patch_sha256')
            )
            vsha, desc = build_tel_version_descriptor(
                loaded['version_object'], loaded['version_sha'], loaded['anchor_sha'], loaded['rows_sha']
            )
            loaded['version_descriptor_sha'] = vsha
            loaded['descriptor'] = desc
            loaded_variants[vsha] = loaded
            if parent_current:
                active_tel[tool] = vsha
            attempt_tools[tool] = {
                'status': status if parent_current else 'historical_parent_superseded',
                'attempt': attempt_id,
                'version_sha256': vsha,
                'origin': 'current_batch' if parent_current else 'historical',
            }
        else:
            # Never fall back from a failed/skipped current run to an older winner.
            attempt_tools[tool] = {
                'status': status,
                'attempt': attempt_id,
                'version_sha256': None,
                'origin': 'current_batch',
            }

    # 2. Unrequested tools retained on the SAME proved parent (or historical different parent).
    current_parent_sig = (
        parent['parent_id'],
        parent['parent_tx'],
        parent['assembly_sha256'],
        parent['path_sha256'],
    )
    for key, pub in sorted(publications.items()):
        if not isinstance(pub, dict) or not pub.get('immutable_dir') or not pub.get('has_anchor_certificate'):
            continue
        pub_tool = pub.get('tool') or key.rsplit('-', 1)[1]
        if pub_tool in proof.get('tools', {}) and pub.get('transaction') == batch_id:
            continue
        pub_parent = pub.get('parent') or {}
        pub_sig = (
            pub_parent.get('parent_id'),
            pub_parent.get('parent_tx'),
            pub_parent.get('assembly_sha256'),
            pub_parent.get('path_sha256'),
        )
        same_parent = pub_sig == current_parent_sig
        loaded = _load_immutable_tel_variant(
            layout, key, pub['immutable_dir'], pub['immutable_inventory'], pub.get('patch_sha256')
        )
        vsha, desc = build_tel_version_descriptor(
            loaded['version_object'], loaded['version_sha'], loaded['anchor_sha'], loaded['rows_sha']
        )
        loaded['version_descriptor_sha'] = vsha
        loaded['descriptor'] = desc
        loaded_variants[vsha] = loaded
        if pub_tool not in attempt_tools:
            if same_parent and parent_current:
                active_tel[pub_tool] = vsha
                attempt_tools[pub_tool] = {
                    'status': 'retained_same_parent',
                    'attempt': pub.get('attempt'),
                    'version_sha256': vsha,
                    'origin': 'retained_same_parent',
                    'batch': pub.get('transaction'),
                }
            else:
                attempt_tools[pub_tool] = {
                    'status': 'historical',
                    'attempt': pub.get('attempt'),
                    'version_sha256': vsha,
                    'origin': 'historical',
                    'batch': pub.get('transaction'),
                }

    batch_status = 'historical_parent_superseded' if not parent_current else (
        'partial_failure'
        if proof.get('exit_code') and imm_map
        else 'failed'
        if proof.get('exit_code')
        else 'published'
        if imm_map
        else next(
            (r.get('status') for r in (proof.get('tools') or {}).values() if str(r.get('status', '')).startswith('skipped_')),
            'no_published_variants',
        )
    )
    return {
        'batch': batch_id,
        'parent': parent,
        'parent_current': parent_current,
        'status': batch_status,
        'loaded_variants': loaded_variants,
        'active_tel': active_tel,
        'attempt_tools': attempt_tools,
    }


def _origin_descriptor(layout):
    if layout.path('metadata/backbone_entry.json').is_file():
        from backbone_entry import entry, origin
        cfg = entry(layout.root)
        orig = origin(layout.root)
        return {
            'mode': cfg['entry_mode'],
            'backbone_mode': cfg['backbone_mode'],
            'reference_mode': cfg['reference_mode'],
            'backbone_entry': orig['backbone_entry'],
            'working_axis': cfg['working_axis'],
            'comparison': cfg['comparison'],
        }
    return {
        'mode': 'A',
        'backbone_mode': 'reference_guided',
        'reference_mode': 'reference',
    }


def _put_object(archive, seen, path, expected):
    # The key names only bytes; no untrusted filesystem path is an archive destination.
    _checked(path, expected)
    if expected not in seen:
        archive.write(path, 'objects/' + expected)
        seen.add(expected)
    return expected


def _variant(layout, tool, row, baseline, archive, seen, temp):
    proof, light, _ = row
    final = targets(layout, tool)['final']
    files = proof['areas']['final']['new']['files']
    with _checked(final / 'sources.tsv', files['sources.tsv']).open(newline='', encoding='utf-8') as handle:
        sources = list(csv.DictReader(handle, delimiter='\t'))
    payload = light if layout.project_delivery else _extract(light, temp)
    verified = validate_payload(payload, full=False)
    manifest_path = safe_file(payload, MANIFEST)
    manifest = read_json(manifest_path)
    gap_baseline = {'final_path_sha256': baseline['final_path_sha256'], 'assembly_sha256': baseline['assembly_sha256']}
    if (verified['tool'] != tool or verified['run_id'] != proof['run_id'] or manifest['baseline'] != gap_baseline
            or manifest['provenance_sha256'] != files['provenance.json']
            or manifest['server_final_path_sha256'] != files['final_path.json']):
        raise PublicationError(f'{tool}: automatic version does not match the LGZ baseline and committed result')
    metadata_shas = set()
    for name, digest in manifest['files'].items():
        if name.lower().endswith(('.fa', '.fasta', '.fna', '.fq', '.fastq', '.fa.gz', '.fasta.gz', '.fna.gz', '.fq.gz', '.fastq.gz')):
            raise PublicationError('sequence file in Light evidence: ' + name)
        _put_object(archive, seen, safe_file(payload, name), digest)
        metadata_shas.add(digest)
    declared = {(r['dataset'], r['contig']): (r['fasta_sha256'], int(r['length'])) for r in manifest['sources']
                if r['origin'] == 'refinement:' + tool}
    retained = {}
    expected_path = layout.path(f"04_refinement/{TOOL_DIRECTORIES[tool]}/04_accepted/{proof['run_id']}/patches.fa")
    for source in sources:
        if source['origin'] == 'lgz':
            continue
        key = source['dataset'], source['contig']
        identity = source['fasta_sha256'], int(source['length'])
        if (source['origin'] != 'refinement:' + tool or source['path_scope'] != 'workspace'
                or layout.path(source['fasta_path']) != expected_path or key in retained or declared.get(key) != identity):
            raise PublicationError('automatic patch source is not a bound accepted sequence')
        retained[key] = identity
    if retained != declared:
        raise PublicationError('automatic patch source inventory is incomplete')
    added = sorted({digest for digest, _ in retained.values()})
    for digest in added:
        _checked(expected_path, digest)
        # Refuse an accepted-sources FASTA containing extra records. Read long
        # unwrapped patch chromosomes in bounded chunks, not one allocation per record.
        lengths, name, at_start = {}, None, True
        with expected_path.open('rb') as stream:
            while chunk := stream.readline(1024 * 1024):
                if at_start and chunk.startswith(b'>'):
                    if not chunk.endswith(b'\n'):
                        raise PublicationError('invalid accepted FASTA header')
                    name = chunk[1:].strip().decode('ascii')
                    if not name or name in lengths:
                        raise PublicationError('duplicate or empty accepted FASTA header')
                    lengths[name] = 0
                elif name is None:
                    raise PublicationError('sequence without an accepted FASTA header')
                else:
                    lengths[name] += len(chunk.rstrip(b'\r\n'))
                at_start = chunk.endswith(b'\n')
        if lengths != {contig: length for (_, contig), (sha, length) in retained.items() if sha == digest}:
            raise PublicationError('accepted FASTA contains unexpected or missing sequence')
        _put_object(archive, seen, expected_path, digest)
    lm_sha = _put_object(archive, seen, manifest_path, sha256_file(manifest_path))
    metadata_shas.add(lm_sha)
    if metadata_shas.intersection(added):
        raise PublicationError(f'{tool}: role collision between sequence and metadata object')
    return {'run_id': proof['run_id'], 'light_manifest': lm_sha, 'accepted_sequence_objects': added}, metadata_shas


def _verify_written_zip(destination, seen, manifest):
    with zipfile.ZipFile(destination) as check:
        if (len(check.infolist()) != len(seen) + 1 or set(check.namelist()) != {INDEX} | {'objects/' + s for s in seen}
                or json.loads(check.read(INDEX).decode('utf-8')) != manifest):
            raise PublicationError('automatic patch archive inventory mismatch')
        for sha in seen:
            if not SHA256_RE.fullmatch(sha):
                raise PublicationError('invalid object digest in automatic patch')
            digest = hashlib.sha256()
            with check.open('objects/' + sha) as item:
                for block in iter(lambda: item.read(1024 * 1024), b''):
                    digest.update(block)
            if digest.hexdigest() != sha:
                raise PublicationError('automatic patch archive object changed')


def _build(layout, rows, baseline, source, destination, scratch):
    """Legacy v1 Gap-only automatic patch builder (non-project_delivery layouts)."""
    seen, variants = set(), {}
    v1_baseline = {'final_path_sha256': baseline['final_path_sha256'], 'assembly_sha256': baseline['assembly_sha256']}
    with zipfile.ZipFile(destination, 'x', compression=zipfile.ZIP_DEFLATED, allowZip64=True, strict_timestamps=False) as archive:
        server_path = scratch / 'server-base.json'
        server_path.write_bytes(json.dumps(read_json(source), sort_keys=True, separators=(',', ':')).encode())
        _put_object(archive, seen, server_path, v1_baseline['final_path_sha256'])
        projected = scratch / 'base.json'
        project_final_path(layout.root, source, projected, validate_source_locators(layout.root), load_display_source_cards(layout.root))
        app_base = _put_object(archive, seen, projected, sha256_file(projected))
        for tool, row in sorted(rows.items()):
            with tempfile.TemporaryDirectory(dir=scratch) as temp:
                variants[tool], _ = _variant(layout, tool, row, v1_baseline, archive, seen, Path(temp))
        manifest = {'schema': SCHEMA, 'schema_version': 1, 'baseline': v1_baseline,
                    'baseline_app_path': app_base, 'variants': variants}
        archive.writestr(INDEX, json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode())
    _verify_written_zip(destination, seen, manifest)


def _build_v2(layout, gap_rows, tel_info, baseline, source, destination, scratch, *, gap_attempts=None, fallbacks=None):
    """Unified v2 automatic patch builder combining Gap variants and Tel versions."""
    seen = set()
    metadata_objs = set()
    sequence_objs = set()
    gap_variants = {}
    tel_versions = {}
    active_versions = {}

    with zipfile.ZipFile(destination, 'x', compression=zipfile.ZIP_DEFLATED, allowZip64=True, strict_timestamps=False) as archive:
        server_path = scratch / 'server-base.json'
        server_path.write_bytes(json.dumps(read_json(source), sort_keys=True, separators=(',', ':')).encode())
        _put_object(archive, seen, server_path, baseline['final_path_sha256'])
        metadata_objs.add(baseline['final_path_sha256'])

        projected = scratch / 'base.json'
        project_final_path(layout.root, source, projected, validate_source_locators(layout.root), load_display_source_cards(layout.root))
        app_base = _put_object(archive, seen, projected, sha256_file(projected))
        metadata_objs.add(app_base)

        for tool, row in sorted(gap_rows.items()):
            with tempfile.TemporaryDirectory(dir=scratch) as temp:
                v_entry, v_meta = _variant(layout, tool, row, baseline, archive, seen, Path(temp))
            gap_variants[tool] = v_entry
            metadata_objs.update(v_meta)
            sequence_objs.update(v_entry['accepted_sequence_objects'])
            active_versions[f'gap:{tool}'] = {'family': 'gap', 'tool': tool, 'version_id': v_entry['run_id']}

        if tel_info is not None:
            for vsha, loaded in sorted(tel_info['loaded_variants'].items()):
                _put_object(archive, seen, loaded['version_path'], loaded['version_sha'])
                _put_object(archive, seen, loaded['anchor_path'], loaded['anchor_sha'])
                _put_object(archive, seen, loaded['rows_path'], loaded['rows_sha'])
                metadata_objs.update({loaded['version_sha'], loaded['anchor_sha'], loaded['rows_sha']})
                if loaded['patch_path'] is not None:
                    _put_object(archive, seen, loaded['patch_path'], loaded['patch_sha'])
                    sequence_objs.add(loaded['patch_sha'])
                tel_versions[vsha] = loaded['descriptor']
            for tool in policy_order('tel', DEFAULT_POLICY_ID):
                if tool in tel_info['active_tel']:
                    active_versions[f'tel:{tool}'] = {
                        'family': 'tel',
                        'tool': tool,
                        'version_id': tel_info['active_tel'][tool],
                    }

        if metadata_objs.intersection(sequence_objs):
            raise PublicationError('role collision between sequence object and required metadata in automatic patch')

        attempts = {
            'gap': gap_attempts if gap_attempts is not None else _gap_attempts(layout, gap_rows),
            'tel': (
                {
                    'batch_id': tel_info['batch'],
                    'parent_id': tel_info['parent']['parent_id'],
                    'parent_tx': tel_info['parent']['parent_tx'],
                    'status': tel_info['status'],
                    'tools': tel_info['attempt_tools'],
                }
                if tel_info is not None
                else {
                    'batch_id': None,
                    'parent_id': None,
                    'parent_tx': None,
                    'status': 'not_requested',
                    'tools': {},
                }
            ),
        }
        descriptor = {
            'schema': GENERATION_SCHEMA,
            'policy_id': DEFAULT_POLICY_ID,
            'baseline': baseline,
            'baseline_app_path': app_base,
            'origin': _origin_descriptor(layout),
            'gap_variants': gap_variants,
            'tel_versions': tel_versions,
            'active_versions': active_versions,
            'attempts': attempts,
        }
        if fallbacks:
            descriptor['public_fallbacks'] = fallbacks
        gen = generation_id(descriptor)
        manifest = {
            'schema': SCHEMA,
            'schema_version': 2,
            'generation': gen,
            'descriptor': descriptor,
        }
        archive.writestr(INDEX, canonical_utf8_json(manifest))
    _verify_written_zip(destination, seen, manifest)
    return gen


def patch_path(layout):
    if layout.project_delivery:
        # First prepare privately; only the project-generation transaction may expose it.
        return layout.path('.runtime/refinement/project-delivery/prepared.auto.patch.zip')
    return layout.path(f'07_delivery/{layout.result_prefix}.auto.patch.zip')


def publish_auto_patch(root, lock, *, gap_batch=None):
    layout = layout_and_lock(root, lock)
    if not layout.result_prefix:
        return None
    target = patch_path(layout)
    owner = layout.path(RECEIPT)
    state = read_json(owner) if owner.exists() or owner.is_symlink() else {}
    gap_rows = _published_gap(layout)
    baseline_proof_path = layout.path('.runtime/refinement/lgz_baseline.json')
    if not baseline_proof_path.exists():
        if gap_rows or state or target.exists() or target.is_symlink():
            raise PublicationError('automatic patch requires a committed LGZ baseline')
        return None
    baseline_proof = read_json(baseline_proof_path)
    if baseline_proof.get('state') != 'committed':
        raise PublicationError('automatic patch requires a committed LGZ baseline')
    source = _checked(layout.path('metadata/grt_final_path.json'), baseline_proof['binding']['final_path_sha256'])
    baseline = {
        'final_path_sha256': fingerprint(read_json(source)),
        'final_path_file_sha256': baseline_proof['binding']['final_path_sha256'],
        'assembly_sha256': baseline_proof['binding']['assembly_sha256'],
    }
    tel_info = _published_tel(layout, baseline) if layout.project_delivery else None
    if not gap_rows and tel_info is None:
        if state or target.exists() or target.is_symlink():
            raise PublicationError('found an automatic patch without its tool publications')
        return None

    gap_fp = canonical_sha256({
        t: [r[0]['run_id'], r[0]['areas']['final']['new']['files'], r[2]]
        for t, r in sorted(gap_rows.items())
    })
    if layout.project_delivery:
        tel_fp = (
            {
                'batch': tel_info['batch'],
                'parent_current': tel_info['parent_current'],
                'status': tel_info['status'],
                'versions': sorted(tel_info['loaded_variants'].keys()),
                'active': tel_info['active_tel'],
                'attempts': tel_info['attempt_tools'],
            }
            if tel_info is not None
            else None
        )
        from job_final_catalog import public_fallbacks
        fallbacks = public_fallbacks(layout)
        gap_attempts = _gap_attempts(layout, gap_rows, batch=gap_batch)
        key = canonical_sha256({
            'schema': SCHEMA,
            'version': 2,
            'policy_id': DEFAULT_POLICY_ID,
            'baseline': baseline,
            'origin': _origin_descriptor(layout),
            'gap_fp': gap_fp,
            'gap_attempts': gap_attempts,
            **({'public_fallbacks': fallbacks} if fallbacks else {}),
            'tel': tel_fp,
        })
    else:
        v1_baseline = {'final_path_sha256': baseline['final_path_sha256'], 'assembly_sha256': baseline['assembly_sha256']}
        key = fingerprint({
            'schema': SCHEMA,
            'version': 1,
            'baseline': v1_baseline,
            'tools': {t: [r[0]['run_id'], r[0]['areas']['final']['new']['files'], r[2]] for t, r in gap_rows.items()},
        })

    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise PublicationError('automatic patch is not a regular file')
    actual = sha256_file(target) if target.exists() else None
    if actual is not None and (not state or actual not in (state.get('previous'), state.get('sha256'))):
        raise PublicationError('refusing to replace an unowned or modified automatic patch')
    if actual is not None and actual == state.get('sha256') and state.get('generation') == key:
        if 'previous' in state:
            clean = {k: v for k, v in state.items() if k != 'previous'}
            durable_json(owner, clean)
        return actual

    supersedes = set(state.get('supersedes_gap_only') or []) if state.get('gap_tools_fingerprint') == gap_fp else set()
    if actual is not None and state.get('gap_tools_fingerprint') == gap_fp and tel_info is not None:
        supersedes.add(actual)

    ensure_directory(target.parent)
    ensure_directory(owner.parent)
    with tempfile.TemporaryDirectory(dir=owner.parent) as scratch, tempfile.TemporaryDirectory(dir=target.parent, prefix='.auto-') as pending:
        staged = Path(pending) / 'patch.zip'
        if layout.project_delivery:
            descriptor_gen = _build_v2(
                layout, gap_rows, tel_info, baseline, source, staged, Path(scratch), gap_attempts=gap_attempts, fallbacks=fallbacks
            )
        else:
            _build(layout, gap_rows, baseline, source, staged, Path(scratch))
            descriptor_gen = None
        sha = sha256_file(staged)
        with staged.open('rb') as stream:
            os.fsync(stream.fileno())
        receipt_body = {
            'generation': key,
            'sha256': sha,
            'schema_version': 2 if layout.project_delivery else 1,
            'gap_tools_fingerprint': gap_fp,
            'has_gap': bool(gap_rows),
            'has_tel': tel_info is not None,
        }
        if descriptor_gen is not None:
            receipt_body['descriptor_generation'] = descriptor_gen
        if supersedes:
            receipt_body['supersedes_gap_only'] = sorted(supersedes)
        durable_json(owner, {**receipt_body, 'previous': actual})
        if actual is None:
            os.link(staged, target)
        else:
            _checked(target, actual)
            os.replace(staged, target)
        sync_directories(target.parent)
        durable_json(owner, receipt_body)
        return sha


def validate_auto_patch(layout, expected):
    owner = layout.path(RECEIPT)
    target = patch_path(layout)
    if expected is None:
        if owner.exists() or owner.is_symlink() or target.exists() or target.is_symlink():
            # Allow a committed Tel-only v2 patch when Gap was baseline-only/no-gaps.
            if layout.project_delivery and owner.is_file() and not owner.is_symlink():
                proof = read_json(owner)
                if ('previous' not in proof and proof.get('schema_version') == 2
                        and not proof.get('has_gap') and proof.get('has_tel')):
                    _checked(target, proof['sha256'])
                    return
            raise PublicationError('unexpected automatic patch in a baseline-only receipt')
    else:
        proof = read_json(owner)
        if 'previous' in proof:
            raise PublicationError('incomplete or outdated automatic patch receipt')
        if proof.get('sha256') == expected:
            _checked(target, expected)
            return
        if layout.project_delivery and expected in (proof.get('supersedes_gap_only') or []):
            _checked(target, proof['sha256'])
            return
        raise PublicationError('incomplete or outdated automatic patch receipt')
