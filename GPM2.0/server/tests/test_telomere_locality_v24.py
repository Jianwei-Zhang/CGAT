"""Step 3 reference overhangs. All placements, screens and sequences are synthetic."""
import json
import tempfile
import unittest
from pathlib import Path

from server.tests import locality_fixture, test_w1b_step2_step3_policy_safety as step3_fixture
from server.tests.test_lgz_fill_recovery import locus_fixture, paf
from server.tests.test_q0_admission import dna
from server.tests.test_source_intervals import segment
from server.tools import lgz_step3 as tel
from server.tools.lgz_core import reference_locality as rl
from server.tools.lgz_core.common import sha256_file
from server.tools.lgz_core.contract.errors import ContractError
from server.tools.lgz_core.contract.validator import (
    _replay_anchor_proof, _replay_donor_decision, validate_repair_policy,
)
from server.tools.lgz_core.donor_assignment_policy import (
    AnchorProof, LocusAssignmentPolicy, audit_rows, snapshot,
)
from server.tools.lgz_core.q0_sources import SourceKey
from server.tools.lgz_core.stage_io import json_hash
from server.tools.lgz_core.structural_support import paf_fields


ROLE = 'terminal_addition'
TIP = 60_415
N = 506_164
CUT = N - TIP


def arm(lo, hi, *chrs, role='primary'):
    return dict(kind='exclusive' if len(chrs) == 1 else 'co_mapping', chrs=list(chrs),
                roles=[role], cores=[[lo, hi]])


def policy_for(*loci, cls='unique_single_arm', junctions=(), assigned='C'):
    profile = dict(dataset='ds', contig='d', length=N, cls=cls, junctions=junctions, loci=loci)
    loc = rl.ReferenceLocality(dict(schema=rl.SCHEMA, kernel=rl.KERNEL, axes=['C', 'X'], contigs=[profile]))
    rows = [dict(dataset_name='ds', seq_name='d', seq_length_bp=N, assigned_chr_name=assigned,
                 source_orientation='+', orientation_source='ref_alignment', support_bp=CUT)] if assigned else []
    return LocusAssignmentPolicy(snapshot(rows, {('ds', 'd'): N}, loc.axes), lambda: loc)


def candidate(**changes):
    row = dict(candidate_id='tip', chr='C', source_dataset='ds', source_contig='d', outcome='candidate',
               terminal='5prime', orientation='-', used_source_start=CUT+1, used_source_end=N,
               extract_source_start=CUT-15000+1, extract_source_end=N, q2_cut_after=0)
    return dict(row, **changes)


class TerminalOverhangTests(unittest.TestCase):
    def test_both_physical_tips_and_strands_with_partial_inner_overlap(self):
        for end in ('5prime', '3prime'):
            for ori in ('+', '-'):
                with self.subTest(end=end, orientation=ori):
                    row = candidate(terminal=end, orientation=ori)
                    if (end == '5prime') == (ori == '+'):
                        row.update(used_source_start=1, used_source_end=TIP,
                                   extract_source_start=1, extract_source_end=TIP+15000)
                        core = arm(TIP+2000, N, 'C')
                    else:
                        core = arm(0, CUT-2000, 'C')
                    policy = policy_for(core, assigned=None)
                    screen = {k: v for k, v in row.items() if not k.startswith('used_')}
                    self.assertIsNone(policy.check(screen, ROLE, preliminary=True))
                    self.assertEqual(screen['assignment_decision']['status'], 'rejected')
                    self.assertIsNone(policy.check(row, ROLE))
                    self.assertEqual(row['assignment_decision']['reason'], rl.TERMINAL_OVERHANG)
                    self.assertNotIn('assignment_anchor_proof', row)
                    audit, = json.loads(json.dumps(audit_rows([dict(row, outcome='accepted')])))
                    local, interval, deferred = policy.locality_decision(audit, ROLE, 'C')
                    self.assertFalse(deferred)
                    self.assertEqual(audit['assignment_decision']['locality'], dict(local.doc(), interval=list(interval)))
                    _replay_donor_decision(audit, policy.profiles['ds', 'd'], local, None, None, self.assertTrue)

    def test_target_label_alone_was_insufficient_for_the_60415_bp_overhang(self):
        row = candidate()
        self.assertEqual((row['used_source_start'], row['used_source_end']), (445750, 506164))
        policy = policy_for(arm(0, CUT, 'C'))
        local, _, _ = policy.locality_decision(row, ROLE, 'C', legacy_terminal=True)
        self.assertEqual((local.status, local.reason), ('fallback', 'unlocalized_interval'))
        self.assertIsNone(policy.check(row, ROLE))
        self.assertEqual(row['assignment_decision']['reason'], rl.TERMINAL_OVERHANG)
        # A remote foreign arm outside the relied hull does not invalidate the target core.
        split = policy_for(arm(0, 100000, 'X', role='minor'), arm(100000, CUT, 'C'),
                           cls='split_arm_inter_chr', junctions=[(100000, 100000)])
        self.assertIsNone(split.check(row, ROLE))

    def test_foreign_arm_and_junctions_veto_even_with_proof(self):
        proof = AnchorProof('C', 'terminal_unique_anchor_v2', ('x',))
        primary = arm(0, CUT, 'C')
        for start in (CUT+100, CUT-100):
            policy = policy_for(primary, arm(start, start+1, 'X'), cls='split_arm_inter_chr')
            self.assertEqual(policy.check(candidate(), ROLE, proof=proof), 'donor_in_foreign_arm')
        for gap in ((CUT, CUT), (CUT-100, CUT+100), (CUT-5000, CUT-5000)):
            policy = policy_for(primary, junctions=[gap])
            self.assertEqual(policy.check(candidate(), ROLE, proof=proof), 'donor_crosses_suspected_junction')
        # A screen may depend on a wider span than either the insert or the extraction.
        policy = policy_for(primary, junctions=[(100, 100)])
        self.assertEqual(policy.check(candidate(anchor_source_interval=(1, N)), ROLE),
                         'donor_crosses_suspected_junction')

    def test_floating_shared_minority_and_wrong_axis_never_promoted(self):
        proof = AnchorProof('C', 'terminal_unique_anchor_v1', ('x',))
        for cls in rl.NON_LOCALIZED:
            for target in (None, 'C'):
                policy = policy_for(cls=cls, assigned=target)
                self.assertEqual(policy.check(candidate(), ROLE, proof=proof), 'terminal_donor_not_localized')
        for policy in (policy_for(arm(0, CUT, 'C', 'X'), cls='co_mapping_homoeolog'),
                       policy_for(arm(CUT, N, 'X', 'Y'), cls='co_mapping_homoeolog'),
                       policy_for(arm(0, CUT, 'C', role='minor'), cls='split_arm_inter_chr'),
                       policy_for(arm(0, CUT-20000, 'X')),
                       policy_for(arm(0, CUT, 'C'), assigned='X')):
            self.assertIsNotNone(policy.check(candidate(), ROLE, proof=proof))

    def test_no_hull_only_or_wrong_side_support_and_internal_roles_unchanged(self):
        row = candidate(anchor_source_interval=(1, N))
        # The core touches but does not overlap extract minus used.
        policy = policy_for(arm(0, CUT-15000, 'C'))
        self.assertEqual(policy.check(row, ROLE), 'unlocalized_interval_without_proof')
        policy = policy_for(arm(0, CUT, 'C'))
        for changes in (dict(orientation='+'), dict(used_source_end=N-1),
                        dict(extract_source_start=CUT+1), dict(extract_source_end=CUT)):
            self.assertEqual(policy.check(candidate(**changes), ROLE), 'invalid_terminal_overhang')
        for role in ('guide', 'addition'):
            self.assertEqual(policy.check(candidate(), role), 'unlocalized_interval_without_proof')

    def test_independent_single_flank_still_proves_and_replays(self):
        policy = policy_for(arm(200000, N, 'C'))
        seq = dna(15000, 27)
        donor = 'A' * TIP + seq + 'G' * (CUT-len(seq))
        placements = {'d': [paf_fields(paf('d', N, TIP, TIP+15000, 'C', 15000, 0, 15000, 15000, '15000M'))],
                      'x': [paf_fields(paf('x', 15000, 0, 15000, 'C', 15000, 0, 15000, 15000, '15000M'))]}
        policy.locus = locus_fixture({('ds', 'd'): donor, ('ds', 'x'): seq}, seq, placements)
        policy.paths = {'C': [segment(SourceKey('ds', 'x'), 0, len(seq))]}
        row = candidate(orientation='+', extract_source_start=1, extract_source_end=TIP+15000,
                        used_source_start=1, used_source_end=TIP, target_start=1, target_end=15000,
                        terminal_alignment=paf('tip', TIP+15000, TIP, TIP+15000, 'C', 15000, 0, 15000, 15000, '15000M'))
        # Only the independent placements (not the locality core) cover this flank.
        self.assertIsNone(policy.check(row, ROLE), row.get('proof_failure'))
        self.assertEqual(row['assignment_decision']['reason'], 'unlocalized_interval_with_proof')
        bound = row['assignment_anchor_proof']
        proof = _replay_anchor_proof(policy.locus, dict(row), ROLE, policy.paths['C'], bound, self.assertTrue)
        local, _, _ = policy.locality_decision(row, ROLE, 'C')
        _replay_donor_decision(row, policy.profiles['ds', 'd'], local, proof, policy.locus, self.assertTrue)

    def test_repair_policy_replays_bound_overhang_and_detects_tampering(self):
        # Exercise the actual Step 3 screen/splice replay and policy validator,
        # including sealed stage hashes. No native mapping or external files.
        fixture = step3_fixture.TerminalTests()
        tip = fixture.tip + dna(TIP-len(fixture.tip), 72)
        f = fixture.fixture('5prime', dna(15000, 71), tip)
        c, member, q2, donor = f
        fixture.validate(f)
        self.assertEqual((c['outcome'], c['q2_cut_after']), ('candidate', 0))
        n, m = len(donor), len(q2)
        refs = {'C': q2}
        sources = {('ds', '5prime'): donor}
        lengths = {('ds', '5prime'): n}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ref_paf = locality_fixture.write_paf(root/'runs/ds_vs_ref/result.paf', [
                locality_fixture.paf('5prime', n, TIP, n, '+', 'C', 0, m, tl=m)])
            digest = sha256_file(ref_paf)
            inputs = [dict(path='runs/ds_vs_ref/result.paf', sha256=digest)]
            # Strict replay reads the declared reference and derives the actual missing-command scope.
            (root/'ref.fa').write_text(f'>C\n{q2}\n', encoding='ascii')
            scope = rl.receipt_scope(ref_paf.parent, root/'ref.fa', m, paf_sha256=digest)
            locality = rl.build_reference_locality({'ds': ref_paf}, lengths, {'C': m}, scopes={'ds': scope},
                                                   paf_digests={'ds': digest})
            policy = LocusAssignmentPolicy(snapshot([], lengths, refs), lambda: locality)
            self.assertIsNone(policy.check(c, ROLE))
            self.assertEqual(c['assignment_decision']['reason'], rl.TERMINAL_OVERHANG)
            cid = c['candidate_id']
            mum, mm = (tel.stable_id('ev-step3-'+kind, cid, 22) for kind in ('mummer', 'minimap'))
            c.update(outcome='accepted', event_id='event', mummer_evidence_id=mum, minimap_evidence_id=mm)
            audit, = audit_rows([c])
            edit = dict(operation='replace_terminal', terminal='5prime', q2_cut_after=0,
                        alignment_target_start=1, alignment_target_end=m, replacement_sequence_sha256=c['used_sequence_sha256'])
            event = dict(event_id='event', object_id='5prime', stage='step3', action='extend_telomere', status='accepted',
                         reason='extension', chr='C', edit=edit, evidence_ids=[mum, mm], q_before=dict(version='q2'),
                         q_after=dict(version='q3', start=1, end=TIP),
                         source=dict(dataset='ds', contig='5prime', start=1, end=TIP, orientation='+'))
            records = {'q2': refs, 'q3': {'C': donor}}
            tables = {'metadata/chr_assignments.tsv': [],
                      'metadata/grt_donor_members.tsv': [dict(member, donor_set_id='D', fasta_record_name='r')]}
            frozen = dict(sources=[dict(source=dict(dataset='ds', contig='5prime'), length=n)])
            params = dict(q2_cut_after=0, q2_displaced_bp=0, max_terminal_displacement=500,
                          splice_trials=[dict(outcome='accepted', minimap_line=1, q2_cut_after=0,
                                              used_source_start=1, used_source_end=TIP)])
            shared = dict(stage='step3', status='accepted', target_chr='C', q_version='q2', q_source_sha256='q2',
                          target_start=1, target_end=m, source_dataset='ds', source_contig='5prime',
                          source_start=1, orientation='+')
            evidence = {
                mum: dict(shared, evidence_id=mum, evidence_type='mummer_telomere_anchor', donor_set_id='D',
                          raw_artifact_relpath='grt/evidence/step3/hits', parameters_json=json.dumps(dict(mummer_line=1)),
                          source_end=n, query_sha256=tel.wrapped_fasta_sha256([('C__5prime', q2)])),
                mm: dict(shared, evidence_id=mm, evidence_type='minimap2_terminal_overlap_validation',
                         raw_artifact_relpath='grt/evidence/step3/paf', parameters_json=json.dumps(params), source_end=TIP,
                         query_sha256=tel.wrapped_fasta_sha256([(cid, donor)]),
                         target_sha256=tel.wrapped_fasta_sha256([('C__5prime__q2', q2)])),
            }
            (root/'metadata').mkdir()
            (root/'metadata/reference.tsv').write_text('fasta_relpath\nref.fa\n')
            stages = []
            payload = dict(assignment_policy=policy.binding, assignment_proof_inputs=json_hash([inputs, None]),
                           reference_locality=dict(kernel=rl.KERNEL, donor_policy=policy.name, donor_scope='global'))
            prepare = dict(assignment_policy=dict(policy.binding, axes=['C']), inputs=inputs)
            terminal = dict(payload, engine_sha256=tel.STEP3_PROTOCOL_SHA256, tel_donor_set_id='D',
                            rules=fixture.rules, q2_sha256='q2')

            def seal(stage, recipe, **files):
                path = root/'grt/evidence'/stage
                path.mkdir(parents=True, exist_ok=True)
                hashes = {}
                for name, data in files.items():
                    p = path/name
                    p.write_bytes(data if isinstance(data, bytes) else data.encode())
                    hashes[p.relative_to(root).as_posix()] = sha256_file(p)
                rel = stage+'.json'
                (root/rel).write_text(json.dumps(dict(stage=stage, status='success', fingerprint_payload=recipe,
                                                       output_hashes=hashes)))
                if not any(s['stage'] == stage for s in stages):
                    stages.append(dict(stage=stage, checkpoint_relpath=rel))

            common = {'reference_locality.json': locality.payload, 'assignment_decisions.json': '[]', 'events.jsonl': ''}
            seal('donor_freeze', prepare)
            seal('step1', payload, **common, **{'assignment_snapshot.json': policy.payload,
                 'candidates.tsv': 'candidate_id\toutcome\tevent_id\tchr\tobject_id\n'})
            seal('step2', payload, **common, **{'suppressed_overlap_intervals.json': '[]'})
            terminal['suppression_sha256'] = sha256_file(root/'grt/evidence/step2/suppressed_overlap_intervals.json')

            def replay(rows, publication=True):
                seal('step3', terminal, hits=f'{TIP+1} {n} 1 {m} {m} {m} 99.99 {n} {m} r C__5prime\n',
                     paf=c['terminal_alignment']+'\n', **{'reference_locality.json': locality.payload,
                                                        'assignment_decisions.json': json.dumps(rows)})
                validate_repair_policy(root, stages, frozen, tables, sources, refs, {'event': event}, evidence,
                                       records, publication=publication, donors={'D': {'r': donor}})

            replay([audit])
            # Read-only validation must still recognize an old unsuccessful fallback.
            old = dict(audit, candidate_id='old', outcome='rejected')
            local, interval, _ = policy.locality_decision(old, ROLE, 'C', legacy_terminal=True)
            old['assignment_decision'] = dict(audit['assignment_decision'], status='rejected', tier=2,
                reason='unplaced_terminal_anchor_not_unique', locality=dict(local.doc(), interval=list(interval)))
            replay([audit, old], publication=False)
            with self.assertRaisesRegex(ContractError, 'recorded donor locality decision differs'):
                replay([dict(audit, assignment_decision=old['assignment_decision'])], publication=False)
            with self.assertRaisesRegex(ContractError, 'recorded donor locality decision differs'):
                replay([audit, old], publication=True)
            with self.assertRaisesRegex(ContractError, 'screen hull'):
                replay([dict(audit, anchor_source_interval=[1, TIP])])
            with self.assertRaisesRegex(ContractError, 'assignment differs from splice'):
                replay([dict(audit, extract_source_end=n-1)])
            with self.assertRaisesRegex(ContractError, 'invalid recorded donor policy decision'):
                replay([dict(audit, assignment_decision=dict(audit['assignment_decision'], tier=2))])
            terminal['engine_sha256'] = 'historical'
            with self.assertRaisesRegex(ContractError, 'requires replayed splice'):
                replay([audit], publication=False)
