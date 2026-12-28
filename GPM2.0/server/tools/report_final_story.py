"""Read-only, complete Final Path preview from the current publication, never an N-count delta."""
import csv
from pathlib import PurePosixPath

from report_gap_story import checked_json, source
from report_inventory import SHA, obj, physical
from report_q0_tracks import label, project_final_bands
from run_orchestration import file_signature, sha256_file
from workspace_layout import TOOL_DIRECTORIES


def source_lengths(layout, folder, files):
    if 'sources.tsv' not in files:
        return {}
    p = physical(layout.root, folder + '/sources.tsv'); sig = file_signature(p)
    if sha256_file(p) != files['sources.tsv']:
        raise ValueError('committed source catalog changed')
    sizes = {}
    with p.open(encoding='utf-8', newline='') as h:
        for row in csv.DictReader(h, delimiter='\t'):
            key = label(row['dataset']), label(row['contig']); n = int(row['length'])
            if n <= 0 or key in sizes: raise ValueError('invalid committed source catalog')
            sizes[key] = n  # Never export path, sequence, or private catalog columns.
    if file_signature(p) != sig: raise ValueError('source catalog changed while reading')
    return sizes


def project_path(final, sizes, *, refined):
    rows = []; seen = set(); sids = set()
    edits = {e['edit_id']: e for e in final.get('edits', [])}
    for c in final['chromosomes']:
        chrom = label(c['chr']); n = c['length' if refined else 'q4_length']; sha = c['sha256' if refined else 'q4_sha256']
        if chrom in seen or type(n) is not int or n <= 0 or not SHA.fullmatch(sha):
            raise ValueError('invalid final chromosome')
        seen.add(chrom); pos = 0; parts = []
        for s in c['segments']:
            sid = label(s['segment_id']); size = s['length']; kind = label(s['kind'])
            if sid in sids or type(size) is not int or size <= 0: raise ValueError('invalid final segment')
            sids.add(sid); end = pos + size
            if refined and (s['output_start'], s['output_end']) != (pos, end):
                raise ValueError('discontinuous committed output track')
            src = source(s.get('source') if kind != 'gap' else s.get('refinement_source'))
            if not src and kind != 'gap': raise ValueError('source-backed segment lacks coordinates')
            if src:
                x,y = src['span']; full = sizes.get((src['dataset'],src['name']))
                if y-x != size or full is not None and y>full or s.get('orientation',src['strand'])!=src['strand']:
                    raise ValueError('invalid adopted source slice')
                src['length'] = full
            eid = s.get('refinement_edit_id'); gids = []
            if eid:
                e=edits[eid]; gids = [label(v) for v in e['gap_ids']]
                if (sid not in e['replacement_segment_ids'] or e['chromosome']!=chrom or not e['output_start']<=pos<end<=e['output_end']
                        or set(gids)!=set(s['original_gap_ids'])): raise ValueError('unbound refinement segment')
            parts.append(dict(start=pos,end=end,kind=kind,source=src,edit=label(eid) if eid else None,gaps=gids));pos=end
        if pos!=n: raise ValueError('final segment length differs from chromosome')
        rows.append(dict(chr=chrom,length=n,sha256=sha,parts=parts))
    if not rows: raise ValueError('missing complete chromosome paths')
    return rows


def final_gap_tracks(tracks, path, sha, inventories, recover):
    from report_q0_tracks import overlay_tracks, references
    from server_report_io import fasta_stats
    if sha in inventories:
        return overlay_tracks(tracks, inventories[sha], final=True)
    if not recover:
        return tracks
    stats = fasta_stats(path, gap_positions=True)
    if stats['sha256'] != sha:
        raise ValueError('final gap inventory differs from published FASTA')
    return overlay_tracks(tracks, references(stats), final=True)


def recorded_output(server_directory, relative):
    # Only the publication-time output directory may locate a file on the server.
    if not isinstance(server_directory,str) or not relative.startswith('05_final/'):
        return relative, False
    home = PurePosixPath(server_directory)
    if not home.is_absolute() or home.name!='05_final' or '..' in home.parts or any(ord(c)<32 for c in server_directory):
        return relative, False
    return str(home / relative.removeprefix('05_final/')), True


def check_fasta(layout,relative,expected,receipt,verify_content=False):
    path=physical(layout.root,relative)
    if not SHA.fullmatch(expected or '') or not path.is_file():raise ValueError('published FASTA missing')
    stamp=receipt.get('fasta_stat');st=path.stat()
    if (verify_content or stamp and stamp!=[st.st_size,st.st_mtime_ns]) and sha256_file(path)!=expected:
        raise ValueError('published FASTA differs from receipt')


def _fallback_tracks(tracks, edits, sizes):
    """Gap cuts use strict coordinates; terminal cuts follow them in ledger order."""
    by_chr = {c['chr']: c for c in tracks}
    gaps = sorted((e for e in edits if 'start0' in e), key=lambda e: -e['start0'])
    for e in gaps + [e for e in edits if 'terminal' in e]:
        c = by_chr[e['chr']]
        if 'terminal' in e:
            cut = e['cut_after']
            a, b = (0, cut) if e['terminal'] == '5prime' else (cut, c['length'])
            if b-a != e['displaced_bp']:
                raise ValueError('inconsistent fallback terminal cut')
        else:
            a, b = e['start0'], e['end0']
        if not 0 <= a < b <= c['length']:
            raise ValueError('fallback outside chromosome')
        donor = source(e['source'])
        donor['length'] = sizes.get((donor['dataset'], donor['name']))
        width = donor['span'][1] - donor['span'][0]
        delta = width - (b-a)
        parts = [dict(start=a, end=a+width, kind='source', source=donor, edit=e['outcome'], gaps=[])]
        for part in c['parts']:
            x, y = part['start'], part['end']
            for lo, hi, shift in ((x, min(y, a), 0), (max(b, x), y, delta)):
                if lo >= hi:
                    continue
                src = part['source']
                if src and (lo, hi) != (x, y):
                    left, right = lo-x, y-hi
                    if src['strand'] == '-':
                        left, right = right, left
                    src = dict(src, span=[src['span'][0]+left, src['span'][1]-right])
                parts.append(dict(part, start=lo+shift, end=hi+shift, source=src))
        c.update(parts=sorted(parts, key=lambda p: p['start']), length=c['length']+delta, sha256=None)
    return tracks


def supplied_version(layout, tool, receipt, files, final, *, quick, transaction, edits, verify_content=False, gap_args=({},False), fallback=None):
    code = '00_lgz' if tool=='lgz' else TOOL_DIRECTORIES[tool]; folder=layout.relative('05_final/'+code)
    expected = files.get('assembly.fa'); detail = folder+'/assembly.fa'
    check_fasta(layout,detail,expected,receipt,verify_content)
    relative, public_sha = detail, expected
    accepted = []
    if layout.result_prefix:
        public=f'05_final/{layout.result_prefix}.{tool}.fa'
        # The overview can be generated before the direct-name catalog transaction.
        # Its committed details FASTA is still valid. Never borrow a previous public version.
        if fallback and fallback['strict_sha256'] == expected:
            public_sha = fallback['sha256']
        if quick.get(tool,{}).get('publication_verified') and quick[tool]['relpath']==public and quick[tool]['sha256']==public_sha:
            from job_final_catalog import _read_catalog
            auto,_ = _read_catalog(layout)
            if any(r[0]==tool and r[7]==transaction and r[6]==public_sha for r in auto):
                p=physical(layout.root,public)
                if public_sha != expected:
                    accepted = fallback['edits']
                elif not p.samefile(physical(layout.root,detail)) and sha256_file(p)!=expected:
                    raise ValueError('public FASTA changed')
                relative=public
    path, absolute = recorded_output(receipt.get('server_final_directory'), relative)
    geometry_note=None
    try:
        sizes=source_lengths(layout,folder,files)
    except (KeyError,TypeError,ValueError,OSError):
        sizes={};geometry_note='source_extents_unverified'
    try:
        tracks=final_gap_tracks(project_path(final,sizes,refined=tool!='lgz'),physical(layout.root,detail),expected,*gap_args)
        if accepted:
            tracks = _fallback_tracks(tracks, accepted, sizes)
    except (KeyError,TypeError,ValueError):
        tracks=None;geometry_note='incomplete_or_unverified_path'
    return dict(tool=tool, fasta=path, absolute=absolute, sha256=public_sha if accepted else expected,
                edits=edits, tracks=tracks, geometry_note=geometry_note, fallback_edits=accepted)


def _seal_matches_final_path(layout, seal, original, expected_sha):
    entry = seal.get(original)
    if entry is None:
        return False
    if isinstance(entry, str):
        return entry == expected_sha
    if isinstance(entry, dict):
        src = physical(layout.root, layout.relative('metadata/grt_final_path.json'))
        if not src.is_file():
            return False
        st = src.stat()
        return (
            entry.get('size') == st.st_size
            and entry.get('mtime_ns') == st.st_mtime_ns
            and sha256_file(src) == expected_sha
        )
    return False


def final_versions(layout, lgz, ref, batch, pickup, mode, verify_content=False, recover_gap_positions=False):
    versions = _published_versions(layout, lgz, ref, batch, pickup, mode, verify_content, recover_gap_positions)
    refs = lgz.get('reference_tracks')
    if versions and isinstance(refs, dict) and refs:
        # Share the selection and sealed PAF handles across tools; each track owns its bands.
        tracks = [c for version in versions for c in version['tracks'] or ()]
        project_final_bands(layout, tracks, refs, q0_selection_sha=lgz.get('q0_selection_sha256'))
    return versions


def _published_versions(layout, lgz, ref, batch, pickup, mode, verify_content, recover_gap_positions):
    gap_args = (lgz.get('gap_inventory', {}), recover_gap_positions)
    projections = (batch or {}).get('public_fallbacks', {})
    if mode in ('lgz_failed','manual_only') or (batch or {}).get('status')=='invalidated': return []
    quick={r['label_key']:r for r in pickup if r['category']=='fasta'}
    if ref['tools']:
        from refinement_commit import current_publication
        versions=[]
        for t in ref['tools']:
            if not t['publication_verified']: continue
            tool=t['tool'];j=current_publication(layout.root,tool,verify=False); rec=batch['tools'][tool]
            if not j or (j['transaction'],j['run_id'])!=(rec['publication_transaction'],t['run_id']): continue
            f=j['areas']['final']['new']['files'];folder=layout.relative('05_final/'+TOOL_DIRECTORIES[tool]);final=checked_json(layout,folder,'final_path.json',f)
            versions.append(supplied_version(layout,tool,j,f,final,quick=quick,transaction=j['transaction'],edits=t.get('accepted_edit_count'), verify_content=verify_content,gap_args=gap_args, fallback=projections.get(tool)))
        if versions or (batch or {}).get('status') != 'no_remaining_gaps':
            return versions
    if layout.version==2:
        pointer=layout.relative('.runtime/refinement/lgz_baseline.json')
        if not physical(layout.root,pointer).is_file(): return []
        r=obj(layout.root,pointer)
        if r.get('schema')!='cgat.lgz-baseline-publication' or r.get('state')!='committed': return []
        f=r['files']['files'];binding=r['binding'];folder=layout.relative('05_final/00_lgz')
        if (binding.get('assembly_sha256'),binding.get('final_path_sha256'))!=(f.get('assembly.fa'),f.get('final_path.json')): return []
        # Bind this baseline to the report's run or invocation instead of accepting a stale directory.
        seal=(batch or {}).get('baseline_inputs') or {}; original=str(layout.path('metadata/grt_final_path.json'))
        seal_ok = _seal_matches_final_path(layout, seal, original, f['final_path.json'])
        if (original in seal and not seal_ok or lgz.get('final_fasta_sha256') not in (None,f['assembly.fa'])
                or not (seal_ok or lgz.get('final_fasta_sha256')==f['assembly.fa'])): return []
        final=checked_json(layout,folder,'final_path.json',f)
        return [supplied_version(layout,'lgz',r,f,final,quick=quick,transaction=f['final_path.json'],edits=None,verify_content=verify_content,gap_args=gap_args, fallback=projections.get('lgz'))]
    ck='grt/checkpoints/finalize.json'
    if not physical(layout.root,ck).is_file():return []
    r=obj(layout.root,ck);f=r.get('output_hashes',{});raw='metadata/grt_final_path.json'
    if r.get('status')!='success' or r.get('stage')!='finalize' or raw not in f:return []
    final=checked_json(layout,'metadata','grt_final_path.json',{'grt_final_path.json':f[raw]});rel=final['q4_relpath']
    if rel not in ('grt/q/q3.fa','grt/q/q4.fa') or not f.get(rel) or lgz.get('final_fasta_sha256')!=f[rel] or not physical(layout.root,rel).is_file() or verify_content and sha256_file(physical(layout.root,rel))!=f[rel]:return []
    tracks=final_gap_tracks(project_path(final,{},refined=False),physical(layout.root,rel),f[rel],*gap_args)
    return [dict(tool='lgz',fasta=rel,absolute=False,sha256=f[rel],edits=None,tracks=tracks)]
