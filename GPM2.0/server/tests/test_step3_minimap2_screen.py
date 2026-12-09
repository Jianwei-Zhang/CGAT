"""Tests for batched minimap2 terminal screening in lgz_step3."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from server.tests.test_q0_admission import dna
from server.tests.test_q0_publication import PROJECT, run_prepare
from server.tests import test_source_structural_pipeline as structural
from server.tools import lgz_step3 as st
from server.tools.lgz_core.common import read_fasta, read_tsv, sha256_file, write_fasta


class Step3Minimap2ScreenUnitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.donor_path = self.root / "grt/donors/dtel.fa"
        self.donor_path.parent.mkdir(parents=True, exist_ok=True)
        self.donor_seqs = {
            "rec_a": dna(25_000, 101),
            "rec_b": dna(22_000, 102),
        }
        write_fasta(self.donor_path, list(self.donor_seqs.items()))
        self.donor_set = {
            "donor_set_id": "dtel-test",
            "fasta_relpath": "grt/donors/dtel.fa",
            "fasta_sha256": sha256_file(self.donor_path),
        }
        self.donor_members = [
            {
                "donor_set_id": "dtel-test",
                "member_id": f"m-{name}",
                "dataset_name": "support",
                "contig_name": f"ctg_{name}",
                "source_start": "1",
                "source_end": str(len(seq)),
                "orientation": "+",
                "fasta_record_name": name,
                "sequence_sha256": st.sha256_bytes(seq.encode("ascii")),
            }
            for name, seq in self.donor_seqs.items()
        ]
        self.members_by_record = {row["fasta_record_name"]: row for row in self.donor_members}
        self.donor_lengths = {name: len(seq) for name, seq in self.donor_seqs.items()}
        self.input_records = {
            "Chr1": dna(30_000, 201),
            "Chr2": dna(28_000, 202),
        }
        self.tools = {
            "nucmer": {"resolved": "/bin/nucmer", "sha256": "n" * 64, "version": "nucmer 4.0"},
            "delta-filter": {"resolved": "/bin/delta-filter", "sha256": "d" * 64, "version": "delta-filter 4.0"},
            "show-coords": {"resolved": "/bin/show-coords", "sha256": "s" * 64, "version": "show-coords 4.0"},
        }
        self.minimap = {
            "resolved": "/bin/minimap2",
            "sha256": "m" * 64,
            "version": "2.28-r1209",
            "minimap_filter": "0.005",
        }
        self.calls: list[tuple[list[str], list[str]]] = []

    def _row(self, chromosome: str, terminal: str) -> dict[str, object]:
        return {"chr": chromosome, "terminal": terminal, "object_id": f"obj-{chromosome}-{terminal}"}

    def _fake_screen_runner(self, cmd, cwd, cmd_path, stdout_path, stderr_path, stdout_redirect=None, **_kwargs):
        queries = st.read_fasta(Path(cmd[-1]))
        qnames = [name for name, _seq in queries]
        qlen_map = {name: len(seq) for name, seq in queries}
        self.calls.append((list(cmd), qnames))
        cmd_path.write_text(st.shlex.join(cmd) + "\n", encoding="utf-8", newline="")
        stdout_path.write_text("redirected to result.paf\n", encoding="utf-8", newline="")
        stderr_path.write_text("[M::main] fake minimap2 screen ok\n", encoding="utf-8", newline="")
        lines: list[str] = []
        # Interleave PAF rows across queries; leave Chr1__3prime with zero hits.
        if "Chr1__5prime" in qlen_map:
            ql = qlen_map["Chr1__5prime"]
            # Short hit (<10 kb) should be filtered out in result.coords, retained in result.paf.
            lines.append(f"Chr1__5prime\t{ql}\t0\t5000\t+\trec_b\t22000\t0\t5000\t4990\t5000\t60\n")
            lines.append(f"Chr1__5prime\t{ql}\t0\t16000\t+\trec_a\t25000\t4000\t20000\t15950\t16000\t60\n")
        if "Chr2__5prime" in qlen_map:
            ql = qlen_map["Chr2__5prime"]
            lines.append(f"Chr2__5prime\t{ql}\t1000\t17000\t-\trec_b\t22000\t2000\t18000\t15920\t16000\t60\n")
        if "Chr1__5prime" in qlen_map:
            ql = qlen_map["Chr1__5prime"]
            lines.append(f"Chr1__5prime\t{ql}\t100\t15100\t+\trec_b\t22000\t1000\t16000\t14950\t15000\t60\n")
        assert stdout_redirect is not None
        stdout_redirect.write_text("".join(lines), encoding="utf-8", newline="")
        return None

    def _run_screen(self, missing, *, threads: int = 2):
        return list(
            st.terminal_screen_searches(
                self.root,
                missing,
                self.input_records,
                "q2sha",
                self.donor_set,
                self.donor_members,
                self.members_by_record,
                self.donor_lengths,
                self.tools,
                self.minimap,
                threads,
            )
        )

    def test_batched_minimap2_screen_single_call_order_splitting_zero_hit_and_receipts(self):
        missing = [
            self._row("Chr1", "5prime"),
            self._row("Chr1", "3prime"),
            self._row("Chr2", "5prime"),
        ]
        stdout = io.StringIO()
        with patch.object(st, "run_logged", self._fake_screen_runner), \
                patch.dict(os.environ, {"GPM_RUN_THREADS": "3"}), \
                redirect_stdout(stdout):
            expected_threads = str(st.execution_threads(4))
            results = self._run_screen(missing, threads=4)

        # Exactly ONE batched minimap2 invocation for all 3 terminals.
        self.assertEqual(len(self.calls), 1)
        cmd, qnames = self.calls[0]
        self.assertEqual(qnames, ["Chr1__5prime", "Chr1__3prime", "Chr2__5prime"])
        self.assertEqual(cmd[0], "/bin/minimap2")
        self.assertEqual(cmd[cmd.index("-x") + 1], "asm5")
        self.assertIn("-c", cmd)
        self.assertEqual(cmd[cmd.index("-g") + 1], "2000")
        self.assertEqual(cmd[cmd.index("-r") + 1], "500,2000")
        self.assertEqual(cmd[cmd.index("-U") + 1], "20,100")
        self.assertEqual(cmd[cmd.index("-f") + 1], "0.005")
        self.assertIn("--secondary=yes", cmd)
        self.assertEqual(cmd[cmd.index("-N") + 1], "20")
        self.assertEqual(cmd[cmd.index("-p") + 1], "0.5")
        self.assertEqual(cmd[cmd.index("-t") + 1], expected_threads)
        self.assertEqual(Path(cmd[-2]), self.donor_path)

        # Log line reports cached, to_map, threads, donor_bp.
        self.assertIn(
            f"LGZ Step3 terminal minimap2 screen: cached=0 to_map=3 threads={expected_threads} donor_bp=47000",
            stdout.getvalue(),
        )

        # Yielded in exact original missing order.
        self.assertEqual(
            [(r["chr"], r["terminal"]) for r, _res in results],
            [("Chr1", "5prime"), ("Chr1", "3prime"), ("Chr2", "5prime")],
        )

        # Check Chr1:5prime (2 retained coords rows from 3 PAF rows, preserving PAF line order).
        c1_5_dir, c1_5_hit, c1_5_id = results[0][1]
        self.assertFalse(c1_5_hit)
        paf_lines = (c1_5_dir / "result.paf").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(paf_lines), 3)
        self.assertEqual([line.split("\t")[5] for line in paf_lines], ["rec_b", "rec_a", "rec_b"])
        parsed_c1_5 = st.parse_mummer_coords(
            c1_5_dir / "result.coords",
            "step3",
            str(c1_5_id["query_name"]),
            int(c1_5_id["query_length"]),
            self.members_by_record,
            self.donor_lengths,
        )
        self.assertEqual(len(parsed_c1_5), 2)
        self.assertEqual([row["ref_record"] for row in parsed_c1_5], ["rec_a", "rec_b"])

        # Check Chr1:3prime (zero-hit terminal has empty PAF + empty coords and parses cleanly).
        c1_3_dir, c1_3_hit, c1_3_id = results[1][1]
        self.assertFalse(c1_3_hit)
        self.assertEqual((c1_3_dir / "result.paf").read_text(encoding="utf-8"), "")
        self.assertEqual((c1_3_dir / "result.coords").read_text(encoding="utf-8"), "")
        self.assertEqual(
            st.parse_mummer_coords(
                c1_3_dir / "result.coords",
                "step3",
                str(c1_3_id["query_name"]),
                int(c1_3_id["query_length"]),
                self.members_by_record,
                self.donor_lengths,
            ),
            [],
        )

        # Check Chr2:5prime (reverse strand preserved).
        c2_5_dir, _c2_5_hit, c2_5_id = results[2][1]
        parsed_c2_5 = st.parse_mummer_coords(
            c2_5_dir / "result.coords",
            "step3",
            str(c2_5_id["query_name"]),
            int(c2_5_id["query_length"]),
            self.members_by_record,
            self.donor_lengths,
        )
        self.assertEqual(len(parsed_c2_5), 1)
        self.assertEqual(parsed_c2_5[0]["orientation"], "-")

        # Check all 15 files, skipped receipts, and cache.json on every leaf.
        for _row, (cache_dir, _hit, _ident) in results:
            for name in st.TERMINAL_MM2_SCREEN_OUTPUTS:
                self.assertTrue((cache_dir / name).is_file(), f"missing {name}")
            nucmer_cmd = (cache_dir / "nucmer.command.txt").read_text(encoding="utf-8")
            self.assertTrue(nucmer_cmd.startswith("skipped: screen_aligner=minimap2_v2\nminimap2: "))
            self.assertIn("minimap2_screen_v2: paf_rows=", (cache_dir / "nucmer.stdout.log").read_text(encoding="utf-8"))
            self.assertEqual(
                (cache_dir / "nucmer.stderr.log").read_text(encoding="utf-8"),
                (cache_dir / "minimap2.stderr.log").read_text(encoding="utf-8"),
            )
            self.assertIn("skipped: screen_aligner=minimap2_v2", (cache_dir / "delta_filter.command.txt").read_text(encoding="utf-8"))
            self.assertIn("skipped: screen_aligner=minimap2_v2", (cache_dir / "show_coords.command.txt").read_text(encoding="utf-8"))
            cp = json.loads((cache_dir / "cache.json").read_text(encoding="utf-8"))
            self.assertEqual(cp["screen_aligner"], "minimap2")
            self.assertEqual(cp["fingerprint_payload"]["screen_aligner"], "minimap2")
            self.assertEqual(cp["fingerprint_payload"]["screen_version"], 2)
            self.assertEqual(set(cp["output_hashes"]), set(st.TERMINAL_MM2_SCREEN_OUTPUTS))
            self.assertEqual(cp["mapping_batch"]["queries"], ["Chr1__5prime", "Chr1__3prime", "Chr2__5prime"])

    def test_partial_resume_and_thread_change_hit_cache(self):
        r1 = self._row("Chr1", "5prime")
        r2 = self._row("Chr1", "3prime")
        r3 = self._row("Chr2", "5prime")

        with patch.object(st, "run_logged", self._fake_screen_runner):
            with patch.dict(os.environ, {"GPM_RUN_THREADS": "1"}):
                first = self._run_screen([r1], threads=1)
            old_dir, first_hit, _ = first[0][1]
            self.assertFalse(first_hit)
            old_receipt = (old_dir / "cache.json").read_bytes()

            # Change both threads arg and GPM_RUN_THREADS: cached terminal must STILL hit cache.
            with patch.dict(os.environ, {"GPM_RUN_THREADS": "4"}):
                second = self._run_screen([r1, r2, r3], threads=6)
                second_threads = str(st.execution_threads(6))

            self.assertEqual([hit for _row, (_dir, hit, _id) in second], [True, False, False])
            self.assertEqual(second[0][1][0], old_dir)
            self.assertEqual((old_dir / "cache.json").read_bytes(), old_receipt)
            self.assertEqual(len(self.calls), 2)
            self.assertEqual(self.calls[0][1], ["Chr1__5prime"])
            self.assertEqual(self.calls[1][1], ["Chr1__3prime", "Chr2__5prime"])
            self.assertEqual(self.calls[1][0][self.calls[1][0].index("-t") + 1], second_threads)

            # Third run with all 3 cached invokes minimap2 zero times.
            with patch.dict(os.environ, {"GPM_RUN_THREADS": "2"}):
                third = self._run_screen([r1, r2, r3], threads=2)
            self.assertEqual([hit for _row, (_dir, hit, _id) in third], [True, True, True])
            self.assertEqual(len(self.calls), 2)

    def test_interrupted_batch_moves_scratch_to_failed_and_resumes_unpublished(self):
        missing = [
            self._row("Chr1", "5prime"),
            self._row("Chr1", "3prime"),
            self._row("Chr2", "5prime"),
        ]
        real_parse = st.parse_mummer_coords

        def fail_second(path, stage, query_name, *args):
            if query_name == "Chr1__3prime":
                raise KeyboardInterrupt("simulated interrupt")
            return real_parse(path, stage, query_name, *args)

        with patch.object(st, "run_logged", self._fake_screen_runner):
            with patch.object(st, "parse_mummer_coords", fail_second):
                with self.assertRaises(KeyboardInterrupt):
                    self._run_screen(missing, threads=2)

            # First terminal was published; scratch moved under grt/failed/.
            self.assertEqual(len(list((self.root / "grt/cache/telomere/mummer").rglob("cache.json"))), 1)
            self.assertEqual(len(list((self.root / "grt/failed").glob("step3-mm2-screen-*/result.paf"))), 1)

            # Resume maps only the 2 unpublished terminals.
            resumed = self._run_screen(missing, threads=2)
            self.assertEqual([hit for _row, (_dir, hit, _id) in resumed], [True, False, False])
            self.assertEqual([call[1] for call in self.calls], [
                ["Chr1__5prime", "Chr1__3prime", "Chr2__5prime"],
                ["Chr1__3prime", "Chr2__5prime"],
            ])


class Step3Minimap2ScreenEndToEndTests(unittest.TestCase):
    setUpClass = classmethod(structural.RealSourceStructuralPipelineTests.setUpClass.__func__)

    def _run_tool(self, root: Path, script: str, *, env: dict[str, str] | None = None):
        cmd = [sys.executable, str(PROJECT / "server/tools" / script), "--server-dir", str(root), "--threads", "2"]
        if script != "lgz_evidence_package.py":
            for name, executable in self.tools.items():
                cmd.extend(["--" + name, executable])
            cmd.extend(["--minimap2", shutil.which("minimap2")])
        run_env = os.environ.copy()
        run_env.pop("GPM_LGZ_SCREEN_ALIGNER", None)
        run_env.pop("GPM_LGZ_MM2_SCREEN_MIN_BP", None)
        if env:
            run_env.update(env)
        proc = subprocess.run(cmd, capture_output=True, text=True, env=run_env)
        self.assertEqual(proc.returncode, 0, f"{script}: {proc.stdout}\n{proc.stderr}")
        return proc

    def test_real_minimap2_end_to_end_recovers_telomere_and_passes_verify(self):
        from server.tools.lgz_contract import validate_contract as facade_validate
        from server.tools.lgz_core.contract.validator import validate_contract

        with tempfile.TemporaryDirectory() as directory:
            root, backbone, terminal = structural.terminal_extension_workspace(Path(directory))
            prepared = run_prepare(root)
            self.assertEqual(prepared.returncode, 0, prepared.stderr)

            for script in ("lgz_step1.py", "lgz_step2.py", "lgz_step3.py", "lgz_evidence_package.py"):
                self._run_tool(root, script)

            # Recovered telomere matches expected q3 exactly.
            self.assertEqual(dict(read_fasta(root / "grt/q/q3.fa")), {"chr1": backbone + terminal})

            # Step3 stage checkpoint carries screen_aligner_v2 metadata.
            step3_cp = json.loads((root / "grt/checkpoints/step3.json").read_text(encoding="utf-8"))
            self.assertEqual(
                step3_cp["fingerprint_payload"]["screen_aligner_v2"],
                {"aligner": "minimap2", "min_bp": 0},
            )

            # Published terminal search leaves carry minimap2_v2 skipped receipts.
            by_terminal = list((root / "grt/evidence/step3/mummer/by_terminal").iterdir())
            self.assertEqual(len(by_terminal), 2)
            for leaf in by_terminal:
                self.assertIn("skipped: screen_aligner=minimap2_v2", (leaf / "nucmer.command.txt").read_text(encoding="utf-8"))
                self.assertIn("minimap2_screen_v2: paf_rows=", (leaf / "nucmer.stdout.log").read_text(encoding="utf-8"))
                self.assertIn("skipped: screen_aligner=minimap2_v2", (leaf / "delta_filter.command.txt").read_text(encoding="utf-8"))
                self.assertIn("skipped: screen_aligner=minimap2_v2", (leaf / "show_coords.command.txt").read_text(encoding="utf-8"))

            # Evidence rows record truthful minimap2 provenance.
            evidence = [row for row in read_tsv(root / "metadata/grt_evidence_registry.tsv") if row["stage"] == "step3"]
            searches = [row for row in evidence if row["evidence_type"] == "mummer_terminal_search"]
            anchors = [row for row in evidence if row["evidence_type"] == "mummer_telomere_anchor"]
            self.assertEqual(len(searches), 2)
            self.assertTrue(anchors)
            for row in [*searches, *anchors]:
                self.assertEqual(row["tool"], "minimap2")
                self.assertEqual(row["preset"], "minimap2-asm5-screen-v2")
                params = json.loads(row["parameters_json"])
                self.assertEqual(params["screen_aligner"], "minimap2")
                self.assertEqual(params["screen_version"], 2)
                self.assertEqual(params["minimap2"]["preset"], "asm5")

            # Publication and runtime contract verification pass under both strict modes.
            for strict in ("0", "1"):
                with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": strict}):
                    validate_contract(root, publication=True)
                    facade_validate(root, publication=True, runtime=True)

            # Exact resume hits stage cache without recomputing under unset, auto, and forced minimap2 (even with high min_bp).
            resumed = self._run_tool(root, "lgz_step3.py")
            self.assertIn("LGZ step3 cache hit:", resumed.stdout)
            resumed_auto = self._run_tool(root, "lgz_step3.py", env={"GPM_LGZ_SCREEN_ALIGNER": "auto"})
            self.assertIn("LGZ step3 cache hit:", resumed_auto.stdout)
            resumed_forced = self._run_tool(
                root,
                "lgz_step3.py",
                env={"GPM_LGZ_SCREEN_ALIGNER": "minimap2", "GPM_LGZ_MM2_SCREEN_MIN_BP": "999999999"},
            )
            self.assertIn("LGZ step3 cache hit:", resumed_forced.stdout)

    def test_nucmer_env_fallback_recovers_identically_and_preserves_legacy_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root_mm2, backbone, terminal = structural.terminal_extension_workspace(Path(directory) / "mm2")
            root_nuc, _, _ = structural.terminal_extension_workspace(Path(directory) / "nuc")
            for root, env in ((root_mm2, None), (root_nuc, {"GPM_LGZ_SCREEN_ALIGNER": "nucmer"})):
                prepared = run_prepare(root)
                self.assertEqual(prepared.returncode, 0, prepared.stderr)
                for script in ("lgz_step1.py", "lgz_step2.py", "lgz_step3.py"):
                    self._run_tool(root, script, env=env)

            # Identical q3 output between minimap2 screen and nucmer fallback.
            self.assertEqual(dict(read_fasta(root_mm2 / "grt/q/q3.fa")), {"chr1": backbone + terminal})
            self.assertEqual(
                (root_mm2 / "grt/q/q3.fa").read_bytes(),
                (root_nuc / "grt/q/q3.fa").read_bytes(),
            )

            # nucmer fallback omits screen_aligner_v2 from stage checkpoint and runs real nucmer.
            cp_mm2 = json.loads((root_mm2 / "grt/checkpoints/step3.json").read_text(encoding="utf-8"))
            cp_nuc = json.loads((root_nuc / "grt/checkpoints/step3.json").read_text(encoding="utf-8"))
            self.assertNotIn("screen_aligner_v2", cp_nuc["fingerprint_payload"])
            self.assertNotEqual(cp_mm2["input_fingerprint"], cp_nuc["input_fingerprint"])
            for leaf in (root_nuc / "grt/evidence/step3/mummer/by_terminal").iterdir():
                cmd_text = (leaf / "nucmer.command.txt").read_text(encoding="utf-8")
                self.assertFalse(cmd_text.startswith("skipped:"))
                self.assertIn("--maxmatch", cmd_text)
            evidence_nuc = [
                row
                for row in read_tsv(root_nuc / "metadata/grt_evidence_registry.tsv")
                if row["stage"] == "step3" and row["evidence_type"].startswith("mummer_")
            ]
            self.assertTrue(evidence_nuc)
            for row in evidence_nuc:
                self.assertEqual(row["tool"], "nucmer/delta-filter/show-coords")
                self.assertEqual(json.loads(row["parameters_json"])["nucmer"]["threads"], 1)


if __name__ == "__main__":
    unittest.main()
