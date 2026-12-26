import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import server_run
from workspace_layout import WorkspaceLayout
from server.tests import test_run_all_runner as runner_fixture
from grt_core.stage_alignment import build_candidates


class ServerRunTests(unittest.TestCase):
    def test_prepare_once_failure_resume_and_reference_cache(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            root = Path(temporary)
            fixture = runner_fixture.RunAllRunnerTests()
            template_root = root / "template"
            template = fixture.make_workspace(template_root, [
                ("ref:ds", "printf 'run\\n' >> run-count.txt\nmkdir -p 02_alignments/ds_vs_ref\n"
                 "printf 'query\\t10\\t0\\t10\\t+\\ttarget\\t12\\t1\\t11\\t10\\t10\\t60\\tcg:Z:10M\\n' > 02_alignments/ds_vs_ref/result.paf\n"
                 "printf 'fixture\\n' > 02_alignments/ds_vs_ref/tool_version.txt"),
                ("last", "exit 7"),
            ])
            env = fixture.configure_reference_inputs(template, template_root, ["ds"])
            metadata = template / "metadata/prepare_options.tsv"
            metadata.write_text(metadata.read_text().replace("threads\t12", "threads\t10"))
            (template / "run_all.sh").write_text("# prepared execution entry\n")
            output = root / "result"
            ref = root / "ref.fa"
            ref.write_text(">r\nACGT\n")
            argv = ["--ref", str(ref), "--ds", str(ref), "-o", str(output), "--threads", "10"]
            def prepare(_script, _args, target):
                layout = WorkspaceLayout.detect(target)
                self.assertEqual(layout.version, 2)
                self.assertTrue(layout.path(".run_all/lock").is_dir())
                for source in template.rglob("*"):
                    if source.is_file():
                        dest = layout.path(source.relative_to(template).as_posix())
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(source, dest)
                return 0
            # This unit fixture has custom commands and no real Server source.
            # Real production handoff is covered separately with generated commands.
            handoff = Mock(return_value={"status": "fixture_no_handoff"})
            with patch.dict(sys.modules, {"resume_reference": SimpleNamespace(handoff=handoff)}), patch.dict(os.environ, env), patch.object(server_run, "prepare_workspace", side_effect=prepare) as preparation, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(server_run.execute(argv, root), 7)
                layout = WorkspaceLayout.detect(output)
                self.assertFalse(layout.path(".run_all/lock").exists())
                original_metadata = layout.path("metadata/prepare_options.tsv").read_bytes()
                (output / "commands/last.sh").write_text("exit 0\n")
                self.assertEqual(server_run.execute(argv + ["--threads", "64", "--lgz-qc-memory-gb", "120"], root), 0)
                self.assertEqual(preparation.call_count, 1)
                launch = json.loads(layout.path(".run_all/launch.json").read_text())
                self.assertEqual(launch["options"]["--threads"], [["10"]])
                self.assertNotIn("--q0-supplement-scope", launch["options"])
                self.assertNotIn("--q0-supplement-scope", launch["argv"])
                self.assertEqual((output / "run-count.txt").read_text(), "run\n")
                self.assertEqual(layout.path("metadata/prepare_options.tsv").read_bytes(), original_metadata)
                self.assertIn("[SKIP_VALID] [ref:ds]", layout.path("logs/run_all.log").read_text())
                self.assertEqual(server_run.execute(["-o", str(output)], root), 0)
                self.assertEqual(handoff.call_count, 0)
                ref.write_text(">r\nACGTACGT\n")
                with self.assertRaisesRegex(server_run.RunnerError, "Input changed"):
                    server_run.execute(argv, root)
                self.assertEqual(preparation.call_count, 1)
                lock = server_run.WorkspaceLock(output, "other-run")
                lock.acquire()
                try:
                    with self.assertRaisesRegex(server_run.RunnerError, "already running"):
                        server_run.execute(["-o", str(output)], root)
                finally:
                    lock.release()

    def test_refill_limit_updates_command_without_repreparing(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = root / ".prepare_lib/tools/grt_step2.py"
            runtime.parent.mkdir(parents=True)
            runtime.write_text('# supports --max-fill\n')
            script = root / "run_grt_step2.sh"
            script.write_text("#!/usr/bin/env bash\nset -euo pipefail\npython3 '/path with spaces/grt_step2.py' --server-dir '/workspace with spaces' --max-fill 1000000\n")
            server_run.update_fill_limit(root, "2000000")
            self.assertIn("--max-fill 2000000", script.read_text())
            self.assertIn("'/workspace with spaces'", script.read_text())
            before = script.stat().st_mtime_ns
            server_run.update_fill_limit(root, "2000000")
            self.assertEqual(script.stat().st_mtime_ns, before)

    def test_refill_limit_updates_canonical_or_forwarding_workspace(self):
        for name in ("lgz", "grt"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                runtime = root / ".prepare_lib/tools"
                runtime.mkdir(parents=True)
                (runtime / "lgz_step2.py").write_text("# supports --max-fill\n")
                if name == "grt":
                    (runtime / "grt_step2.py").write_text("# compatibility forwarding module\n")
                script = root / f"run_{name}_step2.sh"
                script.write_text(f"#!/usr/bin/env bash\npython3 /runtime/{name}_step2.py --server-dir /workspace --max-fill 1000000\n")
                before = script.read_text()
                server_run.update_fill_limit(root, "2000000")
                self.assertEqual(script.read_text(), before.replace("1000000", "2000000"))
                mtime = script.stat().st_mtime_ns
                server_run.update_fill_limit(root, "2000000")
                self.assertEqual(script.stat().st_mtime_ns, mtime)

    def test_refill_limit_keeps_legacy_combined_workspace_supported(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = root / ".prepare_lib/tools/grt_step12.py"
            runtime.parent.mkdir(parents=True)
            runtime.write_text('# supports --max-fill\n')
            script = root / "run_grt_step12.sh"
            script.write_text("#!/usr/bin/env bash\npython3 /runtime/grt_step12.py --server-dir /workspace\n")
            server_run.update_fill_limit(root, "2000000")
            self.assertIn("grt_step12.py", script.read_text())
            self.assertIn("--max-fill 2000000", script.read_text())
            self.assertFalse((root / "run_grt_step2.sh").exists())

    def test_large_refill_limit_preserves_other_candidate_checks(self):
        gap = {"object_id": "gap", "chr": "chr06", "start0": 10000, "end0": 10100}
        left = {"object_id": "gap", "chr": "chr06", "side": "L", "target": "donor", "strand": "+",
                "block_length": 10000, "identity": .99, "line_number": 1, "qlen": 10000,
                "qstart": 0, "qend": 10000, "tstart": 0, "tend": 10000, "mapq": 60}
        right = {**left, "side": "R", "line_number": 2, "tstart": 1510000, "tend": 1520000}
        member = {"member_id": "member", "dataset_name": "assembly", "contig_name": "contig_40",
                  "orientation": "+", "source_start": "1", "source_end": "1520000"}
        args = ("step2", [left, right], [gap], {"donor": member}, {"donor": "A" * 1520000})
        candidates, rejected = build_candidates(*args)
        self.assertFalse(candidates)
        self.assertEqual(rejected[0]["reason"], "fill_length_gt_1000000")
        candidates, rejected = build_candidates(*args, max_fill_length=2000000)
        self.assertFalse(rejected)
        self.assertEqual(candidates[0]["fill_length"], 1500000)
        right["strand"] = "-"
        candidates, rejected = build_candidates(*args, max_fill_length=2000000)
        self.assertFalse(candidates)
        self.assertEqual(rejected[0]["reason"], "anchor_strands_disagree")

    def test_self_alignment_threshold_aliases_are_canonicalized(self):
        options = server_run.parse_options(
            ["-sm", "250", "-sn", "75"], Path.cwd()
        )
        self.assertEqual(options["--self-m"], [["250"]])
        self.assertEqual(options["--self-n"], [["75"]])
        self.assertNotIn("-sm", options)
        self.assertNotIn("-sn", options)

    def test_interrupted_preparation_does_not_inject_supplement_scope(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            ref = root / "ref.fa"
            ref.write_text(">a\nACGT\n")
            output = root / "workspace"
            argv = ["-o", str(output), "--ref", str(ref), "--ds", "A", str(ref)]
            with patch.object(server_run, "prepare_workspace", return_value=7) as prepare:
                self.assertEqual(server_run.execute(argv, root), 7)
                manifest = WorkspaceLayout.detect(output).path(".run_all/launch.json")
                legacy = json.loads(manifest.read_text())
                expected = list(legacy["argv"])
                self.assertNotIn("--q0-supplement-scope", expected)
                legacy["options"]["--reference-schedule"] = [["shared"]]
                legacy["argv"][2:2] = ["--reference-schedule", "shared"]
                manifest.write_text(json.dumps(legacy))
                self.assertEqual(server_run.execute(["-o", str(output)], root), 7)
                self.assertEqual(prepare.call_args.args[1], expected)
                self.assertEqual(json.loads(manifest.read_text()), legacy)

    def test_step1_scope_is_explicit_and_canonical(self):
        for alias in ("--lgz-step1-mummer-scope", "--grt-step1-mummer-scope"):
            self.assertEqual(server_run.parse_options([alias, "gap-screen"], Path.cwd()),
                             {"--grt-step1-mummer-scope": [["gap-screen"]]})
            with self.assertRaises(server_run.RunnerError):
                server_run.parse_options([alias, "invalid"], Path.cwd())

    def test_removed_q0_supplement_scope_is_rejected(self):
        with self.assertRaisesRegex(server_run.RunnerError, "q0-supplement-scope"):
            server_run.parse_options(["--q0-supplement-scope", "full"], Path.cwd())

    def test_invalid_limit_and_unknown_resume_options_fail(self):
        for option in ["--max-fill", "--self-m", "--self-n", "-sm", "-sn"]:
            for value in ["0", "-1", "1.5", "nope"]:
                with self.assertRaises(server_run.RunnerError):
                    server_run.parse_options([option, value], Path.cwd())
        with self.assertRaises(server_run.RunnerError):
            server_run.parse_options(["--unknown", "value"], Path.cwd())

    def test_removed_aligner_options_are_rejected(self):
        with self.assertRaises(server_run.RunnerError):
            server_run.parse_options(["--blastn-dust", "yes"], Path.cwd())

    def test_aligner_option_is_removed(self):
        prepare = Path(__file__).resolve().parents[1] / "prepare.sh"
        for engine in ["minimap2", "blastn", "winnowmap"]:
            with self.assertRaises(server_run.RunnerError):
                server_run.parse_options(["--aligner", engine], Path.cwd())
            completed = subprocess.run(
                ["bash", str(prepare), "--aligner", engine],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertIn("Unknown argument: --aligner", completed.stderr)

    def test_typed_read_symlinks_preserve_requested_alias(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target_hifi = root / "real_hifi.fq"
            target_ont = root / "real_ont.fq"
            target_hifi.write_text(">r\nACGT\n", encoding="utf-8")
            target_ont.write_text(">r\nTGCA\n", encoding="utf-8")
            alias_hifi = root / "alias_hifi.fq"
            alias_ont = root / "alias_ont.fq"
            alias_hifi.symlink_to(target_hifi)
            alias_ont.symlink_to(target_ont)
            parsed = server_run.parse_options(
                ["--hifi", "alias_hifi.fq", "--ont", "alias_ont.fq"],
                root,
            )
            self.assertEqual(parsed["--hifi"], [[str(alias_hifi)]])
            self.assertEqual(parsed["--ont"], [[str(alias_ont)]])

    def test_locality_and_donor_policy_options_are_validated_and_forwarded(self):
        for flag, valid, invalid in (
            ("--chr-assignment-policy", ("v1", "v2"), ("v3", "auto")),
            ("--donor-policy", ("v1", "v2", "donor_assignment_policy_v1", "donor_locus_policy_v2"), ("v3", "strict")),
            ("--donor-scope", ("pool", "global", "safe_donor_pool_v2"), ("local", "per-chr")),
        ):
            for value in valid:
                self.assertEqual(server_run.parse_options([flag, value], Path.cwd()), {flag: [[value]]})
            for value in invalid:
                with self.assertRaises(server_run.RunnerError):
                    server_run.parse_options([flag, value], Path.cwd())
