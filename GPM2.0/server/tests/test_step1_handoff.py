"""Step1 consumes the published Q0; evidence production is not part of repair."""
import argparse
from contextlib import redirect_stdout
import io
import os
from collections import Counter
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from server.tests.test_q0_admission import bridge_fixture
from server.tests.test_q0_publication import complete_workspace, run_prepare
from server.tools.lgz_core import repair_runtime as context, stage_io, step1_engine as engine
from server.tools.lgz_core.common import read_fasta, read_tsv
from server.tools.lgz_core.q0_publication import FREEZE, SELECTION


class Step1HandoffTests(unittest.TestCase):
    def prepared(self, parent):
        fixture, truth = bridge_fixture()
        root = complete_workspace(fixture, parent)
        prepared = run_prepare(root)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        return root, truth

    def context(self, root, *, load_q0=True):
        args = argparse.Namespace(server_dir=root, nucmer='nucmer', delta_filter='delta-filter',
                                  show_coords='show-coords', minimap2='minimap2', threads=2)
        with mock.patch.object(context, 'executable_identity', side_effect=lambda name: dict(resolved=name, version='fixture', sha256='0'*64)):
            return context.execution_context(args, load_q0=load_q0)

    def test_consumes_only_step1_data_and_parses_each_input_assembly_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, _ = self.prepared(Path(tmp))
            published = dict(read_fasta(root/'grt/q/q0.fa'))
            dtel, = [root / row['fasta_relpath'] for row in read_tsv(root/'metadata/grt_donor_sets.tsv') if row['donor_kind']=='telomere']
            forbidden = [root/'runs', root/'grt/evidence/q0_prepare', dtel]
            original = Path.open
            def guard(p, *args, **kw):
                self.assertFalse(any(p.is_relative_to(f) for f in forbidden), p)
                return original(p, *args, **kw)
            with mock.patch.object(Path, 'open', guard), mock.patch('server.tools.lgz_core.q0_publication.validate_prepared_q0', side_effect=AssertionError('publication replay')), \
                    mock.patch.object(stage_io, 'read_fasta', wraps=stage_io.read_fasta) as parses:
                data = self.context(root)
            counts = Counter(call.args[0] for call in parses.call_args_list)
            for row in read_tsv(root/'metadata/datasets.tsv'):
                self.assertEqual(counts[root/row['fasta_relpath']], 0)
            self.assertEqual(data['q0_records'], published)

    def test_step2_context_skips_q0_path_reconstruction_and_retains_frozen_occupancy(self):
        import json
        from server.tools.lgz_core.common import sha256_file, write_tsv
        from server.tools.lgz_core.donor_assignment_policy import SNAPSHOT
        from server.tools.lgz_core.stage_schema import STAGE_FIELDS

        with tempfile.TemporaryDirectory() as tmp:
            root, _ = self.prepared(Path(tmp))
            expected = self.context(root)['source_authorization']
            policy = expected.assignment_policy
            snap_path = root / SNAPSHOT
            snap_path.parent.mkdir(parents=True, exist_ok=True)
            snap_path.write_bytes(policy.payload)
            ev_dir = root / 'grt/evidence/step1'
            ev_dir.mkdir(parents=True, exist_ok=True)
            events_path = ev_dir / 'events.jsonl'
            events_path.write_text('', encoding='utf-8')
            cands_path = ev_dir / 'candidates.tsv'
            cands_path.write_text('candidate_id\toutcome\tevent_id\tchr\tobject_id\n', encoding='utf-8')
            cp_path = root / 'grt/checkpoints/step1.json'
            cp_path.parent.mkdir(parents=True, exist_ok=True)
            cp_path.write_text(json.dumps({
                'stage': 'step1',
                'status': 'success',
                'fingerprint_payload': {'assignment_policy': policy.binding},
                'output_hashes': {
                    SNAPSHOT: policy.digest,
                    'grt/evidence/step1/events.jsonl': sha256_file(events_path),
                    'grt/evidence/step1/candidates.tsv': sha256_file(cands_path),
                },
            }), encoding='utf-8')
            recipe = read_tsv(root / 'metadata/grt_recipe.tsv')[0]
            stage_rows = read_tsv(root / 'metadata/grt_stage_status.tsv', STAGE_FIELDS)
            stage_rows.append({
                'stage': 'step1',
                'q_input_version': 'Q0',
                'q_input_sha256': '0' * 64,
                'q_output_version': 'Q1',
                'q_output_sha256': '0' * 64,
                'donor_set_id': recipe['donor_set_id'],
                'status': 'success',
                'checkpoint_relpath': 'grt/checkpoints/step1.json',
                'checkpoint_sha256': sha256_file(cp_path),
            })
            write_tsv(root / 'metadata/grt_stage_status.tsv', STAGE_FIELDS, stage_rows)
            with (mock.patch.object(context, 'load_q_paths', side_effect=AssertionError('Q0 reconstruction')),
                  mock.patch('server.tools.lgz_core.q0_publication.validate_prepared_q0', side_effect=AssertionError('Q0 replay'))):
                data = self.context(root, load_q0=False)
            self.assertNotIn('q0_paths', data)
            self.assertNotIn('q0_records', data)
            self.assertEqual(data['source_authorization'].fingerprint, expected.fingerprint)
            self.assertEqual(data['source_authorization'].q0_intervals, expected.q0_intervals)

    def test_mismatched_consumed_inputs_are_rejected_before_q1(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, _ = self.prepared(Path(tmp))
            donor, = [row['fasta_relpath'] for row in read_tsv(root/'metadata/grt_donor_sets.tsv') if row['donor_kind']=='ordinary']
            source = read_tsv(root/'metadata/datasets.tsv')[0]['fasta_relpath']
            for name in (FREEZE, SELECTION, 'grt/q/q0.fa', 'metadata/grt_donor_fragments.tsv', donor, source):
                with self.subTest(file=name):
                    path = root/name; before = path.read_bytes()
                    path.write_bytes(before + (b'A\n' if name == source else b'\n'))
                    try:
                        with self.assertRaises(SystemExit):
                            self.context(root)
                        self.assertFalse((root/'grt/q/q1.fa').exists())
                    finally:
                        path.write_bytes(before)

    def test_empty_verified_flanks_keep_rejection_without_alignment_artifacts(self):
        from server.tests.test_grt_repair_stages import GrtRepairStagesTests
        fixture = GrtRepairStagesTests()
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp); root = fixture.make_server(parent)
            args = argparse.Namespace(server_dir=root, threads=2, repair_mode="aggressive",
                                      **{k: str(v) for k, v in fixture.make_tools(parent).items()})
            build = engine.build_validation_queries
            def short_patches(candidates, records):
                for row in candidates:
                    if not row["reason"]:
                        row["patch_end"] = row["patch_start"] + 100
                return build(candidates, records)
            with mock.patch.dict(os.environ, FAKE_GRT_MUMMER_LOG=str(parent/'mummer.log')), \
                 mock.patch.object(engine, 'build_validation_queries', short_patches), \
                 mock.patch.object(engine, 'cached_validation_alignment', side_effect=AssertionError('empty mapper dispatch')), redirect_stdout(io.StringIO()):
                result = engine.execute_step1(args)
            directory = root/'grt/evidence/step1'
            rejected = [r for r in read_tsv(directory/'candidates.tsv') if r['reason']=='patch_too_short_for_validation']
            self.assertTrue(rejected)
            self.assertTrue(all(r['outcome']=='rejected' for r in rejected))
            self.assertTrue(any(r['evidence_type']=='mummer_gap_anchor_pair' for r in result['evidence_rows']))
            self.assertFalse(any(r['evidence_type']=='patch_flank_revalidation' for r in result['evidence_rows']))
            files = [p for p in (directory/'validation').rglob('*') if p.is_file()]
            self.assertTrue(files)
            self.assertTrue(all(p.name=='command.txt' and 'skipped:' in p.read_text() for p in files))
            self.assertFalse((root/'grt/cache/step12/step1/validation').exists())

    def test_validation_rows_are_read_once_and_only_matching_flanks_compete(self):
        class Once(list):
            def __iter__(self):
                self.scans += 1
                if self.scans > 1:
                    raise AssertionError('rescanned unrelated validation rows')
                return super().__iter__()
        def hit(cid, side, line, **kw):
            return dict(dict(candidate_id=cid, side=side, line_number=line, mapq=60, identity=1.,
                             qstart=0, qend=200, tstart=0, tend=200, strand='+'), **kw)
        rows = Once([hit('a','L',5, strand='-'), hit('a','L',3, strand='-'), hit('a','L',1, mapq=5),
                     hit('a','R',8), hit('b','L',2), hit('other','R',1)])
        rows.scans = 0
        candidates = [dict(candidate_id=k, chr='chr', object_id=k, target_start=1001, target_end=1200, reason='') for k in ('a','b')]
        rejected=[]
        engine.validate_step1_candidates(candidates, rows, {}, rejected)
        self.assertEqual(rows.scans, 1)
        self.assertEqual([(r['reason'],r['left_line'],r['right_line']) for r in rejected],
                         [('candidate_validation_orientation_conflict',3,8), ('candidate_validation_missing_flank',2,'')])
