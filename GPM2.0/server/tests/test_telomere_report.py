import json
from telomere_fixture import Case
from refine_report import automatic_overview_digest, _with_manual_section
from run_orchestration import sha256_file
from telomere_report import extract_batch, overlay, re_render_batch, strip_block, write


class Sections(Case):
    def test_manual_and_tel_independent_of_gap_hash(self):
        p = self.dir / "report"
        html = "<main>base\n</main>"
        p.write_text(html)
        old = automatic_overview_digest(p)
        value = overlay(_with_manual_section(html, "m"), "a" * 32)
        p.write_text(value)
        self.assertEqual(automatic_overview_digest(p), old)
        self.assertEqual(overlay(value, "a" * 32), value)
        with self.assertRaises(ValueError):
            strip_block(value.replace("END -->", "corrupt -->"))

    def test_legacy_to_new_overlay_idempotent_and_placed_before_final_path(self):
        batch = "b" * 32
        base_html = (
            "<main>"
            '<section class="panel" id="auto-refinement">gap</section>'
            '<section class="panel" id="final-path">final</section>'
            "</main>"
        )
        p = self.dir / "overview.html"
        p.write_text(base_html, encoding="utf-8")
        orig_digest = automatic_overview_digest(p)

        legacy_block = (
            "<!-- CGAT:TELOMERE_SECTION:START -->\n"
            f'<section><h2>Telomere refinement / 端粒优化</h2><a href="04_telomere/{batch}/report.html">Comparison / 比较</a></section>\n'
            "<!-- CGAT:TELOMERE_SECTION:END -->\n"
        )
        legacy_html = _with_manual_section(base_html.replace("</main>", legacy_block + "</main>"), "manual")
        p.write_text(legacy_html, encoding="utf-8")
        self.assertEqual(automatic_overview_digest(p), orig_digest)
        self.assertEqual(extract_batch(legacy_html), batch)

        comp = {
            "batch": batch,
            "denominator": 1,
            "parent": {"parent_id": "lgz", "assembly_sha256": "1" * 64},
            "motif_votes": {"CCCTAAA": 3},
            "census": {
                "before": {
                    "Chr01.L": {"present": False, "window_start": 0, "window_end": 2000, "matched_rule_ids": []},
                    "Chr01.R": {"present": True, "window_start": 8000, "window_end": 10000, "matched_rule_ids": ["plant"]},
                },
                "targets": ["Chr01.L"],
            },
            "tools": {
                "degap": {"status": "published", "new_positive": 1, "final_positive": 2, "accepted_bp": 3400},
                "teloclip": {"status": "published", "new_positive": 0, "final_positive": 1, "accepted_bp": 0},
            },
            "ends": [
                {
                    "tool": "degap", "chrom": "Chr01", "side": "L", "q3_status": "missing",
                    "parent_present": False, "target": True, "native_status": "extended",
                    "native_delta_bp": 3400, "accepted_delta_bp": 3400, "decision": "accepted",
                    "reason": "accepted", "support_tier": "multi_molecule", "distinct_molecules": 3,
                    "before_rule_ids": "", "after_rule_ids": "plant", "final_present": True,
                },
                {
                    "tool": "degap", "chrom": "Chr01", "side": "R", "q3_status": "already_present",
                    "parent_present": True, "target": False, "native_status": "extended",
                    "native_delta_bp": 0, "accepted_delta_bp": 0, "decision": "not_targeted",
                    "reason": "not_targeted", "support_tier": None, "distinct_molecules": None,
                    "before_rule_ids": "plant", "after_rule_ids": "plant", "final_present": True,
                },
            ],
        }
        upgraded = overlay(legacy_html, batch, comp)
        self.assertNotIn("Telomere refinement / 端粒优化", upgraded)
        self.assertIn('id="telomere-refinement"', upgraded)
        self.assertIn("DEGAP (TelSeeker) 报告 ↗", upgraded)
        self.assertIn("DEGAP (TelSeeker) report ↗", upgraded)
        self.assertIn(f'href="04_telomere/{batch}/degap/report.html"', upgraded)
        self.assertNotIn(f'href="04_telomere/{batch}/report.html"', upgraded)
        self.assertNotIn(f'href="04_telomere/{batch}/teloclip/report.html"', upgraded)
        self.assertIn('data-story-open="auto-tel-inspector"', upgraded)
        self.assertIn('data-tel-chr="Chr01"', upgraded)
        self.assertIn('data-tel-side="L"', upgraded)
        self.assertIn('id="auto-tel-inspector"', upgraded)
        self.assertIn(f'04_telomere/{batch}/degap/report.html#end-Chr01.L', upgraded)
        self.assertIn("结构示意（无逐条比对坐标）", upgraded)
        self.assertNotIn("Certified subtelomeric flank anchor zone", upgraded)
        self.assertNotIn("父本末端非重复侧翼锚点核验区", upgraded)
        self.assertEqual(extract_batch(upgraded), batch)
        self.assertLess(upgraded.index('id="auto-refinement"'), upgraded.index('id="telomere-refinement"'))
        self.assertLess(upgraded.index('id="telomere-refinement"'), upgraded.index('id="final-path"'))
        self.assertEqual(overlay(upgraded, batch, comp), upgraded)
        p.write_text(upgraded, encoding="utf-8")
        self.assertEqual(automatic_overview_digest(p), orig_digest)

        # Real production overview emits class="panel path-story" on final-path.
        prod_html = (
            "<main>"
            '<section class="panel path-story" id="auto-refinement">gap</section>'
            '<section class="panel path-story" id="final-path">final</section>'
            "</main>"
        )
        prod_up = overlay(prod_html, batch, comp)
        self.assertLess(prod_up.index('id="auto-refinement"'), prod_up.index('id="telomere-refinement"'))
        self.assertLess(prod_up.index('id="telomere-refinement"'), prod_up.index('id="final-path"'))

    def test_write_and_rerender_degap_telseeker_report_and_native_binding(self):
        batch = "c" * 32
        secret = "/private/cluster/reads/sample_hifi.fq.gz"
        native_dir = self.dir / "native_job"
        vis_dir = native_dir / "visual.report"
        vis_dir.mkdir(parents=True)
        (vis_dir / "Global.report.html").write_text(
            "<!DOCTYPE html><html><head><title>DEGAP (TelSeeker) Report</title></head><body>"
            f"<p>Input: {secret}</p>"
            '<a href="../genome.telomere.check/left.fa">Left FASTA</a>'
            '<a href="Chr01.L.report.html">Detail</a>'
            '<img src="data:image/png;base64,cG5n">'
            "<script>const ok = 1;</script></body></html>",
            encoding="utf-8",
        )
        (vis_dir / "Chr01.L.report.html").write_text(
            "<!DOCTYPE html><html><head><title>DEGAP (TelSeeker) Report · Chr01.L</title></head>"
            '<body><a href="Global.report.html">Back</a></body></html>',
            encoding="utf-8",
        )

        parent = {
            "parent_id": "lgz",
            "assembly_sha256": "2" * 64,
            "parent_metrics": {"degap": {"closed": 0, "accepted_edits": 0}},
        }
        census = {
            "before": {
                "Chr01.L": {
                    "present": False, "window_start": 0, "window_end": 2000,
                    "matched_rule_ids": [], "report_signal_intervals": [],
                },
                "Chr01.R": {
                    "present": True, "window_start": 98000, "window_end": 100000,
                    "matched_rule_ids": ["plant"], "report_signal_intervals": [[99200, 100000]],
                },
            },
            "q3_status": {"Chr01.L": "missing", "Chr01.R": "already_present"},
            "targets": ["Chr01.L"],
            "counts": {"CCCTAAA": 1},
            "skip": None,
        }
        tools = {
            "degap": {"status": "published", "attempt": "d" * 32, "native_executed": True},
            "teloclip": {"status": "published", "attempt": "e" * 32, "native_executed": True},
        }
        rows = [
            {
                "batch": batch, "parent_id": "lgz", "parent_sha256": "2" * 64,
                "tool": "degap", "chrom": "Chr01", "side": "L", "q3_status": "missing",
                "parent_present": False, "target": True, "native_status": "extended",
                "native_delta_bp": 4200, "accepted_delta_bp": 4200, "decision": "accepted",
                "reason": "accepted", "support_tier": "multi_molecule", "distinct_molecules": 4,
                "before_rule_ids": "", "after_rule_ids": "plant", "final_present": True, "evidence_id": "Chr01.L",
            },
            {
                "batch": batch, "parent_id": "lgz", "parent_sha256": "2" * 64,
                "tool": "degap", "chrom": "Chr01", "side": "R", "q3_status": "already_present",
                "parent_present": True, "target": False, "native_status": "extended",
                "native_delta_bp": None, "accepted_delta_bp": None, "decision": "not_targeted",
                "reason": "not_targeted", "support_tier": None, "distinct_molecules": None,
                "before_rule_ids": "plant", "after_rule_ids": "plant", "final_present": True, "evidence_id": None,
            },
            {
                "batch": batch, "parent_id": "lgz", "parent_sha256": "2" * 64,
                "tool": "teloclip", "chrom": "Chr01", "side": "L", "q3_status": "missing",
                "parent_present": False, "target": True, "native_status": "no_connections",
                "native_delta_bp": None, "accepted_delta_bp": None, "decision": "no_connections",
                "reason": "no_connections", "support_tier": None, "distinct_molecules": None,
                "before_rule_ids": "", "after_rule_ids": "", "final_present": False, "evidence_id": None,
            },
            {
                "batch": batch, "parent_id": "lgz", "parent_sha256": "2" * 64,
                "tool": "teloclip", "chrom": "Chr01", "side": "R", "q3_status": "already_present",
                "parent_present": True, "target": False, "native_status": "no_connections",
                "native_delta_bp": None, "accepted_delta_bp": None, "decision": "not_targeted",
                "reason": "not_targeted", "support_tier": None, "distinct_molecules": None,
                "before_rule_ids": "plant", "after_rule_ids": "plant", "final_present": True, "evidence_id": None,
            },
        ]

        out_dir = self.dir / "04_telomere" / batch
        out_dir.parent.mkdir(parents=True)
        write(
            out_dir,
            batch,
            parent,
            census,
            tools,
            rows,
            native_dirs={"degap": native_dir},
            private_paths=[secret],
        )

        degap_html = (out_dir / "degap/report.html").read_text(encoding="utf-8")
        self.assertIn("DEGAP (TelSeeker) 报告", degap_html)
        self.assertIn("DEGAP (TelSeeker) Report", degap_html)
        self.assertIn("Content-Security-Policy", degap_html)
        self.assertIn('data-lang-btn="zh"', degap_html)
        self.assertIn('data-theme-toggle="1"', degap_html)
        self.assertIn('id="tel-inspector-dialog"', degap_html)
        self.assertIn("native_visualization/pages/Global.report.html", degap_html)
        self.assertIn("native_visualization/pages/Chr01.L.report.html", degap_html)

        nv_global = (out_dir / "degap/native_visualization/pages/Global.report.html").read_text(encoding="utf-8")
        self.assertNotIn(secret, nv_global)
        self.assertIn("[private reads]", nv_global)
        self.assertNotIn("../genome.telomere.check", nv_global)
        self.assertIn("Content-Security-Policy", nv_global)

        cmp_html = (out_dir / "report.html").read_text(encoding="utf-8")
        self.assertIn("端粒精修对比报告", cmp_html)
        self.assertIn("Telomere Refinement Comparison", cmp_html)
        self.assertIn("DEGAP (TelSeeker) 报告 ↗", cmp_html)

        # Simulate legacy unstyled HTML and verify re_render_batch upgrades all pages & updates manifest.json
        (out_dir / "degap/report.html").write_text("<html>legacy</html>", encoding="utf-8")
        re_render_batch(out_dir)
        refreshed = (out_dir / "degap/report.html").read_text(encoding="utf-8")
        self.assertIn("DEGAP (TelSeeker) 报告", refreshed)
        manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        for rel, sha in manifest.items():
            self.assertEqual(sha256_file(out_dir / rel), sha)
