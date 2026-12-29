"""Synthetic reference-end witnesses and intentionally unresolved refill controls."""
import unittest

from server.tests.test_lgz_fill_recovery import change, locus_fixture, paf
from server.tests.test_q0_admission import dna
from server.tests.test_source_intervals import segment
from server.tests import test_highcopy_fallback as bridges, test_w1b_step2_step3_policy_safety as safety
from server.tools import lgz_step3 as tel
from server.tools.lgz_core import reference_locality as loc, stage_alignment as aln, telomere_fallback as fb
from server.tools.lgz_core.common import reverse_complement
from server.tools.lgz_core.donor_assignment_policy import LocusAssignmentPolicy, snapshot
from server.tools.lgz_core.q0_sources import Interval, SourceKey
from server.tools.lgz_core.source_intervals import SourceAuthorization
from server.tools.lgz_core.structural_support import paf_fields

RULES = safety.TerminalTests.rules


class ReferenceEndTests(unittest.TestCase):
    def fixture(self, left=False, reverse=False):
        ref, tail = dna(51000), dna(9988, 31)
        # The annotated repeat stops one base before the actual foreign split.
        tract, extension = 'TTAGGGT'*567, 'TTAGGGT'*6000
        end = '5prime' if left else '3prime'
        self.seq = tail+tract+ref if left else ref+tract+tail
        self.expected = extension+tract+ref if left else ref+tract+extension
        orient = '-' if reverse else '+'
        self.sources, self.hits = {}, {}
        assignments = []
        for ds, name, seq in [('A', 'q', self.seq), ('B', 'd', self.expected)]:
            n = len(seq)
            self.sources[ds, name] = reverse_complement(seq) if reverse else seq
            assignments.append(dict(dataset_name=ds, seq_name=name, seq_length_bp=n, assigned_chr_name='C',
                                    orientation_source='ref_alignment', source_orientation=orient, support_bp=len(ref)))
            a = n-len(ref) if left != reverse else 0
            self.hits[name] = [paf_fields(paf(name, n, a, a+len(ref), 'C', len(ref), 0, len(ref),
                                               len(ref), '51000M', orient))]
        n = len(self.seq)
        a = 0 if left != reverse else n-len(tail)
        self.hits['q'].append(paf_fields(paf('q', n, a, a+len(tail), 'X', len(tail), 0, len(tail),
                                               len(tail), '9988M', orient)))
        lengths = {key: len(seq) for key, seq in self.sources.items()}
        self.profile = dict(dataset='B', contig='d', length=len(self.expected), cls='unique_single_arm',
                            junctions=[], loci=[dict(kind='exclusive', chrs=['C'], roles=['primary'],
                                                   cores=[[self.hits['d'][0]['a'], self.hits['d'][0]['b']]])])
        locality = loc.ReferenceLocality(dict(schema=loc.SCHEMA, kernel=loc.KERNEL, axes=['C','X'], contigs=[self.profile]))
        policy = LocusAssignmentPolicy(snapshot(assignments, lengths, locality.axes), lambda: locality)
        policy.locus = locus_fixture(self.sources, ref, self.hits)
        policy.locus.reference['X'] = tail
        policy.locus.receipt_v2 = True
        donor, domain = SourceKey('B','d'), Interval(0,len(self.expected))
        auth = SourceAuthorization({SourceKey(*key): v for key, v in lengths.items()},
                                   {('Dtel','m'): (donor,domain)}, {donor: [domain]}, fingerprint='fixture')
        auth.assignment_policy = policy
        self.path = dict(segment(SourceKey('A','q'), 0, n, orient), evidence_ids=['ev-q0-selection-test'])
        self.guard = auth.frame({'C': [self.path]}, 'Dtel', 'q2')
        self.status = dict(chr='C', terminal=end, internal_telomere=tel.internal_telomere_tail(self.seq,end,RULES,'tip'))

    def collect(self):
        return fb.collect_telomere_fallbacks({'tip': self.status}, {}, {'C': self.seq}, {'C': self.seq},
                                             RULES, '0'*64, self.guard)

    def test_reference_end_is_provisional_and_rebinds_the_entire_proof(self):
        for left in (False, True):
            for reverse in (False, True):
                with self.subTest(left=left, reverse=reverse):
                    self.fixture(left, reverse)
                    if not left:
                        self.assertEqual(self.status['internal_telomere']['tail_bp'], 9989)
                    doc = self.collect()
                    row, = doc['candidates']
                    self.assertEqual((row['fallback_tier'], row['displaced_bp']), (fb.FOREIGN_TAIL, 9988))
                    self.assertEqual(row['reference_proof']['foreign_chr'], 'X')
                    result, ledger = fb.resolve_telomere_fallbacks({'C': self.seq}, doc, self.sources, mode='lgz_only')
                    self.assertEqual((result['C'], ledger[0]['outcome']), (self.expected, fb.ACCEPTED))
                    altered = change(self.seq, 18000 if left else len(self.seq)-18000)
                    for seq, additions, outcome in [(altered, (), fb.CHANGED),
                            (self.seq, ['C.L' if left else 'C.R'], fb.SUPERSEDED)]:
                        result, ledger = fb.resolve_telomere_fallbacks({'C': seq}, doc, self.sources,
                                                                       mode='post_telomere_refinement', additions=additions)
                        self.assertEqual((result['C'], ledger[0]['outcome']), (seq, outcome))

    def test_v1_sidecar_is_still_readable(self):
        doc = dict(schema='lgz_telomere_fallback_v1', rules=RULES, candidates=[])
        self.assertEqual(fb.resolve_telomere_fallbacks({}, doc, {}, mode='lgz_only'), ({}, []))

    def test_repeat_only_shoulders_are_not_independent_witnesses(self):
        repeat = 'ACGT' * (fb.END_CONTEXT//4)
        self.assertIsNone(fb._shared_shoulder(repeat, repeat))

    def test_no_foreign_or_ambiguous_tail_no_replacement(self):
        for change_case in (lambda: self.hits['q'].pop(), lambda: self.hits['q'][-1].update(mq=0),
                            lambda: self.hits['d'][0].update(window=True),
                            lambda: self.hits['d'][0].update(ops=[]),
                            lambda: self.hits['q'].append(dict(self.hits['q'][-1])),
                            lambda: self.status['internal_telomere'].update(tail_bp=9995),
                            lambda: self.path.update(evidence_ids=['ev-step1-patch']),
                            lambda: self.profile['junctions'].append([50000, 51000]),
                            lambda: self.profile['loci'][0].update(chrs=['X']),
                            lambda: self.sources.update({('B','d'): change(self.expected, 52000)}),
                            lambda: self.guard.additions[SourceKey('B','d')].append(Interval(61000,62000))):
            with self.subTest(line=change_case.__code__.co_firstlineno):
                self.fixture()
                change_case()
                self.assertEqual(self.collect()['candidates'], [])


class RefillControls(unittest.TestCase):
    def test_small_net_delta_does_not_override_a_weak_or_broken_seam(self):
        # Synthetic paired transcripts: distinguish full-hit identity from the cut window.
        for trim, paired, errors, reason in [(609, 1183, 81, 'refill_low_identity'),
                                             (1301, 7127, 314, 'refill_seam_mismatch')]:
            query = 'A'*10000
            donor = 'A'*90+'C'*errors+'A'*(paired-90-errors)
            raw = paf('q', len(query), trim, trim+paired, 'd', paired, 0, paired,
                      paired-errors, f'{paired}M', mq=0)
            row = dict(raw=raw, query='q', target='d', strand='+', qstart=trim, qend=trim+paired,
                       tstart=0, tend=paired, side='R')
            self.assertEqual(aln.refill_flank_rejection(row, query, donor), reason)

    def test_clipped_rivals_never_enter_the_unique_fallback_pool(self):
        hit = dict(target='d', strand='+', qlen=10000, block_length=7100, paired=6800,
                   trim=1301, identity=.956, mapq=0, qstart=1301, qend=8301, side='R',
                   tstart=20000, tend=27000)
        aln._competition([hit], [hit, dict(hit, tstart=19000, tend=26000)])
        self.assertTrue(hit['rival'])
        self.assertEqual(aln.highcopy_refill_axes([hit], [hit], {'refill_ambiguous_rival_locus': 1}), ([], []))

    def test_repeat_controls_require_positive_reference_concordant_spans(self):
        # Model rival counts on the axes, without expanding a Cartesian product.
        for copies, separation in [(21648, -194000), (24, 134000)]:
            fixture = bridges.HighCopy()
            fixture.setUp()
            fixture.donors['t'] = 'AT'*175000
            fixture.members['t']['source_end'] = fixture.arm['length'] = 350000
            fixture.hits = ([bridges.hit(200000, True, copies=copies, identity=.9516)],
                            [bridges.hit(200000+separation, False, copies=1)])
            self.assertFalse(fixture.collect(dense=False, limit=350000)['candidates'])
            fixture.hits[1][0] = bridges.hit(202000, False, copies=1)
            self.assertTrue(fixture.collect(dense=False, limit=350000)['candidates'])
