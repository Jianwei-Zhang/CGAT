#!/usr/bin/env python3

from __future__ import annotations

import csv
import hashlib
import json
import os
import signal
import socket
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch as verify_env
from pathlib import Path


RUNNER = Path(__file__).resolve().parents[1] / "tools/run_all_runner.py"


def read_status(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle, delimiter="\t"))


def repair_payloads():
    # Match the compact checkpoint fixtures used by the terminal validator.
    from test_run_outer_checkpoints import OuterCheckpointTests
    return {stage: OuterCheckpointTests._current_repair_payload(stage, include_backlink=False)
            for stage in ("step1", "step2")}


class RefinementPairTests(unittest.TestCase):
    def setUp(self):
        from run_all_runner import Runner, PlanUnit
        from test_refinement_native import workspace
        from workspace_layout import WorkspaceLayout

        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "job"
        groups, self.genome, self.metadata = workspace(root)
        self.table = WorkspaceLayout.detect(root).path("grt/evidence/step3/terminal_status.tsv")
        self.table.parent.mkdir(parents=True)
        units = [PlanUnit(name, "run.sh", "log") for name in ("refinement", "telomere_refinement")]
        self.runner = Runner(root, units, "paired", color="never")
        self.enterContext(verify_env("telomere_config.load_record", return_value={"baseline": "lgz", "selected": ["teloclip"]}))
        self.enterContext(verify_env("refinement_config.load_request", return_value={"selected": ["degap"], "groups": groups}))
        self.enterContext(verify_env("run_all_runner._discover_memory_headroom_bytes", return_value=4800))
        self.enterContext(verify_env("os.sched_getaffinity", return_value=set(range(48))))
        self.enterContext(verify_env.dict(os.environ, CGAT_REFINE_ATTEMPT_PEAK_BYTES="0"))

    def test_no_gaps_runs_sequentially_and_active_pair_respects_peak_floor(self):
        self.genome.write_text(">NameN\nACGT\n")
        self.assertIsNone(self.runner._refinement_pair(0, 48))
        self.genome.write_text(">chr1\nAAnT\n")
        self.assertEqual(self.runner._refinement_pair(0, 48), [(36, 3600), (12, 1200)])
        with verify_env.dict(os.environ, CGAT_REFINE_ATTEMPT_PEAK_BYTES="1600"):
            self.assertEqual(self.runner._refinement_pair(0, 48), [(36, 3200), (12, 1600)])
        with verify_env.dict(os.environ, CGAT_REFINE_ATTEMPT_PEAK_BYTES="2500"):
            self.assertIsNone(self.runner._refinement_pair(0, 48))
        self.metadata.write_text(json.dumps(dict(json.loads(self.metadata.read_text()), backbone_mode="user_supplied")))
        self.assertIsNone(self.runner._refinement_pair(0, 48))
        self.genome.write_text(">chr1\n" + "n" * 50 + "\n" + "N" * 50 + "\n")
        self.assertEqual(self.runner._refinement_pair(0, 48), [(36, 3600), (12, 1200)])

    def test_only_complete_resolved_census_favors_gap_tools(self):
        from telomere_fixture import BODY, TRACT, RULES
        self.genome.write_bytes(b">chr1\n" + TRACT + BODY + b"N" * 100 + b"\n")
        rows = 'chr\tterminal\tfinal_status\tmatched_rule_ids_json\nchr1\t5prime\trecovered\t["animal"]\n'
        with verify_env("telomere_baseline.load_locked_telomere_rules", return_value=RULES):
            for extra in ("", "chr1\t3prime\tunresolved\t[]\n", 'chr1\t3prime\talready_present\t["animal"]\n'):
                self.table.write_text(rows + extra)
                self.assertEqual(self.runner._refinement_pair(0, 48), [(36, 3600), (12, 1200)])
            self.genome.write_bytes(b">chr1\n" + TRACT + BODY + b"N" * 100 + TRACT + b"\n")
            self.assertIsNone(self.runner._refinement_pair(0, 48))


class RunAllRunnerTests(unittest.TestCase):
    def test_mixed_prepare_spellings_cannot_run_the_same_stage_twice(self):
        with tempfile.TemporaryDirectory() as temporary:
            server = self.make_workspace(Path(temporary), [(name, "touch duplicate-ran")
                                         for name in ("grt_prepare", "lgz_prepare")])
            result = self.run_runner(server)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("duplicate execution unit ID", result.stdout + result.stderr)
            self.assertFalse((server / "duplicate-ran").exists())

    def test_signal_stops_all_parallel_chromosomes_before_downstream(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            names = ["Chr1", "Chr2"]
            server = self.make_workspace(root, [(f"chr:{name}", "exit 99") for name in names] + [("last", "touch should_not_run")])
            environment = self.configure_chromosome_inputs(server, root, names)
            rows = ["unit_id\tcommand_relpath\tdetail_log_relpath"]
            for name in names:
                command = server / f"runs/chr_{name}/ds_vs_self/command.sh"
                command.write_text(f'touch "{server / (name + ".ready")}"\nexec sleep 30\n')
                outer = command.parent.parent / "command.sh"
                outer.write_text("exit 99\n")
                (outer.parent / "alignment_tasks.json").write_text(json.dumps({"version": 1, "tasks": [{
                    "command": command.relative_to(server).as_posix(), "max_threads": 1,
                }]}))
                rows.append(f"chr:{name}\t{outer.relative_to(server)}\tlogs/run_all.log")
            rows.append("last\tcommands/last.sh\tlogs/run_all.log")
            (server / ".run_all/plan.tsv").write_text("\n".join(rows) + "\n")
            process = subprocess.Popen(["python3", str(RUNNER), "--server-dir", str(server)],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment)
            try:
                for _ in range(500):
                    if all((server / (name + ".ready")).exists() for name in names):
                        break
                    time.sleep(.01)
                self.assertTrue(all((server / (name + ".ready")).exists() for name in names))
                process.send_signal(signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=5)
                self.assertEqual(process.returncode, 143, stdout + stderr)
                self.assertEqual([r["state"] for r in read_status(server / "logs/status.tsv")],
                                 ["interrupted", "interrupted", "pending"])
                self.assertFalse((server / "should_not_run").exists())
            finally:
                if process.poll() is None:
                    process.send_signal(signal.SIGTERM)
                    process.communicate(timeout=5)

    def test_declared_empty_chromosome_units_commit_without_spawning_wrappers(self):
        from server.tools.alignment_tasks import write_manifest
        from server.tools.run_outer_checkpoints import OuterCheckpointManager

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            names = ["q0_chr:Chr1", "chr:Chr1"]
            server = self.make_workspace(root, [(name, "exit 99") for name in names])
            environment = self.configure_chromosome_inputs(server, root, ["Chr1"])
            run = server / "runs/chr_Chr1"
            for script in ("q0_command.sh", "command.sh"):
                (run / script).write_text("exit 99\n")  # reaching a wrapper would fail
            (run / "q0_generated_command.sh").write_text("# no generated jobs\n")
            (run / "generated_command.sh").write_text("# no generated jobs\n")
            descriptor = run / "q0_alignment_inputs.json"
            descriptor.write_text(json.dumps({"version": 1, "chromosome": "Chr1", "alignments": []}))
            for manifest in ("q0_alignment_tasks.json", "alignment_tasks.json"):
                write_manifest(run / manifest, server, [], checkpoint_without_tasks=True)
            commands = ["runs/chr_Chr1/q0_command.sh", "runs/chr_Chr1/command.sh"]
            (server / ".run_all/plan.tsv").write_text(
                "unit_id\tcommand_relpath\tdetail_log_relpath\n" + "".join(
                    f"{name}\t{command}\tlogs/run_all.log\n" for name, command in zip(names, commands, strict=True)))
            first = self.run_runner(server, env=environment)
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            self.assertEqual(first.stdout.count("no generated tasks; committed checkpoint="), 2)
            self.assertNotIn("[TASK_START]", first.stdout)
            manager = OuterCheckpointManager(server)
            for name, command in zip(names, commands, strict=True):
                receipt = manager.prepare(name, command)
                self.assertTrue(manager.validate(receipt)[0])
                self.assertEqual(json.loads(receipt.path.read_text())["outputs"], [])
            second = self.run_runner(server, env=environment)
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertEqual(second.stdout.count("[SKIP_VALID]"), 2)
            descriptor.write_text(json.dumps({"version": 1, "chromosome": "Chr1", "alignments": [{}]}))
            rejected = self.run_runner(server, env=environment)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("empty q0 plan disagrees", rejected.stdout + rejected.stderr)
            self.assertNotIn("[TASK_START]", rejected.stdout)

    def test_legacy_empty_manifest_retains_its_wrapper_execution(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = self.make_workspace(root, [("chr:Chr1", "exit 99")])
            environment = self.configure_chromosome_inputs(server, root, ["Chr1"])
            run = server / "runs/chr_Chr1"
            (run / "command.sh").write_text("echo legacy-wrapper-ran\n")
            (run / "q0_command.sh").write_text("# legacy split\n")
            (run / "alignment_tasks.json").write_text(json.dumps({"version": 3, "tasks": []}))
            (server / ".run_all/plan.tsv").write_text(
                "unit_id\tcommand_relpath\tdetail_log_relpath\nchr:Chr1\truns/chr_Chr1/command.sh\tlogs/run_all.log\n")
            result = self.run_runner(server, env=environment)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("legacy-wrapper-ran", result.stdout)

    @verify_env.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_parallel_chromosomes_share_budget_keep_reports_and_resume(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            names = ["Chr1", "Chr2"]
            server = self.make_workspace(root, [(f"chr:{name}", "exit 99") for name in names])
            environment = self.configure_chromosome_inputs(server, root, names)
            options = server / "metadata/prepare_options.tsv"
            options.write_text(options.read_text().replace("threads\t12", "threads\t2"))
            worker = root / "alignment.py"
            worker.write_text('''import os, time
from pathlib import Path
root = Path(os.environ['TEST_WORKSPACE'])
name = os.environ['GPM_REPORT_UNIT_ID'].split(':')[1]
assert os.environ['GPM_TASK_THREADS'] == '1'
(root/(name+'.ready')).touch()
deadline = time.monotonic()+10
while not all((root/(n+'.ready')).exists() for n in ['Chr1','Chr2']):
    if time.monotonic() > deadline: raise RuntimeError('chromosomes were serialized')
    time.sleep(.01)
with (root/(name+'.count')).open('a') as f: f.write('run\\n')
print('only-output-'+name, flush=True)
Path('result.paf').write_text('query\\t10\\t0\\t10\\t+\\ttarget\\t12\\t1\\t11\\t10\\t10\\t60\\tcg:Z:10M\\n')
''')
            environment["TEST_WORKSPACE"] = str(server)
            for name in names:
                command = server / f"runs/chr_{name}/ds_vs_self/command.sh"
                command.write_text(f'python3 "{worker}"\n')
                manifest = {"version": 1, "tasks": [{
                    "command": command.relative_to(server).as_posix(), "max_threads": 1,
                }]}
                # The test's outer entry lives in commands/, so give each entry
                # its own run directory just as prepare.sh does.
                outer = server / f"runs/chr_{name}/command.sh"
                outer.write_text("exit 99\n")
                (outer.parent / "alignment_tasks.json").write_text(json.dumps(manifest))
            (server / ".run_all/plan.tsv").write_text(
                "unit_id\tcommand_relpath\tdetail_log_relpath\n" + "".join(
                    f"chr:{name}\truns/chr_{name}/command.sh\tlogs/run_all.log\n" for name in names
                )
            )
            result = self.run_runner(server, env=environment)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("alignment_tasks=2 thread_budget=2", result.stdout)
            self.assertEqual([r["state"] for r in read_status(server / "logs/status.tsv")], ["success"] * 2)
            for index, name in enumerate(names, 1):
                record = json.loads((server / f"report/steps/{index:03d}.json").read_text())
                self.assertEqual(record["output_tail"], ["only-output-" + name])
            resumed = self.run_runner(server, env=environment)
            self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
            self.assertEqual(resumed.stdout.count("[SKIP_VALID]"), 2)
            for name in names:
                self.assertRegex(resumed.stdout, rf"\[SKIP_VALID\] \[chr:{name}\] elapsed=0\.000s .*"
                                 r"checkpoint_prepare=\d+\.\d{3}s checkpoint_validate=\d+\.\d{3}s")
                self.assertEqual((server / f"{name}.count").read_text(), "run\n")
            # A zero exit code with malformed output must cancel active peers
            # and leave neither their status nor their checkpoint as success.
            ready = server / "invalid-peer.ready"
            (server / "runs/chr_Chr1/ds_vs_self/command.sh").write_text(
                f'while [[ ! -f "{ready}" ]]; do sleep .01; done\nprintf "invalid\\n" > result.paf\n'
            )
            (server / "runs/chr_Chr2/ds_vs_self/command.sh").write_text(
                f'touch "{ready}"\nexec sleep 30\n'
            )
            invalid = self.run_runner(server, env=environment, timeout=5)
            self.assertEqual(invalid.returncode, 2, invalid.stdout + invalid.stderr)
            self.assertEqual([r["state"] for r in read_status(server / "logs/status.tsv")],
                             ["failed", "interrupted"])

    def test_exclusive_references_keep_ds_order_full_budget_and_valid_checkpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = self.make_workspace(root, [])
            names = ["ds1", "ds2"]
            env = self.configure_reference_inputs(server, root, names)
            env["TEST_WORKSPACE"] = str(server)
            plan = ["unit_id\tcommand_relpath\tdetail_log_relpath"]
            for priority, name in enumerate(names, 1):
                run = server / f"runs/{name}_vs_ref"
                run.mkdir(parents=True, exist_ok=True)
                rel = f"runs/{name}_vs_ref/command.sh"
                # Higher priority for ds2 would start it first in the shared group.
                (run / "alignment_tasks.json").write_text(json.dumps({"version": 3, "tasks": [
                    {"command": rel, "priority": priority, "max_threads": 1}]}))
                command = ("set -eu\nmkdir \"$TEST_WORKSPACE/live\"\n"
                           f'echo "{name}:$GPM_TASK_THREADS" >> "$TEST_WORKSPACE/calls"\n'
                           "sleep .05\nrmdir \"$TEST_WORKSPACE/live\"\n"
                           "printf 'query\\t10\\t0\\t10\\t+\\ttarget\\t12\\t1\\t11\\t10\\t10\\t60\\tcg:Z:10M\\n' > result.paf\n"
                           "echo fixture > tool_version.txt\n")
                (server / rel).write_text(command)
                plan.append(f"ref:{name}\t{rel}\tlogs/run_all.log")
            (server / ".run_all/plan.tsv").write_text("\n".join(plan)+"\n")
            def launch(*args):
                result = subprocess.run(["python3", str(RUNNER), "--server-dir", str(server),
                                         "--log-style", "detailed", *args], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
                return result.stdout
            launch("--threads", "4")
            budget = min(4, len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1)
            self.assertEqual((server/"calls").read_text().splitlines(), [f"{n}:{budget}" for n in names])
            self.assertEqual(launch().count("[SKIP_VALID]"), 2)
            self.assertEqual(len((server/"calls").read_text().splitlines()), 2)

    def test_minimap2_assertion_keeps_failure_and_partial_paf_in_serial_and_parallel(self):
        assertion = "minimap2: align.c:301: mm_update_extra: Assertion qoff == r->qe - r->qs && toff == r->re - r->rs failed."
        for parallel in (False, True):
            with self.subTest(parallel=parallel), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                server = self.make_workspace(root, [("ref:ds", "exit 134"), ("last", "touch should_not_run")])
                environment = self.configure_reference_inputs(server, root, ["ds"])
                command = server / "commands/ref:ds.sh"
                options = server / "metadata/prepare_options.tsv"
                options.write_text(options.read_text().replace("threads\t12", "threads\t99999"))
                available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
                partial = server / "partial.paf"
                stderr = command.parent / "stderr.log"
                command.write_text(f"#!/bin/bash\nprintf partial > '{partial}'\n"
                                   f'echo "$GPM_TASK_THREADS" > "{server / "grant"}"\n'
                                   f"printf '%s\\n' '{assertion}' > '{stderr}'\nexit 134\n")
                if parallel:
                    (command.parent / "alignment_tasks.json").write_text(json.dumps({"version": 1, "tasks": [
                        {"command": command.relative_to(server).as_posix(), "max_threads": 1}]}))
                result = self.run_runner(server, env=environment)
                self.assertEqual(int((server / "grant").read_text()), min(99999, available))
                self.assertEqual(result.returncode, 134, result.stdout + result.stderr)
                self.assertIn("MINIMAP2_CIGAR_ASSERTION", result.stdout)
                self.assertIn("not a confirmed diagnosis", result.stdout)
                self.assertEqual(partial.read_text(), "partial")
                self.assertEqual([row["state"] for row in read_status(server / "logs/status.tsv")], ["failed", "pending"])
                self.assertFalse((server / "should_not_run").exists())
                self.assertFalse(list((server / ".run_all/checkpoints").glob("*.json")))
                snapshots = list((server / ".run_all/diagnostics").glob("*/minimap2_runtime.json"))
                self.assertEqual(len(snapshots), 1)
                snapshot = json.loads(snapshots[0].read_text())
                self.assertFalse(snapshot["parameters_changed"])
                self.assertFalse(snapshot["automatic_retry"])

    def test_old_assertion_in_shared_or_unchanged_log_is_not_reused(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = self.make_workspace(root, [("first", "exit 7"), ("last", "exit 0")])
            assertion = "minimap2: mm_update_extra: Assertion qoff && toff failed.\n"
            (server / "commands/stderr.log").write_text(assertion)
            (server / "logs").mkdir()
            (server / "logs/run_all.log").write_text(assertion)
            result = self.run_runner(server)
            self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
            self.assertNotIn("MINIMAP2_CIGAR_ASSERTION", result.stdout)

    def make_workspace(
        self,
        root: Path,
        scripts: list[tuple[str, str]],
    ) -> Path:
        server = root / "gpm_server"
        (server / ".run_all").mkdir(parents=True)
        (server / "metadata").mkdir()
        (server / "metadata/prepare_options.tsv").write_text(
            "key\tvalue\nthreads\t12\n", encoding="utf-8"
        )
        rows = ["unit_id\tcommand_relpath\tdetail_log_relpath"]
        for unit_id, body in scripts:
            command_relpath = f"commands/{unit_id}.sh"
            command = server / command_relpath
            command.parent.mkdir(parents=True, exist_ok=True)
            command.write_text(
                "#!/usr/bin/env bash\nset -euo pipefail\n" + body + "\n",
                encoding="utf-8",
            )
            rows.append(f"{unit_id}\t{command_relpath}\tlogs/run_all.log")
        (server / ".run_all/plan.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8")
        return server

    def run_runner(self, server: Path, **kwargs: object) -> subprocess.CompletedProcess[str]:
        log_style = kwargs.pop("log_style", "detailed")
        return subprocess.run(
            ["python3", str(RUNNER), "--server-dir", str(server), "--log-style", log_style],
            text=True,
            capture_output=True,
            check=False,
            **kwargs,
        )

    def configure_reference_inputs(
        self, server: Path, root: Path, dataset_names: list[str]
    ) -> dict[str, str]:
        (server / "metadata/prepare_options.tsv").write_text(
            "key\tvalue\nalignment_engine\tminimap2\nthreads\t12\nminimap_preset\tasm10\n",
            encoding="utf-8",
        )
        (server / "metadata/reference.tsv").write_text(
            "reference_name\tfasta_relpath\tfai_relpath\n"
            "ref\tdata/reference/ref.fa\tdata/reference/ref.fa.fai\n",
            encoding="utf-8",
        )
        dataset_rows = [
            "dataset_name\tassembler\tassembler_version\tfasta_relpath\tfai_relpath\t"
            "self_alignment_available"
        ]
        for name in dataset_names:
            dataset_rows.append(
                f"{name}\t{name}\t\tdata/datasets/{name}.fa\t"
                f"data/datasets/{name}.fa.fai\ttrue"
            )
        (server / "metadata/datasets.tsv").write_text(
            "\n".join(dataset_rows) + "\n", encoding="utf-8"
        )
        files = [
            ("data/reference/ref.fa", ">target\nAAAAAAAAAAAA\n"),
            ("data/reference/ref.fa.fai", "target\t12\t8\t12\t13\n"),
        ]
        files.extend(
            (f"data/datasets/{name}.fa", ">query\nAAAAAAAAAA\n")
            for name in dataset_names
        )
        files.extend(
            (f"data/datasets/{name}.fa.fai", "query\t10\t7\t10\t11\n")
            for name in dataset_names
        )
        for relpath, content in files:
            path = server / relpath
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        fake_bin = root / "bin"
        fake_bin.mkdir()
        minimap2 = fake_bin / "minimap2"
        minimap2.write_text("#!/usr/bin/env bash\necho fixture\n", encoding="utf-8")
        minimap2.chmod(0o755)
        environment = os.environ.copy()
        environment["PATH"] = f"{fake_bin}{os.pathsep}{environment.get('PATH', '')}"
        return environment

    def configure_chromosome_inputs(
        self, server: Path, root: Path, chromosome_names: list[str]
    ) -> dict[str, str]:
        (server / "metadata/prepare_options.tsv").write_text(
            "key\tvalue\nalignment_engine\tminimap2\nthreads\t12\n"
            "minimap_preset\tasm10\nskip_self\tfalse\ntel_enabled\tfalse\n"
            "cen_enabled\tfalse\n",
            encoding="utf-8",
        )
        (server / "metadata/chr_assignments.tsv").write_text(
            "dataset_name\tseq_name\tassigned_chr_name\n",
            encoding="utf-8",
        )
        (server / "metadata/track_member_orders.tsv").write_text(
            "target_track\ttarget_chr\tmember_dataset\tmember_ctg\tmember_order\n",
            encoding="utf-8",
        )
        for chromosome in chromosome_names:
            run_dir = server / f"runs/chr_{chromosome}"
            dataset = run_dir / "datasets/ds.fa"
            dataset.parent.mkdir(parents=True, exist_ok=True)
            dataset.write_text(">query\nAAAAAAAAAA\n", encoding="utf-8")
            operation = run_dir / "ds_vs_self"
            operation.mkdir()
            (operation / "command.sh").write_text(
                "#!/usr/bin/env bash\n# fixture\n", encoding="utf-8"
            )
            (run_dir / "generated_command.sh").write_text(
                "#!/usr/bin/env bash\nbash ./ds_vs_self/command.sh\n",
                encoding="utf-8",
            )
        fake_bin = root / "bin"
        fake_bin.mkdir()
        minimap2 = fake_bin / "minimap2"
        minimap2.write_text("#!/usr/bin/env bash\necho fixture\n", encoding="utf-8")
        minimap2.chmod(0o755)
        environment = os.environ.copy()
        environment["PATH"] = f"{fake_bin}{os.pathsep}{environment.get('PATH', '')}"
        return environment

    def test_success_streams_output_and_writes_atomic_status(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            order = root / "order.txt"
            server = self.make_workspace(
                root,
                [
                    ("first", f"echo first-child; echo first >> {order}"),
                    ("second", f"echo second-child >&2; echo second >> {order}"),
                ],
            )
            result = self.run_runner(server)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(order.read_text(encoding="utf-8"), "first\nsecond\n")
            log = (server / "logs/run_all.log").read_text(encoding="utf-8")
            self.assertIn(" FRESH ", log)
            self.assertIn("[START] [first]", log)
            self.assertIn("[CHILD] [first] first-child", log)
            self.assertIn("[CHILD] [second] second-child", log)
            self.assertIn("[SUCCESS] [run_all] pipeline completed", log)
            rows = read_status(server / "logs/status.tsv")
            self.assertEqual([row["state"] for row in rows], ["success", "success"])
            self.assertEqual([row["attempt"] for row in rows], ["1", "1"])
            self.assertFalse(any((server / "logs").glob(".status.tsv.tmp.*")))
            self.assertFalse((server / ".run_all/lock").exists())

            (server / "metadata/prepare_options.tsv").unlink()
            repeat = self.run_runner(server)
            self.assertEqual(repeat.returncode, 0, repeat.stderr)
            repeat_log = (server / "logs/run_all.log").read_text(encoding="utf-8")
            self.assertIn("[RESUME] [run_all] resuming the prepared execution plan", repeat_log)

    @verify_env.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_outer_checkpoint_skips_valid_ref_and_reruns_corrupt_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = self.make_workspace(
                root,
                [
                    (
                        "ref:ds",
                        "printf 'run\\n' >> run-count.txt\n"
                        "mkdir -p runs/ds_vs_ref\n"
                        "printf 'query\\t10\\t0\\t10\\t+\\ttarget\\t12\\t1\\t11\\t10\\t10\\t60\\tcg:Z:10M\\n' "
                        "> runs/ds_vs_ref/result.paf\n"
                        "printf 'fixture\\n' > runs/ds_vs_ref/tool_version.txt",
                    )
                ],
            )
            environment = self.configure_reference_inputs(server, root, ["ds"])

            first = self.run_runner(server, env=environment)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual((server / "run-count.txt").read_text(encoding="utf-8"), "run\n")
            self.assertEqual(len(list((server / ".run_all/checkpoints").glob("*.json"))), 1)

            second = self.run_runner(server, env=environment)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertRegex(second.stdout, r"\[SKIP_VALID\] \[ref:ds\] elapsed=0\.000s .*"
                             r"checkpoint_prepare=\d+\.\d{3}s checkpoint_validate=\d+\.\d{3}s")
            self.assertEqual((server / "run-count.txt").read_text(encoding="utf-8"), "run\n")
            status = read_status(server / "logs/status.tsv")[0]
            self.assertEqual(status["attempt"], "1")
            self.assertEqual(status["elapsed_seconds"], "0.000")

            (server / "runs/ds_vs_ref/result.paf").write_text(
                "malformed\n", encoding="utf-8"
            )
            third = self.run_runner(server, env=environment)
            self.assertEqual(third.returncode, 0, third.stderr)
            self.assertRegex(third.stdout, r"\[STALE\] \[ref:ds\] .*; rerunning; "
                             r"checkpoint_prepare=\d+\.\d{3}s checkpoint_validate=\d+\.\d{3}s")
            self.assertEqual(
                (server / "run-count.txt").read_text(encoding="utf-8"), "run\nrun\n"
            )
            self.assertEqual(read_status(server / "logs/status.tsv")[0]["attempt"], "2")

    def test_interrupted_reference_resume_skips_earlier_valid_unit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ready = root / "ds2.ready"
            allow = root / "ds2.continue"
            completed = root / "completed"
            paf = (
                "printf 'query\\t10\\t0\\t10\\t+\\ttarget\\t12\\t1\\t11\\t10\\t10\\t60\\tcg:Z:10M\\n'"
            )
            server = self.make_workspace(
                root,
                [
                    (
                        "ref:ds1",
                        "printf 'run\\n' >> ref-ds1.count\n"
                        "mkdir -p runs/ds1_vs_ref\n"
                        f"{paf} > runs/ds1_vs_ref/result.paf\n"
                        "printf 'fixture\\n' > runs/ds1_vs_ref/tool_version.txt",
                    ),
                    (
                        "ref:ds2",
                        "printf 'run\\n' >> ref-ds2.count\n"
                        f"touch {ready}\n"
                        f"if [[ ! -f {allow} ]]; then sleep 30; fi\n"
                        "mkdir -p runs/ds2_vs_ref\n"
                        f"{paf} > runs/ds2_vs_ref/result.paf\n"
                        "printf 'fixture\\n' > runs/ds2_vs_ref/tool_version.txt",
                    ),
                    ("last", f"touch {completed}"),
                ],
            )
            environment = self.configure_reference_inputs(server, root, ["ds1", "ds2"])
            process = subprocess.Popen(
                ["python3", str(RUNNER), "--server-dir", str(server)],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=environment,
            )
            for _ in range(200):
                if ready.exists():
                    break
                time.sleep(0.02)
            self.assertTrue(ready.exists())
            process.send_signal(signal.SIGTERM)
            _stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 128 + signal.SIGTERM, stderr)
            rows = read_status(server / "logs/status.tsv")
            self.assertEqual([row["state"] for row in rows], ["success", "interrupted", "pending"])
            self.assertEqual(
                len(list((server / ".run_all/checkpoints").glob("ref-ds1.*.json"))), 1
            )

            allow.touch()
            resumed = self.run_runner(server, env=environment)
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            self.assertIn("[SKIP_VALID] [ref:ds1]", resumed.stdout)
            self.assertEqual((server / "ref-ds1.count").read_text(encoding="utf-8"), "run\n")
            self.assertEqual(
                (server / "ref-ds2.count").read_text(encoding="utf-8"), "run\nrun\n"
            )
            self.assertTrue(completed.exists())
            rows = read_status(server / "logs/status.tsv")
            self.assertEqual([row["state"] for row in rows], ["success", "success", "success"])
            self.assertEqual([row["attempt"] for row in rows], ["1", "2", "1"])

    def test_interrupted_grt_unit_reuses_completed_internal_checkpoint(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ready = root / "grt.ready"
            allow = root / "grt.continue"
            server = self.make_workspace(
                root, [("grt_step12", "python3 commands/fake_grt_step12.py")]
            )
            script = server / "commands/fake_grt_step12.py"
            script.write_text(
                f'''#!/usr/bin/env python3
import csv
import hashlib
import json
import time
from pathlib import Path

server = Path(__file__).resolve().parents[1]
ready = Path({str(ready)!r})
allow = Path({str(allow)!r})
stages = ("step1", "step2")
fields = ("stage", "q_input_version", "q_input_sha256", "q_output_version", "q_output_sha256", "donor_set_id", "status", "checkpoint_relpath", "checkpoint_sha256")

def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def write_stage(stage):
    output_relpath = f"grt/evidence/{{stage}}/result.txt"
    output = server / output_relpath
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(stage + "\\n", encoding="utf-8")
    checkpoint = server / f"grt/checkpoints/{{stage}}.json"
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    checkpoint.write_text(json.dumps({{
        "workflow": "gpm_grt_precomputed_v2",
        "stage": stage,
        "status": "success",
        "input_fingerprint": "input-" + stage,
        "fingerprint_payload": {repair_payloads()!r}[stage],
        "output_hashes": {{output_relpath: sha(output)}},
    }}, sort_keys=True) + "\\n", encoding="utf-8")

def write_status(selected):
    path = server / "metadata/grt_stage_status.tsv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, delimiter="\\t", lineterminator="\\n")
        writer.writeheader()
        for stage in selected:
            checkpoint_relpath = f"grt/checkpoints/{{stage}}.json"
            checkpoint = server / checkpoint_relpath
            writer.writerow({{
                "stage": stage,
                "q_input_version": "q0",
                "q_input_sha256": "a" * 64,
                "q_output_version": "q1",
                "q_output_sha256": "b" * 64,
                "donor_set_id": "donor",
                "status": "success",
                "checkpoint_relpath": checkpoint_relpath,
                "checkpoint_sha256": sha(checkpoint),
            }})

first = server / "grt/checkpoints/step1.json"
if first.is_file():
    print("LGZ step1 cache hit: fixture", flush=True)
else:
    write_stage("step1")
write_status(("step1",))
ready.touch()
if not allow.is_file():
    time.sleep(30)
for stage in stages[1:]:
    write_stage(stage)
write_status(stages)
''',
                encoding="utf-8",
            )
            process = subprocess.Popen(
                ["python3", str(RUNNER), "--server-dir", str(server)],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            for _ in range(200):
                if ready.exists():
                    break
                time.sleep(0.02)
            self.assertTrue(ready.exists())
            process.send_signal(signal.SIGTERM)
            _stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 128 + signal.SIGTERM, stderr)
            first_checkpoint = server / "grt/checkpoints/step1.json"
            self.assertTrue(first_checkpoint.is_file())
            first_hash = hashlib.sha256(first_checkpoint.read_bytes()).hexdigest()
            self.assertFalse((server / "grt/checkpoints/step2.json").exists())

            allow.touch()
            resumed = self.run_runner(server)
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            self.assertIn("[CHILD] [grt_step12] LGZ step1 cache hit", resumed.stdout)
            self.assertNotIn("[CACHE_HIT] [grt_step12]", resumed.stdout)
            self.assertEqual(
                hashlib.sha256(first_checkpoint.read_bytes()).hexdigest(), first_hash
            )
            self.assertTrue((server / "grt/checkpoints/step2.json").is_file())
            row = read_status(server / "logs/status.tsv")[0]
            self.assertEqual((row["state"], row["attempt"]), ("success", "2"))

    def test_interrupted_chromosome_resume_skips_earlier_valid_unit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ready = root / "chr2.ready"
            allow = root / "chr2.continue"
            completed = root / "completed"
            paf = (
                "printf 'query\\t10\\t0\\t10\\t+\\ttarget\\t12\\t1\\t11\\t10\\t10\\t60\\tcg:Z:10M\\n'"
            )
            server = self.make_workspace(
                root,
                [
                    (
                        "chr:Chr1",
                        "printf 'run\\n' >> chr1.count\n"
                        f"{paf} > runs/chr_Chr1/ds_vs_self/result.paf",
                    ),
                    (
                        "chr:Chr2",
                        "printf 'run\\n' >> chr2.count\n"
                        f"touch {ready}\n"
                        f"if [[ ! -f {allow} ]]; then sleep 30; fi\n"
                        f"{paf} > runs/chr_Chr2/ds_vs_self/result.paf",
                    ),
                    ("last", f"touch {completed}"),
                ],
            )
            environment = self.configure_chromosome_inputs(
                server, root, ["Chr1", "Chr2"]
            )
            process = subprocess.Popen(
                ["python3", str(RUNNER), "--server-dir", str(server)],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=environment,
            )
            for _ in range(200):
                if ready.exists():
                    break
                time.sleep(0.02)
            self.assertTrue(ready.exists())
            process.send_signal(signal.SIGTERM)
            _stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 128 + signal.SIGTERM, stderr)
            rows = read_status(server / "logs/status.tsv")
            self.assertEqual([row["state"] for row in rows], ["success", "interrupted", "pending"])
            self.assertEqual(
                len(list((server / ".run_all/checkpoints").glob("chr-Chr1.*.json"))), 1
            )

            allow.touch()
            resumed = self.run_runner(server, env=environment)
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            self.assertIn("[SKIP_VALID] [chr:Chr1]", resumed.stdout)
            self.assertEqual((server / "chr1.count").read_text(encoding="utf-8"), "run\n")
            self.assertEqual(
                (server / "chr2.count").read_text(encoding="utf-8"), "run\nrun\n"
            )
            self.assertTrue(completed.exists())
            rows = read_status(server / "logs/status.tsv")
            self.assertEqual([row["attempt"] for row in rows], ["1", "2", "1"])

    def test_failure_stops_downstream_and_is_actionable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            marker = root / "should-not-exist"
            server = self.make_workspace(
                root,
                [
                    ("first", "echo first"),
                    ("broken", "echo broken-output; exit 17"),
                    ("last", f"touch {marker}"),
                ],
            )
            result = self.run_runner(server)
            self.assertEqual(result.returncode, 17)
            self.assertFalse(marker.exists())
            rows = read_status(server / "logs/status.tsv")
            self.assertEqual([row["state"] for row in rows], ["success", "failed", "pending"])
            self.assertEqual(rows[1]["exit_code"], "17")
            log = (server / "logs/run_all.log").read_text(encoding="utf-8")
            self.assertIn("[FAILED] [broken] exit_code=17", log)
            self.assertIn("detail=logs/run_all.log", log)
            self.assertIn("rerun='bash", log)

    @verify_env.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_grt_cache_hit_requires_valid_authoritative_checkpoints(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = self.make_workspace(
                root,
                [
                    (
                        "grt_step12",
                        "echo 'LGZ step1 cache hit: fixture'\n"
                        "echo 'LGZ step2 cache hit: fixture'\n",
                    )
                ],
            )
            fields = [
                "stage",
                "q_input_version",
                "q_input_sha256",
                "q_output_version",
                "q_output_sha256",
                "donor_set_id",
                "status",
                "checkpoint_relpath",
                "checkpoint_sha256",
            ]
            rows = []
            for stage in ("step1", "step2"):
                output_relpath = f"grt/evidence/{stage}/result.txt"
                output = server / output_relpath
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text(f"{stage}\n", encoding="utf-8")
                checkpoint_relpath = f"grt/checkpoints/{stage}.json"
                checkpoint = server / checkpoint_relpath
                checkpoint.parent.mkdir(parents=True, exist_ok=True)
                checkpoint.write_text(
                    json.dumps(
                        {
                            "workflow": "gpm_grt_precomputed_v2",
                            "stage": stage,
                            "status": "success",
                            "input_fingerprint": f"input-{stage}",
                            "fingerprint_payload": repair_payloads()[stage],
                            "output_hashes": {
                                output_relpath: hashlib.sha256(output.read_bytes()).hexdigest()
                            },
                        },
                        sort_keys=True,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                rows.append(
                    {
                        "stage": stage,
                        "q_input_version": "q0",
                        "q_input_sha256": "a" * 64,
                        "q_output_version": "q1",
                        "q_output_sha256": "b" * 64,
                        "donor_set_id": "donor",
                        "status": "success",
                        "checkpoint_relpath": checkpoint_relpath,
                        "checkpoint_sha256": hashlib.sha256(checkpoint.read_bytes()).hexdigest(),
                    }
                )
            with (server / "metadata/grt_stage_status.tsv").open(
                "w", newline="", encoding="utf-8"
            ) as handle:
                writer = csv.DictWriter(
                    handle, fieldnames=fields, delimiter="\t", lineterminator="\n"
                )
                writer.writeheader()
                writer.writerows(rows)

            result = self.run_runner(server)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("[CACHE_HIT] [grt_step12]", result.stdout)

            compact = self.run_runner(server, log_style="compact")
            self.assertEqual(compact.returncode, 0, compact.stderr)
            self.assertIn("[DONE] [grt_step12] cached", compact.stdout)
            self.assertNotIn("[CHILD]", compact.stdout)
            record = json.loads((server / "report/steps/001.json").read_text())
            self.assertEqual(record["execution"], "cache_reused")
            self.assertIn("CACHE_HIT", [item["event"] for item in record["history"]])
            self.assertIn("LGZ step1 cache hit: fixture", record["output_tail"])

            (server / "commands/grt_step12.sh").write_text(
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                "echo 'LGZ step1 cache hit: fixture'\n"
                "echo 'LGZ step2 complete: recomputed'\n",
                encoding="utf-8",
            )
            partial = self.run_runner(server)
            self.assertEqual(partial.returncode, 0, partial.stderr)
            self.assertNotIn("[CACHE_HIT] [grt_step12]", partial.stdout)

            (server / "grt/evidence/step2/result.txt").write_text(
                "corrupt\n", encoding="utf-8"
            )
            failed = self.run_runner(server)
            self.assertEqual(failed.returncode, 2)
            self.assertIn("terminal validation failed", failed.stdout)
            self.assertEqual(read_status(server / "logs/status.tsv")[0]["state"], "failed")

    def test_concurrent_runner_is_rejected_without_disturbing_owner(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ready = root / "ready"
            server = self.make_workspace(
                root,
                [("waiting", f"touch {ready}; sleep 30")],
            )
            owner = subprocess.Popen(
                ["python3", str(RUNNER), "--server-dir", str(server)],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                for _ in range(200):
                    if ready.exists() and (server / ".run_all/lock/owner.json").is_file():
                        break
                    time.sleep(0.02)
                self.assertTrue(ready.exists())
                contender = self.run_runner(server)
                self.assertEqual(contender.returncode, 2)
                self.assertIn("workspace is already running", contender.stderr)
                self.assertIsNone(owner.poll())
            finally:
                owner.send_signal(signal.SIGTERM)
                owner.communicate(timeout=5)
            rows = read_status(server / "logs/status.tsv")
            self.assertEqual(rows[0]["state"], "interrupted")
            self.assertFalse((server / ".run_all/lock").exists())

    def test_stale_lock_and_abandoned_running_status_are_recovered(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = self.make_workspace(root, [("only", "echo recovered")])
            lock = server / ".run_all/lock"
            lock.mkdir()
            (lock / "owner.json").write_text(
                json.dumps(
                    {
                        "workspace": str(server.resolve()),
                        "hostname": socket.gethostname(),
                        "pid": 999999999,
                        "process_start": "missing",
                        "run_id": "abandoned",
                    }
                ),
                encoding="utf-8",
            )
            (server / "logs").mkdir()
            (server / "logs/status.tsv").write_text(
                "unit_id\tphase_index\tphase_total\tstate\tattempt\tstarted_at\tended_at\t"
                "elapsed_seconds\texit_code\tdetail_log_relpath\n"
                "only\t1\t1\trunning\t1\t2026-08-08T00:00:00+00:00\t\t\t\tlogs/run_all.log\n",
                encoding="utf-8",
            )
            result = self.run_runner(server)
            self.assertEqual(result.returncode, 0, result.stderr)
            rows = read_status(server / "logs/status.tsv")
            self.assertEqual(rows[0]["state"], "success")
            self.assertEqual(rows[0]["attempt"], "2")
            log = (server / "logs/run_all.log").read_text(encoding="utf-8")
            self.assertIn(" RESUME ", log)
            self.assertIn("[INTERRUPTED] [only] recovered abandoned running state", log)

    def test_signal_marks_active_unit_interrupted(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ready = root / "ready"
            server = self.make_workspace(
                root,
                [("waiting", f"touch {ready}; sleep 30")],
            )
            process = subprocess.Popen(
                ["python3", str(RUNNER), "--server-dir", str(server)],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            for _ in range(200):
                if ready.exists():
                    break
                time.sleep(0.02)
            self.assertTrue(ready.exists())
            process.send_signal(signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 128 + signal.SIGTERM, stderr)
            self.assertIn("[INTERRUPTED] [waiting]", stdout)
            rows = read_status(server / "logs/status.tsv")
            self.assertEqual(rows[0]["state"], "interrupted")
            self.assertFalse((server / ".run_all/lock").exists())


if __name__ == "__main__":
    unittest.main()
