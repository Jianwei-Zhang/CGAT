"""chr_assignment_policy: v1 byte identity, v2 group projection, screening parity and pinned resolution."""

import csv
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from server.tests.locality_fixture import paf
from server.tools.long_cigar_recovery import adaptive_screening as screening
from server.tools.lgz_core import reference_locality as rl

TOOLS = Path(__file__).resolve().parents[1] / "tools"
K = 1000
CHRS = {"chr1": 3_000_000, "chr2": 3_000_000, "chr3": 3_000_000}
CONTIGS = {
    "ds1": {
        "ps": (300 * K, [paf("ps", 300 * K, 0, 300 * K, "+", "chr1", 0, 300 * K, tl=CHRS["chr1"]),
                         paf("ps", 300 * K, 0, 300 * K, "-", "chr2", 0, 300 * K, mq=0, tp="S", de=0.02, tl=CHRS["chr2"])]),
        "half": (400 * K, [paf("half", 400 * K, 0, 200 * K, "+", "chr1", 400 * K, 600 * K, tl=CHRS["chr1"]),
                           paf("half", 400 * K, 200 * K, 400 * K, "+", "chr3", 0, 200 * K, tl=CHRS["chr3"])]),
        "maj": (400 * K, [paf("maj", 400 * K, 0, 280 * K, "-", "chr2", 900 * K, 1180 * K, tl=CHRS["chr2"]),
                          paf("maj", 400 * K, 280 * K, 400 * K, "+", "chr3", 900 * K, 1020 * K, tl=CHRS["chr3"])]),
        "mid": (400 * K, [paf("mid", 400 * K, 0, 220 * K, "+", "chr3", 1500 * K, 1720 * K, tl=CHRS["chr3"]),
                          paf("mid", 400 * K, 220 * K, 400 * K, "+", "chr1", 1500 * K, 1680 * K, tl=CHRS["chr1"])]),
    },
    "ds2": {
        "tie": (200 * K, [paf("tie", 200 * K, 0, 200 * K, "+", "chr1", 2000 * K, 2200 * K, tl=CHRS["chr1"], de=0.001),
                          paf("tie", 200 * K, 0, 200 * K, "+", "chr2", 2000 * K, 2200 * K, tl=CHRS["chr2"], de=0.004)]),
        "solo": (150 * K, [paf("solo", 150 * K, 0, 150 * K, "+", "chr1", 100 * K, 250 * K, tl=CHRS["chr1"])]),
        "none": (50 * K, []),
    },
}
FIELDS = ["dataset_name", "seq_name", "seq_length_bp", "assigned_chr_name", "source_orientation",
          "orientation_source", "support_bp", "support_percent", "anchor_start"]


def write_tsv(path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def make_workspace(root, pin=None):
    (root / "data/reference").mkdir(parents=True)
    (root / ".lib/tools").mkdir(parents=True)
    shutil.copy2(TOOLS / "self_alignment_batches.py", root / ".lib/tools/self_alignment_batches.py")
    (root / "data/reference/ref.fa").write_text("".join(f">{c}\n{'C' * n}\n" for c, n in CHRS.items()))
    datasets = []
    for ds, contigs in CONTIGS.items():
        fasta = root / f"data/datasets/{ds}.fa"
        fasta.parent.mkdir(parents=True, exist_ok=True)
        fasta.write_text("".join(f">{q}\n{'A' * n}\n" for q, (n, _) in contigs.items()))
        run = root / f"runs/{ds}_vs_ref"
        run.mkdir(parents=True)
        (run / "result.paf").write_text("".join(line for _, rows in contigs.values() for line in rows))
        datasets.append([ds, ds, "1", f"data/datasets/{ds}.fa", "", "true"])
    write_tsv(root / "metadata/datasets.tsv", ["dataset_name", "assembler", "assembler_version", "fasta_relpath",
                                               "fai_relpath", "self_alignment_available"], datasets)
    write_tsv(root / "metadata/reference.tsv", ["reference_name", "fasta_relpath"], [["ref", "data/reference/ref.fa"]])
    write_tsv(root / "metadata/package.tsv", ["chr_assignment_min_coverage_percent", "self_alignment_scope"],
              [["60", "chr_partition"]])
    options = [["threads", "1"]] + ([["chr_assignment_policy", pin]] if pin else [])
    write_tsv(root / "metadata/prepare_options.tsv", ["key", "value"], options)
    return root


def run_assign(root, *args):
    env = {**os.environ, "GPM_FAST_WORK_ROOT": str(root), "GPM_FAST_THREADS": "1", "GPM_FAST_MINIMAP_PRESET": "asm10",
           "GPM_FAST_SELF_MIN_CHAIN_SCORE": "40", "GPM_FAST_SELF_MINIMIZERS": "3", "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, str(TOOLS / "assign_chr_groups.py"), *args], env=env,
                          capture_output=True, text=True)


def outputs(root):
    names = ["metadata/chr_assignments.tsv", "metadata/source_seq_locator.tsv"]
    names += sorted(p.relative_to(root).as_posix() for p in (root / "data/partitions").rglob("*.fa"))
    names += sorted(p.relative_to(root).as_posix() for p in (root / "runs").glob("chr_*/datasets/*.fa"))
    names += sorted(p.relative_to(root).as_posix() for p in (root / "runs").glob("chr_*/q0_alignment_inputs.json"))
    return {name: (root / name).read_bytes() for name in names}


def assignment_rows(root):
    with (root / "metadata/chr_assignments.tsv").open() as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        assert reader.fieldnames == FIELDS, reader.fieldnames
        return list(reader)


@unittest.skipUnless(shutil.which("minimap2"), "assign_chr_groups writes minimap2 self-batch plans")
class ChrAssignmentPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)

    def assign(self, name, *args, pin=None, ok=True):
        root = make_workspace(self.base / name, pin)
        result = run_assign(root, *args)
        if ok:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return root, result

    def test_v1_is_the_default_and_byte_identical_to_explicit_v1(self):
        default, _ = self.assign("default")
        explicit, _ = self.assign("explicit", "--policy", "v1")
        pinned, _ = self.assign("pinned", pin="v1")
        self.assertEqual(outputs(default), outputs(explicit))
        self.assertEqual(outputs(default), outputs(pinned))
        self.assertFalse((default / "metadata/chr_assignment_arms.tsv").exists())
        rows = {(r["seq_name"], r["assigned_chr_name"]) for r in assignment_rows(default)}
        # v1 counts MAPQ-0 secondaries and both chimera halves at 50/50? no: 50% < 60%.
        self.assertIn(("ps", "chr2"), rows)
        self.assertIn(("tie", "chr1"), rows)

    def test_v2_group_projection_contract_and_sidecar(self):
        root, _ = self.assign("v2", "--policy", "v2")
        rows = assignment_rows(root)
        got = {(r["dataset_name"], r["seq_name"]): sorted(x["assigned_chr_name"] for x in rows if x["seq_name"] == r["seq_name"])
               for r in rows}
        self.assertEqual(got[("ds1", "ps")], ["chr1"])  # secondary-only bloat suppressed
        self.assertNotIn(("ds1", "half"), got)  # 50/50 chimera -> unplaced, never dual-partitioned
        self.assertEqual(got[("ds1", "maj")], ["chr2"])  # 70/30 -> majority only
        self.assertEqual(got[("ds1", "mid")], ["chr3"])  # 55/45: mount closes the 50-60% hole
        self.assertEqual(got[("ds2", "tie")], ["chr1", "chr2"])  # genuine homoeolog tie retained
        maj = next(r for r in rows if r["seq_name"] == "maj")
        self.assertEqual(maj["source_orientation"], "-")
        locator = {r[1]: r[2] for r in csv.reader((root / "metadata/source_seq_locator.tsv").read_text().splitlines(), delimiter="\t")}
        self.assertEqual(locator["half"], "data/partitions/unplaced/ds1.fa")
        self.assertEqual(locator["none"], "data/partitions/unplaced/ds2.fa")
        arms = list(csv.DictReader((root / "metadata/chr_assignment_arms.tsv").read_text().splitlines(), delimiter="\t"))
        self.assertEqual({r["locality_class"] for r in arms if r["seq_name"] == "half"}, {"split_arm_inter_chr"})
        self.assertEqual({r["locality_class"] for r in arms if r["seq_name"] == "none"}, {"unaligned"})

    def test_partitions_equal_groups_under_both_policies(self):
        for policy in ("v1", "v2"):
            root, _ = self.assign(policy + "-groups", "--policy", policy)
            grouped = {}
            for row in assignment_rows(root):
                grouped.setdefault((row["assigned_chr_name"], row["dataset_name"]), set()).add(row["seq_name"])
            for chrom in CHRS:
                for ds in CONTIGS:
                    path = root / f"runs/chr_{chrom}/datasets/{ds}.fa"
                    names = {line[1:].strip() for line in path.read_text().splitlines() if line.startswith(">")} \
                        if path.exists() else set()
                    self.assertEqual(names, grouped.get((chrom, ds), set()), (policy, chrom, ds))
                    partition = root / f"data/partitions/chr/{chrom}/{ds}.fa"
                    self.assertEqual(partition.exists(), bool(names))

    def test_v2_matches_adaptive_screening_consumer_projection(self):
        root, _ = self.assign("parity", "--policy", "v2")
        rows = assignment_rows(root)
        limits = screening.assignment_limits(0.60, "v2")
        self.assertEqual(screening.assignment_identity(limits), {"chr_assignment_policy": "v2"})
        self.assertEqual(screening.assignment_identity(screening.assignment_limits(0.60)), {})
        for ds, contigs in CONTIGS.items():
            records = [{"name": q, "length": n} for q, (n, _) in contigs.items()]
            profile = screening.coverage_profile(root / f"runs/{ds}_vs_ref/result.paf", records, "v2")
            for q, (n, _) in contigs.items():
                expected = {r["assigned_chr_name"]: {"orientation": r["source_orientation"], "covered": int(r["support_bp"]),
                                                     "anchor_start": int(r["anchor_start"])}
                            for r in rows if (r["dataset_name"], r["seq_name"]) == (ds, q)}
                self.assertEqual(screening.consumer_assignments(profile[q], limits), expected, (ds, q))
        with self.assertRaises(ValueError):
            screening.consumer_assignments({"length": 10, "assignment_candidates": {}}, limits)

    def test_adaptive_screening_v2_derives_multipart_for_two_part_wheat(self):
        # Shadowed partial contig (40% of contig => not mounted by place_contig):
        # chr1A MAPQ=60 vs identical chr1B MAPQ=0. Single-part assigns chr1A at 30%;
        # 2-part wheat (via reference_bases, index_part_count, or observed PAF target
        # lengths >= 8 Gb) derives multipart=True and abstains identically to assign_chr_groups.
        paf_single = self.base / "shadow_single.paf"
        paf_single.write_text("".join([
            paf("sh", 200 * K, 0, 80 * K, "+", "chr1A", 0, 80 * K, tl=1_000_000, de=0.001),
            paf("sh", 200 * K, 0, 80 * K, "+", "chr1B", 0, 80 * K, tl=1_000_000, mq=0, de=0.001),
        ]))
        records = [{"name": "sh", "length": 200 * K}]
        limits = screening.assignment_limits(0.30, "v2")
        single_prof = screening.coverage_profile(paf_single, records, "v2")
        self.assertEqual(sorted(screening.consumer_assignments(single_prof["sh"], limits)), ["chr1A"])
        by_bases = screening.coverage_profile(paf_single, records, "v2", reference_bases=14_500_000_000)
        self.assertEqual(screening.consumer_assignments(by_bases["sh"], limits), {})
        by_parts = screening.coverage_profile(paf_single, records, "v2", index_part_count=2)
        self.assertEqual(screening.consumer_assignments(by_parts["sh"], limits), {})
        paf_wheat = self.base / "shadow_wheat.paf"
        paf_wheat.write_text("".join([
            paf("sh", 200 * K, 0, 80 * K, "+", "chr1A", 0, 80 * K, tl=4_500_000_000, de=0.001),
            paf("sh", 200 * K, 0, 80 * K, "+", "chr1B", 0, 80 * K, tl=4_500_000_000, mq=0, de=0.001),
        ]))
        by_paf = screening.coverage_profile(paf_wheat, records, "v2")
        self.assertEqual(screening.consumer_assignments(by_paf["sh"], limits), {})

    def test_pinned_policy_is_honored_and_conflicts_fail(self):
        pinned, _ = self.assign("pinned-v2", pin="v2")
        explicit, _ = self.assign("explicit-v2", "--policy", "v2")
        self.assertEqual(outputs(pinned), outputs(explicit))
        _, result = self.assign("conflict", "--policy", "v1", pin="v2", ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("conflicts with the pinned chr_assignment_policy", result.stderr)
        self.assertEqual(screening.prepared_assignment_policy(pinned), "v2")
        self.assertEqual(screening.prepared_assignment_policy(self.assign("legacy")[0]), "v1")

    def test_add_dataset_stage_carries_the_pin(self):
        for pin, expected in (("v2", " --policy v2"), (None, "")):
            with self.subTest(pin=pin):
                root = make_workspace(self.base / f"add-{pin}", pin)
                template = (TOOLS.parent / "templates/assign_chr_groups.sh").read_text()
                (root / "assign_chr_groups.sh").write_text(template)
                (root / "data/datasets/new.fa").write_text(">n\nACGT\n")
                (root / "runs/new_vs_ref").mkdir(parents=True)
                result = subprocess.run([sys.executable, str(TOOLS / "add_dataset_stage.py"), str(root), "new", "asm10",
                                         "1", "false"], capture_output=True, text=True,
                                        env={**os.environ, "PYTHONPATH": str(TOOLS), "PYTHONDONTWRITEBYTECODE": "1"})
                self.assertEqual(result.returncode, 0, result.stderr)
                line = next(l for l in (root / "assign_chr_groups.sh").read_text().splitlines() if "assign_chr_groups.py" in l)
                self.assertTrue(line.endswith('assign_chr_groups.py"' + expected), line)


if __name__ == "__main__":
    unittest.main()
