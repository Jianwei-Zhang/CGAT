"""Wave 3C: Decouple GPM manual assembly v1 full-set visibility from backend v2 locality."""

import csv
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from server.tests.locality_fixture import paf
from server.tools.lgz_core import reference_locality as rl
from server.tools.lgz_core.donor_assignment_policy import (
    LOCUS_POLICY,
    SCOPE_POLICY,
    AnchorProof,
    AssignmentPolicy,
    LocusAssignmentPolicy,
    assess_donor_v2,
    locality_pins,
    prepare_binding,
    snapshot,
)
from server.tools.long_cigar_recovery import adaptive_screening as screening
from server.tools.run_outer_checkpoints import OuterCheckpointManager
from server.tools.workspace_layout import workspace_join

SERVER_DIR = Path(__file__).resolve().parents[1]
TOOLS = SERVER_DIR / "tools"
PREPARE_SH = SERVER_DIR / "prepare.sh"
K = 1000
CHRS = {"chr1": 3_000_000, "chr2": 3_000_000, "chr3": 3_000_000}


def _write_stub(bin_dir: Path, name: str, body: str) -> Path:
    path = bin_dir / name
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_stub_bin(bin_dir: Path) -> Path:
    """Hermetic PATH bin with zero native aligners (pure Python/shell stubs)."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    py = sys.executable
    _write_stub(bin_dir, "python3", f"#!/usr/bin/env bash\nexec {py!r} \"$@\"\n")
    _write_stub(
        bin_dir,
        "samtools",
        f"#!{py}\n"
        "import sys\n"
        "from pathlib import Path\n"
        "if len(sys.argv) < 3 or sys.argv[1] != 'faidx':\n"
        "    raise SystemExit('stub samtools only supports faidx')\n"
        "fa = Path(sys.argv[2])\n"
        "lines = fa.read_bytes().splitlines(keepends=True)\n"
        "out = []\n"
        "offset = 0\n"
        "name = None\n"
        "seq_offset = 0\n"
        "seq_len = 0\n"
        "line_blen = 0\n"
        "line_len = 0\n"
        "for raw in lines:\n"
        "    if raw.startswith(b'>'):\n"
        "        if name is not None:\n"
        "            out.append(f'{name}\\t{seq_len}\\t{seq_offset}\\t{line_blen}\\t{line_len}\\n')\n"
        "        name = raw[1:].strip().split()[0].decode('utf-8')\n"
        "        offset += len(raw)\n"
        "        seq_offset = offset\n"
        "        seq_len = 0\n"
        "        line_blen = 0\n"
        "        line_len = 0\n"
        "    else:\n"
        "        stripped = raw.rstrip(b'\\r\\n')\n"
        "        if line_blen == 0 and stripped:\n"
        "            line_blen = len(stripped)\n"
        "            line_len = len(raw)\n"
        "        seq_len += len(stripped)\n"
        "        offset += len(raw)\n"
        "if name is not None:\n"
        "    out.append(f'{name}\\t{seq_len}\\t{seq_offset}\\t{line_blen}\\t{line_len}\\n')\n"
        "Path(str(fa) + '.fai').write_text(''.join(out), encoding='utf-8')\n",
    )
    _write_stub(bin_dir, "minimap2", "#!/usr/bin/env bash\necho '2.28-stub'\n")
    _write_stub(
        bin_dir,
        "nucmer",
        "#!/usr/bin/env bash\ncat <<'EOF'\n  --batch=BASES\n  -t, --threads=NUM\nEOF\n",
    )
    _write_stub(bin_dir, "delta-filter", "#!/usr/bin/env bash\necho '  -l  minimum alignment length'\n")
    _write_stub(
        bin_dir,
        "show-coords",
        "#!/usr/bin/env bash\nprintf '  -r  sort\\n  -l  length\\n'\n",
    )
    for util in ("zip", "gzip", "pigz"):
        _write_stub(bin_dir, util, "#!/usr/bin/env bash\nexit 0\n")
    return bin_dir


def _stripped_env(bin_dir: Path, **extra: str) -> dict[str, str]:
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": os.environ.get("HOME", str(bin_dir)),
        "TMPDIR": os.environ.get("TMPDIR", str(bin_dir.parent)),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.update(extra)
    return env


def _read_options(path: Path) -> dict[str, str]:
    with path.open(newline="", encoding="utf-8") as handle:
        return {row["key"]: row["value"] for row in csv.DictReader(handle, delimiter="\t")}


def _write_tsv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fasta_names(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    return {line[1:].strip().split()[0] for line in path.read_text(encoding="utf-8").splitlines() if line.startswith(">")}


class Wave3CGpmV1VisibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.stub_bin = _make_stub_bin(self.base / "stub_bin")

    def _run_prepare(self, out_dir: Path, *extra_args: str) -> dict[str, str]:
        ref = self.base / "ref.fa"
        ds = self.base / "ds1.fa"
        if not ref.exists():
            ref.write_text(">chr1\n" + "ACGT" * 50 + "\n", encoding="utf-8")
        if not ds.exists():
            ds.write_text(">ctg1\n" + "ACGT" * 50 + "\n", encoding="utf-8")
        proc = subprocess.run(
            [
                "bash",
                str(PREPARE_SH),
                "--ref",
                "myref",
                str(ref),
                "--ds",
                "ds1",
                str(ds),
                "--threads",
                "1",
                "--archive-format",
                "zip",
                "-o",
                str(out_dir),
                *extra_args,
            ],
            env=_stripped_env(self.stub_bin),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return _read_options(workspace_join(out_dir, "metadata/prepare_options.tsv"))

    def test_prepare_defaults_pin_v1_assignment_with_strict_v2_backend(self) -> None:
        default_ws = self.base / "ws_default"
        opts = self._run_prepare(default_ws)
        self.assertEqual(opts["chr_assignment_policy"], "v1")
        self.assertEqual(opts["donor_policy"], LOCUS_POLICY)
        self.assertEqual(opts["donor_scope_policy"], SCOPE_POLICY)
        self.assertEqual(screening.prepared_assignment_policy(default_ws), "v1")

        # Mixed pins from default prepare_options.tsv are accepted cleanly.
        pins = locality_pins(opts)
        self.assertEqual(
            pins,
            {
                "chr_assignment_policy": "v1",
                "donor_policy": LOCUS_POLICY,
                "donor_scope_policy": SCOPE_POLICY,
            },
        )
        # OuterCheckpointManager recognizes strict v2 donor scope on default v1-assignment workspace.
        mgr = OuterCheckpointManager(default_ws)
        self.assertEqual(mgr._expected_donor_scope(), (True, SCOPE_POLICY))

        # Explicit --chr-assignment-policy v2 still overrides cleanly without weakening backend pins.
        v2_ws = self.base / "ws_explicit_v2"
        opts_v2 = self._run_prepare(v2_ws, "--chr-assignment-policy", "v2")
        self.assertEqual(opts_v2["chr_assignment_policy"], "v2")
        self.assertEqual(opts_v2["donor_policy"], LOCUS_POLICY)
        self.assertEqual(opts_v2["donor_scope_policy"], SCOPE_POLICY)
        self.assertEqual(screening.prepared_assignment_policy(v2_ws), "v2")

        # Explicit --chr-assignment-policy v1 also works cleanly.
        v1_ws = self.base / "ws_explicit_v1"
        opts_v1 = self._run_prepare(v1_ws, "--chr-assignment-policy", "v1")
        self.assertEqual(opts_v1["chr_assignment_policy"], "v1")
        self.assertEqual(opts_v1["donor_policy"], LOCUS_POLICY)
        self.assertEqual(opts_v1["donor_scope_policy"], SCOPE_POLICY)

    def test_mixed_pins_accepted_by_locality_pins_and_prepare_binding(self) -> None:
        mixed = {
            "chr_assignment_policy": "v1",
            "donor_policy": LOCUS_POLICY,
            "donor_scope_policy": SCOPE_POLICY,
        }
        self.assertEqual(locality_pins(mixed), mixed)
        doc = snapshot([], {("ds", "ctg1"): 10_000}, ["chr1"])
        v1_policy = AssignmentPolicy(doc)
        binding = prepare_binding(v1_policy, ["chr1"], mixed)
        self.assertEqual(binding["policy"], LOCUS_POLICY)
        self.assertEqual(binding["locality_kernel"], rl.KERNEL)
        self.assertEqual(binding["axes"], ["chr1"])

    def _make_repeat_workspace(self, root: Path, policy_pin: str) -> tuple[Path, dict[str, int]]:
        (root / "data/reference").mkdir(parents=True)
        (root / "data/datasets").mkdir(parents=True)
        (root / ".lib/tools").mkdir(parents=True)
        shutil.copy2(TOOLS / "self_alignment_batches.py", root / ".lib/tools/self_alignment_batches.py")
        ref_fa = root / "data/reference/ref.fa"
        ref_fa.write_text("".join(f">{c}\n{'C' * n}\n" for c, n in CHRS.items()), encoding="utf-8")

        contigs = {
            # Pericentromeric MAPQ=0 repeat mapping 100% to chr1 (single-chr repeat, abstained in v2).
            "rep_single": (
                120 * K,
                [paf("rep_single", 120 * K, 0, 120 * K, "+", "chr1", 100 * K, 220 * K, mq=0, tl=CHRS["chr1"])],
            ),
            # Multi-hit MAPQ=0 repeat mapping 100% to both chr1 and chr2 (abstained in v2).
            "rep_multi": (
                100 * K,
                [
                    paf("rep_multi", 100 * K, 0, 100 * K, "+", "chr1", 300 * K, 400 * K, mq=0, tl=CHRS["chr1"]),
                    paf("rep_multi", 100 * K, 0, 100 * K, "+", "chr2", 300 * K, 400 * K, mq=0, tl=CHRS["chr2"]),
                ],
            ),
            # MH63-style contig: unique primary on chr1, MAPQ=0 secondary on chr2.
            "mh_sec": (
                200 * K,
                [
                    paf("mh_sec", 200 * K, 0, 200 * K, "+", "chr1", 500 * K, 700 * K, mq=60, tl=CHRS["chr1"]),
                    paf(
                        "mh_sec",
                        200 * K,
                        0,
                        200 * K,
                        "+",
                        "chr2",
                        500 * K,
                        700 * K,
                        mq=0,
                        tp="S",
                        de=0.02,
                        tl=CHRS["chr2"],
                    ),
                ],
            ),
            # Ordinary unique contig on chr1.
            "uniq": (
                180 * K,
                [paf("uniq", 180 * K, 0, 180 * K, "+", "chr1", 900 * K, 1080 * K, mq=60, tl=CHRS["chr1"])],
            ),
        }
        ds_fa = root / "data/datasets/ds.fa"
        ds_fa.write_text("".join(f">{q}\n{'A' * n}\n" for q, (n, _) in contigs.items()), encoding="utf-8")
        run_dir = root / "runs/ds_vs_ref"
        run_dir.mkdir(parents=True)
        (run_dir / "result.paf").write_text(
            "".join(line for _, rows in contigs.values() for line in rows),
            encoding="utf-8",
        )
        (run_dir / "command.sh").write_text(
            f"#!/usr/bin/env bash\ncd {run_dir}\n"
            f"minimap2 -c -x asm10 -t 1 -o result.paf {ref_fa} {ds_fa}\n",
            encoding="utf-8",
        )
        _write_tsv(
            root / "metadata/datasets.tsv",
            ["dataset_name", "assembler", "assembler_version", "fasta_relpath", "fai_relpath", "self_alignment_available"],
            [["ds", "ds", "1", "data/datasets/ds.fa", "", "true"]],
        )
        _write_tsv(
            root / "metadata/reference.tsv",
            ["reference_name", "fasta_relpath"],
            [["ref", "data/reference/ref.fa"]],
        )
        _write_tsv(
            root / "metadata/package.tsv",
            ["chr_assignment_min_coverage_percent", "self_alignment_scope"],
            [["60", "chr_partition"]],
        )
        _write_tsv(
            root / "metadata/prepare_options.tsv",
            ["key", "value"],
            [
                ["threads", "1"],
                ["chr_assignment_policy", policy_pin],
                ["donor_policy", LOCUS_POLICY],
                ["donor_scope_policy", SCOPE_POLICY],
            ],
        )
        return root, {q: n for q, (n, _) in contigs.items()}

    def _run_assign(self, root: Path, *args: str) -> subprocess.CompletedProcess[str]:
        env = _stripped_env(
            self.stub_bin,
            GPM_FAST_WORK_ROOT=str(root),
            GPM_FAST_THREADS="1",
            GPM_FAST_MINIMAP_PRESET="asm10",
            GPM_FAST_SELF_MIN_CHAIN_SCORE="40",
            GPM_FAST_SELF_MINIMIZERS="3",
        )
        return subprocess.run(
            [sys.executable, str(TOOLS / "assign_chr_groups.py"), *args],
            env=env,
            capture_output=True,
            text=True,
        )

    def test_v1_exposes_mapq0_repeats_in_partitions_while_v2_locality_still_gates_donors(self) -> None:
        v1_root, lengths = self._make_repeat_workspace(self.base / "ws_v1", "v1")
        v2_root, _ = self._make_repeat_workspace(self.base / "ws_v2", "v2")

        res_v1 = self._run_assign(v1_root)
        self.assertEqual(res_v1.returncode, 0, res_v1.stdout + res_v1.stderr)
        res_v2 = self._run_assign(v2_root)
        self.assertEqual(res_v2.returncode, 0, res_v2.stdout + res_v2.stderr)

        with (v1_root / "metadata/chr_assignments.tsv").open(newline="", encoding="utf-8") as handle:
            v1_rows = list(csv.DictReader(handle, delimiter="\t"))
        with (v2_root / "metadata/chr_assignments.tsv").open(newline="", encoding="utf-8") as handle:
            v2_rows = list(csv.DictReader(handle, delimiter="\t"))

        v1_pairs = {(r["seq_name"], r["assigned_chr_name"]) for r in v1_rows}
        v2_pairs = {(r["seq_name"], r["assigned_chr_name"]) for r in v2_rows}

        # Under v1: MAPQ=0 repeat fragments ARE present in chr_assignments.tsv and chr partitions
        # (so GPM manual assembly displays them without any frontend changes).
        self.assertIn(("rep_single", "chr1"), v1_pairs)
        self.assertIn(("rep_multi", "chr1"), v1_pairs)
        self.assertIn(("rep_multi", "chr2"), v1_pairs)
        self.assertIn(("mh_sec", "chr2"), v1_pairs)
        self.assertFalse((v1_root / "metadata/chr_assignment_arms.tsv").exists())

        chr1_partition_v1 = _fasta_names(v1_root / "data/partitions/chr/chr1/ds.fa")
        chr1_run_ds_v1 = _fasta_names(v1_root / "runs/chr_chr1/datasets/ds.fa")
        self.assertEqual(chr1_partition_v1, {"rep_single", "rep_multi", "mh_sec", "uniq"})
        self.assertEqual(chr1_run_ds_v1, chr1_partition_v1)

        # Contrast with v2: MAPQ=0 repeats were abstained and omitted from partitions.
        self.assertNotIn(("rep_single", "chr1"), v2_pairs)
        self.assertNotIn(("rep_multi", "chr1"), v2_pairs)
        self.assertEqual(_fasta_names(v2_root / "data/partitions/chr/chr1/ds.fa"), {"mh_sec", "uniq"})

        # Backend v2 locality still computes and caches cleanly on the v1-assigned workspace.
        paf_path = v1_root / "runs/ds_vs_ref/result.paf"
        cmd_path = v1_root / "runs/ds_vs_ref/command.sh"
        bound_inputs = [
            {"path": "runs/ds_vs_ref/result.paf", "sha256": _sha256(paf_path)},
            {"path": "runs/ds_vs_ref/command.sh", "sha256": _sha256(cmd_path)},
        ]
        self.assertFalse(rl.locality_cache_path(v1_root).exists())
        locality = rl.workspace_locality(
            v1_root,
            {("ds", q): n for q, n in lengths.items()},
            sorted(CHRS),
            bound_inputs,
        )
        self.assertTrue(rl.locality_cache_path(v1_root).is_file())
        self.assertEqual(locality.profiles["ds", "rep_single"]["cls"], "short_or_repeat_abstain")
        self.assertEqual(locality.profiles["ds", "rep_multi"]["cls"], "short_or_repeat_abstain")
        self.assertEqual(locality.profiles["ds", "mh_sec"]["cls"], "unique_single_arm")
        self.assertEqual(locality.profiles["ds", "uniq"]["cls"], "unique_single_arm")

        # Build both v1 and v2 donor policies from the SAME v1 chr_assignments.tsv snapshot.
        doc = snapshot(v1_rows, {("ds", q): n for q, n in lengths.items()}, sorted(CHRS))
        legacy_v1_policy = AssignmentPolicy(doc)
        strict_v2_policy = LocusAssignmentPolicy(doc, lambda: locality)

        # Confirm the hazard v2 prevents: under legacy v1 policy, rep_single got a tier-0 free pass.
        legacy_cand = {
            "chr": "chr1",
            "source_dataset": "ds",
            "source_contig": "rep_single",
            "source_start": 1,
            "source_end": 120 * K,
            "outcome": "candidate",
        }
        self.assertIsNone(legacy_v1_policy.check(legacy_cand, "addition"))
        self.assertEqual(
            (legacy_cand["assignment_decision"]["tier"], legacy_cand["assignment_decision"]["reason"]),
            (0, "assigned_to_target"),
        )

        # Under LocusAssignmentPolicy (donor_locus_policy_v2), rep_single is STILL strictly gated
        # for every role (never granted tier-0 assigned_to_target free pass) despite being in v1 chr_assignments.tsv.
        for role in ("addition", "guide", "terminal_addition"):
            cand = {
                "chr": "chr1",
                "source_dataset": "ds",
                "source_contig": "rep_single",
                "source_start": 1,
                "source_end": 120 * K,
                "outcome": "candidate",
            }
            reason = strict_v2_policy.check(cand, role)
            decision = cand["assignment_decision"]
            self.assertEqual(reason, "unlocalized_interval_without_proof", role)
            self.assertEqual(decision["status"], "rejected", role)
            self.assertEqual(decision["tier"], 2, role)
            self.assertEqual(decision["locality"]["cls"], "short_or_repeat_abstain", role)
            self.assertEqual(decision["locality"]["reason"], "repeat_abstained", role)

        # Only independent anchor proof can unlock a repeat_abstained interval under v2.
        rep_local = locality.authorize_donor_interval("ds", "rep_single", 0, 120 * K, "chr1", "addition")
        rep_profile = strict_v2_policy.profiles["ds", "rep_single"]
        two_flanks = AnchorProof("chr1", "two_discriminating_target_flanks_v1", ("flank_l", "flank_r"))
        proven_decision = assess_donor_v2(
            rep_profile, rep_local, target_chr="chr1", role="addition", anchor_proof=two_flanks
        )
        self.assertEqual((proven_decision.status, proven_decision.tier, proven_decision.reason),
                         ("allowed", 2, "unlocalized_interval_with_proof"))

        # Multi-hit MAPQ=0 repeat is also strictly blocked without proof.
        multi_cand = {
            "chr": "chr1",
            "source_dataset": "ds",
            "source_contig": "rep_multi",
            "source_start": 1,
            "source_end": 100 * K,
            "outcome": "candidate",
        }
        self.assertEqual(strict_v2_policy.check(multi_cand, "addition"), "ambiguous_assignment_without_two_flanks")
        self.assertEqual(
            strict_v2_policy.check(dict(multi_cand), "terminal_addition"),
            "ambiguous_assignment_single_terminal_anchor",
        )

        # MH63-style MAPQ=0 secondary on chr2 is visible in v1 partitions but hard-rejected on chr2 by v2.
        mh_cand = {
            "chr": "chr2",
            "source_dataset": "ds",
            "source_contig": "mh_sec",
            "source_start": 1,
            "source_end": 200 * K,
            "outcome": "candidate",
        }
        self.assertEqual(strict_v2_policy.check(mh_cand, "guide"), "donor_in_foreign_arm")
        self.assertEqual(mh_cand["assignment_decision"]["tier"], 5)

        # Ordinary unique contig on chr1 remains tier-0 arm_local_target.
        uniq_cand = {
            "chr": "chr1",
            "source_dataset": "ds",
            "source_contig": "uniq",
            "source_start": 1,
            "source_end": 180 * K,
            "outcome": "candidate",
        }
        self.assertIsNone(strict_v2_policy.check(uniq_cand, "addition"))
        self.assertEqual(
            (uniq_cand["assignment_decision"]["tier"], uniq_cand["assignment_decision"]["reason"]),
            (0, "arm_local_target"),
        )

        # safe_donor_pool_v2 operates cleanly with v1 assigned_targets().
        assigned = strict_v2_policy.assigned_targets()
        pool_chr1 = locality.safe_donor_pool("chr1", assigned=assigned, donor_policy=LOCUS_POLICY)
        pool_chr3 = locality.safe_donor_pool("chr3", assigned=assigned, donor_policy=LOCUS_POLICY)
        self.assertIn(("ds", "uniq"), pool_chr1)
        self.assertIn(("ds", "rep_single"), pool_chr1)
        self.assertNotIn(("ds", "uniq"), pool_chr3)
        self.assertNotIn(("ds", "mh_sec"), pool_chr3)

    def test_add_dataset_stage_preserves_pinned_v1_policy(self) -> None:
        root, _ = self._make_repeat_workspace(self.base / "ws_add_v1", "v1")
        (root / "assign_chr_groups.sh").write_text(
            (SERVER_DIR / "templates/assign_chr_groups.sh").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (root / "data/datasets/new_ds.fa").write_text(">n1\nACGT\n", encoding="utf-8")
        (root / "runs/new_ds_vs_ref").mkdir(parents=True)
        proc = subprocess.run(
            [sys.executable, str(TOOLS / "add_dataset_stage.py"), str(root), "new_ds", "asm10", "1", "false"],
            env=_stripped_env(self.stub_bin, PYTHONPATH=str(TOOLS)),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        line = next(
            l for l in (root / "assign_chr_groups.sh").read_text(encoding="utf-8").splitlines()
            if "assign_chr_groups.py" in l
        )
        self.assertTrue(line.endswith('assign_chr_groups.py" --policy v1'), line)


if __name__ == "__main__":
    unittest.main()
