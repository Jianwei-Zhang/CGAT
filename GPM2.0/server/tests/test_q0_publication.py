from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from server.tests.test_q0_admission import EvidenceFixture, bridge_fixture, dna
from server.tests.test_grt_prepare_inputs import read_tsv, write_tsv
from server.tests.q0_test_support import seed_q0_evidence
from server.tools import lgz_prepare_inputs as producer
from server.tools.lgz_core.common import read_fasta, sha256_file
from server.tools.lgz_core.q0_publication import FREEZE, SELECTION, validate_prepared_q0
from server.tools.lgz_core.q0_sources import Q0EvidenceError

PROJECT = Path(__file__).resolve().parents[2]
TOOL = PROJECT / "server/tools/lgz_prepare_inputs.py"
SCHEMA = json.loads((PROJECT / "server/contracts/grt_precomputed_v2.json").read_text())


def complete_workspace(fixture, directory, *, unassign=()):
    root = fixture.workspace(directory)
    def write(name, rows):
        write_tsv(root / name, SCHEMA["tables"][name]["header"], rows)
    write("metadata/package.tsv", [{"workflow": "gpm_grt_precomputed_v2", "schema_version": "4",
        "package_mode": "fast", "sequence_layout": "partitioned", "preassigned_chr": "true",
        "self_alignment_scope": "chr_partition", "cross_alignment_scope": "chr_partition",
        "chr_assignment_min_coverage_percent": "60", "grt_precompute_enabled": "true", "recipe_locked": "true",
        "final_path_schema_version": "1", "reads_qc_enabled": "false"}])
    write("metadata/datasets.tsv", [{"dataset_name": name, "assembler": "controlled", "assembler_version": "1",
        "fasta_relpath": f"data/datasets/{name}.fa", "fai_relpath": f"data/datasets/{name}.fa.fai",
        "self_alignment_available": "true"} for name in sorted({s.dataset for s in fixture.sources})])
    write("metadata/reference.tsv", [{"reference_name": "ref", "species_name": "controlled", "assembly_label": "ref",
        "fasta_relpath": "data/reference/ref.fa", "fai_relpath": "data/reference/ref.fa.fai"}])
    assignments = []
    for source, hits in sorted(fixture.refs.items()):
        if source in unassign:
            continue
        for chromosome in sorted({h.target_name for h in hits}):
            relevant = [h for h in hits if h.target_name == chromosome]
            support = min(len(fixture.sources[source]), sum(h.query.length for h in relevant))
            assignments.append({"dataset_name": source.dataset, "seq_name": source.contig,
                "seq_length_bp": len(fixture.sources[source]), "assigned_chr_name": chromosome,
                "source_orientation": relevant[0].strand, "orientation_source": "ref_alignment", "support_bp": support,
                "support_percent": str(support * 100 / len(fixture.sources[source])),
                "anchor_start": min(h.target.start for h in relevant) + 1})
    write("metadata/chr_assignments.tsv", assignments)
    write("metadata/source_seq_locator.tsv", [{"dataset_name": source.dataset, "seq_name": source.contig,
        "fasta_relpath": f"data/datasets/{source.dataset}.fa"} for source in sorted(fixture.sources)])
    for fasta in (root / "data").rglob("*.fa"):
        # The fixture helper writes single-line records; retain a valid FAI.
        offset, entries = 0, []
        lines = fasta.read_bytes().splitlines(keepends=True)
        for header, sequence in zip(lines[::2], lines[1::2]):
            name = header[1:].strip().decode()
            entries.append(f"{name}\t{len(sequence.strip())}\t{offset + len(header)}\t{len(sequence.strip())}\t{len(sequence)}\n")
            offset += len(header) + len(sequence)
        Path(str(fasta) + ".fai").write_text("".join(entries))
    seed_q0_evidence(root)
    return root


def run_prepare(root, *, threads=1):
    return subprocess.run([sys.executable, str(TOOL), "--server-dir", str(root), "--threads", str(threads)],
                          capture_output=True, text=True)


class PublishedIntegrityTests(unittest.TestCase):
    def workspace(self, directory, kind):
        from server.tests.test_q0_certified_backbone import build_fixture
        from server.tests.test_q0_frozen_contract import FIXTURE, materialize
        from server.tests.test_numbered_workspace_pipeline import numbered_copy
        if kind == "legacy":
            materialize(json.loads(FIXTURE.read_bytes()), directory)
            return producer.WorkspaceLayout.detect(directory)
        if kind == "certified":
            root, _, _ = build_fixture(directory)
            return producer.WorkspaceLayout.detect(root)
        fixture, _ = bridge_fixture()
        layout = numbered_copy(complete_workspace(fixture, directory), directory / "numbered")
        result = run_prepare(layout.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        cp = layout.path("grt/checkpoints/donor_freeze.json")
        checkpoint = json.loads(cp.read_bytes())
        previous = checkpoint["fingerprint_payload"]
        previous["q0_publication_identity"] = "historical-producer"
        previous.pop("assignment_policy")
        previous.pop("repair_matrix_manifest_sha256")
        checkpoint["input_fingerprint"] = producer.sha256_bytes(producer.canonical_json(previous).encode())
        cp.write_text(json.dumps(checkpoint))
        status = layout.path("metadata/grt_stage_status.tsv")
        rows = read_tsv(status)
        rows[0]["checkpoint_sha256"] = sha256_file(cp)
        write_tsv(status, list(rows[0]), rows)
        return layout

    def snapshot(self, root):
        return {p.relative_to(root): (p.stat().st_mtime_ns, sha256_file(p))
                for p in root.rglob("*") if p.is_file()}

    def assert_refused(self, layout, **options):
        before = self.snapshot(layout.root)
        result = run_prepare(layout.root, **options)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.snapshot(layout.root), before)

    def test_integrity_missing_freeze_is_not_a_cold_start(self):
        for kind in ("historical", "certified"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                layout = self.workspace(Path(tmp), kind)
                downstream = layout.path("grt/q/q2.fa")
                downstream.parent.mkdir(exist_ok=True, parents=True)
                downstream.write_text(">chr1\nACGT\n")
                layout.path(FREEZE).unlink()
                self.assert_refused(layout)

    def test_integrity_preservation_requires_bound_donor_checkpoint(self):
        for kind in ("legacy", "certified"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                layout = self.workspace(Path(tmp), kind)
                before = self.snapshot(layout.root)
                result = run_prepare(layout.root)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.snapshot(layout.root), before)
                manifest = layout.path(FREEZE)
                original = manifest.read_bytes()
                manifest.write_bytes(original + b"\n")
                self.assert_refused(layout)
                manifest.write_bytes(original)
                cp = layout.path("grt/checkpoints/donor_freeze.json")
                cp.write_bytes(cp.read_bytes() + b"\n")
                self.assert_refused(layout)
                cp.unlink()
                self.assert_refused(layout)

    def test_integrity_damaged_historical_output_on_both_hit_and_miss(self):
        with tempfile.TemporaryDirectory() as tmp:
            layout = self.workspace(Path(tmp), "historical")
            manifest = layout.path(FREEZE)
            original = manifest.read_bytes()
            manifest.write_bytes(original + b"\n")
            for threads in (1, 2):
                with self.subTest(threads=threads):
                    self.assert_refused(layout, threads=threads)
            manifest.write_bytes(original)
            result = run_prepare(layout.root, threads=2)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Prepared LGZ q0/D0/Dtel", result.stdout)

    def test_integrity_certificate_identity_distinguishes_json_boolean(self):
        with tempfile.TemporaryDirectory() as tmp:
            layout = self.workspace(Path(tmp), "certified")
            path = Path(tmp) / "reviewed.json"
            cert = json.loads(path.read_bytes())
            path.write_text(json.dumps(cert, sort_keys=True, indent=2))
            cmd = [sys.executable, str(TOOL), "--server-dir", str(layout.root), "--q0-breakpoints", str(path)]
            before = self.snapshot(layout.root)
            positive = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(positive.returncode, 0, positive.stderr)
            self.assertEqual(self.snapshot(layout.root), before)
            self.assertIs(cert["junctions"][0]["assay"]["powered"], True)
            cert["junctions"][0]["assay"]["powered"] = 1
            path.write_text(json.dumps(cert))
            self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
            self.assertEqual(self.snapshot(layout.root), before)


class Q0PublicationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)

    def test_one_prepare_reuses_verified_file_digests_for_recipe_and_final_guard(self):
        from collections import Counter, OrderedDict
        # The CLI loads flat modules; package tests may load qualified modules.
        # Patch the module the producer actually uses, and independently verify
        # that the evidence validator is wired to that very same cache.
        checksums = sys.modules[producer.sha256_file.__module__]

        fixture, truth = bridge_fixture()
        root = complete_workspace(fixture, self.directory)
        args = argparse.Namespace(server_dir=root, reads=[], reads_qc="standard", meryl="meryl", merqury="merqury.sh",
                                  craq="craq", threads=1, memory_gb=80, kmer_size=21)
        inputs = [root / "data/reference/ref.fa", root / "data/datasets/a.fa", root / "runs/a_vs_ref/result.paf"]
        with (mock.patch.object(checksums, "_SHA256_CACHE", OrderedDict()),
              mock.patch.object(checksums, "_sha256_read", wraps=checksums._sha256_read) as content_reads,
              contextlib.redirect_stdout(io.StringIO())):
            producer.prepare(args)
        reads = Counter(call.args[0][0] for call in content_reads.call_args_list)
        for path in inputs:
            self.assertEqual(reads[str(path.resolve())], 1, path)
        self.assertEqual(dict(read_fasta(root / "grt/q/q0.fa")), {"chr1": truth[2600:]})

    def test_main_entry_publishes_single_dataset_path_not_first_ds(self):
        fixture, truth = bridge_fixture()
        root = complete_workspace(fixture, self.directory)
        sentinel = root / "grt/evidence/q0_prepare/unused-batch-cache/leaf"
        sentinel.parent.mkdir(parents=True); sentinel.write_text("producer only")
        evidence_manifest = root / "metadata/grt_q0_evidence.json"
        def signature(path):
            st = path.stat(); return (st.st_ino, st.st_ctime_ns, st.st_nlink)
        before = [signature(p) for p in (sentinel, evidence_manifest)]
        completed = run_prepare(root, threads=4)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(before, [signature(p) for p in (sentinel, evidence_manifest)])
        checkpoint = json.loads((root / "grt/checkpoints/donor_freeze.json").read_text())
        self.assertFalse(any("q0_prepare" in rel or rel == "metadata/grt_q0_evidence.json"
                             for rel in [*checkpoint["output_hashes"], *checkpoint["required_directories"]]))
        self.assertIn("selecting chromosome backbones from existing reference PAFs", completed.stdout)
        self.assertEqual(dict(read_fasta(root / "grt/q/q0.fa")), {"chr1": truth[2600:]})
        selected = read_tsv(root / "metadata/grt_q_segments.tsv")
        self.assertEqual([r["dataset_name"] for r in selected], ["b"])
        evidence = read_tsv(root / "metadata/grt_evidence_registry.tsv")
        self.assertTrue(all(r["stage"] == "q0_construction" and r["raw_artifact_relpath"] == SELECTION for r in evidence))
        self.assertTrue(all(r["evidence_type"] == "q0_path_selection" for r in evidence))
        validate_prepared_q0(root)

    def test_partial_sources_remain_full_donor_context_with_separate_available_ranges(self):
        fixture, _ = bridge_fixture()
        root = complete_workspace(fixture, self.directory)
        completed = run_prepare(root)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        frozen = validate_prepared_q0(root)
        available = {r["source"]["contig"]: r["available"] for r in frozen["sources"]}
        self.assertEqual(available["a"], [{"start": 0, "end": 2200}])
        self.assertEqual(available["c"], [{"start": 0, "end": 1200}])
        self.assertEqual(available["b"], [])
        sets = read_tsv(root / "metadata/grt_donor_sets.tsv")
        ordinary = next(row for row in sets if row["donor_kind"] == "ordinary")
        self.assertEqual(ordinary["member_count"], "3")
        members = [r for r in read_tsv(root / "metadata/grt_donor_members.tsv") if r["donor_set_id"] == ordinary["donor_set_id"]]
        records = dict(read_fasta(root / ordinary["fasta_relpath"]))
        for member in members:
            source = next(s for s in fixture.sources if s.dataset == member["dataset_name"])
            self.assertEqual(records[member["fasta_record_name"]], fixture.sources[source])
        roles = {r["contig_name"]: r for r in read_tsv(root / "metadata/grt_contig_roles.tsv")}
        self.assertEqual(roles["a"]["donor_eligible"], "true")

    def test_uncertified_freeze_survives_new_builder_identity(self):
        fixture, _ = bridge_fixture()
        root = complete_workspace(fixture, self.directory)
        self.assertEqual(run_prepare(root).returncode, 0)
        before = {
            name: (root / name).read_bytes()
            for name in (FREEZE, SELECTION, "grt/checkpoints/donor_freeze.json")
        }
        args = argparse.Namespace(server_dir=root, reads=[], reads_qc="standard", threads=1, memory_gb=80, kmer_size=21)
        with (
            mock.patch.object(producer, "publication_identity", return_value="new-science"),
            mock.patch.object(
                producer, "build_backbone", side_effect=AssertionError("must not replay on published root")
            ),
        ):
            producer.prepare(args)
        self.assertEqual(before, {name: (root / name).read_bytes() for name in before})

    def test_pre_assignment_v3_cache_does_not_acquire_new_authority(self):
        fixture, _ = bridge_fixture()
        root = complete_workspace(fixture, self.directory)
        self.assertEqual(run_prepare(root).returncode, 0)
        path = root / "grt/checkpoints/donor_freeze.json"
        checkpoint = json.loads(path.read_bytes())
        # Represent the narrower inventory of a pre-1B v3 producer.
        payload = checkpoint["fingerprint_payload"]
        payload.pop("assignment_policy")
        payload.pop("repair_matrix_manifest_sha256")
        payload["q0_publication_identity"] = "previous-builder"
        checkpoint["input_fingerprint"] = producer.sha256_bytes(producer.canonical_json(payload).encode())
        path.write_text(json.dumps(checkpoint))
        status = root / "metadata/grt_stage_status.tsv"
        rows = read_tsv(status)
        rows[0]["checkpoint_sha256"] = sha256_file(path)
        write_tsv(status, list(rows[0]), rows)
        (root / "runs/a_vs_ref/command.sh").write_text("# not bound by the historical producer\n")
        tracked = [root / FREEZE, root / SELECTION, path]
        before = [(p.stat().st_mtime_ns, sha256_file(p)) for p in tracked]
        result = run_prepare(root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("LGZ prepare inputs are current:", result.stdout)
        self.assertEqual(before, [(p.stat().st_mtime_ns, sha256_file(p)) for p in tracked])
        # An unbound replacement checkpoint is not a cache miss to rebuild.
        path.write_bytes(path.read_bytes() + b"\n")
        result = run_prepare(root)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid published donor freeze checkpoint", result.stderr)

    def test_reordering_dataset_metadata_preserves_q0_source_choices(self):
        fixture, truth = bridge_fixture()
        root = complete_workspace(fixture, self.directory)
        self.assertEqual(run_prepare(root).returncode, 0)
        before = (root / "metadata/grt_q_segments.tsv").read_bytes()
        stale = root / "grt/stages/obsolete/result.txt"
        stale.parent.mkdir(parents=True)
        stale.write_text("obsolete generated result\n")
        stale_metadata = root / "metadata/grt_events.jsonl"
        stale_metadata.write_text("{}\n")
        rows = read_tsv(root / "metadata/datasets.tsv")
        write_tsv(root / "metadata/datasets.tsv", SCHEMA["tables"]["metadata/datasets.tsv"]["header"], list(reversed(rows)))
        # Only reorder the catalog; do not publish a different Step 19 receipt.
        completed = run_prepare(root)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(dict(read_fasta(root / "grt/q/q0.fa")), {"chr1": truth[2600:]})
        self.assertEqual((root / "metadata/grt_q_segments.tsv").read_bytes(), before)
        self.assertEqual(read_tsv(root / "metadata/grt_recipe.tsv")[0]["primary_dataset"], "a")
        self.assertTrue(stale.exists())
        self.assertTrue(stale_metadata.exists())

    def test_original_n_gap_provenance_and_occupancy_are_frozen(self):
        fixture = EvidenceFixture()
        sequence = dna(1200) + "N" * 137 + dna(1500, 71)
        source = fixture.source("assembly", sequence)
        fixture.ref(source, (0, 1200), (0, 1200))
        fixture.ref(source, (1337, 2837), (1337, 2837))
        root = complete_workspace(fixture, self.directory)
        completed = run_prepare(root)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(dict(read_fasta(root / "grt/q/q0.fa")), {"chr1": sequence})
        frozen = validate_prepared_q0(root)
        self.assertEqual(frozen["sources"][0]["occupied"], [{"start": 0, "end": len(sequence)}])
        self.assertEqual(frozen["sources"][0]["available"], [])
        decisions = json.loads((root / SELECTION).read_text())["construction"]
        path = decisions["searches"]["chr1"]["path"]
        self.assertEqual([j['kind'] for j in path['joins']], ['input_assembly_gap'])
        self.assertEqual(path['joins'][0]['gap_interval'], {'start':1200, 'end':1337})
        self.assertEqual([p['interval'] for p in path['slices']], [{'start':0,'end':1200},{'start':1337,'end':2837}])

    def test_expanded_source_is_not_forged_into_an_original_assignment(self):
        fixture = EvidenceFixture({"chr1": 5000, "chr2": 5000})
        a, b = fixture.source("a", dna(1200)), fixture.source("b", dna(1400, 27))
        fixture.ref(a, (0, 1200), (0, 1200)); fixture.ref(b, (0, 1400), (0, 1400), chromosome="chr2")
        root = complete_workspace(fixture, self.directory, unassign={b})
        original = (root / "metadata/chr_assignments.tsv").read_bytes()
        completed = run_prepare(root)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        selected = next(r for r in read_tsv(root / "metadata/grt_q_segments.tsv") if r["dataset_name"] == "b")
        self.assertEqual(selected["source_card_key"], "b:b:chr2:grt_promoted")
        self.assertEqual((root / "metadata/chr_assignments.tsv").read_bytes(), original)
        validate_prepared_q0(root)

    def test_reverse_slice_and_no_reads_metadata_are_truthful(self):
        from server.tools.lgz_core.common import reverse_complement
        fixture = EvidenceFixture()
        truth = dna(1700)
        fixture.ref(fixture.source('c', reverse_complement(truth)), (0,1700), (0,1700), strand='-')
        root = complete_workspace(fixture, self.directory)
        completed = run_prepare(root)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(dict(read_fasta(root / "grt/q/q0.fa")), {"chr1": truth})
        source = next(r for r in read_tsv(root / "metadata/grt_q_segments.tsv") if r["contig_name"] == "c")
        self.assertEqual((source["orientation"], source["source_start"], source["source_end"]), ("-", "1", "1700"))
        self.assertTrue(all(row["qv"] == "" and row["reads_qc_pass"] == "not_run" for row in read_tsv(root / "metadata/grt_contig_quality.tsv")))

    def test_complete_cache_reuses_freeze_but_changed_availability_is_detected(self):
        fixture, _ = bridge_fixture()
        root = complete_workspace(fixture, self.directory)
        self.assertEqual(run_prepare(root, threads=10).returncode, 0)
        stamp = (root / FREEZE).stat().st_mtime_ns
        # Bind the manifest, not all its members a second time. Changing the
        # execution budget must not invalidate this completed donor freeze.
        checkpoint = json.loads((root / "grt/checkpoints/donor_freeze.json").read_text())
        inputs = {r["path"] for r in checkpoint["fingerprint_payload"]["inputs"]}
        self.assertNotIn('metadata/grt_q0_evidence.json', inputs)
        self.assertIn('runs/b_vs_ref/result.paf', inputs)
        with mock.patch.dict(os.environ, {"GPM_RUN_THREADS": "64"}):
            completed = run_prepare(root, threads=10)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("are current", completed.stdout)
        self.assertEqual((root / FREEZE).stat().st_mtime_ns, stamp)
        payload = json.loads((root / FREEZE).read_text())
        selected = next(s for s in payload['sources'] if s['occupied'])
        selected['available'] = [{'start':0,'end':selected['length']}]
        (root / FREEZE).write_text(json.dumps(payload))
        with self.assertRaisesRegex(Q0EvidenceError, "availability differs"):
            validate_prepared_q0(root)

    def test_corrupt_required_alignment_preserves_previous_q0_and_freeze(self):
        fixture, _ = bridge_fixture()
        root = complete_workspace(fixture, self.directory)
        self.assertEqual(run_prepare(root).returncode, 0)
        before = {name: (root / name).read_bytes() for name in (FREEZE, SELECTION, "grt/q/q0.fa")}
        (root / "runs/a_vs_ref/result.paf").write_text("corrupt\n")
        completed = run_prepare(root)
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual({name: (root / name).read_bytes() for name in before}, before)

    def test_failed_prepublication_reconstruction_does_not_install_new_outputs(self):
        fixture, _ = bridge_fixture()
        root = complete_workspace(fixture, self.directory)
        self.assertEqual(run_prepare(root).returncode, 0)
        before = {name: (root / name).read_bytes() for name in (FREEZE, SELECTION, "grt/q/q0.fa")}
        cold = self.directory / "fresh"
        cold.mkdir()
        staging = complete_workspace(fixture, cold)
        args = argparse.Namespace(server_dir=staging, reads=[], reads_qc="standard", meryl="meryl", merqury="merqury.sh",
                                  craq="craq", threads=2, memory_gb=80, kmer_size=21)
        real = producer.stage_selection
        def corrupt(*args, **kwargs):
            result = real(*args, **kwargs)
            with (args[1] / "grt/q/q0.fa").open("a") as handle:
                handle.write("A\n")
            return result
        with mock.patch.object(producer, "stage_selection", side_effect=corrupt), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(SystemExit, "cannot be reconstructed"):
                producer.prepare(args)
        self.assertFalse((staging / FREEZE).exists())
        self.assertEqual({name: (root / name).read_bytes() for name in before}, before)

    def test_direct_repair_context_preserves_q0_selection_evidence(self):
        fixture, truth = bridge_fixture()
        root = complete_workspace(fixture, self.directory)
        completed = run_prepare(root)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        frozen_before = (root / FREEZE).read_bytes()
        evidence_before = read_tsv(root / "metadata/grt_evidence_registry.tsv")
        from server.tools.lgz_core.repair_runtime import execution_context
        import argparse
        args = argparse.Namespace(server_dir=root, nucmer="nucmer", delta_filter="delta-filter",
                                  show_coords="show-coords", minimap2="minimap2")
        # Only external executable identity is controlled here; q0 loading and
        # frozen-source authorization use the production path.
        with mock.patch("server.tools.lgz_core.repair_runtime.executable_identity",
                        side_effect=lambda name: {"resolved": name, "version": "fixture", "sha256": "0" * 64}):
            context = execution_context(args)
        self.assertEqual(context["q0_records"], {"chr1": truth[2600:]})
        self.assertEqual(context["initial_consumed"], [])
        self.assertFalse((root / "grt/q/q1.fa").exists())
        after = [r for r in read_tsv(root / "metadata/grt_evidence_registry.tsv") if r["stage"] == "q0_construction"]
        self.assertEqual(after, evidence_before)
        self.assertEqual((root / FREEZE).read_bytes(), frozen_before)
        validate_prepared_q0(root)

    def test_old_package_version_is_not_a_strategy_fallback(self):
        fixture, _ = bridge_fixture()
        root = complete_workspace(fixture, self.directory)
        rows = read_tsv(root / "metadata/package.tsv"); rows[0]["schema_version"] = "2"
        write_tsv(root / "metadata/package.tsv", SCHEMA["tables"]["metadata/package.tsv"]["header"], rows)
        completed = run_prepare(root)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("unsupported package", completed.stderr)
        self.assertFalse((root / "grt/q/q0.fa").exists())


if __name__ == "__main__":
    unittest.main()
