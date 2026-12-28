"""Tests for CGAT P0 (shared species ONT quality cache), P1 (pre-subtracted degap-parts-v1 cache), and P2 (4 GiB kmer_auto_max_gb + non-DEGAP 0s native reuse)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
SERVER_DIR = TESTS_DIR.parent
TOOLS_DIR = SERVER_DIR / "tools"
for _p in (str(TESTS_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import post_lgz_telseeker
import refinement_cache as ref_cache
import refinement_native as ref_native
import refinement_presets as presets
import refinement_reads as ref_reads
from refinement_recipes import make_invocation
from refinement_tools import ToolError, fingerprint, load_lock
from run_orchestration import sha256_file
import telomere_batch
from test_refinement_native import workspace
from workspace_layout import WorkspaceLayout


class CGATPerfP0Tests(unittest.TestCase):
    def test_prepare_ont_quality_cache_dir_creates_and_refuses_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conv_dir = root / "converted" / "abc123"
            conv_dir.mkdir(parents=True)
            ont_fa = conv_dir / "reads_abc123.fa"
            ont_fa.write_text(">r1\nACGT\n")
            conv = {"fasta": str(ont_fa)}

            cache_dir = ref_reads.prepare_ont_quality_cache_dir(conv)
            self.assertEqual(cache_dir, (conv_dir / "ont-quality-cache-v1").resolve())
            self.assertTrue(cache_dir.is_dir())

            # Symlinked cache dir is refused.
            cache_dir.rmdir()
            elsewhere = root / "elsewhere"
            elsewhere.mkdir()
            cache_dir.symlink_to(elsewhere)
            with self.assertRaises(ToolError):
                ref_reads.prepare_ont_quality_cache_dir(conv)

            # Symlinked parent conversion dir is refused.
            linked_conv = root / "linked_conv"
            linked_conv.symlink_to(conv_dir)
            with self.assertRaises(ToolError):
                ref_reads.prepare_ont_quality_cache_dir({"fasta": str(linked_conv / "reads_abc123.fa")})

    def test_degap_ont_quality_cache_propagated_to_gapfiller_and_telseeker_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            workspace(ws)
            conv_dir = root / "converted" / "ont_key"
            conv_dir.mkdir(parents=True)
            ont_fa = conv_dir / "reads_ont_key.fa"
            ont_fa.write_text(">cgat_ont_1_1\nACGTACGT\n")
            (conv_dir / "conversion.json").write_text("{}\n")
            raw_ont = root / "raw_ont.fq.gz"
            with gzip.open(raw_ont, "wt") as stream:
                stream.write("@r1\nACGTACGT\n+\nIIIIIIII\n")

            ont_conv = {"fasta": str(ont_fa), "manifest": str(conv_dir / "conversion.json")}
            expected_cache = str((conv_dir / "ont-quality-cache-v1").resolve())

            lock = load_lock()
            runtime = {"lock_sha256": fingerprint(lock)}
            baseline = root / "genome.fa"
            baseline.write_text(">chr1\n" + "A" * 100 + "N" * 200 + "C" * 100 + "\n")

            # 1. GapFiller DEGAP receives DEGAP_ONT_QUALITY_CACHE.
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DEGAP_ONT_QUALITY_CACHE", None)
                inv_degap = make_invocation(
                    "degap",
                    baseline,
                    {"hifi": [], "ont": [str(raw_ont)]},
                    root / "native_degap",
                    2,
                    runtime=runtime,
                    lock=lock,
                    shared_degap={"ont": ont_conv},
                )
            self.assertEqual(inv_degap.environment.get("DEGAP_ONT_QUALITY_CACHE"), expected_cache)

            # 2. TelSeeker DEGAP receives the EXACT SAME DEGAP_ONT_QUALITY_CACHE.
            tel_out = root / "tel_out"
            tel_out.mkdir()
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DEGAP_ONT_QUALITY_CACHE", None)
                _cmd, tel_env, _recipe = post_lgz_telseeker.invocation(
                    ws,
                    tel_out,
                    baseline,
                    "TTTAGGG",
                    {"conversions": {"ont": ont_conv}, "prepared": {"ont": [str(raw_ont)]}},
                    1,
                    8,
                    None,
                    1,
                )
            self.assertEqual(tel_env.get("DEGAP_ONT_QUALITY_CACHE"), expected_cache)

            # 3. Non-DEGAP tools do NOT receive DEGAP_ONT_QUALITY_CACHE.
            for tool in ("quartet", "tgsgapcloser", "lrgapcloser"):
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("DEGAP_ONT_QUALITY_CACHE", None)
                    inv = make_invocation(
                        tool,
                        baseline,
                        {"hifi": [], "ont": [str(ont_fa)]},
                        root / f"native_{tool}",
                        2,
                        runtime=runtime,
                        lock=lock,
                    )
                self.assertNotIn("DEGAP_ONT_QUALITY_CACHE", inv.environment)


class CGATPerfP1Tests(unittest.TestCase):
    def _fake_seqkit_split(self, call_counter):
        def fake_run(cmd, *args, **kwargs):
            self.assertEqual(cmd[:2], ["seqkit", "split"])
            call_counter.append(cmd)
            src = Path(cmd[2])
            out_dir = Path(cmd[cmd.index("-O") + 1])
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "reads.part_001.fa").write_bytes(src.read_bytes())
        return fake_run

    def test_prepare_degap_parts_for_pool_and_subtraction_cache_lock_tamper_and_zero_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sub_dir = root / "subtracted" / "sub1"
            sub_dir.mkdir(parents=True)
            sub_fa = sub_dir / "filtered_hifi.fa"
            sub_fa.write_text(">r1\nACGTACGT\n>r2\nTGCATGCA\n")
            sub_sha = sha256_file(sub_fa)
            receipt_path = sub_dir / "read-subtraction.json"
            receipt_path.write_text(json.dumps({
                "schema": "degap.read-subtraction.v1",
                "mode": "auto",
                "counts": {"output_reads": 2, "output_bp": 16},
                "output_fasta": {"path": str(sub_fa), "size": sub_fa.stat().st_size, "sha256": sub_sha},
            }))
            sub_info = {
                "mode": "auto",
                "output_fasta": str(sub_fa),
                "receipt_path": str(receipt_path),
                "receipt_sha256": sha256_file(receipt_path),
            }

            # 1. Concurrent first build invokes seqkit split strictly once under flock.
            calls = []
            with patch.object(ref_reads.subprocess, "run", side_effect=self._fake_seqkit_split(calls)):
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(pool.map(lambda _: ref_reads.prepare_degap_parts_for_subtraction(sub_info), range(4)))
            self.assertEqual(len(calls), 1)
            parts_dir = sub_dir / "degap-parts-v1"
            self.assertTrue(all(r == parts_dir for r in results))
            self.assertTrue((parts_dir / "parts.json").is_file())
            self.assertTrue((parts_dir / "chunk-00000001.fa").is_file())

            # 2. Subsequent call hits cache without calling seqkit split.
            with patch.object(ref_reads.subprocess, "run", side_effect=AssertionError("re-split cached parts")):
                self.assertEqual(ref_reads.prepare_degap_parts_for_subtraction(sub_info), parts_dir)

            # 3. Seal mismatch fails closed.
            bad_sub = dict(sub_info, receipt_sha256="0" * 64)
            with self.assertRaises(ToolError):
                ref_reads.prepare_degap_parts_for_subtraction(bad_sub)
            with self.assertRaises(ToolError):
                ref_reads.prepare_degap_parts_for_pool(sub_fa, 2, "0" * 64, expected_fasta_sha=sub_sha)

            # 4. Tampered chunk fails closed.
            chunk = parts_dir / "chunk-00000001.fa"
            chunk.chmod(0o644)
            chunk.write_text(">r1\nAAAAAAAA\n")
            with self.assertRaises(ToolError):
                ref_reads.prepare_degap_parts_for_subtraction(sub_info)

            # 5. 0-read empty subtracted pool returns None cleanly without running seqkit split.
            empty_dir = root / "subtracted" / "empty"
            empty_dir.mkdir(parents=True)
            empty_fa = empty_dir / "filtered_hifi.fa"
            empty_fa.write_bytes(b"")
            with patch.object(ref_reads.subprocess, "run", side_effect=AssertionError("split 0-read pool")):
                self.assertIsNone(ref_reads.prepare_degap_parts_for_pool(empty_fa, 0, "a" * 64))

    def test_pre_subtracted_parts_passed_to_gapfiller_and_telseeker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            workspace(ws)
            baseline = root / "genome.fa"
            baseline.write_text(">chr1\n" + "A" * 100 + "N" * 200 + "C" * 100 + "\n")
            conv_dir = root / "conv"
            conv_dir.mkdir()
            conv_fa = conv_dir / "reads_1234.fa"
            conv_fa.write_text(">r1\nACGT\n")
            (conv_dir / "conversion.json").write_text("{}\n")
            sub_dir = conv_dir / "subtracted" / "k1"
            sub_dir.mkdir(parents=True)
            sub_fa = sub_dir / "filtered_hifi.fa"
            sub_fa.write_text(">r1\nACGT\n")
            sub_receipt = sub_dir / "read-subtraction.json"
            sub_receipt.write_text("{}\n")
            sub_parts = sub_dir / "degap-parts-v1"
            sub_parts.mkdir()

            sub_info = {
                "hifi": {
                    "mode": "auto",
                    "output_fasta": str(sub_fa),
                    "receipt_path": str(sub_receipt),
                    "receipt_sha256": sha256_file(sub_receipt),
                    "baseline_fasta": str(baseline),
                    "baseline_sha256": sha256_file(baseline),
                    "parts": str(sub_parts),
                }
            }
            conv = {"hifi": {"fasta": str(conv_fa), "manifest": str(conv_dir / "conversion.json")}}
            params = {**presets.defaults(include_env=False), "kmer_mode": "on"}

            # GapFiller passes --prepared-hifi-parts <sub_parts>
            lock = load_lock()
            runtime = {"lock_sha256": fingerprint(lock)}
            inv = make_invocation(
                "degap",
                baseline,
                {"hifi": [str(conv_fa)], "ont": []},
                root / "native_gf",
                2,
                runtime=runtime,
                lock=lock,
                shared_degap=conv,
                degap_parameters=params,
                read_subtraction=sub_info,
            )
            self.assertIn("--prepared-hifi-parts", inv.command)
            self.assertEqual(inv.command[inv.command.index("--prepared-hifi-parts") + 1], str(sub_parts))

            # TelSeeker passes --prepared-hifi-parts <sub_parts>
            tel_out = root / "tel_out"
            tel_out.mkdir()
            cmd, _env, _recipe = post_lgz_telseeker.invocation(
                ws,
                tel_out,
                baseline,
                "TTTAGGG",
                {"conversions": conv, "prepared": {"hifi": [str(conv_fa)]}},
                1,
                8,
                None,
                1,
                degap_parameters=params,
                read_subtraction=sub_info,
            )
            self.assertIn("--prepared-hifi-parts", cmd)
            self.assertEqual(cmd[cmd.index("--prepared-hifi-parts") + 1], str(sub_parts))


class CGATPerfP2AndReuseTests(unittest.TestCase):
    def test_4gib_default_threshold_and_env_sh_legacy_shas_match(self):
        self.assertEqual(presets.defaults(include_env=False)["kmer_auto_max_gb"], 4.0)
        self.assertEqual(presets.defaults_telomere(include_env=False)["kmer_auto_max_gb"], 4.0)
        env_sh_text = (SERVER_DIR / "env.sh").read_text(encoding="utf-8")
        for legacy_sha in presets._LEGACY_DEFAULT_TEMPLATE_SHAS:
            self.assertIn(legacy_sha, env_sh_text)

        import stat as stat_mod

        class FakeStat:
            st_mode = stat_mod.S_IFREG | 0o644

            def __init__(self, size):
                self.st_size = size

        four_gib = 4 * (2 ** 30)
        dummy = Path(__file__)
        with patch.object(Path, "stat", return_value=FakeStat(four_gib)):
            self.assertFalse(presets.needs_degap_parts({"kmer_mode": "auto"}, dummy))
        with patch.object(Path, "stat", return_value=FakeStat(four_gib + 1)):
            self.assertTrue(presets.needs_degap_parts({"kmer_mode": "auto"}, dummy))

    def test_non_degap_refinement_and_telomere_tools_retain_zero_second_native_reuse(self):
        # 1. All 2c32af65 pre-edit adapter SHAs for files modified by P0/P1/P2 are in _COMPAT_ADAPTER_SHAS.
        pre_edit_shas = {
            "refinement_reads.py": "9185dc6496a06a4b0287e2f5c1083b92d74b372749dbd447f0ea49d57c1d02f1",
            "refinement_presets.py": "93a68f13c4ab802fc0cb0c25bc712fe4fdf96ec2456bc8492cc6abd7cd9f2dac",
            "refinement_recipes.py": "c562e5c1743065dc256f4af6443134de6e3c2bd0f8f7af1ba089825d9c2639e6",
            "refinement_degap.py": "df23875040736c4928fe4ec77f793a704e1598ed8944fee26bb4f692160d7755",
            "refinement_degap_units.py": "251258c9339ff719429292d1a356c03a2698a52c37849f8b7ce326bde57f96d9",
        }
        for filename, old_sha in pre_edit_shas.items():
            self.assertIn(old_sha, ref_cache._COMPAT_ADAPTER_SHAS.get(filename, ()), filename)

        # 2. Simulate completed quartet / tgsgapcloser / lrgapcloser publications sealed under 2c32af65 SHAs
        #    and verify validate_candidate() accepts them as 0s cache hits!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            workspace(root)
            layout = WorkspaceLayout.detect(root)
            q4 = layout.path("05_final/00_lgz/assembly.fa")
            q4.parent.mkdir(parents=True, exist_ok=True)
            q4.write_text(">chr1\n" + "ACGT" * 25 + "\n")
            q4_sha = sha256_file(q4)
            fp_path = layout.path("metadata/grt_final_path.json")
            fp_path.parent.mkdir(parents=True, exist_ok=True)
            fp_path.write_text(json.dumps({"q4_relpath": "05_final/00_lgz/assembly.fa", "q4_sha256": q4_sha}))
            fp_sha = sha256_file(fp_path)

            read_file = Path(tmp) / "hifi.fa"
            read_file.write_text(">r1\nACGTACGT\n")
            read_sha = sha256_file(read_file)
            groups = {"hifi": [str(read_file)], "ont": []}
            lock = load_lock()

            from refinement_tools import tool_runtime_sha256

            def _make_runtime_receipt(degap_rev, degap_manifest):
                return {
                    "schema": "cgat.refinement-runtime",
                    "schema_version": 1,
                    "platform": "linux-64",
                    "tools": {
                        "degap": {"revision": degap_rev, "manifest_sha256": degap_manifest},
                        "quartet": {"revision": lock["tools"]["quartet"]["revision"], "files_sha256": {"q.py": "a" * 64}},
                        "tgsgapcloser": {"revision": lock["tools"]["tgsgapcloser"]["revision"], "files_sha256": {"t.py": "b" * 64}},
                        "lrgapcloser": {"revision": lock["tools"]["lrgapcloser"]["revision"], "files_sha256": {"l.py": "c" * 64}},
                    },
                    "dependencies": {dep: {"version": "1.0", "sha256": "d" * 64} for dep in lock["dependencies"]},
                }

            runtime_2c32 = _make_runtime_receipt("bb21b307359184796c89c459870ccf2aa92f9e2e", "6" * 64)
            runtime_now = _make_runtime_receipt(
                lock["tools"]["degap"]["revision"], lock["tools"]["degap"]["manifest_sha256"]
            )

            for tool, code in (("quartet", "03_quartet"), ("tgsgapcloser", "02_tgsgapcloser"), ("lrgapcloser", "04_lrgapcloser")):
                run_id = hashlib.sha256(tool.encode()).hexdigest()[:32]
                defn = lock["tools"][tool]
                # Exact 2c32af65 per-tool runtime digest (computed from pre-bump degap runtime!)
                rt_sha_2c32 = tool_runtime_sha256(runtime_2c32, tool)
                self.assertEqual(rt_sha_2c32, tool_runtime_sha256(runtime_now, tool))

                # Build adapter_sources using pre-edit SHAs for edited files and current SHAs for untouched ones.
                adapter_sources = {
                    name: pre_edit_shas.get(name, sha256_file(TOOLS_DIR / name))
                    for name in ref_native.ADAPTER_FILES
                }
                recipe = {
                    "name": defn["recipe"],
                    "tool": tool,
                    "version": defn["version"],
                    "revision": defn["revision"],
                    "runtime_sha256": rt_sha_2c32,
                    "parameters": defn.get("parameters", {}),
                    "packaging_patches": defn.get("patches", []),
                    **({"driver_patch": defn["driver_patch"]} if tool == "lrgapcloser" else {}),
                    "adapter_sources": adapter_sources,
                    "baseline_final_path_sha256": fp_sha,
                    "baseline_sha256": q4_sha,
                    "baseline_source_files": [{"path_scope": "workspace", "fasta_path": "05_final/00_lgz/assembly.fa", "fasta_sha256": q4_sha}],
                    "reads": [{"technology": "hifi", "path": str(read_file.resolve()), "sha256": read_sha}],
                }
                recipe_sha = fingerprint(recipe)

                pub_dir = layout.path(f"05_final/{code}")
                pub_dir.mkdir(parents=True, exist_ok=True)
                (pub_dir / "assembly.fa").write_bytes(q4.read_bytes())
                (pub_dir / "sources.tsv").write_text("path_scope\tfasta_path\tfasta_sha256\n")
                (pub_dir / "remaining_gaps.tsv").write_text("chr\tstart\tend\n")
                (pub_dir / "final_path.json").write_text(json.dumps({
                    "schema": "cgat.refined-final-path",
                    "schema_version": 1,
                    "tool": tool,
                    "recipe_sha256": recipe_sha,
                    "baseline": q4_sha,
                }))
                pub_artifacts = {n: sha256_file(pub_dir / n) for n in ("assembly.fa", "final_path.json", "sources.tsv", "remaining_gaps.tsv")}

                job_dir = layout.path(f"04_refinement/{code}/02_jobs/{run_id}")
                job_dir.mkdir(parents=True, exist_ok=True)
                native_rep = job_dir / "report.txt"
                native_rep.write_text("ok\n")
                exec_artifacts = {native_rep.relative_to(root).as_posix(): sha256_file(native_rep)}

                prov = {
                    "schema": "cgat.refinement-publication",
                    "schema_version": 1,
                    "tool": tool,
                    "run_id": run_id,
                    "status": "completed",
                    "baseline": q4_sha,
                    "artifacts": pub_artifacts,
                    "execution": {
                        "status": "success",
                        "tool": tool,
                        "run_id": run_id,
                        "native_executed": True,
                        "native_outcome": "completed",
                        "recipe": recipe,
                        "recipe_sha256": recipe_sha,
                        "artifacts": exec_artifacts,
                    },
                }
                prov_path = pub_dir / "provenance.json"
                prov_path.write_text(json.dumps(prov))
                (job_dir / "invocation.json").write_text(json.dumps({
                    "status": "published",
                    "tool": tool,
                    "run_id": run_id,
                    "recipe_sha256": recipe_sha,
                    "provenance_sha256": sha256_file(prov_path),
                }))

                # Unmocked production validate_candidate() must hit 0s cache reuse!
                hit = ref_cache.validate_candidate(root, tool, groups, pub_dir, runtime_now, lock)
                self.assertIsNotNone(hit, f"{tool} failed unmocked 0s native reuse after P0/P1/P2 edit!")
                self.assertTrue(hit["cache_hit"])

        # 3. Published teloclip + telocomp batch still hits 0s cache reuse after gapfill.default.toml change.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws_tel"
            workspace(root)
            layout = WorkspaceLayout.detect(root)
            read_file = Path(tmp) / "hifi_tel.fa"
            read_file.write_text(">r1\nACGT\n")
            alias = str(read_file.absolute())
            target = str(read_file.resolve())
            lineage = {"parent_id": "lgz", "assembly_sha256": "a" * 64}
            seal = {"parent": "seal1"}
            counts = {"skip": None, "targets": ["chr1.L"]}
            report_dir = layout.path("06_report/telomere")
            report_dir.mkdir(parents=True, exist_ok=True)
            (report_dir / "index.html").write_text("<html>ok</html>")
            (layout.path("06_report/report.html")).write_text("<html>overview</html>")
            imm_variants = {}
            catalog = {}
            tools_state = {}
            for tool in ("teloclip", "telocomp"):
                attempt = hashlib.sha256(tool.encode()).hexdigest()[:32]
                key = f"tel-lgz-{tool}"
                details = layout.path(f"05_final/details/telomere/{key}")
                details.mkdir(parents=True, exist_ok=True)
                (details / "assembly.fa").write_text(">chr1\nACGT\n")
                (details / "provenance.json").write_text(json.dumps({
                    "attempt": attempt,
                    "parent": lineage,
                    "admission_policy": telomere_batch.ADMISSION_POLICY_VERSION,
                    "recipe": {"mapper_policy": {}, "target_ends": ["chr1.L"]},
                }))
                direct_name = f"{layout.result_prefix or root.name}.{key}.fa"
                (layout.path(f"05_final/{direct_name}")).write_text(">chr1\nACGT\n")
                imm_rel = f"04_refinement/automatic/telomere/lgz/{tool}/04_accepted/{attempt}"
                imm_dir = layout.path(imm_rel)
                imm_dir.mkdir(parents=True, exist_ok=True)
                (imm_dir / "provenance.json").write_text("{}")
                imm_variants[key] = {"dir": imm_rel}
                catalog[key] = [key, "telomere", tool, "lgz", "extended", direct_name]
                tools_state[tool] = {"status": "published", "attempt": attempt}

            state = {
                "schema": "cgat.telomere-batch.v2",
                "exit_code": 0,
                "parent": lineage,
                "seal": seal,
                "tools": tools_state,
                "report": "06_report/telomere",
                "immutable_variants": imm_variants,
                "catalog": catalog,
                "read_aliases": {alias: target},
                "read_manifest": [{"technology": "hifi", "path": target}],
            }
            request = {"selected": ["teloclip", "telocomp"], "groups": {"hifi": [alias], "ont": []}}
            self.assertTrue(telomere_batch._can_reuse_published_batch(layout, request, lineage, seal, counts, state))
            # Even an old zero-admission publication needs re-scoring under the new gate.
            prov = details / "provenance.json"
            prov.write_text(json.dumps(dict(json.loads(prov.read_text()), admission_policy="cgat.telomere-admission.v2")))
            self.assertFalse(telomere_batch._can_reuse_published_batch(layout, request, lineage, seal, counts, state))


class CGATRound2ReviewFixTests(unittest.TestCase):
    """Regression tests closing all CGAT-side P1/P2 findings from independent review."""

    def test_p1_1_large_parts_truncation_and_manifest_tamper_fail_closed_in_cgat_and_degap(self):
        degap_bin = str(TOOLS_DIR / "degap_core" / "bin")
        if degap_bin not in sys.path:
            sys.path.insert(0, degap_bin)
        import ExternalReads as degap_ext

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conv_dir = root / "converted" / ("a" * 64)
            conv_dir.mkdir(parents=True)
            big_fa = conv_dir / "reads_aaaaaaaaaaaaaaaa.fa"
            # >= 1 MiB single-record normalized FASTA
            big_fa.write_text(">cgat_aaaaaaaaaaaaaaaa_1_1\n" + ("ACGT" * 280_000) + "\n")
            seal = "b" * 64

            def fake_seqkit(cmd, check=True, **_kw):
                out_dir = Path(cmd[cmd.index("-O") + 1])
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "reads.part_001.fa").write_bytes(big_fa.read_bytes())

            with patch.object(ref_reads.subprocess, "run", side_effect=fake_seqkit):
                parts_dir = ref_reads.prepare_degap_parts_for_pool(
                    big_fa, 1, seal, expected_fasta_sha=sha256_file(big_fa)
                )
            self.assertEqual(parts_dir, conv_dir / "degap-parts-v1")
            manifest = parts_dir / "parts.json"
            chunk = parts_dir / "chunk-00000001.fa"
            orig_manifest_bytes = manifest.read_bytes()
            orig_chunk_bytes = chunk.read_bytes()
            rec = json.loads(orig_manifest_bytes)
            self.assertEqual(rec["digest_mode"], "stat-v2")

            # Warm cache hit succeeds in BOTH CGAT and DEGAP ExternalReads
            with patch.object(ref_reads.subprocess, "run", side_effect=AssertionError("must reuse")):
                self.assertEqual(ref_reads.prepare_degap_parts_for_pool(big_fa, 1, seal), parts_dir)
            out_dir = root / "job_out"
            out_dir.mkdir()
            degap_ext._validate_manifest_parts(big_fa, parts_dir, out_dir, seal_sha256=seal, expected_reads=1, strict=False)

            # (a) A stat-v2 fingerprint is not a content digest. CGAT rejects a shard-only
            # stat change; the pinned DEGAP runtime rehashes the shard before reuse.
            manifest.chmod(0o644)
            bad_rec = dict(rec, outputs={chunk.name: "0" * 64})
            manifest.write_text(json.dumps(bad_rec))
            with self.assertRaises(ToolError):
                ref_reads.prepare_degap_parts_for_pool(big_fa, 1, seal)
            with patch.object(degap_ext, "content_hash", wraps=degap_ext.content_hash) as hashed:
                degap_ext._validate_manifest_parts(big_fa, parts_dir, out_dir, seal_sha256=seal, expected_reads=1, strict=False)
                hashed.assert_any_call(chunk)

            # A failed content check must reject reuse, even when the file size is unchanged.
            bad_rec["sha256_outputs"] = {chunk.name: "0" * 64}
            manifest.write_text(json.dumps(bad_rec))
            with self.assertRaises(ToolError):
                ref_reads.prepare_degap_parts_for_pool(big_fa, 1, seal)
            with self.assertRaisesRegex(ValueError, "Invalid or changed prepared FASTA parts"):
                degap_ext._validate_manifest_parts(big_fa, parts_dir, out_dir, seal_sha256=seal, expected_reads=1, strict=False)
            manifest.write_bytes(orig_manifest_bytes)

            # (b) Truncating the cached shard to a non-empty FASTA prefix fails closed in BOTH CGAT and DEGAP!
            chunk.chmod(0o644)
            chunk.write_bytes(b">cgat_aaaaaaaaaaaaaaaa_1_1\nACGT\n")
            with self.assertRaises(ToolError):
                ref_reads.prepare_degap_parts_for_pool(big_fa, 1, seal)
            with self.assertRaisesRegex(ValueError, "Invalid or changed prepared FASTA parts"):
                degap_ext._validate_manifest_parts(big_fa, parts_dir, out_dir, seal_sha256=seal, expected_reads=1, strict=False)

            # (c) Corrupted initial split (wrong bytes) fails closed on initial build!
            bad_conv = root / "converted" / ("c" * 64)
            bad_conv.mkdir(parents=True)
            bad_fa = bad_conv / "reads_cccccccccccccccc.fa"
            bad_fa.write_bytes(orig_chunk_bytes)

            def broken_seqkit(cmd, check=True, **_kw):
                out_dir2 = Path(cmd[cmd.index("-O") + 1])
                out_dir2.mkdir(parents=True, exist_ok=True)
                (out_dir2 / "reads.part_001.fa").write_bytes(b">cgat_cccccccccccccccc_1_1\nACGT\n")

            with patch.object(ref_reads.subprocess, "run", side_effect=broken_seqkit):
                with self.assertRaises(ToolError):
                    ref_reads.prepare_degap_parts_for_pool(bad_fa, 1, seal, expected_fasta_sha=sha256_file(bad_fa))

    def test_p1_2_end_to_end_cgat_args_to_degap_external_reads_for_shadow_and_auto_gapfiller_and_telseeker(self):
        degap_bin = str(TOOLS_DIR / "degap_core" / "bin")
        if degap_bin not in sys.path:
            sys.path.insert(0, degap_bin)
        import ExternalReads as degap_ext
        import ReadSubtraction as degap_rs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_ont = root / "ont.fq"
            raw_ont.write_text("@r1\nACGTACGTACGTACGTACGT\n+\nIIIIIIIIIIIIIIIIIIII\n")
            conv_root = root / "data" / "reads" / "converted"
            conv = ref_reads.prepare_fasta([str(raw_ont)], conv_root)
            parent_fa = Path(conv["fasta"])

            def fake_seqkit(cmd, check=True, **_kw):
                src = Path(cmd[2]).resolve()
                out_dir = Path(cmd[cmd.index("-O") + 1])
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "reads.part_001.fa").write_bytes(src.read_bytes())

            with patch.object(ref_reads.subprocess, "run", side_effect=fake_seqkit):
                parent_parts = ref_reads.prepare_degap_parts(conv)
            conv["parts"] = str(parent_parts)

            baseline = root / "baseline.fa"
            baseline.write_text(">chr1\n" + ("A" * 100) + "\n")

            # Build BOTH shadow and auto read-subtraction receipts
            shadow_dir = parent_fa.parent / "subtracted" / "shadow_case"
            shadow_dir.mkdir(parents=True)
            shadow_receipt = shadow_dir / "read-subtraction.json"
            shadow_receipt.write_text(json.dumps({
                "schema": degap_rs.SCHEMA,
                "mode": "shadow",
                "platform": "ont",
                "parent_fasta": {"path": str(parent_fa.resolve()), "size": parent_fa.stat().st_size, "sha256": sha256_file(parent_fa)},
                "output_fasta": {"path": str(parent_fa.resolve()), "size": parent_fa.stat().st_size, "sha256": sha256_file(parent_fa)},
                "counts": {"total": 1, "retained": 1, "subtracted": 0, "output_reads": 1, "output_bp": 20},
            }))
            shadow_info = {
                "mode": "shadow",
                "output_fasta": str(parent_fa),
                "receipt_path": str(shadow_receipt),
                "receipt_sha256": sha256_file(shadow_receipt),
                "baseline_fasta": str(baseline),
                "baseline_sha256": sha256_file(baseline),
            }

            auto_dir = parent_fa.parent / "subtracted" / "auto_case"
            auto_dir.mkdir(parents=True)
            auto_fa = auto_dir / "filtered_ont.fa"
            auto_fa.write_bytes(parent_fa.read_bytes())
            auto_receipt = auto_dir / "read-subtraction.json"
            auto_receipt.write_text(json.dumps({
                "schema": degap_rs.SCHEMA,
                "mode": "auto",
                "platform": "ont",
                "parent_fasta": {"path": str(parent_fa.resolve()), "size": parent_fa.stat().st_size, "sha256": sha256_file(parent_fa)},
                "output_fasta": {"path": str(auto_fa.resolve()), "size": auto_fa.stat().st_size, "sha256": sha256_file(auto_fa)},
                "counts": {"total": 1, "retained": 1, "subtracted": 0, "output_reads": 1, "output_bp": 20},
            }))
            auto_info = {
                "mode": "auto",
                "output_fasta": str(auto_fa),
                "receipt_path": str(auto_receipt),
                "receipt_sha256": sha256_file(auto_receipt),
                "baseline_fasta": str(baseline),
                "baseline_sha256": sha256_file(baseline),
            }
            with patch.object(ref_reads.subprocess, "run", side_effect=fake_seqkit):
                auto_parts = ref_reads.prepare_degap_parts_for_subtraction(auto_info)
            auto_info["parts"] = str(auto_parts)

            def _extract_flag(cmd_list, flag):
                idx = cmd_list.index(flag)
                return cmd_list[idx + 1]

            def _check_validated(cmd_list, expected_parts_dir):
                fa_arg = _extract_flag(cmd_list, "--prepared-ont-fasta")
                parts_arg = _extract_flag(cmd_list, "--prepared-ont-parts")
                man_arg = _extract_flag(cmd_list, "--prepared-ont-manifest")
                self.assertEqual(Path(parts_arg).resolve(), Path(expected_parts_dir).resolve())
                with patch.object(degap_rs, "verify", return_value=None):
                    info = degap_ext.validate(
                        "ont", [str(raw_ont)], fa_arg, parts_arg, root / "degap_out", man_arg, baseline=baseline
                    )
                self.assertEqual(Path(info["parts"]).resolve(), Path(expected_parts_dir).resolve())

            lock = load_lock()
            native_dir = root / "native"
            native_dir.mkdir()
            for mode_name, sub_info, expected_parts in (
                ("shadow", shadow_info, parent_parts),
                ("auto", auto_info, auto_parts),
            ):
                # GapFiller invocation -> ExternalReads.validate()
                gf_inv = make_invocation(
                    "degap",
                    baseline,
                    {"hifi": [], "ont": [str(raw_ont)]},
                    native_dir,
                    4,
                    runtime={"lock_sha256": fingerprint(lock)},
                    lock=lock,
                    shared_degap={"ont": conv},
                    read_subtraction={"ont": sub_info},
                    degap_parameters={**presets.defaults(include_env=False), "kmer_mode": "on"},
                )
                _check_validated(gf_inv.command, expected_parts)

                # TelSeeker invocation -> ExternalReads.validate()
                ts_out = root / f"ts_{mode_name}"
                ts_out.mkdir()
                ts_cmd, _, _ = post_lgz_telseeker.invocation(
                    root, ts_out, baseline, "TTTAGGG",
                    {"prepared": {"ont": [str(raw_ont)]}, "conversions": {"ont": conv}},
                    1, 4, 1, 3,
                    degap_parameters={**presets.defaults_telomere(include_env=False), "kmer_mode": "on"},
                    read_subtraction={"ont": sub_info},
                )
                _check_validated(ts_cmd, expected_parts)

    def test_p1_6_custom_user_toml_40gb_does_not_reuse_2c32af65_telseeker_while_teloclip_telocomp_reuse(self):
        from telomere_config import HOME, save
        from telomere_fixture import BODY, RULES
        from telomere_baseline import scan
        from telomere_path import Genome
        from workspace_layout import initialize_workspace
        from workspace_migration import durable_json
        from refinement_commit import inventory
        from run_all_runner import WorkspaceLock
        from telomere_report import overlay

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws_p16"
            layout = initialize_workspace(root, job_outputs=True, project_delivery=True)
            ws_lock = WorkspaceLock(layout.root, "p16")
            ws_lock.acquire()
            try:
                # Install a custom user-edited gapfill.toml keeping explicit kmer_auto_max_gb = 40.0
                installed = Path(tmp) / "installed_server"
                (installed / "tools").mkdir(parents=True)
                (installed / "run.sh").write_text("#!/bin/sh\n")
                custom_toml = b"[degap]\nkmer_auto_max_gb = 40.0\n\n[degap.telomere]\nkmer_auto_max_gb = 40.0\n"
                (installed / "tools" / "gapfill.toml").write_bytes(custom_toml)
                binding = layout.path(".prepare_lib/server-tools.path")
                binding.parent.mkdir(parents=True, exist_ok=True)
                binding.write_text(str(installed) + "\n", encoding="utf-8")
                presets.sync_workspace(layout.root)
                eff = presets.effective_telomere(layout.root)
                self.assertEqual(eff["kmer_auto_max_gb"], 40.0)

                from job_final_catalog import _encode, _owned_entry

                parent_dir = layout.path("05_final/00_lgz")
                parent_dir.mkdir(parents=True, exist_ok=True)
                parent_fa = parent_dir / "assembly.fa"
                parent_fa.write_bytes(b">chr1\n" + BODY + b"\n")
                for name in ("provenance.json", "final_path.json", "sources.tsv"):
                    (parent_dir / name).write_text("{}", encoding="utf-8")
                parent_sha = sha256_file(parent_fa)
                cat_name = layout.result_prefix + ".lgz.fa"
                _owned_entry(layout, cat_name, parent_sha, source=parent_fa)
                cat_bytes = _encode([["lgz", "g", "published", "baseline", "0", cat_name, parent_sha, "tx"]])
                _owned_entry(layout, "results.tsv", hashlib.sha256(cat_bytes).hexdigest(), contents=cat_bytes)
                overview = layout.path("06_report/report.html")
                overview.parent.mkdir(parents=True, exist_ok=True)
                overview.write_text("<main>fixture\n</main>", encoding="utf-8")
                durable_json(
                    layout.path(".runtime/refinement/completions/g.json"),
                    {"overview_files": {"06_report/report.html": sha256_file(overview)}},
                )
                reads = Path(tmp) / "hifi.fq"
                reads.write_text("@r1\nACGTACGT\n+\nIIIIIIII\n")
                req1 = save(layout.root, {"--telomere-tools": [["all"]]}, "run1", {"hifi": [str(reads)], "ont": []})
                req2 = save(layout.root, {"--telomere-tools": [["all"]]}, "run2", {"hifi": [str(reads)], "ont": []})
                lineage = {
                    "parent_id": "lgz",
                    "parent_tx": "1" * 64,
                    "parent_metrics": {},
                    "considered": {"degap": "no_remaining_gaps"},
                    "assembly_sha256": parent_sha,
                    "path_sha256": sha256_file(parent_dir / "final_path.json"),
                    "provenance_sha256": sha256_file(parent_dir / "provenance.json"),
                    "lgz_sha256": parent_sha,
                }
                base_seal = {str(parent_fa): parent_sha}

                def fake_census(_layout, _q3, parent_obj):
                    before = scan(parent_obj, RULES)
                    targets = sorted(k for k, v in before.items() if not v["present"])
                    return RULES, {
                        "skip": None,
                        "motif": RULES[0]["motif"],
                        "q3": before,
                        "before": before,
                        "discordant": [],
                        "targets": targets,
                        "q3_status": {k: "unresolved" for k in before},
                        "counts": {RULES[0]["motif"]: 1},
                    }

                # Run 1: publish genuine batch with all 3 tools under OLD 2c32af65 DEGAP engine identity
                # and custom user gapfill.toml (explicit kmer_auto_max_gb = 40.0)!
                old_2c32_engine = {"revision": "bb21b307359184796c89c459870ccf2aa92f9e2e", "source_sha256": "6" * 64}
                run1_executed = []

                def run1_execute(tool, _layout, job, parent_obj, counts_arg, _groups, _threads, **_kw):
                    run1_executed.append(tool)
                    (job / "native-started").touch()
                    recipe = {
                        "runtime_sha256": hashlib.sha256(f"old-2c32-rt-{tool}".encode()).hexdigest(),
                        "mapper_policy": {"preset": "test"},
                        "target_ends": list(counts_arg["targets"]),
                    }
                    if tool == "degap":
                        recipe["degap_presets"] = presets.effective_telomere(_layout.root)
                    else:
                        (job / "mapping.json").write_text(json.dumps({"motif": RULES[0]["motif"], "targets": list(counts_arg["targets"])}))
                    return (parent_obj.path, "completed", {}, recipe)

                with (
                    patch("telomere_batch._current_degap_engine_identity", return_value=old_2c32_engine),
                    patch("telomere_batch.resolve", return_value=(parent_dir, lineage, dict(base_seal))),
                    patch("telomere_batch.census", side_effect=fake_census),
                    patch("telomere_batch.project_policy", return_value={"preset": "test"}),
                    patch("telomere_batch.execute", side_effect=run1_execute),
                    patch("telomere_batch.prewarm_alignment_cache", return_value={"warmed": False}),
                ):
                    self.assertEqual(telomere_batch.run(layout, ws_lock, req1, 1), 0)
                self.assertEqual(set(run1_executed), {"degap", "teloclip", "telocomp"})

                cur_path = layout.path(f"{HOME}/current.json")
                cur = json.loads(cur_path.read_bytes())
                proof_path = layout.path(f"{HOME}/batch-publication/{cur['batch']}.json")
                proof = json.loads(proof_path.read_bytes())

                # Also verify a legacy 2c32af65 recipe with NO degap_engine field at all fails closed!
                self.assertFalse(telomere_batch._degap_engine_matches({
                    "runtime_sha256": hashlib.sha256(b"old-2c32-rt-degap").hexdigest(),
                    "degap_presets": eff,
                }))
                self.assertFalse(telomere_batch._degap_engine_matches({"degap_presets": eff}))

                with Genome(parent_fa, Path(tmp)) as g:
                    _, counts = fake_census(layout, None, g)

                # 1. Published-batch fast path MUST reject reusing old 2c32af65 degap even with unchanged 40 GiB TOML!
                with patch("telomere_batch.project_policy", return_value={"preset": "test"}):
                    self.assertFalse(telomere_batch._can_reuse_published_batch(layout, req2, lineage, proof["seal"], counts, proof))
                    # Yet a published teloclip + telocomp batch still hits the published-batch fast path!
                    req_nondegap = save(layout.root, {"--telomere-tools": [["teloclip,telocomp"]]}, "run_nd", {"hifi": [str(reads)], "ont": []})
                    proof_nondegap = {
                        **proof,
                        "tools": {k: v for k, v in proof["tools"].items() if k != "degap"},
                        "immutable_variants": {k: v for k, v in proof["immutable_variants"].items() if k != "tel-lgz-degap"},
                    }
                    self.assertTrue(telomere_batch._can_reuse_published_batch(layout, req_nondegap, lineage, proof["seal"], counts, proof_nondegap))

                # 2. Running telomere_batch.run() for all tools MUST re-run ONLY degap natively (0 launches for teloclip/telocomp)!
                executed_tools = []

                def run2_execute(tool, _layout, job, parent_obj, counts_arg, _groups, _threads, **_kw):
                    executed_tools.append(tool)
                    (job / "native-started").touch()
                    return (
                        parent_obj.path,
                        "completed",
                        {},
                        {
                            "mapper_policy": {"preset": "test"},
                            "target_ends": list(counts_arg["targets"]),
                            "degap_presets": presets.effective_telomere(_layout.root),
                        },
                    )

                with (
                    patch("telomere_batch.resolve", return_value=(parent_dir, lineage, dict(base_seal))),
                    patch("telomere_batch.census", side_effect=fake_census),
                    patch("telomere_batch.project_policy", return_value={"preset": "test"}),
                    patch("telomere_batch.execute", side_effect=run2_execute),
                    patch("telomere_batch.prewarm_alignment_cache", side_effect=AssertionError("must not prewarm when teloclip/telocomp reused")),
                ):
                    self.assertEqual(telomere_batch.run(layout, ws_lock, req2, 1), 0)
                self.assertEqual(executed_tools, ["degap"])
            finally:
                ws_lock.release()

    def test_p2_1_prepare_ont_quality_cache_dir_refuses_ancestor_and_leaf_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_reads = root / "real_reads"
            (real_reads / "converted" / "k1").mkdir(parents=True)
            fa = real_reads / "converted" / "k1" / "reads_k1.fa"
            fa.write_text(">r1\nACGT\n")

            # Linked reads parent
            link_reads = root / "link_reads"
            link_reads.symlink_to(real_reads)
            with self.assertRaises(ToolError):
                ref_reads.prepare_ont_quality_cache_dir({"fasta": str(link_reads / "converted" / "k1" / "reads_k1.fa")})

            # Linked converted root
            alt_reads = root / "alt_reads"
            alt_reads.mkdir()
            (alt_reads / "converted").symlink_to(real_reads / "converted")
            with self.assertRaises(ToolError):
                ref_reads.prepare_ont_quality_cache_dir({"fasta": str(alt_reads / "converted" / "k1" / "reads_k1.fa")})

            # Linked FASTA file
            link_fa = real_reads / "converted" / "k1" / "link.fa"
            link_fa.symlink_to(fa)
            with self.assertRaises(ToolError):
                ref_reads.prepare_ont_quality_cache_dir({"fasta": str(link_fa)})

    def test_p2_5_strict_verify_reuses_actual_2c32af65_conversion_receipt_without_id_churn(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "raw.fq"
            raw.write_text("@r1\nACGTACGT\n+\nIIIIIIII\n")
            conv_root = root / "converted"
            conv_root.mkdir()

            # Construct an ACTUAL 2c32af65-format conversion directory using 2c32af65 refinement_reads.py SHA!
            old_converter_sha = "9185dc6496a06a4b0287e2f5c1083b92d74b372749dbd447f0ea49d57c1d02f1"
            binding_2c32 = {
                "recipe": ref_reads.RECIPE,
                "converter_sha256": old_converter_sha,
                "inputs": [{"path": str(raw.resolve()), "sha256": sha256_file(raw)}],
                "id_recipe": "cgat_<binding16>_<input_index>_<record_index>",
            }
            key_2c32 = fingerprint(binding_2c32)
            dest_2c32 = conv_root / key_2c32
            dest_2c32.mkdir()
            fa_name = f"reads_{key_2c32[:16]}.fa"
            fai_name = fa_name + ".fai"
            rid = f"cgat_{key_2c32[:16]}_1_1"
            (dest_2c32 / fa_name).write_text(f">{rid}\nACGTACGT\n")
            (dest_2c32 / fai_name).write_text(f"{rid}\t8\t{len(rid) + 2}\t8\t9\n")
            with gzip.GzipFile(dest_2c32 / "read_ids.tsv.gz", "wb", mtime=0) as gz:
                gz.write(f"converted_id\tinput_index\trecord_index\toriginal_id\n{rid}\t1\t1\tr1\n".encode("utf-8"))
            receipt_2c32 = {
                "schema": "cgat.refinement-reads",
                "schema_version": 1,
                "binding": binding_2c32,
                "reads": 1,
                "bases": 8,
                "outputs": {
                    n: sha256_file(dest_2c32 / n) for n in (fa_name, fai_name, "read_ids.tsv.gz")
                },
            }
            (dest_2c32 / "conversion.json").write_text(json.dumps(receipt_2c32, sort_keys=True, indent=2) + "\n")

            with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
                res = ref_reads.prepare_fasta([str(raw)], conv_root)
            self.assertTrue(res["cache_hit"])
            self.assertEqual(Path(res["fasta"]), dest_2c32 / fa_name)
            self.assertEqual(res["binding"]["converter_sha256"], old_converter_sha)

            # Tampered 2c32af65 artifact under CGAT_STRICT_VERIFY=1 still fails closed!
            (dest_2c32 / fa_name).write_text(f">{rid}\nTTTTTTTT\n")
            with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
                with self.assertRaises(ToolError):
                    ref_reads.prepare_fasta([str(raw)], conv_root)

    def test_p2_6_missing_residual_pool_or_missing_output_reads_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_fa = root / "missing.fa"
            empty_sha = hashlib.sha256(b"").hexdigest()

            # Missing file with reads_count == 0 MUST fail closed (never return None!)
            with self.assertRaises(ToolError):
                ref_reads.prepare_degap_parts_for_pool(missing_fa, 0, "a" * 64)

            # Valid existing 0-byte file with reads_count == 0 returns None
            zero_fa = root / "zero.fa"
            zero_fa.write_bytes(b"")
            self.assertIsNone(ref_reads.prepare_degap_parts_for_pool(zero_fa, 0, "a" * 64, expected_fasta_sha=empty_sha))

            # Missing counts.output_reads in subtraction receipt MUST fail closed!
            receipt_missing_cnt = root / "r_missing_cnt.json"
            receipt_missing_cnt.write_text(json.dumps({
                "schema": "degap.read-subtraction.v1",
                "mode": "auto",
                "output_fasta": {"path": str(zero_fa.resolve()), "size": 0, "sha256": empty_sha},
                "counts": {"total": 5},
            }))
            with self.assertRaises(ToolError):
                ref_reads.prepare_degap_parts_for_subtraction({
                    "receipt_path": str(receipt_missing_cnt),
                    "receipt_sha256": sha256_file(receipt_missing_cnt),
                    "output_fasta": str(zero_fa),
                })

            # Receipt with output_reads == 0 pointing to missing file MUST fail closed!
            receipt_missing_fa = root / "r_missing_fa.json"
            receipt_missing_fa.write_text(json.dumps({
                "schema": "degap.read-subtraction.v1",
                "mode": "auto",
                "output_fasta": {"path": str(missing_fa.resolve()), "size": 0, "sha256": empty_sha},
                "counts": {"output_reads": 0},
            }))
            with self.assertRaises(ToolError):
                ref_reads.prepare_degap_parts_for_subtraction({
                    "receipt_path": str(receipt_missing_fa),
                    "receipt_sha256": sha256_file(receipt_missing_fa),
                    "output_fasta": str(missing_fa),
                })


class CGATRound3ReviewFixTests(unittest.TestCase):
    """Regression tests closing ALL Round 2 independent-review P1/P2 findings on CGAT."""

    def test_r3_p1_2_same_size_changed_pool_and_legacy_stat_v1_upgrade_and_reject(self):
        degap_bin = str(TOOLS_DIR / "degap_core" / "bin")
        if degap_bin not in sys.path:
            sys.path.insert(0, degap_bin)
        import ExternalReads as degap_ext

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conv_dir = root / "converted" / ("d" * 64)
            conv_dir.mkdir(parents=True)
            big_fa = conv_dir / "reads_dddddddddddddddd.fa"
            seq_a = "ACGT" * 280_000  # 1.12 MiB
            seq_b = "TGCA" * 280_000  # exact same size, different bases
            orig_bytes = f">cgat_dddddddddddddddd_1_1\n{seq_a}\n".encode("ascii")
            alt_bytes = f">cgat_dddddddddddddddd_1_1\n{seq_b}\n".encode("ascii")
            self.assertEqual(len(orig_bytes), len(alt_bytes))
            big_fa.write_bytes(orig_bytes)
            orig_st = big_fa.stat()
            orig_sha = sha256_file(big_fa)
            seal = "e" * 64

            def fake_seqkit(cmd, check=True, **_kw):
                out_dir = Path(cmd[cmd.index("-O") + 1])
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "reads.part_001.fa").write_bytes(big_fa.read_bytes())

            with patch.object(ref_reads.subprocess, "run", side_effect=fake_seqkit):
                parts_dir = ref_reads.prepare_degap_parts_for_pool(
                    big_fa, 1, seal, expected_fasta_sha=orig_sha
                )
            manifest = parts_dir / "parts.json"
            chunk = parts_dir / "chunk-00000001.fa"
            rec = json.loads(manifest.read_text())
            self.assertEqual(rec["digest_mode"], "stat-v2")
            self.assertEqual(rec["pool_sha256"], orig_sha)
            self.assertEqual(rec["pool_stat"]["size"], orig_st.st_size)

            out_dir = root / "job_out"
            out_dir.mkdir()
            # Warm hit succeeds in BOTH CGAT and DEGAP.
            with patch.object(ref_reads.subprocess, "run", side_effect=AssertionError("must reuse")):
                self.assertEqual(
                    ref_reads.prepare_degap_parts_for_pool(big_fa, 1, seal, expected_fasta_sha=orig_sha),
                    parts_dir,
                )
            degap_ext._validate_manifest_parts(
                big_fa, parts_dir, out_dir, seal_sha256=seal, expected_reads=1, strict=False, expected_pool_sha=orig_sha
            )

            # (a) Same-size, same-mtime changed-bases effective FASTA MUST fail closed in BOTH CGAT and DEGAP!
            repl_fa = conv_dir / "repl.fa"
            repl_fa.write_bytes(alt_bytes)
            os.utime(repl_fa, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
            os.replace(repl_fa, big_fa)
            self.assertEqual(big_fa.stat().st_size, orig_st.st_size)
            self.assertEqual(big_fa.stat().st_mtime_ns, orig_st.st_mtime_ns)
            with self.assertRaises(ToolError):
                ref_reads.prepare_degap_parts_for_pool(big_fa, 1, seal, expected_fasta_sha=orig_sha)
            with self.assertRaisesRegex(ValueError, "Invalid or changed prepared FASTA parts"):
                degap_ext._validate_manifest_parts(
                    big_fa, parts_dir, out_dir, seal_sha256=seal, expected_reads=1, strict=False, expected_pool_sha=orig_sha
                )

            # Restore original big_fa.
            restore_fa = conv_dir / "restore.fa"
            restore_fa.write_bytes(orig_bytes)
            os.replace(restore_fa, big_fa)

            # (b) Legacy stat-v1 receipt (no digest_mode/pool_stat/pool_sha256) with altered ordered chunk content
            # MUST fail closed in BOTH CGAT and DEGAP (never grandfathered as content proof)!
            chunk.chmod(0o644)
            chunk.write_bytes(alt_bytes)
            chunk.chmod(0o444)
            legacy_receipt = {
                "schema": "cgat.degap-parts.v1",
                "size": 100000,
                "conversion_sha256": seal,
                "outputs": {chunk.name: ref_reads._fast_digest(chunk)},
            }
            manifest.chmod(0o644)
            manifest.write_text(json.dumps(legacy_receipt))
            with self.assertRaises(ToolError):
                ref_reads.prepare_degap_parts_for_pool(big_fa, 1, seal, expected_fasta_sha=orig_sha)
            with self.assertRaisesRegex(ValueError, "Invalid or changed prepared FASTA parts"):
                degap_ext._validate_manifest_parts(
                    big_fa, parts_dir, out_dir, seal_sha256=seal, expected_reads=1, strict=False, expected_pool_sha=orig_sha
                )

            # (c) Legacy stat-v1 receipt whose ordered shard ACTUALLY matches the sealed pool:
            # DEGAP read-only validator still rejects >=1 MiB legacy stat-v1, while CGAT's builder
            # stream-verifies exact ordered bytes once and atomically upgrades parts.json to v2!
            chunk.chmod(0o644)
            chunk.write_bytes(orig_bytes)
            chunk.chmod(0o444)
            legacy_valid = {
                "schema": "cgat.degap-parts.v1",
                "size": 100000,
                "conversion_sha256": seal,
                "outputs": {chunk.name: ref_reads._fast_digest(chunk)},
            }
            manifest.chmod(0o644)
            manifest.write_text(json.dumps(legacy_valid))
            with self.assertRaisesRegex(ValueError, "Invalid or changed prepared FASTA parts"):
                degap_ext._validate_manifest_parts(
                    big_fa, parts_dir, out_dir, seal_sha256=seal, expected_reads=1, strict=False, expected_pool_sha=orig_sha
                )
            with patch.object(ref_reads.subprocess, "run", side_effect=AssertionError("upgrade must not re-split")):
                self.assertEqual(
                    ref_reads.prepare_degap_parts_for_pool(big_fa, 1, seal, expected_fasta_sha=orig_sha),
                    parts_dir,
                )
            upgraded = json.loads(manifest.read_text())
            self.assertEqual(upgraded["digest_mode"], "stat-v2")
            self.assertEqual(upgraded["pool_sha256"], orig_sha)
            self.assertEqual(upgraded["pool_stat"], ref_reads._full_stat_identity(big_fa))
            # Now DEGAP validates the upgraded v2 receipt cleanly!
            degap_ext._validate_manifest_parts(
                big_fa, parts_dir, out_dir, seal_sha256=seal, expected_reads=1, strict=False, expected_pool_sha=orig_sha
            )

            # (d) Cross-node shared-filesystem st_dev drift (e.g. Lustre/GPFS compute node change)
            # where every byte's SHA-256 matches MUST verify without failing AND keep parts.json
            # strictly immutable so sealed native_complete.json input digests remain valid.
            drifted = json.loads(manifest.read_text())
            drifted["pool_stat"]["dev"] = int(drifted["pool_stat"]["dev"]) + 1
            drifted["outputs"][chunk.name] = "0" * 64
            manifest.chmod(0o644)
            manifest.write_text(json.dumps(drifted))
            drifted_bytes = manifest.read_bytes()
            with patch.object(ref_reads.subprocess, "run", side_effect=AssertionError("cross-node drift must not re-split")):
                self.assertEqual(
                    ref_reads.prepare_degap_parts_for_pool(big_fa, 1, seal, expected_fasta_sha=orig_sha),
                    parts_dir,
                )
            self.assertEqual(manifest.read_bytes(), drifted_bytes)

    def test_r3_p2_2_independent_cache_root_and_0700_ont_quality_cache_dir(self):
        import stat as stat_mod
        old_umask = os.umask(0o022)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                trusted_root = root / "trusted" / "converted"
                (trusted_root / "k1").mkdir(parents=True)
                ont_fa = trusted_root / "k1" / "reads_k1.fa"
                ont_fa.write_text(">r1\nACGT\n")
                (trusted_root / "k1" / "conversion.json").write_text("{}\n")

                # Valid under independent trusted cache_root creates mode 0700 directory!
                cdir = ref_reads.prepare_ont_quality_cache_dir({"fasta": str(ont_fa)}, cache_root=trusted_root)
                self.assertEqual(cdir, trusted_root / "k1" / "ont-quality-cache-v1")
                self.assertEqual(stat_mod.S_IMODE(cdir.stat().st_mode), 0o700)

                # Escaping independent cache_root fails closed!
                outside = root / "outside" / "converted" / "k2"
                outside.mkdir(parents=True)
                out_fa = outside / "reads_k2.fa"
                out_fa.write_text(">r1\nACGT\n")
                with self.assertRaises(ToolError):
                    ref_reads.prepare_ont_quality_cache_dir({"fasta": str(out_fa)}, cache_root=trusted_root)

                # Symlinked ancestor above trusted_root fails closed!
                link_top = root / "link_trusted"
                link_top.symlink_to(root / "trusted")
                with self.assertRaises(ToolError):
                    ref_reads.prepare_ont_quality_cache_dir(
                        {"fasta": str(link_top / "converted" / "k1" / "reads_k1.fa")},
                        cache_root=link_top / "converted",
                    )

                # Production callers (make_invocation & post_lgz_telseeker.invocation) enforce independent cache_root!
                baseline = root / "genome.fa"
                baseline.write_text(">chr1\n" + "A" * 100 + "N" * 100 + "C" * 100 + "\n")
                raw_ont = root / "raw.fq"
                raw_ont.write_text("@r1\nACGT\n+\nIIII\n")
                lock = load_lock()
                with self.assertRaises(ToolError):
                    make_invocation(
                        "degap", baseline, {"hifi": [], "ont": [str(raw_ont)]}, root / "nat", 2,
                        runtime={"lock_sha256": fingerprint(lock)}, lock=lock,
                        shared_degap={"ont": {"fasta": str(out_fa), "manifest": str(outside / "conversion.json")}},
                        ont_cache_root=trusted_root,
                    )
                ws = root / "ws"
                workspace(ws)
                ts_out = root / "ts_out"
                ts_out.mkdir()
                with self.assertRaises(ToolError):
                    post_lgz_telseeker.invocation(
                        ws, ts_out, baseline, "TTTAGGG",
                        {"conversions": {"ont": {"fasta": str(out_fa), "manifest": str(outside / "conversion.json")}},
                         "prepared": {"ont": [str(raw_ont)]}},
                        1, 4, None, 1, cache_root=trusted_root,
                    )
        finally:
            os.umask(old_umask)

    def test_r3_p2_5_prepare_degap_parts_for_subtraction_rejects_missing_digest_and_contradictory_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty_sha = hashlib.sha256(b"").hexdigest()
            zero_fa = root / "zero.fa"
            zero_fa.write_bytes(b"")
            nonempty_fa = root / "nonempty.fa"
            nonempty_fa.write_text(">r1\nACGT\n")
            nonempty_sha = sha256_file(nonempty_fa)
            nonempty_sz = nonempty_fa.stat().st_size

            def _call(name, fa_path, out_meta, output_reads):
                rp = root / f"{name}.json"
                rp.write_text(json.dumps({
                    "schema": "degap.read-subtraction.v1",
                    "mode": "auto",
                    "output_fasta": out_meta,
                    "counts": {"output_reads": output_reads},
                }))
                return ref_reads.prepare_degap_parts_for_subtraction({
                    "receipt_path": str(rp),
                    "receipt_sha256": sha256_file(rp),
                    "output_fasta": str(fa_path),
                })

            # Valid empty pool with exact EMPTY_SHA256 and size=0 returns None cleanly.
            self.assertIsNone(_call("empty_ok", zero_fa, {"path": str(zero_fa), "size": 0, "sha256": empty_sha}, 0))

            # Empty pool negative controls: missing sha256, invalid sha256, wrong sha256, missing size, bad size.
            for label, meta in [
                ("empty_no_sha", {"path": str(zero_fa), "size": 0}),
                ("empty_none_sha", {"path": str(zero_fa), "size": 0, "sha256": None}),
                ("empty_bad_sha", {"path": str(zero_fa), "size": 0, "sha256": "not-a-sha"}),
                ("empty_wrong_sha", {"path": str(zero_fa), "size": 0, "sha256": "a" * 64}),
                ("empty_no_size", {"path": str(zero_fa), "sha256": empty_sha}),
                ("empty_wrong_size", {"path": str(zero_fa), "size": 5, "sha256": empty_sha}),
                ("empty_bool_size", {"path": str(zero_fa), "size": False, "sha256": empty_sha}),
            ]:
                with self.assertRaises(ToolError, msg=label):
                    _call(label, zero_fa, meta, 0)

            # Non-empty pool negative controls: missing sha256, None sha256, invalid sha256, empty sha256, missing size, contradictory size/bytes.
            for label, meta in [
                ("ne_no_sha", {"path": str(nonempty_fa), "size": nonempty_sz}),
                ("ne_none_sha", {"path": str(nonempty_fa), "size": nonempty_sz, "sha256": None}),
                ("ne_bad_sha", {"path": str(nonempty_fa), "size": nonempty_sz, "sha256": "xyz"}),
                ("ne_empty_sha", {"path": str(nonempty_fa), "size": nonempty_sz, "sha256": empty_sha}),
                ("ne_no_size", {"path": str(nonempty_fa), "sha256": nonempty_sha}),
                ("ne_wrong_size", {"path": str(nonempty_fa), "size": nonempty_sz + 1, "sha256": nonempty_sha}),
                ("ne_wrong_bytes", {"path": str(nonempty_fa), "size": nonempty_sz, "bytes": 1, "sha256": nonempty_sha}),
                ("ne_str_size", {"path": str(nonempty_fa), "size": str(nonempty_sz), "sha256": nonempty_sha}),
            ]:
                with self.assertRaises(ToolError, msg=label):
                    _call(label, nonempty_fa, meta, 1)


if __name__ == "__main__":
    unittest.main()
