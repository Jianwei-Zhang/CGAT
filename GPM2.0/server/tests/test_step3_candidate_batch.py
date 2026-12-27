"""Same-end batching retains individual PAF line numbers and restartable evidence."""
import json
import os
from pathlib import Path
import shutil
import subprocess
from threading import Barrier
import tempfile
import unittest
from unittest.mock import patch

from server.tools import lgz_step3 as st
from server.tests.test_q0_admission import dna


class TerminalBatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.calls = []
        self.tool = dict(resolved="minimap2", sha256="fixture", version="fixture", minimap_filter="0.005")
        self.records = {"C": "A" * 20000, "D": "T" * 20000}

    def candidate(self, name, chrom="C", end="5prime", outcome="candidate"):
        return dict(candidate_id=name, extract_sequence="A" * 10000, chr=chrom, terminal=end, outcome=outcome)

    def test_terminal_searches_overlap_but_publish_in_order(self):
        ends = ["C5", "C3", "D5", "D3"]
        barrier = Barrier(2)
        def search(end):
            barrier.wait(timeout=5)
            return end.lower()
        with patch.object(st, "mummer_partition_workers", return_value=2) as budget:
            self.assertEqual(list(st.terminal_searches(ends, search, {"a": 30, "b": 90}, 2)),
                             list(zip(ends, map(str.lower, ends))))
            budget.assert_called_once_with(2, [123]*4, st.ALIGNMENT_QUERY_WINDOW)

    def test_index_budget_preserves_whole_records_and_adjacent_chunk_peak(self):
        span = st.terminal_index_span
        self.assertEqual(span([], 10), 0)
        self.assertEqual(span([30], 10), 32)  # Never split an oversized donor.
        self.assertEqual(span([4, 4, 7], 10), 20)  # Exact boundary, short tail: 11 + 9.
        self.assertEqual(span([30, 9, 9, 35], 10), 48)  # Last two, not two largest.
        self.assertEqual(span([8, 8, 9, 1], 10), 30)  # First chunk overshoots: 19 + 11.

    def test_solanum_sized_chunks_allow_three_searches_not_one(self):
        # One synthetic record per observed chunk; no genome data needed.
        lengths = [n - 2 for n in (511119543, 624160360, 510238386, 547788841, 332778060)]
        span = st.terminal_index_span(lengths, st.TERMINAL_REFERENCE_BATCH)
        self.assertEqual(span, 1135279903)
        def slots(reference, room):
            return st.mummer_partition_workers(3, [reference]*3, st.ALIGNMENT_QUERY_WINDOW,
                                               available_memory=room << 30)
        with patch.object(os, "sched_getaffinity", return_value={0, 1, 2}, create=True), \
                patch.dict(os.environ, {"GPM_RUN_THREADS": "3"}):
            self.assertEqual(slots(sum(lengths), 149), 1)
            self.assertEqual(slots(span, 149), 3)
            self.assertEqual(slots(span, 0), 1)

    def mapper(self, cmd, cwd, *logs):
        target, sequence = st.read_fasta(Path(cmd[-2]))[0]
        names = [name for name, _seq in st.read_fasta(Path(cmd[-1]))]
        self.calls.append((target, names, cmd))
        # Interleaved equal-score hits: the first local row wins, even in a batch.
        rows = [f"{n}\t10000\t0\t4000\t+\t{target}\t{len(sequence)}\t{i}\t{i+4000}\t4000\t4000\t60\tcg:Z:4000M\n"
                for i in (12, 0) for n in names if n != "empty"]
        (cwd / "result.paf").write_text("".join(rows))
        for log in logs:
            log.touch()

    def align(self, candidates):
        return list(st.terminal_candidate_alignments(self.root, candidates, self.records, "q2", self.tool, 2))

    def test_partial_resume_preserves_local_order_zero_hits_and_execution_budget(self):
        a, b, empty = [self.candidate(n) for n in ("a", "b", "empty")]
        other = self.candidate("other", end="3prime")
        other_chr = self.candidate("other-chr", chrom="D")
        rejected = self.candidate("rejected", outcome="rejected")
        with patch.object(st, "run_logged", self.mapper), patch.dict(os.environ, {"GPM_RUN_THREADS": "1"}):
            old = self.align([a])[0][1]
            receipt = (old / "cache.json").read_bytes()
            with patch.dict(os.environ, {"GPM_RUN_THREADS": "4"}):
                got = self.align([a, b, empty, other, other_chr, rejected])
                self.assertEqual(self.calls[1][2][self.calls[1][2].index("-t") + 1], str(st.execution_threads(2)))
            self.assertEqual([c[:2] for c in self.calls], [("C__5prime__q2", ["a"]), ("C__5prime__q2", ["b", "empty"]),
                            ("C__3prime__q2", ["other"]), ("D__5prime__q2", ["other-chr"])])
            self.assertEqual((old / "cache.json").read_bytes(), receipt)
            self.assertEqual(got[1][3][0]["target_start"], 13)
            self.assertEqual([r["line_number"] for r in got[1][3]], [1, 2])
            self.assertEqual(got[2][3], [])
            self.assertEqual(rejected["minimap_evidence_id"], "")
            for cmd in [c[2] for c in self.calls]:
                self.assertIn("--secondary=no", cmd)
                self.assertIn("-c", cmd)
                self.assertNotIn("-P", cmd)
                self.assertEqual(cmd[cmd.index("-f")+1], "0.005")
            self.assertEqual(json.loads((got[1][1]/"cache.json").read_bytes())["mapping_batch"]["queries"], ["b", "empty"])
            self.assertTrue(all(row[2] for row in self.align([a, b, empty, other, other_chr])))
            self.assertEqual(len(self.calls), 4)

    def test_retry_only_picks_up_unpublished_leaf(self):
        cand = [self.candidate(n) for n in ("a", "b", "c")]
        parse = st.parse_candidate_paf
        def stop(path, c, *args):
            if c["candidate_id"] == "b":
                raise KeyboardInterrupt()
            return parse(path, c, *args)
        with patch.object(st, "run_logged", self.mapper):
            with patch.object(st, "parse_candidate_paf", stop), self.assertRaises(KeyboardInterrupt):
                self.align(cand)
            self.assertEqual(len(list((self.root/"grt/cache").rglob("cache.json"))), 1)
            self.assertEqual(len(list((self.root/"grt/failed").glob("*/result.paf"))), 1)
            self.assertEqual([r[2] for r in self.align(cand)], [True, False, False])
            self.assertEqual([c[1] for c in self.calls], [["a", "b", "c"], ["b", "c"]])

    @unittest.skipUnless(shutil.which("minimap2"), "real minimap2 not installed")
    def test_real_mapper_matches_individual_candidate_evidence(self):
        target = dna(26000, 981)
        self.records["C"] = target
        self.tool["resolved"] = shutil.which("minimap2")
        candidates = [self.candidate(n, end="3prime") for n in ("a", "b", "c")]
        for i, c in enumerate(candidates):
            c["extract_sequence"] = target[-15000+i*100:] + dna(600, 986+i)
        with patch.object(st, "run_logged", wraps=st.run_logged) as runs:
            results = self.align(candidates)
        self.assertEqual(runs.call_count, 1)
        for candidate, leaf, hit, rows, _key in results:
            self.assertFalse(hit)
            self.assertTrue(rows)
            raw = subprocess.check_output([self.tool["resolved"], "-x", "asm5", "-f", "0.005", "-c", "--secondary=no",
                                           "-t", "2", str(leaf/"target.fa"), str(leaf/"query.fa")], stderr=subprocess.DEVNULL)
            self.assertEqual(raw, (leaf/"result.paf").read_bytes(), candidate["candidate_id"])

    def test_minus_extraction_reverses_only_the_selected_bases(self):
        sequence = dna(42000, 50)
        member = dict(member_id="m", dataset_name="s", contig_name="ctg", source_start=1,
                      source_end=len(sequence), orientation="+")
        hit = dict(ref_record="r", ref_aligned=20000, query_aligned=20000, ref_min=4001,
                   ref_max=24000, query_min=1, query_max=20000, identity=1.0, orientation="-", line_number=7)
        reverse = st.reverse_complement
        for end in ("5prime", "3prime"):
            with patch.object(st, "MAX_EXTRACT_LENGTH", 18000), patch.object(st, "reverse_complement", wraps=reverse) as rc:
                c, = st.extract_terminal_candidates("C", end, "end", [hit], {"r": member}, {"r": sequence}, [])
            start, stop = c["extract_record_start"], c["extract_record_end"]
            self.assertEqual(c["extract_sequence"], reverse(sequence)[start-1:stop])
            self.assertEqual((c["extract_source_start"], c["extract_source_end"]), (len(sequence)-stop+1, len(sequence)-start+1))
            expected = (1, 38000) if end == "5prime" else (18001, 42000)
            self.assertEqual((start, stop), expected)
            self.assertEqual([len(call.args[0]) for call in rc.call_args_list], [stop - start + 1])
