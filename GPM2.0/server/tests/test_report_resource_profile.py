"""Deterministic journals and sanitized projections are independent of scientific receipts."""

import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import resource_telemetry as t
from server_report_collect import optional_resource_profile
from workspace_layout import WorkspaceLayout


class Trace:
    def __init__(self, run="fixture-run", entry="full", lineage=None, parent=None):
        self.inv = str(uuid.uuid4())
        self.lineage = lineage or str(uuid.uuid4())
        self.rs = []
        self.run = run
        self.ts = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        self.add(
            0,
            "open",
            dict(
                lineage=self.lineage,
                parent_inv=parent,
                run_id=run,
                baseline_digest=None,
                request_digest=None,
                started_utc=self.ts.isoformat(),
                entry=entry,
                env=t._environment(
                    dict(
                        architecture="x86_64",
                        platform="linux",
                        requested_threads=4,
                        effective_cpu_limit=3.5,
                        declared_memory_bytes=t.GIB,
                        memory_limit_gib=1,
                        quota_source="explicit",
                        cpu_meter="cgroup2_usage",
                        rss_meter="proc_descendants",
                        storage_basis="allocated",
                        cache_scope="unknown",
                        run_class="fresh_unverified",
                    )
                ),
            ),
        )

    def add(self, s, k, p):
        self.rs.append(dict(v=1, inv=self.inv, seq=len(self.rs), mono_ns=round(s * 1e9), kind=k, payload=p))

    def begin(self, s, u, **kw):
        a = str(uuid.uuid4())
        self.add(
            s,
            "begin",
            dict(
                dict(
                    attempt=a,
                    unit_id=u,
                    source_unit="/private/raw-label",
                    parent_attempt=None,
                    group=t.group(u),
                    batch=None,
                    tool_attempt=None,
                    parent_variant=None,
                ),
                **kw,
            ),
        )
        return a

    def end(self, s, a, ex="computed", status="success", cpu=None):
        self.add(
            s,
            "end",
            dict(
                attempt=a,
                status=status,
                execution=ex,
                origin_ref=None,
                cache_evidence=["prior_hit" if ex == "cache_reused" else "unobserved"],
                single_max_rss_bytes=72,
                wait_cpu_s=cpu,
            ),
        )

    def sample(self, s, rss, cpu, epoch=0):
        self.add(
            s,
            "sample",
            dict(
                dict.fromkeys(t.SAMPLE),
                attempt=None,
                scope_id="cg2",
                meter_epoch=epoch,
                quality="measured",
                tree_rss_bytes=rss,
                cpu_total_s=cpu,
                threads=22,
                procs=2,
            ),
        )

    def disk(self, s, w, v):
        self.add(
            s,
            "disk",
            dict(
                attempt=None,
                scan_start_ns=round(s * 1e9),
                scan_end_ns=round(s * 1e9),
                workspace_bytes=w,
                scratch_bytes=v,
                basis="allocated",
                quality="measured",
            ),
        )

    def close(self, s, status="success"):
        self.add(
            s,
            "close",
            dict(status=status, ended_utc=(self.ts + dt.timedelta(seconds=s)).isoformat(), dropped=0),
        )

    def raw(self):
        return b"".join(t.encode(r) + b"\n" for r in self.rs)

    def seal(self, root, binding=None, delivery=None):
        home = root / ".runtime/metrics/invocations" / self.inv
        home.mkdir(parents=True)
        data = self.raw()
        (home / "timeline.jsonl").write_bytes(data)
        st = root.stat()
        (home / "closed.json").write_bytes(
            t.encode(
                dict(
                    last_seq=len(self.rs) - 1,
                    digest=t.sha(data),
                    lineage=self.lineage,
                    run_id=self.run,
                    lgz_run=self.run,
                    parent_inv=self.rs[0]["payload"]["parent_inv"],
                    delivery=delivery,
                    workspace=[st.st_dev, st.st_ino],
                    binding=binding
                    or dict.fromkeys(("baseline_digest", "request_digest", "completion_digest")),
                )
            )
        )
        return home


class ProfileTests(unittest.TestCase):
    def test_exact_extrema_exclusive_wall_and_separate_endpoint_cpu(self):
        tr = Trace()
        a = tr.begin(0, "gap.degap")
        tr.sample(0, 32, 10)
        tr.disk(1, 900, 1)
        tr.sample(2, 43, 14)
        b = tr.begin(2, "tel.telseeker")
        tr.disk(3, 3, 800)
        tr.sample(4, 44, 16)
        tr.end(4, b, cpu=1.5)
        tr.sample(5, 50, 16)
        tr.end(5, a, cpu=9)
        tr.close(5)
        p = t.project([tr.rs], "final")
        t.validate_profile(p)
        s = p["summary"]
        self.assertEqual((s["cpu_s"], s["avg_cores"], s["peak_cores"], s["cpu_util_pct"]), (6, 1.2, 2, 30))
        self.assertEqual(s["tree_peak_bytes"], 50)
        self.assertEqual(s["storage_peak_bytes"], 901)
        self.assertEqual(s["scratch_peak_bytes"], 800)
        self.assertEqual(s["stage_share_s"], {"gap": 3, "parallel": 2})
        self.assertEqual(s["expected_units"], 2)
        self.assertEqual(s["single_max_rss_bytes"], 72)
        self.assertEqual([r["id"] for r in p["tool_comparison"]], list(t.TOOLS))
        self.assertNotIn("/private", str(p))
        self.assertEqual(p["unit_metrics"]["gap.degap"][0]["cpu_s"], 9)

    def test_gaps_reuse_zero_and_untrusted_clock(self):
        a = Trace()
        n = a.begin(0, "step23")
        a.sample(0, 0, 60)
        a.sample(1, 0, 4, 1)
        a.sample(13, None, None, 1)
        a.end(13, n, "cache_reused", "skipped")
        a.close(13, "interrupted")
        b = Trace(parent=a.inv, lineage=a.lineage)
        b.close(1)
        p = t.project([a.rs, b.rs], "interrupted")
        t.validate_profile(p)
        self.assertIn("counter_reset", p["flags"])
        self.assertIn("clock_gap", p["flags"])
        self.assertIsNone(p["summary"]["cpu_s"])
        self.assertEqual(p["summary"]["tree_peak_bytes"], 0)
        self.assertIsNone(p["summary"]["elapsed_span_s"])
        self.assertEqual(p["segments"][1]["axis"], "active_concatenated")
        self.assertEqual(p["summary"]["executed_units"], 0)
        self.assertNotIn("step2", p["unit_metrics"])

    def test_several_days_reduction_spikes_and_overload(self):
        tr = Trace()
        count = 35000
        a = tr.begin(0, "alignment")
        peak = 1234567 * t.MIB
        tr.sample(0, 100, 0)
        for i in range(1, count):
            if i == 9001:
                tr.end(i * 5, a)
                a = tr.begin(i * 5, "step2")
            tr.sample(i * 5, peak if i == 9001 else 111, i * 5)
            if i % 12 == 3:
                tr.disk(i * 5 + 0.1, 10 * t.MIB, (40000 if i == 12099 else 2) * t.MIB)
        tr.end(count * 5, a)
        tr.close(count * 5)
        p = t.project([tr.rs], "final")
        s = p["summary"]
        self.assertEqual(s["tree_peak_bytes"], peak)
        self.assertEqual(s["storage_peak_bytes"], 40010 * t.MIB)
        self.assertLessEqual(len(p["series"]["rows"]), 480)
        self.assertIn(1234567, [r[2] for r in p["series"]["rows"]])
        self.assertIn(40000, [r[7] for r in p["series"]["rows"]])
        self.assertLess(len(t.encode(p)), 60000)
        self.assertEqual(t.project([tr.rs], "final"), p)
        tr = Trace()
        for i in range(500):
            u = tr.begin(i, "q0" if i % 2 else "alignment")
            tr.sample(i, 5, i)
            tr.end(i + 1, u)
        tr.close(500)
        p = t.project([tr.rs], "final")
        self.assertIn("budget_limited", p["flags"])
        self.assertFalse(p["series"]["rows"])
        self.assertLess(len(t.encode(p)), 60000)
        self.assertEqual(p["summary"]["tree_peak_bytes"], 5)

    def test_torn_duplicate_hole_invalid_and_unknown_version(self):
        tr = Trace()
        tr.sample(0, 0, 0)
        tr.close(1)
        lines = tr.raw().splitlines(keepends=True)
        self.assertEqual(t.journal(lines[0] + lines[0] + lines[1] + b'{"v'), tr.rs[:2])
        self.assertIn("drop", t.project([t.journal(lines[0] + lines[2])], "interrupted")["flags"])
        for key, value in [("v", 2), ("seq", -1), ("mono_ns", float("nan"))]:
            r = dict(tr.rs[1])
            r[key] = value
            with self.assertRaises(ValueError):
                t.journal(lines[0] + json.dumps(r).encode() + b"\n")
        for data in (
            lines[0] + lines[1] + lines[1].replace(b'"threads":22', b'"threads":11'),
            lines[0] + b"X\n",
            lines[0] + b"0" * 20000 + b"\n",
        ):
            with self.assertRaises(ValueError):
                t.journal(data)
        tr.rs[1]["payload"]["cpu_total_s"] = -1
        with self.assertRaises(ValueError):
            t.journal(tr.raw())

    def test_detached_fixture_content_binding_and_no_sealed_rewrites(self):
        from report_scenarios_fixture import workspace, RUN
        from regenerate_reports import regenerate
        from post_lgz_refinement import validate_completion

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "job"
            workspace(root, "success")
            l = WorkspaceLayout.detect(root)
            receipt = root / ".runtime/refinement/completions" / f"{RUN}.json"
            html = l.path("06_report/report.html")
            before = (html.read_bytes(), receipt.read_bytes())
            proof = t._json(l.path(".runtime/refinement/project-delivery/committed.json"))
            pair = t._receipt_pair(root, [proof["files"][k] for k in ("full", "light")])
            tr = Trace(RUN)
            tr.sample(0, 5000, 0)
            tr.add(1, "delivery", pair)
            tr.sample(2, 1000, 4)
            tr.close(2)
            tr.seal(root, t._binding(root, RUN), pair)
            env = t.consolidate(root, tr.inv)
            home = root / ".runtime/metrics"
            files = [home / "stage_resources.json", home / "resource_timeline.jsonl"]
            snap = [p.read_bytes() for p in files]
            self.assertEqual(t.consolidate(root, tr.inv), env)
            self.assertEqual(snap, [p.read_bytes() for p in files])
            self.assertEqual(t.project([tr.rs], "pre_delivery")["summary"]["delivery_bytes"], None)
            out = Path(tmp) / "detached"
            regenerate(root, out)
            profile = json.loads((out / "overview_view_model.json").read_text())["lgz_summary"]["timing"][
                "resource_profile"
            ]
            self.assertEqual(profile["cutoff"], "final")
            self.assertEqual(
                profile["summary"]["delivery_bytes"],
                sum(proof["files"][k]["size_bytes"] for k in ("full", "light")),
            )
            self.assertEqual(before, (html.read_bytes(), receipt.read_bytes()))
            self.assertTrue(validate_completion(root, RUN)[0])
            self.assertIsNone(optional_resource_profile(l, "wrong-run", detached=True))
            self.assertIsNone(optional_resource_profile(l, RUN))
            receipt.write_bytes(before[1] + b" ")
            self.assertIsNone(optional_resource_profile(l, RUN, detached=True))
            receipt.write_bytes(before[1])
            # Tampered stage_resources.json envelope fails compact digest/shape verification,
            # while detached_profile never re-hashes multi-GB delivery .zip archives.
            sr_bytes = files[0].read_bytes()
            tampered = json.loads(sr_bytes)
            tampered["resource_profile"]["flags"].append("user@example")
            files[0].write_bytes(json.dumps(tampered).encode())
            self.assertIsNone(optional_resource_profile(l, RUN, detached=True))
            files[0].write_bytes(sr_bytes)
            self.assertIsNotNone(optional_resource_profile(l, RUN, detached=True))
            files[1].unlink()
            files[1].symlink_to(html)
            self.assertIsNone(optional_resource_profile(l, RUN, detached=True))
            self.assertEqual(html.read_bytes(), before[0])

    def test_public_schema_ignores_unknown_versions_and_host_strings(self):
        tr = Trace()
        tr.close(0)
        tr.rs[0]["payload"]["env"]["architecture"] = "/private/hostname"
        p = t.project([tr.rs], "final")
        self.assertIsNone(p["environment"]["architecture"])
        t.validate_profile(p)
        p["flags"].append("user@example")
        with self.assertRaises(ValueError):
            t.validate_profile(p)

    def test_eight_tool_fixture_retains_boundaries_and_csv_attempts(self):
        import render_overview_summary as renderer

        tr = Trace()
        units = ("prepare", *t.LGZ[:5], "lgz_finalize", *t.GAP, *t.TEL, "delivery")
        n = 480
        for j, unit in enumerate(units):
            a = tr.begin(32 * j * 5, unit)
            for i in range(32 * j, 32 * (j + 1)):
                tr.sample(i * 5, (100 + i % 17) * t.MIB, i * 3)
                if i % 12 == 0:
                    tr.disk(i * 5, i * t.MIB, 10 * t.MIB)
            tr.end(32 * (j + 1) * 5, a, cpu=96)
        tr.close(n * 5)
        p = t.project([tr.rs], "final")
        self.assertNotIn("budget_limited", p["flags"])
        self.assertEqual(len(p["bands"]), len(units))
        self.assertEqual(sum(len(v) for v in p["unit_metrics"].values()), len(units))
        self.assertEqual([v["id"] for v in p["tool_comparison"]], list(t.TOOLS))
        self.assertTrue(all(v["wall_s"] is not None for v in p["tool_comparison"]))
        self.assertLess(len(t.encode(p)), 60000)
        if hasattr(renderer, "_resource_profile_runtime_html"):
            legacy = renderer._runtime_bar_html({"lgz_summary": {"timing": {"units": []}}})
            html = renderer._runtime_bar_html(
                {"lgz_summary": {"timing": {"units": [], "resource_profile": p}}}
            )
            self.assertLess(len(html.encode()) - len(legacy.encode()), 60000)
            self.assertIn('viewBox="0 0 960 356"', html)
            self.assertNotIn('data-rt-empty-timeline="1"', html)

    def test_multichr_partial_samples_retain_nonempty_timeline(self):
        import render_overview_summary as renderer

        tr = Trace()
        # Simulate a 55-attempt, 45-band full-lifecycle run with 35 transient partial /proc ticks
        t_cur = 0
        peak_rss = 42 * t.GIB
        for idx in range(55):
            unit = (
                "alignment" if idx < 24 else
                "q0" if idx < 38 else
                "step1" if idx == 38 else
                "step2" if idx == 39 else
                "step3" if idx == 40 else
                "lgz_finalize" if idx == 41 else
                t.GAP[idx - 42] if idx < 46 else
                t.TEL[idx - 46] if idx < 49 else
                "delivery"
            )
            a = tr.begin(t_cur, unit)
            for k in range(22):
                ts = t_cur + k * 5
                if idx < 35 and k == 10:
                    # Transient partial /proc tick (all metrics unavailable)
                    tr.add(
                        ts,
                        "sample",
                        dict(
                            attempt=a,
                            scope_id="proc_tree",
                            meter_epoch=0,
                            tree_rss_bytes=None,
                            cgroup_charge_bytes=None,
                            cgroup_peak_bytes=None,
                            anon_bytes=None,
                            file_bytes=None,
                            swap_bytes=None,
                            cpu_total_s=None,
                            threads=None,
                            procs=None,
                            quality="partial",
                        ),
                    )
                else:
                    rss = peak_rss if (idx == 10 and k == 5) else (2000 + (idx * 37 + k * 19) % 4000) * t.MIB
                    tr.sample(ts, rss, ts * 4)
                if k == 0:
                    tr.disk(ts + 1, (10000 + idx * 500) * t.MIB, 1000 * t.MIB)
            t_cur += 110
            tr.end(t_cur, a, cpu=120)
        tr.close(t_cur)
        p = t.project([tr.rs], "final")
        self.assertNotIn("budget_limited", p["flags"])
        self.assertGreater(len(p["series"]["rows"]), 50)
        self.assertEqual(p["summary"]["tree_peak_bytes"], peak_rss)
        self.assertLess(len(t.encode(p)), 60000)
        # Ensure consecutive all-None separators were deduplicated
        rows = p["series"]["rows"]
        for r1, r2 in zip(rows, rows[1:]):
            self.assertFalse(all(v is None for v in r1[2:]) and all(v is None for v in r2[2:]))
        if hasattr(renderer, "_resource_profile_runtime_html"):
            html = renderer._runtime_bar_html(
                {"lgz_summary": {"timing": {"units": [], "resource_profile": p}}}
            )
            self.assertNotIn('data-rt-empty-timeline="1"', html)
            self.assertIn('viewBox="0 0 960 356"', html)

    def test_multichr_resume_prunes_skipped_alignment_q0_rows_to_preserve_timeline(self):
        tr1 = Trace("r1")
        t_cur = 0
        for idx in range(58):
            unit = "alignment" if idx < 32 else "q0"
            a = tr1.begin(t_cur, unit)
            for k in range(6):
                tr1.sample(t_cur + k * 5, (4000 + idx * 50) * t.MIB, (t_cur + k * 5) * 4)
            t_cur += 30
            tr1.end(t_cur, a, cpu=80)
        for unit in ("step1", "step2", "step3", "lgz_finalize"):
            a = tr1.begin(t_cur, unit)
            tr1.sample(t_cur + 5, 16000 * t.MIB, (t_cur + 5) * 8)
            t_cur += 20
            tr1.end(t_cur, a, cpu=100)
        tr1.close(t_cur, "failed")

        tr2 = Trace("r2", lineage=tr1.lineage, parent=tr1.inv)
        t2 = 0
        for idx in range(58):
            unit = "alignment" if idx < 32 else "q0"
            a = tr2.begin(t2, unit)
            tr2.end(t2, a, ex="cache_reused", status="skipped")
            t2 += 0.01
        d = tr2.begin(t2, "delivery")
        tr2.sample(t2 + 5, 1000 * t.MIB, 10)
        tr2.end(t2 + 10, d, cpu=5)
        tr2.close(t2 + 10, "success")

        p = t.project([tr1.rs, tr2.rs], "final")
        self.assertNotIn("budget_limited", p["flags"])
        self.assertGreater(len(p["series"]["rows"]), 50)
        self.assertLess(len(t.encode(p)), 60000)
        self.assertEqual(len(p["unit_metrics"]["alignment"]), 32)
        self.assertEqual(len(p["unit_metrics"]["q0"]), 26)

    def test_cross_node_anonymous_dev_matches_same_inode(self):
        import os

        dev_a = os.makedev(0, 55) if hasattr(os, "makedev") else 55
        dev_b = os.makedev(0, 59) if hasattr(os, "makedev") else 59
        dev_blk_a = os.makedev(8, 1) if hasattr(os, "makedev") else (8 << 8 | 1)
        dev_blk_b = os.makedev(8, 2) if hasattr(os, "makedev") else (8 << 8 | 2)
        ino = 9230127446086084201
        self.assertTrue(t._same_workspace_id([dev_a, ino], [dev_b, ino]))
        self.assertFalse(t._same_workspace_id([dev_a, ino], [dev_b, ino + 1]))
        self.assertFalse(t._same_workspace_id([dev_blk_a, ino], [dev_blk_b, ino]))
        self.assertTrue(t._same_file_key([dev_a, ino, 100, 1, 2], [dev_b, ino, 100, 1, 2]))
        self.assertFalse(t._same_file_key([dev_a, ino, 100, 1, 2], [dev_b, ino, 101, 1, 2]))
        self.assertFalse(t._same_file_key([dev_blk_a, ino, 100, 1, 2], [dev_blk_b, ino, 100, 1, 2]))

    def test_in_place_refresh_embeds_final_profile_and_rebinds_cleanly(self):
        from report_scenarios_fixture import workspace, RUN
        from regenerate_reports import main as regen_main
        from post_lgz_refinement import validate_completion

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "job"
            workspace(root, "success")
            l = WorkspaceLayout.detect(root)
            proof = t._json(l.path(".runtime/refinement/project-delivery/committed.json"))
            pair = t._receipt_pair(root, [proof["files"][k] for k in ("full", "light")])
            tr = Trace(RUN)
            tr.sample(0, 5000, 0)
            tr.add(1, "delivery", pair)
            tr.sample(2, 1000, 4)
            tr.close(2)
            tr.seal(root, t._binding(root, RUN), pair)
            t.consolidate(root, tr.inv)

            html_path = l.path("06_report/report.html")
            self.assertNotIn('data-rt-profile="1"', html_path.read_text())

            # First --in-place refresh embeds cutoff="final" directly into 06_report/report.html
            regen_main(["--server-dir", str(root), "--in-place"])
            updated = html_path.read_text()
            self.assertIn('data-rt-profile="1"', updated)
            self.assertIn('viewBox="0 0 960 356"', updated)
            self.assertTrue(validate_completion(root, RUN)[0])

            # Telemetry binding remains valid after rebind; second --in-place stays idempotent
            prof = optional_resource_profile(l, RUN, detached=True)
            self.assertIsNotNone(prof)
            self.assertEqual(prof["cutoff"], "final")
            regen_main(["--server-dir", str(root), "--in-place"])
            self.assertTrue(validate_completion(root, RUN)[0])
            self.assertIsNotNone(optional_resource_profile(l, RUN, detached=True))

            # Tampering with completion receipt afterward still breaks detached_profile verification
            receipt = root / ".runtime/refinement/completions" / f"{RUN}.json"
            receipt.write_bytes(receipt.read_bytes() + b" ")
            self.assertIsNone(optional_resource_profile(l, RUN, detached=True))
