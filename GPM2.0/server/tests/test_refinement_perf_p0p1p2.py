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
                "output_fasta": {"path": str(sub_fa), "sha256": sub_sha},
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

            for tool, code in (("quartet", "03_quartet"), ("tgsgapcloser", "02_tgsgapcloser"), ("lrgapcloser", "04_lrgapcloser")):
                run_id = hashlib.sha256(tool.encode()).hexdigest()[:32]
                defn = lock["tools"][tool]
                runtime = {"tool": tool, "lock_sha256": fingerprint(lock)}
                rt_sha = fingerprint(runtime)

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
                    "runtime_sha256": rt_sha,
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

                with patch.object(ref_cache, "equivalent_tool_runtime_sha256s", return_value=frozenset({rt_sha})):
                    hit = ref_cache.validate_candidate(root, tool, groups, pub_dir, runtime, lock)
                self.assertIsNotNone(hit, f"{tool} failed 0s native reuse after P0/P1/P2 edit!")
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


if __name__ == "__main__":
    unittest.main()
