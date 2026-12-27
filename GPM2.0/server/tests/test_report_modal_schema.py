"""Optional repair modal fields, using tiny sealed tables and detached snapshots."""
import csv
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT = Path(__file__).resolve().parents[2]
for path in (PROJECT, PROJECT / "server/tools"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from lgz_core.common import stable_id
from lgz_core.structural_support import DOVETAIL
from report_repair_story import capture_step1_evidence, repair_stage
from report_structural_story import capture_step2_evidence, structural_stage


GEOMETRY = {"target_gap": [110, 120], "trim_left_bp": 10, "trim_right_bp": 20}


def facts_for(stage, event):
    prior, after = ("q0", "q1") if stage == "step1" else ("q1", "q2")
    h0, h1 = "a" * 64, "b" * 64
    event["q_before"].update(version=prior, sha256=h0)
    event["q_after"].update(version=after, sha256=h1)
    result = dict(stage=stage, events=[event], input_fingerprint="fp", donor_set_id="D0",
                  q_input_version=prior, q_output_version=after, q_input_sha256=h0,
                  q_output_sha256=h1, target_sha256="c" * 64, evidence_rows=[])
    versions = {v: {"sha256": digest, "sequences": [{"sequence": "chr1", "length_bp": 500}]}
                for v, digest in ((prior, h0), (after, h1))}
    return {"result": result, "sequence_versions": versions}


def detail(facts):
    if facts["result"]["stage"] == "step1":
        return repair_stage(facts)[0]["events"][0]["detail"]
    return structural_stage(facts)[0]["events"][0]["history"][0]


class ModalGeometryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def table(self, name, rows, seals):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]), delimiter="\t")
            writer.writeheader()
            writer.writerows(rows)
        seals[name] = hashlib.sha256(path.read_bytes()).hexdigest()

    def capture(self, stage, *, crossing=False, cuts=False, changes=None, legacy=False):
        base = f"grt/evidence/{stage}"
        step1 = stage == "step1"
        eid = stable_id("event", ["run", stage, "gap", "structural"], 24)
        evidence = stable_id("ev-step1-mummer" if step1 else "ev-step2-correction", "win", 22)
        event = dict(stage=stage, run_id="run", chr="chr1", object_id="gap", event_id=eid,
                     action="replace" if crossing else "delete", status="accepted", evidence_ids=[evidence],
                     reason="crossing_alignment_error_region" if crossing else "reference_overlap_with_margin",
                     classification={"error_type": "type1" if crossing else "type5"},
                     q_before={"start": 101, "end": 145 if cuts else 140}, q_after={"start": 101, "end": 110},
                     edit={"replacement_kind": "gap", "replacement_length": 10})
        facts = facts_for(stage, event)
        result = facts["result"]
        fp = dict(q_source_sha256=result["q_input_sha256"], donor_target_sha256=result["target_sha256"])
        result["evidence_rows"].append(dict(evidence_id=evidence, coordinate_system="mummer_1_based_closed",
                                            q_source_sha256=fp["q_source_sha256"], target_sha256=result["target_sha256"]))
        frozen = {"grt/donors/D0.fa": result["target_sha256"]}
        member = dict(donor_set_id="D0", member_id="M", dataset_name="ds", contig_name="ctg",
                      fasta_record_name="ref", source_start=1, source_end=500, orientation="+")
        self.table("metadata/grt_donor_members.tsv", [member], frozen)
        (self.root / "metadata/grt_q0_freeze.json").write_text(json.dumps({"artifacts": frozen}))
        seals = {}
        common = dict(stage=stage, chr="chr1", member_id="M", source_dataset="ds", source_contig="ctg")
        row = dict(common, object_id="gap", candidate_id="win", event_id="" if step1 else eid,
                   action=event["action"], input_start=101, input_end=140, validation_passed="true",
                   outcome="accepted", left_line=1, right_line="" if crossing else 2)
        if not legacy:
            row.update(target_start=111, target_end=120, trim_left=10, trim_right=20)
        row.update(changes or {})
        name = "candidates.tsv" if step1 else "correction_candidates.tsv"
        self.table(f"{base}/{name}", [row], seals)
        hits = [dict(common, line_number=1, ref_record="ref", ref_start=1, ref_end=50,
                     query_start=61, query_end=150 if crossing else 110),
                dict(common, line_number=2, ref_record="ref", ref_start=41, ref_end=90,
                     query_start=121, query_end=170)]
        self.table(f"{base}/mummer/alignments.tsv", hits, seals)
        if cuts:
            fp["stage0_dovetail"] = "before_mummer_v1"
            ledger = f"{base}/events.jsonl"
            rows = [dict(chr="chr1", reason=DOVETAIL, status="accepted", q_before=dict(start=a, end=b))
                    for a, b in ((105, 107), (135, 136))]
            data = "".join(json.dumps(r) + "\n" for r in rows).encode()
            (self.root / ledger).write_bytes(data)
            seals[ledger] = hashlib.sha256(data).hexdigest()
        ck = dict(stage=stage, status="success", input_fingerprint="fp", fingerprint_payload=fp, output_hashes=seals)
        path = self.root / f"grt/checkpoints/{stage}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(ck))
        capture = capture_step1_evidence if step1 else capture_step2_evidence
        facts[f"{stage}_evidence"] = capture(self.root, result)
        return facts, event, facts[f"{stage}_evidence"][eid]

    def test_step1_crossing_and_type5(self):
        for crossing in (True, False):
            with self.subTest(crossing=crossing):
                facts, event, witness = self.capture("step1", crossing=crossing)
                event["source_structural_support" if crossing else "junction"] = {
                    "self_context_only": crossing, "private": {"omit": True}}
                self.assertEqual(len(witness["anchors"]), 1 if crossing else 2)
                d = detail(facts)
                self.assertEqual({k: d[k] for k in GEOMETRY}, GEOMETRY)
                self.assertIs(d["guide_self_context_only"], crossing)
                self.assertNotIn("private", json.dumps(d))

    def test_stage0_cuts_recompute_both_sides_on_frozen_axis(self):
        facts, _, _ = self.capture("step1", cuts=True)
        item = repair_stage(facts)[0]["events"][0]
        self.assertEqual(item["before"], [100, 145])
        d = item["detail"]
        self.assertEqual(d["target_gap"], [113, 123])
        self.assertEqual((d["trim_left_bp"], d["trim_right_bp"]), (13, 22))

    def test_step2_correction_preserves_junction_and_false_context(self):
        facts, event, _ = self.capture("step2")
        event["structural_support"] = {"self_context_only": False, "other": "raw"}
        event["junction"] = {"left_trim": 10, "right_trim": 20}
        d = detail(facts)
        self.assertEqual({k: d[k] for k in GEOMETRY}, GEOMETRY)
        self.assertEqual((d["left_trim"], d["right_trim"]), (10, 20))
        self.assertIs(d["guide_self_context_only"], False)
        self.assertNotIn("raw", json.dumps(d))

    def test_step2_mismatched_input_span_does_not_authorize_geometry(self):
        facts, _, witness = self.capture("step2", changes={"input_start": 102})
        self.assertTrue(GEOMETRY.keys().isdisjoint(witness))
        d = detail(facts)
        self.assertTrue(GEOMETRY.keys().isdisjoint(d))
        self.assertEqual(d["guide"], {"dataset": "ds", "name": "ctg"})

    def test_legacy_and_invalid_gap_keep_original_witness(self):
        for stage in ("step1", "step2"):
            for changes in (None, {"target_start": 0}, {"target_start": 100}, {"target_end": 141},
                            {"target_end": 110}, {"target_start": "1_11"}, {"target_end": "120.0"}):
                with self.subTest(stage=stage, changes=changes):
                    facts, event, w = self.capture(stage, changes=changes, legacy=changes is None)
                    event["source_structural_support"] = {"self_context_only": 1}
                    event["structural_support"] = "invalid"
                    d = detail(facts)
                    self.assertTrue(GEOMETRY.keys().isdisjoint(w))
                    self.assertTrue(GEOMETRY.keys().isdisjoint(d))
                    self.assertNotIn("guide_self_context_only", d)
                    self.assertEqual(w["decision"]["candidates_validated"], 1)
                    self.assertEqual(d["error_type"], "type5")

    def test_mismatched_pair_does_not_hide_valid_gap(self):
        for stage in ("step1", "step2"):
            for changes in ({"trim_left": -1}, {"trim_right": ""}, {"trim_left": 20, "trim_right": 10}):
                with self.subTest(stage=stage, changes=changes):
                    facts, _, _ = self.capture(stage, changes=changes)
                    d = detail(facts)
                    self.assertEqual(d["target_gap"], [110, 120])
                    self.assertNotIn("trim_left_bp", d)
                    self.assertNotIn("trim_right_bp", d)

    def test_detached_snapshot_revalidates_geometry(self):
        for stage in ("step1", "step2"):
            facts, event, w = self.capture(stage)
            for gap in ([True, 120], [110, 120.0], [99, 120], [110, 141], [110, 110], [110], {"raw": 1}):
                w["target_gap"] = gap
                self.assertTrue(GEOMETRY.keys().isdisjoint(detail(facts)))
            w.update(target_gap=[101, 140], trim_left_bp=True, trim_right_bp=0)
            self.assertNotIn("trim_left_bp", detail(facts))
            w.update(target_gap=[100, 140], trim_left_bp=0, trim_right_bp=0)
            d = detail(facts)
            self.assertEqual((d["trim_left_bp"], d["trim_right_bp"]), (0, 0))
            del facts[f"{stage}_evidence"]
            event["source_structural_support"] = {"self_context_only": True}
            self.assertIs(detail(facts)["guide_self_context_only"], True)
            self.assertTrue(GEOMETRY.keys().isdisjoint(detail(facts)))


class FilterPolicyTests(unittest.TestCase):
    def project(self, reason, status="accepted", **fields):
        edit = dict(operation="retain_components", removed_intervals=[[1, 12]], kept_intervals=[[13, 500]])
        edit.update(fields)
        event = dict(stage="step2", action="filter_component", event_id="filter", chr="chr1", status=status,
                     reason=reason, q_before={"start": 1, "end": 500}, q_after={"start": 1, "end": 500}, edit=edit)
        row = structural_stage(facts_for("step2", event))[0]
        if status != "accepted":
            self.assertFalse(row["events"])
            return row["inspections"][0]
        return row["events"][0]["history"][0]

    def test_applied_and_withheld_filters(self):
        for status in ("accepted", "rejected"):
            with self.subTest(status=status):
                reason = ("removed_1_isolated_components_lt_100000" if status == "accepted"
                          else "filter_would_remove_entire_chromosome")
                short = self.project(reason, status, min_component_length=100000, connector_length=100)
                micro = self.project("pruned_isolated_micro_fragment", status, policy="isolated_micro_fragment_prune_v1",
                                     min_isolated_micro_fragment_bp=1000, connector_length=100)
                for d in (short, micro):
                    self.assertEqual(d["kind"], "filter")
                    self.assertIs(d["applied"], status == "accepted")
                self.assertEqual((short["filter_policy"], short["filter_threshold_bp"]), ("short_component", 100000))
                self.assertNotIn("filter_connector_bp", short)
                self.assertEqual((micro["filter_policy"], micro["filter_threshold_bp"]), ("micro_fragment", 1000))
                self.assertEqual(micro["filter_connector_bp"], 100)

    def test_protected_component_remains_an_inspection(self):
        d = self.project("q0_supported_short_components_retained", "unresolved", min_component_length=100000,
                         kept_intervals=[[1, 500]], removed_intervals=[], q0_protection={"retained_components": [[1, 500]]})
        self.assertEqual(d["filter_policy"], "short_component")
        self.assertEqual(d["protected"], [[0, 500]])
        self.assertEqual(d["removed"], [])
        self.assertIs(d["applied"], False)

    def test_policy_does_not_invent_thresholds_or_copy_untrusted_fields(self):
        for fields in ({}, {"policy": {"private": 1}}, {"min_component_length": False},
                       {"min_component_length": 100000, "min_isolated_micro_fragment_bp": 1000}):
            d = self.project("legacy", connector_length=100, **fields)
            self.assertFalse(any(k.startswith("filter_") for k in d))
        d = self.project("pruned_isolated_micro_fragment", min_isolated_micro_fragment_bp="1000", connector_length=True)
        self.assertEqual(d["filter_policy"], "micro_fragment")
        self.assertNotIn("filter_threshold_bp", d)
        self.assertNotIn("filter_connector_bp", d)
        self.assertEqual(self.project("removed_2_isolated_components_lt_100000")["filter_threshold_bp"], 100000)
        d = self.project("legacy", min_isolated_micro_fragment_bp=800, connector_length=75)
        self.assertEqual((d["filter_threshold_bp"], d["filter_connector_bp"]), (800, 75))
