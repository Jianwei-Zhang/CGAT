"""Real MUMmer4/minimap2 stage tests on controlled pre-q0 evidence fixtures.

GPM_TEST_MUMMER_BIN selects an existing MUMmer4 bin directory; no installation.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from server.tests.test_q0_admission import EvidenceFixture, dna
from server.tests.test_q0_publication import complete_workspace, run_prepare, PROJECT
from server.tools.lgz_core.common import read_fasta, read_tsv, reverse_complement
from server.tools.lgz_core.source_intervals import SourceAuthorization
from server.tools.lgz_core.stage_io import load_q_paths, source_catalog


def terminal_extension_workspace(directory):
    """Unassigned terminal donor with a bound whole-reference search on both sources."""
    backbone, terminal = dna(50000, 601), "TTTAGGG" * 80
    fixture = EvidenceFixture({"chr1": 60000})
    fixture.reference_sequences = {"chr1": backbone + dna(10000, 602)}
    source = fixture.source("backbone", backbone, dataset="primary")
    donor = fixture.source("tel", backbone[-30000:] + terminal)
    fixture.ref(source, (0, 50000), (0, 50000))
    fixture.ref(donor, (0, 30000), (20000, 50000))
    root = complete_workspace(fixture, directory, unassign=(donor,))
    for ds in (source.dataset, donor.dataset):
        (root / f"runs/{ds}_vs_ref/command.sh").write_text(
            f"minimap2 -c -x asm10 ../../data/reference/ref.fa ../../data/datasets/{ds}.fa > result.paf\n"
        )
    return root, backbone, terminal


def overlap_workspace(directory, *, tail_bp=0):
    fixture = EvidenceFixture({"chr1": 60000 + tail_bp})
    before, overlap, after = dna(13000, 401), dna(12000, 402), dna(13000, 403)
    left = fixture.source("left", before + overlap, dataset="backbone")
    right = fixture.source("right", overlap + after + dna(tail_bp, 404), dataset="backbone")
    # Exterior anchors only leave the junction for actual downstream LGZ.
    fixture.ref(left, (0, 13000), (0, 13000))
    fixture.ref(right, (12000, 25000 + tail_bp), (25000, 38000 + tail_bp))
    fixture.source("bridge", before + overlap + after, dataset="guide")
    root = complete_workspace(fixture, Path(directory))
    return root, before, overlap, after


class RealSourceStructuralPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        selected = os.environ.get("GPM_TEST_MUMMER_BIN")
        cls.tools = {name: str(Path(selected) / name) if selected else shutil.which(name)
                     for name in ("nucmer", "delta-filter", "show-coords")}
        if not shutil.which("minimap2") or not all(value and Path(value).is_file() for value in cls.tools.values()):
            if selected:
                raise RuntimeError("explicit MUMmer4 test environment is incomplete")
            raise unittest.SkipTest("MUMmer4/minimap2 are not installed")
        version = subprocess.run([cls.tools["nucmer"], "--version"], capture_output=True, text=True)
        if not re.search(r"\b4\.\d", version.stdout + version.stderr):
            if selected:
                raise RuntimeError("explicit test environment does not provide MUMmer4")
            raise unittest.SkipTest("default nucmer is not MUMmer4; set GPM_TEST_MUMMER_BIN")

    def run_pipeline(self, root, profile="optimized"):
        for script in ("lgz_step1.py", "lgz_step2.py", "lgz_step3.py"):
            command = [sys.executable, str(PROJECT / "server/tools" / script), "--server-dir", str(root), "--threads", "1"]
            for name, executable in self.tools.items():
                command += ["--"+name, executable]
            if script in {"lgz_step1.py", "lgz_step2.py"}:
                command += ["--execution-profile", profile]
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, f"{script}: {result.stdout}\n{result.stderr}")
        sources = source_catalog(root)
        auth = SourceAuthorization.load(root, sources)
        _, paths, _ = load_q_paths(root, "q3", read_tsv(root / "metadata/grt_q_segments.tsv"), sources)
        auth.validate_paths(paths)
        return dict(read_fasta(root / "grt/q/q3.fa"))

    def test_original_n_adjacency_survives_self_context_in_both_orientations(self):
        for orientation, duplicate in (("+", False), ("-", False), ("+", True), ("-", True)):
            with self.subTest(orientation=orientation, duplicate=duplicate), tempfile.TemporaryDirectory() as directory:
                fixture = EvidenceFixture({"chr1": 50000})
                sequence = dna(23000, 74) + "N" * 137 + dna(22000, 75)
                source = fixture.source("assembly", sequence)
                fixture.ref(source, (0, 23000), (0, 23000), strand=orientation)
                if duplicate:
                    fixture.source("clone", sequence)
                root = complete_workspace(fixture, Path(directory))
                prepared = run_prepare(root)
                self.assertEqual(prepared.returncode, 0, prepared.stderr)
                expected = sequence if orientation == "+" else reverse_complement(sequence)
                self.assertEqual(dict(read_fasta(root / "grt/q/q0.fa")), {"chr1": expected})
                self.assertEqual(self.run_pipeline(root), {"chr1": expected})
                for version in ("q0", "q1", "q2"):
                    self.assertEqual(dict(read_fasta(root / f"grt/q/{version}.fa")), {"chr1": expected})
                candidates = read_tsv(root / "grt/evidence/step1/candidates.tsv")
                self.assertTrue(any(row["reason"] == "self_context_is_not_independent_structural_evidence" for row in candidates))
                if duplicate:
                    self.assertTrue(any(row["reason"] == "guide_confirms_existing_sequence_context" for row in candidates))

    def test_original_n_split_components_merge_only_with_independent_bridge(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = EvidenceFixture({"chr1": 60000})
            before, common, after = dna(13000, 701), dna(12000, 702), dna(13000, 703)
            original = before + common + "N"*137 + common + after
            source = fixture.source("scaffold", original)
            fixture.ref(source, (0, 13000), (0, 13000))
            fixture.ref(source, (37137, 50137), (25000, 38000))
            fixture.source("bridge", before + common + after)
            # Its perfect crossing hit must not suppress the independent
            # bridge's two anchors after equivalent-context rejection.
            fixture.source("clone", original)
            root = complete_workspace(fixture, Path(directory))
            prepared = run_prepare(root)
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
            self.assertEqual(dict(read_fasta(root / "grt/q/q0.fa")), {"chr1": original})
            self.assertEqual(self.run_pipeline(root), {"chr1": before + common + after})
            rows = [row for row in read_tsv(root / "metadata/grt_q_segments.tsv") if row["q_version"] == "q3"]
            self.assertTrue(all(row["dataset_name"] == "scaffold" for row in rows))
            self.assertEqual([(row["source_start"], row["source_end"]) for row in rows], [("1", "25000"), ("37138", "50137")])

    def test_real_cross_dataset_overlap_uses_guide_and_releases_trimmed_source(self):
        for profile in ("baseline", "optimized"):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as directory:
                root, before, overlap, after = overlap_workspace(directory)
                prepared = run_prepare(root)
                self.assertEqual(prepared.returncode, 0, prepared.stderr)
                self.assertEqual(dict(read_fasta(root / "grt/q/q0.fa")), {"chr1": before + overlap + "N"*100 + overlap + after})
                records = self.run_pipeline(root, profile)
                self.assertEqual(records, {"chr1": before + overlap + after})
                proofs = [json.loads(row["parameters_json"]) for row in read_tsv(root / "metadata/grt_evidence_registry.tsv")]
                self.assertTrue(any(p.get("source_overlap_support", {}).get("status") == "supported"
                                    for p in proofs if p.get("source_overlap_support") is not None))
                source_rows = [row for row in read_tsv(root / "metadata/grt_q_segments.tsv") if row["q_version"] == "q3"]
                right_row = next(row for row in source_rows if row["contig_name"] == "right")
                self.assertEqual((right_row["source_start"], right_row["source_end"]), ("12001", "25000"))
                self.assertNotIn("guide", {row["dataset_name"] for row in source_rows})

    def _publication_workspace(self, directory, *, tail_bp=0):
        root, *_ = overlap_workspace(directory, tail_bp=tail_bp)
        (root / 'metadata/reference_chr_locator.tsv').write_text(
            'reference_chr_name\tfasta_relpath\nchr1\tdata/reference/ref.fa\n')
        (root / 'metadata/source_seq_n_regions.tsv').write_text('dataset_name\tseq_name\tstart_bp\tend_bp\tlength_bp\n')
        (root / 'metadata/track_member_orders.tsv').write_text(
            'target_track\ttarget_chr\tmember_dataset\tmember_ctg\tmember_order\n'
            'backbone\tchr1\tbackbone\tleft\t1\nbackbone\tchr1\tbackbone\tright\t2\n')
        prepared = run_prepare(root)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)

        def run_tool(script, tools_dir=PROJECT / 'server/tools', *, reject=False):
            cmd = [sys.executable, str(tools_dir / script), '--server-dir', str(root), '--threads', '1']
            if script != 'lgz_evidence_package.py':
                for name, executable in self.tools.items():
                    cmd.extend(['--' + name, executable])
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if reject:
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                self.assertIn('accepted candidate differs from emitting Step1 event', proc.stderr)
            else:
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            return proc.stdout

        return root, run_tool

    def _write_pre_backlink_step1(self, root, run_tool):
        """Create a consistent historical receipt, without depending on a Git checkout."""
        from server.tools.lgz_core.common import write_tsv, sha256_file
        from server.tools.lgz_core.stage_io import json_hash

        run_tool('lgz_step1.py')
        cp_path = root / 'grt/checkpoints/step1.json'
        cp = json.loads(cp_path.read_bytes())
        cp['fingerprint_payload'].pop('applied_candidate_backlink_version', None)
        cp['input_fingerprint'] = json_hash(cp['fingerprint_payload'])
        rel = 'grt/evidence/step1/candidates.tsv'
        rows = read_tsv(root / rel)
        winner, = [r for r in rows if r['outcome'] == 'accepted']
        winner['event_id'] = ''
        write_tsv(root / rel, list(winner), rows)
        result = root / cp['result_relpath']
        ledger = json.loads(result.read_bytes())
        ledger['input_fingerprint'] = cp['input_fingerprint']
        result.write_text(json.dumps(ledger))
        for key in (rel, cp['result_relpath']):
            cp['output_hashes'][key] = sha256_file(root / key)
        cp_path.write_text(json.dumps(cp))
        status = root / 'metadata/grt_stage_status.tsv'
        stages = read_tsv(status)
        next(r for r in stages if r['stage'] == 'step1')['checkpoint_sha256'] = sha256_file(cp_path)
        write_tsv(status, list(stages[0]), stages)

    @patch.dict(os.environ, GPM_LGZ_STAGE0_DOVETAIL='0')
    def test_opt_out_upgrades_structural_winner_ledger_using_cached_raw_screens(self):
        from server.tools.lgz_core.contract.validator import validate_contract
        from server.tools.lgz_core.stage_cache import checkpoint_result
        from server.tools.run_outer_checkpoints import OuterCheckpointManager

        with tempfile.TemporaryDirectory() as directory:
            # Extend the distal flank past the 1.05 Mb screen margin so this
            # is a real window, not the automatic full-chromosome shortcut.
            root, run_tool = self._publication_workspace(directory, tail_bp=1_050_000)
            self._write_pre_backlink_step1(root, run_tool)
            stage = root / 'grt/evidence/step1'
            checkpoint = root / 'grt/checkpoints/step1.json'
            old = json.loads(checkpoint.read_bytes())
            self.assertIsNotNone(checkpoint_result(root, 'step1', old['input_fingerprint']))
            winner, = [r for r in read_tsv(stage/'candidates.tsv') if r['outcome'] == 'accepted']
            self.assertEqual(winner['event_id'], '')
            edit, = [e for e in map(json.loads, (stage/'events.jsonl').read_text().splitlines()) if e['status'] == 'accepted']
            self.assertEqual(edit['action'], 'delete')
            stats, = stage.glob('mummer/by_chr/*/screen_partitions.tsv')
            keys = {r['input_key'] for r in read_tsv(stats) if r['kind'] == 'gap_windows'}
            self.assertTrue(keys)
            outer = OuterCheckpointManager(root)
            outer.record_lgz_outputs('grt_step1')
            self.assertFalse(outer.fast_validate('grt_step1')[0])
            # Force a rebuild of the aggregate, leaving only the actual raw
            # partitions available. Every old screen key must now be a raw hit.
            shutil.rmtree(root / 'grt/cache/step12/step1/mummer')
            self.assertNotIn('LGZ step1 cache hit:', run_tool('lgz_step1.py'))
            hits = [r for r in read_tsv(stats) if r['kind'] == 'gap_windows']
            self.assertEqual({r['input_key'] for r in hits}, keys)
            self.assertTrue(all(r['evidence_origin'] == 'screen_raw_hit' for r in hits))
            new, = [r for r in read_tsv(stage/'candidates.tsv') if r['outcome'] == 'accepted']
            self.assertEqual((new['candidate_id'], new['event_id']), (winner['candidate_id'], edit['event_id']))
            self.assertIn('LGZ step1 cache hit:', run_tool('lgz_step1.py'))
            outer.record_lgz_outputs('grt_step1')
            self.assertTrue(outer.fast_validate('grt_step1')[0])
            for script in ('lgz_step2.py', 'lgz_step3.py', 'lgz_evidence_package.py'):
                run_tool(script)
            validate_contract(root, publication=True)

    @patch.dict(os.environ, GPM_LGZ_STAGE0_DOVETAIL='0')
    def test_direct_downstream_entry_and_publication_verify_pre_versioned_winners(self):
        from server.tools.lgz_core.common import write_tsv, sha256_file
        from server.tools.run_outer_checkpoints import OuterCheckpointManager

        with tempfile.TemporaryDirectory() as directory:
            root, run_tool = self._publication_workspace(directory)
            self._write_pre_backlink_step1(root, run_tool)
            cp_path = root / 'grt/checkpoints/step1.json'
            old_cp = cp_path.read_bytes()
            rel = 'grt/evidence/step1/candidates.tsv'
            table = root / rel
            original = table.read_bytes()
            rows = read_tsv(table)
            winner, = [r for r in rows if r['outcome'] == 'accepted']
            self.assertFalse(winner['event_id'])
            events = (table.parent / 'events.jsonl').read_text().splitlines()
            edit, = [e for e in map(json.loads, events) if e['status'] == 'accepted']
            self.assertEqual(edit['action'], 'delete')

            def bind_checkpoint():
                path = root / 'metadata/grt_stage_status.tsv'
                stages = read_tsv(path)
                next(r for r in stages if r['stage'] == 'step1')['checkpoint_sha256'] = sha256_file(cp_path)
                write_tsv(path, list(stages[0]), stages)

            def reseal(backlink):
                winner['event_id'] = backlink
                write_tsv(table, list(winner), rows)
                cp = json.loads(old_cp)
                self.assertNotIn('applied_candidate_backlink_version', cp['fingerprint_payload'])
                cp['output_hashes'][rel] = sha256_file(table)
                cp_path.write_text(json.dumps(cp))
                bind_checkpoint()

            # A real pre-v2 ledger with the correct link remains publishable.
            # Leave complete downstream products in place so lack of Step2/3
            # cannot be the reason the historical ledger subsequently fails.
            reseal(edit['event_id'])
            manager = OuterCheckpointManager(root)
            self.assertTrue(manager.validate_lgz_unit('grt_step1')[0])
            for script in ('lgz_step2.py', 'lgz_step3.py', 'lgz_evidence_package.py'):
                run_tool(script)
            summary = root / 'metadata/grt_contract_summary.json'
            summary.unlink()
            for link in ('', 'wrong-emitter'):
                if link:
                    reseal(link)
                else:
                    table.write_bytes(original)
                    cp_path.write_bytes(old_cp)
                    bind_checkpoint()
                for mode in ('0', '1'):
                    with self.subTest(backlink=link, stage0=mode), patch.dict(os.environ, GPM_LGZ_STAGE0_DOVETAIL=mode):
                        for unit in ('grt_step1', 'grt_step12', 'grt_step2', 'grt_step3'):
                            valid, reason = manager.validate_lgz_unit(unit)
                            self.assertFalse(valid, unit)
                            self.assertIn('emitting Step1 event', reason)
                        for script in ('lgz_step2.py', 'lgz_step3.py', 'lgz_evidence_package.py'):
                            run_tool(script, reject=True)
                        valid, reason = manager.publish_validated_evidence(root/'handoff', 'owner')
                        self.assertFalse(valid)
                        self.assertIn('emitting Step1 event', reason)
                        self.assertFalse(summary.exists())

    def test_removed_overlap_becomes_usable_on_another_chromosome(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = EvidenceFixture({"chr1": 60000, "chr2": 70000})
            before, common, after = dna(9000, 500) + dna(4000, 501), dna(12000, 502), dna(13000, 503)
            left = fixture.source("left", before + common, dataset="backbone")
            right = fixture.source("right", common + after, dataset="backbone")
            fixture.ref(left, (0, 13000), (0, 13000))
            fixture.ref(right, (12000, 25000), (25000, 38000))
            # Only the released prefix supports chr2; the chr1 flank remains occupied.
            fixture.ref(right, (0, 12000), (20000, 32000), chromosome="chr2")
            fixture.source("bridge", before[-4000:] + common + after[:4000], dataset="z-guide")
            x_prefix, y_suffix = dna(20000, 504), dna(21000, 505)
            x = fixture.source("x", x_prefix + common[:2000], dataset="chr2_ds")
            y = fixture.source("y", common[-2000:] + y_suffix, dataset="chr2_ds")
            fixture.ref(x, (0, 20000), (0, 20000), chromosome="chr2")
            fixture.ref(y, (2000, 23000), (32000, 53000), chromosome="chr2")
            root = complete_workspace(fixture, Path(directory))
            prepared = run_prepare(root)
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
            frozen = json.loads((root / "metadata/grt_q0_freeze.json").read_text())
            frozen_right = next(row for row in frozen["sources"] if row["source"] == {"dataset": "backbone", "contig": "right"})
            self.assertEqual(frozen_right["available"], [])
            self.assertEqual(frozen_right["occupied"], [{"start": 0, "end": 25000}])
            self.assertEqual(self.run_pipeline(root), {"chr1": before + common + after, "chr2": x_prefix + common + y_suffix})
            q3 = [row for row in read_tsv(root / "metadata/grt_q_segments.tsv") if row["q_version"] == "q3"]
            reused = [row for row in q3 if row["chr"] == "chr2" and row["contig_name"] == "right"]
            self.assertEqual([(row["source_start"], row["source_end"]) for row in reused], [("2001", "10000")])
            decisions = [json.loads(row["parameters_json"]).get("source_interval_authorization")
                         for row in read_tsv(root / "metadata/grt_evidence_registry.tsv")]
            decisions = [row for row in decisions if row]
            self.assertTrue(any(row["status"] == "accepted" and any(
                released["source"] == {"dataset": "backbone", "contig": "right"} and released["intervals"] == [{"start": 0, "end": 12000}]
                for released in row.get("released_source_intervals", [])) for row in decisions))
            self.assertTrue(any(row["status"] == "accepted" and row["target_chr"] == "chr2"
                                and row.get("source") == {"dataset": "backbone", "contig": "right"}
                                and row["added_source_interval"] == {"start": 2000, "end": 10000} for row in decisions))

    def test_evidence_guided_short_q0_component_survives_length_filter(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = EvidenceFixture({"chr1": 200000})
            long, short = dna(130000, 801), dna(1200, 802)
            a, b = fixture.source("long", long, dataset="backbone"), fixture.source("short", short, dataset="backbone")
            fixture.ref(a, (0, len(long)), (0, len(long)))
            fixture.ref(b, (0, len(short)), (150000, 151200))
            root = complete_workspace(fixture, Path(directory))
            prepared = run_prepare(root)
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
            expected = {"chr1": long + "N" * 100 + short}
            self.assertEqual(dict(read_fasta(root / "grt/q/q0.fa")), expected)
            final = self.run_pipeline(root)
            self.assertEqual(len(final["chr1"]), len(expected["chr1"]))
            self.assertEqual(final, expected)
            events = [json.loads(line) for line in (root / "metadata/grt_events.jsonl").read_text().splitlines()]
            retained = [event for event in events if event["stage"] == "step2"
                        and event["reason"] == "q0_supported_short_components_retained"]
            self.assertEqual(len(retained), 1)
            self.assertEqual(retained[0]["edit"]["q0_protection"]["retained_components"], [[130101, 131300]])

    def test_telomere_search_with_no_hits_retains_real_search_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = EvidenceFixture({"chr1": 60000})
            sequence = dna(50000, 601)
            source = fixture.source("backbone", sequence)
            fixture.ref(source, (0, len(sequence)), (0, len(sequence)))
            fixture.source("unrelated_tel", dna(25000, 602) + "TTTAGGG" * 80)
            root = complete_workspace(fixture, Path(directory))
            prepared = run_prepare(root)
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
            self.assertEqual(self.run_pipeline(root), {"chr1": sequence})
            result = json.loads((root/"grt/evidence/step3/result.json").read_bytes())
            searches = {r["evidence_id"]: r for r in result["evidence_rows"] if r["evidence_type"] == "mummer_terminal_search"}
            self.assertEqual(len(searches), 2)
            for terminal in result["terminal_rows"]:
                self.assertEqual((terminal["final_status"], terminal["reason"], terminal["candidate_count"]),
                                 ("unresolved", "no_valid_terminal_candidate", 0))
                self.assertTrue((root/searches[terminal["task_evidence_id"]]["raw_artifact_relpath"]).is_file())
            self.assertEqual({eid for e in result["events"] for eid in e["evidence_ids"]}, set(searches))

    def test_real_terminal_extension_uses_frozen_dtel_and_live_source_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            root, backbone, terminal = terminal_extension_workspace(Path(directory))
            prepared = run_prepare(root)
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
            self.assertEqual(dict(read_fasta(root / "grt/q/q0.fa")), {"chr1": backbone})
            self.assertEqual(self.run_pipeline(root), {"chr1": backbone + terminal})
            ledger = json.loads((root / "grt/evidence/step3/assignment_decisions.json").read_bytes())
            self.assertTrue(any(c["source_contig"] == "tel" and c["outcome"] == "accepted"
                                and c["assignment_decision"]["tier"] == 2
                                and c["assignment_anchor_proof"]["schema"] == "terminal_unique_anchor_v1"
                                for c in ledger))
            terminal_evidence = [row for row in read_tsv(root / "metadata/grt_evidence_registry.tsv")
                                 if row["stage"] == "step3" and row["status"] == "accepted"
                                 and row["evidence_type"] in {"mummer_telomere_anchor", "minimap2_terminal_overlap_validation"}]
            self.assertTrue(terminal_evidence)
            self.assertTrue(all(json.loads(row["parameters_json"])["source_interval_authorization"]["status"] == "accepted"
                                for row in terminal_evidence))


if __name__ == "__main__":
    unittest.main()
