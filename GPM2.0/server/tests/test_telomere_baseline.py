from telomere_fixture import Case
from telomere_baseline import choose


class Parents(Case):
    def test_linear_rank(self):
        tools = ["lrgapcloser", "tgsgapcloser", "quartet", "degap"]
        batch = {"status": "partial_failure", "tools": {t: {"status": "published"} for t in tools}}
        m = {t: {"closed": 4, "accepted_edits": 5} for t in tools}
        self.assertEqual(choose("auto", batch, m), "degap")
        m["quartet"]["accepted_edits"] = 6
        self.assertEqual(choose("auto", batch, m), "quartet")
        m["lrgapcloser"]["closed"] = 5
        self.assertEqual(choose("auto", batch, m), "lrgapcloser")
        self.assertEqual(choose("gap:degap", batch, m), "degap")
        with self.assertRaisesRegex(ValueError, "blocked_parent"):
            choose("auto", {"status": "failed", "tools": {"degap": {"status": "failed"}}}, {})
        self.assertEqual(choose("auto", {"status": "no_remaining_gaps", "tools": batch["tools"]}, {}), "lgz")

    def test_sealed_gap_publication_is_the_actual_input(self):
        import shutil
        from refinement_bundle_fixture import create
        from refinement_reports import build_tool_report
        from refinement_batch import publish_batch, check_seal
        from run_all_runner import WorkspaceLock
        from lgz_final import publish_baseline
        from workspace_layout import WorkspaceLayout
        from telomere_baseline import resolve
        from run_orchestration import sha256_file

        if not all(shutil.which(t) for t in ("samtools", "minimap2", "zip")):
            self.skipTest("controlled publication needs indexing tools")
        root = self.dir / "committed"
        result, _, _ = create(
            root, job_outputs=True, project_delivery=True, with_source_evidence=True, sequence="GTTTAC"
        )
        layout = WorkspaceLayout.detect(root)
        lock = WorkspaceLock(root, "upstream")
        lock.acquire()
        self.addCleanup(lock.release)
        publish_baseline(root, lock)
        report = build_tool_report(root, result)
        batch = {
            "batch_id": "b" * 32,
            "status": "staged",
            "exit_code": 0,
            "tools": {"degap": dict(status="staged", run_id=result["run_id"], report=report)},
        }
        outcome = publish_batch(root, lock, dict(batch=batch, staged_results={"degap": result}, exit_code=0))
        self.assertEqual(outcome["exit_code"], 0, outcome)
        # The archived pre-terminal-census fixture predates this sidecar. Supply
        # a census artifact; this test covers parent selection, not its biology.
        census = layout.path("grt/evidence/step3/terminal_status.tsv")
        census.parent.mkdir(parents=True, exist_ok=True)
        census.touch()
        parent, lineage, seals = resolve(layout, {"run_id": "standalone", "baseline": "gap:degap"}, False)
        check_seal(seals)
        self.assertEqual(parent, layout.path("05_final/01_degap"))
        self.assertNotEqual(lineage["assembly_sha256"], lineage["lgz_sha256"])
        self.assertEqual(lineage["parent_tx"], batch["tools"]["degap"]["publication_transaction"])
        self.assertEqual(sha256_file(parent / "assembly.fa"), lineage["assembly_sha256"])
