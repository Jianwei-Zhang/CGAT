"""Controlled native format/execution boundaries; not real reads-engine benchmarks."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import refinement_native as native
from refinement_tools import fingerprint, load_lock
from workspace_layout import initialize_workspace, TOOL_DIRECTORIES


def workspace(root, *, gap=100, name="chr1", left_flank="AAAA", right_flank="CCCC", read_seq="AAAAGTCCCC"):
    layout = initialize_workspace(root)
    sequence = left_flank + "N" * gap + right_flank
    source = layout.path("data/datasets/original.fa")
    source.parent.mkdir(parents=True)
    source.write_text(">original\n" + sequence + "\n")
    genome = layout.path("grt/q/q3.fa")
    genome.parent.mkdir(parents=True)
    genome.write_text(">" + name + "\n" + sequence + "\n")
    payload = {"workflow": "gpm_grt_precomputed_v2", "schema_version": "1", "q4_relpath": "grt/q/q3.fa",
               "chromosomes": [{"chr": name, "q4_length": len(sequence), "q4_sha256": hashlib.sha256(sequence.encode()).hexdigest(),
                                "segments": [{"segment_id": "old", "kind": "source", "length": len(sequence), "orientation": "+",
                                              "source": {"dataset": "old", "contig": "original", "start": 1, "end": len(sequence), "orientation": "+"}}]}]}
    metadata = layout.path("metadata/grt_final_path.json")
    metadata.parent.mkdir(parents=True)
    metadata.write_text(json.dumps(payload))
    layout.path("metadata/source_seq_locator.tsv").write_text("dataset_name\tseq_name\tfasta_relpath\nold\toriginal\tdata/datasets/original.fa\n")
    reads = root / "hifi.fq"
    reads.write_text(f"@r\n{read_seq}\n+\n{'I' * len(read_seq)}\n")
    return {"hifi": [str(reads)], "ont": []}, genome, metadata


@unittest.skipUnless(shutil.which("samtools"), "real samtools indexing required")
class NativeStageTests(unittest.TestCase):
    def test_tgs_finishes_after_archiving_baseline_with_hardlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'workspace'
            groups, genome, metadata = workspace(root)

            def archive_after_native(command, **kwargs):
                result = self.fake('tgsgapcloser', command, **kwargs)
                if Path(command[0]).name != 'samtools':
                    for path in (genome, metadata):
                        (Path(directory) / path.name).hardlink_to(path)
                return result

            with mock.patch.object(native.subprocess, 'run', side_effect=archive_after_native):
                result = native.stage_refinement(root, 'tgsgapcloser', groups, 2)
            self.assertEqual((Path(result['staging']) / 'assembly.fa').read_text(), '>chr1\nAAAAGTCCCC\n')

    def setUp(self):
        # These fixtures simulate the producer, not subprocess resource collection.
        self.enterContext(mock.patch(
            "refinement_native_checkpoint._run_native",
            side_effect=lambda *args, **kwargs: (subprocess.run(*args, **kwargs).returncode, None),
        ))
        launcher = mock.patch("refinement_native_checkpoint.launch", side_effect=lambda root, invocation, *args: (invocation.command, None))
        launcher.start()
        self.addCleanup(launcher.stop)
        self.runtime = mock.patch.object(native, "validate_runtime", return_value={"lock_sha256": fingerprint(load_lock())})
        self.runtime.start()
        self.addCleanup(self.runtime.stop)
        driver = mock.patch.object(native, "materialize_native_driver", return_value=None)
        driver.start()
        self.addCleanup(driver.stop)
        self.real_run = subprocess.run

    def fake(self, tool, command, **kwargs):
        if Path(command[0]).name == "samtools":
            return self.real_run(command, **kwargs)
        if tool == "tgsgapcloser":
            output = Path(command[command.index("--output") + 1]).parent
            (output / "tgs.scaff_seqs").write_text(">chr1\nAAAAGTCCCC\n")
            (output / "tgs.name_map").write_text("1\tchr1\n")
            first, second = "1\t+\t100\t4\t1\t1\t1\n", "2\t+\t0\t4\t105\t2\t1\n"
            (output / "tgs.orignial_scaff_infos").write_text(">scaffold 1\n" + first + second)
            (output / "tgs.updated_scaff_infos").write_text(">scaffold 1\n1\t+\t2\t4\t1\t1\t1\tONT_FILL=GT\n" + second)
            (output / "tgs.gap_fill_detail").write_text(">chr1\n1\t4\tS\t1\t4\n5\t6\tF\n7\t10\tS\t105\t108\n")
        elif tool == "quartet":
            output = Path(kwargs["cwd"])
            reads = Path(command[command.index("-g") + 1])
            rid = reads.read_text().splitlines()[0][1:]
            src = str(reads) + "@" + rid
            (output / "quartet.genome.filled.fasta").write_text(">chr1\nAAAAGTCCCC\n")
            (output / "quartet.genome.filled.detail").write_text("# native detail\nchr1\t1\tClosed\t" + src + "\t5-6\t2\t+\t1.0\n")
            (output / "quartet.genome.filled.modified.agp").write_text(
                "chr1\t1\t4\t1\tP\tchr1\t1\t4\t+\n" +
                "chr1\t5\t6\t2\tW\t" + src + "\t5\t6\t+\n" +
                "chr1\t7\t10\t3\tP\tchr1\t105\t108\t+\n")
        else:
            output = Path(command[max(i for i, value in enumerate(command) if value == "-o") + 1])
            input_fasta = Path(command[command.index("-i") + 1])
            name = input_fasta.read_text().splitlines()[0][1:]
            folder = output / "iteration-1/tmp"
            folder.mkdir(parents=True)
            (output / "iteration-1/gapclosed.fasta").write_text(">" + name + "\nAAAAGTCCCC\n")
            (folder / "info_filter2").write_text(f"{name}(:5-104\tLR1(:4-7(:+\t{name}(:4-105\n")
        return subprocess.CompletedProcess(command, 0)

    def test_all_three_native_formats_build_real_refined_paths(self):
        for tool in ("tgsgapcloser", "quartet", "lrgapcloser"):
            with self.subTest(tool=tool), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / "workspace"
                groups, genome, path = workspace(root)
                original = (genome.read_bytes(), path.read_bytes())
                with mock.patch.object(native.subprocess, "run", side_effect=lambda command, **kwargs: self.fake(tool, command, **kwargs)):
                    result = native.stage_refinement(root, tool, groups, 2)
                staged = Path(result["staging"])
                self.assertEqual((staged / "assembly.fa").read_text(), ">chr1\nAAAAGTCCCC\n")
                final = json.loads((staged / "final_path.json").read_text())
                self.assertEqual(final["tool"], tool)
                self.assertEqual(final["chromosomes"][0]["segments"][-1]["source"]["start"], 105)
                self.assertEqual(result["provenance"]["counts"]["closed"], 1)
                self.assertTrue(result["provenance"]["trace_sources"])
                self.assertEqual(original, (genome.read_bytes(), path.read_bytes()))
                self.assertFalse((root / "05_final").exists())

    def test_lr_validated_partial_native_result_leaves_original_source_and_no_patch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            groups, genome, original = workspace(root)
            def partial(command, **kwargs):
                result = self.fake("lrgapcloser", command, **kwargs)
                if Path(command[0]).name != "samtools":
                    out = Path(command[max(i for i, v in enumerate(command) if v == "-o") + 1]) / "iteration-1"
                    (out / "gapclosed.fasta").write_text(">chr1\nAAAAGT" + "N" * 98 + "CCCC\n")
                    (out / "tmp/info_filter2").write_text("chr1(:5-104\tLR1(:5-6(:+\tchr1(:5-6\n")
                    for n in (2, 3):
                        later = out.parent / f"iteration-{n}"
                        (later / "tmp").mkdir(parents=True)
                        shutil.copyfile(out / "gapclosed.fasta", later / "gapclosed.fasta")
                        (later / "tmp/info_filter2").write_text("")
                return result
            with mock.patch.object(native.subprocess, "run", side_effect=partial):
                result = native.stage_refinement(root, "lrgapcloser", groups, 2)
            stage = Path(result["staging"])
            p = result["provenance"]
            self.assertEqual(p["accepted_edit_count"], 0)
            self.assertEqual(p["gap_outcomes"][0]["reason"], "incomplete_gap_kept_original")
            self.assertEqual(p["gap_outcomes"][0]["candidate_residual_n_bp"], 98)
            self.assertEqual(p["rejected_candidates"], [])
            self.assertEqual(p["counts"], {"closed": 0, "partial": 0, "rejected": 0, "unfilled": 1})
            final = json.loads((stage / "final_path.json").read_text())
            self.assertEqual(final["edits"], [])
            self.assertEqual(final["chromosomes"][0]["segments"][0]["segment_id"], "old")
            self.assertEqual(b"".join((stage / "assembly.fa").read_bytes().splitlines()[1:]),
                             b"".join(genome.read_bytes().splitlines()[1:]))
            self.assertFalse(list((root / "04_refinement").rglob("patches.fa")))

    def test_lr_close1_unanchored_partial_closure_is_rejected_not_admitted_as_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            groups, genome, _ = workspace(root)
            def close1(command, **kwargs):
                result = self.fake("lrgapcloser", command, **kwargs)
                if Path(command[0]).name != "samtools":
                    out = Path(command[max(i for i, v in enumerate(command) if v == "-o") + 1]) / "iteration-1"
                    # Left-only close1 (R=NULL): anchors left flank at pos 4, stops at gap_end 104 with 0 Ns left.
                    (out / "gapclosed.fasta").write_text(">chr1\nAAAAGTCCCC\n")
                    (out / "tmp/info_filter2").write_text("chr1(:5-104\tLR1(:4-6(:+\tchr1(:4-104\n")
                return result
            with mock.patch.object(native.subprocess, "run", side_effect=close1):
                result = native.stage_refinement(root, "lrgapcloser", groups, 2)
            stage = Path(result["staging"])
            p = result["provenance"]
            self.assertEqual(p["accepted_edit_count"], 0)
            self.assertEqual(p["status"], "completed_zero_accepted")
            self.assertEqual(p["counts"], {"closed": 0, "partial": 0, "rejected": 1, "unfilled": 0})
            self.assertEqual(p["rejected_candidates"][0]["reason"], "unanchored_partial_closure")
            self.assertEqual(b"".join((stage / "assembly.fa").read_bytes().splitlines()[1:]),
                             b"".join(genome.read_bytes().splitlines()[1:]))
            self.assertFalse(list((root / "04_refinement").rglob("patches.fa")))

    def test_lr_unsafe_chromosome_names_are_aliased_not_rejected_or_lost(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            groups, _, _ = workspace(root, name="chr-1(:source")
            with mock.patch.object(native.subprocess, "run", side_effect=lambda command, **kwargs: self.fake("lrgapcloser", command, **kwargs)):
                result = native.stage_refinement(root, "lrgapcloser", groups, 2)
            self.assertTrue((Path(result["staging"]) / "assembly.fa").read_text().startswith(">chr-1(:source\n"))
            self.assertEqual(result["provenance"]["execution"]["recipe"]["chromosome_names"], {"chr-1(:source": "cgat_chr_000001"})

    def test_tgs_zero_exit_without_native_artifacts_is_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            groups, _, _ = workspace(root)
            def empty(command, **kwargs):
                return self.real_run(command, **kwargs) if Path(command[0]).name == "samtools" else subprocess.CompletedProcess(command, 0)
            run_id = "b" * 32
            with mock.patch.object(native.subprocess, "run", side_effect=empty):
                with self.assertRaisesRegex(ValueError, "missing artifact"):
                    native.stage_refinement(root, "tgsgapcloser", groups, 1, run_id=run_id)
            receipt = root / "04_refinement/02_tgsgapcloser/02_jobs" / run_id / "invocation.json"
            self.assertEqual(json.loads(receipt.read_text())["status"], "failed")
            self.assertFalse((root / ".runtime/refinement/02_tgsgapcloser" / run_id / "final").exists())

    def test_quartet_explicit_no_candidate_is_not_an_arbitrary_failure_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            groups, genome, _ = workspace(root)
            def empty(command, **kwargs):
                if Path(command[0]).name == "samtools":
                    return self.real_run(command, **kwargs)
                reads = Path(command[command.index("-g") + 1])
                (Path(kwargs["cwd"]) / ("quartet.flank_map_" + reads.name + ".paf")).write_text("")
                kwargs["stdout"].write(b"[INFO] All files processed.\n[ERROR] No gap can be closed.\n")
                return subprocess.CompletedProcess(command, 1)
            with mock.patch.object(native.subprocess, "run", side_effect=empty):
                result = native.stage_refinement(root, "quartet", groups, 1)
            self.assertEqual(result["provenance"]["status"], "native_no_candidates")
            # Final FASTA is deliberately wrapped at 60 bp; wrapping is not
            # a biological change and must not invalidate the no-fill outcome.
            actual = (Path(result["staging"]) / "assembly.fa").read_text().splitlines()
            expected = genome.read_text().splitlines()
            self.assertEqual(actual[0], expected[0])
            self.assertEqual("".join(actual[1:]), "".join(expected[1:]))
            self.assertEqual(result["provenance"]["execution"]["native_returncode"], 1)

    def test_quartet_no_eligible_gaps_does_not_convert_reads(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            groups, _, _ = workspace(root, gap=20)
            with mock.patch.object(native, "prepare_native_reads", side_effect=AssertionError("unnecessary conversion")):
                result = native.stage_refinement(root, "quartet", groups, 1)
            self.assertEqual(result["provenance"]["status"], "native_no_eligible_gaps")
            self.assertFalse(result["provenance"]["execution"]["native_executed"])
            self.assertFalse((root / "01_inputs/03_reads/converted").exists())

    def test_quartet_rejects_real_04_maize_chr2_685521_tandem_collapse_end_to_end(self):
        from test_refinement_admission import (
            MAIZE_CHR2_685521_FILL,
            MAIZE_CHR2_685521_LFLANK,
            MAIZE_CHR2_685521_RFLANK,
        )
        import refinement_reports as reports

        lf, rf, fill = MAIZE_CHR2_685521_LFLANK, MAIZE_CHR2_685521_RFLANK, MAIZE_CHR2_685521_FILL
        full_read = lf + fill + rf
        l_len, f_len, r_len = len(lf), len(fill), len(rf)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            groups, genome, _ = workspace(root, gap=100, name="chr2", left_flank=lf, right_flank=rf, read_seq=full_read)

            def fake_quartet(command, **kwargs):
                if Path(command[0]).name == "samtools":
                    return self.real_run(command, **kwargs)
                output = Path(kwargs["cwd"])
                reads = Path(command[command.index("-g") + 1])
                rid = reads.read_text().splitlines()[0][1:]
                src = str(reads) + "@" + rid
                (output / "quartet.genome.filled.fasta").write_text(f">chr2\n{full_read}\n")
                (output / "quartet.genome.filled.detail").write_text(
                    f"# native detail\nchr2\t1\tClosed\t{src}\t{l_len + 1}-{l_len + f_len}\t{f_len}\t+\t1.0\n"
                )
                (output / "quartet.genome.filled.modified.agp").write_text(
                    f"chr2\t1\t{l_len}\t1\tP\tchr2\t1\t{l_len}\t+\n"
                    f"chr2\t{l_len + 1}\t{l_len + f_len}\t2\tW\t{src}\t{l_len + 1}\t{l_len + f_len}\t+\n"
                    f"chr2\t{l_len + f_len + 1}\t{l_len + f_len + r_len}\t3\tP\tchr2\t{l_len + 101}\t{l_len + 100 + r_len}\t+\n"
                )
                return subprocess.CompletedProcess(command, 0)

            with mock.patch.object(native.subprocess, "run", side_effect=fake_quartet):
                result = native.stage_refinement(root, "quartet", groups, 1)
            stage = Path(result["staging"])
            p = result["provenance"]
            self.assertEqual(p["accepted_edit_count"], 0)
            self.assertEqual(p["status"], "completed_zero_accepted")
            self.assertEqual(p["counts"], {"closed": 0, "partial": 0, "rejected": 1, "unfilled": 0})
            self.assertEqual(len(p["rejected_candidates"]), 1)
            rej = p["rejected_candidates"][0]
            self.assertEqual(rej["reason"], "suspect_tandem_repeat_collapse")
            self.assertEqual(rej["collapse_metrics"]["fill_length_bp"], 1061)
            self.assertEqual(rej["collapse_metrics"]["fill"]["dominant_period"], 3)
            self.assertEqual(rej["collapse_metrics"]["shared_motif_flanks"], 2)
            # Original baseline N-gap must remain completely intact and no patch materialized.
            self.assertEqual(
                b"".join((stage / "assembly.fa").read_bytes().splitlines()[1:]),
                b"".join(genome.read_bytes().splitlines()[1:]),
            )
            self.assertFalse(list((root / "04_refinement").rglob("patches.fa")))
            # Portable report must render cleanly with the new rejection reason.
            report = reports.build_tool_report(root, result)
            report_dir = Path(report["directory"])
            self.assertTrue(Path(report["report"]).is_file())
            rendered_html = "\n".join(p.read_text(encoding="utf-8") for p in sorted(report_dir.rglob("*.html")))
            self.assertIn("suspect_tandem_repeat_collapse", rendered_html)

    def test_quartet_accepts_unique_and_anchored_microsatellite_fills_end_to_end(self):
        import random

        rng = random.Random(20261211)
        dna = lambda n: "".join(rng.choices("ACGT", k=n))
        lf, rf = dna(600), dna(600)
        cases = [
            ("unique_1kb", dna(1000)),
            ("anchored_internal_str", dna(400) + ("AT" * 150) + dna(400)),
        ]
        for label, fill in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / "workspace"
                full_read = lf + fill + rf
                l_len, f_len, r_len = len(lf), len(fill), len(rf)
                groups, _, _ = workspace(root, gap=100, name="chr1", left_flank=lf, right_flank=rf, read_seq=full_read)

                def fake_quartet(command, **kwargs):
                    if Path(command[0]).name == "samtools":
                        return self.real_run(command, **kwargs)
                    output = Path(kwargs["cwd"])
                    reads = Path(command[command.index("-g") + 1])
                    rid = reads.read_text().splitlines()[0][1:]
                    src = str(reads) + "@" + rid
                    (output / "quartet.genome.filled.fasta").write_text(f">chr1\n{full_read}\n")
                    (output / "quartet.genome.filled.detail").write_text(
                        f"# native detail\nchr1\t1\tClosed\t{src}\t{l_len + 1}-{l_len + f_len}\t{f_len}\t+\t1.0\n"
                    )
                    (output / "quartet.genome.filled.modified.agp").write_text(
                        f"chr1\t1\t{l_len}\t1\tP\tchr1\t1\t{l_len}\t+\n"
                        f"chr1\t{l_len + 1}\t{l_len + f_len}\t2\tW\t{src}\t{l_len + 1}\t{l_len + f_len}\t+\n"
                        f"chr1\t{l_len + f_len + 1}\t{l_len + f_len + r_len}\t3\tP\tchr1\t{l_len + 101}\t{l_len + 100 + r_len}\t+\n"
                    )
                    return subprocess.CompletedProcess(command, 0)

                with mock.patch.object(native.subprocess, "run", side_effect=fake_quartet):
                    result = native.stage_refinement(root, "quartet", groups, 1)
                p = result["provenance"]
                self.assertEqual(p["accepted_edit_count"], 1)
                self.assertEqual(p["counts"], {"closed": 1, "partial": 0, "rejected": 0, "unfilled": 0})
                self.assertEqual(p["rejected_candidates"], [])
                self.assertEqual(
                    b"".join((Path(result["staging"]) / "assembly.fa").read_bytes().splitlines()[1:]),
                    full_read.encode("ascii"),
                )

    def test_tgs_and_lr_reject_microsatellite_collapse_end_to_end(self):
        lf = "AT" * 300
        rf = "AT" * 300
        fill = "AT" * 250
        full_seq = lf + fill + rf
        l_len, f_len, r_len = len(lf), len(fill), len(rf)
        for tool in ("tgsgapcloser", "lrgapcloser"):
            with self.subTest(tool=tool), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / "workspace"
                groups, genome, _ = workspace(root, gap=100, name="chr1", left_flank=lf, right_flank=rf, read_seq=full_seq)

                def fake_collapse(command, **kwargs):
                    if Path(command[0]).name == "samtools":
                        return self.real_run(command, **kwargs)
                    if tool == "tgsgapcloser":
                        output = Path(command[command.index("--output") + 1]).parent
                        (output / "tgs.scaff_seqs").write_text(f">chr1\n{full_seq}\n")
                        (output / "tgs.name_map").write_text("1\tchr1\n")
                        first = f"1\t+\t100\t{l_len}\t1\t1\t1\n"
                        second = f"2\t+\t0\t{r_len}\t{l_len + 101}\t2\t1\n"
                        (output / "tgs.orignial_scaff_infos").write_text(">scaffold 1\n" + first + second)
                        (output / "tgs.updated_scaff_infos").write_text(
                            f">scaffold 1\n1\t+\t{f_len}\t{l_len}\t1\t1\t1\tONT_FILL={fill}\n" + second
                        )
                        (output / "tgs.gap_fill_detail").write_text(
                            f">chr1\n1\t{l_len}\tS\t1\t{l_len}\n"
                            f"{l_len + 1}\t{l_len + f_len}\tF\n"
                            f"{l_len + f_len + 1}\t{l_len + f_len + r_len}\tS\t{l_len + 101}\t{l_len + 100 + r_len}\n"
                        )
                    else:
                        output = Path(command[max(i for i, value in enumerate(command) if value == "-o") + 1])
                        input_fasta = Path(command[command.index("-i") + 1])
                        name = input_fasta.read_text().splitlines()[0][1:]
                        folder = output / "iteration-1/tmp"
                        folder.mkdir(parents=True)
                        (output / "iteration-1/gapclosed.fasta").write_text(f">{name}\n{full_seq}\n")
                        (folder / "info_filter2").write_text(
                            f"{name}(:{l_len + 1}-{l_len + 100}\tLR1(:{l_len}-{l_len + f_len + 1}(:+\t{name}(:{l_len}-{l_len + 101}\n"
                        )
                    return subprocess.CompletedProcess(command, 0)

                with mock.patch.object(native.subprocess, "run", side_effect=fake_collapse):
                    result = native.stage_refinement(root, tool, groups, 1)
                stage = Path(result["staging"])
                p = result["provenance"]
                self.assertEqual(p["accepted_edit_count"], 0)
                self.assertEqual(p["counts"], {"closed": 0, "partial": 0, "rejected": 1, "unfilled": 0})
                self.assertEqual(p["rejected_candidates"][0]["reason"], "suspect_tandem_repeat_collapse")
                self.assertEqual(
                    b"".join((stage / "assembly.fa").read_bytes().splitlines()[1:]),
                    b"".join(genome.read_bytes().splitlines()[1:]),
                )
                self.assertFalse(list((root / "04_refinement").rglob("patches.fa")))


if __name__ == "__main__":
    unittest.main()
