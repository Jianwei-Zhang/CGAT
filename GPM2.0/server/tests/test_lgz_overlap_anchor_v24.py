"""Small, isolated sequence and sealed-pair fixtures; no external aligners."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from server.tests.test_lgz_fill_recovery import change, member, paf
from server.tests.test_q0_admission import dna
from server.tests.test_source_intervals import gap, segment
from server.tests.test_w1b_step2_step3_policy_safety import frame
from server.tools.lgz_core import stage_alignment as aln, stage_replay, step2_engine as engine
from server.tools.lgz_core.contract.validator import _validate_v3_refills
from server.tools.lgz_core.q0_sources import SourceKey
from server.tools.lgz_core.stage_io import q_rows_for_paths


def source(name, length):
    return dict(segment(SourceKey('Q', name), 0, length), source_card_key=name)


class AnchorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def locus(self, left, right, width=10000):
        self.width = width
        self.work = {'C': left+'N'*100+right}
        self.paths = {'C': [source('x', len(left)), gap(), source('y', len(right))]}
        self.sources = {('Q','x'): left, ('Q','y'): right}
        self.flanks, self.gaps, self.mapping = aln.build_flanks('q1_corrected_round1', ['C'], self.work,
                                                               width=width, paths=self.paths)
        self.obj = self.gaps[0]['object_id']
        self.lines, self.donors, self.members = [], {}, {}

    def pair(self, ds, donor, lcut, rcut, *, trim=0, reverse=False):
        t = f't{len(self.donors)}'
        n = len(donor)
        self.donors[t] = self.sources[ds,t] = aln.reverse_complement(donor) if reverse else donor
        self.members[t] = dict(member(ds,t,n), member_id=t, fasta_record_name=t)
        for side, (name, seq) in enumerate(self.flanks):
            k = len(seq) if side else len(seq)-trim
            a = rcut if side else lcut-k
            m = sum(u==v for u,v in zip(seq[:k], donor[a:a+k]))
            c = n-a-k if reverse else a
            self.lines.append(paf(name,len(seq),0,k,t,n,c,c+k,m,f'{k}M','-' if reverse else '+'))

    def build(self, assay=None, *, compact=True, guided=True, assignment=None):
        self.base = self.root/'refill/round1'
        if self.width != 10000:
            self.base /= f'wide_{self.width}'
        self.base /= 'by_chr/C'
        self.base.mkdir(parents=True, exist_ok=True)
        self.raw = self.base/'result.paf'
        self.raw.write_text('\n'.join(self.lines)+'\n')
        table = aln.RejectionTable(engine.REJECTION_FIELDS, compact=compact)
        self.stats = {}
        rows, _ = aln.build_candidates('step2', aln.iter_paf(self.raw, self.mapping, {t: len(s) for t,s in self.donors.items()}),
            self.gaps, self.members, self.donors, refill_queries=dict(self.flanks), working_records=self.work,
            working_paths=self.paths if guided else None, assignment_policy=assignment, flank_width=self.width, reads_assay=assay,
            rejection_table=table, paf_bindings={'C':{}}, diagnostics=self.stats)
        self.failures = [r['reason'] for r in table]
        self.assertEqual(len(table), len(self.failures))
        for row in rows:
            engine._initialize_refill(row, 'round1', set())
        return rows

    def replay(self, c, *, assay=None, tamper=None, assignment=None):
        c = dict(c, outcome='accepted', validation_passed=True, evidence_id='eid')
        _, outputs, events, _, _ = stage_replay.apply_round('run','step2','q1','q2',['C'],self.paths,self.work,
            self.gaps,[c],{},'0'*64,self.sources,action='refill')
        event, = events
        event['corrected_object_id'] = self.obj
        aln.write_fasta(self.base/'flanks.fa', self.flanks)
        projection = engine.write_refill_projection(self.base,'C',self.work['C'],
            q_rows_for_paths('q1_corrected',['C'],self.paths),self.flanks,self.mapping)
        recipe = dict(admission=aln.REFILL_ADMISSION, ranking=aln.REFILL_RANKING,
                      reanchor=aln.REANCHOR_POLICY, max_fill_length=1000000)
        params = dict(recipe,anchor_source_interval=c['anchor_source_interval'],
            flank_projection_relpath=str(projection),flank_projection_sha256=engine.sha256_file(projection),
            overlap_bp=c['overlap_bp'],flush_required=False,paf_lines=[c['left_line'],c['right_line']],
            working_query_space='q1_after_mummer_corrections')
        params.update({k: c[k] for k in ('guide_overlap','trim_proof','flank_width') if k in c})
        if tamper:
            params.update(tamper)
        record = dict(evidence_type='corrected_gap_flank_refill',donor_set_id='D',
                      raw_artifact_relpath=str(self.raw),parameters_json=json.dumps(params))
        _validate_v3_refills(dict(refill_parameters=recipe,reads_flank_trims=aln.assay_trims(assay)),
            {'e':event},{'eid':record},{('D',t):m for t,m in self.members.items()},
            {'D':self.donors},self.sources,lambda stage,p:Path(p),self.assertTrue,publication=True,
            assignment=assignment, step2_reads_assay=assay)
        return outputs['C']

    def test_long_snp_requires_independent_votes_and_replays_right_copy(self):
        a, z, b = dna(4000,1), dna(74104,2), dna(4000,3)
        x = change(z,60006)
        self.locus(a+x, z+b)
        self.paths['C'][0]['dataset_name'] = 'Q-left'
        self.sources['Q-left', 'x'] = self.sources.pop(('Q', 'x'))
        self.pair('ds', a+z+b, len(a+z), len(a), reverse=True)
        c, = self.build()
        self.assertEqual(c['guide_overlap']['snp_votes'], [[60006, z[60006], ['Q', 'ds']]])
        self.assertEqual(self.replay(c), a+z+b)
        self.pair('ds', a+z+b, len(a+z), len(a))
        self.assertEqual(len(self.build()), 2)
        self.pair('other', a+z+b, len(a+z), len(a))
        self.assertFalse(self.build(guided=False))
        rows = self.build()
        self.assertEqual(len(rows), 3)
        self.assertEqual(aln.REFILL_ADMISSION['max_overlap_bp'], 50000)
        self.assertEqual(rows[0]['guide_overlap']['retained_copy'], 'right')
        self.assertEqual(self.replay(rows[0]), a+z+b)
        with self.assertRaisesRegex(AssertionError, 'unsafe refill'):
            self.replay(rows[0], tamper={'guide_overlap': None})
        self.pair('dissent', a+x+b, len(a+z), len(a))
        self.assertFalse(self.build())
        third = next(base for base in 'ACGT' if base not in (z[60006], x[60006]))
        self.sources['dissent', 't3'] = self.donors['t3'] = a+z[:60006]+third+z[60007:]+b
        self.assertFalse(self.build())

    def test_exact_guide_discriminates_distant_offset_and_respects_occupancy(self):
        a, z, b = dna(4000,6), dna(18322,7), dna(4000,8)
        self.locus(a+z, z+b)
        donor = a+z+b+dna(60000,12)+z[:10000]
        self.pair('ds', donor, len(a+z), len(a))
        name = self.flanks[1][0]
        self.lines.append(paf(name,10000,0,10000,'t0',len(donor),len(donor)-10000,len(donor),10000,'10000M'))
        c = next(c for c in self.build() if c['overlap_bp'])
        self.assertEqual(self.replay(c), a+z+b)
        guard = frame(self.paths, self.sources, ['t0'])
        self.assertFalse(guard.try_accept(dict(c)))
        guard = frame(self.paths, self.sources, ['t0'])
        guard.targets['C'].append((c['input_end'],c['input_end']+1))
        self.assertEqual(guard.try_accept(dict(c)), 'refill_retained_context_conflict')
        self.assertFalse(self.build(guided=False))

    def test_long_overlap_requires_both_unique_arms_and_continuity(self):
        a, z, b = dna(4000,41), dna(51000,42), dna(4000,43)
        for donor in (a+z+b+a[-2000:], a+z+b+aln.reverse_complement(b[:2000]),
                      a+z[:25000]+'A'*200+z[25200:]+b, dna(4000,44)+z+b):
            self.locus(a+z, z+b)
            self.pair('ds', donor, len(a+z), len(a))
            self.assertFalse(self.build())
        self.locus(a+z, z+b)
        self.pair('Q', a+z+b, len(a+z), len(a))
        self.assertFalse(self.build())

    def test_satellite_and_dense_array_never_rescued(self):
        a, b = dna(4000,4), dna(4000,5)
        z = dna(1000,6)*52
        self.locus(a+z, z+b)
        self.pair('ds',a+z+b,len(a+z),len(a))
        self.assertFalse(self.build())
        self.locus(a+dna(200,23), b)
        for _ in range(16):
            self.pair('ds',a+'G'*100+b,len(a),len(a)+100,trim=200)
        self.assertFalse(self.build(self.assay(200)))
        self.assertTrue(self.stats[self.obj]['dense_array'])

    def assay(self, n):
        return dict(schema='lgz_reads_assay_v1', reads_present=True,
                    flank_trims={self.obj:dict(L=n,R=0,evidence={'spans':3})})

    def test_reads_exemption_is_bounded_to_side_object_and_peak(self):
        a,b = dna(8000,15), dna(8000,16)
        self.locus(a+dna(190,17), b)
        self.pair('ds',a+'T'*100+b,len(a),len(a)+100,trim=190)
        for override in (None,self.assay(160),self.assay(211),dict(self.assay(190), reads_present=False)):
            self.assertFalse(self.build(override))
            self.assertIn('refill_unverified_flank_loss',self.failures)
        for peak in (170, 188, 190, 210):
            c, = self.build(self.assay(peak))
            proof = c['trim_proof']['L']
            self.assertEqual((proof['trim'], proof.get('reads_peak', 190)), (190, peak))
            self.assertEqual(self.replay(c,assay=self.assay(peak)),a+'T'*100+b)
        with self.assertRaisesRegex(AssertionError,'unsafe refill'):
            self.replay(c, assay=self.assay(160))
        with self.assertRaisesRegex(AssertionError,'inconsistent Step2 reads trims'):
            self.replay(c, assay=dict(self.assay(160), reads_flank_trims=aln.assay_trims(self.assay(210))))
        with self.assertRaisesRegex(AssertionError,'unsafe refill'):
            self.replay(c)

    def test_clip_consensus_independence_slop_and_anchor(self):
        for ds, delta, n, expected in [('ds',0,5000,False),('B',21,5000,False),('B',20,5000,True),('B',0,2999,False)]:
            a,b = dna(n,18), dna(5000,19)
            self.locus(a+dna(190,20), b)
            self.pair('ds',a+'C'*80+b,n,n+80,trim=190)
            self.pair(ds,a[:n-delta]+'C'*80+b,n-delta,n-delta+80,trim=190+delta)
            rows = self.build()
            self.assertEqual(bool(rows), expected)
            if rows:
                self.assertEqual(rows[0]['trim_proof']['L']['datasets'], ['B','ds'])
                self.assertEqual(self.replay(rows[0]), a+'C'*80+b)

    def test_near_cut_not_extrapolated_and_invalid_hits_excluded(self):
        l = dict(side='L',target='d',strand='+',qlen=5000,qstart=0,qend=5000,tstart=0,tend=5000,
                 block_length=5000,identity=1.,trim=0)
        r = dict(l, side='R',tstart=6000,tend=11000)
        aln._competition([l],[l]); aln._competition([r],[r,dict(r,tstart=106000,tend=111000)])
        self.locus(dna(5000,1),dna(5000,2))
        policy = SimpleNamespace(locus=SimpleNamespace(alignments=lambda ds,name: hits.get(name, [])), profiles={})
        for delta, flags, expected in [(21,{},21),(200,{},200),(201,{},None),(21,{'secondary':True},None),
                                       (21,{'mq':255},None),(21,{'window':True},None)]:
            x = dict(t='C',strand='+',secondary=False,window=False,mq=60,a=0,b=5000-delta,c=0,ops=[(5000-delta,'M')])
            hits = {'x': [dict(x,**flags)], 'y': [dict(x,b=5000,c=6000,ops=[(5000,'M')],mq=13)]}
            args = l,r,self.gaps[0],member('ds','d',111000),5000,6000,[0,0],policy,self.paths['C'],500000
            self.assertEqual(aln.refill_consistency(*args),expected)
            self.assertIsNone(aln.refill_consistency(*args,near_cut=False))

    def test_wider_pass_clips_components_and_replays(self):
        a,b = dna(32000,81),dna(53000,82)
        self.locus(a,b,50000)
        self.assertEqual([len(q) for _,q in self.flanks],[32000,50000])
        self.pair('ds',a+'A'*150+b,len(a),len(a)+150)
        c, = self.build()
        self.assertEqual(self.replay(c), a+'A'*150+b)
        self.paths['C'][:1] = [source('v',20000),source('x',12000)]
        flanks,_,_ = aln.build_flanks('q1_corrected_round1',['C'],self.work,width=25000,paths=self.paths)
        self.assertEqual([len(q) for _,q in flanks],[12000,25000])
        self.locus(a,b,25000)
        self.pair('ds',a[:-5001]+'A'*150+b,len(a)-5001,len(a)-5001+150,trim=5001)
        self.assertFalse(self.build(self.assay(5001)))
        self.assertIn('refill_excessive_flank_trim', self.failures)

    def test_spool_retries_only_until_first_eligible_width(self):
        a,b = dna(52000,101),dna(52000,102)
        self.locus(a,b,50000)
        self.pair('ds',a+'C'*150+b,len(a),len(a)+150)
        donor = dict(donor_set_id='D',fasta_relpath='target.fa',fasta_sha256='0'*64)
        members = list(self.members.values())
        fragments = [dict(member_id='t0',fragment_id='f',fragment_start=1,fragment_end=len(self.donors['t0']))]
        spool = engine.RefillSpool(self.root,members,fragments)
        guard = frame(self.paths,self.sources,['t0'])
        widths = []

        def mapping(root, directory, rel, name, suffix, width, *args):
            widths.append(width)
            binding = dict(raw_relpath=f'{name}{suffix}/result.paf',raw_sha256='0'*64,
                           query_relpath='q',query_sha256='0'*64,flank_projection_relpath='p',
                           flank_projection_sha256='0'*64)
            if width == 50000:
                raw = self.root/'test.paf'
                raw.write_text('\n'.join(self.lines)+'\n')
                return aln.iter_paf(raw, self.mapping, {'t0': len(self.donors['t0'])}), {'C':binding}
            return [], {'C':binding}

        def origins(gaps):
            for g in gaps:
                g['origin'] = dict(q1_start=g['start0']+1,q1_end=g['end0'])

        with patch.object(engine,'_map_refill_pass',side_effect=mapping):
            gaps, _, bindings, table = engine.run_refill_alignment(self.root,self.root,'stage','sha',['C'],
                self.work,[],donor,members,{},1,resolve_origins=origins,loaded_donor_records=self.donors,
                working_paths=self.paths,candidate_sink=spool)
        self.assertEqual(widths,[10000,25000,50000])
        rows, evidence = engine._compact_round(spool,gaps,guard,table,self.root,'round1','run',self.donors,
            bindings,dict(reanchor=aln.REANCHOR_POLICY),donor,dict(version='test'),'0'*64)
        self.assertEqual(rows[0]['outcome'],'accepted')
        self.assertEqual(evidence[0]['raw_artifact_relpath'],'round1/wide_50000/result.paf')
        stats = json.loads((self.root/'refill/round1/anchor_attempts.json').read_text())
        self.assertEqual(stats['10000'][self.obj]['status'],'no_span')
        self.assertEqual(stats['50000'][self.obj]['status'],'eligible')

    def test_273kb_guide_cannot_consume_neighboring_positive_interval(self):
        a,z,b = dna(4000,91),dna(273184,92),dna(5000,93)
        self.locus(a+z,z+b)
        self.pair('ds',a+z+b,len(a+z),len(a))
        c, = self.build()
        tail = dna(4000,94)
        self.paths['C'].extend([gap(),source('next',len(tail))])
        self.sources['Q','next'] = tail
        neighbor = len(self.work['C'])+1
        other = dict(c, candidate_id='positive', object_id='next', target_start=neighbor,target_end=neighbor+99,
                     input_start=neighbor,input_end=neighbor+99,trim_left=0,trim_right=0,overlap_bp=0,
                     source_start=10001,source_end=11000,fill_length=1000,copy_spans=[0,0])
        other.pop('guide_overlap')
        guard = frame(self.paths,self.sources,['t0'])
        engine.arbitrate_refills([c,other],guard,aln.RejectionTable(engine.REJECTION_FIELDS))
        self.assertEqual(other['outcome'],'accepted')
        self.assertEqual(c['outcome'],'conflicted')
        self.assertEqual(len(guard.targets['C']),1)

    def test_three_way_unequal_copy_lengths_and_private_guide_allele(self):
        a,z,b = dna(4000,51),dna(29237,52),dna(4000,53)
        x = z[:13000]+'GG'+z[13000:]
        self.locus(a+x,z+b)
        self.pair('ds',a+z+b,len(a+z),len(a))
        c, = self.build()
        self.assertEqual(c['guide_overlap']['copy_spans'],[29239,29237])
        self.assertEqual(self.replay(c),a+z+b)
        self.locus(a+x,z+b)
        self.pair('ds',a+change(z,15000)+b,len(a+z),len(a))
        self.assertFalse(self.build())

    def test_clip_confirmation_does_not_relax_other_tip_or_flush_guard(self):
        a,b = dna(6000,201),dna(6000,202)
        self.locus(a+dna(300,203), b)
        self.pair('ds',a+'A'*100+b,len(a),len(a)+100,trim=300)
        self.gaps[0]['crossing_alignment'] = True
        self.assertFalse(self.build(self.assay(300)))
        self.assertIn('refill_nonflush_crossing_gap',self.failures)
        self.gaps[0]['crossing_alignment'] = False
        assay = self.assay(300)
        assay['flank_trims'][self.obj] = {'R':300}
        self.assertFalse(self.build(assay))
        assay['flank_trims'] = {'other':{'L':300}}
        self.assertFalse(self.build(assay))
