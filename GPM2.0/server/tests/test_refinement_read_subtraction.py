"""Track 4B unit tests: DEGAP f53eb6c sync, capability-driven parts, ReadSubtraction cache & Step3->Step4 reuse."""
from __future__ import annotations

import csv
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

SERVER = Path(__file__).resolve().parents[1]
TOOLS = SERVER / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import post_lgz_telseeker as telseeker
import refinement_degap_units as degap_units
import refinement_presets as presets
import refinement_read_subtraction as read_sub_mod
import refinement_reads
import refinement_recipes as recipes
import telomere_alignment_cache as align_cache
import telomere_recipes
from refinement_path import PathError
from refinement_tools import ToolError, fingerprint, load_lock
from run_orchestration import sha256_file
from workspace_layout import initialize_workspace

EXPECTED_REVISION = "af4172a1e9fb3478cdff923b3ffee41b0efeb481"


def _write_fake_seqkit(bin_dir: Path) -> Path:
    """Tiny deterministic seqkit stats stub for small synthetic FASTA inputs."""
    script = bin_dir / "seqkit"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if not args or args[0] != 'stats':\n"
        "    sys.exit(2)\n"
        "fa = pathlib.Path([a for a in args[1:] if not a.startswith('-')][0])\n"
        "lens, cur = [], 0\n"
        "seen = False\n"
        "for line in fa.read_text().splitlines():\n"
        "    if line.startswith('>'):\n"
        "        if seen: lens.append(cur)\n"
        "        seen = True; cur = 0\n"
        "    elif line.strip():\n"
        "        cur += len(line.strip())\n"
        "if seen: lens.append(cur)\n"
        "tot = sum(lens)\n"
        "avg = tot / len(lens) if lens else 0\n"
        "print('file\\tformat\\ttype\\tnum_seqs\\tsum_len\\tmin_len\\tavg_len\\tmax_len')\n"
        "print(f'{fa}\\tFASTA\\tDNA\\t{len(lens)}\\t{tot}\\t{min(lens) if lens else 0}\\t{avg:.1f}\\t{max(lens) if lens else 0}')\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _write_fake_minimap2(bin_dir: Path, counter_file: Path) -> Path:
    """Tiny deterministic minimap2 stub emitting valid single-part stderr + PAF (zero heavy I/O)."""
    script = bin_dir / "minimap2"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if '--version' in args:\n"
        "    print('2.28-r1209')\n"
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
        "print(f'[M::mm_idx_gen::0.001*1.00] collected minimizers', file=sys.stderr)\n"
        "print(f'[M::mm_idx_gen::0.001*1.00] sorted minimizers', file=sys.stderr)\n"
        "print(f'[M::main::0.001*1.00] loaded/built the index for {len(refs)} target sequence(s)', file=sys.stderr)\n"
        "print(f'[M::mm_mapopt_update::0.001*1.00] mid_occ = 50', file=sys.stderr)\n"
        "print(f'[M::mm_idx_stat] kmer size: 15; skip: 10; is_hpc: 0; #seq: {len(refs)}', file=sys.stderr)\n"
        "print(f'[M::mm_idx_stat::0.001*1.00] distinct minimizers: 100; total length: {total_bp}', file=sys.stderr)\n"
        "rname, rseq = refs[0]\n"
        "rlen = len(rseq)\n"
        "# Map reads whose sequence occurs in ref cleanly; emit high-confidence interior alignments.\n"
        "for qname, qseq in reads:\n"
        "    pos = rseq.find(qseq)\n"
        "    if pos >= 0:\n"
        "        ql = len(qseq)\n"
        "        print(f'{qname}\\t{ql}\\t0\\t{ql}\\t+\\t{rname}\\t{rlen}\\t{pos}\\t{pos+ql}\\t{ql}\\t{ql}\\t60\\ttp:A:P\\ts1:i:5000\\ts2:i:100\\tdv:f:0.001')\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


class DegapSyncTests(unittest.TestCase):
    def test_degap_core_source_json_matches_f53eb6c_and_contracts(self):
        core = TOOLS / "degap_core"
        source = json.loads((core / "SOURCE.json").read_text())
        self.assertEqual(source["revision"], EXPECTED_REVISION)
        self.assertEqual(degap_units.ENGINE_REVISION, EXPECTED_REVISION)
        self.assertIn("bin/ReadStore.py", source["files"])
        self.assertIn("bin/ReadSubtraction.py", source["files"])
        for rel, expected in source["files"].items():
            path = core / rel
            self.assertTrue(path.is_file(), rel)
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), expected, rel)
        submodule_bin = SERVER.parents[1] / "DEGAP2.0" / "bin"
        if submodule_bin.is_dir():
            sub_files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in submodule_bin.glob("*.py")}
            core_files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (core / "bin").glob("*.py")}
            self.assertEqual(sub_files, core_files)
        source_sha = hashlib.sha256((core / "SOURCE.json").read_bytes()).hexdigest()
        ref_lock = json.loads((SERVER / "contracts/refinement-tools.lock.json").read_text())
        tel_lock = json.loads((SERVER / "contracts/telomere-tools.lock.json").read_text())
        rep_lock = json.loads((SERVER / "contracts/refinement-native-reports.lock.json").read_text())
        legacy = json.loads((SERVER / "contracts/legacy_lgz_engines.json").read_text())["current_degap_core"]
        self.assertEqual(ref_lock["tools"]["degap"]["revision"], EXPECTED_REVISION)
        self.assertEqual(ref_lock["tools"]["degap"]["manifest_sha256"], source_sha)
        self.assertEqual(tel_lock["tools"]["degap"]["revision"], EXPECTED_REVISION)
        self.assertEqual(tel_lock["tools"]["degap"]["source"]["sha256"], source_sha)
        self.assertEqual(rep_lock["degap_revision"], EXPECTED_REVISION)
        self.assertEqual(legacy["revision"], EXPECTED_REVISION)
        self.assertEqual(legacy["files_sha256"]["tools/degap_core/SOURCE.json"], source_sha)


class CapabilityDrivenPartsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.raw = self.base / "hifi.fa"
        self.raw.write_text(">r1\n" + "ACGT" * 50 + "\n")
        self.groups = {"hifi": [str(self.raw)], "ont": []}
        self.cache = self.base / "cache"
        self.lock = load_lock()
        self.runtime = {"lock_sha256": fingerprint(self.lock)}

    def test_zero_split_for_teloclip_telocomp_telseeker_and_autogapfiller_auto(self):
        with mock.patch.object(refinement_reads, "prepare_degap_parts", side_effect=AssertionError("seqkit split must not run")):
            for tool in ("teloclip", "telocomp"):
                prep = recipes.prepare_native_reads(tool, self.groups, self.cache)
                self.assertIn("hifi", prep["conversions"])
                self.assertNotIn("parts", prep["conversions"]["hifi"])
                fasta = Path(prep["conversions"]["hifi"]["fasta"])
                self.assertFalse((fasta.parent / "degap-parts-v1").exists())

            degap_prep = recipes.prepare_native_reads("degap", self.groups, self.cache, shared_degap=True)
            self.assertNotIn("parts", degap_prep["conversions"]["hifi"])
            fasta = Path(degap_prep["conversions"]["hifi"]["fasta"])
            self.assertFalse((fasta.parent / "degap-parts-v1").exists())

            # AutoGapfiller under default kmer_mode=auto (<=40 GiB) passes NO --prepared-hifi-parts
            inv_auto = recipes.make_invocation(
                "degap",
                self.base / "genome.fa",
                self.groups,
                self.base / "native_auto",
                4,
                runtime=self.runtime,
                lock=self.lock,
                shared_degap=degap_prep["conversions"],
            )
            self.assertIn("--prepared-hifi-fasta", inv_auto.command)
            self.assertIn("--prepared-hifi-manifest", inv_auto.command)
            self.assertNotIn("--prepared-hifi-parts", inv_auto.command)
            self.assertEqual(inv_auto.command[inv_auto.command.index("--kmer-mode") + 1], "auto")

            # TelSeeker invocation passes NO --prepared-hifi-parts even if conversion dict has legacy 'parts'
            ws = self.base / "ws"
            initialize_workspace(ws)
            out = self.base / "tel_out"
            out.mkdir()
            legacy_prep = {
                "prepared": {"hifi": [str(self.raw)]},
                "conversions": {"hifi": {**degap_prep["conversions"]["hifi"], "parts": str(self.base / "legacy_parts")}},
            }
            cmd, _, _ = telseeker.invocation(ws, out, self.base / "genome.fa", "TTTAGGG", legacy_prep, 1, 8, 1, 1)
            self.assertIn("--prepared-hifi-fasta", cmd)
            self.assertIn("--prepared-hifi-manifest", cmd)
            self.assertNotIn("--prepared-hifi-parts", cmd)

    def test_telomere_recipes_does_not_pass_degap_for_teloclip_or_telocomp(self):
        ws = self.base / "ws_tel"
        layout = initialize_workspace(ws, job_outputs=True, project_delivery=True)
        parent_fa = self.base / "parent.fa"
        parent_fa.write_text(">chr1\n" + "A" * 500 + "\n")
        parent = mock.MagicMock(path=parent_fa, records={"chr1": (0, 500, "chr1")})
        census = {"motif": "TTTAGGG", "targets": ["chr1.R"]}
        for tool in ("teloclip", "telocomp"):
            job = self.base / f"job_{tool}"
            job.mkdir()
            calls = []
            def stop_after_prep(called_tool, groups, cache_root, **kw):
                calls.append((called_tool, kw))
                raise RuntimeError("stop-test")
            with (
                mock.patch.object(telomere_recipes, "resolve", return_value={"tool": tool}),
                mock.patch.object(telomere_recipes, "load_lock", return_value={"tools": {tool: {"recipe": "r"}}}),
                mock.patch.object(telomere_recipes, "runtime_path", return_value=self.base),
                mock.patch.object(telomere_recipes, "prepare_native_reads", side_effect=stop_after_prep),
            ):
                with self.assertRaisesRegex(RuntimeError, "stop-test"):
                    telomere_recipes.execute(tool, layout, job, parent, census, self.groups, 4)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], tool)
            self.assertNotIn("shared_degap", calls[0][1])

    def test_legacy_kmer_mode_on_passes_parts_and_attestation_stays_fail_closed(self):
        prep = recipes.prepare_native_reads("degap", self.groups, self.cache, shared_degap=True)
        conv = prep["conversions"]["hifi"]
        fasta = Path(conv["fasta"])
        parts_dir = fasta.parent / "degap-parts-v1"
        parts_dir.mkdir()
        chunk = parts_dir / "chunk-00000001.fa"
        chunk.write_bytes(fasta.read_bytes())
        conv_with_parts = {**conv, "parts": str(parts_dir)}

        # Legacy kmer_mode=on automatically includes --prepared-hifi-parts
        legacy_params = {**presets.defaults(include_env=False), "kmer_mode": "on"}
        inv_on = recipes.make_invocation(
            "degap",
            self.base / "genome.fa",
            self.groups,
            self.base / "native_on",
            4,
            runtime=self.runtime,
            lock=self.lock,
            degap_parameters=legacy_params,
            shared_degap={"hifi": conv_with_parts},
        )
        self.assertEqual(inv_on.command[inv_on.command.index("--kmer-mode") + 1], "on")
        self.assertEqual(inv_on.command[inv_on.command.index("--prepared-hifi-parts") + 1], str(parts_dir))

        # Attestation in refinement_degap_units.input_binding:
        ws = self.base / "ws_attest"
        initialize_workspace(ws)
        native = ws / "04_refinement/01_degap/03_native" / ("1" * 32)
        prep_dir = native / "01.reads_preprocessor"
        (prep_dir / "processed_reads").mkdir(parents=True)
        (prep_dir / "processed_reads" / "hifi_reads.fa").symlink_to(fasta)
        (prep_dir / "processed_reads" / "hifi_reads.fa.fai").symlink_to(Path(str(fasta) + ".fai"))
        job_dir = native / "03.gap_filling" / "chr1.1.bidirectional"
        job_dir.mkdir(parents=True)
        (job_dir / "processed_reads").symlink_to(prep_dir / "processed_reads")
        (job_dir / "seqleft.fasta").write_text(">left\nAAAA\n")
        (job_dir / "seqright.fasta").write_text(">right\nCCCC\n")
        (job_dir / "run.sh").write_text(
            f"python DEGAP.py --mode gapfiller --out {job_dir} "
            f"--seqleft {job_dir}/seqleft.fasta --seqright {job_dir}/seqright.fasta\n"
        )
        job = {"job_name": "chr1.1.bidirectional", "job_dir": str(job_dir), "direction": "bidirectional"}
        manifest = fasta.parent / "conversion.json"
        sealed = {
            str(fasta): sha256_file(fasta),
            str(Path(str(fasta) + ".fai")): sha256_file(Path(str(fasta) + ".fai")),
            str(manifest): sha256_file(manifest),
            str(chunk): sha256_file(chunk),
        }
        req_no_parts = {
            "command": [
                "python", "AutoGapfiller.py",
                "--prepared-hifi-fasta", str(fasta),
                "--prepared-hifi-manifest", str(manifest),
            ],
            "session": {"native_binding": {"native_inputs": sealed}},
        }
        # 1. Valid zero-split attestation passes
        _, _, facts, _ = degap_units.input_binding(ws, native, job, req_no_parts)
        self.assertIn("shared/" + str(fasta), facts)
        self.assertIn("shared/" + str(manifest), facts)

        # 2. Unsealed manifest fails closed
        req_unsealed_manifest = {
            "command": req_no_parts["command"],
            "session": {"native_binding": {"native_inputs": {k: v for k, v in sealed.items() if k != str(manifest)}}},
        }
        with self.assertRaisesRegex(PathError, "Unsealed DEGAP shared reads manifest"):
            degap_units.input_binding(ws, native, job, req_unsealed_manifest)

        # 3. Sneaky unsealed symlink hifi_reads_part when --prepared-hifi-parts is absent MUST FAIL CLOSED
        (prep_dir / "hifi_reads_part").symlink_to(parts_dir)
        (job_dir / "hifi_reads_part").symlink_to(prep_dir / "hifi_reads_part")
        with self.assertRaisesRegex(PathError, "symlink"):
            degap_units.input_binding(ws, native, job, req_no_parts)

        # 4. Same symlink succeeds ONLY when --prepared-hifi-parts is explicitly sealed in launch command
        req_with_parts = {
            "command": [*req_no_parts["command"], "--prepared-hifi-parts", str(parts_dir)],
            "session": {"native_binding": {"native_inputs": sealed}},
        }
        _, _, facts_parts, _ = degap_units.input_binding(ws, native, job, req_with_parts)
        self.assertIn("shared/" + str(chunk), facts_parts)

        # 5. N4: symlinked parts target directory in command MUST FAIL CLOSED
        linked_parts = self.base / "linked_parts"
        linked_parts.symlink_to(parts_dir)
        (prep_dir / "hifi_reads_part").unlink()
        (prep_dir / "hifi_reads_part").symlink_to(linked_parts)
        req_symlinked_target = {
            "command": [*req_no_parts["command"], "--prepared-hifi-parts", str(linked_parts)],
            "session": {"native_binding": {"native_inputs": sealed}},
        }
        with self.assertRaisesRegex(PathError, "differs from native launch"):
            degap_units.input_binding(ws, native, job, req_symlinked_target)

    def test_n1_telseeker_reuses_shared_parts_when_kmer_parts_required(self):
        ws = self.base / "ws_n1"
        initialize_workspace(ws)
        out = self.base / "tel_n1"
        out.mkdir()
        prep = recipes.prepare_native_reads("degap", self.groups, self.cache, shared_degap=True)
        conv = prep["conversions"]["hifi"]
        fasta = Path(conv["fasta"])
        parts_dir = fasta.parent / "degap-parts-v1"
        parts_dir.mkdir()
        (parts_dir / "chunk-00000001.fa").write_bytes(fasta.read_bytes())
        prepared_with_parts = {
            "prepared": {"hifi": [str(self.raw)]},
            "conversions": {"hifi": {**conv, "parts": str(parts_dir)}},
        }
        # Default kmer_mode=auto with small pool (<=40 GiB) -> NO --prepared-hifi-parts
        cmd_auto_small, _, _ = telseeker.invocation(
            ws, out, self.base / "genome.fa", "TTTAGGG", prepared_with_parts, 1, 8, 1, 1,
            degap_parameters=presets.defaults(include_env=False),
        )
        self.assertNotIn("--prepared-hifi-parts", cmd_auto_small)
        # kmer_mode=on -> passes shared --prepared-hifi-parts
        cmd_on, _, _ = telseeker.invocation(
            ws, out, self.base / "genome.fa", "TTTAGGG", prepared_with_parts, 1, 8, 1, 1,
            degap_parameters={**presets.defaults(include_env=False), "kmer_mode": "on"},
        )
        self.assertEqual(cmd_on[cmd_on.index("--prepared-hifi-parts") + 1], str(parts_dir))
        # kmer_mode=auto with pool > kmer_auto_max_gb (simulated via 0.0 GiB threshold) -> passes shared parts
        cmd_auto_large, _, _ = telseeker.invocation(
            ws, out, self.base / "genome.fa", "TTTAGGG", prepared_with_parts, 1, 8, 1, 1,
            degap_parameters={**presets.defaults(include_env=False), "kmer_mode": "auto", "kmer_auto_max_gb": 0.0},
        )
        self.assertEqual(cmd_auto_large[cmd_auto_large.index("--prepared-hifi-parts") + 1], str(parts_dir))
        # read_subtraction=auto -> NEVER passes parent parts even when pool > threshold
        fake_sub = {
            "hifi": {
                "mode": "auto",
                "output_fasta": str(fasta),
                "receipt_path": str(fasta.parent / "read-subtraction.json"),
                "receipt_sha256": "a" * 64,
                "baseline_fasta": str(self.base / "genome.fa"),
                "baseline_sha256": "b" * 64,
                "motif": "TTTAGGG",
                "reused_from_step3": False,
            }
        }
        (self.base / "genome.fa").write_text(">chr1\nACGT\n")
        cmd_sub_auto, _, _ = telseeker.invocation(
            ws, out, self.base / "genome.fa", "TTTAGGG", prepared_with_parts, 1, 8, 1, 1,
            degap_parameters={**presets.defaults(include_env=False), "kmer_mode": "on", "read_subtraction": "auto"},
            read_subtraction=fake_sub,
        )
        self.assertNotIn("--prepared-hifi-parts", cmd_sub_auto)


class SharedReadSubtractionAndReuseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir()
        self.counter = self.base / "minimap2_calls.txt"
        _write_fake_minimap2(self.bin_dir, self.counter)

        # Build a 250 kb chromosome with an interior 100 bp gap at [120000, 120100]
        # so the interior region at [150000, 150200] is far from both ends and the gap (>20 kb away).
        # Use min_gap_dist=10000 via options? Remember ReadSubtraction floor is 100000 for hifi!
        # So make a 500 kb chromosome:
        #   - left end [0, 150000]
        #   - interior gap at [150000, 150100] (100 Ns)
        #   - safe interior at [300000, 300120] (149.9 kb from gap, 199.9 kb from right end! > 100 kb + 50 kb!)
        # Wait: ReadSubtraction dist = max(100000, seed_len + edge + 50000 + read_len)
        # For a 120 bp read, seed_len = 220, edge = 500 -> dist = 100000!
        # Let's make chr1 length = 420,000 bp (420 KB — tiny in RAM/disk!) with:
        #   - gap at [150000, 150100]
        #   - interior read at [280000, 280120] (129.9 kb from gap, 139.9 kb from right end -> safely > 100 kb!)
        #   - gap-adjacent read at [149800, 149920] (within 200 bp of gap -> MUST be retained!)
        #   - telomere-motif interior read at [290000, 290120] (contains TTTAGGG*2 -> MUST be retained when motif=TTTAGGG!)
        #   - unmapped read (not in ref -> MUST be retained!)
        rng_block = "ACGTTGCAATGCCGTACGTAGCTAGCTA" * 15000  # 420,000 bp
        left_part = rng_block[:150000]
        gap_part = "N" * 100
        mid_part = rng_block[150100:290000]
        telo_embed = "TTTAGGGTTTAGGG" + "GCTAGCTAGCTA" * 8 + "ACGTACGTAC"  # 120 bp containing tandem TTTAGGG
        tail_part = rng_block[290000 + len(telo_embed):420000]
        self.chr_seq = left_part + gap_part + mid_part + telo_embed + tail_part
        self.assertEqual(len(self.chr_seq), 420000)

        # Unique marker for interior read so str.find hits exact offset 280000
        self.interior_seq = "CGTACGATCGATCGATCGAT" * 6  # 120 bp
        self.chr_seq = self.chr_seq[:280000] + self.interior_seq + self.chr_seq[280120:]
        self.gap_adj_seq = "TAGCTAGCTAGCATGCATGC" * 6  # 120 bp
        self.chr_seq = self.chr_seq[:149800] + self.gap_adj_seq + self.chr_seq[149920:]
        self.telo_seq = telo_embed
        self.unmapped_seq = "AAAAAAAAAACCCCCCCCCC" * 6  # 120 bp

        self.b3 = self.base / "b3.fa"
        self.b3.write_text(f">chr1\n{self.chr_seq}\n")

        self.raw_reads = self.base / "reads.fa"
        self.raw_reads.write_text(
            f">interior\n{self.interior_seq}\n"
            f">gap_adj\n{self.gap_adj_seq}\n"
            f">telo_hit\n{self.telo_seq}\n"
            f">unmapped\n{self.unmapped_seq}\n"
        )
        self.cache = self.base / "converted"
        self.conv = refinement_reads.prepare_fasta([str(self.raw_reads)], self.cache)

    def _call_count(self) -> int:
        return int(self.counter.read_text().strip()) if self.counter.exists() else 0

    def _with_fake_path(self):
        return mock.patch.dict(os.environ, {"PATH": str(self.bin_dir) + os.pathsep + os.environ.get("PATH", "")})

    def test_shared_cache_hit_miss_modes_readonly_and_tamper_fail_closed(self):
        with self._with_fake_path():
            # 1. mode=off is a no-op
            self.assertIsNone(read_sub_mod.prepare_read_subtraction(self.conv, self.b3, "hifi", mode="off"))
            self.assertEqual(self._call_count(), 0)

            # 2. mode=shadow runs once, returns full parent, seals 0o444, hits cache on 2nd call
            s1 = read_sub_mod.prepare_read_subtraction(self.conv, self.b3, "hifi", mode="shadow", motif="TTTAGGG")
            self.assertFalse(s1["cache_hit"])
            self.assertEqual(s1["output_fasta"], s1["parent_fasta"])
            self.assertEqual(s1["counts"]["subtracted"], 1)  # only interior read classified interior
            self.assertEqual(s1["counts"]["output_reads"], 4)  # shadow keeps full parent!
            self.assertEqual(self._call_count(), 1)
            self.assertEqual(Path(s1["receipt_path"]).stat().st_mode & 0o222, 0)

            s2 = read_sub_mod.prepare_read_subtraction(self.conv, self.b3, "hifi", mode="shadow", motif="TTTAGGG")
            self.assertTrue(s2["cache_hit"])
            self.assertEqual(s2["receipt_sha256"], s1["receipt_sha256"])
            self.assertEqual(self._call_count(), 1)

            # 3. mode=auto runs once (separate cache key from shadow!), writes filtered_hifi.fa (3 reads)
            a1 = read_sub_mod.prepare_read_subtraction(self.conv, self.b3, "hifi", mode="auto", motif="TTTAGGG")
            self.assertFalse(a1["cache_hit"])
            self.assertNotEqual(a1["output_fasta"], a1["parent_fasta"])
            self.assertEqual(Path(a1["output_fasta"]).name, "filtered_hifi.fa")
            self.assertEqual(a1["counts"]["subtracted"], 1)
            self.assertEqual(a1["counts"]["output_reads"], 3)
            self.assertEqual(a1["counts"]["retention_reasons"].get("telomere_motif"), 1)
            self.assertEqual(a1["counts"]["retention_reasons"].get("gap"), 1)
            self.assertEqual(a1["counts"]["retention_reasons"].get("unmapped"), 1)
            self.assertEqual(self._call_count(), 2)
            for p in (Path(a1["receipt_path"]), Path(a1["output_fasta"]), Path(a1["output_fai"])):
                self.assertEqual(p.stat().st_mode & 0o222, 0)

            a2 = read_sub_mod.prepare_read_subtraction(self.conv, self.b3, "hifi", mode="auto", motif="TTTAGGG")
            self.assertTrue(a2["cache_hit"])
            self.assertEqual(self._call_count(), 2)

            # 4. ExternalReads.validate in vendored degap_core accepts CGAT's read-subtraction.json cleanly
            _, _ = read_sub_mod._load_degap_modules()
            import ExternalReads
            ext_info = ExternalReads.validate(
                "hifi",
                [str(self.raw_reads)],
                a1["output_fasta"],
                None,
                self.base / "degap_out",
                a1["receipt_path"],
                baseline=str(self.b3),
            )
            self.assertEqual(ext_info["path"], a1["output_fasta"])
            self.assertEqual(ext_info["parent_fasta"], a1["parent_fasta"])

            # 5. Recipe-identity separation: off vs shadow vs auto and kmer_mode auto vs on vs off
            lock = load_lock()
            rt = {"lock_sha256": fingerprint(lock)}
            groups = {"hifi": [str(self.raw_reads)], "ont": []}
            fps = {}
            for sub_mode, sub_dict in (("off", None), ("shadow", {"hifi": s1}), ("auto", {"hifi": a1})):
                with mock.patch.dict(os.environ, {"CGAT_DEGAP_READ_SUBTRACTION": sub_mode}):
                    inv = recipes.make_invocation(
                        "degap", self.b3, groups, self.base / f"nat_{sub_mode}", 2,
                        runtime=rt, lock=lock, shared_degap={"hifi": self.conv},
                        read_subtraction=sub_dict,
                    )
                fps[sub_mode] = fingerprint(inv.recipe)
                if sub_dict is not None:
                    self.assertEqual(inv.command[inv.command.index("--read-subtraction") + 1], "off")
                    self.assertEqual(inv.command[inv.command.index("--prepared-hifi-manifest") + 1], sub_dict["hifi"]["receipt_path"])
                    self.assertEqual(inv.command[inv.command.index("--prepared-hifi-fasta") + 1], sub_dict["hifi"]["output_fasta"])
            self.assertEqual(len(set(fps.values())), 3)

            kmer_fps = {}
            for km in ("auto", "on", "off"):
                with mock.patch.dict(os.environ, {"CGAT_DEGAP_KMER_MODE": km}):
                    inv = recipes.make_invocation(
                        "degap", self.b3, groups, self.base / f"km_{km}", 2, runtime=rt, lock=lock
                    )
                kmer_fps[km] = fingerprint(inv.recipe)
            self.assertEqual(len(set(kmer_fps.values())), 3)

            # 6. Tampered read-subtraction.json MUST FAIL CLOSED!
            receipt_path = Path(a1["receipt_path"])
            receipt_path.chmod(0o644)
            tampered = json.loads(receipt_path.read_text())
            tampered["counts"]["subtracted"] = 999
            receipt_path.write_text(json.dumps(tampered))
            with self.assertRaises(ToolError):
                read_sub_mod.verify_subtraction_entry(a1, platform="hifi", parent_fasta=Path(self.conv["fasta"]))
            with self.assertRaises(ToolError):
                read_sub_mod.prepare_read_subtraction(self.conv, self.b3, "hifi", mode="auto", motif="TTTAGGG")

    def _legacy_pool(self, **overrides):
        entry = read_sub_mod.prepare_read_subtraction(self.conv, self.b3, "hifi", mode="auto")
        directory = Path(entry["directory"])
        saved = json.loads((directory / "cache-binding.json").read_text())
        binding = saved["binding"]
        self.assertEqual(binding.pop("algo_version"), "v1")
        self.assertNotIn("baseline_path", binding)
        self.assertNotIn("engine_sha256", binding)
        binding.update(engine_sha256="f" * 64, baseline_path=str(self.b3))
        binding.update(overrides)
        legacy = directory.with_name(fingerprint(binding))
        directory.rename(legacy)
        path = legacy / "read-subtraction.json"
        receipt = json.loads(path.read_text().replace(str(directory), str(legacy)))
        self.assertEqual(receipt.pop("status"), "completed")  # historical v1 has no status
        self._reseal(legacy, saved, receipt)
        return legacy, saved, receipt

    @staticmethod
    def _reseal(directory, saved, receipt):
        path = directory / "read-subtraction.json"
        read_sub_mod.durable_json(path, receipt)
        saved["receipt_sha256"] = sha256_file(path)
        read_sub_mod.durable_json(directory / "cache-binding.json", saved)
        read_sub_mod._set_readonly_tree(directory)

    def test_exact_content_hit_rebinds_only_native_manifest_after_move(self):
        with self._with_fake_path():
            before = read_sub_mod.prepare_read_subtraction(self.conv, self.b3, "hifi", mode="auto")
            other = self.b3.rename(self.base / "assembly.fa")
            after = read_sub_mod.prepare_read_subtraction(self.conv, other, "hifi", mode="auto")
            self.assertTrue(after["cache_hit"])
            self.assertFalse(after["reused_from_step3"])
            self.assertEqual(before["sub_key"], after["sub_key"])
            self.assertEqual(before["output_fasta"], after["output_fasta"])
            self.assertEqual(before["receipt_sha256"], sha256_file(Path(before["receipt_path"])))
            self.assertEqual(after["baseline_fasta"], str(other))
            read_sub_mod.verify_subtraction_entry(after, platform="hifi", parent_fasta=Path(self.conv["fasta"]))
            self.assertEqual(self._call_count(), 1)

    def test_legacy_seal_exact_and_ancestry_reused_by_all_consumers(self):
        with self._with_fake_path():
            directory, saved, receipt = self._legacy_pool()
            other = self.base / "assembly.fa"
            shutil.copyfile(self.b3, other)
            seq = self.chr_seq[:150000] + "ACGT" * 25 + self.chr_seq[150100:]
            b4 = self._write_step3_publication(self.base / "pub", seq, 150000, 150100)
            for baseline, ancestry in ((other, False), (b4, True)):
                result = read_sub_mod.prepare_read_subtraction(
                    self.conv, baseline, "hifi", mode="auto", allow_step3_reuse=ancestry)
                self.assertTrue(result["cache_hit"])
                self.assertEqual(result["reused_from_step3"], ancestry)
                self.assertEqual(result["sub_key"], directory.name)
                self.assertEqual(result["output_fasta"], receipt["output_fasta"]["path"])
                for lookup in (read_sub_mod.find_verified_terminal_safe_pool,
                               read_sub_mod.find_verified_terminal_safe_residual):
                    spec = lookup(self.conv, baseline, "hifi", allow_step3_reuse=ancestry)
                    self.assertEqual(spec["read_subtraction_receipt_sha256"], saved["receipt_sha256"])
            self.assertEqual(self._call_count(), 1)
            with mock.patch.object(read_sub_mod, "READ_SUBTRACTION_ALGO_VERSION", "v2"):
                self.assertIsNone(read_sub_mod.find_verified_terminal_safe_pool(self.conv, other, "hifi"))
                fresh = read_sub_mod.prepare_read_subtraction(self.conv, other, "hifi", mode="auto")
                self.assertFalse(fresh["cache_hit"])

    def test_incompatible_sealed_siblings_do_not_alias_current_binding(self):
        with self._with_fake_path():
            for overrides in (dict(conversion_sha256="0" * 64), dict(algo_version="v2"),
                              dict(policy={"other": True}), dict(minimap2={"version": "other"})):
                directory, saved, receipt = self._legacy_pool(**overrides)
                self._reseal(directory, saved, dict(receipt, status="completed"))
                self.assertIsNone(read_sub_mod.find_verified_terminal_safe_pool(self.conv, self.b3, "hifi"))
                self.assertIsNone(read_sub_mod.find_verified_terminal_safe_residual(self.conv, self.b3, "hifi"))
            result = read_sub_mod.prepare_read_subtraction(self.conv, self.b3, "hifi", mode="auto")
            self.assertFalse(result["cache_hit"])
            self.assertEqual(self._call_count(), 5)

    def test_invalid_legacy_candidates_are_never_adopted(self):
        with self._with_fake_path():
            directory, saved, receipt = self._legacy_pool()
            for changes in (dict(status="running"), dict(fail_closed_reason="partial"), dict(index_parts=2),
                            dict(options={}), dict(baseline_fasta=dict(receipt["baseline_fasta"], sha256="a" * 64)),
                            dict(minimap2=dict(receipt["minimap2"], version="different"))):
                self._reseal(directory, saved, dict(receipt, **changes))
                for lookup in (read_sub_mod.find_verified_terminal_safe_pool,
                               read_sub_mod.find_verified_terminal_safe_residual):
                    self.assertIsNone(lookup(self.conv, self.b3, "hifi"))
            self._reseal(directory, saved, receipt)
            Path(receipt["output_fasta"]["path"]).chmod(0o644)
            Path(receipt["output_fasta"]["path"]).write_text(">truncated\n")
            result = read_sub_mod.prepare_read_subtraction(self.conv, self.b3, "hifi", mode="auto")
            self.assertFalse(result["cache_hit"])
            self.assertEqual(self._call_count(), 2)
            # Missing binding on the canonical entry must not become a receipt-only hit.
            (Path(result["directory"]) / "cache-binding.json").unlink()
            with self.assertRaises(ToolError):
                read_sub_mod.prepare_read_subtraction(self.conv, self.b3, "hifi", mode="auto")

    def _write_step3_publication(self, pub_dir: Path, b4_seq: str, edit_start: int, edit_end: int) -> Path:
        pub_dir.mkdir(parents=True, exist_ok=True)
        b4 = pub_dir / "assembly.fa"
        b4.write_text(f">chr1\n{b4_seq}\n")
        b3_sha = sha256_file(self.b3)
        b4_sha = sha256_file(b4)
        baseline_obj = {"final_path_sha256": "0" * 64, "assembly_sha256": b3_sha}
        b3_len = len(self.chr_seq)
        b4_len = len(b4_seq)
        rep_len = b4_len - (edit_start + (b3_len - edit_end))
        lifts = []
        if edit_start > 0:
            lifts.append({"kind": "retained", "baseline_start": 0, "baseline_end": edit_start, "output_start": 0, "output_end": edit_start})
        lifts.append({
            "kind": "replacement",
            "edit_id": "edit-1",
            "baseline_start": edit_start,
            "baseline_end": edit_end,
            "output_start": edit_start,
            "output_end": edit_start + rep_len,
        })
        if edit_end < b3_len:
            lifts.append({
                "kind": "retained",
                "baseline_start": edit_end,
                "baseline_end": b3_len,
                "output_start": edit_start + rep_len,
                "output_end": b4_len,
            })
        final_path = {
            "schema": "cgat.refined-final-path",
            "schema_version": 1,
            "tool": "degap",
            "baseline": baseline_obj,
            "original_gaps": [{"gap_id": "gap-1", "chromosome": "chr1", "start": 150000, "end": 150100}],
            "edits": [{"edit_id": "edit-1", "chromosome": "chr1", "start": edit_start, "end": edit_end, "gap_ids": ["gap-1"]}],
            "chromosomes": [{"chr": "chr1", "length": b4_len, "sha256": hashlib.sha256(b4_seq.encode()).hexdigest(), "coordinate_lift": lifts}],
        }
        fp_file = pub_dir / "final_path.json"
        fp_file.write_text(json.dumps(final_path, sort_keys=True, indent=2))
        provenance = {
            "schema": "cgat.refinement-publication",
            "schema_version": 1,
            "tool": "degap",
            "baseline": baseline_obj,
            "artifacts": {
                "assembly.fa": b4_sha,
                "final_path.json": sha256_file(fp_file),
            },
        }
        (pub_dir / "provenance.json").write_text(json.dumps(provenance, sort_keys=True, indent=2))
        return b4

    def test_step3_to_step4_safe_reuse_and_reclassification_on_end_or_motif_change(self):
        with self._with_fake_path():
            # Step3 workspace telomere motif resolution
            ws = self.base / "ws_step3"
            layout = initialize_workspace(ws, job_outputs=True, project_delivery=True)
            rules_file = layout.path("metadata/grt_telomere_rules.tsv")
            rules_file.parent.mkdir(parents=True, exist_ok=True)
            rules_file.write_text(
                "rule_id\tmotif\tchromosome_min_repeat\tdonor_min_repeat\tmin_telomere_bp\tsource\n"
                "plant\tTTTAGGG\t5\t5\t500\tofficial\n"
                "plant-rc\tCCCTAAA\t5\t5\t500\tofficial\n"
            )
            status_file = layout.path("grt/evidence/step3/terminal_status.tsv")
            status_file.parent.mkdir(parents=True, exist_ok=True)
            with status_file.open("w", newline="") as f:
                w = csv.DictWriter(f, ["chr", "terminal", "final_status", "matched_rule_ids_json"], delimiter="\t")
                w.writeheader()
                w.writerow({"chr": "chr1", "terminal": "5prime", "final_status": "already_present", "matched_rule_ids_json": '["plant-rc"]'})
                w.writerow({"chr": "chr1", "terminal": "3prime", "final_status": "unresolved", "matched_rule_ids_json": "[]"})
            resolved_motif = read_sub_mod.resolve_workspace_telomere_motif(ws)
            self.assertEqual(resolved_motif, "TTTAGGG")

            # Step3 runs ReadSubtraction ONCE against B3 with motif=TTTAGGG
            step3_entry = read_sub_mod.prepare_read_subtraction(
                self.conv, self.b3, "hifi", mode="auto", motif=resolved_motif, allow_step3_reuse=False
            )
            self.assertFalse(step3_entry["cache_hit"])
            self.assertEqual(self._call_count(), 1)

            # Case A: Step4 baseline B4 differs ONLY by interior gap fill [150000, 150100] -> REUSE with ZERO 2nd alignment!
            b4_interior_seq = self.chr_seq[:150000] + ("ACGT" * 25) + self.chr_seq[150100:]
            b4_interior = self._write_step3_publication(self.base / "pub_interior", b4_interior_seq, 150000, 150100)
            step4_reused = read_sub_mod.prepare_read_subtraction(
                self.conv, b4_interior, "hifi", mode="auto", motif="TTTAGGG", allow_step3_reuse=True
            )
            self.assertTrue(step4_reused["cache_hit"])
            self.assertTrue(step4_reused["reused_from_step3"])
            self.assertEqual(step4_reused["reuse_reason"], "gap_interior_only_edits")
            self.assertEqual(step4_reused["output_fasta"], step3_entry["output_fasta"])
            self.assertEqual(step4_reused["receipt_sha256"], step3_entry["receipt_sha256"])
            self.assertEqual(self._call_count(), 1, "Step4 must perform ZERO second whole-genome alignment")

            # Verify post_lgz_telseeker.invocation binds Step3's baseline via --tandem-baseline & passes --read-subtraction off
            tel_out = self.base / "tel_reuse"
            tel_out.mkdir()
            cmd, _, tel_recipe = telseeker.invocation(
                ws,
                tel_out,
                b4_interior,
                "TTTAGGG",
                {"prepared": {"hifi": [str(self.raw_reads)]}, "conversions": {"hifi": self.conv}},
                1,
                8,
                1,
                1,
                degap_parameters={**presets.defaults(include_env=False), "read_subtraction": "auto"},
                read_subtraction={"hifi": step4_reused},
            )
            self.assertEqual(cmd[cmd.index("--tandem-baseline") + 1], str(self.b3.resolve()))
            self.assertEqual(cmd[cmd.index("--prepared-hifi-fasta") + 1], step4_reused["output_fasta"])
            self.assertEqual(cmd[cmd.index("--prepared-hifi-manifest") + 1], step4_reused["receipt_path"])
            self.assertEqual(cmd[cmd.index("--read-subtraction") + 1], "off")
            self.assertNotIn("--prepared-hifi-parts", cmd)
            self.assertTrue(tel_recipe["read_subtraction"]["hifi"]["reused_from_step3"])

            # Case B: Chromosome end modified (edit starts at 0) -> MUST reclassify fresh!
            b4_end_seq = "GGGG" + self.chr_seq[150100:]
            b4_end = self._write_step3_publication(self.base / "pub_end_changed", b4_end_seq, 0, 150100)
            ok, reason = read_sub_mod.verify_step3_to_step4_ancestry(b4_end, sha256_file(self.b3))
            self.assertFalse(ok)
            self.assertEqual(reason, "left_chromosome_end_modified")
            step4_end = read_sub_mod.prepare_read_subtraction(
                self.conv, b4_end, "hifi", mode="auto", motif="TTTAGGG", allow_step3_reuse=True
            )
            self.assertFalse(step4_end["reused_from_step3"])
            self.assertFalse(step4_end["cache_hit"])
            self.assertEqual(self._call_count(), 2)

            # Case C: Motif changed (TTAGGG != TTTAGGG) -> MUST reclassify fresh!
            step4_motif = read_sub_mod.prepare_read_subtraction(
                self.conv, b4_interior, "hifi", mode="auto", motif="TTAGGG", allow_step3_reuse=True
            )
            self.assertFalse(step4_motif["reused_from_step3"])
            self.assertFalse(step4_motif["cache_hit"])
            self.assertEqual(self._call_count(), 3)

    def test_n2_ancestry_rejects_added_removed_renamed_and_end_trimmed_chromosomes(self):
        b4_seq = self.chr_seq[:150000] + ("ACGT" * 25) + self.chr_seq[150100:]
        b3_sha = sha256_file(self.b3)
        # Valid interior edit passes explicit B3 inventory check
        b4_ok = self._write_step3_publication(self.base / "pub_n2_ok", b4_seq, 150000, 150100)
        ok, reason = read_sub_mod.verify_step3_to_step4_ancestry(b4_ok, b3_sha, step3_baseline=self.b3)
        self.assertTrue(ok, reason)

        # Added extra chromosome in B4 FASTA (mismatching final_path) -> rejected
        pub_added = self.base / "pub_n2_added"
        b4_added = self._write_step3_publication(pub_added, b4_seq, 150000, 150100)
        b4_added.write_text(f">chr1\n{b4_seq}\n>chr_extra\nACGTACGT\n")
        prov_p = pub_added / "provenance.json"
        prov = json.loads(prov_p.read_text())
        prov["artifacts"]["assembly.fa"] = sha256_file(b4_added)
        prov_p.write_text(json.dumps(prov))
        ok_add, reason_add = read_sub_mod.verify_step3_to_step4_ancestry(b4_added, b3_sha, step3_baseline=self.b3)
        self.assertFalse(ok_add)
        self.assertEqual(reason_add, "step4_chromosome_inventory_mismatch")

        # Renamed chromosome (chr1 -> chr1_renamed in final_path & B4) vs real B3 -> rejected
        pub_ren = self.base / "pub_n2_ren"
        b4_ren = self._write_step3_publication(pub_ren, b4_seq, 150000, 150100)
        b4_ren.write_text(f">chr1_renamed\n{b4_seq}\n")
        fp_p = pub_ren / "final_path.json"
        fp = json.loads(fp_p.read_text())
        fp["original_gaps"][0]["chromosome"] = "chr1_renamed"
        fp["edits"][0]["chromosome"] = "chr1_renamed"
        fp["chromosomes"][0]["chr"] = "chr1_renamed"
        fp_p.write_text(json.dumps(fp))
        prov_p = pub_ren / "provenance.json"
        prov = json.loads(prov_p.read_text())
        prov["artifacts"]["assembly.fa"] = sha256_file(b4_ren)
        prov["artifacts"]["final_path.json"] = sha256_file(fp_p)
        prov_p.write_text(json.dumps(prov))
        ok_ren, reason_ren = read_sub_mod.verify_step3_to_step4_ancestry(b4_ren, b3_sha, step3_baseline=self.b3)
        self.assertFalse(ok_ren)
        self.assertEqual(reason_ren, "step3_chromosome_inventory_mismatch")

        # End-trimmed chromosome (final_path claims shorter baseline_end than real B3) -> rejected
        pub_trim = self.base / "pub_n2_trim"
        b4_trim_seq = b4_seq[:-500]
        b4_trim = self._write_step3_publication(pub_trim, b4_seq, 150000, 150100)
        b4_trim.write_text(f">chr1\n{b4_trim_seq}\n")
        fp_p = pub_trim / "final_path.json"
        fp = json.loads(fp_p.read_text())
        fp["chromosomes"][0]["coordinate_lift"][-1]["baseline_end"] -= 500
        fp["chromosomes"][0]["coordinate_lift"][-1]["output_end"] = len(b4_trim_seq)
        fp["chromosomes"][0]["length"] = len(b4_trim_seq)
        fp_p.write_text(json.dumps(fp))
        prov_p = pub_trim / "provenance.json"
        prov = json.loads(prov_p.read_text())
        prov["artifacts"]["assembly.fa"] = sha256_file(b4_trim)
        prov["artifacts"]["final_path.json"] = sha256_file(fp_p)
        prov_p.write_text(json.dumps(prov))
        ok_trim, reason_trim = read_sub_mod.verify_step3_to_step4_ancestry(b4_trim, b3_sha, step3_baseline=self.b3)
        self.assertFalse(ok_trim)
        self.assertEqual(reason_trim, "step3_chromosome_inventory_mismatch")

    def test_n3_step3_reuse_falls_back_gracefully_when_old_b3_moved(self):
        with self._with_fake_path():
            b3_ephemeral = self.base / "b3_movable.fa"
            b3_ephemeral.write_bytes(self.b3.read_bytes())
            s3 = read_sub_mod.prepare_read_subtraction(
                self.conv, b3_ephemeral, "hifi", mode="auto", motif="TTTAGGG", allow_step3_reuse=False
            )
            self.assertEqual(self._call_count(), 1)
            b4_seq = self.chr_seq[:150000] + ("ACGT" * 25) + self.chr_seq[150100:]
            b4 = self._write_step3_publication(self.base / "pub_n3", b4_seq, 150000, 150100)
            # Remove old B3 before Step4 runs -> Step4 must fall back cleanly instead of raising ToolError!
            b3_ephemeral.unlink()
            s4 = read_sub_mod.prepare_read_subtraction(
                self.conv, b4, "hifi", mode="auto", motif="TTTAGGG", allow_step3_reuse=True
            )
            self.assertFalse(s4["reused_from_step3"])
            self.assertFalse(s4["cache_hit"])
            self.assertEqual(self._call_count(), 2)
            self.assertEqual(s4["baseline_fasta"], str(b4.resolve()))
            self.assertNotEqual(s4["sub_key"], s3["sub_key"])

    def test_n6_minimap2_upgrade_keys_fresh_subtraction_cache(self):
        with self._with_fake_path():
            first = read_sub_mod.prepare_read_subtraction(
                self.conv, self.b3, "hifi", mode="auto", motif="TTTAGGG"
            )
            self.assertFalse(first["cache_hit"])
            self.assertEqual(self._call_count(), 1)
            # Simulate minimap2 upgrade (different version string & binary digest)
            mm = self.bin_dir / "minimap2"
            mm.write_text(mm.read_text().replace("2.28-r1209", "2.29-r1300"), encoding="utf-8")
            mm.chmod(0o755)
            second = read_sub_mod.prepare_read_subtraction(
                self.conv, self.b3, "hifi", mode="auto", motif="TTTAGGG"
            )
            self.assertFalse(second["cache_hit"])
            self.assertNotEqual(second["sub_key"], first["sub_key"])
            self.assertEqual(self._call_count(), 2)

    def test_b1_auto_presubtracted_gapfill_preserves_parent_stats_polishing_and_attestation(self):
        """End-to-end B1 check: pre-subtracted auto gapfill -> ReadsPreprocessor + JobManager + child DEGAP + input_binding."""
        import subprocess
        _write_fake_seqkit(self.bin_dir)
        # Make interior read longer (150 bp) than retained reads (120 bp): within 1.5x median depth
        # so depth guard passes, while full-parent MaxLength (150)/SeedLength (250) != subset (120/220)!
        long_interior = "CGTACGATCGATCGATCGAT" * 7 + "GCTAGCTAGC"  # 150 bp
        chr_b1 = self.chr_seq[:280000] + long_interior + self.chr_seq[280150:]
        b3_b1 = self.base / "b3_b1.fa"
        b3_b1.write_text(f">chr1\n{chr_b1}\n")
        raw_b1 = self.base / "reads_b1.fa"
        raw_b1.write_text(
            f">interior_long\n{long_interior}\n"
            f">gap_adj\n{self.gap_adj_seq}\n"
            f">telo_hit\n{self.telo_seq}\n"
            f">unmapped\n{self.unmapped_seq}\n"
        )
        conv_b1 = refinement_reads.prepare_fasta([str(raw_b1)], self.base / "conv_b1")
        with self._with_fake_path():
            sub_b1 = read_sub_mod.prepare_read_subtraction(
                conv_b1, b3_b1, "hifi", mode="auto", motif="TTTAGGG"
            )
            self.assertEqual(sub_b1["counts"]["total"], 4)
            self.assertEqual(sub_b1["counts"]["subtracted"], 1)
            self.assertEqual(sub_b1["counts"]["output_reads"], 3)

            ws = self.base / "ws_b1"
            initialize_workspace(ws)
            native = ws / "04_refinement/01_degap/03_native" / ("1" * 32)
            native.mkdir(parents=True)
            lock = load_lock()
            rt = {"lock_sha256": fingerprint(lock)}
            inv = recipes.make_invocation(
                "degap",
                b3_b1,
                {"hifi": [str(raw_b1)], "ont": []},
                native,
                2,
                runtime=rt,
                lock=lock,
                degap_parameters={**presets.defaults(include_env=False), "read_subtraction": "auto"},
                shared_degap={"hifi": conv_b1},
                read_subtraction={"hifi": sub_b1},
            )
            self.assertEqual(inv.command[inv.command.index("--read-subtraction") + 1], "off")
            self.assertEqual(inv.command[inv.command.index("--prepared-hifi-fasta") + 1], sub_b1["output_fasta"])
            self.assertEqual(inv.command[inv.command.index("--prepared-hifi-manifest") + 1], sub_b1["receipt_path"])

            # 1. Run real vendored AutoGapfillerPart1.ReadsPreprocessor with CGAT's pre-subtracted flags
            read_store, _ = read_sub_mod._load_degap_modules()
            import AutoGapfillerPart1
            import AutoGapfillerPart3
            import DirectBridge

            preproc = AutoGapfillerPart1.ReadsPreprocessor(native)
            preproc_res = preproc.process(
                [str(raw_b1)],
                None,
                prepared_hifi_fasta=sub_b1["output_fasta"],
                prepared_hifi_manifest=sub_b1["receipt_path"],
                routing={"read_subtraction": "off", "kmer_mode": "auto", "kmer_auto_max_gb": 40.0, "baseline": str(b3_b1)},
            )
            stat_path = native / "01.reads_preprocessor" / "HiFi.reads.stat"
            parent_stats_before = stat_path.read_text()
            self.assertEqual(preproc_res["hifi_stats"]["Number"], 4)
            self.assertEqual(preproc_res["hifi_stats"]["MaxLength"], 150)

            # 2. Run real vendored AutoGapfillerPart3.JobManager.setup_jobs() and capture polishing_pools passed to DirectBridge!
            det_dir = native / "02.gap_detection"
            gap_data = det_dir / "gapData"
            gap_data.mkdir(parents=True)
            (gap_data / "chr1.1.left.fasta").write_text(">left\n" + chr_b1[149500:150000] + "\n")
            (gap_data / "chr1.1.right.fasta").write_text(">right\n" + chr_b1[150100:150600] + "\n")
            (det_dir / "gap_detection_config.json").write_text(json.dumps({
                "genome_file": str(b3_b1),
                "gap_data_dir": str(gap_data),
                "gaps_by_chromosome": {
                    "chr1": {"count": 1, "gaps": [{"id": 1, "start": 150001, "end": 150100, "gap_len": 100, "left_len": 500, "right_len": 500}]}
                },
            }))
            captured_bridge_kwargs = {}
            def fake_batch_read_plan(job_dirs, prep_dir, edge, max_len, threads, out_dir, **kw):
                captured_bridge_kwargs.update(kw)
                for jd in job_dirs:
                    jpath = Path(jd["job_dir"]) if isinstance(jd, dict) else Path(jd)
                    (jpath / "read-bridge-plan.json").write_text(json.dumps({"candidates": []}))

            jm = AutoGapfillerPart3.JobManager(
                native,
                {"hifi": [str(raw_b1)], "thread": 2, "read_subtraction": "off", "kmer_mode": "auto", "kmer_auto_max_gb": 40.0},
            )
            with mock.patch.object(DirectBridge, "batch_read_plan", side_effect=fake_batch_read_plan):
                jm.setup_jobs()
            jobs = json.loads((native / "03.gap_filling/job_manager_config.json").read_text())["jobs"]
            self.assertEqual(len(jobs), 1)
            # Verify B1 polishing_pools points to FULL PARENT while discovery pools points to SUBTRACTED residual!
            self.assertEqual(captured_bridge_kwargs["pools"], [("hifi", Path(sub_b1["output_fasta"]).resolve())])
            self.assertEqual(captured_bridge_kwargs["polishing_pools"], [("hifi", Path(conv_b1["fasta"]).resolve())])

            # 3. Execute real child DEGAP.py on the generated job_dir (with GapFiller stubbed to record stats)
            #    verifying child inherits full-parent stats_parent and NEVER overwrites symlinked HiFi.reads.stat!
            job_dir = Path(jobs[0]["job_dir"])
            child_stat = job_dir / "HiFi.reads.stat"
            self.assertTrue(child_stat.is_symlink())
            self.assertEqual(child_stat.resolve(), stat_path.resolve())
            probe = self.base / "probe_child_degap.py"
            probe_out = self.base / "probe_child_out.json"
            probe.write_text(
                "import json, runpy, sys, types\n"
                f"sys.path.insert(0, {str(TOOLS / 'degap_core/bin')!r})\n"
                "for _opt in ('pysam', 'selectRawReads', 'CtgLinker', 'TelSeeker', 'TelSeekerCtg'):\n"
                "    _m = types.ModuleType(_opt)\n"
                "    _m.__getattr__ = lambda _n: object\n"
                "    sys.modules.setdefault(_opt, _m)\n"
                "gf_mod = types.ModuleType('GapFiller')\n"
                "class FakeGF:\n"
                "    def __init__(self, parameter, kparameters, **kw):\n"
                f"        open({str(probe_out)!r}, 'w').write(json.dumps({{'lenmax': parameter[16], 'seedlen': parameter[17], 'pool': parameter[3]}}))\n"
                "        sys.exit(0)\n"
                "gf_mod.GapFiller = FakeGF\n"
                "sys.modules['GapFiller'] = gf_mod\n"
                "import shlex, pathlib\n"
                f"lines = [l.strip() for l in pathlib.Path({str(job_dir / 'run.sh')!r}).read_text().replace('\\\\\\n', ' ').splitlines() if l.strip() and not l.lstrip().startswith('#')]\n"
                "argv = shlex.split(lines[0])[1:]\n"
                "sys.argv = argv\n"
                "runpy.run_path(argv[0], run_name='__main__')\n",
                encoding="utf-8",
            )
            proc = subprocess.run([sys.executable, "-B", str(probe)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
            child_info = json.loads(probe_out.read_text())
            self.assertEqual(child_info["lenmax"], 150)
            self.assertEqual(Path(child_info["pool"]).resolve(), Path(sub_b1["output_fasta"]).resolve())
            self.assertEqual(stat_path.read_text(), parent_stats_before)

            # 4. Verify refinement_degap_units.input_binding() attests cleanly with sealed native_inputs!
            sealed = {
                str(Path(sub_b1["output_fasta"])): sha256_file(Path(sub_b1["output_fasta"])),
                str(Path(sub_b1["output_fai"])): sha256_file(Path(sub_b1["output_fai"])),
                str(Path(sub_b1["receipt_path"])): sha256_file(Path(sub_b1["receipt_path"])),
            }
            request = {
                "command": list(inv.command),
                "session": {"native_binding": {"native_inputs": sealed}},
            }
            _, _, facts, _ = degap_units.input_binding(ws, native, jobs[0], request)
            self.assertIn("shared/" + sub_b1["output_fasta"], facts)
            self.assertIn("shared/" + sub_b1["receipt_path"], facts)
            self.assertIn("prepared/HiFi.reads.stat", facts)


class OverrideAndManualPathTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.lock = load_lock()
        self.runtime = {"lock_sha256": fingerprint(self.lock)}
        self.genome = self.base / "local.fa"
        self.genome.write_text(">locus\nACGT" + "N" * 20 + "CGTA\n")
        self.reads = self.base / "hifi.fa"
        self.reads.write_text(">r1\nACGTACGT\n")

    def test_b2_explicit_kmer_filter_override_precedence(self):
        merged_off = presets.merge_overrides(presets.defaults(include_env=False), {"kmer_filter": False})
        self.assertEqual(merged_off["kmer_mode"], "off")
        self.assertFalse(merged_off["kmer_filter"])
        args_off = presets.degap_args(merged_off)
        self.assertIn("--no-kmer-filter", args_off)
        self.assertNotIn("--kmer-mode", args_off)

        # Defensive guard: even raw dict merge with kmer_filter=False emits --no-kmer-filter
        raw_args_off = presets.degap_args({**presets.defaults(include_env=False), "kmer_filter": False})
        self.assertIn("--no-kmer-filter", raw_args_off)
        self.assertNotIn("--kmer-mode", raw_args_off)

        merged_on = presets.merge_overrides(presets.defaults(include_env=False), {"kmer_filter": True})
        self.assertEqual(merged_on["kmer_mode"], "on")
        self.assertTrue(merged_on["kmer_filter"])
        args_on = presets.degap_args(merged_on)
        self.assertEqual(args_on[args_on.index("--kmer-mode") + 1], "on")

        # make_invocation with tool_parameters={"kmer_filter": False}
        inv = recipes.make_invocation(
            "degap",
            self.genome,
            {"hifi": [str(self.reads)], "ont": []},
            self.base / "native_b2",
            2,
            runtime=self.runtime,
            lock=self.lock,
            tool_parameters={"kmer_filter": False},
        )
        self.assertIn("--no-kmer-filter", inv.command)
        self.assertNotIn("--kmer-mode", inv.command)
        self.assertEqual(inv.recipe["extension_parameters"]["kmer_mode"], "off")
        self.assertFalse(inv.recipe["extension_parameters"]["kmer_filter"])

    def test_b3_manual_telseeker_ctg_and_manual_gapfill_force_read_subtraction_off(self):
        import refine_run

        ws = self.base / "ws_manual"
        layout = initialize_workspace(ws, job_outputs=True, project_delivery=True)
        batch_dir = layout.path("04_refinement/manual/batch1")
        seeds = batch_dir / "01_inputs" / "seeds"
        seeds.mkdir(parents=True)
        (seeds / "endpoint.fa").write_text(">endpoint\n" + "ACGT" * 50 + "\n")
        (seeds / "local.fa").write_text(">locus\n" + "AAAA" + "N" * 20 + "CCCC\n")
        prepared_tel = {"origin_fasta_sha256": "0" * 64, "sources": {}, "files": {"endpoint.fa": sha256_file(seeds / "endpoint.fa")}}
        prepared_gap = {"origin_fasta_sha256": "0" * 64, "sources": {}, "files": {"local.fa": sha256_file(seeds / "local.fa")}}
        groups = {"hifi": [str(self.reads)], "ont": []}
        reads_binding = {"hifi": [{"path": str(self.reads), "sha256": sha256_file(self.reads)}], "ont": []}

        captured_cmds = []

        def fake_run_child(command, *, environment, cwd, output, rusage_out):
            captured_cmds.append(list(command))
            return 1  # stop right after recording command & invocation.json

        with mock.patch.dict(os.environ, {"CGAT_DEGAP_READ_SUBTRACTION": "auto"}), \
                mock.patch.object(refine_run, "run_child_group", side_effect=fake_run_child), \
                mock.patch.object(refine_run, "verify_directory_links"):
            # 1. Manual telseeker_ctg with global CGAT_DEGAP_READ_SUBTRACTION=auto + explicit kmer_filter=False
            tel_locus = {"id": "tel-1", "kind": "tel_right", "motif": "TTTAGGG"}
            tel_row, _ = refine_run.run_tool(
                layout, batch_dir, tel_locus, "degap", seeds, prepared_tel, groups,
                reads_binding, {}, 2, self.lock, self.runtime,
                tool_override={"kmer_filter": False},
            )
            self.assertEqual(tel_row["status"], "failed")
            tel_cmd = captured_cmds[-1]
            self.assertEqual(tel_cmd[tel_cmd.index("--mode") + 1], "telseeker_ctg")
            self.assertEqual(tel_cmd[tel_cmd.index("--read-subtraction") + 1], "off")
            self.assertIn("--no-kmer-filter", tel_cmd)
            self.assertNotIn("--kmer-mode", tel_cmd)

            # 2. Manual local-window gap-fill with global CGAT_DEGAP_READ_SUBTRACTION=auto + explicit kmer_filter=False
            gap_locus = {"id": "gap-1", "kind": "gap"}
            with mock.patch.object(refine_run, "capture", side_effect=RuntimeError("stop-after-launch")):
                with self.assertRaisesRegex(RuntimeError, "stop-after-launch"):
                    refine_run.run_tool(
                        layout, batch_dir, gap_locus, "degap", seeds, prepared_gap, groups,
                        reads_binding, {}, 2, self.lock, self.runtime,
                        tool_override={"kmer_filter": False},
                    )
            gap_cmd = captured_cmds[-1]
            self.assertEqual(gap_cmd[gap_cmd.index("--read-subtraction") + 1], "off")
            self.assertIn("--no-kmer-filter", gap_cmd)
            self.assertNotIn("--kmer-mode", gap_cmd)

            # Verify invocation.json for both attempts agrees with command
            for locus_id in ("tel-1", "gap-1"):
                inv_files = list((batch_dir / "02_jobs" / locus_id / "degap").glob("*/invocation.json"))
                self.assertEqual(len(inv_files), 1)
                inv_doc = json.loads(inv_files[0].read_text())
                self.assertEqual(inv_doc["preset"]["read_subtraction"], "off")
                self.assertEqual(inv_doc["preset"]["kmer_mode"], "off")
                self.assertFalse(inv_doc["preset"]["kmer_filter"])
                self.assertEqual(inv_doc["recipe"]["extension_parameters"]["read_subtraction"], "off")
                self.assertEqual(inv_doc["recipe"]["extension_parameters"]["kmer_mode"], "off")


class SinglePartIndexSizingTests(unittest.TestCase):
    def test_index_size_keeps_8g_below_8gb_and_scales_above(self):
        self.assertEqual(align_cache.single_part_index_size_arg(0), "8G")
        self.assertEqual(align_cache.single_part_index_size_arg(400_000_000), "8G")
        self.assertEqual(align_cache.single_part_index_size_arg(7_999_999_999), "8G")
        self.assertEqual(align_cache.single_part_index_size_arg(8_000_000_000), "9G")
        self.assertEqual(align_cache.single_part_index_size_arg(15_000_000_000), "16G")


class P0AndP1OptimizationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def test_p0_3_platform_aware_mode_resolution_branches(self):
        conv_hifi = {"fasta": str(self.base / "hifi.fa"), "bases": 2_000_000}
        conv_ont = {"fasta": str(self.base / "ont.fa"), "bases": 4_000_000}
        # 1. HiFi-only -> auto
        self.assertEqual(
            read_sub_mod.resolve_platform_subtraction_modes({"hifi": conv_hifi}, mode="auto", baseline_bp=100_000),
            {"hifi": "auto"},
        )
        # 2. Mixed (any HiFi depth) -> global auto for BOTH HiFi and ONT
        self.assertEqual(
            read_sub_mod.resolve_platform_subtraction_modes(
                {"hifi": conv_hifi, "ont": conv_ont}, mode="auto", baseline_bp=100_000, target_count=1
            ),
            {"hifi": "auto", "ont": "auto"},
        )
        # 3. ONT-only -> global auto for any non-empty target set (>=1), off only on 0 targets
        self.assertEqual(
            read_sub_mod.resolve_platform_subtraction_modes({"ont": conv_ont}, mode="auto", target_count=1),
            {"ont": "auto"},
        )
        self.assertEqual(
            read_sub_mod.resolve_platform_subtraction_modes({"ont": conv_ont}, mode="auto", target_count=0),
            {"ont": "off"},
        )
        # 4. Explicit mode="off" disables both platforms
        self.assertEqual(
            read_sub_mod.resolve_platform_subtraction_modes(
                {"hifi": conv_hifi, "ont": conv_ont}, mode="off", baseline_bp=100_000
            ),
            {"hifi": "off", "ont": "off"},
        )
        # 5. Internal env overrides still take precedence
        with mock.patch.dict(
            os.environ,
            {
                "CGAT_DEGAP_READ_SUBTRACTION_ONT": "off",
            },
        ):
            self.assertEqual(
                read_sub_mod.resolve_platform_subtraction_modes(
                    {"hifi": conv_hifi, "ont": conv_ont}, mode="auto", baseline_bp=100_000
                ),
                {"hifi": "auto", "ont": "off"},
            )
        with mock.patch.dict(os.environ, {"CGAT_DEGAP_READ_SUBTRACTION_ONT_MIN_TARGETS": "2"}):
            self.assertEqual(
                read_sub_mod.resolve_platform_subtraction_modes({"ont": conv_ont}, mode="auto", target_count=1),
                {"ont": "off"},
            )
            self.assertEqual(
                read_sub_mod.resolve_platform_subtraction_modes({"ont": conv_ont}, mode="auto", target_count=2),
                {"ont": "auto"},
            )

    def test_p0_1_minimap_filter_passthrough_and_p1_2_paralog_and_50kb_guards(self):
        import random

        rng = random.Random(202612)
        chr_seq = "".join(rng.choices("ACGT", k=150_000)) + ("N" * 100) + "".join(rng.choices("ACGT", k=149_900))
        b3 = self.base / "b3.fa"
        b3.write_text(f">chr1\n{chr_seq}\n")
        reads_fa = self.base / "ont.fa"
        reads_fa.write_text(
            f">interior\n{chr_seq[120000:122000]}\n"
            f">near_end\n{chr_seq[1000:3000]}\n"
        )
        conv = refinement_reads.prepare_fasta([str(reads_fa)], self.base / "conv")
        bin_dir = self.base / "bin"
        bin_dir.mkdir()
        counter = self.base / "mm.count"
        _write_fake_minimap2(bin_dir, counter)
        with mock.patch.dict(os.environ, {"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")}):
            entry = read_sub_mod.prepare_read_subtraction(
                conv, b3, "ont", mode="auto", policy={"minimap_filter": "0.005"}
            )
            receipt = json.loads(Path(entry["receipt_path"]).read_text())
            argv = receipt["minimap2"]["argv"]
            self.assertEqual(argv[argv.index("-f") + 1], "0.005")
            self.assertEqual(argv[argv.index("-U") + 1], "50,500")
            self.assertEqual(entry["minimap_filter"], "0.005")
            self.assertIsNotNone(entry["terminal_safe"])

        # P1-2: Edit within 50kb of left end must be rejected
        b3_sha = sha256_file(b3)
        def write_pub(name, b4_seq, edit_start, edit_end):
            pub = self.base / name
            pub.mkdir(parents=True, exist_ok=True)
            b4 = pub / "assembly.fa"
            b4.write_text(f">chr1\n{b4_seq}\n")
            b4_len = len(b4_seq)
            rep_len = b4_len - (edit_start + (len(chr_seq) - edit_end))
            lifts = [
                {"kind": "retained", "baseline_start": 0, "baseline_end": edit_start, "output_start": 0, "output_end": edit_start},
                {"kind": "replacement", "edit_id": "e1", "baseline_start": edit_start, "baseline_end": edit_end, "output_start": edit_start, "output_end": edit_start + rep_len},
                {"kind": "retained", "baseline_start": edit_end, "baseline_end": len(chr_seq), "output_start": edit_start + rep_len, "output_end": b4_len},
            ]
            fp = {
                "schema": "cgat.refined-final-path",
                "schema_version": 1,
                "tool": "degap",
                "baseline": {"final_path_sha256": "0" * 64, "assembly_sha256": b3_sha},
                "original_gaps": [{"gap_id": "g1", "chromosome": "chr1", "start": edit_start, "end": edit_end}],
                "edits": [{"edit_id": "e1", "chromosome": "chr1", "start": edit_start, "end": edit_end, "gap_ids": ["g1"]}],
                "chromosomes": [{"chr": "chr1", "length": b4_len, "sha256": hashlib.sha256(b4_seq.encode()).hexdigest(), "coordinate_lift": lifts}],
            }
            fp_p = pub / "final_path.json"
            fp_p.write_text(json.dumps(fp, sort_keys=True))
            prov = {
                "schema": "cgat.refinement-publication",
                "schema_version": 1,
                "tool": "degap",
                "baseline": fp["baseline"],
                "artifacts": {"assembly.fa": sha256_file(b4), "final_path.json": sha256_file(fp_p)},
            }
            (pub / "provenance.json").write_text(json.dumps(prov, sort_keys=True))
            return b4

        b4_near = write_pub("pub_near50k", chr_seq[:20000] + ("ACGT" * 25) + chr_seq[20100:], 20000, 20100)
        ok_near, reason_near = read_sub_mod.verify_step3_to_step4_ancestry(b4_near, b3_sha, step3_baseline=b3)
        self.assertFalse(ok_near)
        self.assertEqual(reason_near, "left_end_within_50kb_modified")

        # P1-2: Inserting a 1,000 bp paralogous copy of chr_seq[80000:81000] must trigger paralog detection (real minimap2)
        if shutil.which("minimap2"):
            paralog_ins = chr_seq[80000:81000]
            b4_par = write_pub("pub_paralog", chr_seq[:150000] + paralog_ins + chr_seq[150100:], 150000, 150100)
            ok_par, reason_par = read_sub_mod.verify_step3_to_step4_ancestry(b4_par, b3_sha, step3_baseline=b3)
            self.assertFalse(ok_par)
            self.assertEqual(reason_par, "inserted_sequence_paralog_detected")

            novel_ins = "".join(rng.choices("ACGT", k=1000))
            b4_nov = write_pub("pub_novel", chr_seq[:150000] + novel_ins + chr_seq[150100:], 150000, 150100)
            ok_nov, reason_nov = read_sub_mod.verify_step3_to_step4_ancestry(b4_nov, b3_sha, step3_baseline=b3)
            self.assertTrue(ok_nov, reason_nov)

    @unittest.skipUnless(shutil.which("minimap2") and shutil.which("samtools"), "requires minimap2 and samtools")
    def test_p1_1_terminal_safe_v2_cache_matches_v1_full_library_exactly(self):
        import random
        import subprocess

        rng = random.Random(202699)
        chr_seq = "".join(rng.choices("ACGT", k=800_000))
        ref_fa = self.base / "ref.fa"
        ref_fa.write_text(f">chr1\n{chr_seq}\n")
        subprocess.run(["samtools", "faidx", str(ref_fa)], check=True)
        bed = self.base / "targets.bed"
        bed.write_text("chr1\t0\t50000\nchr1\t750000\t800000\n")

        raw_reads = self.base / "reads.fa"
        raw_reads.write_text(
            f">term_left\n{'TTTAGGG' * 40}{chr_seq[0:5000]}\n"
            f">term_right\n{chr_seq[795000:800000]}{'CCCTAAA' * 40}\n"
            f">deep_interior\n{chr_seq[400000:406000]}\n"
        )
        conv = refinement_reads.prepare_fasta([str(raw_reads)], self.base / "conv_v2")
        policy = {"minimap_filter": "0.005"}
        sub_entry = read_sub_mod.prepare_read_subtraction(conv, ref_fa, "ont", mode="auto", policy=policy)
        self.assertEqual(sub_entry["counts"]["subtracted"], 1)  # deep_interior subtracted

        # Policy mismatch MUST fail closed (return None -> fallback to v1 full library)
        self.assertIsNone(
            read_sub_mod.find_verified_terminal_safe_pool(conv, ref_fa, "ont", policy={"minimap_filter": "0.001"})
        )
        spec = read_sub_mod.find_verified_terminal_safe_pool(conv, ref_fa, "ont", policy=policy)
        self.assertIsNotNone(spec)
        self.assertEqual(spec["pool_kind"], "terminal_safe")
        self.assertEqual(spec["reads"], 2)  # deep_interior excluded, both terminal reads retained

        cache = align_cache.TelomereAlignmentCache(self.base / "tel_cache")
        lineage = {"parent_path": str(ref_fa), "reference_fai_sha256": sha256_file(self.base / "ref.fa.fai")}
        common = dict(
            ref_fasta=ref_fa,
            ref_fai=self.base / "ref.fa.fai",
            targets_bed=bed,
            converted_fasta=Path(conv["fasta"]),
            conversion_binding=conv["binding"],
            platform="ont",
            mapper=Path(shutil.which("minimap2")),
            samtools=Path(shutil.which("samtools")),
            mapper_policy=policy,
            threads=2,
            parent_lineage=lineage,
            target_ends=["chr1.L", "chr1.R"],
            cwd=self.base,
            log_path=self.base / "cache.log",
        )
        res_v1 = cache.get_or_produce(**common)
        res_v2 = cache.get_or_produce(**common, subset_spec=spec)
        self.assertNotEqual(res_v1.key, res_v2.key)
        r1 = json.loads(res_v1.producer_receipt_path.read_text(encoding="utf-8"))
        r2 = json.loads(res_v2.producer_receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(r1["binding"]["schema"], align_cache.KEY_SCHEMA)
        self.assertEqual(r2["binding"]["schema"], align_cache.KEY_SCHEMA_V2)
        align_cache.validate_producer_receipt(res_v2.producer_receipt_path, res_v2.producer_receipt_sha256)

        def sam_records(res):
            with res.open_stream() as st:
                return [
                    line.decode("utf-8").split("\t")[:10]
                    for line in st
                    if not line.startswith(b"@")
                ]

        self.assertEqual(sam_records(res_v2), sam_records(res_v1))
        self.assertEqual(len(sam_records(res_v2)), 2)


class TerminalWindowParalogAuditTests(unittest.TestCase):
    def setUp(self):
        import random

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.rng = random.Random(20261210)

        # 500 kb chromosome with an interior 100 bp gap at [300_000, 300_100].
        # Left 100 kb window: [0, 100_000)
        # Left pad buffer: [100_000, 110_000)
        # Deep interior: [110_000, 390_000)
        # Right pad buffer: [390_000, 400_000)
        # Right 100 kb window: [400_000, 500_000)
        self.chr1_seq = (
            "".join(self.rng.choices("ACGT", k=300_000))
            + ("N" * 100)
            + "".join(self.rng.choices("ACGT", k=199_900))
        )
        self.assertEqual(len(self.chr1_seq), 500_000)

        self.b3 = self.base / "b3.fa"
        # Write wrapped 80 bp FASTA to match production genomes.
        self._write_wrapped_fasta(self.b3, [("chr1", self.chr1_seq)])
        self.b3_sha = sha256_file(self.b3)

    @staticmethod
    def _write_wrapped_fasta(path: Path, records: list[tuple[str, str]], width: int = 80) -> None:
        with path.open("w", encoding="utf-8") as handle:
            for name, seq in records:
                handle.write(f">{name}\n")
                for idx in range(0, len(seq), width):
                    handle.write(seq[idx : idx + width] + "\n")

    def _write_pub(
        self,
        name: str,
        *,
        b3_path: Path,
        b3_records: list[tuple[str, str]],
        edit_chr: str,
        edit_start: int,
        edit_end: int,
        inserted_seq: str,
    ) -> tuple[Path, dict]:
        pub = self.base / name
        pub.mkdir(parents=True, exist_ok=True)
        b3_sha = sha256_file(b3_path)
        b4_records: list[tuple[str, str]] = []
        chrom_entries: list[dict] = []
        for cname, cseq in b3_records:
            clen = len(cseq)
            if cname == edit_chr:
                b4_seq = cseq[:edit_start] + inserted_seq + cseq[edit_end:]
                b4_len = len(b4_seq)
                rep_len = len(inserted_seq)
                lifts = [
                    {
                        "kind": "retained",
                        "baseline_start": 0,
                        "baseline_end": edit_start,
                        "output_start": 0,
                        "output_end": edit_start,
                    },
                    {
                        "kind": "replacement",
                        "edit_id": "edit-1",
                        "baseline_start": edit_start,
                        "baseline_end": edit_end,
                        "output_start": edit_start,
                        "output_end": edit_start + rep_len,
                    },
                    {
                        "kind": "retained",
                        "baseline_start": edit_end,
                        "baseline_end": clen,
                        "output_start": edit_start + rep_len,
                        "output_end": b4_len,
                    },
                ]
                b4_records.append((cname, b4_seq))
                chrom_entries.append(
                    {
                        "chr": cname,
                        "length": b4_len,
                        "sha256": hashlib.sha256(b4_seq.encode()).hexdigest(),
                        "coordinate_lift": lifts,
                    }
                )
            else:
                b4_records.append((cname, cseq))
                chrom_entries.append(
                    {
                        "chr": cname,
                        "length": clen,
                        "sha256": hashlib.sha256(cseq.encode()).hexdigest(),
                        "coordinate_lift": [
                            {
                                "kind": "retained",
                                "baseline_start": 0,
                                "baseline_end": clen,
                                "output_start": 0,
                                "output_end": clen,
                            }
                        ],
                    }
                )
        b4_path = pub / "assembly.fa"
        self._write_wrapped_fasta(b4_path, b4_records)
        baseline_obj = {"final_path_sha256": "0" * 64, "assembly_sha256": b3_sha}
        final_path = {
            "schema": "cgat.refined-final-path",
            "schema_version": 1,
            "tool": "degap",
            "baseline": baseline_obj,
            "original_gaps": [
                {"gap_id": "gap-1", "chromosome": edit_chr, "start": edit_start, "end": edit_end}
            ],
            "edits": [
                {
                    "edit_id": "edit-1",
                    "chromosome": edit_chr,
                    "start": edit_start,
                    "end": edit_end,
                    "gap_ids": ["gap-1"],
                }
            ],
            "chromosomes": chrom_entries,
        }
        fp_path = pub / "final_path.json"
        fp_path.write_text(json.dumps(final_path, sort_keys=True, indent=2), encoding="utf-8")
        prov = {
            "schema": "cgat.refinement-publication",
            "schema_version": 1,
            "tool": "degap",
            "baseline": baseline_obj,
            "artifacts": {
                "assembly.fa": sha256_file(b4_path),
                "final_path.json": sha256_file(fp_path),
            },
        }
        (pub / "provenance.json").write_text(json.dumps(prov, sort_keys=True, indent=2), encoding="utf-8")
        return b4_path, final_path

    def test_streaming_terminal_target_extractor_edge_cases(self):
        # Covers wrapped multi-line, lowercase/uppercase, empty lines, short contig (< window),
        # mid contig (slice < L < 2*slice), exact boundary (L == 2*slice), just above boundary (L == 2*slice + 1).
        win = 100
        pad = 20
        slice_bp = win + pad  # 120; 2*slice_bp = 240
        seq_short = "".join(self.rng.choices("acgtACGT", k=80))
        seq_mid = "".join(self.rng.choices("acgtACGT", k=175))
        seq_exact = "".join(self.rng.choices("acgtACGT", k=2 * slice_bp))
        seq_split = "".join(self.rng.choices("acgtACGT", k=2 * slice_bp + 1))

        in_fa = self.base / "edge_cases.fa"
        lines = ["\n", ">short:1|a desc\n"]
        for i in range(0, len(seq_short), 17):
            lines.append(seq_short[i : i + 17] + "\n")
            if i == 17:
                lines.append("   \n")
        lines.append("\n>mid.contig\n")
        for i in range(0, len(seq_mid), 23):
            lines.append(seq_mid[i : i + 23] + "\n")
        lines.append(">exact_2slice\n")
        for i in range(0, len(seq_exact), 19):
            lines.append(seq_exact[i : i + 19] + "\n")
        lines.append(">split_2slice_plus_1\n")
        for i in range(0, len(seq_split), 29):
            lines.append(seq_split[i : i + 29] + "\n")
        in_fa.write_text("".join(lines), encoding="utf-8")

        out_fa = self.base / "targets.fa"
        tmap = read_sub_mod._write_terminal_window_targets(
            in_fa, out_fa, terminal_window_bp=win, pad_bp=pad
        )

        # Parse emitted synthetic targets
        emitted: dict[str, str] = {}
        cur = None
        for line in out_fa.read_text(encoding="utf-8").splitlines():
            if line.startswith(">"):
                cur = line[1:].strip()
                emitted[cur] = ""
            elif cur is not None:
                emitted[cur] += line.strip()

        self.assertEqual(len(tmap), 5)
        self.assertEqual(tmap["t0"], ("short:1|a", len(seq_short), 0))
        self.assertEqual(emitted["t0"], seq_short)
        self.assertEqual(tmap["t1"], ("mid.contig", len(seq_mid), 0))
        self.assertEqual(emitted["t1"], seq_mid)
        self.assertEqual(tmap["t2"], ("exact_2slice", len(seq_exact), 0))
        self.assertEqual(emitted["t2"], seq_exact)
        self.assertEqual(tmap["t3"], ("split_2slice_plus_1", len(seq_split), 0))
        self.assertEqual(emitted["t3"], seq_split[:slice_bp])
        self.assertEqual(tmap["t4"], ("split_2slice_plus_1", len(seq_split), len(seq_split) - slice_bp))
        self.assertEqual(emitted["t4"], seq_split[-slice_bp:])

    def test_terminal_window_bp_fail_closed_validation_and_missing_b3(self):
        b4, fp = self._write_pub(
            "pub_val",
            b3_path=self.b3,
            b3_records=[("chr1", self.chr1_seq)],
            edit_chr="chr1",
            edit_start=300_000,
            edit_end=300_100,
            inserted_seq=self.chr1_seq[200_000:202_000],
        )
        for bad in (0, -1, -100_000, True, False, 1.5, "100000"):
            with self.assertRaises(ValueError, msg=f"audit_inserted_sequence_paralogs must reject {bad!r}"):
                read_sub_mod.audit_inserted_sequence_paralogs(
                    self.b3, b4, fp, terminal_window_bp=bad
                )
            with self.assertRaises(ValueError, msg=f"verify_step3_to_step4_ancestry must reject {bad!r}"):
                read_sub_mod.verify_step3_to_step4_ancestry(
                    b4, self.b3_sha, step3_baseline=self.b3, terminal_window_bp=bad
                )

        # Missing / unreadable step3_baseline fails closed
        ok_missing, hits_missing = read_sub_mod.audit_inserted_sequence_paralogs(
            self.base / "does_not_exist.fa", b4, fp
        )
        self.assertFalse(ok_missing)
        self.assertEqual(hits_missing[0][0], "step3_baseline_unreadable")

        empty_b3 = self.base / "empty_b3.fa"
        empty_b3.write_text("", encoding="utf-8")
        ok_empty, hits_empty = read_sub_mod.audit_inserted_sequence_paralogs(empty_b3, b4, fp)
        self.assertFalse(ok_empty)
        self.assertEqual(hits_empty[0][0], "step3_baseline_empty")

    @unittest.skipUnless(shutil.which("minimap2"), "requires minimap2")
    def test_interior_paralog_allowed_default_and_rejected_when_full_genome(self):
        # Insert 2 kb copy of deep interior chr1[200_000:202_000] into gap at chr1:300_000..300_100.
        b4, _ = self._write_pub(
            "pub_interior_paralog",
            b3_path=self.b3,
            b3_records=[("chr1", self.chr1_seq)],
            edit_chr="chr1",
            edit_start=300_000,
            edit_end=300_100,
            inserted_seq=self.chr1_seq[200_000:202_000],
        )
        # Default terminal_window_bp=100_000 allows deep-interior paralog
        ok_def, reason_def = read_sub_mod.verify_step3_to_step4_ancestry(
            b4, self.b3_sha, step3_baseline=self.b3
        )
        self.assertTrue(ok_def, reason_def)
        self.assertEqual(reason_def, "gap_interior_only_edits")

        # Explicit terminal_window_bp=None preserves whole-genome audit and rejects it
        ok_full, reason_full = read_sub_mod.verify_step3_to_step4_ancestry(
            b4, self.b3_sha, step3_baseline=self.b3, terminal_window_bp=None
        )
        self.assertFalse(ok_full)
        self.assertEqual(reason_full, "inserted_sequence_paralog_detected")

    @unittest.skipUnless(shutil.which("minimap2"), "requires minimap2")
    def test_left_right_terminal_boundary_straddling_and_pad_buffer_paralogs(self):
        # 1. Left terminal paralog chr1[80_000:81_000] -> REJECTED
        b4_left, fp_left = self._write_pub(
            "pub_left_term",
            b3_path=self.b3,
            b3_records=[("chr1", self.chr1_seq)],
            edit_chr="chr1",
            edit_start=300_000,
            edit_end=300_100,
            inserted_seq=self.chr1_seq[80_000:81_000],
        )
        ok_l, reason_l = read_sub_mod.verify_step3_to_step4_ancestry(
            b4_left, self.b3_sha, step3_baseline=self.b3
        )
        self.assertFalse(ok_l)
        self.assertEqual(reason_l, "inserted_sequence_paralog_detected")
        ok_la, hits_la = read_sub_mod.audit_inserted_sequence_paralogs(self.b3, b4_left, fp_left)
        self.assertFalse(ok_la)
        self.assertEqual(hits_la[0][0], "chr1")

        # 2. Right terminal paralog chr1[420_000:421_000] -> REJECTED with full-chromosome coordinates!
        b4_right, fp_right = self._write_pub(
            "pub_right_term",
            b3_path=self.b3,
            b3_records=[("chr1", self.chr1_seq)],
            edit_chr="chr1",
            edit_start=300_000,
            edit_end=300_100,
            inserted_seq=self.chr1_seq[420_000:421_000],
        )
        ok_r, reason_r = read_sub_mod.verify_step3_to_step4_ancestry(
            b4_right, self.b3_sha, step3_baseline=self.b3
        )
        self.assertFalse(ok_r)
        self.assertEqual(reason_r, "inserted_sequence_paralog_detected")
        ok_ra, hits_ra = read_sub_mod.audit_inserted_sequence_paralogs(
            self.b3, b4_right, fp_right, margin_bp=0
        )
        self.assertFalse(ok_ra)
        self.assertEqual(hits_ra[0][0], "chr1")
        self.assertGreaterEqual(hits_ra[0][1], 419_900)
        self.assertLessEqual(hits_ra[0][2], 421_100)

        # 3. Boundary-straddling paralogs (proving pad_bp prevents boundary truncation blind spots):
        #    Left boundary: chr1[99_500:100_500]; Right boundary: chr1[399_500:400_500]
        for label, seg in (
            ("pub_straddle_left", self.chr1_seq[99_500:100_500]),
            ("pub_straddle_right", self.chr1_seq[399_500:400_500]),
        ):
            b4_s, _ = self._write_pub(
                label,
                b3_path=self.b3,
                b3_records=[("chr1", self.chr1_seq)],
                edit_chr="chr1",
                edit_start=300_000,
                edit_end=300_100,
                inserted_seq=seg,
            )
            ok_s, reason_s = read_sub_mod.verify_step3_to_step4_ancestry(
                b4_s, self.b3_sha, step3_baseline=self.b3
            )
            self.assertFalse(ok_s, f"{label} should be rejected")
            self.assertEqual(reason_s, "inserted_sequence_paralog_detected")

        # 4. Just-outside-boundary paralogs inside pad_bp buffer -> ALLOWED!
        #    Left pad: chr1[101_000:102_500]; Right pad: chr1[397_500:399_000]
        for label, seg in (
            ("pub_pad_left", self.chr1_seq[101_000:102_500]),
            ("pub_pad_right", self.chr1_seq[397_500:399_000]),
        ):
            b4_p, _ = self._write_pub(
                label,
                b3_path=self.b3,
                b3_records=[("chr1", self.chr1_seq)],
                edit_chr="chr1",
                edit_start=300_000,
                edit_end=300_100,
                inserted_seq=seg,
            )
            ok_p, reason_p = read_sub_mod.verify_step3_to_step4_ancestry(
                b4_p, self.b3_sha, step3_baseline=self.b3
            )
            self.assertTrue(ok_p, f"{label} should be allowed, got {reason_p}")
            self.assertEqual(reason_p, "gap_interior_only_edits")

    @unittest.skipUnless(shutil.which("minimap2"), "requires minimap2")
    def test_short_chromosome_and_special_character_names_without_collision(self):
        # Short chromosome (150 kb <= 2*(100kb+10kb)) + special chars ':', '|', '.' in chromosome names
        short_name = "chr_short:1-150k|hap1.v2"
        long_name = "chr_long:1-500k|hap1.v2"
        short_seq = "".join(self.rng.choices("ACGT", k=150_000))
        records = [(long_name, self.chr1_seq), (short_name, short_seq)]
        b3_multi = self.base / "b3_multi.fa"
        self._write_wrapped_fasta(b3_multi, records)
        b3_multi_sha = sha256_file(b3_multi)

        # Insert 1 kb sequence matching middle of short chromosome (74_500..75_500) -> caught!
        b4_short_par, fp_short_par = self._write_pub(
            "pub_short_par",
            b3_path=b3_multi,
            b3_records=records,
            edit_chr=long_name,
            edit_start=300_000,
            edit_end=300_100,
            inserted_seq=short_seq[74_500:75_500],
        )
        ok_sp, reason_sp = read_sub_mod.verify_step3_to_step4_ancestry(
            b4_short_par, b3_multi_sha, step3_baseline=b3_multi
        )
        self.assertFalse(ok_sp)
        self.assertEqual(reason_sp, "inserted_sequence_paralog_detected")
        ok_spa, hits_spa = read_sub_mod.audit_inserted_sequence_paralogs(
            b3_multi, b4_short_par, fp_short_par, margin_bp=0
        )
        self.assertFalse(ok_spa)
        self.assertEqual(hits_spa[0][0], short_name)
        self.assertGreaterEqual(hits_spa[0][1], 74_400)
        self.assertLessEqual(hits_spa[0][2], 75_600)

        # Deep-interior paralog on special-char long chromosome -> allowed!
        b4_long_int, _ = self._write_pub(
            "pub_long_int_special",
            b3_path=b3_multi,
            b3_records=records,
            edit_chr=long_name,
            edit_start=300_000,
            edit_end=300_100,
            inserted_seq=self.chr1_seq[220_000:222_000],
        )
        ok_li, reason_li = read_sub_mod.verify_step3_to_step4_ancestry(
            b4_long_int, b3_multi_sha, step3_baseline=b3_multi
        )
        self.assertTrue(ok_li, reason_li)

    @unittest.skipUnless(shutil.which("minimap2"), "requires minimap2")
    def test_end_to_end_step3_to_step4_reuse_with_deep_interior_paralog_insertion(self):
        # End-to-end with real minimap2: Step3 runs ReadSubtraction once; Step4 inserts a 2 kb
        # deep-interior paralog (chr1[200_000:202_000]) at chr1:300_000..300_100 and reuses Step3's
        # ReadSubtraction cache in BOTH prepare_read_subtraction and find_verified_terminal_safe_pool
        # with ZERO second ReadSubtraction run!
        raw_reads = self.base / "e2e_hifi.fa"
        raw_reads.write_text(
            f">term_left\n{'TTTAGGG' * 30}{self.chr1_seq[0:4000]}\n"
            f">term_right\n{self.chr1_seq[496_000:500_000]}{'CCCTAAA' * 30}\n"
            f">deep_interior\n{self.chr1_seq[150_000:155_000]}\n",
            encoding="utf-8",
        )
        conv = refinement_reads.prepare_fasta([str(raw_reads)], self.base / "e2e_conv")
        policy = {"minimap_filter": "0.005"}

        _, read_sub = read_sub_mod._load_degap_modules()
        with mock.patch.object(read_sub, "run", wraps=read_sub.run) as spy_run:
            step3_entry = read_sub_mod.prepare_read_subtraction(
                conv,
                self.b3,
                "hifi",
                mode="auto",
                threads=2,
                policy=policy,
                motif="TTTAGGG",
                allow_step3_reuse=False,
            )
            self.assertFalse(step3_entry["cache_hit"])
            self.assertFalse(step3_entry["reused_from_step3"])
            self.assertEqual(spy_run.call_count, 1)

            b4_paralog_interior, _ = self._write_pub(
                "pub_e2e_interior_paralog",
                b3_path=self.b3,
                b3_records=[("chr1", self.chr1_seq)],
                edit_chr="chr1",
                edit_start=300_000,
                edit_end=300_100,
                inserted_seq=self.chr1_seq[200_000:202_000],
            )
            step4_entry = read_sub_mod.prepare_read_subtraction(
                conv,
                b4_paralog_interior,
                "hifi",
                mode="auto",
                threads=2,
                policy=policy,
                motif="TTTAGGG",
                allow_step3_reuse=True,
            )
            self.assertTrue(step4_entry["cache_hit"])
            self.assertTrue(step4_entry["reused_from_step3"])
            self.assertEqual(step4_entry["reuse_reason"], "gap_interior_only_edits")
            self.assertEqual(step4_entry["receipt_sha256"], step3_entry["receipt_sha256"])
            self.assertEqual(spy_run.call_count, 1, "Step4 must NOT rerun whole-genome ReadSubtraction")

            ts_spec = read_sub_mod.find_verified_terminal_safe_pool(
                conv,
                b4_paralog_interior,
                "hifi",
                policy=policy,
                allow_step3_reuse=True,
                threads=2,
            )
            self.assertIsNotNone(ts_spec)
            self.assertEqual(ts_spec["pool_kind"], "terminal_safe")
            self.assertEqual(ts_spec["read_subtraction_receipt_sha256"], step3_entry["receipt_sha256"])
            self.assertEqual(spy_run.call_count, 1)

            res_spec = read_sub_mod.find_verified_terminal_safe_residual(
                conv,
                b4_paralog_interior,
                "hifi",
                policy=policy,
                allow_step3_reuse=True,
                threads=2,
            )
            self.assertIsNotNone(res_spec)
            self.assertTrue(res_spec["reused_from_step3"])
            self.assertEqual(res_spec["read_subtraction_receipt_sha256"], step3_entry["receipt_sha256"])
            self.assertEqual(spy_run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
