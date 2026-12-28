"""Small synthetic loci, not a replay of the seven assemblies."""
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from server.tests import test_lgz_fill_recovery as fixture
from server.tests.test_q0_admission import dna
from server.tests.test_source_intervals import gap, segment
from server.tests.test_w1b_step2_step3_policy_safety import frame
from server.tools.lgz_core import stage_alignment as aln, step2_engine as engine
from server.tools.lgz_core.donor_assignment_policy import AssignmentPolicy, snapshot
from server.tools.lgz_core.q0_sources import SourceKey
from server.tools.lgz_core.splice import continuous_overlap
from server.tools.lgz_core.structural_support import paf_fields, verify_dovetail


def source(name, n):
    return segment(SourceKey('ds', name), 0, n)


def placement(name, length, start, total):
    return paf_fields(fixture.paf(name, length, 0, length, 'C', total, start, start+length,
                                  length, f'{length}M'))


class Recovery(unittest.TestCase):
    def test_all_windows_charge_gaps(self):
        seq = dna(50000, 627)
        noisy = ''.join(seq[i:i+150] + 'T' + seq[i+150:i+250] for i in range(0, len(seq), 250))
        self.assertTrue(continuous_overlap(noisy, seq[:501]+seq[503:], seq))
        for n in (51, 101, 1450):
            self.assertFalse(continuous_overlap(seq, seq[:13000]+seq[13000+n:], seq))
            self.assertFalse(continuous_overlap(seq[:13000]+'C'*n+seq[13000:], seq, seq))
        self.assertFalse(continuous_overlap(seq, seq, ''.join('T'+seq[i:i+12] for i in range(0,len(seq),12))))

    def test_indels_outside_flank_queries_replay_both_strands(self):
        u, a, b = dna(30000, 62), dna(6000, 63), dna(6000, 64)
        left, right = a+u[:14000]+'G'+u[14000:], u[:16000]+u[16002:]+b
        donor = a+u+b
        hits = [(0,0,10000,26000,36000,10000,'10000M',0),(1,0,10000,6000,16000,10000,'10000M',0)]
        splices = fixture.Splices()
        for reverse in (False, True):
            rows, rejected, _ = splices.pairs(left, right, donor, hits, reverse=reverse, compact=True)
            self.assertFalse(rejected)
            c, = rows
            self.assertEqual((c['trim_left'], c['trim_right']), (30001, 29998))
            splices._replay_pair(c, left, right, aln.reverse_complement(donor) if reverse else donor)

    def test_single_flush_pair_does_not_rescue_tandem_rDNA(self):
        a, b = dna(3000, 711)*3, dna(9000, 712)
        hits = [(0,0,9000,0,9000,9000,'9000M',0),(1,0,9000,9100,18100,9000,'9000M',0)]
        rows, reasons, _ = fixture.Splices().pairs(a,b,a+'G'*100+b,hits,compact=True)
        self.assertFalse(rows)
        self.assertEqual(reasons, ['refill_ambiguous_rival_locus'])

    def test_distant_copy_requires_reference_only_for_an_alternative_pair(self):
        left = dict(side='L', target='d', strand='+', qlen=5000, qstart=0, qend=5000,
                    tstart=0, tend=5000, block_length=5000, identity=1., trim=0, tlen=50000000)
        right = dict(left, side='R', tstart=5200, tend=10200)
        def competitor(hit, shift):
            alternate = dict(hit, tstart=hit['tstart']+shift, tend=hit['tend']+shift)
            aln._competition([hit], [hit, alternate])
        competitor(left, 20000000)
        self.assertFalse(left['rival'])
        aln._competition([right], [right])
        args = left, right, dict(chr='C',start0=5000,end0=5100), source('d',50000000), 5000,5200,[0,0]
        self.assertIsNotNone(aln.refill_consistency(*args, None, None, 1000000))
        competitor(right, 20000000)
        self.assertIsNone(aln.refill_consistency(*args, None, None, 1000000))
        refs = {q:[placement(q,n,start,50000000)] for q,n,start in
                [('d',50000000,0),('x',5000,0),('y',5000,5200)]}
        locus = fixture.locus_fixture({}, '', refs)
        path = [source('x',5000),gap(),source('y',5000)]
        self.assertEqual(aln.refill_consistency(*args, SimpleNamespace(locus=locus), path, 1000000), 0)
        competitor(left, 9660)
        self.assertTrue(left['rival'])

    def test_zero_mapq_diploid_same_dataset_and_multi_assembly(self):
        a, u, b = dna(6000, 31), dna(2000, 32), dna(6000, 33)
        for overlap in (False, True):
            x, y = (a+u, u+b) if overlap else (a, b)
            donor = a+u+b
            sources = {('ds','x'):x, ('ds','y'):y, ('ds','h1'):donor, ('ds','h2'):donor, ('other','h3'):donor}
            paths = {'C':[source('x',len(x)),gap(),source('y',len(y))]}
            members = {name:dict(source(name,len(donor)), member_id=name, dataset_name=ds)
                       for ds,name in sources if name.startswith('h')}
            policy = AssignmentPolicy(snapshot([dict(dataset_name=ds, seq_name=q, assigned_chr_name='C',
                seq_length_bp=len(seq),support_bp=len(seq),source_orientation='+',orientation_source='ref_alignment')
                for (ds,q),seq in sources.items()], {k:len(v) for k,v in sources.items()}, ['C']))
            # Both haplotypes are assigned to C. One has a 200-bp reference shift.
            refs = {q:[placement(q,len(seq),{'h2':200,'h3':300,'y':len(donor)-len(y)}.get(q,0),15000)]
                    for (_,q),seq in sources.items()}
            policy.paths = paths
            policy.locus = fixture.locus_fixture(sources,donor+'A'*1000,refs)
            working = {'C':x+'N'*100+y}
            flanks, gaps, mapping = aln.build_flanks('q1',['C'],working)
            with tempfile.TemporaryDirectory() as tmp:
                file = Path(tmp)/'hits'
                file.write_text(''.join(fixture.paf(name,len(seq),0,len(seq),q,len(donor),pos,pos+len(seq),
                        len(seq),f'{len(seq)}M',mq=0)+'\n' for q in members
                        for (name,seq),pos in zip(flanks,(0,len(donor)-len(y)))))
                hits = aln.parse_paf(file,mapping,{q:len(donor) for q in members})
                with patch.object(aln,'extra_copy',wraps=aln.extra_copy) as check:
                    rows, table = aln.build_candidates('step2',hits,gaps,members,{q:donor for q in members},
                        refill_queries=dict(flanks),working_records=working,assignment_policy=policy)
                    if not overlap:
                        check.assert_not_called()
                self.assertEqual([r['reference_distance'] for r in rows], [0,200,300])
                guard = frame(paths,sources,['h1','h2'])
                guard.authorization.assignment_policy = policy
                for c in rows:
                    engine._initialize_refill(c,'round1',set())
                engine.arbitrate_refills(rows,guard,table)
                self.assertEqual([c['source_contig'] for c in rows if c['outcome']=='accepted'], ['h1'])

    def test_minor_arm_needs_both_discriminating_anchors_even_at_98_percent(self):
        a, b = dna(3000, 141), dna(3000, 142)
        donor = a+dna(331, 143)+b
        y = b
        for i in range(100, 2900, 75):
            y = fixture.change(y, i)
        n = len(donor)
        refs = {q:[placement(q,size,start,n)] for q,size,start in
                [('d',n,0), ('x',3000,0), ('y',3000,3331)]}
        sources = {('ds','x'):a, ('ds','y'):y, ('ds','d'):donor}
        policy = AssignmentPolicy(snapshot([dict(dataset_name='ds',seq_name='d',assigned_chr_name=t,
            seq_length_bp=n,support_bp=n,source_orientation='+',orientation_source='ref_alignment')
            for t in ('C','X')], {('ds','d'):n}, ['C','X']))
        policy.paths = {'C':[source('x',3000),gap(),source('y',3000)]}
        policy.locus = fixture.locus_fixture(sources, donor, refs)
        lines = [fixture.paf('flank__g__L',3000,0,3000,'d',n,0,3000,3000,'3000M'),
                 fixture.paf('flank__g__R',3000,0,3000,'d',n,3331,n,2962,'3000M')]
        c = dict(source_dataset='ds',source_contig='d',source_start=3001,source_end=3331,chr='C',
                 input_start=3001,input_end=3100,target_start=3001,target_end=3100,orientation='+',
                 refill_round='round1',anchor_lines=lines)
        self.assertIsNone(policy.check(c,'addition'))
        self.assertEqual(c['assignment_anchor_proof']['schema'], 'two_discriminating_target_flanks_v2')
        policy.locus.reference['X'] = b
        policy.locus._unique_words.clear()
        self.assertEqual(policy.check(c,'addition'), 'ambiguous_assignment_without_two_flanks')

    def test_independent_dataset_votes_not_haplotype_count(self):
        sources = {('ds','a'):'A', ('ds','b'):'A', ('ds','c'):'C', ('other','d'):'C'}
        policy = SimpleNamespace(locus=SimpleNamespace(sources=sources))
        guard = SimpleNamespace(authorization=SimpleNamespace(assignment_policy=policy))
        rows = [dict(source_dataset=ds,source_contig=q,source_start=1,source_end=1,orientation='+',
                     assignment_decision={'tier':0},trim_left=0,trim_right=0) for ds,q in sources]
        with patch.object(engine,'probe_edit',return_value=''):
            self.assertEqual(engine._select_refill(iter(rows[:3]),guard), (None, True))
            winner, ambiguous = engine._select_refill(iter(rows),guard)
            self.assertFalse(ambiguous)
            self.assertEqual(winner['source_contig'], 'c')

    def test_dovetail_independent_haplotype_spans_both_outer_arms(self):
        ref = dna(18000, 601)
        sources = {('ds','l'):ref[:12000], ('ds','r'):ref[6000:], ('ds','h2'):ref}
        refs = {'l':[placement('l',12000,0,18000)], 'r':[placement('r',12000,6000,18000)]}
        pair = fixture.paf('l',12000,6000,12000,'r',12000,0,6000,6000,'6000M')
        alternate = fixture.paf('l',12000,6000,12000,'h2',18000,6000,12000,6000,'6000M')
        def verify(other):
            return verify_dovetail(source('l',12000), source('r',12000), pair_hits=[pair,other], ref_hits=refs,
                sources=sources, reference={'C':ref}, chromosome='C', secondary_limit=5,
                rival_hits=[(('ds','h2'),placement('h2',18000,0,18000))])
        self.assertEqual(verify(alternate)['spanning_support'], [('ds','h2')])
        self.assertIsNone(verify(alternate.replace('\t18000\t6000\t12000\t','\t18000\t6001\t12001\t')))

    def test_noop_round_preserves_empty_archive_without_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spool = engine.RefillSpool(root, [], [])
            table = aln.RejectionTable(engine.REJECTION_FIELDS, compact=True)
            with patch.object(engine,'build_flanks',side_effect=AssertionError), patch.object(engine,'build_candidates',side_effect=AssertionError):
                gaps, rows, _, _ = engine.run_refill_alignment(root,root,'stage','q',['C'],{},[],{},[],{},1,
                    round_name='round2',unchanged_round=True,candidate_sink=spool,rejection_table=table)
            self.assertEqual((gaps,rows),([],[]))
            self.assertEqual(engine._compact_round(spool,gaps,None,table,root,'round2','run',{}),([],[]))
            directory = root/'refill/round2'
            self.assertEqual(json.loads((directory/'status.json').read_text())['reason'], 'unchanged_after_round1')
            self.assertTrue((directory/'alternatives.json').is_file())
            self.assertEqual((directory/'alternatives.bin').stat().st_size,0)
