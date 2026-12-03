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
        self.assertEqual(save(root, {}, "fresh", groups, fresh=True)["selected"], ["telseeker"])
        self.assertEqual(save(root, {"--telomere-tools": [["none"]]}, "disabled", groups)["selected"], [])
        self.assertEqual(save(root, {}, "resume", groups)["selected"], ["telseeker"])

    def test_prepared_plan_and_public_help(self):
        import subprocess
        from pathlib import Path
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
        for flag in ("--gap-tools / -gt", "--tel-tools / -tt", "default degap", "default telseeker"):
            self.assertIn(flag, text)
        for flag in ("--tel-base", "--telomere-baseline", "-tb"):
            self.assertNotIn(flag, text)
