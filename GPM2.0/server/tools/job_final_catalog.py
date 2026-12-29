"""Publish direct FASTAs from sealed publications, never from a tool's native output.

Public names link to either strict details or the jointly resolved derivative. Each public entry
has a write-ahead ownership record; recovery may finish an interrupted replacement
but must not replace an unrelated file. The TSV (with sequence hashes) is last.
"""
from __future__ import annotations

import csv
import hashlib
import io
import os
import re
from pathlib import Path
import tempfile

from refinement_commit import PublicationError, current_publication, layout_and_lock, read_json
from run_orchestration import sha256_file
from runtime_verification import file_stat_stamp, is_valid_stat_stamp, stat_identity, strict_verify, verify_sealed_file
from workspace_layout import TOOL_DIRECTORIES, WorkspaceLayout
from workspace_migration import durable_json, ensure_directory, sync_directories

COLUMNS = ('version', 'attempt', 'attempt_status', 'published_status', 'accepted_edits', 'fasta', 'sha256', 'publication')
FAST_VERIFY_MIN_BYTES = 16 << 20
OWNERS = '.runtime/refinement/final_catalog'


def _regular(path):
    if path.is_symlink() or not path.is_file():
        raise PublicationError(f'missing or non-regular job result: {path}')
    return path


def _snapshot(path):
    try:
        return stat_identity(path.lstat())
    except FileNotFoundError:
        return None


def _is_valid_inode(value):
    return (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and type(value[0]) is int
        and type(value[1]) is int
    )


def _inspect_entry(layout, name, expected, source):
    target = layout.path('05_final/' + name)
    owner = layout.path(f'{OWNERS}/{name}.json')
    before = _snapshot(target), _snapshot(owner), _snapshot(source) if source else None
    state = read_json(owner) if before[1] is not None else {}
    exists = before[0] is not None
    shared = exists and source is not None and _regular(target).samefile(source)
    actual = expected if shared else None
    if exists and not shared:
        _regular(target)
        stamp = state.get('fasta_stat')
        inode = state.get('fasta_inode')
        inode_ok = not _is_valid_inode(inode) or list(before[0][:2]) == list(inode)
        # A write-ahead receipt's stamp belongs only to next. Before replace,
        # the old file may still be present; identify it by its exact digest.
        if (not strict_verify() and name.endswith('.fa') and is_valid_stat_stamp(stamp)
                and stamp[0] >= FAST_VERIFY_MIN_BYTES and 'previous' not in state and inode_ok):
            if not verify_sealed_file(target, state.get('next'), stamp=stamp, min_bytes=FAST_VERIFY_MIN_BYTES,
                                      check_header=True, allow_symlink=False, hasher=sha256_file):
                raise PublicationError(f'refusing to replace unowned or modified job result: {target}')
            actual = state['next']
        else:
            actual = sha256_file(target)
    if exists and (not state or actual not in (state.get('previous'), state.get('next'))):
        raise PublicationError(f'refusing to replace unowned or modified job result: {target}')
    return target, owner, state, exists, actual, shared, before


def _owned_entry(layout, name, expected, *, source=None, contents=None, fallback=None, inspection=None):
    target, owner, state, exists, actual, shared, before = inspection or _inspect_entry(layout, name, expected, source)
    # Preserve the preflight-to-commit race guard without a second full hash.
    if before[1] != _snapshot(owner):
        raise PublicationError(f'job result owner changed after inspection: {target}')
    for path, previous, sha in ((target, before[0], actual), (source, before[2], expected)):
        if path is None:
            continue
        now = _snapshot(path)
        if now != previous:
            # Installing another version can change link count/ctime on a
            # deduplicated FASTA. Only allow that after exact re-verification.
            if not now or not previous or now[:4] != previous[:4] or sha256_file(_regular(path)) != sha:
                raise PublicationError(f'job result changed after inspection: {path}')
    ensure_directory(owner.parent)
    ensure_directory(target.parent)
    committed = {'next': expected}
    if source is not None:
        st = _regular(source).stat()
        if st.st_size >= FAST_VERIFY_MIN_BYTES:
            committed['fasta_stat'] = [st.st_size, st.st_mtime_ns]
            committed['fasta_inode'] = [st.st_dev, st.st_ino]
    if fallback:
        committed['fallback'] = fallback
    if exists and actual == expected and (source is None or shared):
        if state != committed:
            durable_json(owner, committed)
        return
    # Publish data before the index; failure is retryable with the same inputs or
    # a new attempt. A hard link is intentional: no duplicate chromosome payload.
    with tempfile.TemporaryDirectory(prefix='.publish-', dir=target.parent) as tmp:
        staged = Path(tmp) / 'entry'
        if source is not None:
            os.link(source, staged)
        else:
            with staged.open('xb') as stream:
                stream.write(contents)
                stream.flush()
                os.fsync(stream.fileno())
        durable_json(owner, {'previous': actual, **committed})
        if exists:
            os.replace(staged, target)
        else:
            os.link(staged, target)  # exclusive create; never adopt a racing unrelated file
        sync_directories(target.parent)
        durable_json(owner, committed)


def publish_catalog(root, lock, attempt, attempts, *, baseline_status='published', fallbacks=None):
    layout = layout_and_lock(root, lock)
    if layout.project_delivery and layout.path('.runtime/telomere/publishing.json').exists():
        from telomere_commit import recover
        recover(layout,lock)
    if layout.result_prefix is None:
        return None
    if set(attempts) - TOOL_DIRECTORIES.keys():
        raise PublicationError('unknown automatic result in job catalog')
    rows, entries = [], []
    for tool in ('lgz', *TOOL_DIRECTORIES):
        status = baseline_status if tool == 'lgz' else attempts.get(tool, {}).get('status', 'not_requested')
        home = layout.path('05_final/' + ('00_lgz' if tool == 'lgz' else TOOL_DIRECTORIES[tool]))
        files = None
        if tool == 'lgz':
            pointer = layout.path('.runtime/refinement/lgz_baseline.json')
            if pointer.exists() or pointer.is_symlink():
                proof = read_json(pointer)
                if proof.get('state') != 'committed' or proof.get('schema') != 'cgat.lgz-baseline-publication':
                    raise PublicationError('LGZ publication is not committed')
                files, publication = proof['files']['files'], proof['binding']['final_path_sha256']
        else:
            proof = current_publication(root, tool, verify=False)
            if proof is not None:
                files, publication = proof['areas']['final']['new']['files'], proof['transaction']
                if status == 'published' and attempts[tool].get('publication_transaction') != publication:
                    raise PublicationError('job catalog tool does not match the attempted publication')
        row = [tool, attempt, status, '', '', '', '', '']
        if files is not None:
            source, provenance = _regular(home / 'assembly.fa'), _regular(home / 'provenance.json')
            fstat = proof.get('fasta_stat') if isinstance(proof, dict) else None
            if (
                not verify_sealed_file(
                    source, files['assembly.fa'], stamp=fstat or (), min_bytes=FAST_VERIFY_MIN_BYTES,
                    check_header=True, allow_symlink=False, hasher=sha256_file
                )
                or sha256_file(provenance) != files['provenance.json']
            ):
                raise PublicationError(f'{tool} direct result does not match its publication receipt')
            prov = read_json(provenance)
            if prov['tool'] != tool:
                raise PublicationError('job catalog provenance tool mismatch')
            name = f'{layout.result_prefix}.{tool}.fa'
            sha = files['assembly.fa']
            fallback = (fallbacks or {}).get(tool)
            if fallbacks is None or (tool != 'lgz' and status != 'published'):
                # Pending, failed and unrequested tools retain the previous public
                # version only for the very same strict publication.
                owner = layout.path(f'{OWNERS}/{name}.json')
                state = read_json(owner) if owner.exists() else {}
                prior = state.get('fallback')
                if prior and prior['publication'] == publication and prior['sha256'] == state['next']:
                    fallback = prior
            edits = 0 if tool == 'lgz' else prov['accepted_edit_count']
            if fallback:
                if (fallback['strict_sha256'] != sha or not re.fullmatch(
                        rf'05_final/(?:highcopy|telomere)_fallback/[\w.-]+/{tool}\.provisional\.fa', fallback['fasta'])):
                    raise PublicationError('fallback differs from strict publication')
                source = _regular(layout.path(fallback['fasta']))
                sha = fallback['sha256']
                if not verify_sealed_file(source, sha, stamp=fallback['fasta_stat'], allow_symlink=False):
                    raise PublicationError('changed fallback FASTA')
                fallback = dict(fallback, publication=publication)
                edits += len(fallback['edits'])
            entries.append((name, sha, source, fallback))
            row[3:] = [prov['status'] if not fallback else 'accepted_fallback', edits, name, sha, publication]
        elif status == 'published':
            raise PublicationError(f'missing committed publication for {tool}')
        elif tool != 'lgz' and tool not in attempts:
            continue
        rows.append(row)
    automatic_sha = hashlib.sha256(_encode(rows)).hexdigest()
    from telomere_catalog import catalog_rows
    data = _encode(rows + catalog_rows(layout) + _manual_rows(layout))
    digest = hashlib.sha256(data).hexdigest()
    # Do not advance any public name if another entry (including the TSV) is
    # already known to be unowned or modified. Recheck at each replace as well.
    inspected = {name: _inspect_entry(layout, name, sha, source) for name, sha, source, _ in entries}
    index = _inspect_entry(layout, 'results.tsv', digest, None)
    for name, sha, source, fallback in entries:
        _owned_entry(layout, name, sha, source=source, fallback=fallback, inspection=inspected[name])
    _owned_entry(layout, 'results.tsv', digest, contents=data, inspection=index)
    return automatic_sha


def _encode(rows):
    buf = io.StringIO(newline='')
    writer = csv.writer(buf, delimiter='\t', lineterminator='\n')
    writer.writerow(COLUMNS); writer.writerows(rows)
    return buf.getvalue().encode('utf-8')


def _manual_rows(layout):
    if not layout.project_delivery:
        return []
    from manual_genome import SCHEMA, names
    directory = layout.path('04_refinement/manual')
    if directory.is_symlink(): raise PublicationError('linked manual jobs directory')
    rows=[]
    for pointer in sorted(directory.glob('*/manual-delivery.json')):
        batch=pointer.parent.name
        if not re.fullmatch(r'[0-9a-f]{64}',batch) or pointer.parent.is_symlink(): raise PublicationError('invalid manual delivery location')
        receipt=read_json(pointer)
        if receipt.get('schema') != SCHEMA: continue  # earlier, local-only task; never infer a genome
        if receipt.get('batch')!=batch: raise PublicationError('mismatched manual genome batch')
        result=names(layout,batch)
        for k,p in result.items():
            if sha256_file(_regular(p))!=receipt['files'][k]: raise PublicationError('manual result changed: '+str(p))
        accepted=receipt['accepted']; tag='manual-'+batch[:16]
        rows.append([tag,batch,'published','accepted' if accepted else 'unchanged_from_export',str(accepted),result['fasta'].name,receipt['files']['fasta'],batch])
    return rows


def _read_catalog(layout,*,recover=False):
    path=_regular(layout.path('05_final/results.tsv'))
    owner=read_json(layout.path(OWNERS+'/results.tsv.json'))
    acceptable={owner.get('next')}
    if recover: acceptable.add(owner.get('previous'))
    if sha256_file(path) not in acceptable: raise PublicationError('job results.tsv differs from its ownership receipt')
    with path.open(encoding='utf-8',newline='') as stream:
        reader=csv.reader(stream,delimiter='\t')
        if next(reader,None)!=list(COLUMNS): raise PublicationError('unexpected job catalog columns')
        rows=list(reader)
    if any(len(r)!=len(COLUMNS) for r in rows): raise PublicationError('malformed job result row')
    automatic=[r for r in rows if not r[0].startswith('manual-')]
    from telomere_catalog import valid_key
    if any(r[0] not in ('lgz',*TOOL_DIRECTORIES) and not valid_key(r[0]) for r in automatic): raise PublicationError('unknown automatic result')
    return automatic, [r for r in rows if r[0].startswith('manual-')]


def _checked_projection(layout, version, name, sha, publication):
    if name != f'{layout.result_prefix}.{version}.fa':
        raise PublicationError('unexpected fallback catalog name')
    owner = read_json(layout.path(f'{OWNERS}/{name}.json'))
    projection = owner.get('fallback') or {}
    if (owner.get('next') != sha or projection.get('sha256') != sha
            or projection.get('publication') != publication
            or not verify_sealed_file(_regular(layout.path('05_final/' + name)), sha,
                                      stamp=projection['fasta_stat'], allow_symlink=False, hasher=sha256_file)):
        raise PublicationError('fallback projection differs from job result')
    return projection


def public_fallbacks(layout):
    """Portable public projection, separate from strict App/engine version identities."""
    if not layout.path('05_final/results.tsv').exists():
        return {}
    automatic, _ = _read_catalog(layout)
    result = {}
    for version, _, _, status, _, name, sha, publication in automatic:
        if status == 'accepted_fallback':
            projection = _checked_projection(layout, version, name, sha, publication)
            result[version] = {k: projection[k] for k in ('strict_sha256', 'sha256', 'edits')}
    return result


def refresh_manual_catalog(layout):
    automatic,_=_read_catalog(layout,recover=True)
    data=_encode(automatic+_manual_rows(layout))
    _owned_entry(layout,'results.tsv',hashlib.sha256(data).hexdigest(),contents=data)


def validate_catalog(layout, expected):
    automatic,manual=_read_catalog(layout)
    from telomere_catalog import valid_key, catalog_rows
    if ([r for r in automatic if valid_key(r[0])] != catalog_rows(layout) or not expected or
        hashlib.sha256(_encode([r for r in automatic if not valid_key(r[0])])).hexdigest()!=expected or manual!=_manual_rows(layout)):
        raise PublicationError('job result catalog changed after publication')
    for version,_,_,status,_,file,sha,publication in automatic:
        if not file: continue
        if status == 'accepted_fallback':
            _checked_projection(layout, version, file, sha, publication)
            continue
        if file!=f'{layout.result_prefix}.{version}.fa' or not verify_sealed_file(
            _regular(layout.path('05_final/'+file)), sha, check_header=True, allow_symlink=False, hasher=sha256_file
        ):
            raise PublicationError('invalid or changed direct genome: '+file)


def record_early_failure(root, lock, attempt, exit_code):
    # Never relabel a successful or recoverable publication because a later phase failed.
    if exit_code:
        layout = WorkspaceLayout.detect(root)
        baseline = layout.path('.runtime/refinement/lgz_baseline.json')
        if layout.result_prefix and not (baseline.exists() or baseline.is_symlink()):
            publish_catalog(root, lock, attempt, {}, baseline_status='failed_before_publication')
    return exit_code
