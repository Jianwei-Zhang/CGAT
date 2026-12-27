"""Small synthetic fan-out and standalone Step3 regression fixtures, no aligners."""
import io
import json
from pathlib import Path
import tempfile
import unittest

from server.tests import test_step2_flank_pairs as pairs
from server.tests import test_step3_retained_sources as retained
from server.tests import test_w1b_step2_step3_policy_safety as safety
from server.tools import lgz_step3 as tel
from server.tools.lgz_core import stage_alignment as aln, step2_engine as s2, stage_io, stage_cache
from server.tools.lgz_core.flank_pairs import RejectionTable, expand_rejections
from server.tools.lgz_core.refill_batch import rebind_runner


class CompactTests(unittest.TestCase):
    def test_dense_neighbors_clip_both_sides(self):
        for n in (999, 1000, 2500, 5000):
            seq = ('N' * 141).join(['A' * 12000, 'C' * n, 'G' * n, 'T' * 12000])
            records, gaps, _ = aln.build_flanks('q1', ['x'], {'x': seq})
            self.assertEqual(len(gaps), 3)
            if n < 1000:
                self.assertEqual(records, [])
            else:
                self.assertEqual([v for _, v in records], ['A'*10000, 'C'*n, 'C'*n, 'G'*n, 'G'*n, 'T'*10000])

    def test_pair_replay_exact_mixed_and_repeat(self):
        rows, gaps, members, records, fragments = pairs.fixture()
        n = 192
        repeated = [dict(rows[side], line_number=side*n+i+1) for side in (0, 1) for i in range(n)]
        binding = {gaps[0]['chr']: dict(raw_relpath='round1/result.paf', raw_sha256='a'*64)}
        for hits in (rows, repeated):
            with tempfile.TemporaryDirectory() as d:
                tables = []
                for compact in (False, True):
                    t = RejectionTable(s2.REJECTION_FIELDS, Path(d)/str(compact), compact=compact)
                    cs, _ = aln.build_candidates('step2', hits, gaps, members, records, fragments,
                                                 max_fill_length=1500, rejection_table=t, paf_bindings=binding)
                    with t.append_late() as emit:
                        emit(dict(zip(t.fields, ['step2', 'x', 'gap1', 'c', 18, 19, 'additional'])))
                    tables.append((cs, t))
                (old, legacy), (new, packed) = tables
                self.assertEqual(old, new)
                self.assertEqual(len(legacy), len(packed))
                for table in (legacy, packed):
                    out = io.BytesIO()
                    expand_rejections(table.path, out, verify_binding=lambda b: self.assertIn(b, binding.values()))
                    self.assertEqual(legacy.path.read_bytes(), out.getvalue())
                if hits is repeated:
                    sizes = legacy.path.stat().st_size, packed.path.stat().st_size
                    print('synthetic rejection bytes legacy/compact:', sizes)
                    self.assertLess(sizes[1] * 100, sizes[0])

    def test_spooled_rivals_exact_legacy_rows(self):
        rows, gaps, members, records, _ = pairs.fixture()
        gap = gaps[0]
        gap.update(origin=dict(q1_start=5001, q1_end=5100))
        n = 32
        hits = [dict(rows[j], line_number=i+1+offset) for j, offset in [(0, 0), (2, n)] for i in range(n)]
        donor = dict(donor_set_id='D', fasta_relpath='d.fa', fasta_sha256='b'*64)
        artifacts = {gap['chr']: dict(raw_relpath='result.paf', raw_sha256='a'*64, query_relpath='q.fa',
                                      query_sha256='c'*64, flank_projection_relpath='p', flank_projection_sha256='d'*64)}
        context = (artifacts, {'admission': aln.REFILL_ADMISSION}, donor, dict(version='fixture'), 'e'*64)
        fragments = [dict(member_id='a', fragment_start=1, fragment_end=2000, fragment_id='fa')]
        sources = {('ds', 'x'): 'A'*5000, ('ds', 'y'): 'G'*5000, ('ds', 'a'): records['a']}
        paths = {gap['chr']: [safety._src('ds', 'x', 5000), safety._gap(), safety._src('ds', 'y', 5000)]}
        q = {gap['chr']: 'A'*5000+'N'*100+'G'*5000}
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            stage = root/'grt/evidence/step2'
            directory = stage/'refill/round1'
            directory.mkdir(parents=True)
            spool = s2.RefillSpool(root, list(members.values()), fragments)
            table = RejectionTable(s2.REJECTION_FIELDS, stage/'refill_rejections.tsv', compact=True)
            raw = directory/'result.paf'
            raw.write_text('synthetic test fixture')
            artifacts[gap['chr']].update(raw_relpath=raw.relative_to(root).as_posix(), raw_sha256=s2.sha256_file(raw))
            spool.prepare(gaps, set(), 'round1', None, table)
            aln.build_candidates('step2', hits, gaps, members, records, candidate_sink=spool, paf_bindings=artifacts,
                                 rejection_table=table, defer_fills=True)
            kept, evidence = s2._compact_round(spool, gaps, safety.frame(paths, sources, ['a']), table,
                                               stage, 'round1', 'run', records, *context)
            old, rejects = aln.build_candidates('step2', hits, gaps, members, records, defer_fills=True)
            for c in old:
                s2._initialize_refill(c, 'round1', set())
            s2.annotate_candidate_fragments(old, list(members.values()), fragments)
            old = s2.arbitrate_refills(old, safety.frame(paths, sources, ['a']), rejects)
            self.assertEqual(len(old), n*n)
            self.assertEqual(len(kept), 1)
            self.assertEqual(kept[0]['candidate_id'], old[0]['candidate_id'])
            legacy_evidence = [s2._refill_evidence(c, gap, *context) for c in old]
            s2.attach_authorizations(legacy_evidence, old)
            s2.attach_authorizations(evidence, kept)
            self.assertEqual(evidence, legacy_evidence[:1])
            s2.materialize_fill(old[0], records)
            _, _, events, usage, _ = s2.apply_round('run', 'step2', 'q1', 'q2', [gap['chr']], paths, q, gaps,
                                                   old, {}, 'e'*64, sources, action='refill')
            for u in usage:
                u['donor_set_id'] = 'D'
            self.assertEqual(len(usage), 2*n*n)
            for i, (c, e, us) in enumerate(stage_io.iter_alternatives(directory), 1):
                self.assertEqual(list(s2.candidate_table_rows([c])), list(s2.candidate_table_rows([old[i]])))
                self.assertEqual(e, legacy_evidence[i])
                self.assertEqual(us, usage[2*i:2*i+2])
                self.assertEqual([u['usage_id'] for u in us], events[0]['usage_ids'][2*i:2*i+2])
            self.assertEqual(i, len(old)-1)
            s2.write_tsv(root/'ev', s2.EVIDENCE_FIELDS, legacy_evidence)
            s2.write_tsv(root/'us', s2.USAGE_FIELDS, usage)
            s2.write_tsv(root/'cs', s2.CANDIDATE_FIELDS, s2.candidate_table_rows(old))
            legacy = sum((root/name).stat().st_size for name in ['ev', 'us', 'cs'])
            packed = sum(p.stat().st_size for p in directory.glob('alternatives.*'))
            # Exercise the public export path, including event array order and byte-level quoting.
            meta = root/'metadata'
            _, _, published, kept_usage, _ = s2.apply_round('run', 'step2', 'q1', 'q2', [gap['chr']], paths,
                                                            q, gaps, kept, {}, 'e'*64, sources, action='refill')
            for u in kept_usage:
                u['donor_set_id'] = 'D'
            s2.write_tsv(stage/'refill_candidates.tsv', s2.CANDIDATE_FIELDS, s2.candidate_table_rows(kept))
            s2.write_tsv(meta/'grt_evidence_registry.tsv', s2.EVIDENCE_FIELDS, evidence)
            s2.write_tsv(meta/'grt_donor_usage.tsv', s2.USAGE_FIELDS, kept_usage)
            s2.write_jsonl(meta/'grt_events.jsonl', published)
            packed += sum(p.stat().st_size for p in (stage/'refill_candidates.tsv', meta/'grt_evidence_registry.tsv',
                                                      meta/'grt_donor_usage.tsv'))
            print('synthetic candidate/evidence/usage bytes legacy/compact:', legacy, packed)
            self.assertLess(packed * 10, legacy)
            second = stage/'refill/round2'
            second.mkdir()
            with stage_io.AlternativeWriter(second):
                pass
            cp = dict(fingerprint_payload=dict(refill_storage='indexed_alternatives_v1'),
                      output_hashes={str(p.relative_to(root)): s2.sha256_file(p) for p in stage.rglob('*') if p.is_file()})
            s2.atomic_write_json(root/'grt/checkpoints/step2.json', cp)
            export = root/'expanded'
            s2.expand_refill_audit(root, export)
            self.assertEqual((export/'grt_donor_usage.tsv').read_bytes(), (root/'us').read_bytes())
            self.assertEqual((export/'grt_evidence_registry.tsv').read_bytes(), (root/'ev').read_bytes())
            self.assertEqual((export/'refill_candidates.tsv').read_bytes(), (root/'cs').read_bytes())
            self.assertEqual(stage_io.read_events(export/'grt_events.jsonl'), events)
            with (directory/'alternatives.bin').open('ab') as out:
                out.write(b'x')
            with self.assertRaises(ValueError):
                list(stage_io.iter_alternatives(directory))

    def test_stage_result_loads_large_sealed_tables_lazily(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            stage = root/'grt/evidence/step2'
            rows = [dict(evidence_id=str(i), parameters_json='x'*1024) for i in range(1024)]
            tel.write_tsv(stage/'evidence.tsv', tel.EVIDENCE_FIELDS, rows)
            tel.write_tsv(stage/'usage.tsv', tel.USAGE_FIELDS, [])
            stage_cache.write_result_manifest(stage, dict(stage='step2', evidence_rows=rows, usage_rows=[]))
            path = stage/'result.json'
            self.assertLess(path.stat().st_size, 1024)
            cp = dict(output_hashes={str(p.relative_to(root)): tel.sha256_file(p) for p in stage.iterdir()})
            loaded = stage_cache.load_result_manifest(root, path, cp)
            self.assertIsInstance(loaded['evidence_rows'], stage_cache.ResultRows)
            self.assertEqual([r['evidence_id'] for r in loaded['evidence_rows']], [str(i) for i in range(1024)])
            loaded['usage_rows'].append(dict(usage_id='retained'))
            self.assertEqual(list(loaded['usage_rows']), [dict(usage_id='retained')])
            (stage/'usage.tsv').write_bytes(b'')
            with self.assertRaises(ValueError):
                stage_cache.load_result_manifest(root, path, cp)

    def test_query_rebinding_authenticated_order(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            raw = root/'old'
            raw.write_bytes(b'x__L\t1\tx__L\ny__R\t2\nx__L\t3\n')
            prev = raw, s2.sha256_file(raw), [('x__L', 'AAA'), ('y__R', 'GG')]
            new = [('a__L', 'AAA'), ('b__R', 'GG')]
            self.assertIsNone(rebind_runner(prev, list(reversed(new))))
            runner = rebind_runner(prev, new)
            s2.write_fasta(root/'q', new)
            runner(root/'q', root/'paf', root)
            self.assertEqual((root/'paf').read_bytes(), b'a__L\t1\tx__L\nb__R\t2\na__L\t3\n')
            raw.write_bytes(b'')
            with self.assertRaises(SystemExit):
                runner(root/'q', root/'paf', root)


class TerminalTests(unittest.TestCase):
    def test_best_hit_has_no_gain_next_hit_extends(self):
        helper = safety.TerminalTests()
        tip = 'TTTAGGG'*11
        c, member, q2, donor = helper.fixture('3prime', safety.dna(14999, 83) + 'G', tip)
        # Higher-ranked aligner claim consumes the donor tip. Even before
        # local comparison this is non-extending. The second row is genuine.
        seq = c['extract_sequence']
        q = c['candidate_id']
        lines = [f'{q}\t{len(seq)}\t{start}\t{start+15000}\t+\tC__3prime__q2\t15000\t0\t15000\t{m}\t15000\t60\tcg:Z:15000M'
                 for start, m in ((len(tip), 15000), (0, 14999))]
        self.assertEqual(seq[-1], q2[-1])
        with tempfile.TemporaryDirectory() as d:
            paf = Path(d)/'hits'
            paf.write_text('\n'.join(lines) + '\n')
            hits = tel.parse_candidate_paf(paf, c, 'C__3prime__q2', len(q2), 0, len(q2))
        self.assertEqual(tel._terminal_splice(c, hits[0], len(q2), q2, helper.rules),
                         'validated_overlap_does_not_extend_terminal')
        tel.validate_candidate_alignment(c, hits, member, len(donor), len(q2), q2_sequence=q2, rules=helper.rules)
        self.assertEqual((c['minimap_line'], c['extension_length']), (2, len(tip)))

    def test_partial_source_cut_falls_through_before_live_commit(self):
        helper = safety.TerminalTests()
        fixture = helper.fixture('5prime', safety.dna(15000, 41), helper.tip + 'G'*12, tail=12)
        c = helper.validate(fixture)
        self.assertEqual(c['outcome'], 'candidate')
        self.assertEqual(c['q2_cut_after'], 12)
        alt = dict(c, candidate_id='second', q2_cut_after=20, q2_displaced_bp=20)
        tel.arbitrate_terminal_candidates(['C'], [c, alt], q2_records={'C': fixture[2]},
                                          protected={'C': [(11, 20)]}, rules=helper.rules)
        self.assertEqual(c['reason'], 'terminal_partial_accepted_source')
        self.assertEqual(alt['outcome'], 'accepted')

    def test_distinct_screen_geometries_and_live_competition(self):
        helper = safety.TerminalTests()
        fixture = helper.fixture('5prime', safety.dna(15000, 51), helper.tip + 'G'*10, tail=10)
        c = helper.validate(fixture)
        hit = dict(ref_record='r', ref_min=c['screen_record_start'], ref_max=c['screen_record_end'],
                   query_min=11, query_max=15010, ref_aligned=15000, query_aligned=15000,
                   orientation='+', identity=.9999, line_number=1)
        hits = [hit, dict(hit, line_number=2), dict(hit, query_min=1, query_max=15000, line_number=3)]
        candidates = tel.extract_terminal_candidates('C', '5prime', 'x', hits, {'r': fixture[1]},
                                                     {'r': fixture[3]}, helper.rules)
        self.assertEqual([r['mummer_line'] for r in candidates], [1, 3])
        rival = dict(c, candidate_id='rival', source_contig='another')
        tel.arbitrate_terminal_candidates(['C'], [c, rival])
        self.assertEqual([r['reason'] for r in (c, rival)], ['terminal_ambiguous_rival_locus'] * 2)

    def test_standalone_changed_identical_and_absent_winner(self):
        prior, step2, sources, _, paths, q2 = retained.Step2RetainedSourceTests.fixture(retained=((101, 120),), cuts=())
        self.assertEqual(tel.protected_q2_spans(step2['q_rows'], prior['events']), {'Chr01': [(11, 30)]})
        tool = dict(version='test', resolved='fixture')
        tools = {k: tool for k in ('nucmer', 'delta-filter', 'show-coords')}
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            meta, cp = root/'metadata', root/'grt/checkpoints'
            cp.mkdir(parents=True)
            (root/'grt/evidence/step2').mkdir(parents=True)
            for i in (1, 2, 3):
                (cp/f'step{i}.json').write_text('{"output_hashes":{}}')
            tel.write_tsv(meta/'package.tsv', ['schema_version'], [{'schema_version': '2'}])
            tel.write_tsv(meta/'grt_q_segments.tsv', tel.Q_SEGMENT_FIELDS, step2['q_rows'])
            tel.write_tsv(meta/'grt_gap_attempts.tsv', tel.ATTEMPT_FIELDS, [])
            tel.write_tsv(meta/'grt_tool_versions.tsv', tel.TOOL_FIELDS, [])
            tel.write_tsv(meta/'grt_evidence_registry.tsv', tel.EVIDENCE_FIELDS, prior['evidence_rows'])
            tel.write_tsv(meta/'grt_donor_usage.tsv', tel.USAGE_FIELDS, prior['usage_rows'])
            tel.write_jsonl(meta/'grt_events.jsonl', prior['events'])
            stage_io.seal_reconciled_baseline(root)
            tel.write_tsv(meta/'grt_stage_status.tsv', tel.STAGE_FIELDS, [
                dict(stage=f'step{i}', checkpoint_sha256=tel.sha256_file(cp/f'step{i}.json')) for i in (1, 2)])
            baseline, sha = stage_io.reconciled_baseline(root)
            for winner in ('tel-a', 'tel-a', 'tel-b', None):
                q3 = paths['Chr01']
                events, evidence = [], []
                if winner:
                    sources['ds', winner] = 'G'*64
                    card = f'ds:{winner}:Chr01:normal'
                    q3 = [dict(segment_kind='source', length=64, dataset_name='ds', contig_name=winner,
                               orientation='+', source_start=1, source_end=64, source_card_key=card,
                               evidence_ids=[winner]), q3[-1]]
                    events.append(dict(stage='step3', event_id=winner, status='accepted', action='extend_telomere',
                                       chr='Chr01', source_card_key=card, final_path_segment_id=winner,
                                       evidence_ids=[winner], usage_ids=[], edit=dict(terminal='5prime', q2_cut_after=30),
                                       source=dict(dataset='ds', contig=winner, start=1, end=64, orientation='+')))
                    evidence.append(dict(evidence_id=winner, stage='step3', status='accepted'))
                digest = tel.write_fasta_and_sha256(root/'grt/q/q3.fa', [('Chr01', tel.path_sequence(q3, sources))])
                result = dict(stage='step3', donor_set_id='D', q_input_sha256='test', q_output_sha256=digest,
                              q_input_version='q2', q_output_version='q3', baseline_sha256=sha,
                              q_rows=tel.q_rows_for_paths('q3', ['Chr01'], {'Chr01': q3}),
                              events=events, evidence_rows=evidence, usage_rows=[], attempts=[])
                tel.publish_metadata_and_finalize(root, result, sources, tools, tool, q2_records=q2)
                published = tel.read_events(meta/'grt_events.jsonl')
                self.assertEqual(published[0].get('superseded_by_event_id'), winner)
                self.assertEqual(published[0]['status'], 'superseded' if winner else 'accepted')
                self.assertEqual(tel.read_tsv(meta/'grt_donor_usage.tsv')[0]['status'], 'superseded' if winner else 'consumed')
                self.assertEqual(tel.read_tsv(meta/'grt_evidence_registry.tsv')[0]['status'], published[0]['status'])
                self.assertEqual(stage_io.reconciled_baseline(root)[1], sha)
            (baseline/'grt_events.jsonl').write_text('')
            with self.assertRaisesRegex(SystemExit, 'changed post-reconciliation baseline'):
                stage_io.reconciled_baseline(root)
