"""Resolve both fallback families on strict inputs, writing at most one FASTA per version."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

try:
    from runtime_verification import read_stage_stamps, strict_verify, verify_sealed_file
except ModuleNotFoundError:
    from ..runtime_verification import read_stage_stamps, strict_verify, verify_sealed_file

from . import highcopy_fallback as gaps, telomere_fallback as tips
from .common import sha256_file, write_fasta_and_sha256
from .source_store import IndexedSourceCatalog
from .stage_io import atomic_write_json

FAST_VERIFY_MIN_BYTES = 16 << 20
GAP = 'highcopy_fallback'
TEL = 'telomere_fallback'


def _sidecars(layout):
    sealed = {GAP: gaps.load_sidecar(layout), TEL: tips.load_telomere_sidecar(layout)}
    return {k: v for k, v in sealed.items() if v and v[0]['candidates']}


def seals(layout):
    return {k: v[1] for k, v in _sidecars(layout).items()} or None


def _verified_fasta(path, sha, stamp):
    # Legacy proofs without an authenticated stamp must still hash the bytes.
    return verify_sealed_file(path, sha, stamp=stamp or (), min_bytes=FAST_VERIFY_MIN_BYTES,
                              check_header=True, allow_symlink=False, hasher=sha256_file)


def _link_or_copy(src, dst):
    try:
        os.link(src, dst)
    except (OSError, NotImplementedError):
        shutil.copy2(src, dst)


def _baseline_stamp(layout, expected_sha=None):
    if strict_verify():
        return None
    checkpoint = layout.path('grt/checkpoints/step3.json')
    stamps = read_stage_stamps(layout.root, 'step3', checkpoint, hasher=sha256_file)
    if not stamps:
        return None
    logical = 'grt/q/q3.fa'
    rel = layout.relative(logical)
    if expected_sha is not None:
        try:
            cp = json.loads(checkpoint.read_text(encoding='utf-8'))
            hashes = cp.get('output_hashes') if isinstance(cp, dict) else None
            bound = hashes.get(logical, hashes.get(rel)) if isinstance(hashes, dict) else None
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        if bound != expected_sha:
            return None
    return stamps.get(logical, stamps.get(rel))


def _catalog(directory, path, chromosomes, *, dataset='input', wrap=60):
    # write_assembly wraps at 60; Q3 at 80. An index hint lets IndexedSourceCatalog
    # verify separators in blocks instead of parsing millions of lines in
    # Python. It validates every record and falls back to scanning on mismatch.
    if (not chromosomes or path.stat().st_size < FAST_VERIFY_MIN_BYTES
            or Path(str(path) + '.fai').is_file()):
        return IndexedSourceCatalog([(dataset, path, None)])
    offset, rows = 0, []
    for chrom in chromosomes:
        if not isinstance(chrom, dict):
            return IndexedSourceCatalog([(dataset, path, None)])
        name = chrom.get('chr')
        length = chrom.get('q4_length' if dataset == 'q3' else 'length')
        if not isinstance(name, str) or not name or type(length) is not int or length <= 0 or re.search(r'\s', name):
            return IndexedSourceCatalog([(dataset, path, None)])
        offset += len(name.encode()) + 2
        width = min(wrap, length)
        rows.append(f'{name}\t{length}\t{offset}\t{width}\t{width+1}\n')
        offset += length + (length + wrap - 1) // wrap
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory) as index:
        index.writelines(rows)
        index.flush()
        return IndexedSourceCatalog([(dataset, path, Path(index.name))])


def _ordered_records(genome, resolved):
    # Keep original FASTA order and stream untouched LazySequence records
    # through their existing bounded, digest-verifying write_fasta_record.
    for key in genome:
        chrom = key[1]
        yield chrom, resolved[chrom] if chrom in resolved else genome[key]


def _gap_input(doc, base, path, provenance, q3):
    seals = provenance['artifacts']
    final = path.with_name('final_path.json')
    if (provenance['baseline']['assembly_sha256'] != q3
            or not _verified_fasta(path, seals['assembly.fa'], provenance.get('fasta_stat'))
            or sha256_file(final) != seals['final_path.json']):
        raise ValueError('fallback refinement binding changed')
    metadata = json.loads(final.read_bytes())
    return seals['assembly.fa'], gaps._lift_candidates(doc, base, metadata) if doc else None, metadata.get('chromosomes')


def _tel_gaps(doc, base, parent_dir, parent, additions):
    # A Tel variant only prepends/appends. Shift lifted parent intervals by the native left addition.
    if parent['parent_id'] == 'lgz':
        # No gap edits to lift: match the unique Q3 anchor pair on the variant.
        return doc
    final = parent_dir / 'final_path.json'
    if sha256_file(final) != parent['path_sha256']:
        raise ValueError('changed telomere gap parent path')
    doc = gaps._lift_candidates(doc, base, json.loads(final.read_bytes()))
    rows = []
    for row in doc['candidates']:
        bound = row.get('_lift')
        if isinstance(bound, (tuple, list)):
            offset = additions.get(row['chr'] + '.L', {}).get('length', 0)
            row = dict(row, _lift=tuple(v + offset for v in bound))
        rows.append(row)
    return dict(doc, candidates=rows)


def _edits(ledger, doc, accepted):
    candidates = {r['object_id']: r for r in doc['candidates']}
    for entry in ledger:
        if entry['outcome'] != accepted:
            continue
        row = candidates[entry['object_id']]
        yield dict(entry, source=dict(dataset=row['source_dataset'], contig=row['source_contig'],
                                      start=row['source_start'], end=row['source_end'], orientation=row['orientation']))


def stage(layout, batch_id, inputs, directory, *, tel_parent=None):
    """Return ledgers and ordered public edits. No public names are changed here."""
    from .stage_io import source_catalog
    if not re.fullmatch(r'[\w.-]+', batch_id) or batch_id in ('.', '..'):
        raise ValueError('invalid fallback batch')
    sealed = _sidecars(layout)
    if not sealed:
        return {}, {}
    baseline = layout.path('grt/q/q3.fa')
    q3 = next(iter(sealed.values()))[2]
    if not _verified_fasta(baseline, q3, _baseline_stamp(layout, expected_sha=q3)) or any(v[2] != q3 for v in sealed.values()):
        raise ValueError('fallback Q3 binding changed')
    mode = 'post_telomere_refinement' if tel_parent else 'post_refinement' if inputs else 'lgz_only'
    if not tel_parent:
        inputs = {'lgz': (baseline, None), **inputs}
    results = {k: dict(sidecar_sha256=v[1], q3_sha256=q3, mode=mode, versions={}) for k, v in sealed.items()}
    public, written = {}, {}
    affected = {row['chr'] for doc, _, _ in sealed.values() for row in doc['candidates']}
    with ExitStack() as stack:
        sources = source_catalog(layout.root)
        if hasattr(sources, 'close'):
            stack.callback(sources.close)
        hint = None
        metadata = layout.path('metadata/grt_final_path.json')
        if (baseline.stat().st_size >= FAST_VERIFY_MIN_BYTES and not Path(str(baseline)+'.fai').is_file()
                and metadata.is_file() and not metadata.is_symlink()):
            hint = json.loads(metadata.read_bytes()).get('chromosomes')
        base = stack.enter_context(_catalog(directory, baseline, hint, dataset='q3', wrap=80))
        for name, (path, proof) in inputs.items():
            if not re.fullmatch(r'[\w.-]+', name):
                raise ValueError('invalid fallback variant')
            expected, additions, chromosomes = q3, {}, None
            doc = sealed[GAP][0] if GAP in sealed else None
            if tel_parent:
                expected, additions = tips._refined(path, proof, q3, batch_id)
                if doc:
                    doc = _tel_gaps(doc, base, tel_parent, proof['parent'], additions)
            elif name != 'lgz':
                expected, doc, chromosomes = _gap_input(doc, base, path, proof, q3)
            with ExitStack() as version:
                same_as_base = path == baseline or (
                    expected == q3 and not additions and path.exists() and os.path.samefile(path, baseline)
                )
                genome = base if same_as_base else version.enter_context(_catalog(directory, path, chromosomes))
                records = {c: genome[ds, c] for ds, c in genome if c in affected}
                edits, accepted = [], []
                if doc:
                    lifted = name != 'lgz' and (not tel_parent or proof['parent']['parent_id'] != 'lgz')
                    records, ledger = gaps.resolve_highcopy_fallbacks(
                        records, doc, sources, mode='post_refinement' if lifted else 'lgz_only')
                    results[GAP]['versions'][name] = dict(input_sha256=expected, ledger=ledger)
                    edits.extend(_edits(ledger, doc, gaps.ACCEPTED))
                    if edits:
                        accepted.append(GAP)
                if TEL in sealed:
                    tip_doc = sealed[TEL][0]
                    # End-relative binding survives internal length changes. Never
                    # replace a tip supplied by the native Tel tool.
                    tip_mode = 'post_telomere_refinement' if tel_parent else 'lgz_only'
                    records, ledger = tips.resolve_telomere_fallbacks(
                        records, tip_doc, sources, mode=tip_mode, additions=additions, baseline=base)
                    results[TEL]['versions'][name] = dict(input_sha256=expected, ledger=ledger)
                    if any(e['outcome'] == tips.ACCEPTED for e in ledger):
                        edits.extend(_edits(ledger, tip_doc, tips.ACCEPTED))
                        accepted.append(TEL)
                if edits:
                    filename = name + '.provisional.fa'
                    source = directory / accepted[0] / filename
                    # No-op siblings often have the very same strict FASTA and
                    # ordered edits. Share their wrap and data blocks as well.
                    identity = expected, json.dumps(edits, sort_keys=True)
                    if identity in written:
                        prior, sha = written[identity]
                        source.parent.mkdir(exist_ok=True)
                        _link_or_copy(prior, source)
                    else:
                        sha = write_fasta_and_sha256(source, _ordered_records(genome, records))
                        written[identity] = source, sha
                    for family in accepted:
                        dest = directory / family / filename
                        if dest != source:
                            dest.parent.mkdir(exist_ok=True)
                            _link_or_copy(source, dest)
                        results[family]['versions'][name].update(
                            fasta=f'05_final/{family}/{batch_id}/{filename}', sha256=sha)
                    st = source.stat()
                    public[name] = dict(strict_sha256=expected, sha256=sha, edits=edits,
                                        fasta_stat=[st.st_size, st.st_mtime_ns],
                                        fasta=results[accepted[0]]['versions'][name]['fasta'])
                del records
    for family, result in results.items():
        atomic_write_json(directory / family / 'resolution.json', result)
    return results, public


def publish(layout, batch, inputs):
    """Gap worker: stage LGZ even when native tools also produced versions."""
    bid = batch['batch_id']
    home = layout.path('05_final')
    home.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=home, prefix='.fallback-') as tmp:
        results, public = stage(layout, bid, inputs, Path(tmp))
        for family, result in results.items():
            target = layout.path(f'05_final/{family}/{bid}')
            target.parent.mkdir(exist_ok=True)
            backup = Path(tmp) / ('old-' + family)
            if target.exists():
                target.rename(backup)
            try:
                (Path(tmp) / family).rename(target)
            except BaseException:
                if backup.exists() and not target.exists():
                    backup.rename(target)
                raise
            batch[family] = result
            if family == TEL and not layout.path('.runtime/telomere/current.json').exists():
                atomic_write_json(layout.path(tips.CURRENT), dict(batch_id=bid, sha256=sha256_file(target / 'resolution.json')))
        if public:
            batch['public_fallbacks'] = public
    return results.get(GAP)
