"""Synthetic W1A regressions. No external aligner or assembly inputs."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from server.tests.test_q0_admission import dna
from server.tests.test_source_intervals import gap, segment
from server.tests.test_structural_support import fixture, member, row
from server.tools.lgz_core import repair_structural as structural, step1_engine as step1
from server.tools.lgz_core.contract.errors import ContractError
from server.tools.lgz_core.contract.step1_ledger import checked_candidates, validate_step2_receipt
from server.tools.lgz_core.q0_sources import Interval, SourceKey
from server.tools.lgz_core.source_intervals import SourceAuthorization
from server.tools.lgz_core.structural_support import paf_fields, verify_dovetail


class StructuralSafety(unittest.TestCase):
    def test_a01_crossing_is_never_authority_nor_a_fence_trigger(self):
        g = dict(chr='chr1', start0=12000, end0=12100, object_id='a01')
        hit = dict(row(1, 11015, 39174, 1, 28095, query_length=50000), identity=.9979)
        for mode in ('conservative', 'aggressive'):
            for indexed in (False, True):
                pool = structural.build_correction_candidates(
                    [g], [hit, dict(hit, line_number=2)], {'guide': member()}, mode, use_index=indexed)
                self.assertEqual(len(pool), 2)
                self.assertEqual(structural.fence_resolution_partitions(pool, {1: (1, [])}), {})
                for c in pool:
                    self.assertEqual(c['repair_reason'], 'crossing_alignment_evidence_only')
                    self.assertEqual(c['source_structural_support']['query_hull'], [11015, 39174])
                    self.assertEqual((c['input_start'], c['input_end']), (12001, 12100))
                    self.assertFalse(any(c[k] for k in ('trim_left', 'trim_right', 'fill_length', 'eligible',
                        'validation_passed', 'gap_in_error_region', 'source_consumable', 'right_line')))
                    self.assertEqual(c['outcome'], 'rejected')
                self.assertFalse(structural._step2_repair_decision('type1', 1, hit, None, 1, 2, mode)[0])
        self.assertEqual(structural._step2_alignment_features(12050, hit, None)['query_overlap_length'], 0)

    def test_c06_internal_copy_and_either_incident_source_fail_closed(self):
        left = dna(30000, 82)
        right = dna(18705, 83) + left[-18144:] + dna(2000, 84)
        sources = {('a', 'l'): left, ('a', 'r'): right, ('b', 'l'): left}
        paths = {'chr1': [segment(SourceKey('a', 'l'), 0, len(left)), gap(),
                          segment(SourceKey('a', 'r'), 0, len(right))]}
        records = {'chr1': left + 'N'*100 + right}
        g = dict(chr='chr1', start0=30000, end0=30100, object_id='c06')
        rows = [row(1, 1, 30000, 1, 30000, query_length=68949),
                row(2, 48806, 66949, 11857, 30000, query_length=68949)]
        for key, flags in [(('a', 'l'), (True, False)), (('a', 'r'), (False, True)), (('b', 'l'), (False, False))]:
            for mode in ('conservative', 'aggressive'):
                c, = structural.build_structural_pool([g], rows, {'guide': member(*key)}, mode,
                    use_index=True, input_paths=paths, sources=sources, input_records=records, overlap_support=None)
                audit = c['source_structural_support']
                self.assertEqual((audit['dL'], audit['dR']), (0, 18705))
                self.assertEqual((audit['self_left'], audit['self_right']), flags)
                self.assertEqual(c['outcome'], 'rejected')
                self.assertFalse(audit['guide_end_overlap'])
                self.assertEqual(structural.apply_corrections(['chr1'], paths, records, [g], [c], sources)[1], records)

    def test_no_ratio_or_size_exception_and_no_simple_gap_fallback(self):
        for k, trim in [(50, 2555), (14612, 89680), (68909, 340433)]:
            s = 100000
            g = dict(chr='chr1', start0=s, end0=s+100, object_id='gap')
            right = s + 101 + trim - k - 100
            rows = [row(1, 1, s, 1, s, query_length=600000),
                    row(2, right, right + k + 999, s-k+1, s+1000, query_length=600000)]
            c, = structural.build_correction_candidates([g], rows, {'guide': member()})
            self.assertEqual((c['error_type'], c['trim_right'], c['outcome']), ('type5', trim, 'rejected'))
            self.assertEqual(c['source_structural_support']['applied_margin_bp'], 0)

    def test_flush_independent_pair_survives_crossing_and_self_decoys_on_either_strand(self):
        sources, paths, g, _, (before, common, after) = fixture()
        records = {'chr1': before + common + 'N'*100 + common + after}
        for strand in ('+', '-'):
            sources['guide', 'bridge'] = before + common + after
            if strand == '-':
                sources['guide', 'bridge'] = step1.reverse_complement(sources['guide', 'bridge'])
            members = {'guide': member(size=17000), 'self': member('left', 'same_name', 14000)}
            rows = [row(1, 1, 29100, 1, 17000), row(2, 1, 14000, 1, 12000, record='self'),
                    row(3, 14101, 29100, 2001, 14000, record='self'),
                    row(4, 1, 14000, *((1, 14000) if strand == '+' else (3001, 17000)), orientation=strand),
                    row(5, 14101, 29100, *((2001, 17000) if strand == '+' else (1, 15000)), orientation=strand)]
            for indexed in (False, True):
                pool = step1.build_step1_structural_fallback_candidates([g], rows, members, use_index=indexed,
                    input_paths=paths, sources=sources, input_records=records)
                winner, = [c for c in pool if c['outcome'] == 'accepted']
                self.assertEqual((winner['left_line'], winner['right_line'], winner['trim_right']), (4, 5, 12000))
                self.assertEqual(winner['fill_length'], 0)
                for change in (dict(right_line=''), dict(input_end=26101), dict(fill_length=100)):
                    with self.assertRaisesRegex(SystemExit, 'unproven structural edit'):
                        structural.apply_corrections(['chr1'], paths, records, [g], [dict(winner, **change)], sources)

    def test_nested_reversed_and_nonflush_pairs_cannot_borrow_a_real_overlap(self):
        sources, paths, g, _, _ = fixture()
        for l, r, offset in [((1, 17000), (2001, 15000), 0), ((2001, 17000), (1, 14000), 0),
                             ((1, 14000), (2001, 17000), -1), ((1, 14000), (2001, 17000), 1)]:
            rows = [row(1, 1, 14000, *l), row(2, 14101 + offset, 29100, *r)]
            c, = step1.build_step1_structural_fallback_candidates([g], rows, {'guide': member(size=17000)},
                                                                  input_paths=paths, sources=sources)
            self.assertEqual(c['outcome'], 'rejected')
            self.assertEqual(c['source_structural_support']['dR'], offset)

    def test_both_real_outer_flanks_required_even_with_unsaturated_search(self):
        ref = dna(58000, 94)
        sources = {('ds', 'l'): ref[:30000], ('ds', 'r'): ref[28000:]}
        arms = [segment(SourceKey('ds', name), 0, 30000) for name in 'lr']
        pair = 'l\t30000\t28000\t30000\t+\tr\t30000\t0\t2000\t2000\t2000\t60\tcg:Z:2000M'
        hits = {name: [paf_fields(f'{name}\t30000\t0\t30000\t+\tchr1\t58000\t{s}\t{s+30000}\t30000\t30000\t60\tcg:Z:30000M')]
                for name, s in [('l', 0), ('r', 28000)]}
        def verify(sequence):
            return verify_dovetail(*arms, pair_hits=[pair], ref_hits=hits, sources=sources,
                reference={'chr1': sequence}, chromosome='chr1', secondary_limit=5)
        self.assertEqual([f['matches'] for f in verify(ref)['outer_flanks']], [2000, 2000])
        for start in (26000, 30000):
            mismatch = ref[start:start+2000].translate(str.maketrans('ACGT', 'CGTA'))
            self.assertIsNone(verify(ref[:start] + mismatch + ref[start+2000:]))


class Step1Safety(unittest.TestCase):
    def test_patch_cuts_must_be_local_and_displaced_bases_preserved(self):
        g = dict(chr='chr1', start0=50000, end0=50100, object_id='gap')
        members = {'guide': member(size=30000)}
        for a, b, displacement, expected in [(26616, 285027, 0, 'cut_outside_nominated_anchor'),
                                            (26616, 285027, 1, 'excessive_flank_trim'),
                                            (10, 5, 0, 'unverified_flank_loss'), (0, 0, 0, '')]:
            lc, rc = 50000-a, 50100+b
            rows = [row(1, 1, 50000-a*displacement, 1, 10000, query_length=400000),
                    row(2, 50101+b*displacement, 400000, 20001, 30000, query_length=400000)]
            records = {'guide': 'A'*30000}
            pool, rejected = step1.build_step1_candidates([g], rows, members, records, use_index=True)
            step1.build_validation_queries(pool, records)
            paf = [dict(candidate_id=pool[0]['candidate_id'], side=side, line_number=n, mapq=60, strand='+',
                        qstart=0, qend=10000, identity=1., block_length=10000, tstart=start, tend=start+10000)
                   for n, side, start in [(1, 'L', lc-10000), (2, 'R', rc)]]
            step1.validate_step1_candidates(pool, paf, members, rejected, input_records={'chr1': 'C'*400000})
            self.assertEqual(pool[0]['validation_passed'], not expected)
            self.assertTrue(pool[0]['reason'].endswith(expected), pool[0])

    def test_reverse_patch_binds_oriented_donor_ends(self):
        g = dict(chr='chr1', start0=10000, end0=10100, object_id='reverse')
        members = {'guide': member(size=20200)}
        records = {'guide': 'C'*10000 + 'T'*200 + 'G'*10000}
        rows = [row(1, 1, 10000, 10201, 20200, orientation='-'),
                row(2, 10101, 20100, 1, 10000, orientation='-')]
        for clip in (0, 101):
            pool, rejected = step1.build_step1_candidates([g], rows, members, records)
            step1.build_validation_queries(pool, records)
            paf = [dict(candidate_id=pool[0]['candidate_id'], side=side, line_number=n, mapq=60, strand='+',
                        qstart=0, qend=10000, identity=1., block_length=10000, tstart=start, tend=start+10000)
                   for n, side, start in [(1, 'L', 0), (2, 'R', 10100)]]
            paf[0].update(qend=10000-clip, tstart=clip)
            step1.validate_step1_candidates(pool, paf, members, rejected)
            if clip:
                self.assertEqual(pool[0]['reason'], 'candidate_validation_donor_cut_outside_nominated_anchor')
            else:
                self.assertEqual(pool[0]['fill_sequence'], 'A'*200)
                self.assertEqual((pool[0]['source_start'], pool[0]['source_end']), (10001, 10200))

    def test_cross_chromosome_conflict_and_denied_assignment_share_count_universe(self):
        source = SourceKey('donor', 'f')
        domain = Interval(0, 200)
        auth = SourceAuthorization({source: 200}, {('D0', 'f'): (source, domain)},
                                   {source: [domain]}, fingerprint='frozen')
        paths = {chrom: [gap()] for chrom in ['a', 'b']}
        frame = auth.frame(paths, 'D0', 'q0')
        proposals = [dict(chr=chrom, object_id=chrom, candidate_id=chrom, member_id='f',
            target_start=1, target_end=100, input_start=1, input_end=100, validation_passed=True,
            source_dataset='donor', source_contig='f', source_start=1, source_end=200, orientation='+',
            outcome='candidate', identity=1., aligned_length=20000) for chrom in paths]
        proposals.append(dict(proposals[0], candidate_id='denied', outcome='rejected',
                              assignment_decision={'status': 'rejected'}))
        winners = step1.arbitrate(proposals, [], source_guard=frame)
        a, b = step1.step1_strategies(list(paths), [{'chr': c} for c in paths], winners, [])
        self.assertEqual((a['patch_candidate_count'], a['validated_patch_count'], a['accepted_patch_count']), (2, 2, 1))
        self.assertEqual(b['accepted_patch_count'], 0)
        self.assertEqual(proposals[1]['reason'], 'donor_interval_still_present_in_live_path')

    def test_frozen_patch_full_interval_flanks_and_seam(self):
        patch_row = dict(chr='c', input_start=100, input_end=230, validated_context=(80, 260))
        for a, b in [(110, 220), (90, 100), (235, 239), (1, 90)]:
            c = dict(chr='c', outcome='candidate', input_start=a, input_end=b)
            step1.protect_patch_reservations([c], [patch_row])
            self.assertEqual(c['outcome'], 'rejected')
        cuts = step1.Stage0Cuts([dict(chr='c', q_before={'start': 61, 'end': 160})])
        c = dict(chr='c', outcome='candidate', input_start=60, input_end=61)
        cuts.protect_seams([c])
        self.assertEqual(c['outcome'], 'rejected')

    def test_mixed_frozen_controller_exact_replay_and_ledger(self):
        # First unresolved; patch +200; exact merge -12100; another patch.
        # Real reservation, patch validation, overlap proof, composition and
        # sealed ledger. Only the numerical alignment producers are stubbed.
        a, b, before, common, after, d = [dna(n, seed) for seed, n in enumerate(
            [10000, 10000, 10000, 12000, 10000, 10000], 342)]
        left, right = before + common, common + after
        fill, last = dna(300, 90), dna(240, 91)
        sources = {('q', key): seq for key, seq in zip('ablrd', [a, b, left, right, d])}
        sources.update({('p', 'p'): b + fill + before, ('g', 'g'): before + common + after,
                        ('t', 't'): after + last + d})
        seq = ('N'*100).join([a, b, left, right, d])
        path = []
        for key in 'ablrd':
            if path:
                path.append(gap())
            path.append(dict(segment(SourceKey('q', key), 0, len(sources['q', key])), source_card_key=key))
        lengths = {SourceKey(*key): len(value) for key, value in sources.items()}
        members = [dict(member(k, k, len(sources[k, k])), fasta_record_name=k) for k in 'pgt']
        auth = SourceAuthorization(lengths, {('D0', 'member-'+k): (SourceKey(k, k), Interval(0, len(sources[k, k])))
            for k in 'pgt'}, {key: [Interval(0, n)] for key, n in lengths.items()}, fingerprint='frozen')
        alignments = [row(n, x, y, i, j, record=k, query_length=len(seq)) for n, k, x, y, i, j in [
            (1, 'p', 10101, 20100, 1, 10000), (2, 'p', 20201, 30200, 10301, 20300),
            (3, 'g', 20201, 42200, 1, 22000), (4, 'g', 42301, 64300, 10001, 32000),
            (5, 't', 54301, 64300, 1, 10000), (6, 't', 64401, 74400, 10241, 20240)]]
        identity = dict(query_relpath='q', query_sha256='a'*64, coords_relpath='rows', coords_sha256='b'*64)
        tool = dict(resolved='fixture', version='fixture', sha256='a'*64)
        tools = {k: tool for k in ('nucmer', 'delta-filter', 'show-coords')}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'metadata').mkdir()
            (root/'grt/q').mkdir(parents=True)
            step1.write_fasta_and_sha256(root/'grt/q/q0.fa', [('chr1', seq)])
            step1.write_tsv(root/'metadata/grt_donor_fragments.tsv', step1.DONOR_FRAGMENT_FIELDS,
                [dict(donor_set_id='D0', member_id=m['member_id'], fragment_id=m['member_id'],
                      fragment_start=1, fragment_end=m['source_end']) for m in members])

            def validation(_root, chrom, digest, sequence, queries, mapping, *args, **kwargs):
                cache = root/'numerical'
                cache.mkdir()
                step1.write_fasta_and_sha256(cache/'queries.fa', queries)
                step1.write_fasta_and_sha256(cache/'target.fa', [(chrom, sequence)])
                with (cache/'result.paf').open('w') as out:
                    for name, (c, side) in mapping.items():
                        start = c['target_start']-10001 if side == 'L' else c['target_end']
                        print(name, 10000, 0, 10000, '+', chrom, len(sequence), start, start+10000,
                              10000, 10000, 60, 'cg:Z:10000M', sep='\t', file=out)
                return cache, False, 'chr1'

            with patch.object(step1, 'collect_mummer', return_value=(alignments, {'chr1': identity}, [])), \
                 patch.object(step1, 'cached_validation_alignment', side_effect=validation), \
                 patch.object(auth, 'frame', wraps=auth.frame) as frame:
                result, cached = step1.run_step1(root, 'r', ['chr1'], {'chr1': path}, {'chr1': seq}, [],
                    dict(donor_set_id='D0', fasta_sha256='0'*64, fasta_relpath='D0.fa'), members, {},
                    sources, [], tools, tool, 1, mummer_scope='full', source_authorization=auth)
                self.assertFalse(cached)
                self.assertEqual(frame.call_count, 1)
            events = sorted(result['events'], key=lambda e: e['q_before']['start'])
            self.assertEqual([e['status'] for e in events], ['unresolved', 'accepted', 'accepted', 'accepted'])
            self.assertEqual([e['q_after']['start'] for e in events], [10001, 20101, 42401, 52401])
            self.assertEqual(result['strategies'][0]['strategy_applied'], 'fixer_and_reused_patches')
            self.assertEqual(len(result['accepted_intervals']), 2)
            expected = a + 'N'*100 + b + fill + left + after + last + d
            self.assertEqual(step1.replay_round_records({'chr1': seq}, events, sources), {'chr1': expected})
            self.assertEqual(''.join((root/'grt/q/q1.fa').read_text().splitlines()[1:]), expected)
            cp = json.loads((root/'grt/checkpoints/step1.json').read_text())
            rows = list(checked_candidates(root, cp, events))
            self.assertEqual(sum(r['outcome'] == 'accepted' for r in rows), 3)
            from server.tools.run_outer_checkpoints import OuterCheckpointManager
            manager = OuterCheckpointManager(root)
            manager.record_lgz_outputs('grt_step1')
            self.assertTrue(manager.fast_validate('grt_step1')[0])
            cp['fingerprint_payload']['fallback_parameters']['controller'] = 'legacy'
            (root/'grt/checkpoints/step1.json').write_text(json.dumps(cp))
            manager.record_lgz_outputs('grt_step1')
            self.assertFalse(manager.fast_validate('grt_step1')[0])
            with self.assertRaisesRegex(ContractError, 'obsolete'):
                list(checked_candidates(root, cp))
            with self.assertRaisesRegex(ContractError, 'obsolete'):
                validate_step2_receipt(root, dict(cp, stage='step2'))
