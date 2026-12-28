"""Small synthetic repeat arrays only. No aligner or native gap tool required."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lgz_core import highcopy_fallback as hc, reference_locality as loc, stage_alignment as aln
from lgz_core.common import reverse_complement, sha256_ascii, sha256_file, write_fasta
from lgz_core.stage_io import atomic_write_json
from workspace_layout import initialize_workspace


def projection(n, c):
    return dict(a=0, b=n, c=c, ops=[(n, 'M')], t='C', strand='+', mq=60, window=False, secondary=False)


def hit(pos, left, **kw):
    return dict(dict(target='t', strand='+', trim=0, tstart=pos-1000 if left else pos,
                     tend=pos if left else pos+1000, block_length=1000, identity=.99, copies=33,
                     qlen=1000, qstart=0, qend=1000, rival=True), **kw)


class HighCopy(unittest.TestCase):
    def setUp(self):
        self.left, self.right = 'ACGT'*300, 'CATT'*300
        self.seq = self.left + 'N'*100 + self.right
        self.donors = {'t': 'C'*1500 + 'A'*2000 + 'G'*1500}
        self.members = {'t': dict(dataset_name='D', contig_name='d', orientation='+', source_start=1, source_end=5000)}
        self.hits = ([hit(1500, True)], [hit(3500, False)])
        self.refs = {'l': [projection(1200, 0)], 'r': [projection(1200, 3200)]}
        self.arm = dict(dataset='D', contig='d', length=5000, cls='localized', junctions=[], loci=[])
        self.locality = loc.ReferenceLocality(dict(schema=loc.SCHEMA, kernel=loc.KERNEL, axes=['C'], contigs=[self.arm]))
        self.policy = SimpleNamespace(axes={'C'}, profiles={('D','d'): {'targets': [{'target': 'C'}]}},
                                      locus=SimpleNamespace(alignments=lambda ds, q: self.refs.get(q, [])),
                                      locality=lambda: self.locality)
        def flank(q):
            return dict(segment_kind='source', dataset_name='W', contig_name=q, length=1200,
                        source_start=1, source_end=1200, orientation='+', evidence_ids=[])
        self.path = [flank('l'), dict(segment_kind='gap', length=100, origin_object_ids=['g'], evidence_ids=[]), flank('r')]

    def collect(self, *, dense=True, limit=10000):
        attempts = {'g': [(self.left[-600:], self.right[:600], dense, 10000, self.hits)]}
        return hc.collect_highcopy_fallbacks(attempts, {'C': self.path}, {'C': self.seq}, self.members,
                                             self.donors, self.policy, limit, '0'*64)

    def resolve(self, seq, doc=None, mode='post_refinement'):
        return hc.resolve_highcopy_fallbacks({'C': seq}, doc or self.collect(), {('D','d'): self.donors['t']}, mode=mode)

    def test_real_dense_rejections_do_not_change_strict_candidates_or_evidence(self):
        flanks, gaps, queries = aln.build_flanks('q1', ['C'], {'C': self.seq})
        donors = {str(i): self.left+'A'*2000+self.right for i in range(16)}
        members = {t: dict(self.members['t'], contig_name=t, source_end=4400) for t in donors}
        lines = [f'{name}\t1200\t0\t1200\t+\t{t}\t4400\t{a}\t{a+1200}\t1200\t1200\t60\tcg:Z:1200M'
                 for t in donors for (name, _), a in zip(flanks, (0, 3200))]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'fixture.paf'
            path.write_text('\n'.join(lines)+'\n')
            axes = {}
            def build(sink):
                rows = aln.iter_paf(path, queries, {t: 4400 for t in donors})
                strict, rejects = aln.build_candidates('step2', rows, gaps, members, donors,
                    refill_queries=dict(flanks), working_records={'C': self.seq}, highcopy_axes=sink)
                return strict, list(rejects)
            before = build(None)
            self.assertEqual(before, build(axes))
            self.assertFalse(before[0])
            self.assertEqual(sum(r['reason'] == 'refill_ambiguous_rival_locus' for r in before[1]), 16)
            self.hits = axes[gaps[0]['object_id']]
            self.donors, self.members = donors, members
            self.policy.profiles = {('D', '5'): {'targets': ['C']}}
            self.assertEqual(self.collect()['candidates'][0]['source_contig'], '5')
            self.assertIn('N'*100, self.seq)

    def test_gates_and_surviving_origin(self):
        cands = self.collect()['candidates']
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]['rival_tier'], 'high_copy_dense_array')
        self.assertIsNone(aln.highcopy_refill_axes([], [], {}))
        # Medium-copy rival gaps unresolved by strict LGZ also emit provisional fallback,
        # while non-rival hits on non-dense loci are excluded.
        self.hits[0][0]['copies'] = 1
        self.hits[1][0]['copies'] = 50
        self.hits[0][0]['rival'] = False
        self.hits[1][0]['rival'] = False
        self.assertFalse(self.collect(dense=False)['candidates'])
        self.hits[1][0]['rival'] = True
        med = self.collect(dense=False)['candidates']
        self.assertEqual(len(med), 1)
        self.assertEqual(med[0]['rival_tier'], 'medium_copy_rival')
        self.hits[1][0]['copies'] = 1002
        hi = self.collect(dense=False)['candidates']
        self.assertEqual(len(hi), 1)
        self.assertEqual(hi[0]['rival_tier'], 'high_copy_rival')
        self.path[1].pop('origin_object_ids')
        self.assertFalse(self.collect()['candidates'])

    def test_near_cut_projection_and_wider_copy_tolerance(self):
        # Boundary 50 bp outside the reference alignment (<=200 bp) projects cleanly,
        # whereas 250 bp outside does not.
        p50 = dict(projection(1150, 3250), a=50, b=1200)
        self.refs['r'] = [p50]
        self.assertEqual(len(self.collect()['candidates']), 1)
        p250 = dict(projection(950, 3450), a=250, b=1200)
        self.refs['r'] = [p250]
        self.assertFalse(self.collect()['candidates'])
        # Tandem copy number differing by ~40% from ref_delta (<=50%) is still captured
        # as the closest provisional bridge.
        self.donors['t'] = 'C'*1500 + 'A'*15000 + 'G'*1500
        self.members['t']['source_end'] = len(self.donors['t'])
        self.arm['length'] = len(self.donors['t'])
        self.refs['r'] = [projection(1200, 26200)]  # ref_delta = 25000 -> 50% tol = 12500
        self.hits[1][0]['tstart'] = 16500  # fill = 15000 (err = 10000 < 12500)
        self.hits[1][0]['tend'] = 17500
        self.assertEqual(len(self.collect(limit=50000)['candidates']), 1)

    def test_target_ownership_foreign_core_and_junction(self):
        for targets in ([], ['X'], [{'target':'X'}]):
            self.policy.profiles['D','d']['targets'] = targets
            self.assertFalse(self.collect()['candidates'])
        self.policy.profiles['D','d']['targets'] = ['C']
        self.assertTrue(self.collect()['candidates'])
        self.arm['junctions'] = [[2100, 2100]]
        self.assertFalse(self.collect()['candidates'])
        self.arm['junctions'] = []
        self.arm['loci'] = [dict(kind='exclusive', chrs=['X'], cores=[[1900,2000]])]
        self.assertFalse(self.collect()['candidates'])

    def test_projection_required_on_both_sides_and_no_contradiction(self):
        for hits in ([], [projection(1200, 1200)], [projection(1200, 900)], [projection(1200, 10000)],
                     [projection(1200, 3200), projection(1200, 3300)]):
            self.refs['r'] = hits
            self.assertFalse(self.collect()['candidates'])
        self.refs['r'] = [projection(1200, 3200)]
        self.refs['d'] = [projection(5000, 90000)]
        self.assertFalse(self.collect()['candidates'])

    def test_bounded_clean_span_and_next_legal_coordinate(self):
        self.assertFalse(self.collect(limit=1999)['candidates'])
        for base in ('N', 'R'):
            self.donors['t'] = 'C'*3400+base+'C'*1599
            self.assertFalse(self.collect()['candidates'])
        self.hits[1].extend([hit(p, False) for p in (3200,3300,3450,3490,3600)])
        row, = self.collect()['candidates']
        self.assertEqual((row['source_end'], row['span_err']), (3300,200))
        self.hits[0][0]['trim'] = 101
        self.assertFalse(self.collect()['candidates'])
        self.hits = ([hit(1500, True)], [hit(1400, False), hit(1500, False)])
        self.assertFalse(self.collect()['candidates'])

    def test_reverse_donor_and_small_trim_use_retained_reference_edges(self):
        self.hits = ([hit(3500, False, strand='-', trim=5)], [hit(1500, True, strand='-', trim=7)])
        doc = self.collect()
        row, = doc['candidates']
        self.assertEqual((row['orientation'], row['ref_delta'], row['span_err']), ('-', 2012, 12))
        self.assertEqual(row['left_anchor_sha256'], sha256_ascii(self.left[-505:-5]))
        self.assertEqual(self.resolve(self.seq, doc, 'lgz_only')[0]['C'],
                         self.left[:-5] + reverse_complement('A'*2000) + self.right[7:])
        self.assertEqual(self.resolve(self.seq[:1199]+'A'+self.seq[1200:], doc)[1][0]['outcome'], hc.CHANGED)

    def test_rank_deterministic_even_with_duplicate_right_cuts(self):
        self.hits[1].extend([hit(3501, False, identity=1), hit(3500, False, identity=.995),
                             hit(3500, False, identity=.995, block_length=1100)])
        first = self.collect()
        self.hits[1].reverse()
        self.assertEqual(first, self.collect())
        self.assertEqual(first['candidates'][0]['aligned_length'], 2100)

    def test_refinement_priority_shifted_changed_duplicate_and_tamper(self):
        doc = self.collect()
        closed = self.left+'GG'+self.right
        for seq, reason in ((closed, hc.SUPERSEDED), (self.seq[:1199]+'A'+self.seq[1200:], hc.CHANGED),
                            (self.seq+self.seq, hc.CHANGED)):
            out, log = self.resolve(seq, doc)
            self.assertEqual((out['C'], log[0]['outcome']), (seq, reason))
        result, ledger = self.resolve('G'*47+self.left+'N'+self.right, doc)
        self.assertEqual(result['C'], 'G'*47+self.left+'A'*2000+self.right)
        self.assertEqual(ledger[0]['outcome'], hc.ACCEPTED)
        self.donors['t'] = 'G'*5000
        with self.assertRaisesRegex(ValueError, 'integrity'):
            self.resolve(self.seq, doc)
        with self.assertRaises(ValueError):
            self.resolve(self.seq, doc, 'unknown')

    def test_linear_projection_budget_for_60000_pairs(self):
        self.hits = ([hit(1400+i, True, copies=240) for i in range(240)],
                     [hit(3400+i, False, copies=250) for i in range(250)])
        self.refs['d'] = [projection(5000, 0)]
        with patch.object(hc, 'project_edge', wraps=hc.project_edge) as project:
            row, = self.collect(dense=False)['candidates']
            self.assertLessEqual(project.call_count, 492)
            self.assertEqual((row['span_err'], row['source_start']), (0, 1401))

    def test_producer_seals_sidecar_and_strict_validator_replays(self):
        # The producer fixture injects rows via Python stubs; no native aligner.
        from server.tests.test_step2_structural_events import generated_dovetail_package
        from lgz_core.contract.validator import validate_contract
        from workspace_layout import WorkspaceLayout
        with tempfile.TemporaryDirectory() as tmp:
            root = generated_dovetail_package(tmp, pair_evidence=False)
            doc, _, q3 = hc.load_sidecar(WorkspaceLayout.detect(root))
            self.assertEqual(doc['candidates'], [])
            self.assertEqual(doc['q2_sha256'], q3)
            self.assertEqual(q3, sha256_file(root/'grt/q/q1.fa'))
            self.assertEqual(validate_contract(root)['q4_sha256'], q3)

    def test_post_refinement_lift_does_not_follow_a_different_repeat(self):
        original = dict(gap_id='x', chromosome='C', start=1200, end=1300)
        lift = dict(kind='retained', baseline_start=0, baseline_end=len(self.seq), output_start=30)
        final = dict(original_gaps=[original], chromosomes=[dict(chr='C', coordinate_lift=[lift])], edits=[])
        base = {('q3','C'): self.seq}
        bound = hc._lift_candidates(self.collect(), base, final)
        seq = 'T'*30 + self.seq + self.seq
        records, log = self.resolve(seq, bound)
        self.assertEqual(log[0]['start0'], 1230)
        self.assertTrue(records['C'].endswith(self.seq))
        final['edits'] = [dict(gap_ids=['x'])]
        bound = hc._lift_candidates(self.collect(), base, final)
        closed_and_other = self.left + 'GG' + self.right + self.seq
        records, log = self.resolve(closed_and_other, bound)
        self.assertEqual((records['C'], log[0]['outcome']), (closed_and_other, hc.SUPERSEDED))

    def test_sealed_derivative_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            layout = initialize_workspace(Path(tmp)/'workspace')
            q3 = layout.path('grt/q/q3.fa')
            write_fasta(q3, [('C', self.seq)])
            sidecar = layout.path('grt/evidence/step2/'+hc.SIDECAR)
            doc = self.collect()
            atomic_write_json(sidecar, doc)
            atomic_write_json(layout.path('grt/checkpoints/step2.json'), dict(status='success', output_hashes={
                layout.relative('grt/evidence/step2/'+hc.SIDECAR): sha256_file(sidecar), 'grt/q/q2.fa': '0'*64}))
            atomic_write_json(layout.path('grt/checkpoints/step3.json'), dict(status='success',
                fingerprint_payload={'q2_sha256':'0'*64}, output_hashes={'grt/q/q3.fa':sha256_file(q3)}))
            self.assertEqual(hc.fallback_summary(layout, None)['available'], 1)
            with patch('lgz_core.stage_io.source_catalog', return_value={('D','d'): self.donors['t']}):
                batch = dict(batch_id='a'*32, tools={})
                batch['highcopy_fallback'] = hc.publish_fallbacks(layout, batch, {})
                version = batch['highcopy_fallback']['versions']['lgz']
                self.assertEqual(sha256_file(layout.path(version['fasta'])), version['sha256'])
                # Re-running the same batch_id must cleanly replace the previous directory.
                batch['highcopy_fallback'] = hc.publish_fallbacks(layout, batch, {})
                self.assertEqual(batch['highcopy_fallback']['versions']['lgz']['sha256'], version['sha256'])
                self.assertIn('N', q3.read_text())
                self.assertEqual(hc.fallback_summary(layout, batch)[hc.ACCEPTED], 1)
                refined = layout.path('05_final/refined.fa')
                write_fasta(refined, [('C', self.left+'TT'+self.right)])
                batch = dict(batch_id='b'*32, tools={'degap': {}})
                final = refined.with_name('final_path.json')
                atomic_write_json(final, dict(original_gaps=[dict(gap_id='x', chromosome='C', start=1200, end=1300)],
                                              chromosomes=[dict(chr='C')], edits=[dict(gap_ids=['x'])]))
                proof = dict(baseline={'assembly_sha256': sha256_file(q3)}, artifacts={
                    'assembly.fa': sha256_file(refined), 'final_path.json': sha256_file(final)})
                batch['highcopy_fallback'] = hc.publish_fallbacks(layout, batch, {'degap': (refined, proof)})
                self.assertEqual(hc.fallback_summary(layout, batch)[hc.SUPERSEDED], 1)
                self.assertNotIn('fasta', batch['highcopy_fallback']['versions']['degap'])
            sidecar.write_text(json.dumps(doc)+' ')
            self.assertEqual(hc.fallback_summary(layout, batch)['available'], 0)
            with self.assertRaisesRegex(ValueError, 'unsealed'):
                hc.load_sidecar(layout)
