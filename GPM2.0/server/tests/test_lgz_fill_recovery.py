"""Synthetic splice and scheduler regressions, not a replay of archived assemblies."""
import contextlib
import getpass
import io
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from server.tests.test_q0_admission import dna
from server.tests.test_source_intervals import segment, gap
from server.tests.test_structural_support import row, member
from server.tests import test_w1b_step2_step3_policy_safety as policy_fixture
from server.tools import lgz_step3 as tel
from server.tools.lgz_core import stage_alignment as aln, step1_engine as s1, step2_engine as s2
from server.tools.lgz_core import repair_mummer as mm, stage_replay, job_headroom
from server.tools.lgz_core.splice import homologous, repetitive
from server.tools.lgz_core.structural_support import paf_fields
from server.tools.lgz_core.donor_assignment_policy import LocusEvidence, assess_donor_v2, assess_donor
from server.tools.lgz_core.q0_sources import SourceKey


def paf(q, qn, a, b, t, tn, c, d, m, cigar, strand='+', mq=60, k=None):
    return '\t'.join(map(str, [q,qn,a,b,strand,t,tn,c,d,m,k or max(b-a,d-c),mq,'cg:Z:'+cigar]))


def change(seq, i):
    return seq[:i] + ('G' if seq[i] != 'G' else 'A') + seq[i+1:]


class Splices(unittest.TestCase):
    def pairs(self, left, right, donor, hits, *, compact=False, reverse=False):
        flanks, gaps, queries = aln.build_flanks('q1', ['C'], {'C': left+'N'*100+right})
        n = len(donor)
        member = dict(member_id='d', dataset_name='ds', contig_name='d', source_start=1,
                      source_end=n, orientation='+')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'hits.paf'
            with path.open('w') as stream:
                for side, a, b, c, d, m, ops, mq in hits:
                    name, q = flanks[side]
                    if reverse:
                        c,d = n-d,n-c
                    print(paf(name,len(q),a,b,'d',n,c,d,m,ops,'-' if reverse else '+',mq),file=stream)
            table = aln.RejectionTable(s2.REJECTION_FIELDS,compact=compact)
            records = {'d': aln.reverse_complement(donor) if reverse else donor}
            candidates, rejects = aln.build_candidates('step2', aln.parse_paf(path,queries,{'d':n}),
                gaps, {'d':member}, records, refill_queries=dict(flanks), rejection_table=table,
                working_records={'C':left+'N'*100+right}, paf_bindings={'C':{}})
        for c in candidates:
            s2._initialize_refill(c,'round1',set())
        self.assertEqual(len(rejects),len(list(rejects)))
        return candidates, [r['reason'] for r in rejects], gaps

    def test_mishima_both_clips_and_inward_indels(self):
        l,r = dna(10000,41),dna(10000,42)
        left = l[:9870]+l[9871:9947]
        right = r[13:56]+'C'+r[56:]
        fill = change(l[-53:],3)+'CTG'+change(r[:13],4)
        for reverse in (False,True):
            hits = [(0,0,9947,0,len(left),9946,'76M1I9870M' if reverse else '9870M1I76M',0),
                    (1,13,10000,len(left)+len(fill),len(left)+len(fill)+len(right),9987,
                     '9944M1D43M' if reverse else '43M1D9944M',0)]
            (c,), failures, _ = self.pairs(l,r,left+fill+right,hits,compact=True,reverse=reverse)
            self.assertEqual(failures,[])
            self.assertEqual((c['input_start'],c['input_end'],c['fill_sequence']),(9948,10113,fill))
            self.assertLess(s2.refill_rank_key(dict(c,trim_left=0,trim_right=0,identity=.91)),s2.refill_rank_key(c))

    def test_positive_span_repeat_offsets_and_zero_span(self):
        left,right = dna(6000,71),dna(6000,72)
        for reverse in (False,True):
            for compact in (False,True):
                hits = [(0,0,6000,0,6000,6000,'6000M',0),
                        (0,0,6000,6000,12000,6000,'6000M',0),
                        (1,0,6000,12001,18001,6000,'6000M',0)]
                rows, reasons, _ = self.pairs(left,right,left+left+'A'+right,hits,
                                               compact=compact,reverse=reverse)
                self.assertFalse(rows)
                self.assertEqual(reasons,['refill_ambiguous_rival_locus']*2)
                hits = [hits[0],(1,0,6000,6000,12000,6000,'6000M',0)]
                rows, reasons, _ = self.pairs(left,right,left+right,hits,compact=compact,reverse=reverse)
                self.assertFalse(rows)
                self.assertEqual(reasons,['empty_or_overlapping_donor_interval'])

    def test_known_historical_pins_are_not_current(self):
        from server.tools.lgz_core.contract.step1_ledger import (historical_splice_policy, current_decision_policy,
                                                                previous_decision_policy)
        from server.tests.test_run_outer_checkpoints import OuterCheckpointTests
        from server.tools.lgz_core.repair_common import LEGACY_PATCH_CUT_POLICY
        old = dict(validation_parameters=dict(cut_policy=LEGACY_PATCH_CUT_POLICY),
                   refill_parameters=dict(admission=aln.LEGACY_REFILL_ADMISSION,
                                          ranking='tier_identity_per_mille_displacement_unique_live_locus_v2'))
        for stage in ('step1','step2'):
            self.assertTrue(historical_splice_policy(stage,{'fingerprint_payload':old}))
            self.assertFalse(current_decision_policy(stage,old))
            payload = OuterCheckpointTests()._current_repair_payload(stage)
            key = 'fallback_parameters' if stage == 'step1' else 'correction_parameters'
            options = payload[key]
            self.assertTrue(current_decision_policy(stage,payload))
            self.assertFalse(historical_splice_policy(stage,{'fingerprint_payload':payload}))
            for version in (18,19):
                options['source_structural_support'] = dict(options['source_structural_support'],
                                                            decision_policy=f'repair_decisions_v{version}')
                self.assertTrue(historical_splice_policy(stage,{'fingerprint_payload':payload}))
                self.assertFalse(current_decision_policy(stage,payload))
                self.assertEqual(previous_decision_policy(stage,payload,require_exact_screen=True),version == 19)

    def test_local_duplicate_cannot_bypass_unique_q0_stub(self):
        # A single donor hit cannot discriminate two nearby working copies.
        dup, stub, right = dna(12000,8111),dna(128,8102),dna(10000,8103)
        left = change(dup,8011)+dna(150,8114)+dup+stub
        donor = dup+dna(550,4104)+right
        hits = [(0,0,9872,2128,12000,9872,'9872M',0),(1,0,10000,12550,22550,10000,'10000M',0)]
        rows, reasons, _ = self.pairs(left,right,donor,hits,compact=True)
        self.assertFalse(rows)
        self.assertEqual(reasons,['refill_ambiguous_rival_locus'])

    def test_previous_chromosome_alignment_receipts_are_still_reusable(self):
        from server.tests.test_run_outer_checkpoints import OuterCheckpointTests, OuterCheckpointManager, REPAIR_POLICY
        fixture = OuterCheckpointTests()
        with tempfile.TemporaryDirectory() as tmp:
            root,tools = fixture.make_server(Path(tmp))
            with patch.dict('os.environ',fixture.path_environment(tools)):
                unit,cmd = 'chr:Chr1','runs/chr_Chr1/command.sh'
                for version in (18,19):
                    with patch.dict(REPAIR_POLICY,decision_policy=f'repair_decisions_v{version}'):
                        old = OuterCheckpointManager(root)
                        receipt = old.prepare(unit,cmd)
                        old.commit(receipt)
                    current = OuterCheckpointManager(root)
                    prepared = current.prepare(unit,cmd)
                    self.assertEqual(receipt.input_fingerprint,prepared.input_fingerprint)
                    self.assertTrue(current.fast_validate(unit)[0])
                    self.assertTrue(current.validate(prepared)[0])

    def test_seam_thresholds_and_invalid_cigar(self):
        q = dna(4000,9)
        for pos, n, expected in [(9,1,False),(10,1,True),(43,5,True),(43,6,False),(43,11,False)]:
            donor = q[:pos]+'T'*n+q[pos:]
            raw = paf('q',4000,0,4000,'d',len(donor),0,len(donor),4000,f'{pos}M{n}D{4000-pos}M')
            hit = dict(query='q',target='d',side='R',strand='+',qstart=0,qend=4000,tstart=0,tend=len(donor))
            reason = aln.refill_flank_rejection(dict(hit,raw=raw),q,donor)
            self.assertEqual(reason,'' if expected else 'refill_seam_mismatch')
            self.assertEqual(aln.refill_flank_rejection(dict(hit,raw=raw+'1'),q,donor),'refill_cigar_invalid')
        for n in (5,6):
            target = q
            for i in range(15,15+n):
                target = change(target,i)
            raw = paf('q',4000,0,4000,'d',4000,0,4000,4000-n,'4000M')
            self.assertEqual(aln.refill_flank_rejection(dict(hit,raw=raw,tend=4000),q,target),
                             '' if n==5 else 'refill_seam_mismatch')

    def test_medium_refill_homology_and_collapse(self):
        left,right = dna(10000,3),dna(10000,4)
        for fill, allowed in [(change(left[-3284:],100)+'C',True),(dna(3284,6),False),(left[-3283:],False)]:
            start = 6716+len(fill)
            hits = [(0,0,6716,0,6716,6716,'6716M',60),(1,0,10000,start,start+10000,10000,'10000M',60)]
            pairs, reject, _ = self.pairs(left,right,left[:6716]+fill+right,hits)
            self.assertEqual(bool(pairs),allowed)
            if not allowed:
                self.assertEqual(reject,['refill_unverified_flank_loss'])

    def overlap(self, tract, *, reverse=False, compact=False, rival=False):
        a,b = dna(6000,111),dna(6000,112)
        left,right = a+tract,tract+b
        donor = a+tract+b
        n = min(10000,len(left))
        hits = [(0,0,n,len(left)-n,len(left),n,f'{n}M',0),(1,0,n,6000,6000+n,n,f'{n}M',0)]
        if rival:
            hits.append((0,0,n,len(donor),len(donor)+n,n,f'{n}M',0))
            donor += left[-n:]
        return self.pairs(left,right,donor,hits,compact=compact,reverse=reverse), left,right,donor

    def test_overlap_positive_source_and_actual_lineage(self):
        for reverse in (False,True):
            for k in (1800, 14000):
                tract = dna(k,54)
                ((c,), reasons, gaps), l,r,d = self.overlap(tract,reverse=reverse,compact=True)
                self.assertFalse(reasons)
                self.assertEqual((c['source_start'],c['source_end'],c['fill_sequence']),(6001,6000+k,tract))
                sources = {('ds','x'):l,('ds','y'):r,('ds','d'):aln.reverse_complement(d) if reverse else d}
                paths = {'C':[segment(SourceKey('ds','x'),0,len(l)),gap(),segment(SourceKey('ds','y'),0,len(r))]}
                guard = policy_fixture.frame(paths,sources,['d'])
                self.assertIsNone(guard.try_accept(c))
                c.update(outcome='accepted',validation_passed=True)
                _, output, events, _, _ = stage_replay.apply_round('run','step2','q1','q2',['C'],paths,
                    {'C':l+'N'*100+r},gaps,[c],{},'0'*64,sources,action='refill')
                self.assertEqual(output['C'],d)
                edit = events[0]['edit']
                self.assertEqual([p['length'] for p in edit['replaced_source_segments']],[k,k])
                self.assertEqual((edit['input_start'],edit['input_end']),(6001,6100+2*k))

    def test_private_overlap_block_outside_both_hits(self):
        a, b, t = dna(6000,111), dna(6000,112), dna(30000,554)
        left = a+t
        hits = [(0,0,10000,26000,36000,10000,'10000M',0), (1,0,10000,6000,16000,10000,'10000M',0)]
        for reverse in (False, True):
            private = left[:20000]+dna(1450,178)+left[21450:]
            rows, reasons, _ = self.pairs(private,t+b,a+t+b,hits,reverse=reverse,compact=True)
            self.assertFalse(rows)
            self.assertEqual(reasons,['refill_overlap_discordant'])
            self.assertTrue(self.pairs(left,t+b,a+t+b,hits,reverse=reverse,compact=True)[0])

    def test_indel_tandem_positive_and_overlap(self):
        u,b = dna(9660,554),dna(10000,112)
        rival = u[:4600]+'G'+u[4600:]
        hits = [(0,0,9660,0,9660,9660,'9660M',0),(1,0,10000,10000,20000,10000,'10000M',0)]
        for reverse in (False,True):
            for seed in (2,3):  # also isolate ambiguity from the new tip guard
                suffix = u+dna(340,seed)
                donor = u+dna(340,3)+b
                rows, reasons, _ = self.pairs(rival+suffix,b,donor,hits,reverse=reverse,compact=True)
                self.assertFalse(rows)
                self.assertEqual(reasons,['refill_ambiguous_rival_locus'])
            self.assertTrue(self.pairs(suffix,b,donor,hits,reverse=reverse,compact=True)[0])
        a,b,u = dna(6000,111),dna(6000,112),dna(11800,554)
        rival = u[:-1000]+'G'+u[-1000:]
        hits = [(0,0,10000,7800,17800,10000,'10000M',0),(1,0,10000,6000,16000,10000,'10000M',0)]
        for reverse in (False,True):
            for extra in (rival, aln.reverse_complement(rival)):
                rows,reasons,_ = self.pairs(a+extra+u,u+b,a+u+b,hits,reverse=reverse,compact=True)
                self.assertFalse(rows)
                self.assertEqual(reasons,['refill_overlap_repetitive'])
            self.assertFalse(self.pairs(a+u,u+b,a+u+b+a[-2000:],hits,reverse=reverse,compact=True)[0])
            self.assertTrue(self.pairs(a+u,u+b,a+u+b,hits,reverse=reverse,compact=True)[0])

    def test_every_nonempty_tip_on_both_splice_types(self):
        a,b = dna(6000,111),dna(6000,112)
        for k in (0,2200):
            t = dna(k,554)
            for n in (1,100,101,500,501):
                for l,r in ((n,n),(n,0),(0,n),(n,501)):
                    x,y = b[:l],a[len(a)-r:]
                    fill = t or x+'AG'+y
                    start = len(a)+len(fill)-k
                    hits = [(0,0,6000+k,0,6000+k,6000+k,f'{6000+k}M',60),
                            (1,r,r+6000+k,start,start+6000+k,6000+k,f'{6000+k}M',60)]
                    for bad in ('', 'L', 'R', 'LR'):
                        def tip(seq,side,seed):
                            if not seq or side not in bad:
                                return seq
                            return change(seq,0) if len(seq)==1 else dna(len(seq),seed)
                        left,right = a+t+tip(x,'L',5),tip(y,'R',6)+t+b
                        with self.subTest(k=k,l=l,r=r,bad=bad):
                            rows,reasons,_ = self.pairs(left,right,a+fill+b,hits,compact=True)
                            self.assertEqual(bool(rows), not (('L' in bad and l > 100) or ('R' in bad and r > 100)),reasons)

    def test_masked_tandem_and_mq0_without_donor_arms(self):
        from server.tools.lgz_core.splice import extra_copy
        for reverse in (False,True):
            u,b = dna(9660,554),dna(10000,112)
            rival = u[:4600]+'N'+u[4601:]
            suffix = u+dna(340,3)
            hits = [(0,0,9660,0,9660,9660,'9660M',0),(1,0,10000,10000,20000,10000,'10000M',0)]
            rows,reasons,_ = self.pairs(rival+suffix,b,suffix+b,hits,reverse=reverse,compact=True)
            self.assertFalse(rows)
            self.assertEqual(reasons,['refill_ambiguous_rival_locus'])
            a,b,u = dna(6000,111),dna(6000,112),dna(11800,554)
            extra = u[:4600]+'N'+u[4601:-1000]+dna(210,203)+u[-1000:]
            self.assertTrue(extra_copy(u,extra))
            for left,donor,start in ((a+extra+u,a+u+b,6000),(a+u,u,0),(a+u,dna(6000,15)+u+b,6000)):
                hits = [(0,0,10000,start+1800,start+11800,10000,'10000M',0),
                        (1,0,10000,start,start+10000,10000,'10000M',0)]
                rows,reasons,_ = self.pairs(left,u+b,donor,hits,reverse=reverse,compact=True)
                self.assertFalse(rows)
                self.assertEqual(reasons,['refill_overlap_repetitive'])

    def test_flush_mq0_masked_working_copy_admission_and_replay(self):
        u,b = dna(9660,554),dna(10000,112)
        rival = u[:4600]+'N'+u[4601:]
        hits = [(0,340,10000,0,9660,9660,'9660M',0),(1,0,10000,10000,20000,10000,'10000M',0)]
        for prefix,reason in ((rival,'refill_ambiguous_rival_locus'),(dna(len(u),555),'')):
            self._check_pair_replay(prefix+u,b,u+dna(340,3)+b,hits,reason)

    def test_internal_mq1_overlap_needs_oriented_arms_admission_and_replay(self):
        a,b,u = dna(6000,111),dna(6000,112),dna(11800,554)
        for donor,start,reason in ((u,0,'refill_overlap_repetitive'),
                                   (dna(6000,15)+u+b,6000,'refill_overlap_repetitive'),(a+u+b,6000,'')):
            hits = [(0,0,10000,start+1800,start+11800,10000,'10000M',1),
                    (1,0,10000,start,start+10000,10000,'10000M',1)]
            self._check_pair_replay(a+u,u+b,donor,hits,reason)

    def _check_pair_replay(self, left, right, donor, hits, reason):
        for reverse in (False,True):
            with self.subTest(reverse=reverse,reason=reason,donor_length=len(donor)):
                rows,reasons,_ = self.pairs(left,right,donor,hits,compact=True,reverse=reverse)
                self.assertEqual(reasons,[reason] if reason else [])
                if reason:
                    self.assertFalse(rows)
                    # Construct a hypothetical winner only; replay uses the real gate.
                    with patch.object(aln,'_refill_pair',return_value=''):
                        rows,_,_ = self.pairs(left,right,donor,hits,compact=True,reverse=reverse)
                c, = rows
                physical = aln.reverse_complement(donor) if reverse else donor
                self._replay_pair(c,left,right,physical,previous_only=bool(reason))

    def test_adjacent_overlap_reservations_and_composed_replay(self):
        from server.tools.lgz_core.contract.validator import _validate_v3_refills
        from server.tools.lgz_core.stage_io import q_rows_for_paths
        a,x,y,b = dna(6000,1),dna(3000,2),dna(3000,3),dna(6000,4)
        for extra in (0,2000):
            middle = x+dna(extra,5)+y
            sources = {('ds',key):seq for key,seq in zip('lmrde',(a+x,middle,y+b,a+middle,middle+b))}
            def part(key):
                return dict(segment(SourceKey('ds',key),0,len(sources['ds',key])),source_card_key=key)
            paths = {'C':[part('l'),gap(),part('m'),gap(),part('r')]}
            inputs = {'C':('N'*100).join((a+x,middle,y+b))}
            donors = {key:sources['ds',key] for key in 'de'}
            members = {key:dict(member('ds',key,len(seq)),member_id=key) for key,seq in donors.items()}
            flanks,gaps,mapping = aln.build_flanks('q1_corrected_round1',['C'],inputs)
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)/'refill/round1/by_chr/C'
                base.mkdir(parents=True)
                aln.write_fasta(base/'flanks.fa',flanks)
                raw = base/'result.paf'
                raw.write_text(''.join(paf(name,len(q),0,len(q),key,len(donors[key]),p,p+len(q),len(q),f'{len(q)}M')+'\n'
                    for (name,q),key,p in zip(flanks,'ddee',(0,6000,0,len(middle)-3000))))
                table = aln.RejectionTable(s2.REJECTION_FIELDS,compact=True)
                candidates,_ = aln.build_candidates('step2',aln.parse_paf(raw,mapping,{k:len(v) for k,v in donors.items()}),
                    gaps,members,donors,refill_queries=dict(flanks),working_records=inputs,rejection_table=table,
                    paf_bindings={'C':{}})
                self.assertEqual(len(candidates),2)
                for i,c in enumerate(candidates):
                    s2._initialize_refill(c,'round1',set())
                    c['evidence_id'] = str(i)
                for first,second in (candidates,candidates[::-1]):
                    guard = policy_fixture.frame(paths,sources,['d','e'])
                    self.assertIsNone(guard.try_accept(first))
                    self.assertEqual(guard.try_accept(second),None if extra else 'refill_retained_context_conflict')
                guard = policy_fixture.frame(paths,sources,['d','e'])
                s2.arbitrate_refills(candidates,guard,table)
                self.assertEqual(sum(c['outcome']=='accepted' for c in candidates),2 if extra else 1)
                def apply():
                    return stage_replay.apply_round('run','step2','q1','q2',['C'],paths,inputs,gaps,candidates,{},
                                                    '0'*64,sources,action='refill')
                out = apply()[0]['C']
                self.assertEqual(sum(p['length'] for p in out if p['contig_name']=='m'),extra or 3000)
                # Force both winners to exercise independent replay, bypassing arbitration.
                for c in candidates:
                    c.update(outcome='accepted',validation_passed=True)
                events = apply()[2]
                projection = s2.write_refill_projection(base,'C',inputs['C'],
                    q_rows_for_paths('q1_corrected',['C'],paths),flanks,mapping)
                recipe = dict(admission=aln.REFILL_ADMISSION,ranking=aln.REFILL_RANKING,max_fill_length=1000000)
                evidence = {}
                for i,event in enumerate(events):
                    event['corrected_object_id'] = event['object_id']
                    params = dict(recipe,flank_projection_relpath=str(projection),flank_projection_sha256=s2.sha256_file(projection),
                        overlap_bp=3000,flush_required=False,paf_lines=[2*i+1,2*i+2],working_query_space='q1_after_mummer_corrections')
                    evidence[event['evidence_ids'][0]] = dict(evidence_type='corrected_gap_flank_refill',donor_set_id='D',
                        raw_artifact_relpath=str(raw),parameters_json=json.dumps(params))
                with contextlib.nullcontext() if extra else self.assertRaisesRegex(AssertionError,'retained context'):
                    _validate_v3_refills({'refill_parameters':recipe},dict(enumerate(events)),evidence,
                        {('D',k):v for k,v in members.items()},{'D':donors},sources,lambda stage,p:Path(p),self.assertTrue)

    def test_sealed_overlap_replay_rejects_relocated_cuts(self):
        self._sealed_replay()

    def test_embedded_and_mixed_gap_removal_lineage(self):
        for layout,trim,k,lengths in [('embedded',0,0,[100]), ('embedded',10,0,[10,100]),
                                      ('embedded',0,2200,[2200,100,2200]), ('mixed',10,0,[10,30,20])]:
            with self.subTest(layout=layout,trim=trim,k=k):
                self._projected_refill(layout,trim,k,6000,lengths)

    def test_positive_trim_does_not_reserve_unedited_short_arm(self):
        for n in (1000,1999):
            with self.subTest(right=n):
                self._projected_refill('placeholder',10,0,n,[10])

    def _projected_refill(self, layout, trim, k, n, lengths):
        from copy import deepcopy
        from server.tools.lgz_core.contract.errors import ContractError
        from server.tools.lgz_core.contract.fast import validate_refill_storage
        from server.tools.lgz_core.contract.validator import _validate_v3_refills
        from server.tools.lgz_core.flank_pairs import PAIR_SCHEMA
        from server.tools.lgz_core.stage_io import q_rows_for_paths, AlternativeWriter, BASELINE_FILES, RECONCILED_SCHEMA
        a,b,t = dna(6000,111),dna(n,112),dna(k,554)
        tip = dna(trim,113)
        left,right = a+t+tip,t+b
        donor = a+(t or tip+('ACG' if trim else 'AG'))+b
        inputs = {'C':left+'N'*100+right}
        sources = {('ds','d'):donor}
        def part(name,seq,ori='+'):
            sources['ds',name] = seq if ori=='+' else aln.reverse_complement(seq)
            return dict(segment(SourceKey('ds',name),0,len(seq),ori),source_card_key=name,evidence_ids=['ev-'+name])
        if layout == 'embedded':
            path = [part('q',inputs['C'])]
        elif layout == 'mixed':
            path = [part('x',left+'N'*30,'-'),gap(50),part('y','N'*20+right)]
        else:
            path = [part('x',left),gap(),part('y',right)]
        paths = {'C':path}
        flanks,gaps,mapping = aln.build_flanks('q1_corrected_round1',['C'],inputs)
        g, = gaps
        g['origin'] = dict(object_id='original',q1_start=g['start0']+1,q1_end=g['end0'])
        m = dict(member('ds','d',len(donor)),member_id='d')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = root/'grt/evidence/step2'
            base = stage/'refill/round1/by_chr'/s2.stable_id('chr','C',16)
            base.mkdir(parents=True)
            aln.write_fasta(base/'flanks.fa',flanks)
            projection = s2.write_refill_projection(base,'C',inputs['C'],
                q_rows_for_paths('q1_corrected',['C'],paths),flanks,mapping)
            raw = base/'result.paf'
            raw.write_text(''.join(paf(name,len(q),0,size,'d',len(donor),start,start+size,size,f'{size}M')+'\n'
                for (name,q),size,start in zip(flanks,(6000+k,n+k),(0,len(donor)-n-k))))
            table = aln.RejectionTable(s2.REJECTION_FIELDS,compact=True)
            candidates,_ = aln.build_candidates('step2',aln.parse_paf(raw,mapping,{'d':len(donor)}),
                gaps,{'d':m},{'d':donor},refill_queries=dict(flanks),working_records=inputs,rejection_table=table,
                paf_bindings={'C':{}})
            c, = candidates
            s2._initialize_refill(c,'round1',set())
            eid = c['evidence_id'] = s2.stable_id('ev-step2-refill',c['candidate_id'],22)
            guard = policy_fixture.frame(paths,sources,['d'])
            s2.annotate_gap_path_origins(paths,gaps)
            s2.arbitrate_refills(candidates,guard,table)
            self.assertEqual(c['outcome'],'accepted',c['reason'])
            self.assertEqual('retained_context' in c['source_interval_authorization'],bool(k))
            _,out,events,_,_ = stage_replay.apply_round('run','step2','q1','q2',['C'],paths,inputs,gaps,
                                                       candidates,{},'0'*64,sources,action='refill')
            self.assertEqual(out['C'],donor)
            s2.finalize_refill_origins(events,gaps)
            event, = events
            edit = event['edit']
            parts = edit['replaced_source_segments']
            self.assertEqual([p['length'] for p in parts],lengths)
            recipe = dict(admission=aln.REFILL_ADMISSION,ranking=aln.REFILL_RANKING,max_fill_length=1000000)
            params = dict(recipe,flank_projection_relpath=str(projection),flank_projection_sha256=s2.sha256_file(projection),
                          overlap_bp=k,flush_required=False,paf_lines=[1,2],working_query_space='q1_after_mummer_corrections',
                          source_interval_authorization=c['source_interval_authorization'])
            record = dict(evidence_type='corrected_gap_flank_refill',donor_set_id='D',
                          raw_artifact_relpath=str(raw),parameters_json=json.dumps(params))
            # Exercise emitting_refills through the sealed compact storage path,
            # independent of the alignment and reference inputs to full replay.
            with AlternativeWriter(stage/'refill/round1') as writer:
                writer.begin(g['object_id'],event['event_id'],1,c['candidate_id'])
                writer.end()
            (stage/'refill/round2').mkdir()
            with AlternativeWriter(stage/'refill/round2'):
                pass
            (stage/'refill_rejections.tsv').write_bytes(PAIR_SCHEMA)
            (stage/'reconciled').mkdir()
            baseline = {}
            for name in BASELINE_FILES:
                file = stage/'reconciled'/name
                file.touch()
                baseline[name] = s2.sha256_file(file)
            checkpoint = dict(fingerprint_payload=dict(refill_parameters=recipe,refill_storage='indexed_alternatives_v1'),
                              reconciled=dict(schema=RECONCILED_SCHEMA,hashes=baseline),
                              output_hashes={str(p.relative_to(root)):s2.sha256_file(p) for p in stage.rglob('*') if p.is_file()})
            def fast():
                self.assertEqual(len(validate_refill_storage(root,checkpoint,events)),2)
            def replay():
                _validate_v3_refills({'refill_parameters':recipe},{'e':event},{eid:record},{('D','d'):m},
                                     {'D':{'d':donor}},sources,lambda stage,p:Path(p),self.assertTrue)
            fast()
            replay()
            parts[-1]['origin_object_ids'] = ['original']  # older producers retained annotation tags
            fast()
            replay()
            for mutation in ('omit','evidence','shift','oversize'):
                changed = edit['replaced_source_segments'] = deepcopy(parts)
                if mutation == 'omit':
                    changed.pop()
                elif mutation == 'evidence':
                    changed[-1]['evidence_ids'] = ['wrong']
                elif mutation == 'shift':
                    changed[0]['source_start'] += 1
                    changed[0]['source_end'] += 1
                else:
                    changed[0]['length'] += 101
                    changed[0]['source_end'] += 101
                for check,error in ((fast,ContractError),(replay,AssertionError)):
                    with self.subTest(mutation=mutation,check=check.__name__), self.assertRaisesRegex(error,'removal'):
                        check()

    def test_mandatory_refill_edit_and_complete_removed_slice(self):
        from copy import deepcopy
        from server.tools.lgz_core.contract.fast import emitting_refills
        def tamper(event,replay):
            original = deepcopy(event['edit'])
            for mutation in ('omit','retain','length_and_evidence','evidence_only'):
                with self.subTest(mutation=mutation):
                    edit = event['edit'] = deepcopy(original)
                    if mutation == 'omit':
                        del event['edit']
                    elif mutation == 'retain':
                        edit.update(operation='retain_components',replacement_kind='none')
                    else:
                        part = edit['replaced_source_segments'][0]
                        part['evidence_ids'] = ['unknown']
                        if mutation == 'length_and_evidence':
                            part['length'] = 1
                    with self.assertRaises(AssertionError):
                        replay()
                    if mutation != 'evidence_only':
                        with self.assertRaises(AssertionError):
                            list(emitting_refills([event], self.assertTrue))
        self._sealed_replay(tamper)

    def test_sealed_replay_rejects_private_block(self):
        for reverse in (False, True):
            with self.assertRaisesRegex(AssertionError, 'unsafe refill splice'):
                self._sealed_replay(private=True, reverse=reverse)

    def _sealed_replay(self, tamper=None, *, private=False, reverse=False):
        k = 30000 if private else 2700
        ((c,),_,_),l,r,d = self.overlap(dna(k,554 if private else 12), reverse=reverse)
        if private:
            l = l[:20000]+dna(1450,178)+l[21450:]
        if reverse:
            d = aln.reverse_complement(d)
        return self._replay_pair(c,l,r,d,tamper)

    def _replay_pair(self, c, l, r, d, tamper=None, *, previous_only=False):
        from server.tools.lgz_core.contract.validator import _validate_v3_refills
        from server.tools.lgz_core.stage_io import q_rows_for_paths
        k = c['overlap_bp']
        sources = {('ds','x'):l,('ds','y'):r,('ds','d'):d}
        paths = {'C':[dict(segment(SourceKey('ds','x'),0,len(l)),source_card_key='x'),gap(),
                      dict(segment(SourceKey('ds','y'),0,len(r)),source_card_key='y')]}
        inputs = {'C':l+'N'*100+r}
        flanks,gaps,mapping = aln.build_flanks('q1_corrected_round1',['C'],inputs)
        obj = gaps[0]['object_id']
        c.update(object_id=obj,outcome='accepted',validation_passed=True,evidence_id='eid')
        _,_,events,_,_ = stage_replay.apply_round('run','step2','q1','q2',['C'],paths,inputs,gaps,
                                                  [c],{},'0'*64,sources,action='refill')
        event = events[0]
        event['corrected_object_id'] = obj
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)/'refill/round1/by_chr/C'
            base.mkdir(parents=True)
            aln.write_fasta(base/'flanks.fa',flanks)
            projection = s2.write_refill_projection(base,'C',inputs['C'],
                q_rows_for_paths('q1_corrected',['C'],paths),flanks,mapping)
            raw = base/'result.paf'
            raw.write_text(''.join(name+'\t'+line.split('\t',1)[1]+'\n'
                                   for (name,_),line in zip(flanks,c['anchor_lines'])))
            recipe = dict(admission=aln.REFILL_ADMISSION,ranking=aln.REFILL_RANKING,max_fill_length=1000000)
            params = dict(recipe,flank_projection_relpath=str(projection),flank_projection_sha256=s2.sha256_file(projection),
                          overlap_bp=k,flush_required=False,paf_lines=[1,2],working_query_space='q1_after_mummer_corrections')
            record = dict(evidence_type='corrected_gap_flank_refill',donor_set_id='D',
                          raw_artifact_relpath=str(raw),parameters_json=json.dumps(params))
            m = member('ds','d',len(d))
            def replay(**kwargs):
                _validate_v3_refills(payload,{'e':event},{'eid':record},{('D','d'):m},
                                     {'D':{'d':d}},sources,lambda stage,p:Path(p),self.assertTrue,**kwargs)
            payload = {'refill_parameters':recipe}
            if previous_only:
                from server.tools.lgz_core.structural_support import POLICY
                with self.assertRaisesRegex(AssertionError,'unsafe refill splice'):
                    replay()
                for version in (18,19):
                    payload['correction_parameters'] = dict(source_structural_support=dict(
                        POLICY,decision_policy=f'repair_decisions_v{version}'))
                    replay()
                    with self.assertRaisesRegex(AssertionError,'unsafe refill splice'):
                        replay(publication=True)
                return
            replay()
            if tamper:
                return tamper(event,replay)
            event['edit']['input_end'] += 1
            with self.assertRaisesRegex(AssertionError,'edit differs'):
                replay()
            event['edit']['input_end'] -= 1
            record['parameters_json'] = json.dumps(dict(params,paf_lines=[2,1]))
            with self.assertRaisesRegex(AssertionError,'cut transcript'):
                replay()

    def test_mh63_and_dm_shifted_tandem_controls(self):
        # Synthetic analogues: 9.66 kb array, ptg000069l, h1tg000009l, other mobile repeat.
        for name, unit in [('MH63_chr10',9660),('ptg000069l',1000),('h1tg000009l',350),('Dm_shift',70)]:
            with self.subTest(name=name):
                tract = dna(unit,5)*2
                self.assertTrue(repetitive(tract))
                for rival in (True, False):
                    (c, reasons,_), *_ = self.overlap(tract,compact=True,rival=rival)
                    self.assertFalse(c)
                    self.assertIn('refill_ambiguous_rival_locus' if rival else 'refill_overlap_repetitive', reasons)
                    (_, direct,_), *_ = self.overlap(tract,compact=False,rival=rival)
                    self.assertEqual(reasons,direct)

    def test_dm_short_anchor_huge_deletion_and_shifted_live_donor(self):
        l,r = dna(10000,99),dna(10000,44)
        pairs,reasons,_ = self.pairs(l,r,l+r,[(0,5222,6405,5222,6405,1183,'1183M',0),
                                              (1,0,10000,10000,20000,10000,'10000M',0)])
        self.assertFalse(pairs)
        self.assertIn('refill_insufficient_paired_columns',reasons)
        ((pairs,reasons,_),*_) = self.overlap(dna(194000,7),compact=True)
        self.assertFalse(pairs)
        self.assertEqual(reasons,['empty_or_overlapping_donor_interval'])
        ((c,),_,_),l,r,d = self.overlap(dna(3000,8))
        for k in [0,3000]:
            sources = {('ds','d'):l+d,('ds','y'):r}
            paths = {'C':[segment(SourceKey('ds','d'),0,len(l)),gap(),segment(SourceKey('ds','y'),0,len(r))]}
            guard = policy_fixture.frame(paths,sources,['d'])
            shifted = dict(c,overlap_bp=k,source_start=len(l)+6001,source_end=len(l)+9000)
            self.assertEqual(guard.try_accept(shifted),'donor_interval_still_present_in_live_path')


class PatchCuts(unittest.TestCase):
    def patch(self,n,*,mq=60,loss=False,unrelated=False,rival=False,retreat=0):
        l,r,tip = dna(10000,1),dna(10000,2),dna(n,3)
        q = l+tip+'N'*100+r
        fill = dna(n,44) if unrelated else change(tip,15) if n > 15 else tip
        if unrelated and n == 1:
            fill = change(tip,0)
        fill = fill[:-1] if loss else fill+'AAG'
        donor = l+fill+r
        m = {'guide':member(size=len(donor))}
        g = dict(chr='chr1',start0=len(l)+n,end0=len(l)+n+100,object_id='g')
        rows = [row(1,1,10000+retreat,1,10000,query_length=len(q)),
                row(2,len(q)-9999,len(q),len(donor)-9999,len(donor),query_length=len(q))]
        pool, rejected = s1.build_step1_candidates([g],rows,m,{'guide':donor})
        queries,names = s1.build_validation_queries(pool,{'guide':donor})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'a.paf'
            path.write_text(''.join(paf(name,10000,0,10000,'chr1',len(q),x,x+10000,10000,'10000M',mq=mq)+'\n'
                                    for (name,_),x in zip(queries,[0,len(q)-10000])))
            hits = s1.parse_validation_paf(path,names,'chr1',len(q))
        if rival:
            hits.append(dict(hits[0],tstart=30,tend=10030,mapq=0,line_number=3))
        s1.validate_step1_candidates(pool,hits,m,rejected,input_records={'chr1':q})
        return pool[0]

    def test_tiers_and_destructive_overwrites(self):
        for n in (53,500,3284,4458,5000,15000,20000):
            c = self.patch(n)
            self.assertTrue(c['validation_passed'],c['reason'])
        for n in (20001,79000,311000):
            self.assertEqual(self.patch(n)['reason'],'candidate_validation_excessive_flank_trim')
        for kw in [dict(loss=True),dict(unrelated=True),dict(mq=29),dict(rival=True)]:
            self.assertFalse(self.patch(15000,**kw)['validation_passed'])
        self.assertEqual(s1.PATCH_CUT_POLICY['max_anchor_displacement_bp'],100)

    def test_step1_retreat_requires_clean_conserved_tip_and_bounded_nomination(self):
        self.assertTrue(self.patch(5000,retreat=5000)['validation_passed'])
        for kwargs in [dict(mq=29), dict(unrelated=True), dict(rival=True)]:
            self.assertFalse(self.patch(5000,retreat=5000,**kwargs)['validation_passed'])
        self.assertFalse(self.patch(5001,retreat=5001)['validation_passed'])

    def test_no_short_patch_tip_bypass(self):
        for n in (1,100):
            self.assertTrue(self.patch(n)['validation_passed'])
            self.assertTrue(self.patch(n,unrelated=True)['validation_passed'])
        for n in (101,500,501):
            self.assertTrue(self.patch(n)['validation_passed'])
            self.assertFalse(self.patch(n,unrelated=True)['validation_passed'])

    def test_anchored_edit_distance(self):
        s = dna(5000,71)
        self.assertTrue(homologous(s,s[:50]+'AGT'+s[50:]))
        self.assertTrue(homologous(s,s[:50]+s[60:]+'CG'*5))
        self.assertFalse(homologous(s,dna(5000,91)))


def locus_fixture(sources, ref, placements):
    locus = object.__new__(LocusEvidence)
    locus.sources = sources
    locus.reference = {'C':ref}
    locus.alignments = lambda ds,q: placements[q]
    locus.secondary_limit = lambda ds: 5
    return locus


class GappedProofs(unittest.TestCase):
    def test_collinear_core_hole_foreign_insert_arbitration_and_replay(self):
        from server.tools.lgz_core import reference_locality as rl
        from server.tools.lgz_core.contract.validator import _replay_donor_decision
        from server.tools.lgz_core.donor_assignment_policy import snapshot, LocusAssignmentPolicy, audit_rows
        p,a,b,x = dna(65000,55),dna(3000,301),dna(3000,302),dna(31000,303)
        ref,donor = p+a+dna(31000,999)+b,p+a+x+b
        n = len(donor)
        paths = {'C':[segment(SourceKey('ds','x'),0,3000),gap(),segment(SourceKey('ds','y'),0,3000)]}
        hits = [(0,0,3000,65000,68000,3000,'3000M',60),(1,0,3000,99000,n,3000,'3000M',60)]
        for strand in '+-':
            reverse = strand == '-'
            sources = {('ds','d'):aln.reverse_complement(donor) if reverse else donor,('ds','x'):a,('ds','y'):b}
            (candidate,),_,gaps = Splices().pairs(a,b,donor,hits,compact=True,reverse=reverse)
            doc = snapshot([dict(dataset_name='ds',seq_name='d',assigned_chr_name='C',seq_length_bp=n,
                support_bp=71000,source_orientation=strand,orientation_source='ref_alignment')],{('ds','d'):n},['C','X'])
            def native(lo,hi,target='C'):
                start,end = (n-hi,n-lo) if reverse else (lo,hi)
                return paf('d',n,start,end,target,n if target=='C' else hi-lo,lo if target=='C' else 0,
                           hi if target=='C' else hi-lo,hi-lo,f'{hi-lo}M',strand)
            lines = [native(0,68000),native(99000,n)]
            for foreign in (False,True):
                if foreign:
                    lines.append(native(68000,99000,'X'))
                profile = rl.classify_contig('ds','d',n,[rl.parse_paf_row(line.encode())[2] for line in lines])
                loc = rl.ReferenceLocality(dict(schema=rl.SCHEMA,kernel=rl.KERNEL,axes=['C','X'],contigs=[profile.doc()]))
                policy = LocusAssignmentPolicy(doc,lambda:loc)
                policy.locus = locus_fixture(sources,ref,{'d':list(map(paf_fields,lines))})
                policy.locus.reference['X'] = x
                policy.paths = paths
                guard = policy_fixture.frame(paths,sources,['d'])
                guard.authorization.assignment_policy = policy
                with patch.object(policy.locus,'prove',side_effect=AssertionError('proof-free locality')):
                    c, = s2.arbitrate_refills([dict(candidate)],guard,aln.RejectionTable(s2.REJECTION_FIELDS))
                self.assertEqual(c['assignment_decision']['locality']['reason'],'arm_local_target')
                self.assertNotIn('assignment_anchor_proof',c)
                if not foreign:
                    self.assertEqual(c['outcome'],'accepted')
                    accepted, = audit_rows([c])
                    out = stage_replay.apply_round('run','step2','q1','q2',['C'],paths,{'C':a+'N'*100+b},
                        gaps,[c],{},'0'*64,sources,action='refill')[1]
                    self.assertEqual(out['C'],a+x+b)
                else:
                    self.assertEqual((c['outcome'],c['reason']),('rejected','exclusive_foreign_insert'))
                def replay(row,historical=False):
                    local,_,_ = policy.locality_decision(row,'addition','C')
                    return _replay_donor_decision(row,policy.profiles['ds','d'],local,None,policy.locus,
                                                  self.assertTrue,historical=historical)
                replay(audit_rows([c])[0])
                if foreign:
                    with self.assertRaisesRegex(AssertionError,'donor policy decision'):
                        replay(accepted)
                    replay(accepted,historical=True)

    def test_proof_free_assignment_exclusive_insert_boundaries(self):
        from server.tools.lgz_core.donor_assignment_policy import AssignmentPolicy, snapshot
        n = 30000
        doc = snapshot([dict(dataset_name='ds',seq_name='d',assigned_chr_name='C',seq_length_bp=n,
            support_bp=n,source_orientation='+',orientation_source='ref_alignment')],{('ds','d'):n},['C','X'])
        policy = AssignmentPolicy(doc)
        d = dna(n,77)
        rows = []
        policy.locus = locus_fixture({('ds','d'):d},d,{'d':rows})
        for length,limit in ((24000,5000),(12000,3000)):
            c = dict(chr='C',source_dataset='ds',source_contig='d',orientation='+',source_start=1001,source_end=1000+length)
            for size in (limit-1,limit):
                rows[:] = [paf_fields(paf('d',n,1000,1000+size,'X',size,0,size,size,f'{size}M'))]
                self.assertEqual(policy.check(c,'addition'),'exclusive_foreign_insert' if size == limit else None)
            rows.append(paf_fields(paf('d',n,0,n,'C',n,0,n,n,f'{n}M')))
            self.assertIsNone(policy.check(c,'addition'))

    def test_subfloor_foreign_insert_and_novel_control(self):
        self._foreign_insert(True)

    def test_exact_v1_subfloor_foreign_insert_admission_and_replay(self):
        self._foreign_insert(False)

    def _foreign_insert(self, indel):
        from server.tools.lgz_core.contract.validator import _replay_anchor_proof
        from server.tools.lgz_core import reference_locality as rl
        from server.tools.lgz_core.donor_assignment_policy import snapshot, LocusAssignmentPolicy
        p,a,b,x = dna(65000,55),dna(3000,301),dna(3000,302),dna(31000,303)
        ref,donor = p+a+dna(31000,999)+b,aln.reverse_complement(p)+a+x+b
        left = a[:2750]+'G'+a[2750:] if indel else a
        ops = '2750M1I250M' if indel else '3000M'
        version = 'v2' if indel else 'v1'
        sources = {('ds','d'):donor,('ds','x'):left,('ds','y'):b}
        paths = {'C':[segment(SourceKey('ds','x'),0,len(left)),gap(),segment(SourceKey('ds','y'),0,3000)]}
        n = len(donor)
        hits = [(0,0,len(left),65000,68000,3000,ops,60),(1,0,3000,99000,n,3000,'3000M',60)]
        (candidate,),_,gaps = Splices().pairs(left,b,donor,hits,compact=True)
        doc = snapshot([dict(dataset_name='ds',seq_name='d',assigned_chr_name='C',seq_length_bp=n,
            support_bp=65000,source_orientation='-',orientation_source='ref_alignment')],{('ds','d'):n},['C','X'])
        for foreign in (True,False):
            lines = [paf('d',n,0,65000,'C',n,0,65000,65000,'65000M','-'),
                     paf('d',n,65000,68000,'C',n,65000,68000,3000,'3000M')]
            if foreign:
                lines.append(paf('d',n,68000,99000,'X',31000,0,31000,31000,'31000M'))
            lines.append(paf('d',n,99000,n,'C',n,99000,n,3000,'3000M'))
            profile = rl.classify_contig('ds','d',n,[rl.parse_paf_row(line.encode())[2] for line in lines])
            self.assertEqual(profile.cls,'unique_single_arm')
            self.assertFalse(profile.junctions)
            loc = rl.ReferenceLocality(dict(schema=rl.SCHEMA,kernel=rl.KERNEL,axes=['C','X'],contigs=[profile.doc()]))
            policy = LocusAssignmentPolicy(doc,lambda:loc)
            refs = {'d':list(map(paf_fields,lines)),
                    'x':[paf_fields(paf('x',len(left),0,len(left),'C',n,65000,68000,3000,ops))],
                    'y':[paf_fields(paf('y',3000,0,3000,'C',n,99000,n,3000,'3000M'))]}
            policy.locus = locus_fixture(sources,ref,refs)
            policy.locus.reference['X'] = x
            policy.paths = paths
            guard = policy_fixture.frame(paths,sources,['d'])
            guard.authorization.assignment_policy = policy
            c = dict(candidate)
            reason = guard.try_accept(c)
            if foreign:
                self.assertEqual(c.get('proof_failure'),f'proof_{version}_foreign_insert')
                self.assertNotIn('assignment_anchor_proof',c)
                self.assertEqual(reason,'unlocalized_interval_without_proof')
            else:
                self.assertIsNone(reason)
                self.assertEqual(c['assignment_decision']['reason'],'unlocalized_interval_with_proof')
                bound = c['assignment_anchor_proof']
                self.assertEqual(bound['schema'],'two_discriminating_target_flanks_'+version)
                screen = bound['insert_screen']
                self.assertEqual(screen['interval'],[68000,99000])
                self.assertEqual(screen['exclusive_foreign_bp'],0)
                def replay(record, historical=False):
                    return _replay_anchor_proof(policy.locus,dict(c),'addition',paths['C'],record,self.assertTrue,
                                                historical=historical)
                self.assertTrue(replay(bound))
                legacy = dict(bound)
                del legacy['insert_screen']
                with self.assertRaisesRegex(AssertionError,'insert screen'):
                    replay(legacy)
                with self.assertRaisesRegex(AssertionError,'anchor proof'):
                    replay(dict(bound,insert_screen=dict(screen,rows_sha256='1'*64)))
                c.update(outcome='accepted',validation_passed=True)
                output = stage_replay.apply_round('run','step2','q1','q2',['C'],paths,{'C':left+'N'*100+b},
                    gaps,[c],{},'0'*64,sources,action='refill')[1]
                self.assertEqual(output['C'],left+x+b)
                # A recorded proof cannot survive re-projection with the extra row.
                refs['d'].append(paf_fields(paf('d',n,68000,99000,'X',31000,0,31000,31000,'31000M')))
                with self.assertRaisesRegex(AssertionError,'anchor proof'):
                    replay(bound)
                if not indel:
                    self.assertTrue(replay(legacy,historical=True))
                self.assertIsNone(policy.locus.prove(c,'addition',paths))
                # A target label alone is not competitive. A real collinear
                # copy spanning the same interval removes exclusivity.
                refs['d'].append(paf_fields(paf('d',n,68000,99000,'C',n,68000,99000,31000,'31000M')))
                self.assertIsNone(policy.locus.prove(c,'addition',paths))
                policy.locus.reference['C'] = p+a+x+b
                self.assertIsNotNone(policy.locus.prove(c,'addition',paths))

    def test_v4_terminal_replay_displaced_tip_and_public_cut(self):
        self._terminal_replay(False)

    def test_v4_terminal_replay_rejects_existing_q2_signal(self):
        self._terminal_replay(True)

    def _terminal_replay(self, existing):
        from server.tools.lgz_core.contract.validator import _validate_v4_terminals
        from server.tools.lgz_core.donor_assignment_policy import audit_rows
        from types import SimpleNamespace
        fixture = policy_fixture.TerminalTests()
        s = dna(15000,71)
        if existing:
            s = s[:800]+'TTTAGGG'*10+s[870:]
        tip = fixture.tip+'G'*500
        overlap = s[:71]+'T'+s[71:]
        f = fixture.fixture('5prime',s,tip,tail=500,donor_overlap=overlap)
        c = fixture.validate(f,cigar='71M1I14929M')
        _,m,q2,donor = f
        # The retained placement starts after the 500 displaced bases. Both
        # alleles have the same valid anchor; the proof alone cannot decide.
        n = len(donor)
        refs = {'5prime':[paf_fields(paf('5prime',n,0,n,'C',n,0,n,n,f'{n}M'))],
                'x':[paf_fields(paf('x',15500,500,15500,'C',n,len(tip),n,15000,'71M1D14929M'))]}
        for allele in 'GA':
            locus = locus_fixture({('ds','5prime'):donor,('ds','x'):allele*500+s},donor,refs)
            proof = locus.prove(dict(c),'terminal_addition',{'C':[segment(SourceKey('ds','x'),0,15500)]})
            self.assertEqual(proof.kind,'terminal_unique_anchor_v2')
        cid = c['candidate_id']
        mum,mm = (tel.stable_id('ev-step3-'+kind,cid,22) for kind in ('mummer','minimap'))
        c.update(outcome='accepted',event_id='event',assignment_decision={'tier':0},mummer_evidence_id=mum,
                 minimap_evidence_id=mm)
        edit = dict(operation='replace_terminal',terminal='5prime',q2_cut_after=500,
                    alignment_target_start=501,alignment_target_end=15500,replacement_sequence_sha256=c['used_sequence_sha256'])
        event = dict(event_id='event',object_id='5prime',stage='step3',action='extend_telomere',status='accepted',
            chr='C',edit=edit,evidence_ids=[mum,mm],q_before=dict(version='q2'),q_after=dict(version='q3',start=1,end=len(tip)),
            source=dict(dataset='ds',contig='5prime',start=1,end=len(tip),orientation='+'))
        payload = dict(engine_sha256=tel.STEP3_PROTOCOL_SHA256,tel_donor_set_id='D',rules=fixture.rules,q2_sha256='q2')
        records = {'q2':{'C':q2},'q3':{'C':tip+s}}
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base/'audit').write_text(json.dumps(audit_rows([c])))
            (base/'hits').write_text(f'{len(tip)+1} {len(donor)} 501 15500 15001 15000 99.99 {len(donor)} 15500 r C__5prime\n')
            (base/'paf').write_text(c['terminal_alignment']+'\n')
            shared = dict(status='accepted',target_chr='C',q_version='q2',q_source_sha256='q2',target_start=501,
                target_end=15500,source_dataset='ds',source_contig='5prime',source_start=1,orientation='+')
            params = dict(q2_cut_after=500,q2_displaced_bp=500,max_terminal_displacement=500,
                splice_trials=[dict(outcome='accepted',minimap_line=1,q2_cut_after=500,used_source_start=1,used_source_end=len(tip))])
            evidence = {mum:dict(shared,evidence_id=mum,evidence_type='mummer_telomere_anchor',donor_set_id='D',
                            raw_artifact_relpath='hits',parameters_json=json.dumps(dict(mummer_line=1)),source_end=len(donor)),
                        mm:dict(shared,evidence_id=mm,evidence_type='minimap2_terminal_overlap_validation',
                            raw_artifact_relpath='paf',parameters_json=json.dumps(params),source_end=len(tip),
                            query_sha256=tel.wrapped_fasta_sha256([(cid,donor)]))}
            def replay():
                evidence[mum]['query_sha256'] = tel.wrapped_fasta_sha256([('C__5prime',records['q2']['C'])])
                evidence[mm]['target_sha256'] = tel.wrapped_fasta_sha256([('C__5prime__q2',records['q2']['C'])])
                _validate_v4_terminals(payload,{'event':event},evidence,{('D','r'):m},{'D':{'r':donor}},records,
                    lambda stage,p:base/('audit' if p.endswith('.json') else p),self.assertTrue,{'sources':[]},
                    SimpleNamespace(axes={'C'},locality_active=False))
            if existing:
                self.assertTrue(tel.terminal_signal(q2,'5prime',fixture.rules)['present'])
                with self.assertRaisesRegex(AssertionError,'terminal signal'):
                    replay()
                return
            replay()
            edit['q2_cut_after'] = 499
            with self.assertRaisesRegex(AssertionError,'edit differs'):
                replay()
            edit['q2_cut_after'] = 500
            records['q3']['C'] = change(tip+s,900)
            with self.assertRaisesRegex(AssertionError,'reconstruct Q3'):
                replay()
            records['q3']['C'] = tip+s
            records['q2']['C'] = 'A'*500+s
            with self.assertRaisesRegex(AssertionError,'unsafe terminal splice'):
                replay()
            payload['engine_sha256'] = 'historical'
            replay()

    def test_solanum_minority_97189_indel_and_duplicate_word(self):
        self._solanum(False)

    def test_spread_probes_past_duplicated_first_38_bases(self):
        self._solanum(True)

    def test_locally_eligible_probes_after_eight_mismatches(self):
        self._solanum(False,mutate=True)

    def _solanum(self, duplicate, mutate=False):
        a,b = dna(3000,301),dna(3000,302)
        a = a[:1000]+a[200:231]+a[1031:]
        left = a[:2750]+'G'+a[2750:]
        if mutate:
            for i in range(8):
                left = change(left,15+i*969//7)
        m = 2992 if mutate else 3000
        donor = a+dna(97189,303)+b
        n = len(donor)
        sources = {('ds','d'):donor,('ds','x'):left,('ds','y'):b}
        paths = {'C':[segment(SourceKey('ds','x'),0,3001),gap(),segment(SourceKey('ds','y'),0,3000)]}
        refs = {name:[paf_fields(paf(name,len(seq),0,len(seq),'C',n,lo,hi,m if name=='x' else hi-lo,ops))]
                for name,seq,lo,hi,ops in [('d',donor,0,n,f'{n}M'),('x',left,0,3000,'2750M1I250M'),
                                            ('y',b,n-3000,n,'3000M')]}
        locus = locus_fixture(sources,donor,refs)
        if duplicate:
            locus.reference['X'] = a[:38]
        lines = [paf('flank__g__L',3001,0,3001,'d',n,0,3000,m,'2750M1I250M'),
                 paf('flank__g__R',3000,0,3000,'d',n,n-3000,n,3000,'3000M')]
        c = dict(source_dataset='ds',source_contig='d',source_start=3001,source_end=n-3000,chr='C',
                 input_start=3002,input_end=3101,target_start=3002,target_end=3101,orientation='+',refill_round='round1',anchor_lines=lines)
        proof = locus.prove(c,'addition',paths)
        self.assertIsNotNone(proof,c)
        self.assertEqual(proof.kind,'two_discriminating_target_flanks_v2')
        self.assertEqual(c['assignment_anchor_proof']['flanks'][0]['consumed'],[3000,3001])
        if mutate:
            self.assertEqual(c['assignment_anchor_proof']['flanks'][0]['seeds'][0][:3],[16,16,16])
        self.assertEqual(locus.prove(c,'addition',paths),proof)
        local = dict(status='needs_proof',reason='minority_arm_without_two_flanks',localized=True)
        profile = dict(seq_length=n,targets=[dict(target=t,support_bp=n) for t in ('C','X')])
        self.assertEqual(assess_donor_v2(profile,local,target_chr='C',role='addition',anchor_proof=proof).status,'allowed')
        self.assertEqual(assess_donor(profile,target_chr='C',role='addition',anchor_proof=proof).status,'allowed')
        self.assertEqual(assess_donor(profile,target_chr='C',role='guide',anchor_proof=proof).status,'rejected')
        self.assertIsNone(locus.prove(dict(c,anchor_lines=lines[::-1]),'addition',paths))
        # Same witness in Step 1's inverted query/target convention.
        patch_lines = [paf('validate__g__L',3000,0,3000,'C',6101,0,3001,m,'2750M1D250M'),
                       paf('validate__g__R',3000,0,3000,'C',6101,3101,6101,3000,'3000M')]
        patch_c = dict(c,refill_round='',anchor_lines=patch_lines)
        self.assertEqual(locus.prove(patch_c,'addition',paths).kind,proof.kind)
        # One extra reverse-complement copy removes all global word witnesses.
        second = locus_fixture(sources,donor,refs)
        second.reference['other'] = aln.reverse_complement(a)
        self.assertIsNone(second.prove(c,'addition',paths))
        self.assertEqual(c['proof_failure'],'proof_v2_seed_exhausted')
        refs['x'].append(dict(refs['x'][0],secondary=True))
        locus.secondary_limit = lambda ds: 1
        self.assertIsNone(locus.prove(c,'addition',paths))
        refs['x'].pop()
        refs['x'][0]['mq'] = 255
        self.assertIsNone(locus.prove(c,'addition',paths))

    def test_three_kb_terminal_witness_both_ends(self):
        fixture = policy_fixture.TerminalTests()
        s = dna(15000,71)
        for left in (True, False):
            offset = 71 if left else 14929
            side = '5prime' if left else '3prime'
            overlap = s[:offset]+'T'+s[offset:]
            f = fixture.fixture(side,s,fixture.tip,donor_overlap=overlap)
            c = fixture.validate(f,cigar=f'{offset}M1I{15000-offset}M')
            self.assertEqual(c['outcome'],'candidate')
            donor = f[3]
            n = len(donor)
            d = len(fixture.tip) if left else 0
            placements = {side:[paf_fields(paf(side,n,0,n,'C',n,0,n,n,f'{n}M'))],
                'x':[paf_fields(paf('x',15000,0,15000,'C',n,d,d+15001,15000,f'{offset}M1D{15000-offset}M'))]}
            locus = locus_fixture({('ds',side):donor,('ds','x'):s},donor,placements)
            proof = locus.prove(c,'terminal_addition',{'C':[segment(SourceKey('ds','x'),0,len(s))]})
            self.assertIsNotNone(proof,c.get('proof_failure'))
            self.assertEqual(proof.kind,'terminal_unique_anchor_v2')

    def test_terminal_tip_preservation_and_interrupted_outer_window(self):
        fixture = policy_fixture.TerminalTests()
        for side in ('5prime','3prime'):
            for bases, expected in [(500,'candidate'),(501,'candidate'),(3044,'candidate'),(5000,'candidate'),(5001,'rejected')]:
                tip = fixture.tip+'G'*bases if side=='5prime' else 'G'*bases+fixture.tip
                c = fixture.validate(fixture.fixture(side,dna(15000,91),tip,tail=bases))
                self.assertEqual(c['outcome'],expected)
            c = fixture.validate(fixture.fixture(side,dna(15000,91),fixture.tip+'A'*600,tail=400))
            self.assertEqual(c['reason'],'terminal_displaced_tip_not_conserved')
        self.assertTrue(tel.terminal_signal('C'*3000+fixture.tip,'5prime',fixture.rules)['present'])
        self.assertFalse(tel.terminal_signal('C'*5000+fixture.tip,'5prime',fixture.rules)['present'])
        self.assertFalse(tel.terminal_signal('C'*5000,'5prime',fixture.rules)['present'])

    def test_unused_junction_reextracts_before_mapping(self):
        fixture = policy_fixture.TerminalTests()
        for side in ('5prime','3prime'):
            left = side=='5prime'
            s = dna(42000,7)
            donor = fixture.tip+s if left else s+fixture.tip
            offset = len(fixture.tip) if left else 0
            hit = dict(ref_record='d',ref_min=offset+1,ref_max=offset+len(s),query_min=1,query_max=len(s),
                       ref_aligned=len(s),query_aligned=len(s),orientation='+',identity=1.,line_number=1)
            m = dict(member_id='d',dataset_name='ds',contig_name='d',source_start=1,source_end=len(donor),orientation='+')
            def extract(fences):
                guard = policy_fixture.frame({'C':[segment(SourceKey('ds','x'),0,len(s))]},
                    {('ds','d'):donor,('ds','x'):s},['d'],fences={SourceKey('ds','d'):fences})
                c, = tel.extract_terminal_candidates('C',side,side,[hit],{'d':m},{'d':donor},fixture.rules,
                                                     authorization=guard.authorization)
                return c
            full = extract([])
            bound = extract([(21000,21000)])
            self.assertNotEqual(full['candidate_id'],bound['candidate_id'])
            self.assertEqual(bound['extract_sequence'],donor[:21000] if left else donor[21000:])
            self.assertEqual(bound['anchor_source_interval'],(1,21000) if left else (21001,len(donor)))
            p = 500 if left else len(donor)-500
            self.assertEqual(extract([(p,p)])['candidate_id'],full['candidate_id'])


class TinyGrant(unittest.TestCase):
    def test_cgroup_ceiling_does_not_become_scheduler_grant(self):
        envelopes = [dict(source='cgroup_v2',limit_bytes=128<<20,available_bytes=0)]
        with patch.object(mm,'cgroup_envelopes',return_value=(envelopes,None)), \
             patch.object(job_headroom,'scheduler_headroom',return_value=(None,'unknown',None)), \
             patch.object(job_headroom.scope,'declared_cap',return_value=(None,'')):
            sample = mm.mummer_memory_sample()
        self.assertIsNone(sample.limit)
        self.assertEqual(mm._total_cap(sample),128<<20)
        self.assertIsNone(mm.native_cap_error(sample._replace(cgroup_limit=2<<30),512<<20))

    def test_cache_only_tiny_grant_and_warning_boundary(self):
        from types import SimpleNamespace
        tiny = job_headroom.Sample(0,'donau',1<<30,0,'donau',128<<20)
        gate = mm.MemoryGate(None,1,[10],tiny)
        execution = SimpleNamespace(gate=gate)
        with patch.object(mm,'_warned_caps',set()), contextlib.redirect_stderr(io.StringIO()) as warnings:
            f = mm.MummerExecution.submit_part(execution,1,1,lambda: 'cache hit')
            self.assertEqual(f.result(),'cache hit')
            self.assertFalse(warnings.getvalue())
            f = mm.MummerExecution.submit_part(execution,1,1,mm._require_native_capacity,execution,1,1)
            self.assertRaises(RuntimeError,f.result)
            self.assertIsNotNone(mm.native_cap_error(tiny._replace(limit=256<<20),512<<20))
            self.assertEqual(warnings.getvalue().count('WARNING'),1)

    def test_late_refresh_tiny_cap_probes_cache_first(self):
        from types import SimpleNamespace
        unknown = job_headroom.Sample(None,'unknown',None,None,'unknown')
        gate = mm.MemoryGate(None,1,[1],unknown)
        gate.retry_at = 0
        called = []
        with patch.object(mm,'mummer_memory_sample',return_value=unknown._replace(limit=128<<20,own_source='donau')):
            future = mm.MummerExecution.submit_part(SimpleNamespace(gate=gate),1,1,
                lambda: called.append('hit') or 'cache hit')
            self.assertEqual(future.result(timeout=2),'cache hit')
        self.assertEqual(called,['hit'])
        self.assertIsNone(gate.failure)

    def test_queued_cache_hit_and_fenced_miss_after_cap_discovery(self):
        from concurrent.futures import ThreadPoolExecutor
        from types import SimpleNamespace
        unknown = job_headroom.Sample(None,'unknown',None,None,'unknown')
        with ThreadPoolExecutor(1) as pool, patch.object(mm,'_warned_caps',set()), contextlib.redirect_stderr(io.StringIO()):
            gate = mm.MemoryGate(pool,1,[1],unknown)
            gate.probing = True
            execution = SimpleNamespace(gate=gate)
            hit = mm.MummerExecution.submit_part(execution,1,1,lambda: 'cache hit')
            miss = mm.MummerExecution.submit_part(execution,1,1,mm._require_native_capacity,execution,1,1)
            self.assertEqual(len(gate.pending),2)
            with gate.lock:
                gate.probing = False
                gate._set_sample(unknown._replace(limit=128<<20,own_source='donau'))
                gate.dispatch()
            self.assertEqual(hit.result(timeout=2),'cache hit')
            with self.assertRaisesRegex(RuntimeError,'cannot fit uncached work'):
                miss.result(timeout=2)
            self.assertFalse(gate.running)

    def test_verified_donau_128_no_native_dispatch(self):
        node = socket.gethostname()
        job = dict(jobId='123', state='RUNNING', taskExecNodesCount=1, taskExecNodes=node, user=getpass.getuser(),
                   resGroups=[dict(resAlloc=dict(cpu=4,mem=128), resLimit=dict(mem=163840))])
        with patch.object(job_headroom.resources,'_donau_job_id',return_value='123'), \
             patch.object(job_headroom.subprocess,'check_output',return_value=json.dumps({'data':{'successData':[job]}})), \
             patch.object(job_headroom.scope,'declared_cap',return_value=(None,'')):
            sample = job_headroom.sample([], 'unknown')
        self.assertEqual(sample.limit,128<<20)
        errors = io.StringIO()
        with patch.object(mm,'_warned_caps',set()), contextlib.redirect_stderr(errors):
            gate = mm.MemoryGate(None,1,[1],sample)
            for _ in range(2):
                f = gate.submit(1,1,None,())
                with self.assertRaisesRegex(RuntimeError,'128 MiB.*resAlloc.mem=128 resLimit.mem=163840.*mem='):
                    f.result(timeout=1)
            self.assertIsNotNone(mm.native_cap_error(sample,512<<20))
        self.assertEqual(errors.getvalue().count('WARNING'),1)
        for limit in [None,2<<30]:
            self.assertIsNone(mm.native_cap_error(sample._replace(limit=limit,bound=0,own=0),512<<20))

    def test_extra_copy_ignores_single_ssr_seed_but_catches_tandem_copy(self):
        from server.tools.lgz_core import splice
        # A unique 10 kb flank carrying a 40 bp poly-A microsatellite repeated 80x
        # across the 110 kb window must not falsely trigger extra_copy().
        anchor = dna(4980, 311) + 'A' * 40 + dna(4980, 312)
        flanks_l = ''.join(dna(600, 400 + i) + 'A' * 40 for i in range(40))
        flanks_r = ''.join(dna(600, 500 + i) + 'A' * 40 for i in range(40))
        window = flanks_l + anchor + flanks_r
        self.assertFalse(splice.extra_copy(anchor, window, (len(flanks_l),)))
        # Real tandem duplicate with a single masked base is still caught.
        rival = anchor[:4600] + 'N' + anchor[4601:]
        window_dup = flanks_l + anchor + dna(1000, 313) + rival + flanks_r
        self.assertTrue(splice.extra_copy(anchor, window_dup, (len(flanks_l),)))

    def test_overlap_global_rival_scoped_to_same_dataset(self):
        from server.tools.lgz_core import stage_alignment as sa
        # Independent donor assemblies carrying the exact same single-copy locus
        # must not set global_rival=True against each other; a second locus inside
        # the same dataset still sets global_rival=True.
        obs = [
            dict(side='L_all', target='ds1_c1', strand='+', qlen=10000, qstart=0, qend=10000, tstart=1000, tend=11000, block_length=10000, identity=0.999),
            dict(side='L_all', target='ds2_c1', strand='+', qlen=10000, qstart=0, qend=10000, tstart=5000, tend=15000, block_length=10000, identity=0.999),
        ]
        rows = [dict(obs[0], side='L'), dict(obs[1], side='L')]
        sa._competition(rows, obs, {'ds1_c1': 'DS1', 'ds2_c1': 'DS2'})
        self.assertFalse(rows[0]['global_rival'])
        self.assertFalse(rows[1]['global_rival'])
        obs_dup = obs + [dict(side='L_all', target='ds1_c2', strand='+', qlen=10000, qstart=0, qend=10000, tstart=9000, tend=19000, block_length=10000, identity=0.999)]
        rows_dup = [dict(obs[0], side='L'), dict(obs[1], side='L')]
        sa._competition(rows_dup, obs_dup, {'ds1_c1': 'DS1', 'ds1_c2': 'DS1', 'ds2_c1': 'DS2'})
        self.assertTrue(rows_dup[0]['global_rival'])
        self.assertFalse(rows_dup[1]['global_rival'])

    def test_step3_allows_short_raw_tip_under_100bp_while_rejecting_400bp(self):
        fixture = policy_fixture.TerminalTests()
        for side in ('5prime', '3prime'):
            # 28 bp unpolished/poly-A contig-end artifact on a clean 15 kb anchor passes
            c_short = fixture.validate(fixture.fixture(side, dna(15000, 93), fixture.tip + 'C' * 600 if side == '5prime' else 'C' * 600 + fixture.tip, tail=28))
            self.assertEqual(c_short['outcome'], 'candidate')
            # 400 bp non-homologous displaced sequence still fails conservation
            c_long = fixture.validate(fixture.fixture(side, dna(15000, 93), fixture.tip + 'C' * 600 if side == '5prime' else 'C' * 600 + fixture.tip, tail=400))
            self.assertEqual(c_long['reason'], 'terminal_displaced_tip_not_conserved')
