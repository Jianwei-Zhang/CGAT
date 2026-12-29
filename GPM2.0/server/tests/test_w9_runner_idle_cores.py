"""Tiny LGZ fixtures only: exercise scheduling, never native tools."""
import json
import os
from pathlib import Path
from unittest.mock import patch

import refinement_batch
import refinement_recipes
import run_all_runner as runner
import telomere_batch as batch
import test_telomere_batch
from refinement_commit import inventory
from run_orchestration import sha256_file
from telomere_config import HOME
from telomere_fixture import BODY, TRACT, RULES, Case
from workspace_migration import durable_json


class IdleCores(Case):
    def setUp(self):
        super().setUp()
        self.root = self.layout.root
        self.seq = TRACT + BODY + (b"N" * 100 + b"A") * 14 + BODY
        self.parent, _, _, self.request, _ = test_telomere_batch.Batch._setup_batch_fixture(
            self, "degap,teloclip", sequence=self.seq
        )
        self.gap = dict(selected=["degap", "lrgapcloser"], groups=self.request["groups"])
        self.fasta = self.layout.path("grt/q/q4.fa")
        self.fasta.parent.mkdir(parents=True, exist_ok=True)
        self.fasta.write_bytes((self.parent / "assembly.fa").read_bytes())
        final = self.layout.path("metadata/grt_final_path.json")
        durable_json(final, dict(q4_relpath="grt/q/q4.fa"))
        durable_json(self.layout.path(".runtime/refinement/lgz_baseline.json"), dict(
            schema="cgat.lgz-baseline-publication", state="committed", files=inventory(self.parent),
            binding=dict(assembly_sha256=sha256_file(self.fasta), final_path_sha256=sha256_file(final))))
        self.layout.path("metadata/grt_telomere_rules.tsv").write_text("fixture\n")
        self.table = self.layout.path("grt/evidence/step3/terminal_status.tsv")
        self.table.parent.mkdir(parents=True, exist_ok=True)
        self.table.write_text('chr\tterminal\tfinal_status\tmatched_rule_ids_json\n'
                              'chr1\t5prime\trecovered\t["animal"]\n'
                              'chr1\t3prime\talready_present\t["animal"]\n')
        self.enterContext(patch("telomere_baseline.load_locked_telomere_rules", return_value=RULES))
        self.enterContext(patch.object(batch, "resolve_tool_runtime", side_effect=lambda tool: {"tool": tool}))
        self.enterContext(patch("telomere_baseline.validate_contract"))  # no upstream stages in fixture
        self.enterContext(patch("refinement_config.load_request", return_value=self.gap))
        self.enterContext(patch("os.sched_getaffinity", return_value=set(range(96))))
        self.enterContext(patch.object(runner, "_discover_memory_headroom_bytes", return_value=480 << 30))
        self.enterContext(patch.dict(os.environ, CGAT_REFINE_ATTEMPT_PEAK_BYTES="0"))
        self.names = ("refinement", "telomere_refinement", "package_full", "package_light")
        self.units = [runner.PlanUnit(name, name + ".sh", ".runtime/logs/run_all.log") for name in self.names]
        self.runner = runner.Runner(self.root, self.units, "run1", color="never")

    def pair(self):
        return self.runner._refinement_pair(0, 96)

    def assert_parallel(self):
        self.assertEqual(self.pair(), [(72, 360 << 30), (24, 120 << 30)])

    def test_parent_windows_match_worker_and_q3_cannot_veto_discordant_target(self):
        self.fasta.write_bytes(b">chr1 desc\r\n" + b"\r\n".join(
            self.seq[i:i+77] for i in range(0, len(self.seq), 77)))
        with batch.Genome(self.fasta, self.dir) as full:
            expected = batch.census(self.layout, full, full)
        self.assertEqual(expected[1]["targets"], ["chr1.R"])
        self.assertIsNone(expected[1]["skip"])
        with patch("telomere_path.BLOCK", 32):
            view = batch._CensusGenome(self.fasta)
            self.assertEqual(batch.census(self.layout, view, view), expected)
        self.assert_parallel()
        self.table.write_text("missing columns\n")
        self.assert_parallel()
        with patch.object(batch, "census", side_effect=SystemExit(1)):
            self.assert_parallel()

    def test_multirecord_crlf_and_split_headers(self):
        self.fasta.write_bytes(b">short\r\nAGTC\r\n>chr1 description\r\n" + self.seq + b"\r\n>last\r\nACGT")
        with batch.Genome(self.fasta, self.dir) as full:
            for size in (32, 57, 1024, 1 << 20):
                with self.subTest(size=size), patch("telomere_path.BLOCK", size):
                    view = batch._CensusGenome(self.fasta)
                    self.assertEqual(batch.scan(view, RULES), batch.scan(full, RULES))
        # Unwrapped CRLF sequence whose '\r' lands at the exact 2*BLOCK boundary.
        unwrapped = b">chr1\n" + b"A" * 57 + b"\r\n>chr2\r\n" + TRACT + b"\r\n"
        self.fasta.write_bytes(unwrapped)
        with batch.Genome(self.fasta, self.dir) as full, patch("telomere_path.BLOCK", 32):
            view = batch._CensusGenome(self.fasta)
            self.assertEqual(batch.scan(view, RULES), batch.scan(full, RULES))
        # Short chromosome (< window) and overlapping windows (window < len < 2*window).
        with patch("lgz_step3.END_SEARCH_WINDOW", 64), patch("telomere_baseline.W", 64):
            self.fasta.write_bytes(b">s\n" + TRACT[:18] + b"\n>m\n" + TRACT[:40] + b"G" * 20 + TRACT[:40] + b"\n")
            with batch.Genome(self.fasta, self.dir) as full, patch("telomere_path.BLOCK", 32):
                view = batch._CensusGenome(self.fasta)
                self.assertEqual(batch.scan(view, RULES), batch.scan(full, RULES))
        # Corrupt or empty FASTA fails closed.
        for bad in (b"", b">empty\n>chr1\nACGT\n", b">chr1\nACG$T\n"):
            self.fasta.write_bytes(bad)
            with self.assertRaises(ValueError):
                batch._CensusGenome(self.fasta)

    def test_census_skip_reasons_use_current_q4_before_publication(self):
        other = dict(rule_id="second", motif="AACCGG", chromosome_min_repeat=3)
        for left, right, reason in ((b"", b"", "no_canonical_hits"),
                                    (TRACT, TRACT, "no_unresolved_ends"),
                                    (TRACT, b"AACCGG" * 4, "ambiguous_motif")):
            with self.subTest(reason=reason), patch("telomere_baseline.load_locked_telomere_rules",
                                                   return_value=[*RULES, other]):
                self.fasta.write_bytes(b">chr1\n" + left + BODY + b"N" * 100 + BODY + right + b"\n")
                view = batch._CensusGenome(self.fasta)
                self.assertEqual(batch.census(self.layout, view, view)[1]["skip"], "skipped_" + reason)
                with patch.object(batch, "resolve", side_effect=AssertionError) as resolve:
                    self.assertIsNone(self.pair())
                    resolve.assert_not_called()

    def test_gap_requires_every_selected_hit_and_never_syncs(self):
        with patch.object(refinement_batch, "find_completed", side_effect=[{}, None]) as find:
            self.assert_parallel()
            self.assertEqual([c.args[1] for c in find.call_args_list], self.gap["selected"])
        with patch.object(refinement_batch, "find_completed", side_effect=RuntimeError):
            self.assert_parallel()
        with patch.object(refinement_batch, "find_completed", return_value={}), \
                patch.object(refinement_batch, "sync_workspace") as sync:
            self.assertIsNone(self.pair())
            sync.assert_not_called()

    def publish(self):
        def execute(tool, layout, job, parent, counts, *args, **kwargs):
            recipe = dict(target_ends=counts["targets"], mapper_policy=batch.project_policy(self.root),
                          runtime_sha256=batch.fingerprint(batch.resolve_tool_runtime(tool)),
                          recipe=batch.load_telomere_lock()["tools"][tool]["recipe"])
            if tool == "degap":
                recipe["degap_presets"] = batch.effective_degap(self.root)
            return parent.path, "completed", {}, recipe

        with patch.object(batch, "execute_consumer", side_effect=execute), \
                patch("refinement_recipes.prepare_native_reads", return_value={}):
            self.assertEqual(batch.run(self.layout, self.lock, self.request, 1), 0)
        state = batch.current(self.layout)
        self.assertEqual(state["target_ends"], ["chr1.R"])
        return state

    def test_verified_publication_without_native_jobs_and_changed_parent(self):
        self.publish()
        with patch.object(batch, "_native_lookup", side_effect=AssertionError) as lookup, \
                patch.object(batch, "sync_workspace") as sync:
            self.assertIsNone(self.pair())
            lookup.assert_not_called()
            sync.assert_not_called()
        with patch.object(batch, "_current_degap_engine_identity", return_value={"revision": "new"}):
            self.assert_parallel()
        with patch.object(batch, "resolve_tool_runtime",
                          side_effect=lambda tool: {"tool": tool, "bumped": tool == "teloclip"}):
            self.assert_parallel()
        bumped_lock = json.loads(json.dumps(batch.load_telomere_lock()))
        bumped_lock["tools"]["teloclip"]["recipe"] = "bumped-recipe"
        with patch.object(batch, "load_telomere_lock", return_value=bumped_lock):
            self.assert_parallel()
        with patch.object(runner, "_degap_presets_current", return_value=False):
            self.assert_parallel()
        # Stale DEGAP presets must preserve the baseline != "lgz" guard even on census-skip FASTA.
        self.fasta.write_bytes(b">chr1\n" + TRACT + BODY + b"N" * 100 + TRACT + b"\n")
        with patch.object(runner, "_degap_presets_current", return_value=False):
            self.assertEqual(
                runner._idle_refinement_family(
                    self.layout, self.gap, {**self.request, "baseline": "lgz", "selected": ["telseeker"]}
                ),
                "telomere",
            )
            self.assertIsNone(
                runner._idle_refinement_family(
                    self.layout, self.gap, {**self.request, "baseline": "auto", "selected": ["telseeker"]}
                )
            )
        self.fasta.write_bytes((self.parent / "assembly.fa").read_bytes().replace(b"aCgt", b"aCga"))
        self.assert_parallel()

    def test_interrupted_completions_require_current_targets_engine_and_all_tools(self):
        state = self.publish()
        journal = self.layout.path(f"{HOME}/batches/{state['batch']}.json")
        prior = json.loads(journal.read_bytes())
        prior["status"] = "interrupted"
        for row in prior["tools"].values():
            row["status"] = "native_completed"
        durable_json(journal, prior)
        self.enterContext(patch.object(batch, "current", return_value=None))
        before = {p: p.stat().st_mtime_ns for p in self.root.rglob("*")}
        self.assertIsNone(self.pair())
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.root.rglob("*")})
        for tool in self.request["selected"]:
            origin = prior["tools"][tool]["attempt"]
            path = self.layout.path(f"04_refinement/automatic/telomere/lgz/{tool}/02_jobs/{origin}/native-completion.json")
            raw = path.read_bytes()
            for key, bad in [("target_ends", []), ("mapper_policy", {"bad": 1}), ("runtime_sha256", "bad")] + (
                    [("degap_engine", {"revision": "stale"}), ("degap_presets", {})] if tool == "degap" else []):
                with self.subTest(tool=tool, key=key):
                    receipt = json.loads(raw)
                    receipt["result"][3][key] = bad
                    durable_json(path, receipt)
                    self.assert_parallel()
            durable_json(path, dict(json.loads(raw), input_sha256="0" * 64))
            self.assert_parallel()
            path.write_text("{corrupt json")
            self.assert_parallel()
            outside = self.root / "outside.fa"
            outside.write_text(">chr1\nACGT\n")
            escaped = json.loads(raw)
            escaped["result"][0] = str(outside)
            durable_json(path, escaped)
            self.assert_parallel()
            outside.unlink()
            mapping = path.with_name("mapping.json")
            mapping.write_text("{corrupt")
            path.write_bytes(raw)
            self.assert_parallel()
            mapping.unlink()
            path.unlink()
            self.assert_parallel()
            path.write_bytes(raw)
        self.assertIsNone(self.pair())
        Path(self.request["groups"]["hifi"][0]).write_text(">changed\nAG\n")
        self.assert_parallel()

    def test_sequential_children_keep_full_budget_validation_and_package_order(self):
        self.fasta.write_bytes(b">chr1\n" + self.seq + TRACT + b"\n")
        for unit in self.units:
            (self.root / unit.command_relpath).write_text(
                'set -eu\ntest -z "${GPM_REFINEMENT_FD-}${GPM_REFINEMENT_MEMORY_BYTES-}"\n'
                'echo "$GPM_REPORT_UNIT_ID $GPM_TASK_THREADS $GPM_JOB_MEMORY_LIMIT_BYTES" >> grants\n')
        self.enterContext(patch.dict(os.environ, GPM_JOB_MEMORY_LIMIT_BYTES=str(480 << 30),
                                      GPM_REFINEMENT_FD="stale", GPM_REFINEMENT_MEMORY_BYTES="1"))
        for threads in (48, 96):
            with self.subTest(threads=threads):
                self.layout.path("metadata/prepare_options.tsv").write_text(f"key\tvalue\nthreads\t{threads}\n")
                run = runner.Runner(self.root, self.units, "run1", color="never")
                with (patch.object(run, "_terminal_validation", return_value=(True, "fixture")) as validate,
                      patch.object(run, "_delivery_stagings", return_value=[]),
                      patch.object(runner.telemetry, "event") as event):
                    self.assertEqual(run.run(), 0)
                waits = [c.args[1] for c in event.call_args_list if c.args[0] == "WAIT"]
                self.assertEqual(waits, list(self.names))
                grants = self.root / "grants"
                self.assertEqual(grants.read_text().splitlines(), [f"{name} {threads} {480 << 30}" for name in self.names])
                self.assertEqual([call.args[0] for call in validate.call_args_list], list(self.names))
                self.assertTrue(all(row["state"] == "success" for row in run.status_rows))
                grants.unlink()
                with patch.object(refinement_recipes, "_available_memory_bytes", return_value=480 << 30):
                    self.assertEqual(refinement_recipes.degap_worker_budget(self.fasta, threads), (threads // 8, 8))
        # Refinement failure in sequential mode still runs telomere_refinement + packages and returns non-zero.
        (self.root / self.units[0].command_relpath).write_text("exit 7\n")
        run = runner.Runner(self.root, self.units, "run1", color="never")
        with (patch.object(run, "_terminal_validation", return_value=(True, "fixture")) as validate,
              patch.object(run, "_delivery_stagings", return_value=[])):
            self.assertEqual(run.run(), 7)
        self.assertEqual([row["state"] for row in run.status_rows], ["failed", "success", "success", "success"])
        self.assertEqual([call.args[0] for call in validate.call_args_list], list(self.names[1:]))
