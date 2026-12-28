from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from telomere_fixture import Case
from telomere_config import save, selection
from refinement_recipes import select_tools
from server_run import parse_options, RunnerError


class Cli(Case):
    def test_flags_and_defaults(self):
        for flag in ("--gap-tools", "-gt", "--gapfill-tools"):
            for value, n in [("all", 4), ("none", 0), ("quartet,degap", 2)]:
                parsed = parse_options([flag, value], self.dir)
                self.assertEqual(len(select_tools(parsed["--gapfill-tools"][0][0], has_reads=True)), n)
        for flag in ("--tel-tools", "-tt", "--telomere-tools"):
            for value, n in [("all", 3), ("none", 0), ("telseeker,telocomp", 2)]:
                parsed = parse_options(["-t", "4", "--tel", "TTAGGG", "3", flag, value], self.dir)
                self.assertEqual(len(selection(parsed["--telomere-tools"][0][0])), n)
                self.assertIn("--tel", parsed)
                self.assertIn("--threads", parsed)
        for old in ("--baseline", "--tel-base", "-tb", "--telomere-baseline"):
            with self.assertRaises(RunnerError):
                parse_options([old, "lgz"], self.dir)
        groups = {"hifi": ["/reads"], "ont": []}
        root = self.layout.root
        self.assertIsNone(save(root, {}, "historical", groups))
        self.assertIsNone(save(root, {"--gapfill-tools": [["all"]]}, "gaponly", groups, fresh=True))
        self.assertEqual(save(root, {}, "fresh", groups, fresh=True)["selected"], ["degap"])
        self.assertEqual(save(root, {"--telomere-tools": [["none"]]}, "disabled", groups)["selected"], [])
        self.assertEqual(save(root, {}, "resume", groups)["selected"], ["degap"])

    def test_integrated_lgz_and_standalone_parent_selection(self):
        groups = {"hifi": ["/reads"], "ont": []}
        self.assertEqual(save(self.layout.root, {}, "integrated", groups, fresh=True)["baseline"], "lgz")
        for i, base in enumerate((None, "auto", "gap:degap", "lgz")):
            opts = {"--baseline": [[base]]} if base else {}
            request = save(self.layout.root, opts, f"direct-{i}", groups, standalone=True)
            self.assertEqual(request["baseline"], base or "auto")

    def test_canonical_selection_and_compatibility_alias(self):
        from refinement_config import ConfigError

        for spelling, expected in [("degap", ["degap"]), ("telseeker", ["degap"]),
                                   ("degap,teloclip", ["degap", "teloclip"]),
                                   ("all", ["degap", "teloclip", "telocomp"])]:
            with self.subTest(spelling=spelling):
                self.assertEqual(selection(spelling), expected)
        for duplicate in ("degap,telseeker", "telseeker,degap"):
            with self.assertRaisesRegex(ConfigError, "unique"):
                selection(duplicate)

    def test_resume_authenticates_legacy_request_and_writes_canonical_new_request(self):
        from refinement_tools import fingerprint
        from refinement_config import ConfigError, json_file
        from run_orchestration import atomic_write_json
        from telomere_config import HOME, load, load_record

        home = self.layout.path(HOME)
        groups = {"hifi": ["/reads"], "ont": []}
        cfg = dict(schema="cgat.telomere-config.v1", tools="telseeker,teloclip", groups=groups)
        sha = fingerprint(cfg)
        req = dict(schema="cgat.telomere-request.v1", run_id="legacy", configuration_sha256=sha,
                   selected=["telseeker", "teloclip"], groups=groups, baseline="auto")
        snap = home / "configurations" / (sha + ".json")
        record = home / "requests/legacy.json"
        for path, value in [(snap, cfg), (home / "config.json", cfg), (record, req)]:
            atomic_write_json(path, value)
        old_bytes = (snap.read_bytes(), record.read_bytes())
        self.assertEqual(load_record(self.layout, "legacy"), req)
        self.assertEqual(load(self.layout, "legacy")["selected"], ["degap", "teloclip"])
        new = save(self.layout.root, {}, "resume", groups)
        self.assertEqual(load_record(self.layout, "resume"), new)
        self.assertEqual(new["selected"], ["degap", "teloclip"])
        self.assertEqual(json_file(home / "config.json")["tools"], "degap,teloclip")
        self.assertEqual((snap.read_bytes(), record.read_bytes()), old_bytes)
        atomic_write_json(record, dict(req, selected=["degap", "teloclip"]))
        with self.assertRaisesRegex(ConfigError, "binding"):
            load(self.layout, "legacy")

    def test_prepared_plan_and_public_help(self):
        import subprocess
        from telomere_config import ensure_plan

        layout = self.layout
        head = "unit_id\tcommand_relpath\tdetail_log_relpath\n"
        plan = layout.path(".run_all/plan.tsv")
        plan.write_text(
            head
            + "".join(
                f"{unit}\t{unit}.sh\tlog\n"
                for unit in ("finalize_evidence", "refinement", "package_full", "package_light")
            )
        )
        before = plan.read_bytes()
        ensure_plan(layout.root)
        self.assertEqual(before, plan.read_bytes())
        save(layout.root, {"--telomere-tools": [["all"]]}, "enroll", {"hifi": ["/reads"], "ont": []})
        ensure_plan(layout.root)
        first = plan.read_bytes()
        ensure_plan(layout.root)
        self.assertEqual(first, plan.read_bytes())
        self.assertEqual(
            [r.split("\t")[0] for r in plan.read_text().splitlines()[1:]],
            ["finalize_evidence", "refinement", "telomere_refinement", "package_full", "package_light"],
        )
        text = subprocess.check_output(
            ["bash", str(Path(__file__).resolve().parents[1] / "prepare.sh"), "--help"], text=True
        )
        for flag in ("--gap-tools / -gt", "--tel-tools / -tt", "default degap", "alias telseeker"):
            self.assertIn(flag, text)
        for flag in ("--tel-base", "--telomere-baseline", "-tb"):
            self.assertNotIn(flag, text)


class Resume(unittest.TestCase):
    """Exercise the public launcher and sealed requests; do not run native workers."""

    def launch(self, *flags):
        import server_run
        from refinement_config import load_request
        from telomere_config import load

        root = self.workspace.root
        with patch.object(server_run, "run_locked_plan", return_value=0) as runner:
            self.assertEqual(server_run.execute(["-o", str(root), *flags], Path(server_run.__file__).parents[1]), 0)
        _, units, lock = runner.call_args.args
        tel = load(self.workspace, lock.run_id)["selected"] if any(u.unit_id == "telomere_refinement" for u in units) else None
        return load_request(root, lock.run_id)["selected"], tel

    def setUp(self):
        from workspace_layout import initialize_workspace
        from refinement_config import save_request

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        self.workspace = initialize_workspace(self.dir / "prepared", job_outputs=True, project_delivery=True)
        self.workspace.path("run_all.sh").touch()
        self.workspace.path(".run_all").mkdir(exist_ok=True)
        self.workspace.path(".run_all/plan.tsv").write_text(
            "unit_id\tcommand_relpath\tdetail_log_relpath\nfinalize_evidence\tfinish.sh\tlog\n"
        )
        self.workspace.path("finish.sh").touch()
        save_request(self.workspace.root, {}, "prepared_lgz_only")
        self.read = str(self.dir / "reads.fa")
        (self.dir / "reads.fa").write_text(">r\nACGT\n")

    def test_first_reads_enroll_both_and_plain_resume_preserves_choice(self):
        self.assertEqual(self.launch(), ([], None))
        self.assertEqual(self.launch("--hifi", self.read), (["degap"], ["degap"]))
        self.assertEqual(self.launch(), (["degap"], ["degap"]))

    def test_explicit_gap_only_stays_gap_only_even_with_replacement_reads(self):
        self.assertEqual(self.launch("--hifi", self.read, "-gt", "degap"), (["degap"], None))
        self.assertEqual(self.launch(), (["degap"], None))
        self.assertEqual(self.launch("--ont", self.read), (["degap"], None))

    def test_telomere_opt_out_on_append(self):
        self.assertEqual(self.launch("--hifi", self.read, "-tt", "none"), (["degap"], None))
        self.assertEqual(self.launch(), (["degap"], None))

    def test_opt_out_before_first_reads_allows_later_explicit_enrollment(self):
        self.assertEqual(self.launch("-tt", "none"), ([], None))
        self.assertEqual(self.launch("--ont", self.read), (["degap"], None))
        self.assertEqual(self.launch("-tt", "teloclip"), (["degap"], ["teloclip"]))

    def test_direct_run_all_first_ont_uses_same_default(self):
        import sys
        import run_all_runner
        from refinement_config import load_request
        from telomere_config import load

        root = self.workspace.root
        argv = ["run_all.sh", "--server-dir", str(root), "--ont", self.read]
        with patch.object(sys, "argv", argv), patch.object(run_all_runner, "run_locked_plan", return_value=0) as runner:
            self.assertEqual(run_all_runner.main(), 0)
        run = runner.call_args.args[2].run_id
        self.assertEqual(load_request(root, run)["selected"], ["degap"])
        self.assertEqual(load(self.workspace, run)["selected"], ["degap"])

    def test_historical_launch_with_reads_but_no_gap_config_is_not_lgz_only(self):
        from telomere_config import save_run_requests
        from workspace_layout import initialize_workspace

        layout = initialize_workspace(self.dir / "older", job_outputs=True, project_delivery=True)
        self.assertIsNone(save_run_requests(layout.root, {"--ont": [[self.read]]}, "again",
                                            saved_reads={"--hifi": [[self.read]]}))

    def test_non_project_layouts_never_infer_telomeres(self):
        from refinement_config import ConfigError
        from telomere_config import save_run_requests
        from workspace_layout import initialize_workspace

        opts = {"--hifi": [[self.read]]}
        v1 = self.dir / "legacy"
        v1.mkdir()
        self.assertIsNone(save(v1, opts, "legacy", {"hifi": [self.read], "ont": []}))
        # Existing typed-read Gap migration error, not a new telomere error.
        with self.assertRaisesRegex(ConfigError, "requires explicit numbered-layout migration"):
            save_run_requests(v1, opts, "legacy")
        numbered = initialize_workspace(self.dir / "numbered")
        self.assertIsNone(save_run_requests(numbered.root, opts, "gap_only"))
