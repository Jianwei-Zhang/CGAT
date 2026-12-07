"""Regression coverage for Step1 events after gap-preserving and gapless edits."""

import hashlib
import unittest

from server.tools.grt_core.repair_common import (
    DOMINATED_COMPONENT_POLICY,
    PRIMARY_OVERLAP_POLICY,
)
from server.tools.grt_core.repair_structural import apply_corrections
from server.tools.grt_core.stage_io import q_rows_for_paths
from server.tools.grt_core.step1_engine import build_step1_structural_events
from server.tools.grt_core.step2_engine import reconcile_step1_events_with_step2, replay_step2


class Step1StructuralEventsTests(unittest.TestCase):
    @staticmethod
    def fixture(policy=PRIMARY_OVERLAP_POLICY, *, coalesced=False):
        sources = {("primary", "left"): "A" * 40,
                   ("primary", "middle"): "C" * 20,
                   ("primary", "right"): "T" * 30}
        paths = []
        for index, (contig, length) in enumerate((("left", 40), ("middle", 20), ("right", 30))):
            if index:
                paths.append({"segment_kind": "gap", "length": 100,
                              "evidence_ids": []})
            paths.append({
                "segment_kind": "source", "length": length,
                "dataset_name": "primary", "contig_name": contig,
                "source_start": 1, "source_end": length, "orientation": "+",
                "source_card_key": f"primary:{contig}:Chr01:normal",
                "evidence_ids": [f"assignment-{contig}"],
            })
        gaps = [{"chr": "Chr01", "object_id": "gap-1", "start0": 40, "end0": 140},
                {"chr": "Chr01", "object_id": "gap-2", "start0": 160, "end0": 260}]
        candidate = {
            "candidate_id": "correction-1", "chr": "Chr01", "object_id": "gap-1",
            "covered_object_ids": ["gap-1", "gap-2"] if coalesced else ["gap-1"],
            "outcome": "accepted", "action": "delete" if policy else "replace",
            "classification_reason": "structural_repair", "input_start": 41,
            "input_end": 260 if coalesced else 150,
            "fill_length": 0 if policy else 100,
            "evidence_ids": ["evidence-1"], "junction_policy": policy,
            "trim_left": 0, "trim_right": 10, "direct_overlap_bp": 10,
            "primary_left_dataset": "primary", "primary_left_contig": "left",
            "primary_left_orientation": "+", "primary_right_dataset": "primary",
            "primary_right_contig": "middle", "primary_right_orientation": "+",
            "dominated_side": "left",
        }
        records = {"Chr01": "A" * 40 + "N" * 100 + "C" * 20 + "N" * 100 + "T" * 30}
        return sources, {"Chr01": paths}, records, gaps, candidate

    def build_events(self, fixture):
        sources, paths, records, gaps, candidate = fixture
        output_paths, output_records, prototypes, origins = apply_corrections(
            ["Chr01"], paths, records, gaps, [candidate], sources,
        )
        q0_hash = hashlib.sha256(records["Chr01"].encode("ascii")).hexdigest()
        q1_hash = hashlib.sha256(output_records["Chr01"].encode("ascii")).hexdigest()
        events, attempts = build_step1_structural_events(
            "run-test", q0_hash, q1_hash, gaps, [candidate], prototypes, origins,
        )
        for event in events:
            after = event["q_after"]
            self.assertEqual(after["version"], "q1")
            self.assertEqual(after["sha256"], q1_hash)
            self.assertGreaterEqual(after["start"], 1)
            self.assertLessEqual(after["start"], after["end"])
            self.assertLessEqual(after["end"], len(output_records["Chr01"]))
        edits = [event for event in events if event["status"] == "accepted"]
        self.assertEqual(replay_step2(records, edits, [], sources), output_records)
        return events, attempts, output_paths, output_records

    def test_gapless_junction_uses_prototype_and_preserves_following_gap(self):
        for policy in (PRIMARY_OVERLAP_POLICY, DOMINATED_COMPONENT_POLICY):
            with self.subTest(policy=policy):
                events, attempts, _, records = self.build_events(self.fixture(policy))
                accepted, unresolved = events
                self.assertEqual(accepted["status"], "accepted")
                self.assertEqual((accepted["q_after"]["start"], accepted["q_after"]["end"]), (41, 41))
                self.assertEqual(accepted["edit"]["replacement_kind"], "none")
                self.assertEqual(accepted["edit"]["replacement_length"], 0)
                self.assertEqual(accepted["edit"]["replacement_sequence_sha256"], hashlib.sha256(b"").hexdigest())
                self.assertEqual(accepted["junction"]["policy"], policy)
                self.assertFalse(accepted["junction"]["support_sequence_inserted"])
                self.assertEqual(unresolved["status"], "unresolved")
                self.assertEqual((unresolved["q_after"]["start"], unresolved["q_after"]["end"]), (51, 150))
                self.assertEqual([row["status"] for row in attempts], ["accepted", "unresolved"])
                self.assertEqual(records["Chr01"], "A" * 40 + "C" * 10 + "N" * 100 + "T" * 30)

    def test_gapless_coalesced_objects_share_junction_and_supersession(self):
        for policy in (PRIMARY_OVERLAP_POLICY, DOMINATED_COMPONENT_POLICY):
            with self.subTest(policy=policy):
                events, attempts, paths, records = self.build_events(self.fixture(policy, coalesced=True))
                primary, absorbed = events
                self.assertEqual([event["status"] for event in events], ["accepted", "superseded"])
                self.assertEqual(absorbed["superseded_by_event_id"], primary["event_id"])
                self.assertEqual(primary["superseded_event_ids"], [absorbed["event_id"]])
                self.assertEqual(absorbed["q_after"], primary["q_after"])
                self.assertEqual([row["status"] for row in attempts], ["accepted", "superseded"])
                self.assertEqual(records["Chr01"], "A" * 40 + "T" * 30)
                self.assertFalse(any(segment["segment_kind"] == "gap" for segment in paths["Chr01"]))
                q1_rows = q_rows_for_paths("q1", ["Chr01"], paths)
                q2_rows = q_rows_for_paths("q2", ["Chr01"], paths)
                reconcile_step1_events_with_step2(
                    {"events": events, "q_rows": q1_rows, "usage_rows": [], "evidence_rows": []},
                    {"events": [], "q_rows": q2_rows},
                )
                self.assertEqual(primary["status"], "accepted")

    def test_terminal_component_deletions_anchor_to_a_retained_base(self):
        for side, start, end, expected, junction in (
            ("left", 1, 140, "C" * 20 + "N" * 100 + "T" * 30, 1),
            ("right", 161, 290, "A" * 40 + "N" * 100 + "C" * 20, 160),
        ):
            with self.subTest(side=side):
                sources, paths, records, gaps, candidate = self.fixture(DOMINATED_COMPONENT_POLICY)
                candidate.update({
                    "dominated_side": side, "input_start": start, "input_end": end,
                    "object_id": f"gap-{1 if side == 'left' else 2}",
                    "covered_object_ids": [f"gap-{1 if side == 'left' else 2}"],
                })
                events, _, _, output = self.build_events((sources, paths, records, gaps, candidate))
                event = next(row for row in events if row["status"] == "accepted")
                self.assertEqual(output["Chr01"], expected)
                self.assertEqual((event["q_after"]["start"], event["q_after"]["end"]), (junction, junction))
                self.assertEqual(event["junction"]["dominated_side"], side)

    def test_normalized_gap_edit_and_coalesced_origins_are_unchanged(self):
        events, _, _, records = self.build_events(self.fixture(None, coalesced=True))
        primary, absorbed = events
        self.assertEqual(primary["edit"]["replacement_kind"], "gap")
        self.assertEqual(primary["edit"]["replacement_length"], 100)
        self.assertEqual(primary["edit"]["replacement_sequence_sha256"], hashlib.sha256(b"N" * 100).hexdigest())
        self.assertEqual((primary["q_after"]["start"], primary["q_after"]["end"]), (41, 140))
        self.assertEqual(primary["q_after"], absorbed["q_after"])
        self.assertNotIn("junction", primary)
        self.assertEqual(records["Chr01"], "A" * 40 + "N" * 100 + "T" * 30)

    def test_unaccepted_gaps_keep_original_coordinates_and_status(self):
        for outcome, status in (("rejected", "unresolved"), ("conflicted", "conflicted")):
            with self.subTest(outcome=outcome):
                fixture = self.fixture()
                fixture[-1]["outcome"] = outcome
                events, _, _, records = self.build_events(fixture)
                self.assertEqual(events[0]["status"], status)
                self.assertEqual((events[0]["q_after"]["start"], events[0]["q_after"]["end"]), (41, 140))
                self.assertEqual(records, fixture[2])

    def test_missing_unresolved_origin_fails_explicitly(self):
        gap = {"chr": "Chr01", "object_id": "missing-gap", "start0": 40, "end0": 140}
        with self.assertRaisesRegex(SystemExit, "Step1.*output.*missing-gap"):
            build_step1_structural_events("run-test", "q0", "q1", [gap], [], [], {})

    def test_missing_accepted_prototype_fails_explicitly(self):
        _, _, _, gaps, candidate = self.fixture()
        with self.assertRaisesRegex(SystemExit, "Step1.*prototype.*correction-1"):
            build_step1_structural_events("run-test", "q0", "q1", gaps[:1], [candidate], [], {})

    def test_missing_normalized_gap_origin_is_not_replaced_by_prototype(self):
        sources, paths, records, gaps, candidate = self.fixture(None)
        _, _, prototypes, _ = apply_corrections(
            ["Chr01"], paths, records, gaps, [candidate], sources,
        )
        with self.assertRaisesRegex(SystemExit, "Step1.*output.*gap-1"):
            build_step1_structural_events("run-test", "q0", "q1", gaps[:1], [candidate], prototypes, {})

    def test_gapless_deletion_cannot_remove_entire_chromosome(self):
        sources, paths, records, gaps, candidate = self.fixture()
        candidate.update({"input_start": 1, "input_end": 290,
                          "covered_object_ids": ["gap-1", "gap-2"]})
        with self.assertRaisesRegex(SystemExit, "remove the entire chromosome.*correction-1"):
            apply_corrections(["Chr01"], paths, records, gaps, [candidate], sources)

    def test_gapless_prototype_must_have_zero_replacement_length(self):
        sources, paths, records, gaps, candidate = self.fixture()
        _, _, prototypes, origins = apply_corrections(
            ["Chr01"], paths, records, gaps, [candidate], sources,
        )
        prototypes[0]["replacement_length"] = 100
        with self.assertRaisesRegex(SystemExit, "Step1.*gapless.*correction-1"):
            build_step1_structural_events("run-test", "q0", "q1", gaps, [candidate], prototypes, origins)


if __name__ == "__main__":
    unittest.main()


def generated_dovetail_package(parent, *, pair_evidence=True):
    """A tiny producer-to-import fixture; aligners return injected rows only."""
    import json, os, subprocess, sys
    from pathlib import Path
    from server.tests.test_q0_admission import EvidenceFixture, dna
    from server.tests.test_q0_publication import complete_workspace, run_prepare, TOOL
    from server.tests.test_grt_repair_stages import GrtRepairStagesTests
    from server.tools.lgz_core.common import reverse_complement
    from server.tools.lgz_core.contract.validator import validate_contract

    parent = Path(parent)
    f = EvidenceFixture({"chr1": 16000})
    seq = dna(16000, 7781)
    f.reference_sequences = {"chr1": seq}
    a = f.source("left", seq[:10000], "assembly")
    right = seq[6000:]
    right = right[:2000] + ("C" if right[2000] == "A" else "A") + right[2001:]
    b = f.source("right", reverse_complement(right), "assembly")
    f.ref(a, (0, 10000), (0, 10000))
    f.ref(b, (0, 10000), (6000, 16000), strand="-")
    root = complete_workspace(f, parent)
    (root / "metadata/reference_chr_locator.tsv").write_text(
        "reference_chr_name\tfasta_relpath\nchr1\tdata/reference/ref.fa\n"
    )
    (root / "metadata/source_seq_n_regions.tsv").write_text(
        "dataset_name\tseq_name\tstart_bp\tend_bp\tlength_bp\n"
    )
    (root / "metadata/track_member_orders.tsv").write_text(
        "target_track\ttarget_chr\tmember_dataset\tmember_ctg\tmember_order\nassembly\tchr1\tassembly\tleft\t1\nassembly\tchr1\tassembly\tright\t2\n"
    )
    prepared = run_prepare(root)
    assert prepared.returncode == 0, prepared.stderr
    helper = GrtRepairStagesTests()
    tools = helper.make_tools(parent)
    tools["show_coords"].write_text('#!/bin/sh\n[ "$1" = --version ] && echo controlled\nexit 0\n')
    tools["minimap2"].write_text("""#!/usr/bin/env python3
import sys
from pathlib import Path
if '--version' in sys.argv: print('minimap2 fixture');sys.exit(0)
if '-d' in sys.argv: Path(sys.argv[sys.argv.index('-d')+1]).write_text('index')
out=Path(sys.argv[sys.argv.index('-o')+1]);out.write_text('left\\t10000\\t6000\\t10000\\t-\\tright\\t10000\\t6000\\t10000\\t3999\\t4000\\t0\\tcg:Z:4000M\\n' if '--secondary=yes' in sys.argv else '')
""")
    if not pair_evidence:
        mapper = tools["minimap2"]
        mapper.write_text(
            mapper.read_text().replace("if '--secondary=yes' in sys.argv else ''", "if False else ''")
        )
    env = dict(
        os.environ, FAKE_GRT_MINIMAP_LOG=str(parent / "map.log"), FAKE_GRT_MUMMER_LOG=str(parent / "mum.log")
    )
    for script in ("lgz_step1.py", "lgz_step2.py", "lgz_step3.py", "lgz_evidence_package.py"):
        cmd = [sys.executable, str(TOOL.with_name(script)), "--server-dir", str(root), "--threads", "1"]
        for k, v in tools.items():
            if script != "lgz_evidence_package.py" or k == "minimap2":
                cmd.extend(["--" + k.replace("_", "-"), str(v)])
        run = subprocess.run(cmd, capture_output=True, text=True, env=env)
        assert run.returncode == 0, (script, run.stdout, run.stderr)
    events = [json.loads(line) for line in (root / "metadata/grt_events.jsonl").read_text().splitlines()]
    accepted = [e for e in events if e["reason"] == "step2_guideless_dovetail_v1"]
    if not pair_evidence:
        assert not accepted and (root / "grt/q/q1.fa").read_bytes() == (root / "grt/q/q2.fa").read_bytes()
        assert json.loads((root / "grt/evidence/step2/suppressed_overlap_intervals.json").read_bytes()) == []
        validate_contract(root, publication=True)
        return root
    assert len(accepted) == 1 and accepted[0]["source"] is None, events
    assert accepted[0]["suppressed"]["start"] == 6000 and accepted[0]["suppressed"]["end"] == 10000
    assert "".join((root / "grt/q/q2.fa").read_text().splitlines()[1:]) == seq
    validate_contract(root, publication=True)
    return root


class GuidelessPublicationTests(unittest.TestCase):
    def test_missing_pair_evidence_keeps_the_original_gap(self):
        import tempfile

        with tempfile.TemporaryDirectory() as parent:
            generated_dovetail_package(parent, pair_evidence=False)

    def test_reverse_guideless_package(self):
        import tempfile

        with tempfile.TemporaryDirectory() as parent:
            generated_dovetail_package(parent)

    def test_rehashed_suppression_mask_does_not_grant_addition_authority(self):
        import json, tempfile
        from server.tools.lgz_core.common import sha256_file, read_tsv, write_tsv
        from server.tools.lgz_core.contract.validator import validate_contract, ContractError

        with tempfile.TemporaryDirectory() as parent:
            root = generated_dovetail_package(parent)
            rel = "grt/evidence/step2/suppressed_overlap_intervals.json"
            mask = root / rel
            mask.write_text("[]\n")
            registry = root / "metadata/grt_stage_status.tsv"
            rows = read_tsv(registry)
            for row in rows:
                if row["stage"] not in ("step2", "step3"):
                    continue
                cp = root / row["checkpoint_relpath"]
                payload = json.loads(cp.read_bytes())
                if row["stage"] == "step2":
                    payload["output_hashes"][rel] = sha256_file(mask)
                else:
                    payload["fingerprint_payload"]["suppression_sha256"] = sha256_file(mask)
                cp.write_text(json.dumps(payload))
                row["checkpoint_sha256"] = sha256_file(cp)
            write_tsv(registry, list(rows[0]), rows)
            with self.assertRaisesRegex(ContractError, "mask differs"):
                validate_contract(root, publication=True)

    def test_rehashed_witness_cannot_change_concordance(self):
        import json, tempfile
        from server.tools.lgz_core.common import sha256_file, read_tsv, write_tsv
        from server.tools.lgz_core.contract.validator import validate_contract, ContractError

        with tempfile.TemporaryDirectory() as parent:
            root = generated_dovetail_package(parent)
            registry = root / "metadata/grt_evidence_registry.tsv"
            rows = read_tsv(registry)
            ev = next(e for e in rows if e["evidence_type"] == "step2_guideless_dovetail_v1")
            rel = ev["raw_artifact_relpath"]
            witness = root / rel
            doc = json.loads(witness.read_bytes())
            doc["counts"]["mismatches"] = 0
            witness.write_text(json.dumps(doc))
            h = sha256_file(witness)
            ev["raw_artifact_sha256"] = h
            ev["parameters_json"] = json.dumps({"witness_sha256": h})
            write_tsv(registry, list(rows[0]), rows)
            stages = root / "metadata/grt_stage_status.tsv"
            rows = read_tsv(stages)
            row = next(r for r in rows if r["stage"] == "step2")
            cp = root / row["checkpoint_relpath"]
            payload = json.loads(cp.read_bytes())
            payload["output_hashes"][rel] = h
            cp.write_text(json.dumps(payload))
            row["checkpoint_sha256"] = sha256_file(cp)
            write_tsv(stages, list(rows[0]), rows)
            with self.assertRaisesRegex(ContractError, "dovetail sequence or locus proof mismatch"):
                validate_contract(root,publication=True)
