import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).parents[2]
from server.tests import test_grt_prepare_inputs as prepare_fixture
from server.tests import test_grt_repair_stages as step12_fixture
from server.tools.grt_prepare_inputs import read_fasta
from server.tools.grt_step3 import verify_final_path


PREPARE_TOOL = REPO_ROOT / "server/tools/grt_prepare_inputs.py"
FINALIZE_TOOL = REPO_ROOT / "server/tools/grt_step3.py"


class GrtTelomereFinalizeTests(unittest.TestCase):
    def write_executable(self, path: Path, source: str) -> Path:
        path.write_text(source, encoding="utf-8", newline="")
        path.chmod(0o755)
        return path

    def make_server(self, root: Path, *, assignment_variant="normal"):
        helper = step12_fixture.GrtRepairStagesTests(
            "test_fixed_d0_step1_step2_interval_usage_replay_and_resume"
        )
        server = helper.make_server(root, prepare=False)
        support_path = server / "data/datasets/support.fa"
        support_records = read_fasta(support_path)
        # Use genuine paired bases for the simulated validation hits. Step 1
        # inserts these 200 support bases between p_cover and p_partial.
        primary = dict(read_fasta(server / "data/datasets/primary.fa"))
        prefix = primary["p_cover"] + dict(support_records)["s_unplaced"][10000:10200] + primary["p_partial"][:2800]
        support_records.extend(
            [
                ("s_tel_assigned", "TTTAGGG" * 100 + "G" * 4300 + prefix),
                ("s_tel_unplaced", "G" * 12000 + primary["p_third"][-3000:] + "G" * 4300 + "CCCTAAA" * 100),
            ]
        )
        prepare_fixture.write_fasta(support_path, support_records)
        locator = prepare_fixture.read_tsv(server / "metadata/source_seq_locator.tsv")
        locator.extend(
            [
                {
                    "dataset_name": "support",
                    "seq_name": name,
                    "fasta_relpath": "data/datasets/support.fa",
                }
                for name in ("s_tel_assigned", "s_tel_unplaced")
            ]
        )
        prepare_fixture.write_tsv(
            server / "metadata/source_seq_locator.tsv",
            ["dataset_name", "seq_name", "fasta_relpath"],
            locator,
        )
        assignments = prepare_fixture.read_tsv(server / "metadata/chr_assignments.tsv")
        assignments.append(
            {
                "dataset_name": "support",
                "seq_name": "s_tel_assigned",
                "seq_length_bp": 20_000,
                "assigned_chr_name": "Chr01",
                "source_orientation": "+",
                "orientation_source": "ref_alignment",
                "support_bp": 20_000,
                "support_percent": "100.000",
                "anchor_start": 1,
            }
        )
        # Install metadata variants before the current q0 freeze. Finalized
        # schema-3 evidence must not be edited to manufacture an assignment.
        assigned = assignments[-1]
        if assignment_variant in {"signed", "signed_weak_secondary"}:
            assigned["anchor_start"] = "-205687"
            secondary = {**assigned, "assigned_chr_name": "Chr02", "anchor_start": "-172703"}
            if assignment_variant == "signed_weak_secondary":
                secondary.update(support_bp=14000, support_percent="70.000")
            assignments.append(secondary)
        elif assignment_variant == "cross_chr":
            assigned["assigned_chr_name"] = "Chr02"
        elif assignment_variant != "normal":
            raise ValueError(assignment_variant)
        prepare_fixture.write_tsv(
            server / "metadata/chr_assignments.tsv",
            [
                "dataset_name",
                "seq_name",
                "seq_length_bp",
                "assigned_chr_name",
                "source_orientation",
                "orientation_source",
                "support_bp",
                "support_percent",
                "anchor_start",
            ],
            assignments,
        )
        with (server / "runs/support_vs_ref/result.paf").open(
            "a", encoding="utf-8", newline=""
        ) as handle:
            handle.write(
                "s_tel_assigned\t20000\t0\t20000\t+\tChr01\t60000\t0\t20000\t20000\t20000\t60\n"
            )
        if assignment_variant in {"signed", "signed_weak_secondary"}:
            with (server / "runs/support_vs_ref/result.paf").open("a", encoding="utf-8") as handle:
                span = 14000 if assignment_variant == "signed_weak_secondary" else 19000
                handle.write(f"s_tel_assigned\t20000\t1000\t{1000 + span}\t+\tChr02\t60000\t100\t{100 + span}"
                             f"\t{span}\t{span}\t60\tcg:Z:{span}M\n")
        from server.tests.q0_test_support import seed_q0_evidence
        seed_q0_evidence(server)
        completed = subprocess.run(
            [sys.executable, str(PREPARE_TOOL), "--server-dir", str(server)],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        step12_tools = helper.make_tools(root)
        env = os.environ.copy()
        env["FAKE_GRT_MINIMAP_LOG"] = str(root / "step12_minimap.log")
        env["FAKE_GRT_MUMMER_LOG"] = str(root / "step12_mummer.log")
        step12 = helper.run_repair_stages(server, step12_tools, env)
        self.assertEqual(step12.returncode, 0, step12.stderr)
        return server

    def make_tools(self, root: Path):
        minimap = self.write_executable(
            root / "fake_tel_minimap2.py",
            r'''#!/usr/bin/env python3
import os
import sys

if '--version' in sys.argv:
    print('minimap2 fixture telomere 1')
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
out = args[args.index('-o') + 1]
target_name, target = fasta(args[-2])[0]
query_name, query = fasta(args[-1])[0]
with open(os.environ['FAKE_TEL_MINIMAP_LOG'], 'a', encoding='utf-8') as handle:
    handle.write(target_name + '\n')
qlen = len(query)
tlen = len(target)
if '__5prime__' in target_name:
    qstart, qend = qlen - 15000, qlen
    tstart, tend = 0, 15000
else:
    qstart, qend = 12000, 15000
    tstart, tend = tlen - 3000, tlen
line = (
    f'{query_name}\t{qlen}\t{qstart}\t{qend}\t+\t{target_name}\t{tlen}'
    f'\t{tstart}\t{tend}\t{tend-tstart}\t{tend-tstart}\t60\tcg:Z:{tend-tstart}M\n'
)
with open(out, 'w', encoding='utf-8', newline='') as handle:
    handle.write(line)
''',
        )
        nucmer = self.write_executable(
            root / "fake_tel_nucmer.py",
            r'''#!/usr/bin/env python3
import os
import sys

if '--version' in sys.argv:
    print('nucmer fixture telomere 1')
    raise SystemExit(0)
args = sys.argv[1:]
prefix = args[args.index('-p') + 1]
reference = args[-2]
query = args[-1]
with open(os.environ['FAKE_TEL_MUMMER_LOG'], 'a', encoding='utf-8') as handle:
    handle.write(query + '\n')
with open(prefix + '.delta', 'w', encoding='utf-8', newline='') as handle:
    handle.write(f'REFERENCE\t{reference}\nQUERY\t{query}\n')
''',
        )
        delta_filter = self.write_executable(
            root / "fake_tel_delta_filter.py",
            r'''#!/usr/bin/env python3
import sys
if '--version' in sys.argv:
    print('delta-filter fixture telomere 1')
    raise SystemExit(0)
with open(sys.argv[-1], encoding='utf-8') as handle:
    sys.stdout.write(handle.read())
''',
        )
        show_coords = self.write_executable(
            root / "fake_tel_show_coords.py",
            r'''#!/usr/bin/env python3
import csv
import sys
from pathlib import Path

if '--version' in sys.argv:
    print('show-coords fixture telomere 1')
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
query_name, query_sequence = fasta(query)[0]
if not query_name.startswith('Chr01__'):
    raise SystemExit(0)
with Path(reference).with_suffix('.manifest.tsv').open(encoding='utf-8', newline='') as handle:
    rows = list(csv.DictReader(handle, delimiter='\t'))
if query_name.endswith('__5prime'):
    contig = 's_tel_assigned'
    ref_start, ref_end = 5001, 20000
    query_start, query_end = 1, 15000
else:
    contig = 's_tel_unplaced'
    ref_start, ref_end = 1, 15000
    query_end = len(query_sequence)
    query_start = query_end - 14999
member = next(row for row in rows if row['contig_name'] == contig)
ref_name = member['fasta_record_name']
ref_length = len(dict(fasta(reference))[ref_name])
print('NUCMER')
print('[S1] [E1] | [S2] [E2] | [LEN 1] [LEN 2] | [% IDY] | [LEN R] [LEN Q] | [TAGS]')
print('=' * 80)
print(
    f'{ref_start} {ref_end} | {query_start} {query_end} | 15000 15000 | 99.50 | '
    f'{ref_length} {len(query_sequence)} | {ref_name} {query_name}'
)
''',
        )
        return {
            "minimap2": minimap,
            "nucmer": nucmer,
            "delta_filter": delta_filter,
            "show_coords": show_coords,
        }

    def run_finalize(self, server: Path, tools, env):
        run_env = dict(env)
        run_env.setdefault("GPM_LGZ_SCREEN_ALIGNER", "nucmer")
        return subprocess.run(
            [
                sys.executable,
                str(FINALIZE_TOOL),
                "--server-dir",
                str(server),
                "--minimap2",
                str(tools["minimap2"]),
                "--nucmer",
                str(tools["nucmer"]),
                "--delta-filter",
                str(tools["delta_filter"]),
                "--show-coords",
                str(tools["show_coords"]),
                "--threads",
                "2",
            ],
            check=False,
            capture_output=True,
            text=True,
            env=run_env,
        )

    def test_assigned_and_unplaced_recovery_unresolved_and_exact_resume(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            server = self.make_server(root)
            tools = self.make_tools(root)
            env = os.environ.copy()
            mummer_log = root / "tel_mummer.log"
            minimap_log = root / "tel_minimap.log"
            env["FAKE_TEL_MUMMER_LOG"] = str(mummer_log)
            env["FAKE_TEL_MINIMAP_LOG"] = str(minimap_log)
            q2 = dict(read_fasta(server / "grt/q/q2.fa"))

            completed = self.run_finalize(server, tools, env)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            stages = prepare_fixture.read_tsv(server / "metadata/grt_stage_status.tsv")
            self.assertEqual(
                [row["stage"] for row in stages],
                [
                    "donor_freeze",
                    "step1",
                    "step2",
                    "step3",
                    "finalize",
                ],
            )
            q3 = dict(read_fasta(server / "grt/q/q3.fa"))
            self.assertEqual(len(q3["Chr01"]), len(q2["Chr01"]) + 5_000)
            self.assertTrue(q3["Chr01"].startswith("TTTAGGG" * 100))
            self.assertEqual(q3["Chr01"][5000:], q2["Chr01"])

            events = [
                json.loads(line)
                for line in (server / "metadata/grt_events.jsonl").read_text(
                    encoding="utf-8"
                ).splitlines()
                if line.strip()
            ]
            tel_events = [row for row in events if row["stage"] == "step3"]
            accepted = [row for row in tel_events if row["status"] == "accepted"]
            unresolved = [row for row in tel_events if row["status"] == "unresolved"]
            self.assertEqual(len(accepted), 1)
            self.assertEqual(len(unresolved), 3)
            self.assertEqual(
                {row["source"]["original_assignment"] for row in accepted},
                {"assigned"},
            )
            self.assertTrue(all(row["final_path_segment_id"] for row in accepted))
            from report_final_story import final_versions
            from workspace_layout import WorkspaceLayout
            from run_orchestration import sha256_file
            versions = final_versions(WorkspaceLayout.detect(server), {"final_fasta_sha256":sha256_file(server/"grt/q/q3.fa")}, {"tools":[]}, None, [], "lgz_only")
            self.assertEqual(versions[0]["fasta"], "grt/q/q3.fa")
            self.assertEqual({c["chr"]:c["length"] for c in versions[0]["tracks"]}, {name:len(seq) for name,seq in q3.items()})
            self.assertFalse(versions[0]["absolute"])
            # The report uses the same admitted event, normalized to half-open positions.
            from server_report_collect import collect_lgz_result
            from report_terminal_story import terminal_scene
            from render_terminal_story import terminal_card
            from render_server_report import project_report_facts
            record=json.loads((server/"grt/evidence/step3/result.json").read_text())
            facts=project_report_facts(collect_lgz_result(server,record))
            data=terminal_scene(facts); by_chr={r["chr"]:r["ends"] for r in data}
            left=by_chr["Chr01"]["5prime"]; right=by_chr["Chr01"]["3prime"]
            self.assertEqual(left["selected"]["cut"],0)
            self.assertEqual(left["selected"]["span"],[0,5000])
            self.assertEqual(left["q3_signals"],[[0,700]])
            self.assertEqual(left["candidates"][0]["signals"],[[0,700]])
            hit = left["candidates"][0]["alignment"]["hits"][0]
            self.assertEqual(hit["q2"], [0, 15000])
            self.assertTrue(hit["selected"])
            self.assertFalse(hit["failed"])
            self.assertEqual(right["q3_signals"], [])
            self.assertEqual(right["state"], "unresolved")
            ledger = json.loads((server / "grt/evidence/step3/assignment_decisions.json").read_bytes())
            self.assertTrue(any(c["reason"] == "unplaced_terminal_anchor_not_unique" for c in ledger))
            self.assertEqual(by_chr["Chr02"]["5prime"]["state"],"unresolved")
            preview=terminal_card({"inputs":{"assemblies":[]},"terminal_scene":data})
            self.assertEqual(preview.count('<button class="tel-end"'),4)
            self.assertEqual(preview.count('>TEL</button>'),1)
            self.assertEqual(preview.count('<polygon'),2)
            # The overlap includes the Step 1 patch. Extending must retain
            # its original bases and provenance, not supersede the patch.
            patch = next(row for row in events if row["stage"] == "step1" and row["status"] == "accepted")
            self.assertTrue(patch["final_path_segment_id"])
            self.assertNotIn(patch["event_id"], accepted[0].get("superseded_event_ids", []))

            terminal_rows = prepare_fixture.read_tsv(
                server / "grt/evidence/step3/terminal_status.tsv"
            )
            self.assertEqual(
                sum(row["final_status"] == "recovered" for row in terminal_rows), 1
            )
            self.assertEqual(
                sum(row["final_status"] == "unresolved" for row in terminal_rows), 3
            )
            final_path = json.loads(
                (server / "metadata/grt_final_path.json").read_text(encoding="utf-8")
            )
            tel_segments = [
                segment
                for chromosome in final_path["chromosomes"]
                for segment in chromosome["segments"]
                if segment["kind"] == "telomere"
            ]
            self.assertEqual(len(tel_segments), 1)
            sources = {
                (row["dataset_name"], name): sequence
                for row in prepare_fixture.read_tsv(server / "metadata/datasets.tsv")
                for name, sequence in read_fasta(server / row["fasta_relpath"])
            }
            verify_final_path(final_path, q3, sources)
            evidence = prepare_fixture.read_tsv(
                server / "metadata/grt_evidence_registry.tsv"
            )
            tel_evidence = [row for row in evidence if row["stage"] == "step3"]
            self.assertTrue(
                any(row["evidence_type"] == "mummer_telomere_anchor" for row in tel_evidence)
            )
            self.assertTrue(
                any(
                    row["evidence_type"] == "minimap2_terminal_overlap_validation"
                    for row in tel_evidence
                )
            )
            for row in tel_evidence:
                if row["evidence_type"].startswith("mummer_"):
                    self.assertEqual(json.loads(row["parameters_json"])["nucmer"]["threads"], 1)
                self.assertEqual(
                    row["raw_artifact_sha256"],
                    prepare_fixture.sha256(server / row["raw_artifact_relpath"]),
                )

            mummer_calls = mummer_log.read_text(encoding="utf-8").splitlines()
            minimap_calls = minimap_log.read_text(encoding="utf-8").splitlines()
            q3_hash = prepare_fixture.sha256(server / "grt/q/q3.fa")
            repeated = self.run_finalize(server, tools, env)
            self.assertEqual(repeated.returncode, 0, repeated.stderr)
            self.assertEqual(mummer_log.read_text(encoding="utf-8").splitlines(), mummer_calls)
            self.assertEqual(minimap_log.read_text(encoding="utf-8").splitlines(), minimap_calls)
            self.assertEqual(prepare_fixture.sha256(server / "grt/q/q3.fa"), q3_hash)

            path_file = server / "metadata/grt_final_path.json"
            path_file.write_text("{}\n", encoding="utf-8", newline="")
            repaired = self.run_finalize(server, tools, env)
            self.assertEqual(repaired.returncode, 0, repaired.stderr)
            self.assertEqual(mummer_log.read_text(encoding="utf-8").splitlines(), mummer_calls)
            verify_final_path(
                json.loads(path_file.read_text(encoding="utf-8")), q3, sources
            )

            broken = copy.deepcopy(final_path)
            broken["chromosomes"][0]["q4_length"] += 1
            with self.assertRaisesRegex(SystemExit, "does not exactly reconstruct"):
                verify_final_path(broken, q3, sources)

    def test_ambiguous_and_sole_wrong_axis_terminal_donors_are_vetoed_early(self):
        for variant, reason in [
            ("signed", "ambiguous_assignment_single_terminal_anchor"),
            ("cross_chr", "assigned_elsewhere_high_support"),
        ]:
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                server = self.make_server(root, assignment_variant=variant)
                tools = self.make_tools(root)
                env = dict(
                    os.environ,
                    FAKE_TEL_MUMMER_LOG=str(root / "mummer.log"),
                    FAKE_TEL_MINIMAP_LOG=str(root / "minimap.log"),
                )
                result = self.run_finalize(server, tools, env)
                self.assertEqual(result.returncode, 0, result.stderr)
                rows = json.loads((server / "grt/evidence/step3/assignment_decisions.json").read_bytes())
                denied = [
                    c
                    for c in rows
                    if c["source_contig"] == "s_tel_assigned" and c["chr"] == "Chr01" and c["reason"] == reason
                ]
                self.assertTrue(denied)
                self.assertTrue(all(not c.get("minimap_evidence_id") for c in denied))
                self.assertEqual((server / "grt/q/q2.fa").read_bytes(), (server / "grt/q/q3.fa").read_bytes())

    def test_interrupted_step3_recovers_to_fresh_run_checksums(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)

            base_root = root / "base"
            base_root.mkdir()
            base_server = self.make_server(base_root)
            fresh_server = root / "fresh/gpm_server"
            resumed_server = root / "resumed/gpm_server"
            fresh_server.parent.mkdir()
            resumed_server.parent.mkdir()
            shutil.copytree(base_server, fresh_server)
            shutil.copytree(base_server, resumed_server)

            tools_root = root / "tools"
            tools_root.mkdir()
            tools = self.make_tools(tools_root)
            fresh_env = os.environ.copy()
            fresh_env["FAKE_TEL_MUMMER_LOG"] = str(root / "fresh_tel_mummer.log")
            fresh_env["FAKE_TEL_MINIMAP_LOG"] = str(root / "fresh_tel_minimap.log")
            fresh = self.run_finalize(fresh_server, tools, fresh_env)
            self.assertEqual(fresh.returncode, 0, fresh.stderr)

            resumed_env = os.environ.copy()
            resumed_env["FAKE_TEL_MUMMER_LOG"] = str(root / "resumed_tel_mummer.log")
            resumed_env["FAKE_TEL_MINIMAP_LOG"] = str(root / "resumed_tel_minimap.log")
            partial_evidence = resumed_server / "grt/evidence/step3"
            partial_evidence.mkdir(parents=True, exist_ok=True)
            (partial_evidence / "partial.txt").write_text(
                "interrupted\n",
                encoding="utf-8",
            )
            (resumed_server / "grt/q/q3.fa").write_text(
                ">Chr01\nPARTIAL\n",
                encoding="utf-8",
                newline="",
            )
            (resumed_server / "metadata/grt_final_path.json").write_text(
                "{\"interrupted\":true}\n",
                encoding="utf-8",
                newline="",
            )

            resumed = self.run_finalize(resumed_server, tools, resumed_env)
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            self.assertFalse((partial_evidence / "partial.txt").exists())

            for q_version in ("q0", "q1", "q2", "q3"):
                self.assertEqual(
                    prepare_fixture.sha256(fresh_server / f"grt/q/{q_version}.fa"),
                    prepare_fixture.sha256(resumed_server / f"grt/q/{q_version}.fa"),
                    q_version,
                )
            for relpath in (
                "metadata/grt_events.jsonl",
                "metadata/grt_donor_usage.tsv",
                "metadata/grt_final_path.json",
            ):
                self.assertEqual(
                    prepare_fixture.sha256(fresh_server / relpath),
                    prepare_fixture.sha256(resumed_server / relpath),
                    relpath,
                )


if __name__ == "__main__":
    unittest.main()
