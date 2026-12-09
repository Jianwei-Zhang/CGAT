"""Certified cut policy, exact source conservation, and stage-shared authorization."""

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from server.tests.test_q0_admission import EvidenceFixture, dna
from server.tests.test_q0_publication import complete_workspace, TOOL
from server.tests.test_source_intervals import A, B, authorization, candidate, gap, segment
from server.tools.lgz_core.common import read_fasta, reverse_complement, sha256_file
from server.tools.lgz_core.q0_breakpoints import review, clip_hit, SCHEMA
from server.tools.lgz_core.q0_dataset_backbone import PathScore, guarded_select
from server.tools.lgz_core.q0_publication import validate_prepared_q0, FREEZE, SELECTION, unoccupied
from server.tools.lgz_core.q0_sources import Interval, Q0EvidenceError


def certificate(source_hashes, paf_hash, ref_hash):
    return dict(
        schema=SCHEMA,
        reference_sha256=ref_hash,
        junctions=[
            dict(
                dataset="a",
                contig="fusion",
                source_fasta_sha256=source_hashes["a"],
                paf_sha256=paf_hash,
                left=dict(target="chr1", strand="+", edge=2004),
                right=dict(target="chr2", strand="-", edge=2000),
                shared_junction=False,
                opposing_assemblies=[
                    dict(
                        dataset=d,
                        method=d,
                        fasta_sha256=source_hashes[d],
                        left_contig="left",
                        right_contig="right",
                    )
                    for d in ("b", "c")
                ],
                assay=dict(
                    libraries=["a" * 64],
                    evidence_sha256="f" * 64,
                    powered=True,
                    credible_spans=0,
                    left_controls=5,
                    right_controls=5,
                    left_alternative=3,
                    right_alternative=3,
                ),
            )
        ],
    )


class PolicyTests(unittest.TestCase):
    def test_review_is_parent_atomic_and_conservative(self):
        hashes = {d: d * 64 for d in "abc"}
        doc = certificate(hashes, "d" * 64, "f" * 64)

        def check(x):
            return review(
                x,
                "f" * 64,
                hashes,
                {"a": "d" * 64},
                {("a", "fusion"): 4100, **{(d, q): 100 for d in "bc" for q in ("left", "right")}},
                {"chr1", "chr2"},
            )[0]

        self.assertEqual(check(doc), {("a", "fusion"): [(2000, 2004)]})
        for field, value in [
            ("powered", False),
            ("credible_spans", 1),
            ("left_controls", 4),
            ("right_alternative", 2),
        ]:
            x = copy.deepcopy(doc)
            x["junctions"][0]["assay"][field] = value
            self.assertEqual(check(x), {})
        for mutate in (
            lambda j: j.update(shared_junction=True),
            lambda j: j["opposing_assemblies"][1].update(method="b"),
        ):
            x = copy.deepcopy(doc)
            mutate(x["junctions"][0])
            self.assertEqual(check(x), {})
        x = copy.deepcopy(doc)
        j = copy.deepcopy(x["junctions"][0])
        j["left"]["edge"] = 3000
        j["right"]["edge"] = 3000
        j["shared_junction"] = True
        x["junctions"].append(j)
        self.assertEqual(check(x), {})
        x["junctions"][0]["paf_sha256"] = "0" * 64
        with self.assertRaises(Q0EvidenceError):
            check(x)

    def test_intrachromosomal_certificate_validation_and_mixed_parent_protection(self):
        from server.tools.lgz_core.q0_publication import cut_map

        hashes = {d: d * 64 for d in "abc"}
        doc = certificate(hashes, "d" * 64, "f" * 64)
        j0 = doc["junctions"][0]
        j0["left"] = dict(target="chr1", strand="-", edge=2000)
        j0["right"] = dict(target="chr1", strand="-", edge=2004)
        # Witness "b" uses a single continuous T2T contig with collinear_separation_bp >= 500_000;
        # witness "c" uses two distinct contigs.
        j0["opposing_assemblies"][0]["left_contig"] = "t2t"
        j0["opposing_assemblies"][0]["right_contig"] = "t2t"
        j0["opposing_assemblies"][0]["collinear_separation_bp"] = 1_000_000

        lengths = {
            ("a", "fusion"): 6000,
            ("b", "t2t"): 2_000_000,
            ("c", "left"): 100,
            ("c", "right"): 100,
        }

        def check(x):
            return review(x, "f" * 64, hashes, {"a": "d" * 64}, lengths, {"chr1", "chr2"})

        cuts, diags = check(doc)
        self.assertEqual(cuts, {("a", "fusion"): [(2000, 2004)]})
        self.assertEqual([d["status"] for d in diags], ["certified_misjoin"])
        self.assertEqual(cut_map({"breakpoint_reviews": diags}), cuts)

        # Single-contig witness without sufficient collinear_separation_bp is not counted as opposing.
        too_close = copy.deepcopy(doc)
        too_close["junctions"][0]["opposing_assemblies"][0]["collinear_separation_bp"] = 100_000
        self.assertEqual(check(too_close)[0], {})

        missing_sep = copy.deepcopy(doc)
        del missing_sep["junctions"][0]["opposing_assemblies"][0]["collinear_separation_bp"]
        self.assertEqual(check(missing_sep)[0], {})

        # Real biological intra-chromosomal inversion (credible_spans > 0 or shared_junction) stays uncut.
        for mutate in (
            lambda j: j["assay"].update(credible_spans=5),
            lambda j: j.update(shared_junction=True),
            lambda j: j["assay"].update(powered=False),
        ):
            bio = copy.deepcopy(doc)
            mutate(bio["junctions"][0])
            c, d = check(bio)
            self.assertEqual(c, {})
            self.assertEqual([row["status"] for row in d], ["protected"])

        # Mixed parent: certified cross-chromosome chimera + protected biological intra-chr inversion
        # on the same contig cuts ONLY the cross-chromosome misjoin and keeps the inversion intact.
        mixed = copy.deepcopy(doc)
        cross = copy.deepcopy(doc["junctions"][0])
        cross["left"] = dict(target="chr2", strand="-", edge=1000)
        cross["right"] = dict(target="chr1", strand="+", edge=1004)
        cross["opposing_assemblies"][0] = dict(
            dataset="b", method="b", fasta_sha256=hashes["b"], left_contig="t2t", right_contig="other"
        )
        lengths[("b", "other")] = 100
        mixed["junctions"][0]["assay"]["credible_spans"] = 12  # protected biological intra-chr SV
        mixed["junctions"].append(cross)
        m_cuts, m_diags = check(mixed)
        self.assertEqual(m_cuts, {("a", "fusion"): [(1000, 1004)]})
        self.assertEqual([row["status"] for row in m_diags], ["certified_misjoin", "protected"])
        self.assertEqual(cut_map({"breakpoint_reviews": m_diags}), m_cuts)

    def test_indels_project_on_both_strands_and_missing_partial_cigar_fails(self):
        for strand, lo, hi in (("+", 3, 8), ("-", 2, 7)):
            hit = (0, 10, strand, "ref", 10, 20, 60, False)
            self.assertEqual(clip_hit(hit, lo, hi, b"4=2I1X2D3=")[4:6], (13, 18))
            with self.assertRaises(Q0EvidenceError):
                clip_hit(hit, lo, hi, None)
            with self.assertRaises(Q0EvidenceError):
                clip_hit(hit, lo, hi, b"4=2I1X2D4=")
        self.assertIsNone(clip_hit((0, 10, "+", "ref", 10, 20, 60, False), 4, 6, b"4=2I1X2D3="))

    def test_guard_measures_true_coverage_against_the_same_pool(self):
        def choose(coverage, gaps, residual=0):
            a = PathScore("a", ("x",), 10000, 10000, 0, 4000, 4000)
            b = PathScore("b", ("y",), coverage, coverage, gaps, residual, residual)
            win, diag = guarded_select([a, b], 10000)
            return win.ds, diag["reverted"]

        self.assertEqual(choose(9500, 0), ("b", None))
        self.assertEqual(choose(9499, 0), ("a", "coverage_loss_gt_5pp"))
        self.assertEqual(choose(9900, 1), ("b", None))
        self.assertEqual(choose(9899, 1), ("b", None))
        self.assertEqual(choose(9899, 1, residual=1), ("a", "coverage_loss_gt_1pp_and_more_gaps"))

    def test_live_fences_on_guides_edits_and_adjacent_arms(self):
        a = authorization()
        a.fences = {A: [[100, 110], [300, 300]]}
        paths = {"chr1": [segment(A, 0, 100), gap(), segment(B)]}
        self.assertEqual(
            unoccupied(
                {(A.dataset, A.contig): (Interval(0, 350),)}, {}, {(A.dataset, A.contig): a.fences[A]}
            )[(A.dataset, A.contig)],
            (Interval(0, 100), Interval(110, 300), Interval(300, 350)),
        )
        for stage, kind in [("q0", "D0"), ("q1", "D0"), ("q2", "Dtel")]:
            frame = a.frame(paths, kind, stage)
            self.assertEqual(
                frame.try_accept(candidate(start=250, end=301)), "donor_crosses_forbidden_junction"
            )
            self.assertEqual(
                frame.try_accept(candidate(start=220, end=230, anchor_source_interval=(251, 310))),
                "donor_crosses_forbidden_junction",
            )
            self.assertEqual(
                frame.try_accept(candidate(start=110, end=130)), "donor_rejoins_forbidden_junction"
            )
            self.assertIsNone(frame.try_accept(candidate(start=160, end=185, target=(210, 235))))
        with self.assertRaisesRegex(Q0EvidenceError, "rejoins"):
            a.validate_paths({"chr1": [segment(A, 110, 200, "-"), segment(A, 0, 100, "-")]})


def build_fixture(directory):
    f = EvidenceFixture({"chr1": 3000, "chr2": 3000})
    left, right = dna(2000, 17), dna(2100, 27)
    parent = f.source("fusion", left + "GGGG" + reverse_complement(right), "a")
    f.ref(parent, (0, 2004), (0, 2004))
    f.ref(parent, (2000, 4104), (0, 2104), chromosome="chr2", strand="-")
    for seed, ds in enumerate(["b", "c"]):
        f.source("left", dna(600, 70 + seed), ds)
        f.source("right", dna(700, 80 + seed), ds)
    root = complete_workspace(f, Path(directory), unassign={parent})
    (root / "metadata/reference_chr_locator.tsv").write_text(
        "reference_chr_name\tfasta_relpath\nchr1\tdata/reference/ref.fa\nchr2\tdata/reference/ref.fa\n"
    )
    (root / "metadata/source_seq_n_regions.tsv").write_text(
        "dataset_name\tseq_name\tstart_bp\tend_bp\tlength_bp\n"
    )
    doc = certificate(
        {d: sha256_file(root / f"data/datasets/{d}.fa") for d in "abc"},
        sha256_file(root / "runs/a_vs_ref/result.paf"),
        sha256_file(root / "data/reference/ref.fa"),
    )
    cert = root.parent / "reviewed.json"
    cert.write_text(json.dumps(doc))
    command = [sys.executable, "-B", str(TOOL), "--server-dir", str(root), "--threads", "1"]
    subprocess.run([*command, "--q0-breakpoints", str(cert)], check=True, capture_output=True, text=True)
    return root, command, {"chr1": left, "chr2": right}


class PublicationTests(unittest.TestCase):
    def test_real_cli_emits_disjoint_promoted_arms_and_locks_the_bracket(self):
        with tempfile.TemporaryDirectory() as directory:
            root, command, expected = build_fixture(directory)
            self.assertEqual(dict(read_fasta(root / "grt/q/q0.fa")), expected)
            initial = (root / FREEZE).read_bytes()
            freeze = validate_prepared_q0(root)
            row = next(r for r in freeze["sources"] if r["source"]["dataset"] == "a")
            self.assertEqual(row["forbidden_edges"], [[2000, 2004]])
            self.assertEqual(row["available"], [])
            self.assertEqual(row["occupied"], [dict(start=0, end=2000), dict(start=2004, end=4104)])
            subprocess.run(command, check=True, capture_output=True)
            self.assertEqual((root / FREEZE).read_bytes(), initial)
            sel = json.loads((root / SELECTION).read_bytes())
            idx = sel["construction"]["reference_row_index"]["a"]["fusion"]["arms"]
            self.assertEqual({arm["target"] for arm in idx}, {"chr1", "chr2"})
            row["forbidden_edges"] = []
            (root / FREEZE).write_text(json.dumps(freeze))
            with self.assertRaisesRegex(Q0EvidenceError, "fences"):
                validate_prepared_q0(root)

    def test_intrachromosomal_certified_split_places_both_arms_in_reference_order(self):
        # Mirrors 06_Mishima-AB ptg000051l: one contig fuses a distal '-' segment [8000, 10000)
        # to an upstream '-' segment [2000, 3500) on the SAME chromosome chr1, with mid_ctg
        # sitting between them at [4000, 7000). Cutting the certified intra-chromosomal misjoin
        # places arm2 at [2000, 3500), mid_ctg at [4000, 7000), and arm1 at [8000, 10000).
        with tempfile.TemporaryDirectory() as directory:
            f = EvidenceFixture({"chr1": 10_000})
            seg_distal = dna(2000, 101)
            seg_mid = dna(3000, 102)
            seg_upstream = dna(1500, 103)
            misjoin_seq = reverse_complement(seg_distal) + "TTTT" + reverse_complement(seg_upstream)
            misjoin = f.source("ptg51", misjoin_seq, "a")
            mid = f.source("mid", seg_mid, "a")
            f.ref(misjoin, (0, 2000), (8000, 10_000), chromosome="chr1", strand="-")
            f.ref(misjoin, (2004, 3504), (2000, 3500), chromosome="chr1", strand="-")
            f.ref(mid, (0, 3000), (4000, 7000), chromosome="chr1", strand="+")
            for seed, ds in enumerate(["b", "c"]):
                f.source("left", dna(600, 200 + seed), ds)
                f.source("right", dna(600, 210 + seed), ds)
            root = complete_workspace(f, Path(directory), unassign={misjoin})
            (root / "metadata/reference_chr_locator.tsv").write_text(
                "reference_chr_name\tfasta_relpath\nchr1\tdata/reference/ref.fa\n"
            )
            (root / "metadata/source_seq_n_regions.tsv").write_text(
                "dataset_name\tseq_name\tstart_bp\tend_bp\tlength_bp\n"
            )
            hashes = {d: sha256_file(root / f"data/datasets/{d}.fa") for d in "abc"}
            doc = certificate(
                hashes,
                sha256_file(root / "runs/a_vs_ref/result.paf"),
                sha256_file(root / "data/reference/ref.fa"),
            )
            doc["junctions"][0]["contig"] = "ptg51"
            doc["junctions"][0]["left"] = dict(target="chr1", strand="-", edge=2000)
            doc["junctions"][0]["right"] = dict(target="chr1", strand="-", edge=2004)
            cert = root.parent / "intra_reviewed.json"
            cert.write_text(json.dumps(doc))
            command = [sys.executable, "-B", str(TOOL), "--server-dir", str(root), "--threads", "1"]
            subprocess.run([*command, "--q0-breakpoints", str(cert)], check=True, capture_output=True, text=True)

            freeze = validate_prepared_q0(root)
            row = next(
                r for r in freeze["sources"] if r["source"]["dataset"] == "a" and r["source"]["contig"] == "ptg51"
            )
            self.assertEqual(row["forbidden_edges"], [[2000, 2004]])
            self.assertEqual(row["occupied"], [dict(start=0, end=2000), dict(start=2004, end=3504)])

            sel = json.loads((root / SELECTION).read_bytes())
            slices = sel["construction"]["searches"]["chr1"]["path"]["slices"]
            self.assertEqual(
                [(s["source"]["contig"], s["interval"]["start"], s["interval"]["end"], s["orientation"]) for s in slices],
                [
                    ("ptg51", 2004, 3504, "-"),
                    ("mid", 0, 3000, "+"),
                    ("ptg51", 0, 2000, "-"),
                ],
            )
            expected_q0 = seg_upstream + ("N" * 100) + seg_mid + ("N" * 100) + seg_distal
            self.assertEqual(dict(read_fasta(root / "grt/q/q0.fa")), {"chr1": expected_q0})


class ComponentScoringTests(unittest.TestCase):
    def test_penalty_thresholds_are_per_original_query_union_not_hit_count(self):
        from server.tools.lgz_core.q0_backbone_prepare import dataset_paths

        # FAI-length stand-in: no multi-Mb test sequence allocation is needed.
        with tempfile.TemporaryDirectory() as directory:
            paf = Path(directory) / "ref.paf"
            for length, spill, expected in [
                (20_000_000, 1_000_000, 1_000_000),
                (20_000_001, 1_000_000, 1_000_000),
                (10_000_000, 999_999, 0),
            ]:
                locs = [
                    ("A", 0, length - spill),
                    ("B", length - spill, length),
                    ("B", length - spill, length),
                ]
                paf.write_text(
                    "".join(
                        f"q\t{length}\t{a}\t{b}\t+\t{t}\t{length}\t0\t{b - a}\t{b - a}\t{b - a}\t60\n"
                        for t, a, b in locs
                    )
                )
                key = ("d", "q")
                p = dataset_paths("d", paf, {"A": length, "B": length}, {key}, {key: range(length)})["A"]
                self.assertEqual((p.spill, p.penalty), (spill, expected))
                self.assertEqual(bool(p.shadow), spill >= 250_000 and 20 * spill >= length)

    def test_distributed_subthreshold_spill_is_never_charged_to_path(self):
        from server.tools.lgz_core.q0_backbone_prepare import dataset_paths

        with tempfile.TemporaryDirectory() as directory:
            paf = Path(directory) / "result.paf"
            lines = []
            seq = {}
            for i, name in enumerate(("p", "q")):
                seq["d", name] = range(2000000)
                for t, a, b, pos in [("A", 0, 1400000, 1400000 * i), ("B", 1400000, 2000000, 0)]:
                    lines.append(
                        f"{name}\t2000000\t{a}\t{b}\t+\t{t}\t3000000\t{pos}\t{pos + b - a}\t{b - a}\t{b - a}\t60"
                    )
            paf.write_text("\n".join(lines) + "\n")
            path = dataset_paths("d", paf, {"A": 3000000, "B": 3000000}, set(seq), seq)["A"]
            self.assertEqual((path.spill,path.penalty,len(path.shadow)),(1200000,0,2))

    def test_dispersed_satellite_repeats_are_not_penalized_while_collinear_chimera_is(self):
        from server.tools.lgz_core.q0_backbone_prepare import dataset_paths

        with tempfile.TemporaryDirectory() as directory:
            paf = Path(directory) / "sat.paf"
            qlen = 160_000_000
            refs = {"A": 150_000_000, **{f"F{i}": 150_000_000 for i in range(6)}}
            # Contig q_sat: 145 Mb high-identity on A + 15 Mb of 25 kb windowed MAPQ=255
            # satellite hits (~90% identity) dispersed across F0..F5.
            rows = [
                f"q_sat\t{qlen}\t15000000\t{qlen}\t+\tA\t150000000\t0\t145000000\t144850000\t145000000\t255\tzw:Z:gpm_window_00000001"
            ]
            for idx in range(200):
                qs = idx * 50_000
                qe = qs + 25_000
                ft = f"F{idx % 6}"
                ts = (idx // 6) * 60_000
                rows.append(
                    f"q_sat\t{qlen}\t{qs}\t{qe}\t+\t{ft}\t150000000\t{ts}\t{ts + 25000}\t22500\t25000\t255\tzw:Z:gpm_window_00000002"
                )
            # Also add a few 100 kb high-identity dispersed shards (<250 kb per chr): still not a chimera.
            for i in range(6):
                qs = 10_000_000 + i * 200_000
                rows.append(
                    f"q_sat\t{qlen}\t{qs}\t{qs + 150000}\t+\tF{i}\t150000000\t1000000\t1150000\t149500\t150000\t255\tzw:Z:gpm_window_00000003"
                )
            paf.write_text("\n".join(rows) + "\n")
            key = ("d", "q_sat")
            path = dataset_paths("d", paf, refs, {key}, {key: range(qlen)})["A"]
            self.assertEqual((path.spill, path.penalty, path.shadow), (0, 0, ()))

            # Contig q_chim: real 14.5 Mb collinear fusion with F0 (high identity, even across 2 inverted arms).
            chim_rows = [
                f"q_chim\t{qlen}\t15000000\t{qlen}\t+\tA\t150000000\t0\t145000000\t144850000\t145000000\t60",
                f"q_chim\t{qlen}\t0\t3500000\t+\tF0\t150000000\t1000000\t4500000\t3490000\t3500000\t60",
                f"q_chim\t{qlen}\t3500000\t14500000\t-\tF0\t150000000\t5000000\t16000000\t10970000\t11000000\t60",
            ]
            paf.write_text("\n".join(chim_rows) + "\n")
            ckey = ("d", "q_chim")
            cpath = dataset_paths("d", paf, refs, {ckey}, {ckey: range(qlen)})["A"]
            self.assertEqual((cpath.spill, cpath.penalty), (14_500_000, 14_500_000))
            self.assertEqual(len(cpath.shadow), 1)

    def test_corrupt_offset_and_duplicate_global_occupancy_fail_validation(self):
        from server.tools.lgz_core.q0_backbone_prepare import Backbone
        from server.tools.lgz_core.q0_publication import source_occupancy

        with tempfile.TemporaryDirectory() as directory:
            root, _, _ = build_fixture(directory)
            selection = json.loads((root / SELECTION).read_bytes())
            decisions = selection["construction"]
            occ = decisions["occupied_intervals"]
            occ.append(occ[0])
            with self.assertRaisesRegex(Q0EvidenceError, "overlapping"):
                source_occupancy(Backbone({}, decisions))
            occ.pop()
            arms = decisions["reference_row_index"]["a"]["fusion"]["arms"]
            arms[1]["rows"][0][2] = arms[0]["rows"][0][2]
            (root / SELECTION).write_text(json.dumps(selection))
            freeze = json.loads((root / FREEZE).read_bytes())
            h = sha256_file(root / SELECTION)
            freeze.update(selection_sha256=h)
            freeze["artifacts"][SELECTION] = h
            (root / FREEZE).write_text(json.dumps(freeze))
            with self.assertRaisesRegex(Q0EvidenceError, "offset"):
                validate_prepared_q0(root)


class CertifiedDeliveryTests(unittest.TestCase):
    """Real tools on the small two-chromosome regression (no mocks for Q1–Q3)."""

    @classmethod
    def setUpClass(cls):
        from server.tests.test_source_structural_pipeline import RealSourceStructuralPipelineTests

        cls.pipeline = RealSourceStructuralPipelineTests()
        cls.pipeline.setUpClass()

    def test_reverse_arm_survives_repairs_and_both_compact_projections(self):
        from server.tools.lgz_core.contract.validator import validate_contract

        with tempfile.TemporaryDirectory() as directory:
            root, _, expected = build_fixture(directory)
            self.assertEqual(self.pipeline.run_pipeline(root), expected)
            subprocess.run(
                [
                    sys.executable,
                    str(TOOL.with_name("lgz_evidence_package.py")),
                    "--server-dir",
                    str(root),
                    "--threads",
                    "1",
                ],
                check=True,
                capture_output=True,
            )
            self.assertEqual(validate_contract(root, publication=True)["used_contigs"], 2)
            for mode in ("--include-fasta", "--no-fasta"):
                output = Path(directory) / mode[2:]
                subprocess.run(
                    [
                        sys.executable,
                        str(TOOL.with_name("lgz_app_package.py")),
                        "--source",
                        str(root),
                        "--staging",
                        str(output),
                        mode,
                    ],
                    check=True,
                    capture_output=True,
                )
                projected = json.loads((output / "metadata/grt_final_path.json").read_text())
                intervals = [
                    (
                        chr_["chr"],
                        s["source"]["contig"],
                        s["source"]["start"],
                        s["source"]["end"],
                        s["orientation"],
                    )
                    for chr_ in projected["chromosomes"]
                    for s in chr_["segments"]
                ]
                self.assertEqual(
                    intervals, [("chr1", "fusion", 1, 2000, "+"), ("chr2", "fusion", 2005, 4104, "-")]
                )
                self.assertEqual((output / "data/datasets/a.fa").is_file(), mode == "--include-fasta")
