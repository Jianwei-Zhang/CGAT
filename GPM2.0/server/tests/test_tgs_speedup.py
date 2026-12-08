"""Comprehensive tests for the three-pillar TGS-GapCloser large-genome speedup.

Covers:
- Pillar 1: Full-CPU part-0 calibration + smart scheduler-agnostic part-1..N scaling
  (standalone, brokered idle & sibling-contended, cgroup v2, JobProcSample, tight-RAM,
  serial fallback, exact minimap2 v2.31 PAF parity & validate_parallel attestation).
- Pillar 2: Shared ReadSubtraction (auto) reuse in tgsgapcloser + once-per-batch
  full-thread pre-warming in refinement_batch.py + explicit off/attest_reads checks.
- Pillar 3: Merged +/-flank_bp gap-window localization, 0-gap chromosome skipping,
  strict window + full-chromosome trace verification, WindowedResultGenome,
  rebind_windowed_edits, require_native_equality=True publication, report/cache/checkpoint
  reuse, flank=0 opt-out, small-genome fallback, and live 180 _COMPAT_ADAPTER_SHAS.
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
import time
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
import refinement_native as native
import refinement_native_checkpoint as checkpoint
import refinement_native_formats as formats
import refinement_read_subtraction as read_sub_mod
import refinement_recipes as recipes
import refinement_tgs_units as tgs
from refinement_path import PathError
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


def _build_multi_chr_workspace(root: Path, chrom_seqs: dict[str, str], reads_records: list[tuple[str, str]]):
    layout = initialize_workspace(root)
    source = layout.path("data/datasets/original.fa")
    _write_fasta(source, [(f"src_{name}", seq) for name, seq in chrom_seqs.items()])
    genome = layout.path("grt/q/q3.fa")
    _write_fasta(genome, list(chrom_seqs.items()))
    chromosomes = []
    locator_lines = ["dataset_name\tseq_name\tfasta_relpath\n"]
    for name, seq in chrom_seqs.items():
        chromosomes.append({
            "chr": name,
            "q4_length": len(seq),
            "q4_sha256": hashlib.sha256(seq.upper().encode()).hexdigest(),
            "segments": [{
                "segment_id": f"seg_{name}",
                "kind": "source",
                "length": len(seq),
                "orientation": "+",
                "source": {
                    "dataset": "old",
                    "contig": f"src_{name}",
                    "start": 1,
                    "end": len(seq),
                    "orientation": "+",
                },
            }],
        })
        locator_lines.append(f"old\tsrc_{name}\tdata/datasets/original.fa\n")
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


def _simulate_tgs_output(input_fasta: Path, output_dir: Path, fill_decisions: dict[tuple[str, int], str | None]) -> None:
    """Generate protocol-exact TGS native outputs for any (windowed or full) input FASTA.

    ``fill_decisions`` maps ``(seq_name, 0-based_gap_ordinal_in_seq)`` to:
      - a DNA string (inserted via ``ONT_FILL=...``; closed if no N, partial if contains N), or
      - ``None`` (leave gap unclosed with original Ns).
    """
    records = _read_fasta(input_fasta)
    output_dir.mkdir(parents=True, exist_ok=True)
    name_map_lines = []
    orig_lines = []
    upd_lines = []
    detail_lines = []
    scaff_records = []
    global_cid = 0
    for sid, (name, seq) in enumerate(records.items(), 1):
        seq = seq.upper()
        name_map_lines.append(f"{sid}\t{name}\n")
        orig_lines.append(f">scaffold {sid}\n")
        upd_lines.append(f">scaffold {sid}\n")
        detail_lines.append(f">{name}\n")
        gaps = [(m.start(), m.end()) for m in re.finditer(r"N+", seq)]
        # Split into contigs with leading PREV_N if gap starts at 0.
        prev_n = 0
        cursor = 0
        if gaps and gaps[0][0] == 0:
            prev_n = gaps[0][1]
            cursor = gaps[0][1]
            gaps = gaps[1:]
        contigs = []
        for g_idx, (gs, ge) in enumerate(gaps):
            contigs.append((cursor, gs - cursor, ge - gs, prev_n if not contigs else 0, g_idx))
            cursor = ge
        if cursor < len(seq):
            contigs.append((cursor, len(seq) - cursor, 0, prev_n if not contigs else 0, None))
        out_chunks = []
        out_pos = 0
        for local_idx, (c_start, c_len, g_len, leading_n, g_idx) in enumerate(contigs, 1):
            global_cid += 1
            extra_orig = f"\tPREV_N={leading_n}" if leading_n else ""
            orig_lines.append(f"{global_cid}\t+\t{g_len}\t{c_len}\t{c_start + 1}\t{local_idx}\t{sid}{extra_orig}\n")
            start_eff = c_start - leading_n
            len_eff = c_len + leading_n
            out_chunks.append(seq[start_eff : start_eff + len_eff])
            detail_lines.append(f"{out_pos + 1}\t{out_pos + len_eff}\tS\t{start_eff + 1}\t{start_eff + len_eff}\n")
            out_pos += len_eff
            fill_seq = fill_decisions.get((name, g_idx)) if g_idx is not None else None
            if fill_seq is not None:
                upd_lines.append(
                    f"{global_cid}\t+\t{len(fill_seq)}\t{c_len}\t{c_start + 1}\t{local_idx}\t{sid}{extra_orig}\tONT_FILL={fill_seq}\n"
                )
                out_chunks.append(fill_seq)
                detail_lines.append(f"{out_pos + 1}\t{out_pos + len(fill_seq)}\tF\n")
                out_pos += len(fill_seq)
            else:
                upd_lines.append(f"{global_cid}\t+\t{g_len}\t{c_len}\t{c_start + 1}\t{local_idx}\t{sid}{extra_orig}\n")
                if g_len > 0:
                    out_chunks.append("N" * g_len)
                    detail_lines.append(f"{out_pos + 1}\t{out_pos + g_len}\tN\n")
                    out_pos += g_len
        scaff_records.append((name, "".join(out_chunks)))
    (output_dir / "tgs.name_map").write_text("".join(name_map_lines), encoding="utf-8")
    (output_dir / "tgs.orignial_scaff_infos").write_text("".join(orig_lines), encoding="utf-8")
    (output_dir / "tgs.updated_scaff_infos").write_text("".join(upd_lines), encoding="utf-8")
    (output_dir / "tgs.gap_fill_detail").write_text("".join(detail_lines), encoding="utf-8")
    _write_fasta(output_dir / "tgs.scaff_seqs", scaff_records)


def _write_fake_readsub_minimap2(bin_dir: Path, counter_file: Path) -> Path:
    """Fast deterministic minimap2 stub for ReadSubtraction tests (matches test_refinement_read_subtraction)."""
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


def _broker_fixture_sample():
    from lgz_core.job_headroom import FastSample
    return FastSample(time.monotonic(), *([32 << 30] * 4), 0, "fixture")


class Pillar1ParallelScalingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        initialize_workspace(self.root)
        self.real = Path(shutil.which("minimap2") or "/missing-minimap2")
        rng = random.Random(777)
        dna = lambda n: "".join(rng.choices("ACGT", k=n))
        self.target = self.root / "target.fa"
        self.query = self.root / "query.fa"
        self.seqs = [dna(7000) for _ in range(6)]
        _write_fasta(self.target, [(f"r{i}", s) for i, s in enumerate(self.seqs)])
        _write_fasta(self.query, [("q1", self.seqs[0][:3000]), ("q2", self.seqs[4][:3000])])

    def _qualified(self):
        if not self.real.exists() or subprocess.check_output([self.real, "--version"]).strip() != tgs.MM_VERSION.encode():
            self.skipTest(f"requires minimap2 {tgs.MM_VERSION}")

    def test_auto_workers_and_part_schedule_across_cpu_and_memory_envelopes(self):
        gib = 1 << 30
        # Scheduler-agnostic auto scaling.
        self.assertEqual(tgs.auto_workers(2), 2)
        self.assertEqual(tgs.auto_workers(4), 2)
        self.assertEqual(tgs.auto_workers(8), 4)
        self.assertEqual(tgs.auto_workers(12), 6)
        self.assertEqual(tgs.auto_workers(16), 8)
        self.assertEqual(tgs.auto_workers(32), 8)
        self.assertEqual(tgs.auto_workers(64), 8)

        # Maize-like 32c / 160 GiB envelope: per_worker ~46 GiB -> 3 workers * 10t = 30c, part-0 gets full 32c!
        workers, part0_t, part_t = tgs.part_schedule(
            32, 51, 8, available_bytes=160 * gib, per_worker_bytes=47 * gib,
        )
        self.assertEqual((workers, part0_t, part_t), (3, 32, 10))
        self.assertLessEqual(workers * part_t, 32)

        # Abundant memory (e.g. small query or 512 GiB): 32c -> 8 workers * 4t, part-0 gets 32c!
        self.assertEqual(
            tgs.part_schedule(32, 51, 8, available_bytes=512 * gib, per_worker_bytes=47 * gib),
            (8, 32, 4),
        )

        # Few parts (len(parts)=5 -> max 4 workers): 32c -> 4 workers * 8t (not capped at 4!), part-0 gets 32c!
        self.assertEqual(
            tgs.part_schedule(32, 5, 8, available_bytes=512 * gib, per_worker_bytes=4 * gib),
            (4, 32, 8),
        )

        # Tight memory allowing only 1 worker: part-0 gets full cpus, part-1..N gets full cpus.
        self.assertEqual(
            tgs.part_schedule(16, 10, 8, available_bytes=50 * gib, per_worker_bytes=40 * gib),
            (1, 16, 16),
        )

        # Insufficient memory (<1 worker): fails closed to SerialOnly.
        with self.assertRaises(tgs.SerialOnly):
            tgs.part_schedule(16, 10, 8, available_bytes=10 * gib, per_worker_bytes=40 * gib)

        # Broker live free_cpu adaptation: idle -> full cpus; partial contention -> free_cpu; saturated -> part_threads.
        self.assertEqual(tgs.part_schedule(16, 10, 8, free_cpu=16), (8, 16, 2))
        self.assertEqual(tgs.part_schedule(16, 10, 8, free_cpu=10), (8, 10, 2))
        self.assertEqual(tgs.part_schedule(16, 10, 8, free_cpu=1), (8, 2, 2))

    def test_part0_uses_full_cpus_standalone_and_passes_strict_validation(self):
        self._qualified()
        argv = ["-x", "asm20", "-I", "6k", "-f", "0.005", "-t", "16", str(self.target), str(self.query)]
        binding = dict(
            unit=dict(argv=argv, binary=str(self.real), binary_sha256=tgs.digest(self.real),
                      program="minimap2", stdout="tgs.fill.paf"),
            inputs={str(i): tgs.file_fact(Path(p))[0] for i, p in enumerate(argv[-2:])},
        )
        serial = subprocess.run([self.real, *argv], capture_output=True, check=True)
        seen_threads = {}
        real_run = subprocess.run

        def spy_run(cmd, **kwargs):
            if cmd and Path(cmd[0]) == self.real and "-t" in cmd:
                t_val = int(cmd[cmd.index("-t") + 1])
                # Map to part ordinal via stdout file name (part-<i>.paf).
                out_name = Path(kwargs["stdout"].name).name
                seen_threads[out_name] = t_val
            return real_run(cmd, **kwargs)

        out_dir = self.root / "standalone_out"
        scratch_dir = out_dir / "parts-scratch"
        scratch_dir.mkdir(parents=True)
        merged = out_dir / "stdout.paf"
        with (
            mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}),
            mock.patch.object(tgs.os, "sched_getaffinity", return_value=set(range(16))),
            mock.patch.object(tgs, "standalone_available_bytes", return_value=256 << 30),
            mock.patch.object(tgs.subprocess, "run", side_effect=spy_run),
        ):
            manifest = tgs.run_parts(
                self.real, argv, binding, scratch_dir, merged,
                workers=tgs.auto_workers(16), limit=tgs.index_limit(argv), runner=None, archive=out_dir,
            )
        # Exact PAF byte parity with serial minimap2!
        self.assertEqual(merged.read_bytes(), serial.stdout)
        # part-0 got full 16 CPUs (NOT capped at 4!); part-1..5 got 16 // 5 = 3 threads (5 workers * 3t <= 16).
        self.assertEqual(seen_threads["part-0.paf"], 16)
        self.assertEqual(int(tgs.option(manifest["parts"][0]["argv"], "-t")), 16)
        for row in manifest["parts"][1:]:
            self.assertEqual(int(tgs.option(row["argv"], "-t")), 3)
        # Sealed manifest passes strict validate_parallel() (including t > 4)!
        tgs.seal(out_dir / tgs.MANIFEST, manifest)
        value = {
            "run_id": "a" * 32,
            "origin": None,
            "binding": binding,
            "artifacts": {
                "stdout.paf": manifest["stdout_sha256"],
                tgs.MANIFEST: tgs.digest(out_dir / tgs.MANIFEST),
                **{f"part-{r['ordinal']}.log": r["stderr_sha256"] for r in manifest["parts"]},
            },
        }
        with mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
            artifacts = tgs.validate_parallel(self.root, out_dir, value)
        self.assertIn(tgs.MANIFEST, artifacts)

    def test_brokered_part0_full_cpu_and_sibling_contention_adaptation(self):
        self._qualified()
        from dynamic_resources import ResourceLedger, ResourceRequest
        from resource_broker import IsolatedSampler, ResourceBroker

        avail_cpus = len(os.sched_getaffinity(0))
        if avail_cpus < 4:
            self.skipTest("requires >=4 host CPUs for brokered contention test")
        broker_cpus = min(8, avail_cpus)
        argv = ["-x", "asm20", "-I", "6k", "-f", "0.005", "-t", str(broker_cpus), str(self.target), str(self.query)]
        binding = dict(
            unit=dict(argv=argv, binary=str(self.real), binary_sha256=tgs.digest(self.real),
                      program="minimap2", stdout="tgs.fill.paf"),
            inputs={str(i): tgs.file_fact(Path(p))[0] for i, p in enumerate(argv[-2:])},
        )
        serial = subprocess.run([self.real, *argv], capture_output=True, check=True)

        # Case 1: Idle broker -> part-0 gets FULL broker_cpus!
        ledger = ResourceLedger(broker_cpus, sampler=IsolatedSampler(_broker_fixture_sample))
        out1 = self.root / "broker_idle"
        out1.mkdir()
        with ResourceBroker(ledger, runtime_dir=self.root / "rb1") as broker:
            with mock.patch.dict(os.environ, broker.env_overlay("gap.tgsgapcloser:idle")):
                m1 = tgs.run_parts(self.real, argv, binding, out1, out1 / "m1.paf", 2, tgs.index_limit(argv), tgs.broker_runner())
        self.assertEqual((out1 / "m1.paf").read_bytes(), serial.stdout)
        self.assertEqual(int(tgs.option(m1["parts"][0]["argv"], "-t")), broker_cpus)

        # Case 2: Sibling holds 2 CPUs -> part-0 adapts to broker_cpus - 2 so grant["cpu"] == -t with zero deadlock!
        ledger2 = ResourceLedger(broker_cpus, sampler=IsolatedSampler(_broker_fixture_sample))
        status, sibling_grant = ledger2.request(ResourceRequest("sibling", "a1", "hold", 2, 2, 1 << 20))
        self.assertEqual(status, "grant")
        out2 = self.root / "broker_busy"
        out2.mkdir()
        try:
            with ResourceBroker(ledger2, runtime_dir=self.root / "rb2") as broker:
                with mock.patch.dict(os.environ, broker.env_overlay("gap.tgsgapcloser:busy")):
                    # workers=2 -> part_threads = broker_cpus // 2; free_cpu = broker_cpus - 2
                    m2 = tgs.run_parts(self.real, argv, binding, out2, out2 / "m2.paf", 2, tgs.index_limit(argv), tgs.broker_runner())
        finally:
            ledger2.finished(sibling_grant.lease_id)
        self.assertEqual((out2 / "m2.paf").read_bytes(), serial.stdout)
        expected_part0 = max(broker_cpus // 2, broker_cpus - 2)
        self.assertEqual(int(tgs.option(m2["parts"][0]["argv"], "-t")), expected_part0)

    def test_serial_fallback_flags_and_scheduler_scopes(self):
        self._qualified()
        argv = ["-x", "asm20", "-I", "6k", "-f", "0.005", "-t", "8", str(self.target), str(self.query)]
        binding = dict(
            unit=dict(argv=argv, binary=str(self.real), binary_sha256=tgs.digest(self.real),
                      program="minimap2", stdout="tgs.fill.paf"),
            inputs={str(i): tgs.file_fact(Path(p))[0] for i, p in enumerate(argv[-2:])},
        )
        for flag in ("0", "1", "off", "false", "OFF", "FALSE"):
            with self.subTest(flag=flag):
                out = self.root / f"serial_{flag}"
                out.mkdir()
                with mock.patch.dict(os.environ, {"CGAT_TGS_PARALLEL_PARTS": flag}, clear=False):
                    self.assertIsNone(tgs.parallel_command(self.real, argv, binding, out, out / "m.paf", lambda: None))

        # Verify scheduler-scope memory headroom (cgroup v2 & JobProcSample) drives part_schedule cleanly.
        gib = 1 << 30
        from lgz_core.job_headroom import JobProcSample

        proc = self.root / "fake_proc"
        (proc / "self").mkdir(parents=True)
        (proc / "meminfo").write_text("MemTotal: 268435456 kB\nMemAvailable: 209715200 kB\n")
        (proc / "self/cgroup").write_text("0::/slurm/uid_500/job_99\n")
        (proc / "self/mountinfo").write_text("")
        sample = JobProcSample(time.monotonic(), 160 * gib, 120 * gib, 120 * gib, 200 * gib, 0, "/slurm/uid_500/job_99")
        with mock.patch("lgz_core.job_headroom.fast_job_sample", return_value=sample):
            avail = tgs.standalone_available_bytes(proc, {"SLURM_JOB_ID": "99", "SLURM_MEM_PER_NODE": "163840"})
        self.assertEqual(avail, 120 * gib)
        self.assertEqual(tgs.part_schedule(32, 20, tgs.auto_workers(32), available_bytes=avail, per_worker_bytes=35 * gib), (3, 32, 10))


@unittest.skipUnless(shutil.which("samtools"), "real samtools indexing required")
class Pillar2ReadSubtractionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "workspace"
        self.bin_dir = self.base / "fake_bin"
        self.bin_dir.mkdir()
        self.mm_counter = self.base / "mm_count.txt"
        _write_fake_readsub_minimap2(self.bin_dir, self.mm_counter)
        # 420 kb chromosome (> 200 kb ReadSubtraction floor) with 1 gap at [150_000, 150_100].
        rng = random.Random(2026)
        left = "".join(rng.choices("ACGT", k=150_000))
        right = "".join(rng.choices("ACGT", k=269_900))
        self.chr1_seq = left + ("N" * 100) + right
        self.interior_read = self.chr1_seq[280_000:280_200]
        self.gap_read = self.chr1_seq[149_850:150_000] + "ACGTACGT" + self.chr1_seq[150_100:150_250]
        self.groups, self.genome, _ = _build_multi_chr_workspace(
            self.root,
            {"chr1": self.chr1_seq},
            [("interior_r", self.interior_read), ("gap_r", self.gap_read)],
        )
        self.runtime = {"lock_sha256": fingerprint(load_lock())}
        self.real_run = subprocess.run

    def _run_tgs_stage(self, *, extra_env=None):
        seen_commands = []

        def fake_native_run(command, **kwargs):
            seen_commands.append(list(command))
            if Path(command[0]).name == "tgsgapcloser" or (len(command) > 1 and Path(command[1]).name == "tgsgapcloser"):
                scaff = Path(command[command.index("--scaff") + 1])
                out_dir = Path(command[command.index("--output") + 1]).parent
                recs = _read_fasta(scaff)
                first_name = next(iter(recs))
                _simulate_tgs_output(scaff, out_dir, {(first_name, 0): "ACGTACGT"})
                return 0, None
            return self.real_run(command, **kwargs).returncode, None

        env_updates = {"PATH": str(self.bin_dir) + os.pathsep + os.environ.get("PATH", ""), **(extra_env or {})}
        with (
            mock.patch.dict(os.environ, env_updates),
            mock.patch("refinement_native_checkpoint._run_native", side_effect=fake_native_run),
            mock.patch("refinement_native_checkpoint.launch", side_effect=lambda r, inv, *a: (inv.command, None)),
            mock.patch.object(native, "validate_runtime", return_value=self.runtime),
            mock.patch.object(ref_cache, "validate_runtime", return_value=self.runtime),
        ):
            result = native.stage_refinement(self.root, "tgsgapcloser", self.groups, 4)
        return result, seen_commands

    def test_tgs_reuses_existing_read_subtraction_cache_and_respects_off(self):
        # 1. Pre-populate ReadSubtraction cache (as DEGAP does in production).
        env_updates = {"PATH": str(self.bin_dir) + os.pathsep + os.environ.get("PATH", "")}
        with mock.patch.dict(os.environ, env_updates):
            layout = native.WorkspaceLayout.detect(self.root)
            prep = recipes.prepare_native_reads("degap", self.groups, native.shared_cache(layout), shared_degap=True)
            degap_sub = read_sub_mod.prepare_read_subtraction_for_conversions(
                prep["conversions"], self.genome, mode="auto", threads=4, policy={}, motif=None, edge=500, target_count=1,
            )
        self.assertEqual(int(self.mm_counter.read_text().strip()), 1)
        self.assertEqual(degap_sub["hifi"]["counts"]["subtracted"], 1)
        self.assertEqual(degap_sub["hifi"]["counts"]["retained"], 1)

        # 2. Run tgsgapcloser -> MUST get instant 0-duplicate-work cache hit on filtered_hifi.fa!
        result, cmds = self._run_tgs_stage()
        self.assertEqual(int(self.mm_counter.read_text().strip()), 1, "ReadSubtraction ran twice instead of reusing cache")
        tgs_cmd = cmds[0]
        reads_arg = tgs_cmd[tgs_cmd.index("--reads") + 1]
        self.assertEqual(Path(reads_arg).resolve(), Path(degap_sub["hifi"]["output_fasta"]).resolve())
        recipe = result["provenance"]["execution"]["recipe"]
        self.assertIn("read_subtraction", recipe)
        self.assertEqual(recipe["read_subtraction"]["hifi"]["mode"], "auto")
        self.assertEqual(recipe["read_subtraction"]["hifi"]["receipt_sha256"], degap_sub["hifi"]["receipt_sha256"])
        self.assertEqual(recipe["read_subtraction"]["hifi"]["output_fasta"], degap_sub["hifi"]["output_fasta"])
        # Original frozen raw reads selection remains intact and passes batch.attest_reads!
        frozen, _, _, manifests = batch.freeze_reads(self.groups, ("tgsgapcloser",))
        self.assertEqual(recipe["reads"][0]["path"], frozen["hifi"][0])
        batch.attest_reads(manifests["tgsgapcloser"], recipe)
        self.assertEqual(result["provenance"]["counts"]["closed"], 1)

        # 3. Explicit CGAT_DEGAP_READ_SUBTRACTION=off disables ReadSubtraction & bypasses auto cache!
        with mock.patch.dict(os.environ, {"CGAT_DEGAP_READ_SUBTRACTION": "off"}):
            with mock.patch.object(ref_cache, "validate_runtime", return_value=self.runtime):
                self.assertIsNone(ref_cache.find_completed(self.root, "tgsgapcloser", self.groups))
        off_res, off_cmds = self._run_tgs_stage(extra_env={"CGAT_DEGAP_READ_SUBTRACTION": "off"})
        off_reads = off_cmds[0][off_cmds[0].index("--reads") + 1]
        self.assertEqual(Path(off_reads).resolve(), Path(prep["conversions"]["hifi"]["fasta"]).resolve())
        self.assertNotIn("read_subtraction", off_res["provenance"]["execution"]["recipe"])

    def test_batch_prewarms_shared_read_subtraction_once_at_full_threads(self):
        observed_threads = []
        real_prep_sub = read_sub_mod.prepare_read_subtraction_for_conversions

        def spy_prep_sub(*args, **kwargs):
            observed_threads.append(kwargs.get("threads"))
            return real_prep_sub(*args, **kwargs)

        def fake_supervise(tmp_root, tools, threads, width, prepare, finish, verify, *, family, batch, intervals):
            # By the time supervise() starts parallel workers, subtracted cache MUST already exist!
            layout = native.WorkspaceLayout.detect(self.root)
            sub_files = list(native.shared_cache(layout).glob("*/subtracted/*/filtered_hifi.fa"))
            self.assertEqual(len(sub_files), 1, "batch did not pre-warm ReadSubtraction before supervise()")
            for tool in tools:
                attempt = "1" * 32 if tool == "degap" else "2" * 32
                prepare(tool, attempt)
                finish(tool, {"tool": tool, "run_id": attempt, "staging": str(self.root / tool),
                              "provenance": {"execution": {"recipe": {"reads": []}}}}, None, False)

        env_updates = {"PATH": str(self.bin_dir) + os.pathsep + os.environ.get("PATH", "")}
        with (
            mock.patch.dict(os.environ, env_updates),
            mock.patch.object(read_sub_mod, "prepare_read_subtraction_for_conversions", side_effect=spy_prep_sub),
            mock.patch.object(batch, "find_completed", return_value=None),
            mock.patch.object(batch, "sync_workspace", return_value={}),
            mock.patch.object(batch, "supervise", side_effect=fake_supervise),
            mock.patch.object(batch, "build_source_evidence", return_value=None),
            mock.patch.object(batch, "build_tool_report", return_value={"fixture": "report"}),
            mock.patch.object(batch, "render_overview", return_value={"fixture": "overview"}),
            mock.patch.object(batch, "bounded_affinity", side_effect=lambda t: mock.MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: None)),
        ):
            res = batch.execute_batch(self.root, self.groups, 8, tools="degap,tgsgapcloser", max_parallel_tools=2)
        self.assertEqual(res["exit_code"], 0)
        # Pre-warm ran ONCE at full batch threads=8 (NOT half-budget threads=4)!
        self.assertEqual(observed_threads, [8])
        self.assertEqual(int(self.mm_counter.read_text().strip()), 1)


@unittest.skipUnless(shutil.which("samtools"), "real samtools indexing required")
class Pillar3GapWindowLocalizationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "workspace"
        self.runtime = {"lock_sha256": fingerprint(load_lock())}
        self.real_run = subprocess.run

        rng = random.Random(4242)
        dna = lambda n: "".join(rng.choices("ACGT", k=n))
        # Multi-chromosome synthetic genome (flank=200 bp in fast test):
        # - chr_nogap: 2000 bp, 0 gaps -> MUST be skipped completely!
        # - chr_multi: 4000 bp, 3 gaps:
        #     gap 0 at [500, 600) and gap 1 at [850, 950) (250 bp apart < 2*200=400 -> MERGED into window 1 [300, 1150)!)
        #     gap 2 at [2800, 2900) (> 400 bp away -> SEPARATE window 2 [2600, 3100)!)
        # - chr_partial: 2000 bp, 1 gap at [900, 1000) -> window 3 [700, 1200) (partial fill -> withheld, LGZ kept!)
        self.chr_nogap = dna(2000)
        self.chr_multi = dna(500) + ("N" * 100) + dna(250) + ("N" * 100) + dna(1850) + ("N" * 100) + dna(1100)
        self.chr_partial = dna(900) + ("N" * 100) + dna(1000)
        self.chrom_seqs = {
            "chr_nogap": self.chr_nogap,
            "chr_multi": self.chr_multi,
            "chr_partial": self.chr_partial,
        }
        self.groups, self.genome, _ = _build_multi_chr_workspace(
            self.root, self.chrom_seqs, [("r1", dna(500))],
        )

    def test_end_to_end_windowed_tgs_verify_publish_report_cache_and_checkpoint_reuse(self):
        # Window 1 (chr_multi:[300,1150)) has 2 gaps: close gap 0 with "GATTACA", leave gap 1 UNCLOSED (None).
        # Window 2 (chr_multi:[2600,3100)) has 1 gap: close gap 0 with "CGTACGTACGTA".
        # Window 3 (chr_partial:[700,1200)) has 1 gap: partial fill "ACGT" + "N"*20 + "TGCA" -> withheld!
        fill_decisions = {
            ("cgat_tgs_w000001", 0): "GATTACA",
            ("cgat_tgs_w000001", 1): None,
            ("cgat_tgs_w000002", 0): "CGTACGTACGTA",
            ("cgat_tgs_w000003", 0): "ACGT" + ("N" * 20) + "TGCA",
        }
        native_calls = []

        def fake_run(command, **kwargs):
            native_calls.append(list(command))
            scaff = Path(command[command.index("--scaff") + 1])
            out_dir = Path(command[command.index("--output") + 1]).parent
            _simulate_tgs_output(scaff, out_dir, fill_decisions)
            return 0, None

        with (
            mock.patch.dict(os.environ, {"CGAT_TGS_WINDOW_FLANK_BP": "200"}),
            mock.patch("refinement_native_checkpoint._run_native", side_effect=fake_run),
            mock.patch("refinement_native_checkpoint.launch", side_effect=lambda r, inv, *a: (inv.command, None)),
            mock.patch.object(native, "validate_runtime", return_value=self.runtime),
            mock.patch.object(ref_cache, "validate_runtime", return_value=self.runtime),
        ):
            # First run fails during publication to verify native checkpoint reuse on retry!
            with mock.patch.object(native, "prepare_publication", side_effect=RuntimeError("simulated admission crash")):
                with self.assertRaisesRegex(RuntimeError, "simulated admission crash"):
                    native.stage_refinement(self.root, "tgsgapcloser", self.groups, 2, run_id="1" * 32)
            self.assertEqual(len(native_calls), 1)
            # Check localized baseline.fa sent to TGS!
            scaff_path = Path(native_calls[0][native_calls[0].index("--scaff") + 1])
            sent = _read_fasta(scaff_path)
            self.assertEqual(list(sent), ["cgat_tgs_w000001", "cgat_tgs_w000002", "cgat_tgs_w000003"])
            self.assertEqual(sent["cgat_tgs_w000001"], self.chr_multi[300:1150])
            self.assertEqual(sent["cgat_tgs_w000002"], self.chr_multi[2600:3100])
            self.assertEqual(sent["cgat_tgs_w000003"], self.chr_partial[700:1200])

            # Retry with different thread count -> MUST reuse completed windowed native checkpoint (0 new runs)!
            result = native.stage_refinement(self.root, "tgsgapcloser", self.groups, 8, run_id="2" * 32)
            self.assertEqual(len(native_calls), 1, "windowed TGS native checkpoint was not reused")

            execution = result["provenance"]["execution"]
            self.assertTrue(execution["native_reused"])
            self.assertTrue(execution["require_native_equality"])
            win_meta = execution["recipe"]["tgs_windows"]
            self.assertEqual(win_meta["skipped_chromosomes"], ["chr_nogap"])
            self.assertEqual(win_meta["flank_bp"], 200)
            self.assertEqual(win_meta["total_window_bp"], 850 + 500 + 500)
            self.assertEqual(win_meta["total_baseline_bp"], 8000)

            # Verify exact published assembly sequence across ALL 3 chromosomes!
            staged = Path(result["staging"])
            assembled = _read_fasta(staged / "assembly.fa")
            expected_multi = (
                self.chr_multi[:500]
                + "GATTACA"
                + self.chr_multi[600:2800]  # includes unclosed gap 1 Ns intact!
                + "CGTACGTACGTA"
                + self.chr_multi[2900:]
            )
            self.assertEqual(assembled["chr_nogap"], self.chr_nogap)
            self.assertEqual(assembled["chr_multi"], expected_multi)
            self.assertEqual(assembled["chr_partial"], self.chr_partial)  # partial fill withheld -> LGZ kept!

            # Verify provenance counts and trace_sources (pointing to real tgs.scaff_seqs window contigs).
            prov = result["provenance"]
            self.assertEqual(prov["counts"], {"closed": 2, "partial": 0, "unfilled": 2, "rejected": 0})
            self.assertEqual(prov["accepted_edit_count"], 2)
            trace_contigs = {row["contig"] for row in prov["trace_sources"]}
            self.assertIn("cgat_tgs_w000001", trace_contigs)
            self.assertIn("cgat_tgs_w000002", trace_contigs)

            # Verify portable report succeeds and verifies native_equals_accepted on non-withheld chromosomes!
            report = build_tool_report(self.root, result)
            summary = json.loads((Path(report["directory"]) / "summary.json").read_text())
            by_chr = {row["chromosome"]: row for row in summary["chromosomes"]}
            self.assertTrue(by_chr["chr_nogap"]["native_equals_accepted"])
            self.assertTrue(by_chr["chr_multi"]["native_equals_accepted"])
            self.assertFalse(by_chr["chr_partial"]["native_equals_accepted"])

            # Verify refinement_cache.find_completed hits cleanly for windowed publication!
            cached = ref_cache.find_completed(self.root, "tgsgapcloser", self.groups)
            self.assertIsNotNone(cached)
            self.assertEqual(cached["run_id"], "2" * 32)

        # Explicit CGAT_TGS_WINDOW_FLANK_BP=0 disables windowing & bypasses windowed cache!
        with (
            mock.patch.dict(os.environ, {"CGAT_TGS_WINDOW_FLANK_BP": "0"}),
            mock.patch("refinement_native_checkpoint._run_native", side_effect=fake_run),
            mock.patch("refinement_native_checkpoint.launch", side_effect=lambda r, inv, *a: (inv.command, None)),
            mock.patch.object(native, "validate_runtime", return_value=self.runtime),
            mock.patch.object(ref_cache, "validate_runtime", return_value=self.runtime),
        ):
            self.assertIsNone(ref_cache.find_completed(self.root, "tgsgapcloser", self.groups))
            fill_decisions.update({("chr_multi", 0): "GATTACA", ("chr_multi", 1): None, ("chr_multi", 2): "CGTACGTACGTA"})
            unwin = native.stage_refinement(self.root, "tgsgapcloser", self.groups, 2, run_id="3" * 32)
            self.assertEqual(len(native_calls), 2)
            self.assertEqual(Path(native_calls[1][native_calls[1].index("--scaff") + 1]).resolve(), self.genome.resolve())
            self.assertNotIn("tgs_windows", unwin["provenance"]["execution"]["recipe"])
            self.assertEqual(_read_fasta(Path(unwin["staging"]) / "assembly.fa")["chr_multi"], expected_multi)

    def test_default_500kb_windowing_activates_on_large_multi_chr_and_falls_back_on_small_genome(self):
        # 1. Small genome (<= 2*500kb, all bases covered): falls back transparently to non-windowed!
        small_root = self.root.parent / "small_ws"
        s_groups, s_genome, _ = _build_multi_chr_workspace(
            small_root, {"chr1": "ACGT" * 250 + ("N" * 100) + "TGCA" * 250}, [("r1", "ACGT" * 20)],
        )
        small_cmds = []

        def small_run(command, **kwargs):
            small_cmds.append(list(command))
            scaff = Path(command[command.index("--scaff") + 1])
            out_dir = Path(command[command.index("--output") + 1]).parent
            _simulate_tgs_output(scaff, out_dir, {("chr1", 0): "AAAAAA"})
            return 0, None

        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch("refinement_native_checkpoint._run_native", side_effect=small_run),
            mock.patch("refinement_native_checkpoint.launch", side_effect=lambda r, inv, *a: (inv.command, None)),
            mock.patch.object(native, "validate_runtime", return_value=self.runtime),
        ):
            os.environ.pop("CGAT_TGS_WINDOW_FLANK_BP", None)
            s_res = native.stage_refinement(small_root, "tgsgapcloser", s_groups, 2)
        self.assertEqual(Path(small_cmds[0][small_cmds[0].index("--scaff") + 1]).resolve(), s_genome.resolve())
        self.assertNotIn("tgs_windows", s_res["provenance"]["execution"]["recipe"])
        self.assertEqual(s_res["provenance"]["counts"]["closed"], 1)

        # 2. Default 500 kb flank on a 1.3 Mb gap-bearing chr + 300 kb 0-gap chr -> activates automatically!
        big_root = self.root.parent / "big_ws"
        # Use CGAT_DEGAP_READ_SUBTRACTION=off so this test focuses purely on default 500 kb windowing.
        chr_a = ("A" * 650_000) + ("N" * 100) + ("C" * 650_000)  # 1,300,100 bp -> window [150_000, 1_150_100) = 1,000,100 bp
        chr_b = "G" * 300_000  # 0 gaps -> skipped!
        b_groups, _, _ = _build_multi_chr_workspace(big_root, {"chrA": chr_a, "chrB": chr_b}, [("r1", "ACGT" * 20)])
        big_cmds = []

        def big_run(command, **kwargs):
            big_cmds.append(list(command))
            scaff = Path(command[command.index("--scaff") + 1])
            out_dir = Path(command[command.index("--output") + 1]).parent
            _simulate_tgs_output(scaff, out_dir, {("cgat_tgs_w000001", 0): "TTTTTT"})
            return 0, None

        with (
            mock.patch.dict(os.environ, {"CGAT_DEGAP_READ_SUBTRACTION": "off"}),
            mock.patch("refinement_native_checkpoint._run_native", side_effect=big_run),
            mock.patch("refinement_native_checkpoint.launch", side_effect=lambda r, inv, *a: (inv.command, None)),
            mock.patch.object(native, "validate_runtime", return_value=self.runtime),
        ):
            os.environ.pop("CGAT_TGS_WINDOW_FLANK_BP", None)
            b_res = native.stage_refinement(big_root, "tgsgapcloser", b_groups, 2)
        win_meta = b_res["provenance"]["execution"]["recipe"]["tgs_windows"]
        self.assertEqual(win_meta["flank_bp"], 500_000)
        self.assertEqual(win_meta["skipped_chromosomes"], ["chrB"])
        self.assertEqual(len(win_meta["windows"]), 1)
        self.assertEqual((win_meta["windows"][0]["start"], win_meta["windows"][0]["end"]), (150_000, 1_150_100))
        self.assertTrue(b_res["provenance"]["execution"]["require_native_equality"])
        self.assertEqual(b_res["provenance"]["counts"]["closed"], 1)

    def test_compat_adapter_shas_preserve_pre_speedup_live_caches(self):
        expected = {
            "refinement_read_subtraction.py": "5b84e851073f9130b54517ddab31a5317946af7227b0e62bab591326065b948d",
            "refinement_tgs_units.py": "21e611b504c175c3a5b5bacd88033a800359d0d444a2df97a3366bcb6ed6eebc",
            "refinement_recipes.py": "dc2af1392814d1dd881c3863bb1d9e44514efcb9a97f88d6e0598369cb4ccaef",
            "refinement_native.py": "5eb25680e26e610e43029fbdb69423fc5fd940e6acfe339a24497ce878200bd1",
            "refinement_native_formats.py": "4e8acf285832e21a2b571e1b50377d98207722ba0376bc857d6f6afc2f4feb61",
        }
        for filename, sha in expected.items():
            self.assertIn(sha, ref_cache._COMPAT_ADAPTER_SHAS.get(filename, ()), filename)

    def test_windowed_tgs_detects_tampered_window_trace_and_bad_flank_env(self):
        with mock.patch.dict(os.environ, {"CGAT_TGS_WINDOW_FLANK_BP": "-5"}):
            with self.assertRaises(formats.TraceError):
                formats.tgs_window_flank_bp()
        with mock.patch.dict(os.environ, {"CGAT_TGS_WINDOW_FLANK_BP": "abc"}):
            with self.assertRaises(formats.TraceError):
                formats.tgs_window_flank_bp()

        # Verify tampering tgs.scaff_seqs breaks verify_trace strictly (never weakened!).
        def bad_run(command, **kwargs):
            scaff = Path(command[command.index("--scaff") + 1])
            out_dir = Path(command[command.index("--output") + 1]).parent
            _simulate_tgs_output(scaff, out_dir, {("cgat_tgs_w000001", 0): "GATTACA"})
            # Corrupt one base in tgs.scaff_seqs while keeping lengths identical.
            p = out_dir / "tgs.scaff_seqs"
            text = p.read_text(encoding="utf-8").replace("GATTACA", "CCCCCCC", 1)
            p.write_text(text, encoding="utf-8")
            return 0, None

        with (
            mock.patch.dict(os.environ, {"CGAT_TGS_WINDOW_FLANK_BP": "200"}),
            mock.patch("refinement_native_checkpoint._run_native", side_effect=bad_run),
            mock.patch("refinement_native_checkpoint.launch", side_effect=lambda r, inv, *a: (inv.command, None)),
            mock.patch.object(native, "validate_runtime", return_value=self.runtime),
        ):
            with self.assertRaisesRegex(formats.TraceError, "does not reconstruct"):
                native.stage_refinement(self.root, "tgsgapcloser", self.groups, 2, run_id="9" * 32)

    def test_pillar2_and_pillar3_combined_read_subtraction_and_gap_windows(self):
        # 420 kb gap-bearing chr1 + 300 kb 0-gap chr2 -> BOTH ReadSubtraction (auto, against full q3.fa)
        # AND default 500 kb gap-window localization (skipping chr2) activate simultaneously!
        combo_root = self.root.parent / "combo_ws"
        bin_dir = self.root.parent / "combo_bin"
        bin_dir.mkdir()
        counter = self.root.parent / "combo_mm.txt"
        _write_fake_readsub_minimap2(bin_dir, counter)
        rng = random.Random(9090)
        chr1 = "".join(rng.choices("ACGT", k=150_000)) + ("N" * 100) + "".join(rng.choices("ACGT", k=269_900))
        chr2 = "".join(rng.choices("ACGT", k=300_000))
        interior_r = chr1[280_000:280_200]
        gap_r = chr1[149_850:150_000] + "TTTTAAAA" + chr1[150_100:150_250]
        groups, genome, _ = _build_multi_chr_workspace(
            combo_root, {"chr1": chr1, "chr2": chr2}, [("int_r", interior_r), ("gap_r", gap_r)],
        )
        # Pre-populate DEGAP ReadSubtraction cache on full q3.fa.
        env_updates = {"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")}
        with mock.patch.dict(os.environ, env_updates):
            layout = native.WorkspaceLayout.detect(combo_root)
            prep = recipes.prepare_native_reads("degap", groups, native.shared_cache(layout), shared_degap=True)
            degap_sub = read_sub_mod.prepare_read_subtraction_for_conversions(
                prep["conversions"], genome, mode="auto", threads=4, policy={}, motif=None, edge=500, target_count=1,
            )
        self.assertEqual(int(counter.read_text().strip()), 1)

        seen = []

        def fake_run(command, **kwargs):
            seen.append(list(command))
            scaff = Path(command[command.index("--scaff") + 1])
            out_dir = Path(command[command.index("--output") + 1]).parent
            _simulate_tgs_output(scaff, out_dir, {("cgat_tgs_w000001", 0): "TTTTAAAA"})
            return 0, None

        with (
            mock.patch.dict(os.environ, env_updates),
            mock.patch("refinement_native_checkpoint._run_native", side_effect=fake_run),
            mock.patch("refinement_native_checkpoint.launch", side_effect=lambda r, inv, *a: (inv.command, None)),
            mock.patch.object(native, "validate_runtime", return_value=self.runtime),
            mock.patch.object(ref_cache, "validate_runtime", return_value=self.runtime),
        ):
            os.environ.pop("CGAT_TGS_WINDOW_FLANK_BP", None)
            res = native.stage_refinement(combo_root, "tgsgapcloser", groups, 4)

        # 0 duplicate ReadSubtraction runs; TGS received subtracted reads + localized windows!
        self.assertEqual(int(counter.read_text().strip()), 1)
        cmd = seen[0]
        self.assertEqual(Path(cmd[cmd.index("--reads") + 1]).resolve(), Path(degap_sub["hifi"]["output_fasta"]).resolve())
        sent_scaff = _read_fasta(Path(cmd[cmd.index("--scaff") + 1]))
        self.assertEqual(list(sent_scaff), ["cgat_tgs_w000001"])
        recipe = res["provenance"]["execution"]["recipe"]
        self.assertEqual(recipe["tgs_windows"]["skipped_chromosomes"], ["chr2"])
        self.assertEqual(recipe["read_subtraction"]["hifi"]["receipt_sha256"], degap_sub["hifi"]["receipt_sha256"])
        self.assertTrue(res["provenance"]["execution"]["require_native_equality"])
        self.assertEqual(res["provenance"]["counts"]["closed"], 1)
        assembled = _read_fasta(Path(res["staging"]) / "assembly.fa")
        self.assertEqual(assembled["chr2"], chr2)
        self.assertEqual(assembled["chr1"], chr1[:150_000] + "TTTTAAAA" + chr1[150_100:])

    @unittest.skipUnless(shutil.which("minimap2") and shutil.which("zip"), "delivery validation requires minimap2 and zip")
    def test_windowed_tgs_end_to_end_source_evidence_report_and_delivery_validation(self):
        from refinement_bundle_fixture import _populate_initial
        from refinement_delivery import build_delivery, validate_delivery
        from refinement_source_evidence import build as build_source_evidence

        deliv_root = self.root.parent / "deliv_ws"
        layout = initialize_workspace(deliv_root)
        _populate_initial(deliv_root, layout)
        reads = deliv_root / "hifi.fa"
        reads.write_text(">r1\nACGTACGTACGT\n", encoding="utf-8")
        groups = {"hifi": [str(reads)], "ont": []}

        def fake_run(command, **kwargs):
            scaff = Path(command[command.index("--scaff") + 1])
            out_dir = Path(command[command.index("--output") + 1]).parent
            recs = _read_fasta(scaff)
            _simulate_tgs_output(scaff, out_dir, {(next(iter(recs)), 0): "GTTTAC"})
            return 0, None

        with (
            mock.patch.dict(os.environ, {"CGAT_TGS_WINDOW_FLANK_BP": "20"}),
            mock.patch("refinement_native_checkpoint._run_native", side_effect=fake_run),
            mock.patch("refinement_native_checkpoint.launch", side_effect=lambda r, inv, *a: (inv.command, None)),
            mock.patch.object(native, "validate_runtime", return_value=self.runtime),
        ):
            result = native.stage_refinement(deliv_root, "tgsgapcloser", groups, 2)
        self.assertIn("tgs_windows", result["provenance"]["execution"]["recipe"])
        self.assertTrue(result["provenance"]["execution"]["require_native_equality"])
        self.assertEqual(result["provenance"]["counts"]["closed"], 1)
        result["source_evidence"] = build_source_evidence(deliv_root, result, 2)
        report = build_tool_report(deliv_root, result)
        delivery = build_delivery(deliv_root, result, report)
        proof = validate_delivery(delivery, Path(result["staging"]))
        self.assertEqual(proof["tool"], "tgsgapcloser")
        self.assertEqual(proof["run_id"], result["run_id"])
        self.assertEqual(proof["modes"], ["full", "light"])


if __name__ == "__main__":
    unittest.main()
