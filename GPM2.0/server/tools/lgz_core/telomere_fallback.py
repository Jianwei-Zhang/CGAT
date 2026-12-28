"""Provisional terminal replacements. Never a strict LGZ edit or refinement input."""
from collections import defaultdict
from contextlib import ExitStack
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import tempfile

from .common import reverse_complement, sha256_ascii, sha256_file, write_fasta_and_sha256
from .source_store import IndexedSourceCatalog
from .stage_alignment import probe_edit
from .stage_io import atomic_write_json

SIDECAR = 'telomere_fallback_candidates.json'
SCHEMA = 'lgz_telomere_fallback_v1'
TIER = 'provisional_telomere_fallback'
ACCEPTED = 'accepted_telomere_fallback'
SUPERSEDED = 'superseded_by_telomere_refinement'
CHANGED = 'skipped_terminal_changed'
ANCHOR = 500
CONSENSUS = 'multi_donor_consensus_tip_fallback'
INTERNAL = 'internal_telomere_outer_tail_fallback'
UNCONSERVED = 'terminal_displaced_tip_not_conserved'
REASONS = {UNCONSERVED, 'terminal_overlap_too_internal', 'internal_telomere_outer_tail_unverified'}
CURRENT = '.runtime/telomere/fallback.json'


def _present(seq, end, rules):
    try:
        from lgz_step3 import terminal_signal
    except ModuleNotFoundError:
        from ..lgz_step3 import terminal_signal
    return terminal_signal(seq, end, rules)['present']


def eligible_tiers(reason, displaced, internal, limit):
    tiers = []
    if reason == UNCONSERVED and 100 < displaced <= limit:
        tiers.append(CONSENSUS)
    if (reason in REASONS and internal and 0 < displaced <= 15000 and internal['tail_bp'] <= 15000
            and abs(displaced - internal['tail_bp']) <= 100):
        tiers.append(INTERNAL)
    return tiers


def _ranked(trials, internal):
    # Bounded windows, not single linkage: 1811/1831/1851 cannot form one cluster.
    for tier in (INTERNAL, CONSENSUS):
        cuts = defaultdict(list)
        for t in trials:
            if tier in t['fallback_tiers']:
                cuts[t['q2_displaced_bp']].append(t)
        groups = []
        for start in sorted(cuts):
            cluster = [t for d in range(start, start + 21) for t in cuts.get(d, ())]
            datasets = sorted({t['source_dataset'] for t in cluster})
            if tier == CONSENSUS and len(datasets) < 2:
                continue
            for t in cluster:
                delta = abs(t['q2_displaced_bp'] - internal['tail_bp']) if tier == INTERNAL else 0
                support = min(2, len(datasets)) if tier == INTERNAL else len(datasets)
                rank = (-support, delta, -t['minimap_identity'], -t['minimap_overlap'], -t['telomere_bp'],
                        t['source_dataset'], t['source_contig'], t['candidate_id'], t['minimap_line'])
                groups.append((rank, t, datasets))
        for _, trial, datasets in sorted(groups, key=lambda item: item[0]):
            yield trial, tier, datasets


def _tip(seq, left, n):
    cut = n if left else len(seq) - n
    if left:
        return cut, seq[:cut], seq[cut:cut+ANCHOR]
    return cut, seq[cut:], seq[max(0, cut-ANCHOR):cut]


def collect_telomere_fallbacks(pending, proposals, q2, q3, rules, q3_sha256, guard):
    rows = []
    for oid, status in pending.items():
        chrom, end = status['chr'], status['terminal']
        left = end == '5prime'
        if not proposals.get(oid) or _present(q3[chrom], end, rules):
            continue
        # Probe every supporter against the live frame, including strict winners'
        # donor reservations. Only the winner can reserve an interval itself.
        viable = []
        for t in proposals[oid]:
            n = t['q2_displaced_bp']
            _, tip, anchor = _tip(q3[chrom], left, n)
            if len(anchor) != ANCHOR or (tip, anchor) != _tip(q2[chrom], left, n)[1:]:
                continue
            if probe_edit(guard, dict(t, target_end=t['q2_cut_after'])) is None:
                viable.append(t)
        for t, tier, datasets in _ranked(viable, status.get('internal_telomere')):
            if guard.try_accept(dict(t, target_end=t['q2_cut_after'])) is not None:
                continue
            n = t['q2_displaced_bp']
            cut, tip, anchor = _tip(q3[chrom], left, n)
            rows.append(dict(chr=chrom, terminal=end, object_id=oid, tier=TIER, fallback_tier=tier,
                             supporting_datasets=datasets, q3_cut_after=cut, displaced_bp=n,
                             source_dataset=t['source_dataset'], source_contig=t['source_contig'],
                             source_start=t['used_source_start'], source_end=t['used_source_end'],
                             orientation=t['orientation'], used_length=n+t['extension_length'],
                             used_sha256=t['used_sequence_sha256'], telomere_bp=t['telomere_bp'],
                             inner_anchor_len=ANCHOR, inner_anchor=anchor, inner_anchor_sha256=sha256_ascii(anchor),
                             displaced_sha256=sha256_ascii(tip)))
            break
    return dict(schema=SCHEMA, q3_sha256=q3_sha256, rules=rules, candidates=rows)


def load_telomere_sidecar(layout):
    logical = 'grt/evidence/step3/' + SIDECAR
    path = layout.path(logical)
    checkpoint = layout.path('grt/checkpoints/step3.json')
    if not path.exists() and not checkpoint.exists():
        return None
    cp = json.loads(checkpoint.read_bytes())
    hashes = cp.get('output_hashes', {})
    expected = hashes.get(logical, hashes.get(layout.relative(logical)))
    if not expected and not path.exists() and not path.is_symlink():
        return None  # Historical Step 3 without fallback support.
    if path.is_symlink() or not path.is_file():
        raise ValueError('missing or linked telomere fallback sidecar')
    data = path.read_bytes()
    digest, doc = sha256(data).hexdigest(), json.loads(data)
    q3 = hashes.get('grt/q/q3.fa', hashes.get(layout.relative('grt/q/q3.fa')))
    if (cp['status'] != 'success' or not q3 or expected != digest
            or doc.get('schema') != SCHEMA or q3 != doc.get('q3_sha256')):
        raise ValueError('unsealed or stale telomere fallback sidecar')
    return doc, digest, q3


def _verified_tip(row, sources, rules):
    a, b = row['source_start'] - 1, row['source_end']
    used = sources[row['source_dataset'], row['source_contig']][a:b].upper()
    if row['orientation'] == '-':
        used = reverse_complement(used)
    if (row['orientation'] not in ('+', '-') or a < 0 or len(used) != b-a or len(used) != row['used_length']
            or len(used) <= row['displaced_bp'] or not re.fullmatch('[ACGT]+', used)
            or sha256_ascii(used) != row['used_sha256'] or not _present(used, row['terminal'], rules)):
        raise ValueError('telomere fallback donor integrity failure')
    return used


class _Splice:
    """Slice-only view for terminal scans and bounded FASTA writes on indexed genomes."""
    def __init__(self, seq, cut, used, left):
        self.a, self.b = (used, seq) if left else (seq, used)
        self.split, self.offset = (len(used), cut) if left else (cut, 0)

    def __len__(self):
        return self.split + len(self.b) - self.offset

    def __getitem__(self, key):
        start, end, step = key.indices(len(self))
        if step != 1:
            raise ValueError('terminal view requires a contiguous slice')
        first = self.a[start:min(end, self.split)] if start < self.split else ''
        if end <= self.split:
            return first
        shift = self.offset - self.split
        return first + self.b[max(start, self.split)+shift:end+shift]


def resolve_telomere_fallbacks(genome_records, fallback_doc, source_catalog, *, mode, additions=(), baseline=None):
    """Locate from each physical end: an opposite-end edit may have shifted the Q3 cut."""
    if mode not in ('lgz_only', 'post_telomere_refinement') or fallback_doc.get('schema') != SCHEMA:
        raise ValueError('invalid telomere fallback mode or schema')
    records, ledger, rules = dict(genome_records), [], fallback_doc['rules']
    for row in fallback_doc['candidates']:
        chrom, end, n = row['chr'], row['terminal'], row['displaced_bp']
        left = end == '5prime'
        seq = records.get(chrom)
        entry = dict(chr=chrom, terminal=end, tier=TIER, fallback_tier=row['fallback_tier'],
                     object_id=row['object_id'], outcome=CHANGED)
        ledger.append(entry)
        if seq is None:
            continue
        if _present(seq, end, rules) or chrom + ('.L' if left else '.R') in additions:
            if mode == 'post_telomere_refinement':
                entry['outcome'] = SUPERSEDED
            continue
        cut, tip, anchor = _tip(seq, left, n)
        original = genome_records[chrom] if baseline is None else baseline['q3', chrom]
        if (end not in ('5prime', '3prime') or n <= 0 or len(tip) != n
                or (mode == 'lgz_only' and (n if left else len(original)-n) != row['q3_cut_after'])
                or len(anchor) != ANCHOR or row['inner_anchor_len'] != ANCHOR
                or anchor != row['inner_anchor'] or sha256_ascii(anchor) != row['inner_anchor_sha256']
                or sha256_ascii(tip) != row['displaced_sha256']):
            continue
        used = _verified_tip(row, source_catalog, rules)
        result = _Splice(seq, cut, used, left)
        if not _present(result, end, rules):
            raise ValueError('telomere fallback result lacks external signal')
        records[chrom] = result[:] if isinstance(seq, str) else result
        entry.update(outcome=ACCEPTED, cut_after=cut, displaced_bp=n, used_sha256=row['used_sha256'])
    return records, ledger


def _refined(path, publication, q3, batch_id):
    files = publication['inventory']['files']
    final = path.with_name('final_path.json')
    parent = publication['parent']
    if (publication['transaction'] != batch_id or parent['lgz_sha256'] != q3
            or (parent['parent_id'] == 'lgz' and parent['assembly_sha256'] != q3)
            or sha256_file(path) != files['assembly.fa'] or sha256_file(final) != files['final_path.json']):
        raise ValueError('telomere fallback refinement binding changed')
    doc = json.loads(final.read_bytes())
    if doc['schema'] != 'cgat.telomere-path.v1' or doc['parent'] != publication['parent']:
        raise ValueError('telomere fallback parent changed')
    return files['assembly.fa'], doc['additions']


def publish_telomere_fallbacks(layout, batch, inputs):
    from .stage_io import source_catalog

    sealed = load_telomere_sidecar(layout)
    if not sealed or not sealed[0]['candidates']:
        return
    doc, digest, q3 = sealed
    baseline = layout.path('grt/q/q3.fa')
    if baseline.is_symlink() or sha256_file(baseline) != q3:
        raise ValueError('telomere fallback Q3 binding changed')
    batch_id = batch['batch_id']
    if not re.fullmatch(r'[\w.-]+', batch_id) or batch_id in ('.', '..'):
        raise ValueError('invalid telomere fallback batch')
    mode = 'post_telomere_refinement' if inputs else 'lgz_only'
    inputs = inputs or {'lgz': (baseline, None)}
    result = dict(sidecar_sha256=digest, q3_sha256=q3, mode=mode, versions={})
    target = layout.path('05_final/telomere_fallback/' + batch_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        sources = source_catalog(layout.root)
        if hasattr(sources, 'close'):
            stack.callback(sources.close)
        stage = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=target.parent)))
        for name, (path, pub) in inputs.items():
            if not re.fullmatch(r'[\w.-]+', name):
                raise ValueError('invalid telomere variant name')
            expected, additions = (q3, ()) if mode == 'lgz_only' else _refined(path, pub, q3, batch_id)
            with IndexedSourceCatalog([('input', path, None)]) as genome:
                records, ledger = resolve_telomere_fallbacks(
                    {c: genome[ds, c] for ds, c in genome}, doc, sources, mode=mode, additions=additions)
                version = dict(input_sha256=expected, ledger=ledger)
                if any(e['outcome'] == ACCEPTED for e in ledger):
                    filename = name + '.provisional.fa'
                    version['fasta'] = (target / filename).relative_to(layout.root).as_posix()
                    version['sha256'] = write_fasta_and_sha256(stage / filename, records.items())
                result['versions'][name] = version
                del records
        atomic_write_json(stage / 'resolution.json', result)
        backup = None
        if target.exists():
            backup = Path(tempfile.mkdtemp(prefix='.old-', dir=target.parent))
            backup.rmdir()
            target.rename(backup)
        try:
            stage.rename(target)
        except BaseException:
            if backup and not target.exists():
                backup.rename(target)
            raise
        if backup:
            shutil.rmtree(backup, ignore_errors=True)
        atomic_write_json(layout.path(CURRENT), dict(batch_id=batch_id, sha256=sha256_file(target / 'resolution.json')))
    print(f'[PROVISIONAL TELOMERE FALLBACK] {target}', flush=True)
    return result


def telomere_fallback_summary(layout, batch):
    counts = {'available': 0, ACCEPTED: 0, SUPERSEDED: 0, CHANGED: 0}
    try:
        sealed = load_telomere_sidecar(layout)
        if not sealed:
            return counts
        doc, digest, q3 = sealed
        counts['available'] = len(doc['candidates'])
        result = (batch or {}).get('telomere_fallback')
        if not result:
            ptr_path = layout.path(CURRENT)
            if ptr_path.is_symlink():
                return counts
            ptr = json.loads(ptr_path.read_bytes())
            bid = ptr['batch_id']
            if not isinstance(bid, str) or not re.fullmatch(r'[\w.-]+', bid) or bid in ('.', '..'):
                return counts
            res_path = layout.path('05_final/telomere_fallback/' + bid + '/resolution.json')
            if res_path.is_symlink():
                return counts
            data = res_path.read_bytes()
            if sha256(data).hexdigest() != ptr['sha256']:
                return counts
            result = json.loads(data)
        if result['sidecar_sha256'] == digest and result['q3_sha256'] == q3:
            for status in (ACCEPTED, SUPERSEDED, CHANGED):
                counts[status] = len({e['object_id'] for v in result['versions'].values()
                                      for e in v['ledger'] if e['outcome'] == status})
    except (KeyError, ValueError, TypeError, AttributeError, OSError):
        pass  # Historical or incomplete workspace: never report unsealed candidates.
    return counts
