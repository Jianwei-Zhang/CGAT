import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).parents[2]
from server.tests import test_grt_prepare_inputs as prepare_fixture
from server.tests import test_grt_step1 as step1_fixture
from server.tools.grt_prepare_inputs import read_fasta, reverse_complement
from server.tools.grt_core.contract.cross_reference import validate_interval
from server.tools.grt_core.mummer import run_logged
from server.tools.grt_core.repair_common import repair_engine_sha256
from server.tools.grt_core.repair_common import (
    arbitrate,
    evidence_row,
    parse_mummer_coords,
    reject_candidates_spanning_other_gaps,
)
from server.tools.grt_core.step1_engine import (
    arbitrate_structural_candidates,
)
from server.tools.grt_core.repair_mummer import (
    cached_mummer_chromosome,
    grt_mummer_parameters,
    parse_mummer_screen_coords,
    partition_mummer_targets,
    step2_mummer_screen_windows,
    step2_screen_partition_relevant,
)
from server.tools.grt_core.repair_structural import (
    _longest_exact_suffix_prefix,
    _step2_classify_features,
    _step2_edit_scope_decision,
    apply_corrections,
    build_correction_candidates,
    build_dominated_terminal_component_candidates,
    promote_direct_primary_overlap_merges,
    reject_ambiguous_reference_anchors,
)
from server.tools.grt_core.step1_engine import (
    build_step1_candidates,
    build_step1_fallback_candidates,
    step1_strategy,
    step1_strategy_applied,
)
from server.tools.grt_core.step2_engine import (
    build_correction_events,
    project_interval_after_refills,
    reconcile_step1_events_with_step2,
    replay_step2,
)


PREPARE_TOOL = REPO_ROOT / "server/tools/grt_prepare_inputs.py"
STEP1_TOOL = REPO_ROOT / "server/tools/grt_step1.py"
STEP2_TOOL = REPO_ROOT / "server/tools/grt_step2.py"


class GrtRepairStagesTests(unittest.TestCase):
    @staticmethod
    def reconciliation_fixture():
        q1_hash = "q1-hash"
        q2_hash = "q2-hash"
        step1_event = {
            "event_id": "step1-gap",
            "chr": "Chr01",
            "action": "replace",
            "status": "accepted",
            "reason": "simple_gap",
            "edit": {"replacement_kind": "gap"},
            "q_after": {
                "version": "q1", "start": 101, "end": 200,
                "sha256": q1_hash,
            },
        }
        q1_row = {
            "chr": "Chr01", "q_version": "q1",
            "q_start": 101, "q_end": 200, "segment_kind": "gap",
            "evidence_ids_json": "[]",
        }
        step1 = {
            "events": [step1_event], "q_rows": [q1_row],
            "usage_rows": [], "evidence_rows": [],
        }
        step2 = {
            "q_input_version": "q1", "q_input_sha256": q1_hash,
            "q_output_version": "q2", "q_output_sha256": q2_hash,
            "events": [], "q_rows": [],
        }
        return step1, step2

    def test_reconcile_keeps_verified_empty_evidence_gap_surviving_in_q2(self):
        step1, step2 = self.reconciliation_fixture()
        step2["events"].append(
            {
                "event_id": "step2-unresolved", "chr": "Chr01",
                "action": "refill", "status": "unresolved",
                "q_before": {
                    "version": "q1", "start": 101, "end": 200,
                    "sha256": "q1-hash",
                },
                "q_after": {
                    "version": "q2", "start": 121, "end": 220,
                    "sha256": "q2-hash",
                },
                "q_after_projection": "surviving_origin_gap",
            }
        )
        step2["q_rows"].append(
            {
                "chr": "Chr01", "q_version": "q2",
                "q_start": 121, "q_end": 220, "segment_kind": "gap",
                "evidence_ids_json": "[]",
            }
        )

        reconcile_step1_events_with_step2(step1, step2)

        self.assertEqual(step1["events"][0]["status"], "accepted")

    def test_reconcile_keeps_adjacent_step1_gap_rows_surviving_in_q2(self):
        step1, step2 = self.reconciliation_fixture()
        step1["events"][0]["q_after"]["end"] = 300
        step1["q_rows"] = [
            {
                "chr": "Chr01", "q_version": "q1",
                "q_start": 101, "q_end": 200, "segment_kind": "gap",
                "evidence_ids_json": "[]",
            },
            {
                "chr": "Chr01", "q_version": "q1",
                "q_start": 201, "q_end": 300, "segment_kind": "gap",
                "evidence_ids_json": "[]",
            },
        ]
        step2["events"].append(
            {
                "event_id": "step2-unresolved", "chr": "Chr01",
                "action": "correct_boundary", "status": "unresolved",
                "q_before": {
                    "version": "q1", "start": 101, "end": 300,
                    "sha256": "q1-hash",
                },
                "q_after": {
                    "version": "q2", "start": 221, "end": 320,
                    "sha256": "q2-hash",
                },
                "q_after_projection": "surviving_origin_gap",
            }
        )
        step2["q_rows"].extend(
            [
                {
                    "chr": "Chr01", "q_version": "q2",
                    "q_start": 121, "q_end": 220, "segment_kind": "gap",
                    "evidence_ids_json": "[]",
                },
                {
                    "chr": "Chr01", "q_version": "q2",
                    "q_start": 221, "q_end": 320, "segment_kind": "gap",
                    "evidence_ids_json": "[]",
                },
            ]
        )

        reconcile_step1_events_with_step2(step1, step2)
        self.assertEqual(step1["events"][0]["status"], "accepted")

        # Non-contiguous gap rows (hole in q1 span) must still fail closed.
        step1_hole, step2_hole = self.reconciliation_fixture()
        step1_hole["events"][0]["q_after"]["end"] = 300
        step1_hole["q_rows"] = [
            {
                "chr": "Chr01", "q_version": "q1",
                "q_start": 101, "q_end": 190, "segment_kind": "gap",
                "evidence_ids_json": "[]",
            },
            {
                "chr": "Chr01", "q_version": "q1",
                "q_start": 201, "q_end": 300, "segment_kind": "gap",
                "evidence_ids_json": "[]",
            },
        ]
        step2_hole["events"] = list(step2["events"])
        step2_hole["q_rows"] = list(step2["q_rows"])
        with self.assertRaisesRegex(
            SystemExit, "accepted Step1 path segment disappeared in q2"
        ):
            reconcile_step1_events_with_step2(step1_hole, step2_hole)

    def test_reconcile_still_supersedes_gap_with_accepted_step2_replacement(self):
        step1, step2 = self.reconciliation_fixture()
        replacement = {
            "event_id": "step2-refill", "chr": "Chr01",
            "action": "refill", "status": "accepted",
            "q_before": {
                "version": "q1", "start": 101, "end": 200,
                "sha256": "q1-hash",
            },
            "q_after": {
                "version": "q2", "start": 101, "end": 250,
                "sha256": "q2-hash",
            },
        }
        step2["events"].append(replacement)

        reconcile_step1_events_with_step2(step1, step2)

        event = step1["events"][0]
        self.assertEqual(event["status"], "superseded")
        self.assertEqual(event["superseded_by_event_id"], "step2-refill")
        self.assertEqual(replacement["superseded_event_ids"], ["step1-gap"])

    def test_reconcile_still_rejects_unexplained_empty_evidence_gap_loss(self):
        step1, step2 = self.reconciliation_fixture()

        with self.assertRaisesRegex(
            SystemExit, "accepted Step1 path segment disappeared in q2"
        ):
            reconcile_step1_events_with_step2(step1, step2)

    def test_reconcile_rejects_survival_projection_without_q2_gap(self):
        step1, step2 = self.reconciliation_fixture()
        step2["events"].append(
            {
                "event_id": "step2-unresolved", "chr": "Chr01",
                "action": "refill", "status": "unresolved",
                "q_before": {
                    "version": "q1", "start": 101, "end": 200,
                    "sha256": "q1-hash",
                },
                "q_after": {
                    "version": "q2", "start": 121, "end": 220,
                    "sha256": "q2-hash",
                },
                "q_after_projection": "surviving_origin_gap",
            }
        )

        with self.assertRaisesRegex(
            SystemExit, "accepted Step1 path segment disappeared in q2"
        ):
            reconcile_step1_events_with_step2(step1, step2)

    def test_mummer_filter_retains_upstream_repeat_hits(self):
        parameters = grt_mummer_parameters(8)
        self.assertFalse(parameters["delta_filter"]["reference_best"])
        self.assertEqual(parameters["nucmer"]["anchor_mode"], "maxmatch")
        self.assertEqual(parameters["delta_filter"]["min_alignment"], 10_000)

    def test_logged_command_failure_surfaces_stderr_tail(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            command = self.write_executable(
                root / "fail.py",
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "print('specific delta failure', file=sys.stderr)\n"
                "raise SystemExit(7)\n",
            )

            with self.assertRaises(SystemExit) as raised:
                run_logged(
                    [str(command)],
                    root,
                    root / "command.txt",
                    root / "stdout.log",
                    root / "stderr.log",
                )

            message = str(raised.exception)
            self.assertIn("exit code 7", message)
            self.assertIn("stderr_tail='specific delta failure'", message)

    def test_step1_structural_controller_is_reported_as_fixer_only(self):
        self.assertEqual(step1_strategy_applied("no_gaps"), "patcher_result")
        self.assertEqual(
            step1_strategy_applied("partial_success_no_fixer"),
            "patcher_result",
        )
        self.assertEqual(step1_strategy_applied("no_patch_fixer"), "fixer_only")
        self.assertEqual(
            step1_strategy_applied("full_fixer_reuse_patches"),
            "fixer_only",
        )

    def test_mummer_targets_match_upstream_large_and_small_partitioning(self):
        records = {
            "large-a": "A" * 1_000_000,
            "large-b": "A" * 1_200_000,
            **{f"small-{index:02d}": "C" * 900_000 for index in range(12)},
        }

        partitions = partition_mummer_targets(records)

        self.assertEqual(
            [[name for name, _sequence in partition] for partition in partitions],
            [
                ["large-a"],
                ["large-b"],
                [f"small-{index:02d}" for index in range(11)],
                ["small-11"],
            ],
        )

    def test_step2_screen_windows_merge_overlapping_gap_ranges(self):
        sequence = "A" * 800_000 + "N" * 100 + "A" * 399_900 + "N" * 100 + "A" * 800_000

        records, windows = step2_mummer_screen_windows("Chr01", sequence)

        self.assertEqual(len(records), 1)
        name, fragment = records[0]
        self.assertEqual(windows[name], {"start": 290_001, "end": 1_710_100})
        self.assertEqual(len(fragment), 1_420_100)

    def test_screen_coords_project_to_whole_chromosome_and_select_flanks(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            coords = Path(temporary_dir) / "result.coords"
            coords.write_text(
                "1 10000 | 400000 409999 | 10000 10000 | 99.00 | "
                "20000 1020100 | donor-1 screen_0001_490001_1510100\n"
                "10001 20000 | 610101 620100 | 10000 10000 | 99.00 | "
                "20000 1020100 | donor-1 screen_0001_490001_1510100\n",
                encoding="utf-8",
            )
            rows = parse_mummer_screen_coords(
                coords,
                {"screen_0001_490001_1510100": {"start": 490_001, "end": 1_510_100}},
                {"donor-1": {"member_id": "member-1"}},
                {"donor-1": 20_000},
            )

        self.assertEqual(rows[0]["query_min"], 890_000)
        self.assertEqual(rows[1]["query_max"], 1_110_100)
        self.assertTrue(
            step2_screen_partition_relevant(
                [{"start0": 999_999, "end0": 1_000_099}], rows
            )
        )
        self.assertFalse(
            step2_screen_partition_relevant(
                [{"start0": 1_900_000, "end0": 1_900_099}], rows
            )
        )

    def test_header_only_mummer_delta_is_a_valid_zero_hit_partition(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            server = root / "gpm_server"
            donor_path = server / "grt/donor/d0.fa"
            donor_path.parent.mkdir(parents=True)
            (server / "metadata").mkdir(parents=True)
            prepare_fixture.write_fasta(donor_path, [("donor-1", "A" * 20_000)])
            (server / "metadata/grt_donor_fragments.tsv").write_text(
                "fixture\n", encoding="utf-8", newline=""
            )
            execution_log = root / "mummer-execution.log"
            nucmer = self.write_executable(
                root / "nucmer.py",
                rf'''#!/usr/bin/env python3
import sys
from pathlib import Path

args = sys.argv[1:]
prefix = args[args.index('-p') + 1]
reference = args[-2]
query = args[-1]
Path(prefix + '.delta').write_text(
    f'{{reference}} {{query}}\nNUCMER\n', encoding='utf-8', newline=''
)
with Path({str(execution_log)!r}).open('a', encoding='utf-8') as handle:
    handle.write('nucmer\n')
''',
            )
            blocked_tool = self.write_executable(
                root / "must_not_run.py",
                rf'''#!/usr/bin/env python3
import sys
from pathlib import Path

with Path({str(execution_log)!r}).open('a', encoding='utf-8') as handle:
    handle.write('unexpected postprocessor\n')
print('unexpected postprocessor', file=sys.stderr)
raise SystemExit(91)
''',
            )

            def identity(path: Path) -> dict[str, str]:
                return {
                    "resolved": str(path),
                    "sha256": prepare_fixture.sha256(path),
                    "version": "fixture",
                }

            tools = {
                "nucmer": identity(nucmer),
                "delta-filter": identity(blocked_tool),
                "show-coords": identity(blocked_tool),
            }
            member = {
                "donor_set_id": "d0-fixture",
                "member_id": "member-1",
                "dataset_name": "support",
                "contig_name": "donor-1",
                "source_start": "1",
                "source_end": "20000",
                "orientation": "+",
                "fasta_record_name": "donor-1",
                "sequence_sha256": hashlib.sha256(b"A" * 20_000).hexdigest(),
            }
            donor_set = {
                "donor_set_id": "d0-fixture",
                "fasta_relpath": "grt/donor/d0.fa",
                "fasta_sha256": prepare_fixture.sha256(donor_path),
            }

            cache_dir, cache_hit, _chromosome_key = cached_mummer_chromosome(
                server,
                "step1",
                "Chr01",
                "0" * 64,
                "C" * 20_000,
                [],
                donor_set,
                {"donor-1": member},
                {"donor-1": 20_000},
                tools,
                4,
                True,
            )

            self.assertFalse(cache_hit)
            self.assertEqual(execution_log.read_text(encoding="utf-8"), "nucmer\n")
            self.assertEqual((cache_dir / "result.coords").read_bytes(), b"")
            self.assertIn(
                "skipped: nucmer produced no alignments",
                (cache_dir / "delta_filter.command.txt").read_text(encoding="utf-8"),
            )
            self.assertIn(
                "skipped: nucmer produced no alignments",
                (cache_dir / "show_coords.command.txt").read_text(encoding="utf-8"),
            )

            reused_dir, reused, _chromosome_key = cached_mummer_chromosome(
                server,
                "step1",
                "Chr01",
                "0" * 64,
                "C" * 20_000,
                [],
                donor_set,
                {"donor-1": member},
                {"donor-1": 20_000},
                tools,
                4,
                True,
            )
            self.assertTrue(reused)
            self.assertEqual(reused_dir, cache_dir)
            self.assertEqual(execution_log.read_text(encoding="utf-8"), "nucmer\n")

            malformed_nucmer = self.write_executable(
                root / "malformed_nucmer.py",
                r'''#!/usr/bin/env python3
import sys
from pathlib import Path

args = sys.argv[1:]
prefix = args[args.index('-p') + 1]
reference = args[-2]
query = args[-1]
Path(prefix + '.delta').write_text(
    f'{reference} {query}\nNUCMER\n-1\n', encoding='utf-8', newline=''
)
''',
            )
            malformed_tools = {
                **tools,
                "nucmer": identity(malformed_nucmer),
            }
            with self.assertRaises(SystemExit) as raised:
                cached_mummer_chromosome(
                    server,
                    "step1",
                    "Chr02",
                    "0" * 64,
                    "C" * 20_000,
                    [],
                    donor_set,
                    {"donor-1": member},
                    {"donor-1": 20_000},
                    malformed_tools,
                    4,
                    True,
                )
            failure = str(raised.exception)
            self.assertIn("stderr_tail='unexpected postprocessor'", failure)
            self.assertIn("failed_artifacts=", failure)
            self.assertIn("/grt/failed/step1-mummer-", failure)
            self.assertNotIn("/grt/cache/step12/step1/mummer/", failure)

    @staticmethod
    def source_segment(
        dataset: str,
        contig: str,
        length: int,
        orientation: str,
    ) -> dict[str, object]:
        return {
            "segment_kind": "source",
            "length": length,
            "dataset_name": dataset,
            "contig_name": contig,
            "source_start": 1,
            "source_end": length,
            "orientation": orientation,
            "source_card_key": f"{dataset}:{contig}:Chr05:normal",
            "evidence_ids": [f"assignment-{contig}"],
        }

    @staticmethod
    def gap_segment(length: int = 100) -> dict[str, object]:
        return {
            "segment_kind": "gap",
            "length": length,
            "dataset_name": "",
            "contig_name": "",
            "source_start": None,
            "source_end": None,
            "orientation": "",
            "source_card_key": "",
            "evidence_ids": [],
        }

    def test_full_row_screen_negative_can_change_strategy_without_a_winner(self):
        from server.tools.lgz_core.repair_mummer import step1_screen_partition_relevant
        from server.tools.lgz_core.step1_engine import build_step1_candidates
        gap = dict(chr="Q", start0=2_000_000, end0=2_000_100, object_id="gap")
        member = dict(member_id="d", dataset_name="D", contig_name="d", source_start=1, orientation="+")
        rows = [dict(chr="Q", ref_record="d", orientation="+", identity=99., query_aligned=10_000,
                     ref_min=r, ref_max=r+9999, query_min=q, query_max=q+9999, line_number=i)
                for i,(q,r) in enumerate([(900_000,1),(3_100_000,30_000)],1)]
        self.assertFalse(step1_screen_partition_relevant([gap],rows))
        for indexed in (False, True):
            candidates, rejected = build_step1_candidates([gap], rows, {"d": member}, {"d": range(40_000)}, use_index=indexed)
            self.assertEqual([r["reason"] for r in rejected], ["mummer_anchor_distance_gt_1000000"])
            self.assertEqual(step1_strategy(1,len(candidates),0), "full_fixer_reuse_patches")
        self.assertEqual(step1_strategy(1,0,0), "no_patch_fixer")

    def test_grt_server_golden_decisions_match_documented_source_strategies(self):
        golden = json.loads(
            (REPO_ROOT / "server/tests/fixtures/grt_server_golden.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            golden["provenance"]["source"],
            "Genome-Repair-Tools/scripts/gap_analyzer.py",
        )
        for row in golden["step2"]:
            self.assertEqual(
                step1_strategy(
                    row["gap_count"],
                    row["patch_candidate_count"],
                    row["accepted_patch_count"],
                ),
                row["strategy"],
            )
        for row in golden["step3"]:
            error_type, subtype, _features, _score = _step2_classify_features(row["features"])
            self.assertEqual((error_type, subtype), (row["error_type"], row["subtype"]))

    def test_step12_reuses_same_orientation_donor_on_distinct_targets(self):
        def candidate(candidate_id, object_id, chromosome, orientation):
            return {
                "candidate_id": candidate_id,
                "object_id": object_id,
                "chr": chromosome,
                "source_dataset": "support",
                "source_contig": "donor",
                "source_start": 1001,
                "source_end": 2000,
                "orientation": orientation,
                "target_start": 5001,
                "target_end": 5100,
                "input_start": 5001,
                "input_end": 5100,
                "identity": 0.99,
                "aligned_length": 2000,
                "mapq": 60,
                "validation_passed": True,
                "outcome": "candidate",
                "reason": "",
            }

        rows = arbitrate(
            [candidate("c1", "gap-1", "Chr01", "+"), candidate("c2", "gap-2", "Chr02", "+")],
            [],
        )
        self.assertEqual([row["outcome"] for row in rows], ["accepted", "accepted"])
        self.assertEqual(next(row for row in rows if row.get("donor_reuse"))["donor_reuse_of"], "c1")

    def test_step1_direct_patch_prefers_nearest_validated_flanks(self):
        def candidate(candidate_id, input_end, identity):
            return {
                "candidate_id": candidate_id,
                "object_id": "gap-1",
                "chr": "Chr01",
                "source_dataset": "support",
                "source_contig": "donor",
                "source_start": 1001,
                "source_end": 2000,
                "orientation": "+",
                "target_start": 5001,
                "target_end": 5100,
                "input_start": 4901,
                "input_end": input_end,
                "identity": identity,
                "aligned_length": 20_000,
                "mapq": 60,
                "validation_passed": True,
                "direct_patch_anchor_pair": True,
                "outcome": "candidate",
                "reason": "",
            }

        rows = arbitrate(
            [
                candidate("near", 5200, 0.98),
                candidate("far", 25_000, 0.999),
            ],
            [],
        )
        self.assertEqual(next(row for row in rows if row["outcome"] == "accepted")["candidate_id"], "near")

    def test_step1_controller_selects_all_three_grt_branches(self):
        self.assertEqual(step1_strategy(3, 0, 0), "no_patch_fixer")
        self.assertEqual(step1_strategy(3, 4, 0), "full_fixer_reuse_patches")
        self.assertEqual(step1_strategy(3, 4, 2), "partial_success_no_fixer")

    def test_step1_structural_fixer_coalesces_overlapping_gap_edits(self):
        gaps = [
            {"chr": "Chr02", "object_id": "gap-1", "start0": 999, "end0": 1099},
            {"chr": "Chr02", "object_id": "gap-2", "start0": 1499, "end0": 1599},
        ]

        def candidate(candidate_id, object_id, start, end, identity):
            return {
                "candidate_id": candidate_id,
                "chr": "Chr02",
                "object_id": object_id,
                "target_start": 1000 if object_id == "gap-1" else 1500,
                "input_start": start,
                "input_end": end,
                "identity": identity,
                "aligned_length": 20_000,
                "outcome": "candidate",
            }

        rows = arbitrate_structural_candidates(
            [
                candidate("candidate-wide", "gap-1", 1000, 1700, 0.99),
                candidate("candidate-second", "gap-2", 1500, 1800, 0.999),
            ],
            gaps,
        )

        accepted = next(row for row in rows if row["outcome"] == "accepted")
        absorbed = next(row for row in rows if row["candidate_id"] == "candidate-second")
        self.assertEqual(accepted["candidate_id"], "candidate-wide")
        self.assertEqual(accepted["covered_object_ids"], ["gap-1", "gap-2"])
        self.assertEqual(absorbed["outcome"], "conflicted")
        self.assertFalse(accepted["source_consumable"])

    def test_structural_fixer_prefers_largest_type5_overlap(self):
        gap = {"chr": "Chr03", "object_id": "gap-1", "start0": 999, "end0": 1099}

        def candidate(candidate_id, overlap, identity):
            return {
                "candidate_id": candidate_id,
                "chr": "Chr03",
                "object_id": "gap-1",
                "target_start": 1000,
                "input_start": 1000,
                "input_end": 1200,
                "identity": identity,
                "aligned_length": 20_000,
                "error_features": [f"ref_overlap_{overlap}"],
                "outcome": "candidate",
            }

        rows = arbitrate_structural_candidates(
            [candidate("largest-overlap", 30_749, 0.98), candidate("highest-identity", 18_988, 0.999)],
            [gap],
        )
        self.assertEqual(
            next(row for row in rows if row["outcome"] == "accepted")["candidate_id"],
            "largest-overlap",
        )

    def test_step1_fallback_reuses_explicit_donor_source(self):
        member = {
            "member_id": "m-d1",
            "dataset_name": "d0",
            "contig_name": "d1",
            "orientation": "+",
            "source_start": "1",
            "source_end": "2000",
        }
        alignment = {
            "chr": "Chr01",
            "line_number": 1,
            "ref_record": "d1",
            "ref_min": 101,
            "ref_max": 500,
            "query_min": 900,
            "query_max": 1200,
            "query_length": 2000,
            "query_aligned": 301,
            "ref_length": 2000,
            "ref_aligned": 400,
            "identity": 0.99,
            "orientation": "+",
        }
        gap = {"chr": "Chr01", "object_id": "gap-1", "start0": 999, "end0": 1099}
        sources = {("d0", "d1"): "ACGT" * 500}
        candidates = build_step1_fallback_candidates(
            [gap], [alignment], {"d1": member}, sources
        )
        self.assertEqual(len(candidates), 1)
        self.assertTrue(candidates[0]["fallback"])
        self.assertEqual(candidates[0]["action"], "patch")
        self.assertEqual(candidates[0]["fill_sequence"], sources[("d0", "d1")][100:500])
        self.assertEqual(candidates[0]["fallback_strategy"], "correctrefill_source_retry")

    def test_step1_fallback_ignores_mixed_donor_decoy_and_uses_type5(self):
        members = {
            "contig_62": {
                "member_id": "m-contig-62",
                "dataset_name": "flye",
                "contig_name": "contig_62",
                "orientation": "+",
                "source_start": "1",
                "source_end": "1177131",
            },
            "contig_137": {
                "member_id": "m-contig-137",
                "dataset_name": "flye",
                "contig_name": "contig_137",
                "orientation": "+",
                "source_start": "1",
                "source_end": "401698",
            },
        }

        def row(
            line,
            record,
            query_min,
            query_max,
            ref_min,
            ref_max,
            orientation,
        ):
            return {
                "chr": "Chr3",
                "line_number": line,
                "ref_record": record,
                "ref_min": ref_min,
                "ref_max": ref_max,
                "query_min": query_min,
                "query_max": query_max,
                "query_length": 3947119,
                "query_aligned": query_max - query_min + 1,
                "ref_length": int(members[record]["source_end"]),
                "ref_aligned": ref_max - ref_min + 1,
                "identity": 0.99,
                "orientation": orientation,
            }

        gap = {
            "chr": "Chr3",
            "object_id": "chr3-gap-3314786",
            "start0": 3314785,
            "end0": 3314885,
        }
        alignments = [
            row(8, "contig_62", 2418268, 3300256, 23674, 905746, "+"),
            row(9, "contig_62", 3314886, 3616989, 874998, 1177131, "+"),
            row(12, "contig_137", 3297605, 3314785, 384499, 401698, "-"),
        ]

        structural = build_correction_candidates([gap], alignments, members)
        type5 = next(row for row in structural if row["error_type"] == "type5")
        self.assertEqual(len(structural), 1)
        self.assertEqual(type5["source_contig"], "contig_62")
        self.assertTrue(type5["eligible"])
        self.assertEqual(type5["outcome"], "candidate")

        fallback = build_step1_fallback_candidates(
            [gap], alignments, members, sources={}
        )
        self.assertEqual(fallback, [])

    def test_rejected_negative_step1_anchor_order_emits_increasing_evidence_interval(self):
        member = {
            "member_id": "m-d1",
            "dataset_name": "support",
            "contig_name": "d1",
            "orientation": "+",
            "source_start": "1",
            "source_end": "1000000",
        }

        def alignment(line, query_min, query_max, ref_min, ref_max):
            return {
                "chr": "Chr21",
                "line_number": line,
                "ref_record": "d1",
                "ref_min": ref_min,
                "ref_max": ref_max,
                "query_min": query_min,
                "query_max": query_max,
                "query_aligned": query_max - query_min + 1,
                "identity": 0.99,
                "orientation": "-",
            }

        candidates, rejections = build_step1_candidates(
            [{"chr": "Chr21", "object_id": "gap-1", "start0": 149, "end0": 250}],
            [
                alignment(1, 100, 140, 100000, 200000),
                alignment(2, 160, 200, 800000, 900000),
            ],
            {"d1": member},
            {"d1": "A" * 1000000},
        )

        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["outcome"], "rejected")
        self.assertEqual(candidate["reason"], "mummer_anchor_order_or_overlap_invalid")
        self.assertEqual(rejections[0]["reason"], candidate["reason"])
        self.assertEqual((candidate["patch_start"], candidate["patch_end"]), (100000, 900000))
        self.assertEqual((candidate["source_start"], candidate["source_end"]), (100000, 900000))
        self.assertEqual(
            (
                candidate["left_alignment"]["ref_min"],
                candidate["left_alignment"]["ref_max"],
                candidate["right_alignment"]["ref_min"],
                candidate["right_alignment"]["ref_max"],
            ),
            (100000, 200000, 800000, 900000),
        )

        evidence = evidence_row(
            evidence_id="ev-step1-mummer-regression",
            stage="step1",
            evidence_type="mummer_gap_anchor_pair",
            status="rejected",
            q_version="q0",
            q_source_sha256="0" * 64,
            query_relpath="grt/q/q0.fa",
            query_sha256="1" * 64,
            donor_set_id="donor-1",
            target_relpath="grt/donor/d0.fa",
            target_sha256="2" * 64,
            candidate=candidate,
            tool="nucmer/delta-filter/show-coords",
            tool_version="test",
            preset="test",
            parameters={},
            raw_relpath="grt/evidence/step1/coords.tsv",
            raw_sha256="3" * 64,
            coordinate_system="mummer_1_based_closed",
        )
        self.assertEqual((evidence["source_start"], evidence["source_end"]), (100000, 900000))
        self.assertEqual(
            validate_interval(
                evidence["source_start"],
                evidence["source_end"],
                f"evidence {evidence['evidence_id']}.source",
            ),
            (100000, 900000),
        )
        self.assertLessEqual(evidence["source_end"], 1000000)

    def test_valid_negative_step1_anchor_order_keeps_executable_patch_interval(self):
        member = {
            "member_id": "m-d1",
            "dataset_name": "support",
            "contig_name": "d1",
            "orientation": "+",
            "source_start": "1",
            "source_end": "1000000",
        }

        def alignment(line, query_min, query_max, ref_min, ref_max):
            return {
                "chr": "Chr21",
                "line_number": line,
                "ref_record": "d1",
                "ref_min": ref_min,
                "ref_max": ref_max,
                "query_min": query_min,
                "query_max": query_max,
                "query_aligned": query_max - query_min + 1,
                "identity": 0.99,
                "orientation": "-",
            }

        candidates, rejections = build_step1_candidates(
            [{"chr": "Chr21", "object_id": "gap-1", "start0": 149, "end0": 250}],
            [
                alignment(1, 100, 140, 800000, 900000),
                alignment(2, 160, 200, 100000, 200000),
            ],
            {"d1": member},
            {"d1": "A" * 1000000},
        )

        self.assertEqual(rejections, [])
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["outcome"], "candidate")
        self.assertEqual(candidate["reason"], "")
        self.assertEqual((candidate["patch_start"], candidate["patch_end"]), (190001, 809999))
        self.assertEqual((candidate["source_start"], candidate["source_end"]), (190001, 809999))

    def test_step2_classifies_realizable_anchor_pairs_with_type5_overlap_override(self):
        members = {
            "d1": {
                "member_id": "m-d1",
                "dataset_name": "d0",
                "contig_name": "d1",
                "orientation": "+",
                "source_start": "1",
                "source_end": "200000",
            },
            "d2": {
                "member_id": "m-d2",
                "dataset_name": "d0",
                "contig_name": "d2",
                "orientation": "+",
                "source_start": "1",
                "source_end": "200000",
            },
        }

        def row(line, q_start, q_end, ref_start, ref_end, record="d1", orientation="+"):
            return {
                "chr": "Chr01",
                "line_number": line,
                "ref_record": record,
                "ref_min": ref_start,
                "ref_max": ref_end,
                "query_min": q_start,
                "query_max": q_end,
                "query_length": 10000,
                "query_aligned": q_end - q_start + 1,
                "ref_length": 200000,
                "ref_aligned": ref_end - ref_start + 1,
                "identity": 0.99,
                "orientation": orientation,
            }

        gaps = [
            {"chr": "Chr01", "object_id": f"gap-{index}", "start0": start - 1, "end0": start + 99}
            for index, start in enumerate((1001, 2001, 3001, 4501, 5501, 7001), start=1)
        ]
        alignments = [
            row(1, 900, 1200, 100, 400),  # Type1 crossing
            row(2, 1500, 1900, 1000, 1400),
            row(3, 2100, 2500, 1401, 1800, orientation="-"),  # Type2
            row(4, 2500, 2900, 2000, 2400),
            row(5, 3100, 3500, 2401, 2800, record="d2"),  # Type3
            row(6, 3500, 3900, 3000, 3400),
            row(7, 4100, 4500, 4000, 4400),
            row(8, 4600, 5000, 4395, 4800),  # Type5: any reference overlap
            row(9, 5100, 5500, 5000, 5700),
            row(10, 5600, 6000, 5600, 6300),  # Type5: 101 bp overlap (>10%)
            row(11, 6500, 6900, 7000, 7400),
            row(12, 7100, 7500, 8000, 8400, record="d2", orientation="-"),  # Type6
        ]
        candidates = build_correction_candidates(gaps, alignments, members)
        by_gap = {}
        for candidate in candidates:
            by_gap.setdefault(str(candidate["object_id"]), []).append(candidate)
        self.assertEqual(
            {row["error_type"] for rows in by_gap.values() for row in rows},
            {"type1", "type2", "type5"},
        )
        self.assertEqual(by_gap["gap-1"][0]["error_subtype"], "crossing_alignment")
        self.assertTrue(any(row["error_subtype"] == "direction_conflict" for row in by_gap["gap-2"]))
        self.assertTrue(any(row["error_type"] == "type1" for row in by_gap["gap-3"]))
        self.assertTrue(any(row["error_type"] == "type5" for row in by_gap["gap-4"]))
        self.assertTrue(any(row["error_type"] == "type5" for row in by_gap["gap-5"]))
        self.assertTrue(any(row["error_type"] == "type2" for row in by_gap["gap-6"]))
        for object_id in ("gap-2", "gap-6"):
            conflicts = [
                row
                for row in by_gap[object_id]
                if row["error_type"] in {"type2", "type3", "type6"}
            ]
            self.assertTrue(conflicts)
            self.assertTrue(all(row["outcome"] == "rejected" for row in conflicts))
            self.assertTrue(all(not row["validation_passed"] for row in conflicts))
            self.assertTrue(all(not row["eligible"] for row in conflicts))
            self.assertTrue(
                all(
                    row["reason"] == "anchor_pair_source_or_orientation_conflict"
                    for row in conflicts
                )
            )
        self.assertTrue(all(row["repair_mode"] == "aggressive" for rows in by_gap.values() for row in rows))

    def test_reference_repeat_anchor_is_audited_but_not_executable(self):
        def row(line, record, query_start, query_end, ref_start, ref_end):
            return {
                "chr": "Chr04",
                "line_number": line,
                "ref_record": record,
                "query_min": query_start,
                "query_max": query_end,
                "query_aligned": query_end - query_start + 1,
                "ref_min": ref_start,
                "ref_max": ref_end,
                "identity": 0.99,
            }

        alignments = [
            row(1, "Chr04", 1, 20_000, 1, 20_000),
            row(2, "Chr04", 20_101, 40_000, 15_000, 34_899),
            row(3, "Chr02", 1, 20_000, 100_001, 120_000),
        ]
        candidate = {
            "chr": "Chr04",
            "left_line": 1,
            "right_line": 2,
            "structural_target": "reference",
            "outcome": "candidate",
            "eligible": True,
            "validation_passed": True,
            "error_features": ["ref_overlap"],
        }
        reject_ambiguous_reference_anchors([candidate], alignments)
        self.assertEqual(candidate["outcome"], "rejected")
        self.assertEqual(candidate["reason"], "non_unique_reference_anchor:Chr02:3")
        self.assertIn("non_unique_reference_anchor", candidate["error_features"])

    def test_ambiguous_terminal_repeat_can_be_dropped_only_with_full_backbone(self):
        def row(line, record, query_start, query_end, ref_start, ref_end):
            return {
                "chr": "Chr04",
                "line_number": line,
                "ref_record": record,
                "query_min": query_start,
                "query_max": query_end,
                "query_aligned": query_end - query_start + 1,
                "ref_min": ref_start,
                "ref_max": ref_end,
                "identity": 0.99,
                "orientation": "+",
            }

        gap = {"chr": "Chr04", "object_id": "gap-1", "start0": 50_000, "end0": 50_100}
        alignments = [
            row(1, "Chr04", 1, 50_000, 1, 50_000),
            row(2, "Chr02", 1, 50_000, 200_001, 250_000),
            row(3, "Chr04", 50_101, 950_100, 50_001, 950_000),
        ]
        candidates = build_dominated_terminal_component_candidates(
            [gap],
            alignments,
            {"Chr04": 1_000_000, "Chr02": 1_000_000},
            {"Chr04": "A" * 50_000 + "N" * 100 + "C" * 900_000},
        )
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["junction_policy"], "drop_dominated_terminal_component")
        self.assertEqual((candidate["input_start"], candidate["input_end"]), (1, 50_100))
        self.assertEqual(candidate["fill_length"], 0)
        self.assertFalse(candidate["source_consumable"])

        self.assertEqual(
            build_dominated_terminal_component_candidates(
                [gap],
                [alignments[0], alignments[2]],
                {"Chr04": 1_000_000},
                {"Chr04": "A" * 50_000 + "N" * 100 + "C" * 900_000},
            ),
            [],
        )

    def test_window_crossing_cut_keeps_witness_and_unblocks_pairs(self):
        from server.tools.lgz_core.mummer import decode_mummer_line
        member = dict(member_id='m',dataset_name='support',contig_name='d',orientation='+',source_start='1')
        gap = dict(chr='C',object_id='gap',start0=999,end0=1099)
        for start, end, clipped in [(101,2500,True), (1,2500,False), (1,1950,True), (1,3000,False)]:
            def row(n, a, b, x, y):
                raw = f'{a} {b} | {x-start+1} {y-start+1} | {b-a+1} {y-x+1} | 99 | 5000 {end-start+1} | d W'
                return decode_mummer_line(raw,'fixture',n,'step2','C',3000,{'d':member},{'d':5000},
                                          {'W':dict(start=start,end=end)})
            crossing = row(1,1,1950,start,1950 if end<3000 else end)
            left, right = row(2,1,700,200,899), row(3,1501,1800,1100,1399)
            for indexed in (False,True):
                candidates = build_correction_candidates([gap],[crossing,left,right],{'d':member},use_index=indexed)
                self.assertEqual(len(candidates), 2 if clipped else 1)
                c = candidates[0]
                if clipped:
                    self.assertEqual((c['eligible'],c['outcome'],c['reason'],c['repair_reason']),
                                     (False,'rejected','crossing_cut_at_window_edge','crossing_cut_at_window_edge'))
                    self.assertIn(c['reason'],c['error_features'])
                    self.assertTrue(candidates[1]['eligible'])
                else:
                    self.assertTrue(c['eligible'])

    def test_window_structural_cuts_check_final_interval_not_supporting_anchor(self):
        from server.tools.lgz_core.mummer import decode_mummer_line
        member = dict(member_id='m',dataset_name='support',contig_name='d',orientation='+',source_start='1')
        gap = dict(chr='C',object_id='gap',start0=999,end0=1099)
        for edge, expected in [(1199,True),(1200,True),(1201,False),(3000,False)]:
            def row(n, a, b, x, y):
                return decode_mummer_line(f'{a} {b} | {x} {y} | {b-a+1} {y-x+1} | 99 | 5000 {edge} | d W',
                    'fixture',n,'step2','C',3000,{'d':member},{'d':5000},{'W':dict(start=1,end=edge)})
            # Single-base reference overlap projects to 1100; type5 adds 100.
            anchors = [row(1,1,900,1,900),row(2,900,900+edge-1100,1100,edge)]
            c, = build_correction_candidates([gap],anchors,{'d':member})
            self.assertEqual(c['input_end'],1200)
            self.assertEqual(c['eligible'],not expected)
            if expected:
                self.assertEqual((c['reason'],c['repair_reason']),('structural_cut_at_window_edge',)*2)
                self.assertIn(c['reason'],c['error_features'])
        # Test the final gap-cover interval, not just the anchor-derived cut.
        from server.tools.lgz_core.repair_structural import reject_window_cuts
        c.update(_gap_window=(1000,2999,3000),input_start=gap['start0']+1)
        reject_window_cuts([c])
        self.assertEqual(c['reason'],'structural_cut_at_window_edge')

    def test_source_fence_checks_nonwinning_candidates_and_actual_addition(self):
        from server.tools.lgz_core.repair_structural import fence_resolution_partitions
        patch = dict(action='patch', candidate_id='winner', object_id='gap', outcome='candidate',
                     left_line=1,right_line=2,source_dataset='x',source_contig='a',
                     source_start=100,source_end=200,anchor_source_interval=(10,299))
        alternative = dict(patch,candidate_id='alternative',source_contig='b',left_line=3,right_line=4)
        clipped = {4:(2,[(350,350)])}
        triggers = fence_resolution_partitions([patch,alternative],clipped)
        self.assertEqual(list(triggers),[2])
        self.assertEqual(triggers[2][0]['candidate_id'],'alternative')
        for c in [dict(alternative,source_end=351),dict(alternative,anchor_source_interval=(10,380)),
                  dict(alternative,outcome='rejected')]:
            self.assertFalse(fence_resolution_partitions([c],clipped))

    def test_strict_window_decoder_rejects_stale_domain_or_malformed_columns(self):
        from server.tools.lgz_core.mummer import decode_mummer_line
        member = dict(member_id='m',dataset_name='support',contig_name='d')
        line = '1 10 | 10 1 | 10 10 | 99 | 100 20 | d win'
        decode = lambda raw: decode_mummer_line(raw,'coords',7,'step1','win',1000,{'d':member},{'d':100},
                                                 {'win':dict(start=501,end=520)})
        row = decode(line)
        self.assertEqual((row['line_number'],row['query_start'],row['query_end'],row['query_length']),
                         (7,510,501,1000))
        self.assertEqual(row['raw_line'],line)
        for bad in [line.replace('100 20','100 1000'),line.replace('d win','wrong win'),
                    line.replace('d win','d chr'),line.replace('10 1 |','21 1 |'),line+' column',
                    '[invalid header]', 'NUCMER_invalid',line.replace('99','nan')]:
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                decode(bad)

    def test_step2_small_reference_overlap_uses_type5_and_covers_origin_gap(self):
        member = {
            "member_id": "m-d1",
            "dataset_name": "support",
            "contig_name": "donor",
            "orientation": "+",
            "source_start": "1",
            "source_end": "5000",
        }

        def row(line, query_start, query_end, ref_start, ref_end):
            return {
                "chr": "Chr01",
                "line_number": line,
                "ref_record": "d1",
                "ref_min": ref_start,
                "ref_max": ref_end,
                "query_min": query_start,
                "query_max": query_end,
                "query_length": 3000,
                "query_aligned": query_end - query_start + 1,
                "ref_length": 5000,
                "ref_aligned": ref_end - ref_start + 1,
                "identity": 0.99,
                "orientation": "+",
            }

        gap = {"chr": "Chr01", "object_id": "gap-1", "start0": 1000, "end0": 1100}
        candidates = build_correction_candidates(
            [gap],
            [
                row(1, 1, 900, 1, 1000),
                row(2, 1101, 1500, 995, 1300),
            ],
            {"d1": member},
        )

        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["error_type"], "type5")
        self.assertEqual(candidate["classification_reason"], "reference_overlap_with_margin")
        self.assertEqual(candidate["input_start"], 1001)
        self.assertEqual(candidate["input_end"], 1207)
        self.assertLessEqual(candidate["input_start"], candidate["target_start"])
        self.assertGreaterEqual(candidate["input_end"], candidate["target_end"])

    def test_step2_real_chr05_overlap_does_not_delete_the_full_shorter_alignment(self):
        member = {
            "member_id": "m-flye-scaffold-50",
            "dataset_name": "flye",
            "contig_name": "scaffold_50",
            "orientation": "+",
            "source_start": "1",
            "source_end": "30370176",
        }

        def row(line, query_start, query_end, ref_start, ref_end):
            return {
                "chr": "Chr05",
                "line_number": line,
                "ref_record": "flye-scaffold-50",
                "ref_min": ref_start,
                "ref_max": ref_end,
                "query_min": query_start,
                "query_max": query_end,
                "query_length": 30424813,
                "query_aligned": query_end - query_start + 1,
                "ref_length": 30370176,
                "ref_aligned": ref_end - ref_start + 1,
                "identity": 0.9999,
                "orientation": "+",
            }

        gap = {
            "chr": "Chr05",
            "object_id": "gap-real-chr05",
            "start0": 27328070,
            "end0": 27328170,
        }
        candidates = build_correction_candidates(
            [gap],
            [
                row(1, 1, 27318714, 4147, 27322873),
                row(2, 27328171, 30219970, 27312687, 30204494),
            ],
            {"flye-scaffold-50": member},
        )

        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["error_type"], "type5")
        self.assertEqual(candidate["input_start"], 27328071)
        self.assertEqual(candidate["input_end"], 27338456)
        self.assertLess(candidate["input_end"] - candidate["input_start"] + 1, 20_000)

    def test_step2_direct_primary_overlap_keeps_left_and_trims_right(self):
        rng = random.Random(20260809)
        overlap = "".join(rng.choice("ACGT") for _ in range(19_542))
        left_oriented = "".join(rng.choice("ACGT") for _ in range(2_000)) + overlap
        right_oriented = overlap + "".join(rng.choice("ACGT") for _ in range(3_000))
        sources = {
            ("hifiasm", "ptg000004l"): reverse_complement(left_oriented),
            ("hifiasm", "ptg000011l"): reverse_complement(right_oriented),
        }
        path = [
            self.source_segment("hifiasm", "ptg000004l", len(left_oriented), "-"),
            self.gap_segment(),
            self.source_segment("hifiasm", "ptg000011l", len(right_oriented), "-"),
        ]
        gap = {
            "chr": "Chr05",
            "object_id": "gap-real-shape",
            "start0": len(left_oriented),
            "end0": len(left_oriented) + 100,
        }
        candidate = {
            "candidate_id": "type5-real-shape",
            "chr": "Chr05",
            "object_id": gap["object_id"],
            "error_type": "type5",
            "error_features": ["ref_overlap_10187"],
            "outcome": "candidate",
            "input_start": gap["start0"] + 1,
            "input_end": gap["end0"] + 10_287,
            "trim_left": 0,
            "trim_right": 10_287,
            "fill_length": 100,
            "source_dataset": "guide", "source_contig": "bridge", "source_start": 1,
            "source_end": len(left_oriented) + 3000, "orientation": "+",
        }
        sources[("guide", "bridge")] = left_oriented + right_oriented[19542:]

        # The original proposed cut is internal, but the independently proven
        # exact overlap promotes it past the synthetic right end.
        clipped = {**candidate, '_gap_window': (1, int(gap['end0'])+15000, len(left_oriented)+100+len(right_oriented))}
        promote_direct_primary_overlap_merges([gap], [clipped], {'Chr05': path}, sources, 'hifiasm')
        self.assertEqual(clipped['input_end'], int(gap['end0'])+19542)
        self.assertEqual(clipped['source_overlap_support']['status'],'supported')
        self.assertEqual((clipped['reason'],clipped['eligible']),('structural_cut_at_window_edge',False))

        promote_direct_primary_overlap_merges(
            [gap],
            [candidate],
            {"Chr05": path},
            sources,
            "hifiasm",
        )

        self.assertEqual(candidate["junction_policy"], "keep_left_trim_right")
        self.assertEqual(candidate["trim_left"], 0)
        self.assertEqual(candidate["trim_right"], 19_542)
        self.assertEqual(candidate["fill_length"], 0)
        self.assertEqual(candidate["input_start"], len(left_oriented) + 1)
        self.assertEqual(candidate["input_end"], len(left_oriented) + 100 + 19_542)

        candidate["outcome"] = "accepted"
        input_sequence = left_oriented + "N" * 100 + right_oriented
        output_paths, output_records, prototypes, gap_origins = apply_corrections(
            ["Chr05"],
            {"Chr05": path},
            {"Chr05": input_sequence},
            [gap],
            [candidate],
            sources,
        )
        expected = left_oriented + right_oriented[19_542:]
        self.assertEqual(output_records["Chr05"], expected)
        self.assertNotIn("N" * 100, output_records["Chr05"])
        self.assertEqual(gap_origins, {})
        self.assertEqual(prototypes[0]["replacement_length"], 0)
        self.assertEqual(output_paths["Chr05"][0]["source_end"], len(left_oriented))
        self.assertEqual(output_paths["Chr05"][1]["source_start"], 1)
        self.assertEqual(
            output_paths["Chr05"][1]["source_end"],
            len(right_oriented) - 19_542,
        )
        replayed = replay_step2(
            {"Chr05": input_sequence},
            [
                {
                    "status": "accepted",
                    "chr": "Chr05",
                    "edit": {
                        "input_start": candidate["input_start"],
                        "input_end": candidate["input_end"],
                        "replacement_length": 0,
                    },
                }
            ],
            [],
            sources,
        )
        self.assertEqual(replayed, output_records)

    def test_step2_direct_overlap_preserves_nonflush_left_tail(self):
        rng = random.Random(7)
        overlap = "".join(rng.choice("ACGT") for _ in range(1_000))
        left = "".join(rng.choice("ACGT") for _ in range(500)) + overlap + "TTT"
        right = overlap + "".join(rng.choice("ACGT") for _ in range(500))
        sources = {("primary", "left"): left, ("primary", "right"): right}
        path = [
            self.source_segment("primary", "left", len(left), "+"),
            self.gap_segment(),
            self.source_segment("primary", "right", len(right), "+"),
        ]
        gap = {
            "chr": "Chr05",
            "object_id": "gap-shifted",
            "start0": len(left),
            "end0": len(left) + 100,
        }
        candidate = {
            "candidate_id": "type5-shifted",
            "chr": "Chr05",
            "object_id": gap["object_id"],
            "error_type": "type5",
            "error_features": [],
            "outcome": "candidate",
        }
        promote_direct_primary_overlap_merges(
            [gap],
            [candidate],
            {"Chr05": path},
            sources,
            "primary",
            min_overlap=500,
            max_overlap=2_000,
            max_left_trim=5,
        )
        self.assertEqual(candidate["outcome"], "rejected")
        self.assertIn("nonflush_overlap_would_discard_left_tail", candidate["reason"])

    def test_step2_direct_overlap_event_uses_valid_junction_anchor(self):
        gap = {
            "chr": "Chr05",
            "object_id": "gap-direct",
            "start0": 1_000,
            "end0": 1_100,
        }
        candidate = {
            "candidate_id": "candidate-direct",
            "chr": "Chr05",
            "object_id": "gap-direct",
            "outcome": "accepted",
            "action": "delete",
            "classification_reason": "direct_primary_overlap_keep_left_trim_right",
            "input_start": 1_001,
            "input_end": 11_100,
            "source_dataset": "flye",
            "source_contig": "scaffold_50",
            "source_start": 1,
            "source_end": 20_000,
            "orientation": "+",
            "evidence_ids": ["evidence-direct"],
            "usage_ids": ["usage-direct"],
            "error_type": "type5",
            "error_subtype": "medium_ref_overlap",
            "error_features": ["direct_primary_overlap_10000"],
            "confidence": "high",
            "confidence_score": 0.91,
            "gap_in_error_region": True,
            "repair_mode": "aggressive",
            "repair_reason": "conservative_conditions_met",
            "fragment_id": "fragment-flye",
            "junction_policy": "keep_left_trim_right",
            "trim_left": 0,
            "trim_right": 10_000,
            "direct_overlap_bp": 10_000,
            "primary_left_dataset": "hifiasm",
            "primary_left_contig": "ptg000004l",
            "primary_left_orientation": "-",
            "primary_right_dataset": "hifiasm",
            "primary_right_contig": "ptg000011l",
            "primary_right_orientation": "-",
        }
        events, attempts = build_correction_events(
            "run-direct",
            "1" * 64,
            "2" * 64,
            [gap],
            [],
            [candidate],
            [
                {
                    "object_id": "gap-direct",
                    "intermediate_start": 1_001,
                    "intermediate_end": 1_001,
                    "replacement_length": 0,
                }
            ],
            [],
            {},
            {("flye", "scaffold_50"): {"Chr05"}},
        )
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["action"], "delete")
        self.assertEqual((event["q_after"]["start"], event["q_after"]["end"]), (1_001, 1_001))
        self.assertEqual(event["edit"]["replacement_kind"], "none")
        self.assertEqual(event["edit"]["replacement_length"], 0)
        self.assertEqual(event["junction"]["policy"], "keep_left_trim_right")
        self.assertFalse(event["junction"]["support_sequence_inserted"])
        self.assertEqual(attempts[0]["status"], "accepted")

    def test_step2_direct_overlap_rejects_missing_flanks_or_unsafe_cases(self):
        rng = random.Random(11)
        overlap = "".join(rng.choice("ACGT") for _ in range(1_000))
        suffix = "".join(rng.choice("ACGT") for _ in range(200))

        def candidate(error_type: str = "type5") -> dict[str, object]:
            return {
                "candidate_id": f"candidate-{error_type}",
                "chr": "Chr05",
                "object_id": "gap-guard",
                "error_type": error_type,
                "error_features": [],
                "outcome": "candidate",
            }

        cases = [
            (
                "whole_right_source",
                "primary",
                overlap,
                overlap,
                candidate(),
                500,
            ),
            (
                "no_left_outer_flank",
                "support",
                overlap,
                overlap + suffix,
                candidate(),
                500,
            ),
            (
                "non_type5_candidate",
                "primary",
                overlap,
                overlap + suffix,
                candidate("type4"),
                500,
            ),
            (
                "short_overlap",
                "primary",
                overlap[-100:],
                overlap[-100:] + suffix,
                candidate(),
                500,
            ),
        ]
        for name, dataset, left, right, row, minimum in cases:
            with self.subTest(name=name):
                gap = {
                    "chr": "Chr05",
                    "object_id": "gap-guard",
                    "start0": len(left),
                    "end0": len(left) + 100,
                }
                path = [
                    self.source_segment(dataset, "left", len(left), "+"),
                    self.gap_segment(),
                    self.source_segment(dataset, "right", len(right), "+"),
                ]
                promote_direct_primary_overlap_merges(
                    [gap],
                    [row],
                    {"Chr05": path},
                    {(dataset, "left"): left, (dataset, "right"): right},
                    "primary",
                    min_overlap=minimum,
                    max_overlap=2_000,
                    max_left_trim=5,
                )
                self.assertNotIn("junction_policy", row)

    def test_exact_overlap_matcher_returns_longest_terminal_match(self):
        self.assertEqual(_longest_exact_suffix_prefix("AACCGGTT", "GGTTAA", 20), 4)
        self.assertEqual(_longest_exact_suffix_prefix("aacCGGtt", "GGTTAA", 20), 4)
        self.assertEqual(_longest_exact_suffix_prefix("AACCGGTA", "GGTTAA", 20), 0)

    def test_step2_rejects_large_overlap_edit_without_matching_evidence_scope(self):
        safe, reason = _step2_edit_scope_decision(
            "type4",
            {
                "query_overlap_length": 10_000,
                "ref_overlap_length": 0,
            },
            1,
            2_000_000,
        )
        self.assertFalse(safe)
        self.assertEqual(reason, "automatic_edit_exceeds_overlap_evidence")

        safe, reason = _step2_edit_scope_decision(
            "type5",
            {
                "query_overlap_length": 0,
                "ref_overlap_length": 10_000,
            },
            1,
            20_000,
        )
        self.assertTrue(safe)
        self.assertEqual(reason, "")

        safe, reason = _step2_edit_scope_decision(
            "type5",
            {
                "query_overlap_length": 0,
                "ref_overlap_length": 10_576,
            },
            371_491,
            472_872,
        )
        self.assertFalse(safe)
        self.assertEqual(reason, "automatic_edit_exceeds_overlap_evidence")

    def test_apply_corrections_rejects_edit_that_does_not_cover_origin_gap(self):
        gap_segment = {
            "segment_kind": "gap",
            "length": 3000,
            "dataset_name": "",
            "contig_name": "",
            "source_start": None,
            "source_end": None,
            "orientation": "",
            "source_card_key": "",
            "evidence_ids": [],
        }
        gap = {"chr": "Chr01", "object_id": "gap-1", "start0": 1000, "end0": 1100}
        candidate = {
            "candidate_id": "candidate-1",
            "chr": "Chr01",
            "object_id": "gap-1",
            "input_start": 1101,
            "input_end": 1500,
            "outcome": "accepted",
        }
        with self.assertRaisesRegex(SystemExit, "does not cover associated q1 gap"):
            apply_corrections(
                ["Chr01"],
                {"Chr01": [gap_segment]},
                {"Chr01": "N" * 3000},
                [gap],
                [candidate],
                {},
            )

    def test_apply_corrections_keeps_evidence_on_event_not_gap_segment(self):
        sources = {
            ("primary", "left"): "A" * 1_000,
            ("primary", "right"): "C" * 1_000,
        }
        input_path = [
            self.source_segment("primary", "left", 1_000, "+"),
            self.gap_segment(),
            self.source_segment("primary", "right", 1_000, "+"),
        ]
        gap = {"chr": "Chr01", "object_id": "gap-1", "start0": 1_000, "end0": 1_100}
        candidate = {
            "candidate_id": "candidate-1",
            "chr": "Chr01",
            "object_id": "gap-1",
            "input_start": 1_001,
            "input_end": 1_100,
            "outcome": "accepted",
            "evidence_ids": ["evidence-1"],
        }

        output_paths, _records, prototypes, _origins = apply_corrections(
            ["Chr01"],
            {"Chr01": input_path},
            {"Chr01": "A" * 1_000 + "N" * 100 + "C" * 1_000},
            [gap],
            [candidate],
            sources,
        )

        replacement = output_paths["Chr01"][1]
        self.assertEqual(replacement["segment_kind"], "gap")
        self.assertEqual(replacement["evidence_ids"], [])
        self.assertEqual(prototypes[0]["candidate"]["evidence_ids"], ["evidence-1"])

    def make_server(self, root: Path, *, prepare=True) -> Path:
        server = step1_fixture.GrtStep1Tests(
            "test_prepared_q0_has_no_legacy_identity_versions"
        ).make_server(root, prepare=False)
        support_path = server / "data/datasets/support.fa"
        from server.tests.test_q0_admission import dna
        prepare_fixture.write_fasta(
            support_path,
            [
                ("s_assigned", dna(50_000, 806)),
                ("s_unplaced", dna(50_000, 807)),
                ("s_tel_short", "TTTAGGG" * 80),
            ],
        )
        if not prepare:
            return server
        from server.tests.q0_test_support import seed_q0_evidence
        seed_q0_evidence(server)
        completed = subprocess.run(
            [sys.executable, str(PREPARE_TOOL), "--server-dir", str(server)],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return server

    def write_executable(self, path: Path, source: str) -> Path:
        path.write_text(source, encoding="utf-8", newline="")
        path.chmod(0o755)
        return path

    def make_tools(self, root: Path) -> dict[str, Path]:
        minimap = self.write_executable(
            root / "fake_minimap2.py",
            r'''#!/usr/bin/env python3
import csv
import os
import re
import sys
from pathlib import Path

if '--version' in sys.argv:
    print('minimap2 fixture step12 1')
    raise SystemExit(0)

def fasta(path):
    records = []
    name = None
    parts = []
    with open(path, encoding='utf-8') as handle:
        for raw in handle:
            line = raw.strip()
            if line.startswith('>'):
                if name is not None:
                    records.append((name, ''.join(parts)))
                name = line[1:].split()[0]
                parts = []
            elif line:
                parts.append(line)
    if name is not None:
        records.append((name, ''.join(parts)))
    return records

args = sys.argv[1:]
out = args[args.index('-o') + 1] if '-o' in args else None
target_path = args[-2]
if Path(target_path).suffix == '.mmi':
    target_path = Path(target_path).read_text().splitlines()[1]
if '-d' in args:
    Path(args[args.index('-d') + 1]).write_text('FAKE_INDEX\n' + target_path + '\n')
query_path = args[-1]
targets = fasta(target_path)
queries = fasta(query_path)
lines = []
stage = 'step1'
if queries and queries[0][0].startswith('validate__'):
    stage = 'step1_validation'
elif 'step2_refill' in query_path:
    stage = 'step2_refill'
elif '-x' in args and args[args.index('-x') + 1] == 'asm5' and out is None:
    stage = 'step2_screen' if '/step2/' in query_path else 'step1_screen'
with open(os.environ['FAKE_GRT_MINIMAP_LOG'], 'a', encoding='utf-8') as handle:
    handle.write(stage + '\n')

if stage == 'step1_validation' and queries:
    target_name, target_sequence = targets[0]
    gap = re.search(r'N{100,}', target_sequence)
    if gap:
        for name, sequence in queries:
            side = name.rsplit('__', 1)[-1]
            qlen = len(sequence)
            if side == 'L':
                start = gap.start() - qlen
                end = gap.start()
            else:
                start = gap.end()
                end = gap.end() + qlen
            if 0 <= start < end <= len(target_sequence):
                lines.append(
                    f'{name}\t{qlen}\t0\t{qlen}\t+\t{target_name}\t{len(target_sequence)}'
                    f'\t{start}\t{end}\t{qlen}\t{qlen}\t60\tcg:Z:{qlen}M'
                )
elif stage == 'step2_refill' and queries:
    manifest = Path(target_path).with_suffix('.manifest.tsv')
    with manifest.open(encoding='utf-8', newline='') as handle:
        rows = list(csv.DictReader(handle, delimiter='\t'))
    target_name = next(row['fasta_record_name'] for row in rows if row['contig_name'] == 's_unplaced')
    target_length = dict(targets)[target_name].__len__()
    for name, sequence in queries[:2]:
        side = name.rsplit('__', 1)[-1]
        qlen = len(sequence)
        start = 30000 - qlen if side == 'L' else 30200
        end = 30000 if side == 'L' else 30200 + qlen
        lines.append(
            f'{name}\t{qlen}\t0\t{qlen}\t+\t{target_name}\t{target_length}'
            f'\t{start}\t{end}\t{qlen}\t{qlen}\t60\tcg:Z:{qlen}M'
        )
elif stage in ('step1_screen', 'step2_screen') and queries:
    query_name, query_sequence = queries[0]
    gap = re.search(r'N{100,}', query_sequence)
    if gap and targets:
        manifest = Path(target_path).with_suffix('.manifest.tsv')
        target_records = dict(targets)
        if manifest.exists():
            with manifest.open(encoding='utf-8', newline='') as handle:
                rows = list(csv.DictReader(handle, delimiter='\t'))
            ref_name = next(row['fasta_record_name'] for row in rows if row['contig_name'] == 's_unplaced')
        else:
            ref_name = query_name if query_name in target_records else next(iter(target_records))
        ref_length = len(target_records[ref_name])
        query_length = len(query_sequence)
        if stage == 'step1_screen':
            left_end = gap.start()
            left_start = left_end - 9999
            right_start = gap.end() + 1
            right_end = right_start + 9999
            if left_start >= 1 and right_end <= query_length:
                lines.append(
                    f'{query_name}\t{query_length}\t{left_start - 1}\t{left_end}\t+\t{ref_name}\t{ref_length}'
                    f'\t0\t10000\t9900\t10000\t60\tcg:Z:10000M'
                )
                lines.append(
                    f'{query_name}\t{query_length}\t{right_start - 1}\t{right_end}\t+\t{ref_name}\t{ref_length}'
                    f'\t10200\t20200\t9900\t10000\t60\tcg:Z:10000M'
                )
        else:
            query_start = max(1, gap.start() - 4999)
            query_end = min(query_length, query_start + 9999)
            query_start = query_end - 9999
            if query_start >= 1 and query_start <= gap.start() + 1 <= query_end:
                lines.append(
                    f'{query_name}\t{query_length}\t{query_start - 1}\t{query_end}\t+\t{ref_name}\t{ref_length}'
                    f'\t35000\t45000\t9800\t10000\t60\tcg:Z:10000M'
                )

if out is None:
    if lines:
        sys.stdout.write('\n'.join(lines) + '\n')
else:
    with open(out, 'w', encoding='utf-8', newline='') as handle:
        if lines:
            handle.write('\n'.join(lines) + '\n')
''',
        )
        nucmer = self.write_executable(
            root / "fake_nucmer.py",
            r'''#!/usr/bin/env python3
import hashlib
import os
import sys

if '--version' in sys.argv:
    print('nucmer fixture step12 1')
    raise SystemExit(0)
args = sys.argv[1:]
prefix = args[args.index('-p') + 1]
reference = args[-2]
query = args[-1]
stage = 'step2' if '/step2/' in query else 'step1'
with open(query, 'rb') as handle:
    query_hash = hashlib.sha256(handle.read()).hexdigest()
with open(os.environ['FAKE_GRT_MUMMER_LOG'], 'a', encoding='utf-8') as handle:
    handle.write(f'{stage}\t{query_hash}\n')
with open(prefix + '.delta', 'w', encoding='utf-8', newline='') as handle:
    handle.write(f'REFERENCE\t{reference}\nQUERY\t{query}\nSTAGE\t{stage}\n')
''',
        )
        delta_filter = self.write_executable(
            root / "fake_delta_filter.py",
            r'''#!/usr/bin/env python3
import sys
if '--version' in sys.argv:
    print('delta-filter fixture step12 1')
    raise SystemExit(0)
with open(sys.argv[-1], encoding='utf-8') as handle:
    sys.stdout.write(handle.read())
''',
        )
        show_coords = self.write_executable(
            root / "fake_show_coords.py",
            r'''#!/usr/bin/env python3
import csv
import re
import sys
from pathlib import Path

if '--version' in sys.argv:
    print('show-coords fixture step12 1')
    raise SystemExit(0)

def fasta(path):
    records = []
    name = None
    parts = []
    with open(path, encoding='utf-8') as handle:
        for raw in handle:
            line = raw.strip()
            if line.startswith('>'):
                if name is not None:
                    records.append((name, ''.join(parts)))
                name = line[1:].split()[0]
                parts = []
            elif line:
                parts.append(line)
    if name is not None:
        records.append((name, ''.join(parts)))
    return records

values = {}
with open(sys.argv[-1], encoding='utf-8') as handle:
    for line in handle:
        key, value = line.rstrip('\n').split('\t', 1)
        values[key] = value
reference = values['REFERENCE']
query = values['QUERY']
stage = values['STAGE']
query_name, query_sequence = fasta(query)[0]
gap = re.search(r'N{100,}', query_sequence)
if not gap:
    raise SystemExit(0)
manifest = Path(reference).with_suffix('.manifest.tsv')
reference_records = dict(fasta(reference))
if manifest.exists():
    with manifest.open(encoding='utf-8', newline='') as handle:
        rows = list(csv.DictReader(handle, delimiter='\t'))
    ref_name = next(row['fasta_record_name'] for row in rows if row['contig_name'] == 's_unplaced')
else:
    ref_name = query_name if query_name in reference_records else next(iter(reference_records))
ref_length = len(reference_records[ref_name])
query_length = len(query_sequence)
print(f'{reference} {query}')
print('NUCMER')
print('[S1] [E1] | [S2] [E2] | [LEN 1] [LEN 2] | [% IDY] | [LEN R] [LEN Q] | [TAGS]')
print('=' * 80)
if stage == 'step1':
    left_end = gap.start()
    left_start = left_end - 9999
    right_start = gap.end() + 1
    right_end = right_start + 9999
    if left_start >= 1 and right_end <= query_length:
        print(f'1 10000 | {left_start} {left_end} | 10000 10000 | 99.00 | {ref_length} {query_length} | {ref_name} {query_name}')
        print(f'10201 20200 | {right_start} {right_end} | 10000 10000 | 99.00 | {ref_length} {query_length} | {ref_name} {query_name}')
else:
    query_start = max(1, gap.start() - 4999)
    query_end = min(query_length, query_start + 9999)
    query_start = query_end - 9999
    if query_start >= 1 and query_start <= gap.start() + 1 <= query_end:
        print(f'35001 45000 | {query_start} {query_end} | 10000 10000 | 98.00 | {ref_length} {query_length} | {ref_name} {query_name}')
''',
        )
        return {
            "minimap2": minimap,
            "nucmer": nucmer,
            "delta_filter": delta_filter,
            "show_coords": show_coords,
        }

    def run_repair_stages(
        self,
        server: Path,
        tools: dict[str, Path],
        env: dict[str, str],
        threads: int = 2,
        step1_tool: Path = STEP1_TOOL,
        step2_tool: Path = STEP2_TOOL,
        refill_max_length: int = 1_000_000,
        execution_profile: str = "baseline",
    ):
        common = [
            "--server-dir", str(server),
            "--minimap2", str(tools["minimap2"]),
            "--nucmer", str(tools["nucmer"]),
            "--delta-filter", str(tools["delta_filter"]),
            "--show-coords", str(tools["show_coords"]),
            "--threads", str(threads),
            "--execution-profile", execution_profile,
        ]
        first = subprocess.run(
            [sys.executable, str(step1_tool), *common],
            check=False, capture_output=True, text=True, env=env,
        )
        if first.returncode:
            return first
        second = subprocess.run(
            [sys.executable, str(step2_tool), *common, "--step2-mummer-scope", "full", "--max-fill", str(refill_max_length)],
            check=False, capture_output=True, text=True, env=env,
        )
        return subprocess.CompletedProcess(
            second.args, second.returncode,
            first.stdout + second.stdout, first.stderr + second.stderr,
        )

    def run_split_step1_step2(
        self,
        server: Path,
        tools: dict[str, Path],
        env: dict[str, str],
        threads: int = 2,
    ):
        common = [
            "--server-dir", str(server),
            "--minimap2", str(tools["minimap2"]),
            "--nucmer", str(tools["nucmer"]),
            "--delta-filter", str(tools["delta_filter"]),
            "--show-coords", str(tools["show_coords"]),
            "--threads", str(threads),
        ]
        step1 = subprocess.run(
            [sys.executable, str(STEP1_TOOL), *common],
            check=False, capture_output=True, text=True, env=env,
        )
        if step1.returncode:
            return step1, None
        step2 = subprocess.run(
            [sys.executable, str(STEP2_TOOL), *common],
            check=False, capture_output=True, text=True, env=env,
        )
        return step1, step2

    def test_stage_receipts_and_evidence_use_authoritative_partition_query(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from server.tools.lgz_core import repair_mummer as mummer
        from server.tools.lgz_core.step1_engine import execute_step1
        from server.tools.lgz_core.step2_engine import execute_step2
        from server.tools.lgz_core.source_intervals import SourceAuthorization, SourceKey
        # Shrink only test-window geometry. The frozen synthetic chromosomes
        # are ~36 kb; the production margins are covered by separate tests.
        for mode in ('direct', 'patch_fence', 'fixer_fence'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                server = self.make_server(root)
                tools = self.make_tools(root)
                args = SimpleNamespace(server_dir=server, threads=1, repair_mode='aggressive',
                    refill_max_length=1000000, step1_mummer_scope='gap-screen', step2_mummer_scope='gap-screen',
                    execution_profile='optimized', **{k:str(v) for k,v in tools.items()})
                if mode != 'direct':
                    show = tools['show_coords']
                    source = show.read_text().replace("if stage == 'step1':", 'if True:')
                    if mode == 'fixer_fence':
                        # Patch order fails, but this independent type5 pair can
                        # guide a removal. It too must be resolved before use.
                        source = source.replace('10201 20200 |','9995 19994 |')
                    show.write_text(source)
                original = SourceAuthorization.load
                def authority(*a, **kw):
                    auth = original(*a, **kw)
                    if mode != 'direct':
                        auth.fences = {SourceKey('support','s_unplaced'): [(31000,31000)]}
                    return auth
                env_patch = {
                    'FAKE_GRT_MINIMAP_LOG': str(root/'minimap.log'),
                    'FAKE_GRT_MUMMER_LOG': str(root/'mummer.log'),
                }
                if mode != 'direct':
                    env_patch['GPM_LGZ_SCREEN_ALIGNER'] = 'nucmer'
                with patch.dict(os.environ, env_patch), \
                     patch.object(mummer,'STEP1_SCREEN_GUARD_BP',0), \
                     patch.object(mummer,'PATCH_MAX_ANCHOR_DISTANCE',10000), \
                     patch.object(mummer,'CORRECTION_SEARCH_RANGE',0), \
                     patch.object(SourceAuthorization,'load',side_effect=authority):
                    first = execute_step1(args)
                    second = execute_step2(args)
                for stage, result in [('step1',first),('step2',second)]:
                    by_chr = {t['chr']:t for t in result['mummer_scope_receipts']}
                    active = by_chr['Chr01']
                    self.assertEqual(by_chr['Chr02']['scope_reason'],'no_alignment_required')
                    self.assertEqual(active['effective_scope'],'gap-screen')
                    self.assertEqual(active['escalated_partitions'], [] if mode=='direct' else [1])
                    evidence = [e for e in result['evidence_rows'] if e['coordinate_system']=='mummer_1_based_closed']
                    self.assertTrue(evidence)
                    if mode=='fixer_fence' and stage=='step1':
                        self.assertIn('patchrepair_structural_fixer',{e['evidence_type'] for e in evidence})
                    for e in evidence:
                        binding = json.loads(e['parameters_json'])['mummer_window_projection']
                        self.assertEqual(binding['raw_query_kind'],'gap_windows' if mode=='direct' else 'full')
                        self.assertEqual(binding['query_relpath'], e['query_artifact_relpath'])
                        self.assertEqual(binding['map_sha256'],mummer.sha256_file(server/binding['map_relpath']))
                        self.assertEqual(e['query_sha256'],mummer.sha256_file(server/binding['query_relpath']))
                        self.assertEqual(e['target_chr'],'Chr01')
                        from functools import partial
                        from server.tools.lgz_core.contract.validator import validate_mummer_projection
                        from server.tools.lgz_core.contract.artifacts import validate_artifact
                        from server.tools.lgz_core.contract.errors import ContractError
                        validate = partial(validate_mummer_projection, server, e, mummer_maps={},
                                           cached_validate_artifact=partial(validate_artifact,server))
                        validate({'mummer_window_projection':binding})
                        for bad in [{}, {'mummer_window_projection':dict(binding,map_sha256='0'*64)},
                                    {'mummer_window_projection':dict(binding,lines=[0])}]:
                            with self.assertRaises(ContractError):
                                validate(bad)

    def test_independent_step1_then_step2_leave_stage_specific_checkpoints(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            server = self.make_server(root)
            tools = self.make_tools(root)
            env = os.environ.copy()
            env["FAKE_GRT_MINIMAP_LOG"] = str(root / "minimap.log")
            env["FAKE_GRT_MUMMER_LOG"] = str(root / "mummer.log")
            common = ["--server-dir", str(server), "--threads", "2"]
            for key, value in tools.items():
                common += ["--" + key.replace("_", "-"), str(value)]
            step1 = subprocess.run([sys.executable, str(STEP1_TOOL), *common],
                                   capture_output=True, text=True, env=env)
            self.assertEqual(step1.returncode, 0, step1.stderr)
            self.assertTrue((server / "grt/checkpoints/step1.json").is_file())
            self.assertFalse((server / "grt/checkpoints/step2.json").exists())
            self.assertEqual(sorted(p.stem for p in (server / "grt/q").glob("*.fa")), ["q0", "q1"])
            step1_result = json.loads((server / "grt/evidence/step1/result.json").read_text())
            self.assertEqual(step1_result["q_input_version"], "q0")
            self.assertEqual(step1_result["q_input_sha256"], prepare_fixture.sha256(server / "grt/q/q0.fa"))
            q1_hash = prepare_fixture.sha256(server / "grt/q/q1.fa")
            step2 = subprocess.run([sys.executable, str(STEP2_TOOL), *common],
                                   capture_output=True, text=True, env=env)
            self.assertEqual(step2.returncode, 0, step2.stderr)
            self.assertEqual(q1_hash, prepare_fixture.sha256(server / "grt/q/q1.fa"))
            self.assertTrue((server / "grt/checkpoints/step2.json").is_file())
            self.assertFalse((REPO_ROOT / "server/tools/grt_step12.py").exists())
            # Report the coordinates actually selected by this staged fixture, not an inferred gap-width proxy.
            from server.tools.server_report_collect import collect_lgz_result
            from server.tools.report_repair_story import repair_stage
            from server.tools.render_server_report import project_report_facts
            facts = collect_lgz_result(server, step1_result)
            scene = repair_stage(project_report_facts(facts))
            event = next(e for row in scene for e in row["events"] if e["source"])
            self.assertEqual(event["before"], [12000, 12100])
            self.assertEqual(event["after"], [12000, 12200])
            self.assertEqual((event["source"]["start"], event["source"]["end"]), (10000, 10200))
            self.assertEqual([r["source"] for r in event["anchors"]], [[0, 10000], [10200, 20200]])
            self.assertEqual([r["q"] for r in event["anchors"]], [[2000, 12000], [12100, 22100]])
            from report_structural_story import structural_stage
            from render_repair_story import repair_card
            facts2 = collect_lgz_result(server, json.loads((server / "grt/evidence/step2/result.json").read_text()))
            changes = structural_stage(project_report_facts(facts2))
            self.assertEqual(sum(len(row["events"]) for row in changes), 1)
            event = next(e for row in changes for e in row["events"])
            correction, refill = event["history"]
            self.assertEqual((correction["kind"], correction["bp"]), ("gap", 100))
            self.assertNotIn("source", correction)
            self.assertEqual(correction["guide"]["name"], "s_unplaced")
            self.assertEqual(refill["local_before"], [19200,19300])
            self.assertEqual(event["before"], [19200,29200])
            self.assertEqual([a["q"] for a in refill["anchors"]], [[9200,19200],[19300,26400]])
            self.assertEqual(refill["round"], 1)
            card = repair_card({"step2_scene": changes, "inputs":{"assemblies":[]}}, structural=True)
            self.assertEqual(card.count('<template id="step2-inspect-'), 1)
            self.assertIn("引导参照（未写入 q2）：", card)
            self.assertIn("Guide alignment (not inserted):", card)
            self.assertIn("中间序列坐标", card)
            path = server / "grt/evidence/step1/mummer/alignments.tsv"
            with path.open("a") as f:
                f.write("changed since publication\n")
            self.assertEqual(collect_lgz_result(server, step1_result)["step1_anchors"], {})


    def test_optimized_cold_step1_step2_keep_candidates_rejections_and_decisions(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            # Compare execution profiles on the same frozen q0/input identity,
            # not on two independently prepared runs with different evidence IDs.
            seed = self.make_server(root / "input")
            servers = {profile: root / profile / "gpm_server" for profile in ("baseline", "optimized")}
            for server in servers.values():
                shutil.copytree(seed, server)
            tools = self.make_tools(root)
            env = os.environ.copy()
            env["FAKE_GRT_MINIMAP_LOG"] = str(root / "minimap.log")
            env["FAKE_GRT_MUMMER_LOG"] = str(root / "mummer.log")
            for profile, server in servers.items():
                completed = self.run_repair_stages(server, tools, env, execution_profile=profile)
                self.assertEqual(completed.returncode, 0, completed.stderr)
            for q in ("q1", "q2"):
                self.assertEqual(prepare_fixture.sha256(servers["baseline"] / f"grt/q/{q}.fa"),
                                 prepare_fixture.sha256(servers["optimized"] / f"grt/q/{q}.fa"))
            for stage in ("step1", "step2"):
                baseline = servers["baseline"] / "grt/evidence" / stage
                optimized = servers["optimized"] / "grt/evidence" / stage
                left = json.loads((baseline / "result.json").read_text())
                right = json.loads((optimized / "result.json").read_text())
                for key in ("q_rows", "usage_rows", "events", "attempts", "accepted_intervals", "strategies", "classification_rows"):
                    if key in left:
                        self.assertEqual(left[key], right[key], f"{stage}:{key}")
                evidence = lambda result: [
                    {k: v for k, v in row.items() if k != "raw_artifact_sha256"}
                    for row in result["evidence_rows"]
                ]
                self.assertEqual(evidence(left), evidence(right), f"{stage}:evidence")
                for name in ("candidates.tsv", "rejections.tsv", "refill_candidates.tsv", "refill_rejections.tsv"):
                    if (baseline / name).is_file():
                        self.assertEqual((baseline / name).read_bytes(), (optimized / name).read_bytes(), f"{stage}:{name}")

    def test_split_step2_rejects_missing_or_modified_step1_checkpoint_outputs(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            server = self.make_server(root)
            tools = self.make_tools(root)
            env = os.environ.copy()
            env["FAKE_GRT_MINIMAP_LOG"] = str(root / "minimap.log")
            env["FAKE_GRT_MUMMER_LOG"] = str(root / "mummer.log")
            step1, step2 = self.run_split_step1_step2(server, tools, env)
            self.assertEqual(step1.returncode, 0, step1.stderr)
            self.assertEqual(step2.returncode, 0, step2.stderr)
            before = (root / "mummer.log").read_text()
            checkpoint = server / "grt/checkpoints/step1.json"
            from server.tools.grt_core.stage_cache import completed_stage_result
            def handoff():
                return completed_stage_result(server, "step1", consumed_outputs=("grt/q/q1.fa",))
            handoff()
            with self.assertRaisesRegex(SystemExit, "different frozen source authorization"):
                completed_stage_result(server, "step1", consumed_outputs=("grt/q/q1.fa",), source_authorization="other")
            diagnostic = server / "grt/evidence/step1/mummer/alignments.tsv"
            diagnostic.unlink()
            handoff()  # Step2 does not replay producer-only diagnostics.
            with self.assertRaisesRegex(SystemExit, "checkpoint output is missing or changed"):
                completed_stage_result(server, "step1")  # The full producer audit still does.
            for path in (server / "grt/q/q1.fa", server / "grt/evidence/step1/result.json"):
                before_edit = path.read_bytes()
                path.write_bytes(before_edit + b"\n")
                with self.assertRaisesRegex(SystemExit, "checkpoint output is missing or changed"):
                    handoff()
                path.write_bytes(before_edit)
            checkpoint.unlink()
            with self.assertRaisesRegex(SystemExit, "cannot load completed step1 result"):
                completed_stage_result(server, "step1")
            self.assertEqual((root / "mummer.log").read_text(), before)

    def test_refill_limit_invalidates_step2_but_reuses_step1(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            server = self.make_server(root)
            tools = self.make_tools(root)
            env = os.environ.copy()
            env["FAKE_GRT_MINIMAP_LOG"] = str(root / "minimap.log")
            env["FAKE_GRT_MUMMER_LOG"] = str(root / "mummer.log")
            first = self.run_repair_stages(server, tools, env)
            self.assertEqual(first.returncode, 0, first.stderr)
            changed = self.run_repair_stages(server, tools, env, refill_max_length=2_000_000)
            self.assertEqual(changed.returncode, 0, changed.stderr)
            self.assertIn("LGZ step1 cache hit:", changed.stdout)
            self.assertNotIn("LGZ step2 cache hit:", changed.stdout)
            checkpoint = json.loads((server / "grt/checkpoints/step2.json").read_text())
            self.assertEqual(checkpoint["fingerprint_payload"]["refill_parameters"]["max_fill_length"], 2_000_000)
            repeated = self.run_repair_stages(server, tools, env, refill_max_length=2_000_000)
            self.assertEqual(repeated.returncode, 0, repeated.stderr)
            self.assertIn("LGZ step2 cache hit:", repeated.stdout)

    def test_engine_identity_survives_implementation_only_edits(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            runtime = Path(temporary_dir) / "runtime"
            shutil.copytree(REPO_ROOT / "server/tools", runtime,
                            ignore=shutil.ignore_patterns("__pycache__"))
            original = repair_engine_sha256(runtime / "grt_core")
            self.assertEqual(original, repair_engine_sha256())
            for relative in (
                "grt_core/step1_engine.py", "grt_core/step2_engine.py",
                "grt_core/repair_mummer.py", "grt_core/alignment_index.py",
                "grt_core/refill_batch.py", "grt_core/stage_cache.py",
                "grt_step1.py", "grt_step2.py",
            ):
                with self.subTest(relative=relative):
                    path = runtime / relative
                    before = path.read_bytes()
                    path.write_bytes(before + b"\n# identity mutation\n")
                    self.assertEqual(original, repair_engine_sha256(runtime / "grt_core"))
                    path.write_bytes(before)
                    self.assertEqual(original, repair_engine_sha256(runtime / "grt_core"))

    def test_shared_engine_comment_preserves_stage_checkpoints_and_raw_alignments(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            server = self.make_server(root)
            tools = self.make_tools(root)
            minimap_log = root / "minimap.log"
            mummer_log = root / "mummer.log"
            env = os.environ.copy()
            env["FAKE_GRT_MINIMAP_LOG"] = str(minimap_log)
            env["FAKE_GRT_MUMMER_LOG"] = str(mummer_log)
            env["PYTHONPATH"] = os.pathsep.join(
                filter(
                    None,
                    [str(REPO_ROOT / "server/tools"), env.get("PYTHONPATH", "")],
                )
            )
            runtime = root / "runtime"
            shutil.copytree(REPO_ROOT / "server/tools", runtime,
                            ignore=shutil.ignore_patterns("__pycache__"))
            runtime_tool = runtime / "grt_core/step1_engine.py"

            first = self.run_repair_stages(server, tools, env, step1_tool=runtime / "grt_step1.py", step2_tool=runtime / "grt_step2.py")
            self.assertEqual(first.returncode, 0, first.stderr)
            initial_calls = mummer_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(initial_calls), 2)

            repeated = self.run_repair_stages(server, tools, env, step1_tool=runtime / "grt_step1.py", step2_tool=runtime / "grt_step2.py")
            self.assertEqual(repeated.returncode, 0, repeated.stderr)
            self.assertEqual(mummer_log.read_text(encoding="utf-8").splitlines(), initial_calls)

            runtime_tool.write_text(
                runtime_tool.read_text(encoding="utf-8") + "\n# runtime fingerprint mutation\n",
                encoding="utf-8",
                newline="",
            )
            changed = self.run_repair_stages(server, tools, env, step1_tool=runtime / "grt_step1.py", step2_tool=runtime / "grt_step2.py")
            self.assertEqual(changed.returncode, 0, changed.stderr)
            self.assertIn("LGZ step1 cache hit:", changed.stdout)
            # A comment does not change the algorithm or its alignments.
            self.assertEqual(len(mummer_log.read_text(encoding="utf-8").splitlines()), 2)
            checkpoint = json.loads(
                (server / "grt/checkpoints/step2.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                checkpoint["fingerprint_payload"]["engine_sha256"],
                repair_engine_sha256(runtime / "grt_core"),
            )

    def test_fixed_d0_step1_step2_interval_usage_replay_and_resume(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            server = self.make_server(root)
            tools = self.make_tools(root)
            minimap_log = root / "minimap.log"
            mummer_log = root / "mummer.log"
            env = os.environ.copy()
            env["FAKE_GRT_MINIMAP_LOG"] = str(minimap_log)
            env["FAKE_GRT_MUMMER_LOG"] = str(mummer_log)

            self.assertFalse(minimap_log.exists())
            self.assertEqual(len(re.findall(r"N{100,}", dict(read_fasta(server / "grt/q/q0.fa"))["Chr01"])), 2)

            completed = self.run_repair_stages(server, tools, env)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            filter_commands = list(
                (server / "grt/cache/step12").glob(
                    "*/mummer/*/*/delta_filter.command.txt"
                )
            )
            self.assertTrue(filter_commands)
            active_filter_commands = [
                command_file.read_text(encoding="utf-8")
                for command_file in filter_commands
                if not command_file.read_text(encoding="utf-8").startswith("skipped:")
            ]
            self.assertTrue(active_filter_commands)
            for command_text in active_filter_commands:
                self.assertIn(" -l 10000 ", command_text)
                self.assertNotIn(" -r ", command_text)
            self.assertEqual(
                [line.split("\t")[0] for line in mummer_log.read_text(encoding="utf-8").splitlines()],
                ["step1", "step2"],
            )
            mummer_query_hashes = [
                line.split("\t")[1]
                for line in mummer_log.read_text(encoding="utf-8").splitlines()
            ]
            self.assertNotEqual(mummer_query_hashes[0], mummer_query_hashes[1])
            self.assertEqual(
                minimap_log.read_text(encoding="utf-8").splitlines().count("step1_validation"),
                1,
            )
            self.assertEqual(
                minimap_log.read_text(encoding="utf-8").splitlines().count("step2_refill"),
                1,
            )

            recipe = prepare_fixture.read_tsv(server / "metadata/grt_recipe.tsv")[0]
            donor_hash = next(
                row["fasta_sha256"]
                for row in prepare_fixture.read_tsv(server / "metadata/grt_donor_sets.tsv")
                if row["donor_set_id"] == recipe["donor_set_id"]
            )
            stages = prepare_fixture.read_tsv(server / "metadata/grt_stage_status.tsv")
            self.assertEqual(
                [row["stage"] for row in stages],
                ["donor_freeze", "step1", "step2"],
            )
            self.assertEqual({row["donor_set_id"] for row in stages}, {recipe["donor_set_id"]})
            self.assertEqual(stages[-2]["q_input_sha256"], prepare_fixture.sha256(server / "grt/q/q0.fa"))
            self.assertEqual(stages[-1]["q_input_sha256"], prepare_fixture.sha256(server / "grt/q/q1.fa"))
            strategies = prepare_fixture.read_tsv(server / "metadata/grt_step1_strategies.tsv")
            self.assertEqual(
                {row["strategy"] for row in strategies},
                {"partial_success_no_fixer", "no_gaps"},
            )
            self.assertTrue(all(row["strategy_applied"] == "patcher_result" for row in strategies))
            classifications = prepare_fixture.read_tsv(
                server / "metadata/grt_step2_classifications.tsv"
            )
            self.assertTrue(classifications)
            self.assertTrue(all(row["repair_mode"] == "aggressive" for row in classifications))

            evidence = prepare_fixture.read_tsv(server / "metadata/grt_evidence_registry.tsv")
            mummer_evidence = [
                row
                for row in evidence
                if row["evidence_type"]
                in {
                    "mummer_gap_anchor_pair",
                    "mummer_structural_correction",
                }
            ]
            self.assertEqual({row["q_version"] for row in mummer_evidence}, {"q0", "q1"})
            self.assertEqual(
                {
                    row["target_sha256"]
                    for row in mummer_evidence
                    if row["q_version"] == "q0"
                },
                {donor_hash},
            )
            self.assertEqual(
                {
                    row["target_sha256"]
                    for row in mummer_evidence
                    if row["q_version"] == "q1"
                },
                {donor_hash},
            )
            self.assertTrue(all(row["coordinate_system"] == "mummer_1_based_closed" for row in mummer_evidence))

            events = [
                json.loads(line)
                for line in (server / "metadata/grt_events.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            accepted_patch = next(
                event for event in events if event["stage"] == "step1" and event["status"] == "accepted"
            )
            accepted_refill = next(
                event
                for event in events
                if event["stage"] == "step2" and event["action"] == "refill" and event["status"] == "accepted"
            )
            superseded_correction = next(
                event
                for event in events
                if event["stage"] == "step2" and event["action"] == "replace" and event["status"] == "superseded"
            )
            self.assertEqual(accepted_patch["source"]["contig"], "s_unplaced")
            self.assertEqual(accepted_refill["source"]["contig"], "s_unplaced")
            self.assertEqual(accepted_refill["object_id"], accepted_refill["origin_q1_object_id"])
            self.assertNotEqual(accepted_refill["corrected_object_id"], accepted_refill["object_id"])
            self.assertEqual(superseded_correction["superseded_by_event_id"], accepted_refill["event_id"])
            self.assertIn(superseded_correction["event_id"], accepted_refill["superseded_event_ids"])

            refill_evidence = next(
                row for row in evidence if row["evidence_type"] == "corrected_gap_flank_refill"
            )
            self.assertEqual(
                (int(refill_evidence["target_start"]), int(refill_evidence["target_end"])),
                (accepted_refill["q_before"]["start"], accepted_refill["q_before"]["end"]),
            )
            for row in evidence:
                if row["evidence_type"] not in {"corrected_gap_flank_refill", "post_filter_gap_flank_refill"}:
                    continue
                parameters = json.loads(row["parameters_json"])
                self.assertNotIn("corrected_fasta_sha256", parameters)
                projection_path = server / parameters["flank_projection_relpath"]
                payload = projection_path.read_bytes()
                self.assertEqual(hashlib.sha256(payload).hexdigest(), parameters["flank_projection_sha256"])
                projection = json.loads(payload)
                self.assertEqual(projection["query_sha256"], row["query_sha256"])
                self.assertEqual(projection["schema_version"], "grt_refill_flank_projection_v1")
                self.assertTrue(projection["working_q_rows"])
                self.assertTrue(projection["queries"])

            usage = prepare_fixture.read_tsv(server / "metadata/grt_donor_usage.tsv")
            accepted_source_rows = [
                row
                for row in usage
                if row["source_contig"] == "s_unplaced" and row["status"] in {"consumed", "superseded"}
            ]
            intervals = sorted((int(row["source_start"]), int(row["source_end"])) for row in accepted_source_rows)
            for left, right in zip(intervals, intervals[1:]):
                self.assertLess(left[1], right[0])
            self.assertFalse(
                any(
                    row["source_contig"] == "s_unplaced"
                    for row in usage
                    if row["stage"].startswith("step1_")
                )
            )

            q2 = dict(read_fasta(server / "grt/q/q2.fa"))
            self.assertFalse(re.search(r"N{100,}", q2["Chr01"]))
            q1_hash = prepare_fixture.sha256(server / "grt/q/q1.fa")
            q2_hash = prepare_fixture.sha256(server / "grt/q/q2.fa")
            mummer_calls = mummer_log.read_text(encoding="utf-8").splitlines()
            minimap_calls = minimap_log.read_text(encoding="utf-8").splitlines()
            repeated = self.run_repair_stages(server, tools, env)
            self.assertEqual(repeated.returncode, 0, repeated.stderr)
            self.assertEqual(mummer_log.read_text(encoding="utf-8").splitlines(), mummer_calls)
            self.assertEqual(minimap_log.read_text(encoding="utf-8").splitlines(), minimap_calls)
            self.assertEqual(prepare_fixture.sha256(server / "grt/q/q2.fa"), q2_hash)

            with (server / "grt/q/q1.fa").open("a", encoding="utf-8", newline="") as handle:
                handle.write("# injected output hash mismatch\n")
            output_invalidated = self.run_repair_stages(server, tools, env)
            self.assertEqual(output_invalidated.returncode, 0, output_invalidated.stderr)
            self.assertIn("LGZ step1 complete", output_invalidated.stdout)
            self.assertEqual(len(mummer_log.read_text(encoding="utf-8").splitlines()), 2)
            self.assertEqual(prepare_fixture.sha256(server / "grt/q/q1.fa"), q1_hash)
            self.assertEqual(prepare_fixture.sha256(server / "grt/q/q2.fa"), q2_hash)

            parameter_invalidated = self.run_repair_stages(server, tools, env, threads=3)
            self.assertEqual(parameter_invalidated.returncode, 0, parameter_invalidated.stderr)
            # The scheduling budget does not change nucmer's effective -t 1.
            self.assertEqual(len(mummer_log.read_text(encoding="utf-8").splitlines()), 2)
            self.assertEqual(prepare_fixture.sha256(server / "grt/q/q2.fa"), q2_hash)

            nucmer_path = tools["nucmer"]
            nucmer_path.write_text(
                nucmer_path.read_text(encoding="utf-8").replace(
                    "nucmer fixture step12 1",
                    "nucmer fixture step12 2",
                    1,
                ),
                encoding="utf-8",
                newline="",
            )
            tool_invalidated = self.run_repair_stages(server, tools, env, threads=3)
            self.assertEqual(tool_invalidated.returncode, 0, tool_invalidated.stderr)
            self.assertEqual(len(mummer_log.read_text(encoding="utf-8").splitlines()), 4)
            self.assertEqual(prepare_fixture.sha256(server / "grt/q/q2.fa"), q2_hash)

    def test_coords_parser_uses_real_show_coords_columns(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            path = Path(temporary_dir) / "result.coords"
            path.write_text(
                "NUCMER\n"
                "[S1] [E1] | [S2] [E2] | [LEN 1] [LEN 2] | [% IDY] | [LEN R] [LEN Q] | [TAGS]\n"
                "1 10000 | 20000 10001 | 10000 10000 | 98.75 | 50000 60000 | donor Chr01\n",
                encoding="utf-8",
            )
            rows = parse_mummer_coords(
                path,
                "step2",
                "Chr01",
                60000,
                {
                    "donor": {
                        "member_id": "member-1",
                        "dataset_name": "support",
                        "contig_name": "unplaced",
                    }
                },
                {"donor": 50000},
            )
            self.assertEqual(len(rows), 1)
            self.assertAlmostEqual(rows[0]["identity"], 0.9875)
            self.assertEqual(rows[0]["orientation"], "-")
            self.assertEqual((rows[0]["query_min"], rows[0]["query_max"]), (10001, 20000))

    def test_final_q2_projection_accounts_for_earlier_refill_length_change(self):
        refill = {
            "event_id": "refill-1",
            "chr": "Chr01",
            "status": "accepted",
            "edit": {"input_start": 100, "input_end": 199},
            "q_after": {"start": 100, "end": 149},
        }
        self.assertEqual(
            project_interval_after_refills("Chr01", 300, 399, [refill]),
            (250, 349),
        )
        self.assertEqual(
            project_interval_after_refills("Chr01", 1, 99, [refill]),
            (1, 99),
        )
        with self.assertRaisesRegex(SystemExit, "overlapping refill"):
            project_interval_after_refills("Chr01", 150, 250, [refill])

    def test_candidate_cannot_silently_consume_a_second_gap(self):
        candidates = [
            {
                "candidate_id": "candidate-1",
                "stage": "step1",
                "chr": "Chr01",
                "object_id": "gap-1",
                "input_start": 100,
                "input_end": 400,
                "outcome": "candidate",
                "left_line": 1,
                "right_line": 2,
            }
        ]
        gaps = [
            {"chr": "Chr01", "object_id": "gap-1", "start0": 149, "end0": 249},
            {"chr": "Chr01", "object_id": "gap-2", "start0": 299, "end0": 399},
        ]
        rejections = []
        reject_candidates_spanning_other_gaps(candidates, gaps, rejections)
        self.assertEqual(candidates[0]["outcome"], "rejected")
        self.assertEqual(
            candidates[0]["reason"],
            "target_interval_spans_other_gap:gap-2",
        )
        self.assertEqual(rejections[0]["candidate_id"], "candidate-1")


if __name__ == "__main__":
    unittest.main()
