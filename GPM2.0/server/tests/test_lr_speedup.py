"""Comprehensive tests for LR_Gapcloser gap-windowing and ReadSubtraction reuse.

Covers:
- plan_lr_windows / lr_window_flank_bp / project_lr_window_traces (merged nearby gaps,
  skipped gapless chromosomes, flank=0 opt-out, non-shrinking fallback, unsafe chromosome
  names, invalid env rejection, and ReadLookup with/without sidecar .fai).
- End-to-end multi-iteration (iteration-1 + iteration-2) stage_refinement(..., "lrgapcloser"):
  - byte-identical assembly.fa and equivalent closed-gap edits between windowed and
    unwindowed (CGAT_LR_WINDOW_FLANK_BP=0) runs, including both '+' and '-' read strands;
  - skipped gapless chromosomes untouched through _windowed_native_summary + publication;
  - zero-closure LR run (empty info_filter2 across all iterations) in windowed mode;
  - partial residual-N fill withheld (incomplete_gap_kept_original) in windowed mode;
  - unanchored close1/close2 partial closure rejected by filter_unanchored_lr_edits while
    anchored two-flank closures are admitted;
  - native checkpoint reuse across retries with different thread counts and tampered
    window output detection;
  - default 500 kb windowing activation on >1 Mb genomes vs small-genome fallback.
- refinement_native_checkpoint.binding zero-regression on non-windowed tools + lr_windows
  binding, and refinement_lr_units launch / restore / commit / replay / capture_units with
  windowed request["chromosomes"].
- Shared ReadSubtraction reuse for lrgapcloser: 0 duplicate minimap2 calls, -l receives
  subtracted FASTA, LR<ordinal> resolves against effective subtracted FASTA via ReadLookup,
  recipe["read_subtraction"] sealing, CGAT_DEGAP_READ_SUBTRACTION=off opt-out, and combined
  ReadSubtraction + gap-windowing end-to-end.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SERVER = Path(__file__).resolve().parents[1]
TOOLS = SERVER / "tools"
TESTS = SERVER / "tests"
for p in (str(TESTS), str(TOOLS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import refinement_batch as batch
import refinement_cache as ref_cache
import refinement_lr_units as lr_units
import refinement_native as native
import refinement_native_checkpoint as checkpoint
import refinement_native_formats as formats
import refinement_native_units as native_units
import refinement_read_subtraction as read_sub_mod
import refinement_recipes as recipes
from post_lgz_degap import IndexedFasta, digest, stat_key
from refinement_path import COMPLEMENT, Gap, PathError
from refinement_reports import build_tool_report
from refinement_tools import fingerprint, load_lock
from workspace_layout import initialize_workspace


def _write_fasta(path: Path, records: list[tuple[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as out:
        for name, seq in records:
            out.write(f">{name}\n{seq}\n")


def _read_fasta(path: Path) -> dict[str, str]:
    records, name, chunks = {}, None, []
    for raw in path.read_text(encoding="utf-8").splitlines():
        if raw.startswith(">"):
            if name is not None:
                records[name] = "".join(chunks)
            name = raw[1:].split()[0]
            chunks = []
        elif raw.strip():
            chunks.append(raw.strip())
    if name is not None:
        records[name] = "".join(chunks)
    return records


def _revcomp(seq: str) -> str:
    return seq.encode("ascii").translate(COMPLEMENT)[::-1].decode("ascii")


def _build_multi_chr_workspace(root: Path, chrom_seqs: dict[str, str], reads_records: list[tuple[str, str]]):
    layout = initialize_workspace(root)
    source = layout.path("data/datasets/original.fa")
    _write_fasta(source, [(f"src_{idx}", seq) for idx, seq in enumerate(chrom_seqs.values(), 1)])
    genome = layout.path("grt/q/q3.fa")
    _write_fasta(genome, list(chrom_seqs.items()))
    chromosomes = []
    locator_lines = ["dataset_name\tseq_name\tfasta_relpath\n"]
    for idx, (name, seq) in enumerate(chrom_seqs.items(), 1):
        src_name = f"src_{idx}"
        chromosomes.append({
            "chr": name,
            "q4_length": len(seq),
            "q4_sha256": hashlib.sha256(seq.upper().encode()).hexdigest(),
            "segments": [{
                "segment_id": f"seg_{idx}",
                "kind": "source",
                "length": len(seq),
                "orientation": "+",
                "source": {
                    "dataset": "old",
                    "contig": src_name,
                    "start": 1,
                    "end": len(seq),
                    "orientation": "+",
                },
            }],
        })
        locator_lines.append(f"old\t{src_name}\tdata/datasets/original.fa\n")
    payload = {
        "workflow": "gpm_grt_precomputed_v2",
        "schema_version": "1",
        "q4_relpath": "grt/q/q3.fa",
        "chromosomes": chromosomes,
    }
    metadata = layout.path("metadata/grt_final_path.json")
    metadata.parent.mkdir(parents=True, exist_ok=True)
    metadata.write_text(json.dumps(payload), encoding="utf-8")
    layout.path("metadata/source_seq_locator.tsv").write_text("".join(locator_lines), encoding="utf-8")
    reads = root / "hifi.fa"
    _write_fasta(reads, reads_records)
    return {"hifi": [str(reads)], "ont": []}, genome, metadata


def _write_fake_readsub_minimap2(bin_dir: Path, counter_file: Path) -> Path:
    """Fast deterministic minimap2 stub for ReadSubtraction tests."""
    script = bin_dir / "minimap2"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if '--version' in args:\n"
        "    print('2.31-r1302')\n"
        "    sys.exit(0)\n"
        f"counter = pathlib.Path({str(counter_file)!r})\n"
        "prev = int(counter.read_text().strip()) if counter.exists() else 0\n"
        "counter.write_text(str(prev + 1) + '\\n')\n"
        "ref_path = pathlib.Path(args[-2])\n"
        "reads_path = pathlib.Path(args[-1])\n"
        "def parse_fa(p):\n"
        "    recs, name, seq = [], None, []\n"
        "    for line in p.read_text().splitlines():\n"
        "        if line.startswith('>'):\n"
        "            if name is not None: recs.append((name, ''.join(seq)))\n"
        "            name = line[1:].split()[0]; seq = []\n"
        "        elif line.strip():\n"
        "            seq.append(line.strip())\n"
        "    if name is not None: recs.append((name, ''.join(seq)))\n"
        "    return recs\n"
        "refs = parse_fa(ref_path)\n"
        "reads = parse_fa(reads_path)\n"
        "total_bp = sum(len(s) for _, s in refs)\n"
        "print('[M::mm_idx_gen::0.001*1.00] collected minimizers', file=sys.stderr)\n"
        "print('[M::mm_idx_gen::0.001*1.00] sorted minimizers', file=sys.stderr)\n"
        "print(f'[M::main::0.001*1.00] loaded/built the index for {len(refs)} target sequence(s)', file=sys.stderr)\n"
        "print('[M::mm_mapopt_update::0.001*1.00] mid_occ = 50', file=sys.stderr)\n"
        "print(f'[M::mm_idx_stat] kmer size: 15; skip: 10; is_hpc: 0; #seq: {len(refs)}', file=sys.stderr)\n"
        "print(f'[M::mm_idx_stat::0.001*1.00] distinct minimizers: 100; total length: {total_bp}', file=sys.stderr)\n"
        "rname, rseq = refs[0]\n"
        "rlen = len(rseq)\n"
        "for qname, qseq in reads:\n"
        "    pos = rseq.find(qseq)\n"
        "    if pos >= 0:\n"
        "        ql = len(qseq)\n"
        "        print(f'{qname}\\t{ql}\\t0\\t{ql}\\t+\\t{rname}\\t{rlen}\\t{pos}\\t{pos+ql}\\t{ql}\\t{ql}\\t60\\ttp:A:P\\ts1:i:5000\\ts2:i:100\\tdv:f:0.001')\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _simulate_lr_iterations(
    input_fasta: Path,
    reads_fasta: Path,
    output_dir: Path,
    rounds_spec: list[list[dict]],
) -> None:
    """Emit protocol-exact LR_Gapcloser iteration-N/gapclosed.fasta + tmp/info_filter2.

    Each entry in ``rounds_spec[round_idx]`` is a dict:
      - ``contig``: sequence name in ``input_fasta``
      - ``gap_index``: 0-based index of the current N-run gap on ``contig`` (in that round's input)
      - ``read_ordinal``: 1-based read ordinal in ``reads_fasta`` (``LR<ordinal>``)
      - ``read_start``, ``read_end``: 1-based inclusive slice on that read
      - ``strand``: ``"+"`` or ``"-"``
      - ``left_ext`` (default 5): bp before gap_start included in replacement (0 for close2)
      - ``right_ext`` (default 5): bp after gap_end included in replacement (0 for close1)
      - ``gap_trim_right`` (default 0): leave trailing Ns unreplaced (for partial N fill)
    """
    current = {k: v.upper() for k, v in _read_fasta(input_fasta).items()}
    read_seqs = [v.upper() for _, v in _read_fasta(reads_fasta).items()]

    for round_idx, specs in enumerate(rounds_spec, 1):
        round_dir = output_dir / f"iteration-{round_idx}"
        tmp_dir = round_dir / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        info_lines = []
        edits_by_contig: dict[str, list[tuple[int, int, str]]] = {}

        for spec in specs:
            contig = spec["contig"]
            seq = current[contig]
            gaps = [(m.start(), m.end()) for m in re.finditer(r"N+", seq)]
            gs, ge = gaps[spec["gap_index"]]
            left_ext = spec.get("left_ext", 5)
            right_ext = spec.get("right_ext", 5)
            trim_r = spec.get("gap_trim_right", 0)
            rep_start = gs - left_ext
            rep_end = ge - trim_r + right_ext
            ordinal = spec["read_ordinal"]
            r_a, r_b = spec["read_start"], spec["read_end"]
            strand = spec.get("strand", "+")
            raw_piece = read_seqs[ordinal - 1][r_a - 1 : r_b]
            piece = _revcomp(raw_piece) if strand == "-" else raw_piece
            # LR_Gapcloser coordinates are 1-based inclusive.
            info_lines.append(
                f"{contig}(:{gs + 1}-{ge}\tLR{ordinal}(:{r_a}-{r_b}(:{strand}\t{contig}(:{rep_start + 1}-{rep_end}\n"
            )
            edits_by_contig.setdefault(contig, []).append((rep_start, rep_end, piece))

        next_seqs = {}
        for contig, seq in current.items():
            changes = sorted(edits_by_contig.get(contig, []), key=lambda x: x[0])
            out_chunks = []
            cursor = 0
            for a, b, rep in changes:
                out_chunks.append(seq[cursor:a])
                out_chunks.append(rep)
                cursor = b
            out_chunks.append(seq[cursor:])
            next_seqs[contig] = "".join(out_chunks)

        (tmp_dir / "info_filter2").write_text("".join(info_lines), encoding="utf-8")
        _write_fasta(round_dir / "gapclosed.fasta", list(next_seqs.items()))
        current = next_seqs


class LrWindowPlanningAndReadLookupTests(unittest.TestCase):
    def test_plan_lr_windows_env_merging_skipping_and_fallback(self):
        class FakeBaseline:
            def __init__(self, lengths):
                self.records = {k: (v,) for k, v in lengths.items()}

        # Env validation: default, explicit positive, 0 disables, negative/non-int raises TraceError.
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CGAT_LR_WINDOW_FLANK_BP", None)
            self.assertEqual(formats.lr_window_flank_bp(), 500_000)
        with mock.patch.dict(os.environ, {"CGAT_LR_WINDOW_FLANK_BP": "1234"}):
            self.assertEqual(formats.lr_window_flank_bp(), 1234)
        with mock.patch.dict(os.environ, {"CGAT_LR_WINDOW_FLANK_BP": "0"}):
            self.assertEqual(formats.lr_window_flank_bp(), 0)
        for bad in ("-1", "abc", "1.5"):
            with mock.patch.dict(os.environ, {"CGAT_LR_WINDOW_FLANK_BP": bad}):
                with self.assertRaises(formats.TraceError):
                    formats.lr_window_flank_bp()

        baseline = FakeBaseline({"chr_nogap": 3000, "chr-1(:unsafe": 5000})
        gaps = [
            Gap("g1", "chr-1(:unsafe", 600, 700),
            Gap("g2", "chr-1(:unsafe", 900, 1000),  # 200 bp away <= 2*200 -> merged with g1!
            Gap("g3", "chr-1(:unsafe", 3500, 3600),  # distant -> separate window!
        ]
        # flank=0 disables windowing.
        self.assertIsNone(formats.plan_lr_windows(baseline, gaps, flank_bp=0))
        with mock.patch.dict(os.environ, {"CGAT_LR_WINDOW_FLANK_BP": "0"}):
            self.assertIsNone(formats.plan_lr_windows(baseline, gaps))
        # Empty gaps -> None.
        self.assertIsNone(formats.plan_lr_windows(baseline, [], flank_bp=200))
        # Non-shrinking (every base covered on single chr) -> None.
        tiny = FakeBaseline({"chr1": 1000})
        self.assertIsNone(formats.plan_lr_windows(tiny, [Gap("g", "chr1", 450, 550)], flank_bp=500_000))

        # Merging & skipping & LR schema/naming.
        plan = formats.plan_lr_windows(baseline, gaps, flank_bp=200)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["schema"], "cgat.lr-gap-windows")
        self.assertEqual(plan["schema_version"], 1)
        self.assertEqual(plan["flank_bp"], 200)
        self.assertEqual(plan["skipped_chromosomes"], ["chr_nogap"])
        self.assertEqual(plan["total_baseline_bp"], 8000)
        self.assertEqual(len(plan["windows"]), 2)
        w1, w2 = plan["windows"]
        self.assertEqual(w1, {
            "native_name": "cgat_lr_w000001",
            "chromosome": "chr-1(:unsafe",
            "start": 400,
            "end": 1200,
            "length": 800,
        })
        self.assertEqual(w2, {
            "native_name": "cgat_lr_w000002",
            "chromosome": "chr-1(:unsafe",
            "start": 3300,
            "end": 3800,
            "length": 500,
        })
        self.assertEqual(plan["total_window_bp"], 1300)
        for w in plan["windows"]:
            self.assertRegex(w["native_name"], r"^[A-Za-z0-9_.]+$")

        # TGS planner stays 100% unchanged.
        tgs_plan = formats.plan_tgs_windows(baseline, gaps, flank_bp=200)
        self.assertEqual(tgs_plan["schema"], "cgat.tgs-gap-windows")
        self.assertEqual(tgs_plan["windows"][0]["native_name"], "cgat_tgs_w000001")

    def test_read_lookup_ordinal_with_and_without_fai(self):
        with tempfile.TemporaryDirectory() as tmp:
            fa = Path(tmp) / "sub_reads.fa"
            # Multi-line wrapped FASTA + single-line record (no .fai).
            fa.write_text(">r_one\nACGTACGT\nTGCATGCA\nGG\n>r_two\nCCCAAAGGGTTT\n", encoding="utf-8")
            req1 = {"path": fa, "ordinal": 1}
            req2 = {"path": fa, "ordinal": 2}
            lookup_no_fai = formats.ReadLookup([req1, req2])
            seq1, origin1 = lookup_no_fai.fetch(req1, 5, 18, "+")
            self.assertEqual(seq1, b"ACGTTGCATGCAGG")
            self.assertEqual(origin1["converted_id"], "r_one")
            self.assertEqual(origin1["native_read_ordinal"], 1)
            seq2, origin2 = lookup_no_fai.fetch(req2, 4, 9, "-")
            self.assertEqual(seq2, b"CCCTTT")  # revcomp("AAAGGG")
            self.assertEqual(origin2["converted_id"], "r_two")

            # Now write valid .fai and verify identical result via .fai fast path.
            fai = Path(str(fa) + ".fai")
            # r_one starts at offset 7 (">r_one\n"), bases=8, width=9; r_two starts at offset 7+9+9+3+7=35
            r1_off = len(b">r_one\n")
            r2_off = len(b">r_one\nACGTACGT\nTGCATGCA\nGG\n>r_two\n")
            fai.write_text(f"r_one\t18\t{r1_off}\t8\t9\nr_two\t12\t{r2_off}\t12\t13\n", encoding="utf-8")
            lookup_with_fai = formats.ReadLookup([req1, req2])
            self.assertEqual(lookup_with_fai.fetch(req1, 5, 18, "+")[0], seq1)
            self.assertEqual(lookup_with_fai.fetch(req2, 4, 9, "-")[0], seq2)


@unittest.skipUnless(shutil.which("samtools"), "real samtools indexing required")
class LrWindowingEndToEndTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "workspace"
        self.runtime = {"lock_sha256": fingerprint(load_lock())}

        rng = random.Random(202612)
        dna = lambda n: "".join(rng.choices("ACGT", k=n))
        # Multi-chromosome synthetic genome (flank=200 bp):
        # - chr_nogap: 2000 bp, 0 gaps -> skipped completely!
        # - chr_multi: 4000 bp, 3 gaps:
        #     gap 0 at [500, 600) and gap 1 at [850, 950) -> merged into cgat_lr_w000001 [300, 1150)
        #     gap 2 at [2800, 2900) -> separate cgat_lr_w000002 [2600, 3100)
        # - chr_partial: 2000 bp, 1 gap at [900, 1000) -> cgat_lr_w000003 [700, 1200)
        self.chr_nogap = dna(2000)
        self.chr_multi = dna(500) + ("N" * 100) + dna(250) + ("N" * 100) + dna(1850) + ("N" * 100) + dna(1100)
        self.chr_partial = dna(900) + ("N" * 100) + dna(1000)
        self.chrom_seqs = {
            "chr_nogap": self.chr_nogap,
            "chr_multi": self.chr_multi,
            "chr_partial": self.chr_partial,
        }

        # Construct reads whose anchored 5-bp flanks match exact flanking bases on chr_multi / chr_partial:
        # Read 1 (+): bridges chr_multi gap 0 [500, 600) with filler "GATTACAGATTACA"
        self.fill_g0 = "GATTACAGATTACA"
        self.r1_seq = "TTTTT" + self.chr_multi[495:500] + self.fill_g0 + self.chr_multi[600:605] + "AAAAA"
        # Read 2 (-): reverse complement of bridge across chr_multi gap 2 [2800, 2900) with filler "CGTACGTACGTACGTA"
        self.fill_g2 = "CGTACGTACGTACGTA"
        r2_fwd = self.chr_multi[2795:2800] + self.fill_g2 + self.chr_multi[2900:2905]
        self.r2_seq = "CCCCC" + _revcomp(r2_fwd) + "GGGGG"
        # Read 3 (+): partial fill on chr_partial gap 0 [900, 1000) leaving 20 trailing Ns (withheld!)
        self.r3_seq = self.chr_partial[895:900] + "ACGTACGTAC" + ("N" * 20) + self.chr_partial[1000:1005]
        # Read 4 (+): bridges chr_multi gap 1 [850, 950) with filler "TGCATGCATGCA" (used in close1/close2 test)
        self.fill_g1 = "TGCATGCATGCA"
        self.r4_seq = self.chr_multi[845:850] + self.fill_g1 + self.chr_multi[950:955]

        self.reads_records = [
            ("read1", self.r1_seq),
            ("read2", self.r2_seq),
            ("read3", self.r3_seq),
            ("read4", self.r4_seq),
        ]
        self.groups, self.genome, _ = _build_multi_chr_workspace(
            self.root, self.chrom_seqs, self.reads_records,
        )

    def _run_lr(self, root, groups, fake_run, *, extra_env=None, threads=2, run_id=None):
        env = {"CGAT_DEGAP_READ_SUBTRACTION": "off", **(extra_env or {})}
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch("refinement_native_checkpoint._run_native", side_effect=fake_run),
            mock.patch("refinement_native_checkpoint.launch", side_effect=lambda r, inv, *a: (inv.command, None)),
            mock.patch.object(native, "validate_runtime", return_value=self.runtime),
            mock.patch.object(native, "materialize_native_driver", return_value=None),
        ):
            return native.stage_refinement(root, "lrgapcloser", groups, threads, run_id=run_id)

    def test_multi_iteration_windowed_vs_unwindowed_byte_identical_and_checkpoint_reuse(self):
        # Multi-iteration LR (iteration-1 + iteration-2 + iteration-3 because gap 1 remains open):
        #   iter 1: close gap 0 on window 1 (+ strand read 1) & partial-fill gap 0 on window 3 (read 3)
        #   iter 2: close gap 0 on window 2 (- strand read 2)
        #   iter 3: no further changes (empty info_filter2)
        calls = []

        def fake_windowed(command, **kwargs):
            calls.append(list(command))
            inp = Path(command[command.index("-i") + 1])
            reads = Path(command[command.index("-l") + 1])
            out = Path(command[max(i for i, v in enumerate(command) if v == "-o") + 1])
            r1_len = 5 + len(self.fill_g0) + 5
            r2_len = 5 + len(self.fill_g2) + 5
            rounds = [
                [
                    {"contig": "cgat_lr_w000001", "gap_index": 0, "read_ordinal": 1,
                     "read_start": 6, "read_end": 5 + r1_len, "strand": "+"},
                    {"contig": "cgat_lr_w000003", "gap_index": 0, "read_ordinal": 3,
                     "read_start": 1, "read_end": len(self.r3_seq), "strand": "+"},
                ],
                [
                    {"contig": "cgat_lr_w000002", "gap_index": 0, "read_ordinal": 2,
                     "read_start": 6, "read_end": 5 + r2_len, "strand": "-"},
                ],
                [],
            ]
            _simulate_lr_iterations(inp, reads, out, rounds)
            return 0, None

        # 1. First attempt crashes in prepare_publication -> native checkpoint must be saved & reused!
        with mock.patch.object(native, "prepare_publication", side_effect=RuntimeError("simulated crash")):
            with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                self._run_lr(
                    self.root, self.groups, fake_windowed,
                    extra_env={"CGAT_LR_WINDOW_FLANK_BP": "200"}, threads=2, run_id="1" * 32,
                )
        self.assertEqual(len(calls), 1)
        sent = _read_fasta(Path(calls[0][calls[0].index("-i") + 1]))
        self.assertEqual(list(sent), ["cgat_lr_w000001", "cgat_lr_w000002", "cgat_lr_w000003"])
        self.assertEqual(sent["cgat_lr_w000001"], self.chr_multi[300:1150])
        self.assertEqual(sent["cgat_lr_w000002"], self.chr_multi[2600:3100])
        self.assertEqual(sent["cgat_lr_w000003"], self.chr_partial[700:1200])

        # 2. Retry with different thread count -> reuses windowed native checkpoint (0 new runs)!
        win_res = self._run_lr(
            self.root, self.groups, fake_windowed,
            extra_env={"CGAT_LR_WINDOW_FLANK_BP": "200"}, threads=8, run_id="2" * 32,
        )
        self.assertEqual(len(calls), 1, "windowed LR native checkpoint was not reused")
        execution = win_res["provenance"]["execution"]
        self.assertTrue(execution["native_reused"])
        self.assertTrue(execution["require_native_equality"])
        lr_win_meta = execution["recipe"]["lr_windows"]
        self.assertEqual(lr_win_meta["schema"], "cgat.lr-gap-windows")
        self.assertEqual(lr_win_meta["skipped_chromosomes"], ["chr_nogap"])
        self.assertEqual(lr_win_meta["flank_bp"], 200)
        self.assertEqual(lr_win_meta["total_window_bp"], 850 + 500 + 500)
        self.assertEqual(lr_win_meta["total_baseline_bp"], 8000)

        # Verify expected sequences across all 3 chromosomes (including untouched chr_nogap & withheld chr_partial).
        win_fa = Path(win_res["staging"]) / "assembly.fa"
        win_seqs = _read_fasta(win_fa)
        expected_multi = (
            self.chr_multi[:500]
            + self.fill_g0
            + self.chr_multi[600:2800]  # includes unclosed gap 1 intact!
            + self.fill_g2
            + self.chr_multi[2900:]
        )
        self.assertEqual(win_seqs["chr_nogap"], self.chr_nogap)
        self.assertEqual(win_seqs["chr_multi"], expected_multi)
        self.assertEqual(win_seqs["chr_partial"], self.chr_partial)
        self.assertEqual(win_res["provenance"]["counts"], {"closed": 2, "partial": 0, "unfilled": 2, "rejected": 0})
        self.assertEqual(win_res["provenance"]["accepted_edit_count"], 2)

        # Check LR-specific window evidence keys in final_path.json edits.
        win_fp = json.loads((Path(win_res["staging"]) / "final_path.json").read_text())
        for edit in win_fp["edits"]:
            self.assertIn("lr_window", edit["evidence"])
            self.assertIn("lr_window_native_interval", edit["evidence"])
            self.assertNotIn("tgs_window", edit["evidence"])
        trace_contigs = {row["contig"] for row in win_res["provenance"]["trace_sources"]}
        self.assertIn("cgat_lr_w000001", trace_contigs)
        self.assertIn("cgat_lr_w000002", trace_contigs)

        # Portable report passes and confirms native_equals_accepted on non-withheld chromosomes.
        report = build_tool_report(self.root, win_res)
        summary = json.loads((Path(report["directory"]) / "summary.json").read_text())
        by_chr = {row["chromosome"]: row for row in summary["chromosomes"]}
        self.assertTrue(by_chr["chr_nogap"]["native_equals_accepted"])
        self.assertTrue(by_chr["chr_multi"]["native_equals_accepted"])
        self.assertFalse(by_chr["chr_partial"]["native_equals_accepted"])

        # 3. Unwindowed LR (CGAT_LR_WINDOW_FLANK_BP=0) -> byte-identical assembly.fa and equivalent edits!
        def fake_unwindowed(command, **kwargs):
            calls.append(list(command))
            inp = Path(command[command.index("-i") + 1])
            reads = Path(command[command.index("-l") + 1])
            out = Path(command[max(i for i, v in enumerate(command) if v == "-o") + 1])
            r1_len = 5 + len(self.fill_g0) + 5
            r2_len = 5 + len(self.fill_g2) + 5
            rounds = [
                [
                    {"contig": "chr_multi", "gap_index": 0, "read_ordinal": 1,
                     "read_start": 6, "read_end": 5 + r1_len, "strand": "+"},
                    {"contig": "chr_partial", "gap_index": 0, "read_ordinal": 3,
                     "read_start": 1, "read_end": len(self.r3_seq), "strand": "+"},
                ],
                [
                    # After gap 0 closes in round 1, gap 2 is now gap_index=1 on chr_multi.
                    {"contig": "chr_multi", "gap_index": 1, "read_ordinal": 2,
                     "read_start": 6, "read_end": 5 + r2_len, "strand": "-"},
                ],
                [],
            ]
            _simulate_lr_iterations(inp, reads, out, rounds)
            return 0, None

        unwin_res = self._run_lr(
            self.root, self.groups, fake_unwindowed,
            extra_env={"CGAT_LR_WINDOW_FLANK_BP": "0"}, threads=2, run_id="3" * 32,
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(Path(calls[1][calls[1].index("-i") + 1]).resolve(), self.genome.resolve())
        self.assertNotIn("lr_windows", unwin_res["provenance"]["execution"]["recipe"])
        unwin_fa = Path(unwin_res["staging"]) / "assembly.fa"
        self.assertEqual(win_fa.read_bytes(), unwin_fa.read_bytes())
        self.assertEqual(win_res["provenance"]["counts"], unwin_res["provenance"]["counts"])
        unwin_fp = json.loads((Path(unwin_res["staging"]) / "final_path.json").read_text())
        self.assertEqual(
            [(e["chromosome"], e["start"], e["end"], e["gap_ids"]) for e in win_fp["edits"]],
            [(e["chromosome"], e["start"], e["end"], e["gap_ids"]) for e in unwin_fp["edits"]],
        )

    def test_zero_closure_lr_run_passes_cleanly_in_windowed_mode(self):
        def fake_zero(command, **kwargs):
            inp = Path(command[command.index("-i") + 1])
            reads = Path(command[command.index("-l") + 1])
            out = Path(command[max(i for i, v in enumerate(command) if v == "-o") + 1])
            _simulate_lr_iterations(inp, reads, out, [[], [], []])
            return 0, None

        res = self._run_lr(
            self.root, self.groups, fake_zero,
            extra_env={"CGAT_LR_WINDOW_FLANK_BP": "200"}, run_id="4" * 32,
        )
        prov = res["provenance"]
        self.assertEqual(prov["status"], "completed_zero_accepted")
        self.assertEqual(prov["accepted_edit_count"], 0)
        self.assertEqual(prov["counts"], {"closed": 0, "partial": 0, "unfilled": 4, "rejected": 0})
        self.assertTrue(prov["execution"]["require_native_equality"])
        self.assertIn("lr_windows", prov["execution"]["recipe"])
        assembled = _read_fasta(Path(res["staging"]) / "assembly.fa")
        self.assertEqual(assembled, self.chrom_seqs)

    def test_unanchored_close1_and_close2_rejected_while_anchored_kept_in_windowed_mode(self):
        # On cgat_lr_w000001:
        #   gap 0 -> anchored 2-flank fill (left_ext=5, right_ext=5) -> ADMITTED!
        #   gap 1 -> close1 left-only unanchored fill (left_ext=5, right_ext=0) -> REJECTED!
        # On cgat_lr_w000002:
        #   gap 0 -> close2 right-only unanchored fill (left_ext=0, right_ext=5) -> REJECTED!
        def fake_mixed_anchor(command, **kwargs):
            inp = Path(command[command.index("-i") + 1])
            reads = Path(command[command.index("-l") + 1])
            out = Path(command[max(i for i, v in enumerate(command) if v == "-o") + 1])
            r1_len = 5 + len(self.fill_g0) + 5
            r2_len = 5 + len(self.fill_g2) + 5
            rounds = [
                [
                    {"contig": "cgat_lr_w000001", "gap_index": 0, "read_ordinal": 1,
                     "read_start": 6, "read_end": 5 + r1_len, "strand": "+", "left_ext": 5, "right_ext": 5},
                    {"contig": "cgat_lr_w000001", "gap_index": 1, "read_ordinal": 4,
                     "read_start": 1, "read_end": 5 + len(self.fill_g1), "strand": "+", "left_ext": 5, "right_ext": 0},
                    {"contig": "cgat_lr_w000002", "gap_index": 0, "read_ordinal": 2,
                     "read_start": 6, "read_end": 5 + r2_len - 5, "strand": "-", "left_ext": 0, "right_ext": 5},
                ],
                [],
                [],
            ]
            _simulate_lr_iterations(inp, reads, out, rounds)
            return 0, None

        res = self._run_lr(
            self.root, self.groups, fake_mixed_anchor,
            extra_env={"CGAT_LR_WINDOW_FLANK_BP": "200"}, run_id="5" * 32,
        )
        prov = res["provenance"]
        self.assertEqual(prov["accepted_edit_count"], 1)
        self.assertEqual(prov["counts"], {"closed": 1, "partial": 0, "unfilled": 1, "rejected": 2})
        self.assertEqual(
            [row["reason"] for row in prov["rejected_candidates"]],
            ["unanchored_partial_closure", "unanchored_partial_closure"],
        )
        assembled = _read_fasta(Path(res["staging"]) / "assembly.fa")
        # Only gap 0 on chr_multi is closed; gap 1 and gap 2 retain original baseline Ns!
        expected_multi = self.chr_multi[:500] + self.fill_g0 + self.chr_multi[600:]
        self.assertEqual(assembled["chr_multi"], expected_multi)
        self.assertEqual(assembled["chr_nogap"], self.chr_nogap)
        self.assertEqual(assembled["chr_partial"], self.chr_partial)

    def test_tampered_window_gapclosed_fasta_fails_verify_trace(self):
        def fake_tampered(command, **kwargs):
            inp = Path(command[command.index("-i") + 1])
            reads = Path(command[command.index("-l") + 1])
            out = Path(command[max(i for i, v in enumerate(command) if v == "-o") + 1])
            r1_len = 5 + len(self.fill_g0) + 5
            _simulate_lr_iterations(inp, reads, out, [
                [{"contig": "cgat_lr_w000001", "gap_index": 0, "read_ordinal": 1,
                  "read_start": 6, "read_end": 5 + r1_len, "strand": "+"}],
                [],
                [],
            ])
            p = out / "iteration-1/gapclosed.fasta"
            p.write_text(p.read_text().replace(self.fill_g0, "A" * len(self.fill_g0), 1), encoding="utf-8")
            return 0, None

        with self.assertRaisesRegex(formats.TraceError, "does not reconstruct"):
            self._run_lr(
                self.root, self.groups, fake_tampered,
                extra_env={"CGAT_LR_WINDOW_FLANK_BP": "200"}, run_id="6" * 32,
            )

    def test_default_500kb_windowing_activates_on_large_genome_and_falls_back_on_small(self):
        # 1. Small genome -> falls back transparently to unwindowed (no lr_windows in recipe).
        small_root = self.base / "small_lr_ws"
        s_chr = "AAAA" + ("N" * 100) + "CCCC"
        s_groups, s_genome, _ = _build_multi_chr_workspace(small_root, {"chr1": s_chr}, [("r1", "AAAAGTCCCC")])
        small_cmds = []

        def fake_small(command, **kwargs):
            small_cmds.append(list(command))
            inp = Path(command[command.index("-i") + 1])
            reads = Path(command[command.index("-l") + 1])
            out = Path(command[max(i for i, v in enumerate(command) if v == "-o") + 1])
            _simulate_lr_iterations(inp, reads, out, [
                [{"contig": "chr1", "gap_index": 0, "read_ordinal": 1, "read_start": 1, "read_end": 10,
                  "strand": "+", "left_ext": 4, "right_ext": 4}],
            ])
            return 0, None

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CGAT_LR_WINDOW_FLANK_BP", None)
            s_res = self._run_lr(small_root, s_groups, fake_small)
        self.assertEqual(Path(small_cmds[0][small_cmds[0].index("-i") + 1]).resolve(), s_genome.resolve())
        self.assertNotIn("lr_windows", s_res["provenance"]["execution"]["recipe"])
        self.assertEqual(s_res["provenance"]["counts"]["closed"], 1)

        # 2. Large genome (>1 Mb gap-bearing chr + 0-gap chr) -> default 500 kb windowing activates!
        big_root = self.base / "big_lr_ws"
        chr_a = ("A" * 650_000) + ("N" * 100) + ("C" * 650_000)
        chr_b = "G" * 300_000
        b_read = ("A" * 5) + "TTTTTT" + ("C" * 5)
        b_groups, _, _ = _build_multi_chr_workspace(big_root, {"chrA": chr_a, "chrB": chr_b}, [("r1", b_read)])
        big_cmds = []

        def fake_big(command, **kwargs):
            big_cmds.append(list(command))
            inp = Path(command[command.index("-i") + 1])
            reads = Path(command[command.index("-l") + 1])
            out = Path(command[max(i for i, v in enumerate(command) if v == "-o") + 1])
            _simulate_lr_iterations(inp, reads, out, [
                [{"contig": "cgat_lr_w000001", "gap_index": 0, "read_ordinal": 1, "read_start": 1,
                  "read_end": len(b_read), "strand": "+", "left_ext": 5, "right_ext": 5}],
            ])
            return 0, None

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CGAT_LR_WINDOW_FLANK_BP", None)
            b_res = self._run_lr(big_root, b_groups, fake_big)
        win_meta = b_res["provenance"]["execution"]["recipe"]["lr_windows"]
        self.assertEqual(win_meta["flank_bp"], 500_000)
        self.assertEqual(win_meta["skipped_chromosomes"], ["chrB"])
        self.assertEqual(len(win_meta["windows"]), 1)
        self.assertEqual((win_meta["windows"][0]["start"], win_meta["windows"][0]["end"]), (150_000, 1_150_100))
        self.assertEqual(b_res["provenance"]["counts"]["closed"], 1)
        self.assertTrue(b_res["provenance"]["execution"]["require_native_equality"])

    def test_unsafe_chromosome_name_and_same_window_multi_iteration_coordinate_shift(self):
        # Unsafe chromosome name with LR delimiter "(:" plus 2 nearby gaps merged into ONE window:
        #   iter 1 closes gap 0 (shrinking window length by 86 bp),
        #   iter 2 closes gap 1 in the SAME window at its post-iter-1 shifted coordinates!
        ws_root = self.base / "unsafe_multi_iter_ws"
        rng = random.Random(202655)
        dna = lambda n: "".join(rng.choices("ACGT", k=n))
        chrom_name = "chr-1(:unsafe"
        seq = dna(600) + ("N" * 100) + dna(180) + ("N" * 100) + dna(1200)
        nogap = dna(1000)
        fill0 = "ACGTACGTACGTAC"  # 14 bp (length delta = -86 bp)
        fill1 = "TTTTGGGGCCCCAAAA"  # 16 bp
        r1 = seq[595:600] + fill0 + seq[700:705]
        r2 = seq[875:880] + fill1 + seq[980:985]
        groups, _, _ = _build_multi_chr_workspace(
            ws_root, {chrom_name: seq, "chr_clean": nogap}, [("r1", r1), ("r2", r2)],
        )

        def run_with_flank(flank: str, run_id: str):
            def fake(command, **kwargs):
                inp = Path(command[command.index("-i") + 1])
                reads = Path(command[command.index("-l") + 1])
                out = Path(command[max(i for i, v in enumerate(command) if v == "-o") + 1])
                contig = next(iter(_read_fasta(inp)))
                _simulate_lr_iterations(inp, reads, out, [
                    [{"contig": contig, "gap_index": 0, "read_ordinal": 1,
                      "read_start": 1, "read_end": len(r1), "strand": "+", "left_ext": 5, "right_ext": 5}],
                    [{"contig": contig, "gap_index": 0, "read_ordinal": 2,
                      "read_start": 1, "read_end": len(r2), "strand": "+", "left_ext": 5, "right_ext": 5}],
                ])
                return 0, None
            return self._run_lr(ws_root, groups, fake, extra_env={"CGAT_LR_WINDOW_FLANK_BP": flank}, run_id=run_id)

        win_res = run_with_flank("200", "c" * 32)
        unwin_res = run_with_flank("0", "d" * 32)
        self.assertEqual(win_res["provenance"]["execution"]["recipe"]["lr_windows"]["windows"][0]["native_name"], "cgat_lr_w000001")
        self.assertEqual(unwin_res["provenance"]["execution"]["recipe"]["chromosome_names"][chrom_name], "cgat_chr_000001")
        self.assertEqual(win_res["provenance"]["counts"]["closed"], 2)
        self.assertEqual(
            (Path(win_res["staging"]) / "assembly.fa").read_bytes(),
            (Path(unwin_res["staging"]) / "assembly.fa").read_bytes(),
        )
        assembled = _read_fasta(Path(win_res["staging"]) / "assembly.fa")
        self.assertEqual(assembled[chrom_name], seq[:600] + fill0 + seq[700:880] + fill1 + seq[980:])
        self.assertEqual(assembled["chr_clean"], nogap)


class LrCheckpointBindingAndUnitsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "workspace"
        initialize_workspace(self.root)

    def test_checkpoint_binding_preserves_unwindowed_hash_and_binds_lr_windows(self):
        base = self.root / "04_refinement/04_lrgapcloser"
        run_id = "a" * 32
        paths = {k: base / k / run_id for k in ("01_inputs", "02_jobs", "03_native")}
        for k in ("01_inputs", "02_jobs"):
            paths[k].mkdir(parents=True)
        inp = paths["01_inputs"] / "baseline.fa"
        inp.write_text(">cgat_lr_w000001\nAAAA" + "N" * 100 + "CCCC\n")
        reads = self.root / "reads.fa"
        reads.write_text(">r1\nAAAAGTCCCC\n")
        driver = paths["02_jobs"] / "native_driver.sh"
        driver.write_text("#!/bin/bash\n")
        cmd = (
            "/bin/bash", "-e", "-o", "pipefail", str(driver),
            "-i", str(inp), "-l", str(reads), "-s", "p", "-t", "4", "-n", "1", "-r", "3",
            "-o", str(paths["03_native"] / "output"),
        )
        inv = recipes.Invocation(
            "lrgapcloser", cmd, paths["03_native"], {"LC_ALL": "C", "LANG": "C", "CGAT_LR_PROGRAM_DIR": "/bin"},
            ("iteration-1/gapclosed.fasta",),
            {"name": "lr", "threads": 4, "driver_patch": {"after_sha256": digest(driver)}},
        )
        recipe_base = {
            "threads": 4,
            "runtime_sha256": "r" * 64,
            "reads": [{"path": str(reads), "sha256": digest(reads)}],
            "baseline_sha256": "b" * 64,
            "baseline_final_path_sha256": "f" * 64,
            "baseline_source_files": {"x": "y"},
            "native_input_sha256": digest(inp),
            "chromosome_names": {"chr1": "chr1", "chr2": "chr2"},
            "conversions": {},
        }
        ih = {str(inp): digest(inp), str(reads): digest(reads)}

        # Without lr_windows: key "lr_windows" is ABSENT from binding (zero hash drift for unwindowed/other tools!).
        b_unwin = checkpoint.binding(inv, recipe_base, paths, ih)
        self.assertNotIn("lr_windows", b_unwin)

        # With lr_windows: "lr_windows" is bound in native_binding!
        lr_win = {
            "schema": "cgat.lr-gap-windows",
            "schema_version": 1,
            "flank_bp": 200,
            "total_baseline_bp": 8000,
            "total_window_bp": 1300,
            "skipped_chromosomes": ["chr2"],
            "windows": [
                {"native_name": "cgat_lr_w000002", "chromosome": "chr1", "start": 3000, "end": 3500, "length": 500},
                {"native_name": "cgat_lr_w000001", "chromosome": "chr1", "start": 400, "end": 1200, "length": 800},
            ],
        }
        recipe_win = {**recipe_base, "lr_windows": lr_win}
        b_win = checkpoint.binding(inv, recipe_win, paths, ih)
        self.assertEqual(b_win["lr_windows"], lr_win)
        self.assertNotEqual(fingerprint(b_unwin), fingerprint(b_win))

        # launch() derives sorted window native_names as request["chromosomes"]!
        with mock.patch.object(lr_units, "generated_driver", return_value=b"#!/bin/bash\necho ok\n"):
            _, req_path = lr_units.launch(self.root, inv, paths, {"run_id": run_id, "threads": 4}, b_win)
        req = native_units.checked_json(self.root, req_path)
        self.assertEqual(req["chromosomes"], ["cgat_lr_w000001", "cgat_lr_w000002"])

    def test_lr_units_restore_commit_replay_and_capture_with_windowed_chromosomes(self):
        lr_win = {
            "schema": "cgat.lr-gap-windows",
            "schema_version": 1,
            "flank_bp": 200,
            "total_baseline_bp": 8000,
            "total_window_bp": 1000,
            "skipped_chromosomes": ["chr_nogap"],
            "windows": [
                {"native_name": "cgat_lr_w000001", "chromosome": "chr1", "start": 100, "end": 600, "length": 500},
                {"native_name": "cgat_lr_w000002", "chromosome": "chr1", "start": 2000, "end": 2500, "length": 500},
            ],
        }
        window_names = ["cgat_lr_w000001", "cgat_lr_w000002"]

        def setup_attempt(run_id: str):
            base = self.root / "04_refinement/04_lrgapcloser"
            paths = {k: base / k / run_id for k in ("01_inputs", "02_jobs", "03_native")}
            for k in ("01_inputs", "02_jobs"):
                paths[k].mkdir(parents=True)
            inp = paths["01_inputs"] / "baseline.fa"
            _write_fasta(inp, [("cgat_lr_w000001", "AAAA" + "N" * 100 + "CCCC"), ("cgat_lr_w000002", "GGGG" + "N" * 100 + "TTTT")])
            reads = self.root / "reads.fa"
            if not reads.exists():
                reads.write_text(">r1\nAAAAGTCCCC\n>r2\nGGGGACTTTT\n")
            driver = paths["02_jobs"] / "native_driver.sh"
            driver.write_text("#!/bin/bash\n# pinned\n")
            out_dir = paths["03_native"] / "output"
            cmd = (
                "/bin/bash", "-e", "-o", "pipefail", str(driver),
                "-i", str(inp), "-l", str(reads), "-s", "p", "-t", "2", "-n", "1", "-r", "3",
                "-o", str(out_dir),
            )
            inv = recipes.Invocation(
                "lrgapcloser", cmd, paths["03_native"],
                {"LC_ALL": "C", "LANG": "C", "CGAT_LR_PROGRAM_DIR": str(Path(sys.executable).parent)},
                ("iteration-1/gapclosed.fasta",),
                {"name": "lr", "threads": 2, "driver_patch": {"after_sha256": digest(driver)}},
            )
            recipe = {
                "threads": 2, "runtime_sha256": "r" * 64,
                "reads": [{"path": str(reads), "sha256": digest(reads)}],
                "baseline_sha256": "b" * 64, "baseline_final_path_sha256": "f" * 64,
                "baseline_source_files": {"orig": "ok"},
                "native_input_sha256": digest(inp),
                "chromosome_names": {"chr1": "chr1", "chr_nogap": "chr_nogap"},
                "lr_windows": lr_win, "conversions": {},
            }
            ih = {str(inp): digest(inp), str(reads): digest(reads)}
            nb = checkpoint.binding(inv, recipe, paths, ih)
            with mock.patch.object(lr_units, "generated_driver", return_value=b"#!/bin/bash\n# recovery\n"):
                _, req_path = lr_units.launch(self.root, inv, paths, {"run_id": run_id, "threads": 2}, nb)
            req = native_units.checked_json(self.root, req_path)
            self.assertEqual(req["chromosomes"], window_names)
            store = lr_units.LrUnits(req, create=True)
            # Populate LR iteration-1 prepared inputs (genome_uc, LR.fasta, LR_length, tmp/x00, db/genome.*)
            (out_dir / "tmp").mkdir(parents=True)
            (out_dir / "iteration-1/db").mkdir(parents=True)
            (out_dir / "iteration-1/tmp").mkdir(parents=True)
            shutil.copyfile(inp, out_dir / "genome_uc.fasta")
            (out_dir / "LR.fasta").write_text(">LR1\nAAAAGTCCCC\n>LR2\nGGGGACTTTT\n")
            (out_dir / "LR_length").write_text("LR1\t10\nLR2\t10\n")
            (out_dir / "tmp/x00").write_text(">tag\nACGT\n")
            for suf in ("amb", "ann", "bwt", "pac", "sa"):
                (out_dir / f"iteration-1/db/genome.{suf}").write_bytes(b"idx")
            owner = {
                "schema": "cgat.native-iteration-owner", "run_id": run_id,
                "pid": os.getpid(), "start": lr_units.process_identity(os.getpid()),
                "request_sha256": digest(req_path), "status": "running",
            }
            native_units.seal(store.jobs / lr_units.OWNER, owner)
            return store, owner, out_dir

        # Run 1: iteration 1 computes & commits; iteration 2 fails before commit.
        s1, owner1, out1 = setup_attempt("1" * 32)
        self.assertEqual(s1.restore(1), 1)  # cache miss -> must compute
        _write_fasta(out1 / "iteration-1/gapclosed.fasta", [
            ("cgat_lr_w000001", "AAAAGTCCCC"),
            ("cgat_lr_w000002", "GGGG" + "N" * 100 + "TTTT"),
        ])
        (out1 / "iteration-1/tmp/info_filter2").write_text("cgat_lr_w000001(:5-104\tLR1(:1-10(:+\tcgat_lr_w000001(:1-108\n")
        self.assertEqual(s1.commit(1), 0)
        native_units.seal(s1.jobs / lr_units.OWNER, {**owner1, "status": "finished", "returncode": 1})
        s1.write_summary(1)

        # Run 2: iteration 1 REUSES (restore returns 0 and restores windowed outputs!); iteration 2 computes & commits!
        s2, owner2, out2 = setup_attempt("2" * 32)
        self.assertEqual(s2.restore(1), 0)  # cache hit!
        self.assertEqual(
            _read_fasta(out2 / "iteration-1/gapclosed.fasta"),
            {"cgat_lr_w000001": "AAAAGTCCCC", "cgat_lr_w000002": "GGGG" + "N" * 100 + "TTTT"},
        )
        # Prepare iteration-2 prelude inputs and commit iteration 2 closing window 2.
        (out2 / "iteration-2/tmp").mkdir(parents=True)
        (out2 / "iteration-2/tmp/gap.location").write_text("cgat_lr_w000002(:5-104\n")
        (out2 / "iteration-2/tmp/genome.id").write_text("cgat_lr_w000001\ncgat_lr_w000002\n")
        self.assertEqual(s2.restore(2), 1)
        _write_fasta(out2 / "iteration-2/gapclosed.fasta", [
            ("cgat_lr_w000001", "AAAAGTCCCC"),
            ("cgat_lr_w000002", "GGGGACTTTT"),
        ])
        (out2 / "iteration-2/tmp/info_filter2").write_text("cgat_lr_w000002(:5-104\tLR2(:1-10(:+\tcgat_lr_w000002(:1-108\n")
        self.assertEqual(s2.commit(2), 0)
        native_units.seal(s2.jobs / lr_units.OWNER, {**owner2, "status": "finished", "returncode": 0})
        s2.write_summary(0)

        # capture_units validates BOTH windowed iterations (iter 1 reused, iter 2 computed)!
        captured = lr_units.capture_units(self.root, "2" * 32, 0, required=True)
        self.assertTrue(captured)
        summary2 = native_units.checked_json(self.root, s2.jobs / native_units.SUMMARY)
        self.assertEqual([u["unit"]["iteration"] for u in summary2["units"]], [1, 2])
        self.assertEqual([u["reused"] for u in summary2["units"]], [True, False])
        for u in summary2["units"]:
            self.assertEqual(sorted(u["result"]["assembly"]), window_names)


@unittest.skipUnless(shutil.which("samtools"), "real samtools indexing required")
class LrReadSubtractionAndCombinedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "workspace"
        self.bin_dir = self.base / "fake_bin"
        self.bin_dir.mkdir()
        self.mm_counter = self.base / "mm_count.txt"
        _write_fake_readsub_minimap2(self.bin_dir, self.mm_counter)

        # 420 kb gap-bearing chr1 (> 200 kb ReadSubtraction floor) + 300 kb 0-gap chr2
        # -> BOTH ReadSubtraction (auto) AND default 500 kb gap-windowing activate!
        rng = random.Random(202699)
        self.chr1 = "".join(rng.choices("ACGT", k=150_000)) + ("N" * 100) + "".join(rng.choices("ACGT", k=269_900))
        self.chr2 = "".join(rng.choices("ACGT", k=300_000))
        self.fill_seq = "ACGTACGTACGT"
        # Put interior_r FIRST in raw reads so it is ordinal 1 in unsubtracted FASTA,
        # while gap_r becomes ordinal 1 (LR1!) in the subtracted filtered_hifi.fa!
        self.interior_read = self.chr1[280_000:280_200]
        self.gap_read = self.chr1[149_995:150_000] + self.fill_seq + self.chr1[150_100:150_105]
        self.groups, self.genome, _ = _build_multi_chr_workspace(
            self.root,
            {"chr1": self.chr1, "chr2": self.chr2},
            [("interior_r", self.interior_read), ("gap_r", self.gap_read)],
        )
        self.runtime = {"lock_sha256": fingerprint(load_lock())}

    def test_lr_reuses_read_subtraction_maps_ordinal_to_subtracted_fasta_and_respects_off(self):
        env_updates = {"PATH": str(self.bin_dir) + os.pathsep + os.environ.get("PATH", "")}

        # 1. Pre-populate ReadSubtraction cache (as DEGAP/TGS do).
        with mock.patch.dict(os.environ, env_updates):
            layout = native.WorkspaceLayout.detect(self.root)
            prep = recipes.prepare_native_reads("degap", self.groups, native.shared_cache(layout), shared_degap=True)
            degap_sub = read_sub_mod.prepare_read_subtraction_for_conversions(
                prep["conversions"], self.genome, mode="auto", threads=4, policy={}, motif=None, edge=500, target_count=1,
            )
        self.assertEqual(int(self.mm_counter.read_text().strip()), 1)
        self.assertEqual(degap_sub["hifi"]["counts"]["subtracted"], 1)
        self.assertEqual(degap_sub["hifi"]["counts"]["retained"], 1)

        # 2. Run lrgapcloser with BOTH ReadSubtraction reuse AND default 500 kb gap-windowing!
        seen_cmds = []

        def fake_lr(command, **kwargs):
            seen_cmds.append(list(command))
            inp = Path(command[command.index("-i") + 1])
            reads = Path(command[command.index("-l") + 1])
            out = Path(command[max(i for i, v in enumerate(command) if v == "-o") + 1])
            read_recs = _read_fasta(reads)
            # When subtracted, gap_r is ordinal 1 (LR1); when unsubtracted, gap_r is ordinal 2 (LR2).
            gap_ord = 1 if len(read_recs) == 1 else 2
            contig = next(iter(_read_fasta(inp)))
            _simulate_lr_iterations(inp, reads, out, [
                [{"contig": contig, "gap_index": 0, "read_ordinal": gap_ord,
                  "read_start": 1, "read_end": len(self.gap_read), "strand": "+", "left_ext": 5, "right_ext": 5}],
            ])
            return 0, None

        with (
            mock.patch.dict(os.environ, env_updates, clear=False),
            mock.patch("refinement_native_checkpoint._run_native", side_effect=fake_lr),
            mock.patch("refinement_native_checkpoint.launch", side_effect=lambda r, inv, *a: (inv.command, None)),
            mock.patch.object(native, "validate_runtime", return_value=self.runtime),
            mock.patch.object(native, "materialize_native_driver", return_value=None),
        ):
            os.environ.pop("CGAT_LR_WINDOW_FLANK_BP", None)
            os.environ.pop("CGAT_DEGAP_READ_SUBTRACTION", None)
            res = native.stage_refinement(self.root, "lrgapcloser", self.groups, 4, run_id="7" * 32)

        # 0 duplicate ReadSubtraction runs!
        self.assertEqual(int(self.mm_counter.read_text().strip()), 1, "ReadSubtraction ran twice instead of reusing cache")
        cmd = seen_cmds[0]
        reads_arg = Path(cmd[cmd.index("-l") + 1]).resolve()
        self.assertEqual(reads_arg, Path(degap_sub["hifi"]["output_fasta"]).resolve())
        sent_scaff = _read_fasta(Path(cmd[cmd.index("-i") + 1]))
        self.assertEqual(list(sent_scaff), ["cgat_lr_w000001"])

        recipe = res["provenance"]["execution"]["recipe"]
        self.assertIn("read_subtraction", recipe)
        self.assertEqual(recipe["read_subtraction"]["hifi"]["mode"], "auto")
        self.assertEqual(recipe["read_subtraction"]["hifi"]["receipt_sha256"], degap_sub["hifi"]["receipt_sha256"])
        self.assertEqual(recipe["read_subtraction"]["hifi"]["output_fasta"], degap_sub["hifi"]["output_fasta"])
        self.assertEqual(recipe["lr_windows"]["skipped_chromosomes"], ["chr2"])

        # Original raw reads stay intact and pass batch.attest_reads.
        frozen, _, _, manifests = batch.freeze_reads(self.groups, ("lrgapcloser",))
        self.assertEqual(recipe["reads"][0]["path"], frozen["hifi"][0])
        batch.attest_reads(manifests["lrgapcloser"], recipe)

        # Verify byte-exact output and provenance!
        self.assertTrue(res["provenance"]["execution"]["require_native_equality"])
        self.assertEqual(res["provenance"]["counts"]["closed"], 1)
        assembled = _read_fasta(Path(res["staging"]) / "assembly.fa")
        self.assertEqual(assembled["chr2"], self.chr2)
        self.assertEqual(assembled["chr1"], self.chr1[:150_000] + self.fill_seq + self.chr1[150_100:])

        # Check make_invocation also attaches read_subtraction directly to invocation.recipe for lrgapcloser.
        inv = recipes.make_invocation(
            "lrgapcloser",
            self.genome,
            {"hifi": [degap_sub["hifi"]["output_fasta"]], "ont": []},
            self.base / "inv_out",
            4,
            runtime=self.runtime,
            lock=load_lock(),
            project_root=self.root,
            jobs_dir=self.base / "inv_jobs",
            read_subtraction=degap_sub,
        )
        self.assertIn("read_subtraction", inv.recipe)
        self.assertEqual(inv.recipe["read_subtraction"]["hifi"]["receipt_sha256"], degap_sub["hifi"]["receipt_sha256"])

        # 3. CGAT_DEGAP_READ_SUBTRACTION=off disables read subtraction for lrgapcloser!
        with (
            mock.patch.dict(os.environ, {**env_updates, "CGAT_DEGAP_READ_SUBTRACTION": "off"}, clear=False),
            mock.patch("refinement_native_checkpoint._run_native", side_effect=fake_lr),
            mock.patch("refinement_native_checkpoint.launch", side_effect=lambda r, inv, *a: (inv.command, None)),
            mock.patch.object(native, "validate_runtime", return_value=self.runtime),
            mock.patch.object(native, "materialize_native_driver", return_value=None),
        ):
            off_res = native.stage_refinement(self.root, "lrgapcloser", self.groups, 4, run_id="8" * 32)
        off_reads = Path(seen_cmds[1][seen_cmds[1].index("-l") + 1]).resolve()
        self.assertEqual(off_reads, Path(prep["conversions"]["hifi"]["fasta"]).resolve())
        self.assertNotIn("read_subtraction", off_res["provenance"]["execution"]["recipe"])
        self.assertEqual(
            (Path(res["staging"]) / "assembly.fa").read_bytes(),
            (Path(off_res["staging"]) / "assembly.fa").read_bytes(),
        )


@unittest.skipUnless(
    shutil.which("samtools") and shutil.which("minimap2"),
    "real samtools and minimap2 required for window read prefilter tests",
)
class LrWindowReadPrefilterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "workspace"
        self.runtime = {"lock_sha256": fingerprint(load_lock())}

        rng = random.Random(20261209)
        dna = lambda n: "".join(rng.choices("ACGT", k=n))
        # Tiny synthetic genome (~9.1 kb):
        # - chr_nogap (4000 bp, 0 gaps) -> skipped by windowing
        # - chr_gap (5100 bp, 100 bp gap at [2500, 2600)) -> flank=1000 => window [1500, 3600)
        self.chr_nogap = dna(4000)
        self.chr_gap = dna(2500) + ("N" * 100) + dna(2500)
        self.fill_seq = "GATTACACGATCGATTACAA"
        self.decoy_1 = self.chr_nogap[200:1200]
        self.decoy_2 = self.chr_gap[0:1000]  # off-window region of chr_gap
        self.gap_read = self.chr_gap[2000:2500] + self.fill_seq + self.chr_gap[2600:3100]
        self.decoy_3 = self.chr_nogap[2200:3200]
        self.reads_records = [
            ("decoy_1", self.decoy_1),
            ("decoy_2", self.decoy_2),
            ("gap_bridge", self.gap_read),
            ("decoy_3", self.decoy_3),
        ]
        self.groups, self.genome, _ = _build_multi_chr_workspace(
            self.root,
            {"chr_nogap": self.chr_nogap, "chr_gap": self.chr_gap},
            self.reads_records,
        )

    def _run_lr(self, fake_run, *, extra_env=None, run_id=None):
        env = {"CGAT_DEGAP_READ_SUBTRACTION": "off", **(extra_env or {})}
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch("refinement_native_checkpoint._run_native", side_effect=fake_run),
            mock.patch("refinement_native_checkpoint.launch", side_effect=lambda r, inv, *a: (inv.command, None)),
            mock.patch.object(native, "validate_runtime", return_value=self.runtime),
            mock.patch.object(native, "materialize_native_driver", return_value=None),
        ):
            return native.stage_refinement(self.root, "lrgapcloser", self.groups, 2, run_id=run_id)

    def test_end_to_end_prefilter_drops_decoys_and_matches_unprefiltered_byte_for_byte(self):
        seen_cmds = []

        def fake_lr(command, **kwargs):
            seen_cmds.append(list(command))
            inp = Path(command[command.index("-i") + 1])
            reads = Path(command[command.index("-l") + 1])
            out = Path(command[max(i for i, v in enumerate(command) if v == "-o") + 1])
            read_items = list(_read_fasta(reads).items())
            gap_ord = next(idx for idx, (_, seq) in enumerate(read_items, 1) if self.fill_seq in seq)
            contig = next(iter(_read_fasta(inp)))
            # Slice 5 bp left flank + fill_seq + 5 bp right flank inside gap_read (500 bp left flank).
            _simulate_lr_iterations(inp, reads, out, [
                [{
                    "contig": contig,
                    "gap_index": 0,
                    "read_ordinal": gap_ord,
                    "read_start": 496,
                    "read_end": 500 + len(self.fill_seq) + 5,
                    "strand": "+",
                    "left_ext": 5,
                    "right_ext": 5,
                }],
            ])
            return 0, None

        # 1. Prefiltered windowed run (MIN_BYTES=0 forces prefiltering on tiny fixture).
        pref_run_id = "a" * 32
        pref_res = self._run_lr(
            fake_lr,
            extra_env={
                "CGAT_LR_WINDOW_FLANK_BP": "1000",
                "CGAT_LR_WINDOW_READ_PREFILTER": "1",
                "CGAT_LR_WINDOW_PREFILTER_MIN_BYTES": "0",
            },
            run_id=pref_run_id,
        )
        pref_cmd = seen_cmds[0]
        pref_reads_path = Path(pref_cmd[pref_cmd.index("-l") + 1])
        self.assertEqual(pref_reads_path.name, "lr_prefiltered_reads.fa")
        self.assertTrue(pref_reads_path.is_file())
        self.assertTrue(Path(str(pref_reads_path) + ".fai").is_file())
        pref_reads = _read_fasta(pref_reads_path)
        self.assertEqual(len(pref_reads), 1)
        self.assertEqual(next(iter(pref_reads.values())), self.gap_read)

        recipe = pref_res["provenance"]["execution"]["recipe"]
        self.assertIn("lr_read_prefilter", recipe)
        meta = recipe["lr_read_prefilter"]
        self.assertEqual(meta["schema"], "cgat.lr-window-read-prefilter")
        self.assertEqual(meta["schema_version"], 1)
        self.assertEqual(meta["mode"], "hifi")
        self.assertEqual(meta["preset"], "map-hifi")
        self.assertEqual(meta["total_reads"], 4)
        self.assertEqual(meta["kept_reads"], 1)
        self.assertEqual(meta["kept_bp"], len(self.gap_read))
        self.assertEqual(Path(meta["output_fasta"]).resolve(), pref_reads_path.resolve())
        receipt_path = Path(meta["receipt_path"])
        self.assertEqual(receipt_path.name, "lr_window_prefilter.json")
        self.assertTrue(receipt_path.is_file())
        self.assertEqual(json.loads(receipt_path.read_text())["kept_reads"], 1)

        # Verify ReadLookup resolves ordinal 1 cleanly via generated .fai.
        lookup = formats.ReadLookup([{"path": pref_reads_path, "ordinal": 1}])
        fetched, origin = lookup.fetch({"path": pref_reads_path, "ordinal": 1}, 496, 500 + len(self.fill_seq) + 5, "+")
        self.assertEqual(fetched.decode("ascii"), self.chr_gap[2495:2500] + self.fill_seq + self.chr_gap[2600:2605])
        self.assertEqual(origin["native_read_ordinal"], 1)

        # Verify cache guard in refinement_cache.validate_candidate!
        staging_dir = Path(pref_res["staging"])
        lock = load_lock()
        with mock.patch.dict(os.environ, {"CGAT_LR_WINDOW_READ_PREFILTER": "1"}, clear=False):
            hit = ref_cache.validate_candidate(self.root, "lrgapcloser", self.groups, staging_dir, self.runtime, lock)
            self.assertIsNotNone(hit)
            self.assertEqual(hit["run_id"], pref_run_id)
        for off_val in ("0", "off", "false", "no"):
            with mock.patch.dict(os.environ, {"CGAT_LR_WINDOW_READ_PREFILTER": off_val}, clear=False):
                miss = ref_cache.validate_candidate(self.root, "lrgapcloser", self.groups, staging_dir, self.runtime, lock)
                self.assertIsNone(miss, f"expected cache miss for CGAT_LR_WINDOW_READ_PREFILTER={off_val}")

        # 2. Unprefiltered windowed run (CGAT_LR_WINDOW_READ_PREFILTER=0) -> byte-identical assembly.fa!
        unpref_res = self._run_lr(
            fake_lr,
            extra_env={
                "CGAT_LR_WINDOW_FLANK_BP": "1000",
                "CGAT_LR_WINDOW_READ_PREFILTER": "0",
                "CGAT_LR_WINDOW_PREFILTER_MIN_BYTES": "0",
            },
            run_id="b" * 32,
        )
        unpref_cmd = seen_cmds[1]
        unpref_reads_path = Path(unpref_cmd[unpref_cmd.index("-l") + 1])
        self.assertNotEqual(unpref_reads_path.name, "lr_prefiltered_reads.fa")
        self.assertEqual(len(_read_fasta(unpref_reads_path)), 4)
        self.assertNotIn("lr_read_prefilter", unpref_res["provenance"]["execution"]["recipe"])

        self.assertEqual(
            (Path(pref_res["staging"]) / "assembly.fa").read_bytes(),
            (Path(unpref_res["staging"]) / "assembly.fa").read_bytes(),
        )
        self.assertEqual(pref_res["provenance"]["counts"], {"closed": 1, "partial": 0, "unfilled": 0, "rejected": 0})
        self.assertEqual(pref_res["provenance"]["counts"], unpref_res["provenance"]["counts"])
        assembled = _read_fasta(Path(pref_res["staging"]) / "assembly.fa")
        self.assertEqual(assembled["chr_nogap"], self.chr_nogap)
        self.assertEqual(assembled["chr_gap"], self.chr_gap[:2500] + self.fill_seq + self.chr_gap[2600:])

    def test_prefilter_zero_match_all_match_disable_and_min_bytes_fallbacks(self):
        in_dir = self.base / "prefilter_unit"
        in_dir.mkdir()
        window_fa = in_dir / "baseline.fa"
        _write_fasta(window_fa, [("cgat_lr_w000001", self.chr_gap[1500:3600])])

        # 1. Zero-match fallback: only off-window decoys -> returns None, never writes empty FASTA.
        zero_fa = in_dir / "zero_reads.fa"
        _write_fasta(zero_fa, [("d1", self.decoy_1), ("d2", self.decoy_3)])
        with mock.patch.dict(os.environ, {"CGAT_LR_WINDOW_PREFILTER_MIN_BYTES": "0"}, clear=False):
            os.environ.pop("CGAT_LR_WINDOW_READ_PREFILTER", None)
            res_zero = native._prefilter_lr_window_reads(window_fa, zero_fa, "hifi", in_dir, 2)
        self.assertIsNone(res_zero)
        self.assertFalse((in_dir / "lr_prefiltered_reads.fa").exists())

        # 2. All-match fallback: every read matches window -> returns None, avoids duplicate FASTA.
        all_fa = in_dir / "all_reads.fa"
        _write_fasta(all_fa, [("m1", self.gap_read), ("m2", self.chr_gap[1600:2400])])
        with mock.patch.dict(os.environ, {"CGAT_LR_WINDOW_PREFILTER_MIN_BYTES": "0"}, clear=False):
            os.environ.pop("CGAT_LR_WINDOW_READ_PREFILTER", None)
            res_all = native._prefilter_lr_window_reads(window_fa, all_fa, "hifi", in_dir, 2)
        self.assertIsNone(res_all)
        self.assertFalse((in_dir / "lr_prefiltered_reads.fa").exists())

        # 3. Explicit disable via CGAT_LR_WINDOW_READ_PREFILTER=0 / off / false -> skips prefiltering cleanly.
        mixed_fa = in_dir / "mixed_reads.fa"
        # Use multi-line wrapped FASTA to also verify wrapped .fai generation below.
        with mixed_fa.open("w", encoding="utf-8", newline="\n") as out:
            out.write(">d1 extra desc\n")
            for i in range(0, len(self.decoy_1), 80):
                out.write(self.decoy_1[i : i + 80] + "\n")
            out.write(">gap_r wrapped\n")
            for i in range(0, len(self.gap_read), 80):
                out.write(self.gap_read[i : i + 80] + "\n")
        for off_val in ("0", "off", "false", "NO"):
            with mock.patch.dict(
                os.environ,
                {"CGAT_LR_WINDOW_READ_PREFILTER": off_val, "CGAT_LR_WINDOW_PREFILTER_MIN_BYTES": "0"},
                clear=False,
            ):
                self.assertIsNone(native._prefilter_lr_window_reads(window_fa, mixed_fa, "hifi", in_dir, 2))
        self.assertFalse((in_dir / "lr_prefiltered_reads.fa").exists())

        # 4. Default min_bytes (16 MiB) skips tiny synthetic files cleanly.
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CGAT_LR_WINDOW_READ_PREFILTER", None)
            os.environ.pop("CGAT_LR_WINDOW_PREFILTER_MIN_BYTES", None)
            self.assertIsNone(native._prefilter_lr_window_reads(window_fa, mixed_fa, "hifi", in_dir, 2))

        # 5. Wrapped FASTA + ONT preset produces valid .fai matching ReadLookup slice.
        with mock.patch.dict(os.environ, {"CGAT_LR_WINDOW_PREFILTER_MIN_BYTES": "0"}, clear=False):
            os.environ.pop("CGAT_LR_WINDOW_READ_PREFILTER", None)
            res_ont = native._prefilter_lr_window_reads(window_fa, mixed_fa, "ont", in_dir, 2)
        self.assertIsNotNone(res_ont)
        self.assertEqual(res_ont["mode"], "ont")
        self.assertEqual(res_ont["preset"], "map-ont")
        self.assertEqual(res_ont["kept_reads"], 1)
        self.assertEqual(res_ont["total_reads"], 2)
        out_fa = Path(res_ont["output_fasta"])
        out_fai = Path(str(out_fa) + ".fai")
        self.assertTrue(out_fai.is_file())
        fai_fields = out_fai.read_text(encoding="utf-8").strip().split("\t")
        self.assertEqual(fai_fields[0], "gap_r")
        self.assertEqual(int(fai_fields[1]), len(self.gap_read))
        self.assertEqual(int(fai_fields[3]), 80)
        self.assertEqual(int(fai_fields[4]), 81)
        lookup = formats.ReadLookup([{"path": out_fa, "ordinal": 1}])
        seq, _ = lookup.fetch({"path": out_fa, "ordinal": 1}, 75, 165, "+")
        self.assertEqual(seq.decode("ascii"), self.gap_read[74:165])

        # 6. Invalid CGAT_LR_WINDOW_PREFILTER_MIN_BYTES raises ToolError.
        for bad in ("-1", "abc"):
            with mock.patch.dict(os.environ, {"CGAT_LR_WINDOW_PREFILTER_MIN_BYTES": bad}, clear=False):
                with self.assertRaises(native.ToolError):
                    native._prefilter_lr_window_reads(window_fa, mixed_fa, "hifi", in_dir, 2)

        # 7. Missing minimap2 returns None cleanly; unknown mode returns None cleanly.
        with mock.patch.dict(os.environ, {"CGAT_LR_WINDOW_PREFILTER_MIN_BYTES": "0"}, clear=False):
            with mock.patch.object(native, "_find_prefilter_minimap2", return_value=None):
                self.assertIsNone(native._prefilter_lr_window_reads(window_fa, mixed_fa, "hifi", in_dir, 2))
            self.assertIsNone(native._prefilter_lr_window_reads(window_fa, mixed_fa, "mixed", in_dir, 2))

        # 8. Nonzero minimap2 exit raises ToolError with stderr detail.
        bad_mm = in_dir / "bad_minimap2"
        bad_mm.write_text("#!/bin/sh\necho 'boom stderr' >&2\nexit 7\n", encoding="utf-8")
        bad_mm.chmod(0o755)
        with mock.patch.dict(os.environ, {"CGAT_LR_WINDOW_PREFILTER_MIN_BYTES": "0"}, clear=False):
            with mock.patch.object(native, "_find_prefilter_minimap2", return_value=str(bad_mm)):
                with self.assertRaisesRegex(native.ToolError, r"rc=7.*boom stderr"):
                    native._prefilter_lr_window_reads(window_fa, mixed_fa, "hifi", in_dir, 2)

    def test_refinement_cache_compat_adapter_sha_preserves_pre_prefilter_native(self):
        self.assertIn(
            "9017a9f29db75410063ce146c0aa63a448705dba21b6c5247245727c776fa54e",
            ref_cache._COMPAT_ADAPTER_SHAS["refinement_native.py"],
        )
        self.assertIn(
            "1c91beb7449610ba35116be1db9f57dca8a2e0a087dd1aeb13d8fd085cb73333",
            ref_cache._COMPAT_ADAPTER_SHAS["refinement_native.py"],
        )

    def test_prefilter_rejects_short_low_ratio_noise_and_enforces_max_keep_ratio(self):
        in_dir = self.base / "prefilter_filter_unit"
        in_dir.mkdir()
        window_fa = in_dir / "baseline.fa"
        _write_fasta(window_fa, [("cgat_lr_w000001", self.chr_gap[1500:3600])])
        reads_fa = in_dir / "reads.fa"
        _write_fasta(reads_fa, [
            ("noise_short", self.decoy_1),
            ("noise_low_ratio", self.decoy_2),
            ("true_hit", self.gap_read),
            ("decoy_extra", self.decoy_3),
        ])
        # Fake minimap2 emitting: (1) short 60bp seed hit, (2) low-ratio 100/2000 hit, (3) valid 950/1000 hit
        fake_mm = in_dir / "fake_minimap2"
        fake_mm.write_text(
            "#!/bin/sh\n"
            "printf 'noise_short\\t1000\\t0\\t60\\t+\\tcgat_lr_w000001\\t2100\\t0\\t60\\t60\\t60\\t20\\n'\n"
            "printf 'noise_low_ratio\\t2000\\t0\\t2000\\t+\\tcgat_lr_w000001\\t2100\\t0\\t2000\\t100\\t2000\\t10\\n'\n"
            "printf 'true_hit\\t1020\\t0\\t1000\\t+\\tcgat_lr_w000001\\t2100\\t500\\t1500\\t950\\t1000\\t60\\n'\n",
            encoding="utf-8",
        )
        fake_mm.chmod(0o755)
        with mock.patch.dict(os.environ, {"CGAT_LR_WINDOW_PREFILTER_MIN_BYTES": "0"}, clear=False):
            os.environ.pop("CGAT_LR_WINDOW_READ_PREFILTER", None)
            with mock.patch.object(native, "_find_prefilter_minimap2", return_value=str(fake_mm)):
                res = native._prefilter_lr_window_reads(window_fa, reads_fa, "hifi", in_dir, 2)
        self.assertIsNotNone(res)
        self.assertEqual(res["kept_reads"], 1)
        self.assertEqual(list(_read_fasta(Path(res["output_fasta"])).keys()), ["true_hit"])

        # Max keep ratio guard: 3/4 (75% > 65%) falls back to None without writing lr_prefiltered_reads.fa!
        in_dir2 = self.base / "prefilter_ratio_guard"
        in_dir2.mkdir()
        fake_mm2 = in_dir2 / "fake_minimap2"
        fake_mm2.write_text(
            "#!/bin/sh\n"
            "printf 'noise_short\\t1000\\t0\\t1000\\t+\\tcgat_lr_w000001\\t2100\\t0\\t1000\\t950\\t1000\\t60\\n'\n"
            "printf 'noise_low_ratio\\t1000\\t0\\t1000\\t+\\tcgat_lr_w000001\\t2100\\t0\\t1000\\t950\\t1000\\t60\\n'\n"
            "printf 'true_hit\\t1020\\t0\\t1000\\t+\\tcgat_lr_w000001\\t2100\\t500\\t1500\\t950\\t1000\\t60\\n'\n",
            encoding="utf-8",
        )
        fake_mm2.chmod(0o755)
        with mock.patch.dict(os.environ, {"CGAT_LR_WINDOW_PREFILTER_MIN_BYTES": "0"}, clear=False):
            os.environ.pop("CGAT_LR_WINDOW_READ_PREFILTER", None)
            with mock.patch.object(native, "_find_prefilter_minimap2", return_value=str(fake_mm2)):
                res2 = native._prefilter_lr_window_reads(window_fa, reads_fa, "hifi", in_dir2, 2)
        self.assertIsNone(res2)
        self.assertFalse((in_dir2 / "lr_prefiltered_reads.fa").exists())


if __name__ == "__main__":
    unittest.main()
