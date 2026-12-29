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
from .splice import repetitive
from .stage_alignment import probe_edit
from .stage_io import atomic_write_json, slice_segment
from .splice_proof import _placement as _reference_placement
from .structural_support import source_bases

SIDECAR = 'telomere_fallback_candidates.json'
SCHEMA = 'lgz_telomere_fallback_v2'
READ_SCHEMAS = (SCHEMA, 'lgz_telomere_fallback_v1')
TIER = 'provisional_telomere_fallback'
ACCEPTED = 'accepted_telomere_fallback'
SUPERSEDED = 'superseded_by_telomere_refinement'
CHANGED = 'skipped_terminal_changed'
ANCHOR = 500
CONSENSUS = 'multi_donor_consensus_tip_fallback'
INTERNAL = 'internal_telomere_outer_tail_fallback'
FOREIGN_TAIL = 'reference_end_foreign_tail_fallback'
END_FLANK = 10_000
END_CONTEXT = 50_000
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


def _end_placement(locus, chrom, segment, left):
    """Require one long primary reaching the actual reference edge, not a repeat-only hit."""
    ds, name = segment['dataset_name'], segment['contig_name']
    rows = [r for r in locus.alignments(ds, name)
            if r['t'] == chrom and r['strand'] == segment['orientation'] and not r['secondary']
            and (r['c'] == 0 if left else r['d'] == r['tn']) and r['b']-r['a'] >= END_CONTEXT
            and 100*r['m'] >= 99*r['k']]
    if len(rows) != 1:
        return
    hit, = rows
    low = left == (hit['strand'] == '+')
    overhang = hit['a'] if low else hit['qn']-hit['b']
    if hit['qn'] != segment['length'] or not 0 < overhang <= 100_000:
        return
    start = overhang if left else hit['qn']-overhang-END_FLANK
    flank = slice_segment(segment, start, start+END_FLANK)
    bases = source_bases(flank, locus.sources, 0, END_FLANK)
    proof = _reference_placement(locus, chrom, flank, bases, 99)
    edge = 0 if left else hit['tn']-1
    if proof and proof[1] is hit and proof[0]['projected'][0 if left else 1] == edge:
        return overhang, proof[0]


def _shared_shoulder(backbone, donor):
    # A reference may itself end in a long array. Require an exact, locally
    # discriminating subtelomeric block on the same diagonal as the repeat.
    for i in range(0, END_CONTEXT, 1000):
        block = backbone[i:i+1000]
        j = donor.find(block)
        if (j >= 0 and abs(i-j) <= 100 and backbone.find(block) == backbone.rfind(block)
                and j == donor.rfind(block) and not repetitive(block)):
            return [i, j]


def _foreign_tail_trials(status, seq, rules, guard):
    """Independent reference evidence for a split Q0 tip, never a relaxed single-anchor splice.

    The two assemblies must reach the same reference end and continue in phase.
    Only an entire, independently placed foreign suffix/prefix can be displaced.
    """
    internal = status.get('internal_telomere')
    if (not internal or internal.get('reason') != 'internal_telomere_outer_tail_unverified'
            or internal['q2_end']-internal['q2_start']+1 < 3000):
        return
    auth = getattr(guard, 'authorization', None)
    policy = auth and auth.assignment_policy
    chrom, end = status['chr'], status['terminal']
    left = end == '5prime'
    if (not policy or not policy.locality_active or not policy.locus
            or not policy.locus.receipt_v2 or chrom not in policy.axes):
        return
    locus = policy.locus
    chrom_path = getattr(guard, 'paths', None) and guard.paths.get(chrom)
    if not chrom_path:
        return
    seg = chrom_path[0 if left else -1]
    if (seg['segment_kind'] != 'source' or not seg['evidence_ids']
            or not all(e.startswith('ev-q0-selection-') for e in seg['evidence_ids'])):
        return
    ds, name = seg['dataset_name'], seg['contig_name']
    if seg['source_start'] != 1 or seg['source_end'] != len(locus.sources[ds, name]):
        return
    # Bind the cut to the paired foreign alignment, not a motif's arbitrary phase.
    low = left == (seg['orientation'] == '+')
    hits = [h for h in locus.alignments(ds, name) if h['t'] in policy.axes and h['t'] != chrom
            and (h['a'] == 0 if low else h['b'] == h['qn']) and not h['secondary']
            and 3000 <= h['b']-h['a'] <= 15000 and 30 <= h['mq'] <= 254]
    if len(hits) != 1:
        return
    hit, = hits
    n = hit['b']-hit['a']
    motif = next((r['motif'] for r in rules if r['rule_id'] == internal['rule_id']), None)
    if not motif or hit['qn'] != seg['length'] or abs(n-internal['tail_bp']) >= len(motif):
        return
    locus._load_reference()
    foreign = dict(seg, source_start=hit['a']+1, source_end=hit['b'], length=n, orientation=hit['strand'])
    bases = source_bases(foreign, locus.sources, 0, n)
    displaced = _reference_placement(locus, hit['t'], foreign, bases, 99)
    if not displaced or displaced[1] is not hit:
        return
    backbone = _end_placement(locus, chrom, seg, left)
    if not backbone:
        return
    overhang, placement = backbone
    shared = overhang-n
    if not 3000 <= shared <= 15000:
        return
    size = overhang+END_CONTEXT
    start = 0 if left else seg['length']-size
    context = source_bases(seg, locus.sources, start, start+size)
    if context != (seq[:size] if left else seq[-size:]):
        return
    tract = context[n:overhang] if left else context[-overhang:-n]
    period = len(motif)
    if period > shared or tract[:period] not in motif*2 or tract[period:] != tract[:-period]:
        return
    shoulder = context[overhang:] if left else context[:END_CONTEXT]
    for (set_id, member), (key, domain) in sorted(auth.members.items()):
        if set_id != guard.donor_set_id or key.dataset == ds:
            continue
        profile = policy.profiles.get((key.dataset, key.contig))
        if not profile:
            continue
        targets = profile['targets']
        if len(targets) != 1 or targets[0]['target'] != chrom or targets[0]['orientation'] not in ('+', '-'):
            continue
        length = len(locus.sources[key.dataset, key.contig])
        if domain.start or domain.end != length:
            continue
        donor = dict(segment_kind='source', dataset_name=key.dataset, contig_name=key.contig,
                     source_start=1, source_end=length, length=length, evidence_ids=[],
                     orientation=targets[0]['orientation'])
        projection = _end_placement(locus, chrom, donor, left)
        if not projection or projection[0] <= overhang:
            continue
        total, donor_placement = projection
        start = 0 if left else length-total
        extension = source_bases(donor, locus.sources, start, start+total)
        if (extension[-shared:] if left else extension[:shared]) != tract:
            continue
        used = extension[:-shared] if left else extension[shared:]
        in_phase = used[-period:] == tract[:period] if left else used[:period] == tract[-period:]
        if (not in_phase or used.count(motif)*period*100 < 99*len(used)
                or set(used)-set('ACGT') or not _present(used, end, rules)):
            continue
        inner = total if left else start-END_CONTEXT
        block = _shared_shoulder(shoulder, source_bases(donor, locus.sources, inner, inner+END_CONTEXT))
        if not block:
            continue
        cut = n if left else len(seq)-n
        piece = slice_segment(donor, 0, len(used)) if left else slice_segment(donor, length-len(used), length)
        extract = slice_segment(donor, 0, total+END_CONTEXT) if left else slice_segment(donor, inner, length)
        yield dict(chr=chrom, terminal=end, member_id=member, source_dataset=key.dataset, source_contig=key.contig,
                   orientation=donor['orientation'], used_source_start=piece['source_start'], used_source_end=piece['source_end'],
                   extract_source_start=extract['source_start'], extract_source_end=extract['source_end'],
                   q2_cut_after=cut, q2_displaced_bp=n, extension_length=len(used)-n,
                   used_sequence_sha256=sha256_ascii(used), telomere_bp=used.count(motif)*len(motif),
                   reference_proof=dict(backbone=placement, foreign=displaced[0], donor=donor_placement,
                                        foreign_chr=hit['t'], shared_bp=shared, rule_id=internal['rule_id'],
                                        shoulder_offsets=block, member_id=member,
                                        context_bp=size, context_sha256=sha256_ascii(context)))


def _same_context(seq, left, proof):
    if not isinstance(proof, dict):
        return False
    n = proof.get('context_bp')
    if type(n) is not int or n <= 0 or len(seq) < n:
        return False
    return sha256_ascii(seq[:n] if left else seq[-n:]) == proof.get('context_sha256')


def collect_telomere_fallbacks(pending, proposals, q2, q3, rules, q3_sha256, guard):
    rows = []
    for oid, status in pending.items():
        chrom, end = status['chr'], status['terminal']
        left = end == '5prime'
        if not proposals.get(oid) and not status.get('internal_telomere'):
            continue
        if _present(q3[chrom], end, rules):
            continue
        # Probe every supporter against the live frame, including strict winners'
        # donor reservations. Only the winner can reserve an interval itself.
        viable = []
        for t in proposals.get(oid, ()):
            n = t['q2_displaced_bp']
            _, tip, anchor = _tip(q3[chrom], left, n)
            if len(anchor) != ANCHOR or (tip, anchor) != _tip(q2[chrom], left, n)[1:]:
                continue
            if probe_edit(guard, dict(t, target_end=t['q2_cut_after'])) is None:
                viable.append(t)

        def trials():
            yield from _ranked(viable, status.get('internal_telomere'))
            for t in _foreign_tail_trials(status, q2[chrom], rules, guard):
                if _same_context(q3[chrom], left, t['reference_proof']):
                    yield t, FOREIGN_TAIL, [t['source_dataset']]

        for t, tier, datasets in trials():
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
            if tier == FOREIGN_TAIL:
                rows[-1]['reference_proof'] = t['reference_proof']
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
            or doc.get('schema') not in READ_SCHEMAS or q3 != doc.get('q3_sha256')):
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
    if mode not in ('lgz_only', 'post_telomere_refinement') or fallback_doc.get('schema') not in READ_SCHEMAS:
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
                or (row['fallback_tier'] == FOREIGN_TAIL and not _same_context(seq, left, row['reference_proof']))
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
