"""Synthetic Step 3 fallback trials and same-workspace publication checks."""
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from lgz_core import telomere_fallback as fb
from lgz_core.common import read_fasta, reverse_complement, sha256_ascii, sha256_file, write_fasta
from lgz_core.stage_io import atomic_write_json
from server.tests import test_w1b_step2_step3_policy_safety as safety
from server.tests.test_q0_admission import EvidenceFixture, dna
from server.tools import lgz_step3 as tel
from workspace_layout import WorkspaceLayout, initialize_workspace

RULES = safety.TerminalTests.rules
TRACT = 'TTTAGGG' * 60


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.policy = Mock()
        self.policy.check.return_value = None
        self.guard = SimpleNamespace(try_accept=Mock(return_value=None), edits={}, targets={}, removals={},
                                     additions={}, contexts={})
        self.sources = {}

    def collect(self, cuts=(1811, 1815), *, datasets=('A', 'B'), tail=None, change=None, q3=None, gain=42000):
        left = tail is None
        end = '5prime' if left else '3prime'
        self.seq = dna(22000, 12) if left else dna(22000, 13) + TRACT + 'G' * tail
        self.used = TRACT + 'C'*5500 if left else 'C'*(tail+gain-len(TRACT)) + TRACT
        internal = tel.internal_telomere_tail(self.seq, end, RULES, end)
        status = dict(chr='C', terminal=end, internal_telomere=internal)
        proposals = []
        for i, (n, ds) in enumerate(zip(cuts, datasets)):
            b = len(self.seq)-n
            overlap = self.seq[n:n+15000] if left else self.seq[b-15000:b]
            c, member, _, donor = safety.TerminalTests().fixture(end, overlap, self.used, tail=n)
            c.update(source_dataset=ds, mummer_target_start=n+1 if left else b-14999,
                     mummer_target_end=n+15000 if left else b)
            self.sources[ds, end] = donor
            a, t = (len(self.used), n) if left else (0, b-15000)
            raw = (f'{c["candidate_id"]}\t{len(donor)}\t{a}\t{a+15000}\t+\tT\t{len(self.seq)}\t{t}'
                   f'\t{t+15000}\t15000\t15000\t60\tcg:Z:15000M')
            hit = dict(raw_line=raw, query_start0=a, query_end0=a+15000, target_start=t+1,
                       target_end=t+15000, strand='+', mapq=60, identity=0.99+i/1000, overlap=15000, line_number=1)
            if change:
                change(c, hit)
            tel.validate_candidate_alignment(c, [hit], member, len(donor), len(self.seq),
                                             q2_sequence=self.seq, rules=RULES)
            self.assertEqual(c['outcome'], 'rejected')
            before = dict(c)
            proposals.extend(tel._fallback_trials(c, [hit], member, len(donor), self.seq, RULES,
                                                  status, self.policy, ()))
            self.assertEqual(c, before)
        return fb.collect_telomere_fallbacks({end: status}, {end: proposals}, {'C': self.seq},
                                             {'C': q3 or self.seq}, RULES, '0'*64, self.guard)

    def test_consensus_distinct_datasets_cut_cluster_and_rank(self):
        row, = self.collect()['candidates']
        self.assertEqual((row['fallback_tier'], row['supporting_datasets']), (fb.CONSENSUS, ['A', 'B']))
        self.assertEqual((row['source_dataset'], row['q3_cut_after']), ('B', 1815))
        self.assertEqual(row['inner_anchor'], self.seq[1815:2315])
        self.assertEqual(row['displaced_sha256'], sha256_ascii(self.seq[:1815]))
        self.assertEqual(self.collect(datasets=('A', 'A'))['candidates'], [])
        self.assertEqual(self.collect(cuts=(1811, 1832))['candidates'], [])
        self.assertEqual(self.collect(cuts=(1811, 1831, 1851), datasets='ABC')['candidates'][0]
                         ['supporting_datasets'], ['B', 'C'])
        self.assertEqual(self.collect(q3=TRACT+self.seq)['candidates'], [])

    def test_internal_boundary_net_extension_and_shifted_opposite_end(self):
        for tail in (6011, 9988, 13000):
            with self.subTest(tail=tail):
                doc = self.collect((tail,), tail=tail)
                row, = doc['candidates']
                self.assertEqual(row['fallback_tier'], fb.INTERNAL)
                self.assertEqual(row['q3_cut_after'], len(self.seq)-tail)
                records, ledger = fb.resolve_telomere_fallbacks({'C': TRACT+self.seq}, doc, self.sources,
                                                               mode='post_telomere_refinement')
                self.assertEqual(ledger[0]['outcome'], fb.ACCEPTED)
                self.assertEqual(records['C'], TRACT+self.seq[:-tail]+self.used)
                self.assertEqual(len(records['C'])-len(TRACT)-len(self.seq), 42000)
                self.assertFalse(self.collect((tail-101,), tail=tail)['candidates'])

    def test_hard_vetoes_even_when_strict_displacement_failed_early(self):
        for reason in ('donor_in_foreign_arm', 'donor_crosses_suspected_junction',
                       'ambiguous_assignment_single_terminal_anchor'):
            self.policy.check.return_value = reason
            self.assertFalse(self.collect((9988,), tail=9988)['candidates'])
            self.assertFalse(self.collect()['candidates'])
        self.policy.check.return_value = None
        with patch.object(tel, '_discriminating_anchor', return_value=False) as gate:
            self.assertFalse(self.collect((9988,), tail=9988)['candidates'])
            gate.assert_called_once()
        for change in (lambda c, h: h.update(duplicate_line=2),
                       lambda c, h: c.update(mummer_target_end=c['mummer_target_end']-101),
                       lambda c, h: c.update(extract_sequence=c['extract_sequence'][:-len(TRACT)]+'A'*len(TRACT))):
            self.assertFalse(self.collect((9988,), tail=9988, change=change)['candidates'])
        self.assertFalse(self.collect((9988,), tail=9988, gain=0)['candidates'])
        self.guard.try_accept.side_effect = lambda t: (
            'donor_interval_still_present_in_live_path' if t['source_dataset'] == 'A' else None)
        self.assertFalse(self.collect()['candidates'])

    def test_terminal_and_source_bindings(self):
        doc = self.collect()
        def resolve(seq, **kw):
            return fb.resolve_telomere_fallbacks({'C': seq}, doc, self.sources,
                                                  mode='post_telomere_refinement', **kw)
        for i in (0, 1815):
            changed = self.seq[:i]+'N'+self.seq[i+1:]
            records, ledger = resolve(changed)
            self.assertEqual((ledger[0]['outcome'], records['C']), (fb.CHANGED, changed))
        self.assertEqual(resolve(self.seq, additions={'C.L'})[1][0]['outcome'], fb.SUPERSEDED)
        self.assertEqual(resolve(TRACT+self.seq)[1][0]['outcome'], fb.SUPERSEDED)
        row, = doc['candidates']
        row.update(orientation='-', source_start=1, source_end=len(self.used))
        self.sources['B', '5prime'] = reverse_complement(self.used)
        self.assertEqual(resolve(self.seq)[0]['C'], self.used+self.seq[1815:])
        self.sources['B', '5prime'] = 'A'*len(self.used)
        with self.assertRaisesRegex(ValueError, 'donor integrity'):
            resolve(self.seq)

    def test_same_workspace_lgz_then_committed_refinement(self):
        import post_lgz_telomere_refinement as post
        from telomere_admission import admit
        from telomere_batch import materialize
        from telomere_fixture import SUPPORT
        from telomere_path import Genome
        with tempfile.TemporaryDirectory() as tmp, patch('lgz_core.stage_io.source_catalog', return_value=self.sources):
            layout = initialize_workspace(Path(tmp)/'ws', job_outputs=True, project_delivery=True)
            doc = self.collect()
            q3 = layout.path('grt/q/q3.fa')
            write_fasta(q3, [('C', self.seq)])
            strict = q3.read_bytes()
            doc['q3_sha256'] = sha256_file(q3)
            logical = 'grt/evidence/step3/'+fb.SIDECAR
            sidecar = layout.path(logical)
            atomic_write_json(sidecar, doc)
            cp = layout.path('grt/checkpoints/step3.json')
            atomic_write_json(cp, dict(status='success', output_hashes={
                layout.relative(logical): sha256_file(sidecar), 'grt/q/q3.fa': doc['q3_sha256']}))
            result = post.publish_current_fallbacks(layout, dict(run_id='baseline', selected=[]))
            provisional = layout.path(result['versions']['lgz']['fasta'])
            self.assertEqual(provisional.name, 'lgz.provisional.fa')
            self.assertEqual(read_fasta(provisional), [('C', self.used+self.seq[1815:])])
            self.assertEqual(fb.telomere_fallback_summary(layout, None)[fb.ACCEPTED], 1)
            self.assertFalse(tel.terminal_signal(read_fasta(q3)[0][1], '5prime', RULES)['present'])
            # The standalone launcher must pin LGZ, not a derivative or auto-ranked gap variant.
            with patch.object(post, 'telemetry', None), patch.object(post, 'save', return_value=None) as save:
                self.assertEqual(post.main(['--server-dir', str(layout.root), '--tel-tools', 'degap']), 0)
                self.assertEqual(save.call_args.args[1]['--baseline'], [['lgz']])
            native = Path(tmp)/'proposal.fa'
            parent = dict(parent_id='lgz', lgz_sha256=doc['q3_sha256'], assembly_sha256=doc['q3_sha256'])
            request = dict(run_id='later', selected=['degap'])
            for recovered in (False, True):
                batch = ('a' if recovered else 'b')*32
                refined = (TRACT+'ACGT' if recovered else '') + self.seq
                tool = 'degap' if recovered else 'teloclip'
                key = 'tel-lgz-' + tool
                request.update(selected=[tool])
                path = layout.path(f'05_final/details/telomere/{key}/assembly.fa')
                path.parent.parent.mkdir(parents=True, exist_ok=True)
                write_fasta(native, [('C', refined)])
                evidence = {'C.L': dict(net=len(TRACT)+4, **SUPPORT)} if recovered else {}
                with Genome(q3, tmp) as base, Genome(native, tmp) as proposal:
                    decisions, adds = admit(base, proposal, evidence, ['C.L'], RULES)
                    self.assertEqual(bool(adds), recovered)
                    materialize(path.parent, Path(tmp)/batch/'patch.fa', base, parent, key, adds,
                                decisions, RULES, [], {}, batch)
                final = path.with_name('final_path.json')
                pub = dict(parent=parent, transaction=batch, inventory=dict(files={
                    'assembly.fa': sha256_file(path), 'final_path.json': sha256_file(final)}))
                state = dict(batch=batch, parent=parent, tools={tool: dict(status='published')},
                             publications={key: pub, 'old': {}})
                proof = layout.path(f'{post.HOME}/batch-publication/{batch}.json')
                atomic_write_json(proof, state)
                atomic_write_json(layout.path(post.HOME+'/current.json'), dict(batch=batch, sha256=sha256_file(proof)))
                atomic_write_json(layout.path(post.HOME+'/completions/later.json'),
                                  dict(batch=batch, request_sha256=post.fingerprint(request)))
                result = post.publish_current_fallbacks(layout, request)
                self.assertEqual(post.publish_current_fallbacks(layout, request), result)
                version = result['versions'][key]
                summary = fb.telomere_fallback_summary(layout, None)
                self.assertEqual((summary[fb.ACCEPTED], summary[fb.SUPERSEDED]), (1-int(recovered), int(recovered)))
                if recovered:
                    self.assertNotIn('fasta', version)
                else:
                    self.assertEqual(layout.path(version['fasta']).read_bytes(), provisional.read_bytes())
                self.assertEqual(read_fasta(path), [('C', refined)])
                self.assertEqual(q3.read_bytes(), strict)
            final.write_text('{}')
            with self.assertRaisesRegex(ValueError, 'refinement binding'):
                post.publish_current_fallbacks(layout, request)
            write_fasta(q3, [('C', self.seq+'A')])
            with self.assertRaisesRegex(ValueError, 'Q3 binding'):
                post.publish_current_fallbacks(layout, dict(run_id='baseline', selected=[]))
            q3.write_bytes(strict)
            sidecar.write_text('{}')
            with self.assertRaisesRegex(ValueError, 'unsealed'):
                fb.load_telomere_sidecar(layout)
            sidecar.unlink()
            with self.assertRaisesRegex(ValueError, 'missing'):
                fb.load_telomere_sidecar(layout)

    def test_nonempty_sealed_sidecar_passes_strict_publication_contract(self):
        # Tiny 32 kb Q2 fixture, no reads, no assembly or genome-scale alignment.
        from server.tests.test_q0_publication import complete_workspace, run_prepare
        from server.tools.lgz_core import step1_engine as s1, step2_engine as s2
        from server.tools.lgz_core.contract.validator import validate_contract
        from server.tools import lgz_evidence_package

        retained = dna(22000-len(TRACT), 201) + TRACT
        q2 = retained + 'C'*4994 + 'A'*4994
        used = dna(11000, 202) + TRACT
        fixture = EvidenceFixture({'chr1': len(q2)})
        fixture.reference_sequences = {'chr1': q2}
        bb = fixture.source('bb', q2, dataset='backbone')
        fixture.ref(bb, (0, len(q2)), (0, len(q2)))
        donor = fixture.source('donor', retained[-15000:] + used, dataset='tel_ds')
        fixture.ref(donor, (0, 15000), (7000, 22000))
        with tempfile.TemporaryDirectory() as tmp:
            root = complete_workspace(fixture, Path(tmp)/'ws')
            prepared = run_prepare(root)
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
            args = SimpleNamespace(server_dir=root, threads=1, repair_mode='aggressive',
                step1_mummer_scope='full', step2_mummer_scope='full', refill_max_length=200000,
                execution_profile='optimized', minimap2=shutil.which('minimap2'),
                nucmer='/bin/true', delta_filter='/bin/true', show_coords='/bin/true')
            with patch.object(s1, 'collect_mummer', return_value=([], {}, [])):
                s1.execute_step1(args)
            with patch.object(s2, 'collect_mummer', return_value=([], {}, [])):
                s2.execute_step2(args)
            tel.execute(args)
            layout = WorkspaceLayout.detect(root)
            doc, _, q3 = fb.load_telomere_sidecar(layout)
            self.assertEqual(len(doc['candidates']), 1)
            self.assertEqual(read_fasta(layout.path('grt/q/q3.fa')), [('chr1', q2)])
            self.assertEqual(fb.telomere_fallback_summary(layout, None)[fb.ACCEPTED], 1)
            lgz_evidence_package.execute(args)
            self.assertEqual(validate_contract(root, publication=True)['q4_sha256'], q3)
