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
        from server.tools.lgz_core.contract.step1_ledger import historical_splice_policy, current_decision_policy
        from server.tools.lgz_core.repair_common import LEGACY_PATCH_CUT_POLICY
        old = dict(validation_parameters=dict(cut_policy=LEGACY_PATCH_CUT_POLICY),
                   refill_parameters=dict(admission=aln.LEGACY_REFILL_ADMISSION,
                                          ranking='tier_identity_per_mille_displacement_unique_live_locus_v2'))
        for stage in ('step1','step2'):
            self.assertTrue(historical_splice_policy(stage,{'fingerprint_payload':old}))
            self.assertFalse(current_decision_policy(stage,old))

    def test_local_duplicate_cannot_bypass_unique_q0_stub(self):
        # A single donor hit cannot discriminate two nearby working copies.
        dup, stub, right = dna(12000,8111),dna(128,8102),dna(10000,8103)
        left = change(dup,8011)+dna(150,8114)+dup+stub
        donor = dup+dna(550,4104)+right
        hits = [(0,0,9872,2128,12000,9872,'9872M',0),(1,0,10000,12550,22550,10000,'10000M',0)]
        rows, reasons, _ = self.pairs(left,right,donor,hits,compact=True)
        self.assertFalse(rows)
        self.assertEqual(reasons,['refill_ambiguous_rival_locus'])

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

    def test_sealed_overlap_replay_rejects_relocated_cuts(self):
        from server.tools.lgz_core.contract.validator import _validate_v3_refills
        from server.tools.lgz_core.stage_io import q_rows_for_paths
        k = 2700
        ((c,),_,_),l,r,d = self.overlap(dna(k,12))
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
            def replay():
                _validate_v3_refills({'refill_parameters':recipe},{'e':event},{'eid':record},{('D','d'):m},
                                     {'D':{'d':d}},sources,lambda stage,p:Path(p),self.assertTrue)
            replay()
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
    def patch(self,n,*,mq=60,loss=False,unrelated=False,rival=False):
        l,r,tip = dna(10000,1),dna(10000,2),dna(n,3)
        q = l+tip+'N'*100+r
        fill = dna(n,44) if unrelated else change(tip,15)
        fill = fill[:-1] if loss else fill+'AAG'
        donor = l+fill+r
        m = {'guide':member(size=len(donor))}
        g = dict(chr='chr1',start0=len(l)+n,end0=len(l)+n+100,object_id='g')
        rows = [row(1,1,10000,1,10000,query_length=len(q)),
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
    def test_solanum_minority_97189_indel_and_duplicate_word(self):
        a,b = dna(3000,301),dna(3000,302)
        a = a[:1000]+a[200:231]+a[1031:]
        left = a[:2750]+'G'+a[2750:]
        donor = a+dna(97189,303)+b
        n = len(donor)
        sources = {('ds','d'):donor,('ds','x'):left,('ds','y'):b}
        paths = {'C':[segment(SourceKey('ds','x'),0,3001),gap(),segment(SourceKey('ds','y'),0,3000)]}
        refs = {name:[paf_fields(paf(name,len(seq),0,len(seq),'C',n,lo,hi,hi-lo,ops))]
                for name,seq,lo,hi,ops in [('d',donor,0,n,f'{n}M'),('x',left,0,3000,'2750M1I250M'),
                                            ('y',b,n-3000,n,'3000M')]}
        locus = locus_fixture(sources,donor,refs)
        lines = [paf('flank__g__L',3001,0,3001,'d',n,0,3000,3000,'2750M1I250M'),
                 paf('flank__g__R',3000,0,3000,'d',n,n-3000,n,3000,'3000M')]
        c = dict(source_dataset='ds',source_contig='d',source_start=3001,source_end=n-3000,chr='C',
                 input_start=3002,input_end=3101,target_start=3002,target_end=3101,orientation='+',refill_round='round1',anchor_lines=lines)
        proof = locus.prove(c,'addition',paths)
        self.assertIsNotNone(proof,c)
        self.assertEqual(proof.kind,'two_discriminating_target_flanks_v2')
        self.assertEqual(c['assignment_anchor_proof']['flanks'][0]['consumed'],[3000,3001])
        self.assertEqual(locus.prove(c,'addition',paths),proof)
        local = dict(status='needs_proof',reason='minority_arm_without_two_flanks',localized=True)
        profile = dict(seq_length=n,targets=[dict(target=t,support_bp=n) for t in ('C','X')])
        self.assertEqual(assess_donor_v2(profile,local,target_chr='C',role='addition',anchor_proof=proof).status,'allowed')
        self.assertEqual(assess_donor(profile,target_chr='C',role='addition',anchor_proof=proof).status,'allowed')
        self.assertEqual(assess_donor(profile,target_chr='C',role='guide',anchor_proof=proof).status,'rejected')
        self.assertIsNone(locus.prove(dict(c,anchor_lines=lines[::-1]),'addition',paths))
        # Same witness in Step 1's inverted query/target convention.
        patch_lines = [paf('validate__g__L',3000,0,3000,'C',6101,0,3001,3000,'2750M1D250M'),
                       paf('validate__g__R',3000,0,3000,'C',6101,3101,6101,3000,'3000M')]
        patch_c = dict(c,refill_round='',anchor_lines=patch_lines)
        self.assertEqual(locus.prove(patch_c,'addition',paths).kind,proof.kind)
        # One extra reverse-complement copy removes all global word witnesses.
        second = locus_fixture(sources,donor,refs)
        second.reference['other'] = aln.reverse_complement(a)
        self.assertIsNone(second.prove(c,'addition',paths))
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
            for bases, expected in [(500,'candidate'),(501,'rejected')]:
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
