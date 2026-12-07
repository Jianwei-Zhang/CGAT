"""Trusted-prefix resume and opt-in audit, on tiny local workspaces only."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import lgz_app_package
import lgz_contract
import run_outer_checkpoints as outer
from lgz_core.contract.validation_pass import CHANNEL_ENV
from refinement_bundle_fixture import FIXTURE
from run_all_runner import load_plan
from run_orchestration import breakpoint_index
from runtime_verification import paf_edges
import test_run_all_runner as runner_fixture
import test_run_outer_checkpoints as outer_fixture
from workspace_layout import initialize_workspace


class FastResumeTests(unittest.TestCase):
    def test_breakpoint_skips_missing_upstream_command_and_propagates_policy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = runner_fixture.RunAllRunnerTests().make_workspace(Path(temporary), [
                ('ref:missing', 'exit 40'), ('tail', 'echo "$GPM_SKIP_UPSTREAM_CHECKS" > observed')])
            (root / 'commands/ref:missing.sh').unlink()
            for flag, extra, expected in [('--resume-from', [], '1'), ('--from-stage', ['--strict-verify'], '0')]:
                result = subprocess.run([sys.executable, str(runner_fixture.RUNNER), '--server-dir', str(root),
                                         '--log-style', 'detailed', flag, 'tail', *extra], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('[SKIP_BREAKPOINT] [ref:missing] elapsed=0.000s', result.stdout)
                self.assertEqual((root / 'observed').read_text().strip(), expected)
            with self.assertRaisesRegex(ValueError, 'unknown breakpoint'):
                load_plan(root, 'typo')

    def test_breakpoint_alias_requires_only_direct_fasta_before_child(self):
        ids = ['ref:d', 'lgz_prepare', 'grt_step1', 'grt_step2', 'grt_step3', 'finalize_evidence',
               'refinement', 'telomere_refinement', 'package_full']
        for name, index in [('q0', 1), ('prepare', 1), ('step1', 2), ('step2', 3), ('step3', 4),
                            ('evidence', 5), ('gap', 6), ('refine', 6), ('tel', 7), ('telomere', 7), ('package', 8)]:
            self.assertEqual(breakpoint_index(ids, name), index)
        with tempfile.TemporaryDirectory() as temporary:
            root = runner_fixture.RunAllRunnerTests().make_workspace(Path(temporary), [
                ('ref:absent', 'exit 41'), ('grt_step2', 'touch ran; exit 73')])
            cmd = [sys.executable, str(runner_fixture.RUNNER), '--server-dir', str(root), '--from-stage', 'step2']
            missing = subprocess.run(cmd, text=True, capture_output=True)
            self.assertEqual(missing.returncode, 2)
            self.assertIn('q1.fa', missing.stderr)
            self.assertFalse((root / 'ran').exists())
            q1 = root / 'grt/q/q1.fa'; q1.parent.mkdir(parents=True); q1.write_text('>q\nAA\n')
            self.assertEqual(subprocess.run(cmd, capture_output=True).returncode, 73)
            self.assertTrue((root / 'ran').exists())

    def test_fast_receipt_stats_only_strict_checks_bytes(self):
        helper = outer_fixture.OuterCheckpointTests()
        with tempfile.TemporaryDirectory() as temporary:
            root, fake_bin = helper.make_server(Path(temporary))
            manager = outer.OuterCheckpointManager(root)
            with patch.dict(os.environ, helper.path_environment(fake_bin)), patch.dict(os.environ, CGAT_STRICT_VERIFY='1'):
                prepared = manager.prepare('ref:ds', 'runs/ds_vs_ref/command.sh')
                manager.commit(prepared)
                paf = root / 'runs/ds_vs_ref/result.paf'
                self.assertTrue(manager.validate(prepared)[0]); paf.write_bytes(b'x' * paf.stat().st_size)
                self.assertFalse(manager.validate(prepared)[0])
            with patch.object(outer, 'sha256_file', side_effect=AssertionError('content read')), \
                    patch.object(outer, 'paf_file_identity', side_effect=AssertionError('PAF scan')), \
                    patch.object(manager, 'prepare', side_effect=AssertionError('upstream inputs')):
                self.assertTrue(manager.fast_validate('ref:ds')[0]); paf.unlink()
                self.assertFalse(manager.fast_validate('ref:ds')[0])

    def test_fast_publication_handoff_to_package_and_stale_fallback(self):
        with tempfile.TemporaryDirectory() as temporary:
            tmp = Path(temporary); root = tmp / 'workspace'; layout = initialize_workspace(root)
            for name, content in json.loads(FIXTURE.read_bytes())['files'].items():
                path = layout.path(name); path.parent.mkdir(parents=True, exist_ok=True); path.write_text(content)
            slow = lgz_contract.validate_contract(root, publication=True)
            channel = tmp / 'handoff'
            with patch.object(lgz_contract, '_legacy_validate', side_effect=AssertionError('deep replay')):
                ok, reason = outer.OuterCheckpointManager(root).publish_validated_evidence(channel, 'owner')
                self.assertTrue(ok, reason)
                self.assertEqual(json.loads(layout.path('metadata/grt_contract_summary.json').read_bytes()), slow)
            class AfterValidation(Exception): pass
            with patch.dict(os.environ, {CHANNEL_ENV:str(channel), 'GPM_REPORT_RUN_ID':'owner', 'GPM_REPORT_UNIT_ID':'package_full'}), \
                    patch.object(lgz_app_package, 'validate_source_locators', side_effect=AfterValidation), \
                    patch.object(lgz_contract, 'validate_contract', wraps=lgz_contract.validate_contract) as check:
                with self.assertRaises(AfterValidation):
                    lgz_app_package.build(root, tmp / 'full', True)
                self.assertEqual(check.call_count, 0)
                layout.path('metadata/grt_stage_status.tsv').write_text('corrupt\n')
                with self.assertRaises(lgz_contract.ContractError):
                    lgz_app_package.build(root, tmp / 'full', True)
                self.assertEqual(check.call_count, 1)

    def test_evidence_hashes_reuse_only_matching_stamps(self):
        import hashlib
        from types import SimpleNamespace
        import lgz_evidence_package as producer
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "ref.fa"
            path.write_bytes(b">ref\nAAAA\n")
            cp = root / "grt/checkpoints/donor_freeze.json"
            cp.parent.mkdir(parents=True)
            st = path.stat()
            original = hashlib.sha256(path.read_bytes()).hexdigest()
            cp.write_text(json.dumps({"status": "success", "input_stamps": {path.name:[st.st_size, st.st_mtime_ns]},
                                      "fingerprint_payload": {"inputs":[{"path":path.name, "sha256":original}]}}))
            def cards(_args):
                self.assertEqual(producer.artifact_digest(path), original)
                self.assertEqual(read.call_count, 0)
                path.write_bytes(b">ref\nCCCCC\n")
                expected = hashlib.sha256(path.read_bytes()).hexdigest()
                for _ in range(5):
                    self.assertEqual(producer.artifact_digest(path), expected)
                self.assertEqual(read.call_count, 1)
            with patch.object(producer, "_execute", side_effect=cards), patch.object(producer, "sha256_file", wraps=producer.sha256_file) as read:
                producer.execute(SimpleNamespace(server_dir=root))

    def test_paf_checks_last_row_not_just_first(self):
        with tempfile.TemporaryDirectory() as temporary:
            p = Path(temporary) / 'result.paf'
            p.write_text(outer_fixture.PAF_LINE * 400 + 'short\n')
            with self.assertRaisesRegex(ValueError, 'last PAF row'):
                paf_edges(p)
