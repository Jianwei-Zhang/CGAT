"""Deterministic policy probes, no native aligners or archived data."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server.tests.test_q0_admission import dna
from server.tests.test_step2_micro_fragment_prune import _gap, _src
from server.tools import lgz_step3 as tel
from server.tools.lgz_core import reference_locality as rl, stage_alignment as aln, step2_engine as s2
from server.tools.lgz_core.donor_assignment_policy import (
    AnchorProof, LocusAssignmentPolicy, assess_donor_v2, audit_rows, snapshot,
)
from server.tools.lgz_core.q0_sources import Interval, SourceKey
from server.tools.lgz_core.source_intervals import SourceAuthorization


def frame(paths, sources, donors, **kwargs):
    sizes = {SourceKey(*key): len(seq) for key, seq in sources.items()}
    members = {('D', name): (SourceKey('ds', name), Interval(0, len(sources['ds', name]))) for name in donors}
    auth = SourceAuthorization(sizes, members, {k: [Interval(0, n)] for k, n in sizes.items()},
                               fingerprint='fixture', **kwargs)
    return auth.frame(paths, 'D', 'working')


class RefillTests(unittest.TestCase):
    def flank(self, *, clip=0, matches=None, cigar='auto', strand='+', side='L', mismatch=False, strict=True):
        query = dna(10000, 2)
        n = len(query) - clip
        a = 0 if side == 'L' else clip
        donor = query[a:a+n]
        if mismatch:
            donor = donor[:-1] + ('A' if donor[-1] != 'A' else 'G')
        if strand == '-':
            donor = aln.reverse_complement(donor)
        raw = f'q\t10000\t{a}\t{a+n}\t{strand}\td\t{n}\t0\t{n}\t{matches or n}\t{n}\t60'
        if cigar is not None:
            raw += '\tcg:Z:' + (f'{n}M' if cigar == 'auto' else cigar)
        row = dict(raw=raw, side=side, strand=strand, query='q', target='d', qstart=a, qend=a+n, tstart=0, tend=n)
        return aln.refill_flank_rejection(row, query, donor, strict=strict)

    def test_discovery_does_not_authorize_large_trim_or_paralog(self):
        self.assertEqual(self.flank(clip=8859, strict=False), 'refill_excessive_flank_trim')
        self.assertEqual(self.flank(matches=4000), 'refill_low_identity')
        self.assertEqual(self.flank(clip=1, side='R'), 'refill_nonflush_crossing_gap')
        self.assertEqual(self.flank(clip=1, strict=False), '')

    def test_cigar_consumption_terminal_indel_and_oriented_real_bases(self):
        for cigar in (None, '10000M1', '9999M', '9999M1I1D', '10000M\tcg:Z:10000M'):
            self.assertEqual(self.flank(cigar=cigar), 'refill_cigar_invalid', cigar)
        for strand in '+-':
            self.assertEqual(self.flank(strand=strand, mismatch=True), 'refill_seam_mismatch')
            for side in 'LR':
                self.assertEqual(self.flank(strand=strand, side=side), '')

    def test_reverse_paired_refill_replays_both_sides_and_preserves_hull(self):
        left, right = dna(3000, 1), dna(3000, 2)
        flanks, gaps, names = aln.build_flanks('q1', ['C'], {'C': left + 'N'*100 + right})
        donor = aln.reverse_complement(left + 'TGC' + right)
        member = dict(member_id='d', dataset_name='ds', contig_name='d', source_start=101,
                      source_end=6103, orientation='-')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'a.paf'
            path.write_text(''.join(f'{q}\t3000\t0\t3000\t-\td\t6003\t{x}\t{x+3000}\t3000\t3000\t60\tcg:Z:3000M\n'
                                    for (q, _), x in zip(flanks, (3003, 0))))
            rows = aln.parse_paf(path, names, {'d': len(donor)})
            (c,), rejects = aln.build_candidates('step2', rows, gaps, {'d': member}, {'d': donor},
                                                 refill_queries=dict(flanks))
        self.assertFalse(list(rejects))
        self.assertEqual((c['fill_sequence'], c['orientation'], c['anchor_source_interval']), ('TGC', '+', (101, 6103)))

    def test_refill_rounds_recheck_cached_rows_after_origin_renumbering(self):
        left, right = dna(3000, 7), dna(3000, 8)
        records = {'C': left + 'N'*100 + right}
        donor = left + 'G' + right
        member = dict(member_id='d', fasta_record_name='d', dataset_name='ds', contig_name='d',
                      orientation='+', source_start=1, source_end=len(donor))
        donor_set = dict(donor_set_id='D', fasta_sha256='0'*64)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def cached(plan, server, flanks, *args, **kwargs):
                cache = server / 'leaf'
                cache.mkdir(exist_ok=True)
                aln.write_fasta(cache / 'flanks.fa', flanks)
                (l, _), (r, _) = flanks
                # One clipped alternative, one missing cg and one clean pair.
                (cache / 'result.paf').write_text(
                    f'{l}\t3000\t0\t2999\t+\td\t6001\t0\t2999\t2999\t2999\t60\tcg:Z:2999M\n'
                    f'{l}\t3000\t0\t3000\t+\td\t6001\t0\t3000\t3000\t3000\t60\n'
                    f'{l}\t3000\t0\t3000\t+\td\t6001\t0\t3000\t3000\t3000\t60\tcg:Z:3000M\n'
                    f'{r}\t3000\t0\t3000\t+\td\t6001\t3001\t6001\t3000\t3000\t60\tcg:Z:3000M\n')
                return cache, True, 'C'

            ids = []
            for name in ('round1', 'round2'):
                origin = dict(object_id='original', crossing_alignment=True) if name == 'round1' else dict(
                    object_id='corrected', coalesced_object_ids=['original'])
                with patch.object(s2, 'materialize_chromosome_alignment', side_effect=cached):
                    gaps, rows, _, rejected = s2.run_refill_alignment(
                        root, root, 'stage', '0'*64, ['C'], records, [], donor_set, [member], {}, 1,
                        execution_profile='baseline', round_name=name, loaded_donor_records={'d': donor},
                        resolve_origins=lambda gs: gs[0].update(origin=origin), corrected_origins={'corrected'})
                self.assertEqual([r['reason'] for r in rejected], ['refill_nonflush_crossing_gap', 'refill_cigar_invalid'])
                self.assertEqual([(r['left_line'], r['validation_passed']) for r in rows], [(3, False)])
                guard = frame({'C': [_src('ds', 'x', 3000), _gap(), _src('ds', 'y', 3000)]},
                              {('ds', 'x'): left, ('ds', 'y'): right, ('ds', 'd'): donor}, ['d'])
                s2.arbitrate_refills(rows, guard, rejected)
                self.assertTrue(rows[0]['validation_passed'])
                self.assertEqual(rows[0]['anchor_source_interval'], (1, 6001))
                ids.append(gaps[0]['object_id'])
            self.assertNotEqual(*ids)

    def arbitrate(self, clipped=False, occupied=False):
        candidates = []
        for name in ('a', 'b'):
            trim = 10 if clipped and name == 'a' else 0
            candidates.append(dict(stage='step2', candidate_id=name, object_id='gap', chr='C', outcome='candidate',
                                   member_id=name, source_dataset='ds', source_contig=name, orientation='+',
                                   source_start=1, source_end=10, target_start=101, target_end=200,
                                   input_start=101-trim, input_end=200, trim_left=trim, trim_right=0,
                                   identity=0.9995 if clipped and not trim else 1., mapq=0, aligned_length=2000,
                                   validation_passed=False, left_line=1, right_line=2))
        paths = {'C': [_src('ds', 'a' if occupied else 'x', 100), _gap(), _src('ds', 'y', 100)]}
        guard = frame(paths, {('ds', name): 'A'*100 for name in 'abxy'}, 'ab')
        table = aln.RejectionTable(s2.REJECTION_FIELDS)
        return s2.arbitrate_refills(candidates, guard, table), list(table)

    def test_minimal_displacement_beats_clipped_perfect(self):
        rows, _ = self.arbitrate(clipped=True)
        self.assertEqual([r['candidate_id'] for r in rows if r['outcome'] == 'accepted'], ['b'])

    def test_ambiguity_only_among_live_legal_loci(self):
        rows, rejects = self.arbitrate()
        self.assertEqual([r['reason'] for r in rejects], ['refill_ambiguous_rival_locus'] * 2)
        self.assertFalse(any(r['validation_passed'] for r in rows))
        rows, rejects = self.arbitrate(occupied=True)
        self.assertFalse(rejects)
        self.assertEqual([r['outcome'] for r in rows], ['conflicted', 'accepted'])

    def test_projected_q0_island_both_passes_and_non_q0_control(self):
        sources = {('ds', 'a'): 'A'*10000, ('ds', 'b'): 'C'*500, ('ds', 'c'): 'T'*10000}
        paths = {'C': [_src('ds', 'a', 10000), _gap(), _src('ds', 'b', 500, orientation='-'),
                       _gap(), _src('ds', 'c', 10000)]}
        records = {'C': s2.path_sequence(paths['C'], sources)}
        guard = frame(paths, sources, [], q0_intervals={SourceKey('ds', 'b'): [Interval(0, 500)]})
        protected = guard.authorization.protected_query_intervals(paths)
        self.assertEqual(protected['C'], [(10100, 10600)])
        for phase in ('pre_round2', 'post_round2'):
            for keep in (True, False):
                _, result, events = s2.prune_isolated_micro_fragments(
                    'run', ['C'], paths, records, '0'*64, sources, pass_name=phase,
                    protected_intervals=protected if keep else {})
                self.assertEqual(len(result['C']), 20700 if keep else 20100)
                self.assertEqual(bool(events), not keep)


class LocalityTests(unittest.TestCase):
    def test_anchor_junction_foreign_arm_and_audit_replay(self):
        profile = dict(dataset='ds', contig='d', length=30000, cls='split_arm_inter_chr', junctions=[[1200,1200]],
                       loci=[dict(kind='exclusive', cores=[[1200,30000]], chrs=['C'], roles=['primary']),
                             dict(kind='exclusive', cores=[[0,1200]], chrs=['D'], roles=['primary'])])
        locality = rl.ReferenceLocality(dict(schema=rl.SCHEMA, kernel=rl.KERNEL, axes=['C'], contigs=[profile]))
        policy = LocusAssignmentPolicy(snapshot([], {('ds', 'd'): 30000}, ['C']), lambda: locality)
        row = dict(chr='C', source_dataset='ds', source_contig='d', source_start=1242, source_end=22000)
        self.assertIsNone(policy.check(row, 'addition'))
        row['anchor_source_interval'] = (101, 30000)
        self.assertEqual(policy.check(row, 'addition'), 'donor_crosses_suspected_junction')
        audit, = audit_rows([row])
        self.assertEqual(rl.relied_interval(audit), (100, 30000))
        self.assertEqual(policy.check(audit, 'addition'), 'donor_crosses_suspected_junction')
        profile['junctions'] = []
        self.assertEqual(policy.check(row, 'addition'), 'donor_in_foreign_arm')

    def test_abstention_and_uncertain_tails_need_proof_even_with_label(self):
        for reason in ('repeat_abstained', 'unlocalized_interval', 'foreign_co_mapping_locus'):
            local = dict(status='fallback', reason=reason, localized=reason != 'repeat_abstained')
            for targets in ([], [dict(target='C', support_bp=900)]):
                profile = dict(seq_length=1000, targets=targets)
                for role, kind in [('addition', 'two_discriminating_target_flanks_v1'),
                                   ('terminal_addition', 'terminal_unique_anchor_v1')]:
                    kwargs = dict(target_chr='C', role=role)
                    self.assertEqual(assess_donor_v2(profile, local, **kwargs).status, 'rejected')
                    proof = AnchorProof('C', kind, ('l', 'r') if role == 'addition' else ('l',))
                    decision = assess_donor_v2(profile, local, anchor_proof=proof, **kwargs)
                    self.assertEqual((decision.status, decision.tier), ('allowed', 2))
        absent = dict(status='fallback', reason='reference_absent', localized=False)
        self.assertEqual(assess_donor_v2(dict(seq_length=1000, targets=[]), absent,
                                         target_chr='C', role='addition').reason, 'grt_promoted')


class TerminalTests(unittest.TestCase):
    rules = [dict(rule_id='tip', motif='TTTAGGG', chromosome_min_repeat=10,
                  donor_min_repeat=10, min_telomere_bp=500)]
    tip = ('TTTAGGG' * 5 + 'A') * 6

    def fixture(self, side, overlap, extension, *, tail=0, donor_overlap=None):
        left = side == '5prime'
        flank = 'G' * tail
        q2 = flank + overlap if left else overlap + flank
        donor_overlap = donor_overlap or overlap
        donor = extension + donor_overlap if left else donor_overlap + extension
        n, m = len(overlap), len(donor_overlap)
        member = dict(dataset_name='ds', contig_name=side, source_start=1, source_end=len(donor),
                      member_id=side, orientation='+')
        a, b = (len(extension), tail) if left else (0, 0)
        hit = dict(ref_record='r', ref_min=a+1, ref_max=a+m, query_min=b+1, query_max=b+n,
                   ref_aligned=m, query_aligned=n, orientation='+', identity=0.9999, line_number=1)
        c, = tel.extract_terminal_candidates('C', side, side, [hit], {'r': member}, {'r': donor}, self.rules)
        c.update(mummer_evidence_id='mum', minimap_evidence_id='mm')
        self.assertEqual(c['outcome'], 'candidate')
        return c, member, q2, donor

    def validate(self, fixture, *, cigar=None):
        c, member, q2, donor = fixture
        left = c['terminal'] == '5prime'
        qlen = len(c['extract_sequence'])
        n = min(c['mummer_aligned_length'], tel.OVERLAP_ANCHOR_MAX_BP)
        qspan = n + int(cigar is not None)
        q0 = qlen - qspan if left else 0
        t0 = c['mummer_query_start'] - 1 if left else c['mummer_query_end'] - n
        raw = (f"{c['candidate_id']}\t{qlen}\t{q0}\t{q0+qspan}\t+\tC__{c['terminal']}__q2\t{len(q2)}"
               f"\t{t0}\t{t0+n}\t{n-1}\t{qspan}\t60\tcg:Z:{cigar or str(n)+'M'}")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'a.paf'
            path.write_text(raw + '\n')
            rows = tel.parse_candidate_paf(path, c, f"C__{c['terminal']}__q2", len(q2), 0, len(q2))
        tel.validate_candidate_alignment(c, rows, member, len(donor), len(q2), q2_sequence=q2, rules=self.rules)
        return c

    def test_full_five_mb_screen_does_not_consume_fifty_kb_extension(self):
        for side in ('5prime', '3prime'):
            left = side == '5prime'
            overlap = dna(4000, 73) + 'A' * 4992000 + dna(4000, 74)
            spacer = 'C' * (50000 - len(self.tip))
            extension = self.tip + spacer if left else spacer + self.tip
            fixture = self.fixture(side, overlap, extension)
            c = self.validate(fixture)
            self.assertEqual(len(c['extract_sequence']), 550000)
            self.assertEqual(c['outcome'], 'candidate', c['reason'])
            self.assertEqual(c['extension_length'], 50000)
            self.assertEqual(c['used_sequence_sha256'], tel.sha256_bytes(extension.encode()))

    def test_symmetric_q2_preservation_with_indel_and_live_authorization(self):
        q2 = dna(15000, 93)
        donor_overlap = q2[:6000] + 'C' + q2[6000:]
        sources = {('ds', 'q2'): q2}
        paths = {'C': [_src('ds', 'q2', len(q2))]}
        candidates = []
        for side in ('5prime', '3prime'):
            fixture = self.fixture(side, q2, self.tip, donor_overlap=donor_overlap)
            sources['ds', side] = fixture[3]
            c = self.validate(fixture, cigar='6000M1I9000M')
            self.assertEqual(c['outcome'], 'candidate', c['reason'])
            candidates.append(c)
        guard = frame(paths, sources, ['5prime', '3prime'])
        tel.arbitrate_terminal_candidates(['C'], candidates, source_guard=guard)
        self.assertEqual([c['outcome'] for c in candidates], ['accepted'] * 2)
        self.assertEqual(guard.targets['C'], [(0, 0), (15000, 15000)])
        out, records, _ = tel.apply_telomere_candidates(['C'], paths, {'C': q2}, candidates, {}, sources)
        self.assertEqual(records['C'], self.tip + q2 + self.tip)
        self.assertEqual(out['C'][1]['contig_name'], 'q2')
        self.assertTrue(all(tel.terminal_signal(records['C'], side, self.rules)['present']
                            for side in ('5prime', '3prime')))

    def test_internal_hit_wrong_diagonal_repeat_and_overlap_only_signal(self):
        q2 = dna(15000, 9)
        f = self.fixture('3prime', q2, 'C'*(15000-len(self.tip)) + self.tip, tail=14000)
        self.assertEqual(self.validate(f)['reason'], 'terminal_overlap_too_internal')
        f = self.fixture('5prime', q2, self.tip)
        f[0]['screen_record_start'] += 500
        self.assertEqual(self.validate(f)['reason'], 'terminal_screen_locus_disagrees')
        f = self.fixture('5prime', 'ACGT'*3750, self.tip)
        self.assertEqual(self.validate(f)['reason'], 'terminal_anchor_not_discriminating')
        f = self.fixture('3prime', q2 + self.tip, 'G'*400)
        self.assertEqual(self.validate(f)['reason'], 'telomere_repeat_not_in_contribution')

    def test_subtelomere_first_and_outer_tip_not_interstitial(self):
        self.assertFalse(tel.tandem_matches(self.tip, self.rules, 'donor_min_repeat', True))
        self.assertTrue(tel.candidate_terminal_signal(self.tip, '5prime', self.rules)['present'])
        interstitial = 'C'*5001 + 'TTTAGGG'*100 + 'C'*60000
        self.assertFalse(tel.candidate_terminal_signal(interstitial, '5prime', self.rules)['present'])
        c = dict(candidate_id='a', source_dataset='ds', source_contig='d', extract_source_start=1,
                 minimap_identity=1., minimap_mapq=60, minimap_overlap=15000, telomere_bp=210)
        for edit in [dict(minimap_identity=.999), dict(minimap_overlap=14000), dict(q2_displaced_bp=1)]:
            rival = dict(c, **edit, telomere_bp=5000)
            self.assertLess(tel.candidate_rank_key(c), tel.candidate_rank_key(rival))
