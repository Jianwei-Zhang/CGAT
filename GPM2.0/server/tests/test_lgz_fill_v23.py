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
            # Without confirmed reference locus projection, differing ties still abstain.
            self.assertEqual(engine._select_refill(iter(rows[:3]),guard), (None, True))
            winner, ambiguous = engine._select_refill(iter(rows),guard)
            self.assertFalse(ambiguous)
            self.assertEqual(winner['source_contig'], 'c')
            # With confirmed same reference locus (diploid/polyploid allelic tie), break deterministically.
            allelic = [dict(r, reference_distance=0) for r in (rows[0], rows[2])]
            winner, ambiguous = engine._select_refill(iter(allelic), guard)
            self.assertFalse(ambiguous)
            self.assertEqual(winner['source_contig'], 'a')

    def test_refill_consistency_tolerates_sv_indel_and_blocks_distant_rival(self):
        left = dict(side='L', target='d', strand='+', qlen=5000, qstart=0, qend=5000,
                    tstart=0, tend=5000, block_length=5000, identity=1., trim=0, tlen=50000000)
        right = dict(left, side='R', tstart=5200, tend=10200)
        aln._competition([left], [left])
        aln._competition([right], [right])
        left['multi'] = right['multi'] = True
        # 5 kb sample-vs-reference structural indel (e.g. TE insertion) with no competing pair
        refs = {q: [placement(q, n, start, 50000000)] for q, n, start in
                [('d', 50000000, 0), ('x', 5000, 5000), ('y', 5000, 10200)]}
        locus = fixture.locus_fixture({}, '', refs)
        path = [source('x', 5000), gap(), source('y', 5000)]
        args = left, right, dict(chr='C', start0=5000, end0=5100), source('d', 50000000), 5000, 5200, [0, 0]
        self.assertEqual(aln.refill_consistency(*args, SimpleNamespace(locus=locus), path, 1000000), 5000)
        # Distant rival pair (>200 kb away) still rejected when projecting >50 kb off
        far_refs = {q: [placement(q, n, start, 50000000)] for q, n, start in
                    [('d', 50000000, 0), ('x', 5000, 300000), ('y', 5000, 305200)]}
        far_locus = fixture.locus_fixture({}, '', far_refs)
        aln._competition([left], [left, dict(left, tstart=300000, tend=305000)])
        aln._competition([right], [right, dict(right, tstart=305200, tend=310200)])
        self.assertIsNone(aln.refill_consistency(*args, SimpleNamespace(locus=far_locus), path, 1000000))

    def test_dovetail_independent_haplotype_spans_both_outer_arms(self):
        ref = dna(18000, 601)
        sources = {('ds','l'):ref[:12000], ('ds','r'):ref[6000:], ('ds','h2'):ref}
        refs = {'l':[placement('l',12000,0,18000)], 'r':[placement('r',12000,6000,18000)]}
        pair = fixture.paf('l',12000,6000,12000,'r',12000,0,6000,6000,'6000M')
        alternate = fixture.paf('l',12000,6000,12000,'h2',18000,6000,12000,6000,'6000M')
        def verify(other, h2_seq=None, h2_place=None):
            srcs = {**sources, ('ds','h2'): h2_seq} if h2_seq is not None else sources
            hp = h2_place if h2_place is not None else placement('h2', 18000, 0, 18000)
            return verify_dovetail(source('l',12000), source('r',12000), pair_hits=[pair,other], ref_hits=refs,
                sources=srcs, reference={'C':ref}, chromosome='C', secondary_limit=5,
                rival_hits=[(('ds','h2'), hp)])
        self.assertEqual(verify(alternate)['spanning_support'], [('ds','h2')])
        # 2% sample-vs-ref divergence in corroborating 3rd haplotype still counts as spanning support.
        div = list(ref)
        for idx in range(50, len(div), 50):
            div[idx] = 'A' if div[idx] != 'A' else 'C'
        div_seq = ''.join(div)
        div_place = paf_fields(fixture.paf('h2', 18000, 0, 18000, 'C', 18000, 0, 18000, 17640, '18000M'))
        self.assertEqual(verify(alternate, h2_seq=div_seq, h2_place=div_place)['spanning_support'], [('ds','h2')])
        # Shifted repeat copy (>100 bp off) is still rejected as a rival.
        self.assertIsNone(verify(alternate.replace('\t18000\t6000\t12000\t','\t18000\t6200\t12200\t')))

    def test_step3_displaced_terminal_accepts_snp_near_cut(self):
        from server.tools import lgz_step3 as step3
        tip = dna(3000, 801)
        anchor = dna(10000, 802)
        ext = dna(6000, 803)
        target = tip + anchor
        # 1 bp SNP 5 bp inside the 10 kb anchor (99.99% identity) on a 3 kb displaced left terminal
        anchor_mut = anchor[:5] + ('A' if anchor[5] != 'A' else 'C') + anchor[6:]
        donor = ext + tip + anchor_mut
        hit = fixture.paf('donor', len(donor), len(ext) + len(tip), len(donor),
                          'C', len(target), len(tip), len(target), len(anchor) - 1, f'{len(anchor)}M')
        cand = dict(
            chromosome='C', end='5_prime', candidate_id='c1', donor_record_name='donor',
            donor_extract_sequence=donor,
        )
        row = dict(
            donor_extract_sequence=donor,
            paf_line=hit,
            donor_strand='+',
        )
        # Verify _discriminating_anchor accepts 1 bp SNP at offset 5 with standard clean_window.
        h = paf_fields(hit)
        self.assertTrue(step3._discriminating_anchor(h, donor, target, True))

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

    def test_paired_dense_allows_one_sided_te_and_blocks_both_sided_rdna(self):
        # One flank hits 20 unrelated contigs (LINE-1/LTR), other flank hits only 1 -> NOT dense!
        def make_hit(query, side, target, qs, qe, qlen, ts, te, trim=0):
            return dict(
                query=query, side=side, target=target, strand='+',
                qlen=qlen, qstart=qs, qend=qe, tstart=ts, tend=te,
                block_length=qe - qs, identity=1.0, mapq=0, trim=trim,
            )
        l_seq = dna(5000, 901)
        r_seq = dna(5000, 902)
        fill = dna(1000, 903)
        donor = l_seq + fill + r_seq
        left = make_hit('flank__g__L', 'L', 'd0', 0, 5000, 5000, 0, 5000)
        right = make_hit('flank__g__R', 'R', 'd0', 0, 5000, 5000, 6000, 11000)
        ds_map = {'d0': 'DS1', **{f'te_{i}': 'DS1' for i in range(20)}}
        l_obs = [left] + [dict(left, target=f'te_{i}') for i in range(20)]
        r_obs_unique = [right]
        aln._competition([left], l_obs, ds_map)
        aln._competition([right], r_obs_unique, ds_map)
        queries = {'flank__g__L': l_seq, 'flank__g__R': r_seq}
        gap_d = dict(chr='C', start0=5000, end0=5100)
        self.assertEqual(aln._refill_pair(left, right, gap_d, queries, donor, 5000, 6000, False, None), '')
        # Both flanks co-occurring on >=16 targets in same dataset (45S rDNA/satellite) -> BLOCKED!
        r_obs_rdna = [right] + [dict(right, target=f'te_{i}') for i in range(20)]
        aln._competition([left], l_obs, ds_map)
        aln._competition([right], r_obs_rdna, ds_map)
        self.assertEqual(
            aln._refill_pair(left, right, gap_d, queries, donor, 5000, 6000, False, None),
            'refill_ambiguous_rival_locus',
        )

    def test_clipped_ltr_does_not_rival_flush_hit_and_158kb_dup_uses_ref(self):
        def make_hit(qs, qe, ts, te):
            return dict(
                query='flank__g__R', side='R', target='d0', strand='+',
                qlen=10000, qstart=qs, qend=qe, tstart=ts, tend=te,
                block_length=qe - qs, identity=1.0, mapq=0, trim=qs,
            )
        # Flush trim=0 hit vs deeply clipped trim=1400 nested LTR hit 3 kb away -> NOT rival!
        flush_r = make_hit(0, 10000, 2000, 12000)
        clipped_r = make_hit(1400, 10000, 5200, 13800)
        aln._competition([flush_r], [flush_r, clipped_r], {'d0': 'DS1'})
        self.assertFalse(flush_r['rival'])
        # 158 kb segmental duplication (>50 kb tandem radius) -> NOT unconditional local rival!
        dup_r = make_hit(0, 10000, 160000, 170000)
        aln._competition([flush_r], [flush_r, dup_r], {'d0': 'DS1'})
        self.assertFalse(flush_r['rival'])
        # 10 kb tandem repeat (<=50 kb) -> STILL unconditional local rival!
        tandem_r = make_hit(0, 10000, 12000, 22000)
        aln._competition([flush_r], [flush_r, tandem_r], {'d0': 'DS1'})
        self.assertTrue(flush_r['rival'])
        # Short flush fragment (1.5 kb) must NOT outrank a long clipped anchor (8.7 kb)
        long_clipped = make_hit(1288, 10000, 2000, 10712)
        short_flush = make_hit(0, 1500, 5000, 6500)
        aln._competition([long_clipped], [long_clipped, short_flush], {'d0': 'DS1'})
        self.assertFalse(long_clipped['rival'])
        # Substantive flush anchor (8.5 kb, >=70% max) beats slightly longer clipped LTR (8.6 kb, trim=1400)
        flush_8500 = make_hit(0, 8500, 2000, 10500)
        clipped_8600 = make_hit(1400, 10000, 5200, 13800)
        aln._competition([flush_8500], [flush_8500, clipped_8600], {'d0': 'DS1'})
        self.assertFalse(flush_8500['rival'])

    def test_extra_copy_long_witness_fast_path(self):
        from server.tools.lgz_core.splice import extra_copy
        w = dna(20000, 955)
        pad = dna(3000, 956)
        seq_dup = pad + w + dna(2000, 957) + w + pad
        self.assertTrue(extra_copy(w, seq_dup, (len(pad),)))
        seq_uniq = pad + w + dna(25000, 958)
        self.assertFalse(extra_copy(w, seq_uniq, (len(pad),)))

    def test_step2_refill_consistency_disambiguates_low_mapq_158kb_dup_by_ref_span(self):
        # Simulate maize chr5 158 kb segmental duplication where primary reference
        # hits have MAPQ=0, and two donor pairs propose +123.7 kb vs -34.6 kb.
        left = dict(side='L', target='d', strand='+', qlen=10000, qstart=0, qend=10000,
                    tstart=0, tend=10000, block_length=10000, identity=1.0, trim=0, mapq=0)
        right_copy1 = dict(side='R', target='d', strand='+', qlen=10000, qstart=0, qend=10000,
                           tstart=133708, tend=143708, block_length=10000, identity=1.0, trim=0, mapq=0)
        right_copy2 = dict(side='R', target='d', strand='+', qlen=10000, qstart=0, qend=10000,
                           tstart=292055, tend=302055, block_length=10000, identity=1.0, trim=0, mapq=0)
        aln._competition([left], [left], {'d': 'DS1'})
        aln._competition([right_copy1, right_copy2], [right_copy1, right_copy2], {'d': 'DS1'})
        left['multi'] = right_copy1['multi'] = right_copy2['multi'] = True
        member = dict(dataset_name='DS1', contig_name='ctg', orientation='+', source_start='1', source_end='500000')
        # Reference has 123,708 bp between left cut (ref=19999) and right cut (ref=143708).
        path = [
            dict(segment_kind='source', dataset_name='DS0', contig_name='Lseg', orientation='+', source_start=1, source_end=20000, length=20000, evidence_ids=[]),
            dict(segment_kind='gap', length=100, evidence_ids=[]),
            dict(segment_kind='source', dataset_name='DS0', contig_name='Rseg', orientation='+', source_start=1, source_end=20000, length=20000, evidence_ids=[]),
        ]
        gap = dict(chr='chr5', start0=20000, end0=20100)
        alns = {
            ('DS0', 'Lseg'): [dict(t='chr5', strand='+', secondary=False, window=False, mq=0, a=0, b=20000, c=0, d=20000, tn=1000000, ops=[(20000, 'M')])],
            ('DS0', 'Rseg'): [dict(t='chr5', strand='+', secondary=False, window=False, mq=0, a=0, b=20000, c=143708, d=163708, tn=1000000, ops=[(20000, 'M')])],
            ('DS1', 'ctg'): [dict(t='chr5', strand='+', secondary=False, window=False, mq=0, a=0, b=400000, c=10000, d=410000, tn=1000000, ops=[(400000, 'M')])],
        }
        policy = SimpleNamespace(
            axes=frozenset({'chr5'}),
            profiles={('DS1', 'ctg'): {'targets': [{'target': 'chr5'}]}},
            locus=SimpleNamespace(alignments=lambda ds, q: alns.get((ds, q), [])),
        )
        d1 = aln.refill_consistency(left, right_copy1, gap, member, 10000, 133708, [0, 0], policy, path, 500000)
        d2 = aln.refill_consistency(left, right_copy2, gap, member, 10000, 292055, [0, 0], policy, path, 500000)
        self.assertEqual(d1, 0)
        self.assertIsNone(d2)

    def test_step3_arbitrate_prefers_reference_closest_terminal_and_breaks_allelic_tie(self):
        from server.tools import lgz_step3 as step3
        base = dict(
            chr='chr1', terminal='5prime', outcome='candidate', reason='',
            q2_displaced_bp=0, q2_cut_after=0, target_end=0,
            minimap_identity=0.999, minimap_overlap=10000, minimap_mapq=60,
            mummer_identity=0.999, mummer_aligned_length=10000,
            telomere_bp=1000, telomere_repeat_count=100,
            orientation='+', used_source_start=1, used_source_end=5000,
            extract_source_start=1, extract_source_end=15000,
            assignment_decision={'tier': 0},
        )
        near = dict(base, candidate_id='c_near', source_dataset='DS1', source_contig='ctg_near')
        far = dict(base, candidate_id='c_far', source_dataset='DS2', source_contig='ctg_far')
        alns = {
            ('DS1', 'ctg_near'): [dict(t='chr1', strand='+', secondary=False, window=False, mq=60, a=0, b=15000, c=100, d=15100, tn=1000000)],
            ('DS2', 'ctg_far'): [dict(t='chr1', strand='+', secondary=False, window=False, mq=60, a=0, b=15000, c=80000, d=95000, tn=1000000)],
        }
        policy = SimpleNamespace(
            axes=frozenset({'chr1'}),
            locus=SimpleNamespace(alignments=lambda ds, q: alns.get((ds, q), [])),
        )
        guard = SimpleNamespace(
            authorization=SimpleNamespace(assignment_policy=policy),
            try_accept=lambda row: None,
        )
        with patch.object(step3, 'probe_edit', return_value=None):
            step3.arbitrate_terminal_candidates(['chr1'], [far, near], source_guard=guard)
        self.assertEqual(near['outcome'], 'accepted')
        self.assertEqual(far['outcome'], 'rejected')
        # Exact tie at same confirmed reference end (allelic diploid copy) breaks deterministically
        a1 = dict(near, candidate_id='c_a1', source_dataset='DS1', source_contig='ctg_near')
        a2 = dict(near, candidate_id='c_a2', source_dataset='DS2', source_contig='ctg_near2')
        alns[('DS2', 'ctg_near2')] = alns[('DS1', 'ctg_near')]
        with patch.object(step3, 'probe_edit', return_value=None):
            step3.arbitrate_terminal_candidates(['chr1'], [a2, a1], source_guard=guard)
        self.assertEqual(a1['outcome'], 'accepted')

    def test_donor_non_acgt_matches_regex_semantics(self):
        from server.tools.lgz_core.flank_pairs import DonorGaps, DonorNonACGT
        class ChunkedSeq:
            def iter_chunks(self):
                yield 'ACGTacgtN'
                yield 'NACGTyACGT'
        class SparseSeq:
            def __init__(self, text):
                self.text = text
                self.full_scans = 0
            def __len__(self):
                return len(self.text)
            def __getitem__(self, item):
                return self.text[item]
            def iter_chunks(self):
                self.full_scans += 1
                yield self.text
        for rec in ('ACGTacgtNNACGTyACGT', ChunkedSeq()):
            idx = DonorNonACGT({'t': rec})
            self.assertFalse(idx.has('t', 0, 8))
            self.assertTrue(idx.has('t', 0, 9))
            self.assertTrue(idx.has('t', 9, 10))
            self.assertFalse(idx.has('t', 10, 14))
            self.assertTrue(idx.has('t', 14, 15))
            self.assertFalse(idx.has('t', 15, 19))
        # Sparse queries on a large contig must avoid full-contig iter_chunks scans;
        # hot targets automatically promote to the O(log N) interval index.
        big = SparseSeq('A' * 5000 + 'N' * 120 + 'C' * 5000)
        gaps_idx = DonorGaps({'t': big})
        acgt_idx = DonorNonACGT({'t': big})
        self.assertFalse(gaps_idx.crosses('t', 0, 500))
        self.assertFalse(acgt_idx.has('t', 0, 500))
        self.assertTrue(gaps_idx.crosses('t', 4950, 5200))
        self.assertTrue(acgt_idx.has('t', 4950, 5050))
        self.assertEqual(big.full_scans, 0)
        # Repeated large queries trigger promotion to O(log N) index (1 scan each).
        for _ in range(4):
            self.assertTrue(gaps_idx.crosses('t', 2000, 6000))
            self.assertTrue(acgt_idx.has('t', 2000, 6000))
        self.assertEqual(big.full_scans, 2)
