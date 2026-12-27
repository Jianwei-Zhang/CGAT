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
            require_structural_proof=False,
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
        if edits:
            primary, = edits
            self.assertEqual(candidate["event_id"], primary["event_id"])
            self.assertEqual(candidate["object_id"], primary["object_id"])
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
            require_structural_proof=False,
        )
        with self.assertRaisesRegex(SystemExit, "Step1.*output.*gap-1"):
            build_step1_structural_events("run-test", "q0", "q1", gaps[:1], [candidate], prototypes, {})

    def test_gapless_deletion_cannot_remove_entire_chromosome(self):
        sources, paths, records, gaps, candidate = self.fixture()
        candidate.update({"input_start": 1, "input_end": 290,
                          "covered_object_ids": ["gap-1", "gap-2"]})
        with self.assertRaisesRegex(SystemExit, "remove the entire chromosome.*correction-1"):
            apply_corrections(["Chr01"], paths, records, gaps, [candidate], sources, require_structural_proof=False)

    def test_gapless_prototype_must_have_zero_replacement_length(self):
        sources, paths, records, gaps, candidate = self.fixture()
        _, _, prototypes, origins = apply_corrections(
            ["Chr01"], paths, records, gaps, [candidate], sources,
            require_structural_proof=False,
        )
        prototypes[0]["replacement_length"] = 100
        with self.assertRaisesRegex(SystemExit, "Step1.*gapless.*correction-1"):
            build_step1_structural_events("run-test", "q0", "q1", gaps, [candidate], prototypes, origins)


if __name__ == "__main__":
    unittest.main()


def generated_dovetail_package(parent, *, pair_evidence=True, stage0=False, mixed=False, rival=False, overlap=4000, toggle=False, late_only=False, distinct=False, second_gap=False):
    """A tiny producer-to-import fixture; aligners return injected rows only."""
    import json, os, subprocess, sys
    from pathlib import Path
    from server.tests.test_q0_admission import EvidenceFixture, dna
    from server.tests.test_q0_publication import complete_workspace, run_prepare, TOOL
    from server.tests.test_grt_repair_stages import GrtRepairStagesTests
    from server.tools.lgz_core.common import reverse_complement
    from server.tools.lgz_core.contract.validator import validate_contract

    parent = Path(parent)
    flank = 6000 if overlap <= 350000 else 50000
    span = flank + overlap
    placed = span + flank
    declined = distinct or not pair_evidence or rival or overlap > 350000
    size = placed + 16000 if mixed else placed
    tail_end = size
    if second_gap:
        assert mixed
        size += 8100
    f = EvidenceFixture({"chr1": size})
    seq = dna(size, 7781)
    if second_gap:
        seq = seq[:tail_end] + "N"*100 + seq[tail_end+100:]
    f.reference_sequences = {"chr1": seq}
    a = f.source("left", seq[:span], "assembly")
    right = seq[flank:placed]
    right = right[:2000] + ("C" if right[2000] == "A" else "A") + right[2001:]
    b = f.source("right", reverse_complement(right), "assembly")
    f.ref(a, (0, span), (0, span))
    f.ref(b, (0, span), (flank, placed), strand="-")
    if distinct:
        rival_key = f.source('right_other', reverse_complement(right), 'assembly')
        f.ref(rival_key, (0, span), (flank, placed), strand='-')
        f.pair(a, rival_key, (flank, span), (flank, span), strand='-')
    if mixed:
        tail = f.source("tail", seq[placed + 200:tail_end], "assembly")
        f.ref(tail, (0, tail_end - placed - 200), (placed + 200, tail_end))
        if second_gap:
            extra = f.source("extra", seq[tail_end+100:], "assembly")
            f.ref(extra, (0, size-tail_end-100), (tail_end+100, size))
        f.source("s_unplaced", seq[placed - 10000:placed + 10200], "assembly")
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
    if mixed:
        with (root / "metadata/track_member_orders.tsv").open("a") as stream:
            stream.write("assembly\tchr1\tassembly\ttail\t3\n")
            if second_gap:
                stream.write("assembly\tchr1\tassembly\textra\t4\n")
    prepared = run_prepare(root)
    assert prepared.returncode == 0, prepared.stderr
    helper = GrtRepairStagesTests()
    tools = helper.make_tools(parent)
    validation_mapper = tools["minimap2"].read_text()
    show_coords = tools["show_coords"].read_text()
    tools["show_coords"].write_text('#!/bin/sh\n[ "$1" = --version ] && echo controlled\nexit 0\n')
    pair_rows = []
    if pair_evidence:
        win = min(span, 400000)
        win_lead = win - overlap
        for offset in (0, 1) if rival else (0,):
            n = overlap - offset
            pair_rows.append(f'left\t{win}\t{win_lead + offset}\t{win}\t-\tright\t{win}\t{win_lead}\t{win - offset}'
                             f'\t{n - 1}\t{n}\t0\tcg:Z:{n}M\n')
    tools["minimap2"].write_text(f"""#!/usr/bin/env python3
import sys
from pathlib import Path
if '--version' in sys.argv: print('minimap2 fixture');sys.exit(0)
if '-d' in sys.argv: Path(sys.argv[sys.argv.index('-d')+1]).write_text('index')
out=Path(sys.argv[sys.argv.index('-o')+1])
ready = '--secondary=yes' in sys.argv and not ({late_only!r} and '.step1.' in str(out))
out.write_text({''.join(pair_rows)!r} if ready else '')
""")
    if mixed:
        # Keep the tiny bound-pair fixture, use the standard controlled patch flanks otherwise.
        mapper = tools['minimap2']
        normal = parent / 'validation_mapper.py'
        normal.write_text(validation_mapper)
        mapper.write_text(mapper.read_text().replace("if '-d' in sys.argv:",
            f"if any('validation' in arg for arg in sys.argv[1:]): import os; os.execv(sys.executable, [sys.executable, {str(normal)!r}, *sys.argv[1:]])\nif '-d' in sys.argv:"))
        if second_gap:
            show_coords = show_coords.replace("stage = values['STAGE']", "stage = values['STAGE']\nif stage == 'step2': raise SystemExit(0)")
        # Two donors offer the residual fill. The local, higher-ranked right donor's
        # 10001..10200 lies in its removed reverse prefix, unlike the unplaced donor.
        anchor_lines = show_coords[show_coords.index("        print(f'1 10000"):show_coords.index("\nelse:\n    query_start")]
        tools['show_coords'].write_text(show_coords.replace(anchor_lines, anchor_lines + "\n" +
            "        ref_name = next(r['fasta_record_name'] for r in rows if r['contig_name'] == 'right')\n" +
            "        ref_length = len(reference_records[ref_name])\n" + anchor_lines))
    env = dict(
        os.environ, FAKE_GRT_MINIMAP_LOG=str(parent / "map.log"), FAKE_GRT_MUMMER_LOG=str(parent / "mum.log")
    )
    if stage0:
        env.pop('GPM_LGZ_STAGE0_DOVETAIL', None)  # exercise the default
    else:
        env['GPM_LGZ_STAGE0_DOVETAIL'] = '0'
    q0 = (root / 'grt/q/q0.fa').read_bytes()
    freeze = (root / 'grt/checkpoints/donor_freeze.json').read_bytes()
    for script in ("lgz_step1.py", "lgz_step2.py", "lgz_step3.py", "lgz_evidence_package.py"):
        cmd = [sys.executable, str(TOOL.with_name(script)), "--server-dir", str(root), "--threads", "1"]
        for k, v in tools.items():
            if script != "lgz_evidence_package.py" or k == "minimap2":
                cmd.extend(["--" + k.replace("_", "-"), str(v)])
        run = subprocess.run(cmd, capture_output=True, text=True, env=env)
        assert run.returncode == 0, (script, run.stdout, run.stderr)
        if script == 'lgz_step1.py':
            called = (parent / 'mum.log').exists()
            assert called == (mixed or not stage0 or declined or late_only), (called, run.stdout)
            assert (root / 'grt/q/q0.fa').read_bytes() == q0
            if toggle:
                cp = root / 'grt/checkpoints/step1.json'
                original = json.loads(cp.read_bytes())
                starts = (parent / 'mum.log').read_bytes()
                from unittest.mock import patch
                from server.tools.run_outer_checkpoints import OuterCheckpointManager
                manager = OuterCheckpointManager(root)
                manager.record_lgz_outputs('grt_step1')
                with patch.dict(os.environ, GPM_LGZ_STAGE0_DOVETAIL='1'):
                    assert not manager.fast_validate('grt_step1')[0]
                for value, cached in [('1', False), ('1', True), ('0', False), ('0', True)]:
                    rerun = subprocess.run(cmd, capture_output=True, text=True,
                                           env={**env, 'GPM_LGZ_STAGE0_DOVETAIL': value})
                    assert rerun.returncode == 0, rerun.stderr
                    assert ('LGZ step1 cache hit:' in rerun.stdout) == cached
                    current = json.loads(cp.read_bytes())
                    assert (current['input_fingerprint'] == original['input_fingerprint']) == (value == '0')
                    assert ((root / 'grt/q/q1.fa').read_bytes() == q0) == (value == '0')
                    assert (parent / 'mum.log').read_bytes() == starts
                    assert (root / 'grt/checkpoints/donor_freeze.json').read_bytes() == freeze

    events = [json.loads(line) for line in (root / "metadata/grt_events.jsonl").read_text().splitlines()]
    accepted = [e for e in events if e["reason"] == "step2_guideless_dovetail_v1"]
    if declined:
        assert not accepted and (root / "grt/q/q1.fa").read_bytes() == (root / "grt/q/q2.fa").read_bytes()
        assert json.loads((root / "grt/evidence/step2/suppressed_overlap_intervals.json").read_bytes()) == []
        validate_contract(root, publication=True)
        return root
    assert len(accepted) == 1 and accepted[0]["source"] is None, events
    assert accepted[0]["stage"] == ("step1" if stage0 and not late_only else "step2")
    if mixed:
        audit = json.loads((root / 'grt/evidence/step1/assignment_decisions.json').read_bytes())
        assert any(c['source_contig'] == 'right' and c['reason'] == 'donor_reintroduces_trimmed_overlap'
                   for c in audit), audit
        assert any(e["stage"] == "step1" and e["source"] and e["status"] == "accepted" for e in events), events
    assert accepted[0]["suppressed"]["start"] == 6000 and accepted[0]["suppressed"]["end"] == span
    assert "".join((root / "grt/q/q2.fa").read_text().splitlines()[1:]) == seq
    validate_contract(root, publication=True)
    return root


class GuidelessPublicationTests(unittest.TestCase):
    def check_obsolete_decision_consumers(self, root, stage):
        import subprocess, sys
        from server.tests.test_q0_publication import TOOL
        from server.tools.run_outer_checkpoints import OuterCheckpointManager

        manager = OuterCheckpointManager(root)
        for unit in ('grt_step12', 'grt_step2', 'grt_step3') + (('grt_step1',) if stage == 'step1' else ()):
            valid, reason = manager.validate_lgz_unit(unit)
            self.assertFalse(valid, unit)
            self.assertIn(f'obsolete dovetail competition; rerun {stage}', reason)
        summary = root / 'metadata/grt_contract_summary.json'
        summary.unlink(missing_ok=True)
        scripts = (('lgz_step2.py',) if stage == 'step1' else ()) + ('lgz_step3.py', 'lgz_evidence_package.py')
        for script in scripts:
            cmd = [sys.executable, str(TOOL.with_name(script)), '--server-dir', str(root), '--threads', '1']
            for name in (('minimap2',) if script == 'lgz_evidence_package.py' else
                         ('minimap2', 'nucmer', 'delta_filter', 'show_coords')):
                cmd.extend(['--' + name.replace('_', '-'), str(root.parent / f'fake_{name}.py')])
            run = subprocess.run(cmd, capture_output=True, text=True)
            self.assertNotEqual(run.returncode, 0, script)
            self.assertIn(f'obsolete dovetail competition; rerun {stage}', run.stderr)
        self.assertFalse(summary.exists())

    def test_archived_competition_cannot_authorize_a_dovetail(self):
        import json, tempfile
        from server.tools.lgz_core.common import read_tsv, write_tsv, sha256_file
        from server.tools.lgz_core.stage_io import json_hash

        for stage in ('step1', 'step2'):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as parent:
                root = generated_dovetail_package(parent, stage0=stage == 'step1')
                status = root / 'metadata/grt_stage_status.tsv'
                rows = read_tsv(status)
                row = next(r for r in rows if r['stage'] == stage)
                path = root / row['checkpoint_relpath']
                cp = json.loads(path.read_bytes())
                # Recreate the v4 receipt without requiring historical Git objects in CI.
                cp['fingerprint_payload']['dovetail_competition'] = 'frozen_source_competition_v4'
                cp['input_fingerprint'] = json_hash(cp['fingerprint_payload'])
                result = root / cp['result_relpath']
                data = json.loads(result.read_bytes())
                data['input_fingerprint'] = cp['input_fingerprint']
                result.write_text(json.dumps(data))
                cp['output_hashes'][cp['result_relpath']] = sha256_file(result)
                path.write_text(json.dumps(cp))
                row['checkpoint_sha256'] = sha256_file(path)
                write_tsv(status, list(row), rows)
                self.check_obsolete_decision_consumers(root, stage)

    def test_missing_pair_evidence_keeps_the_original_gap(self):
        import tempfile

        with tempfile.TemporaryDirectory() as parent:
            generated_dovetail_package(parent, pair_evidence=False)

    def test_reversible_coordinates_on_both_sides_of_multiple_cuts(self):
        from server.tools.lgz_core.stage_replay import Stage0Cuts, boundary_after_edits
        def cut(a, b):
            return dict(chr='chr', q_before=dict(start=a, end=b), status='accepted', source=None,
                        edit=dict(input_start=a, input_end=b, replacement_length=0))
        first, last = cut(11, 20), cut(51, 65)
        cuts = Stage0Cuts([last, first])
        self.assertEqual([cuts.frozen('chr', p) for p in (10, 11, 40, 41)], [10, 21, 50, 66])
        patch = dict(chr='chr', status='accepted', source=dict(start=1, end=4), edit=dict(input_start=30, input_end=31))
        self.assertEqual(boundary_after_edits(last, [last, first, patch]), 43)
        rows = [dict(chr='chr', input_start=a, input_end=b, outcome='candidate')
                for a, b in ((1, 10), (10, 11), (40, 42), (41, 43))]
        cuts.protect_seams(rows)
        self.assertEqual([r['outcome'] for r in rows], ['candidate', 'rejected', 'rejected', 'candidate'])

    def test_stage0_default_skips_all_screens(self):
        import tempfile
        with tempfile.TemporaryDirectory() as parent:
            root = generated_dovetail_package(parent, stage0=True)
            import json
            header = json.loads(next((root / 'grt/evidence/step1/mummer').rglob('screen_windows.json')).read_bytes())
            self.assertEqual(header['q0_deletions_1_based_closed'], [[10001, 14100]])
            self.assertEqual(header['windows'], {})
            self.assertEqual(header['partitions'], [])

    def test_stage0_then_donor_patch_on_frozen_axis(self):
        import tempfile
        with tempfile.TemporaryDirectory() as parent:
            root = generated_dovetail_package(parent, stage0=True, mixed=True, overlap=24000)
            from server.tools.lgz_core.stage_io import (source_catalog, load_q_paths, read_tsv,
                                                       load_published_suppression)
            from server.tools.lgz_core.source_intervals import SourceAuthorization
            sources = source_catalog(root)
            member = next(m for m in read_tsv(root / 'metadata/grt_donor_members.tsv') if m['contig_name'] == 'right')
            for stage, version, through in [('step2', 'q1', 'step1'), ('step3', 'q2', 'step2')]:
                auth = SourceAuthorization.load(root, sources, stage=stage)
                _, paths, _ = load_q_paths(root, version, read_tsv(root / 'metadata/grt_q_segments.tsv'), sources)
                load_published_suppression(root, member['donor_set_id'], auth, through=through)
                frame = auth.frame(paths, member['donor_set_id'], version)
                candidate = dict(chr='chr1', input_start=1, input_end=1, source_dataset='assembly',
                                 source_contig='right', member_id=member['member_id'], source_start=10001,
                                 source_end=10200, orientation='+')
                if stage == 'step3':
                    candidate.update(terminal='5prime', target_end=1)
                self.assertEqual(frame.try_accept(candidate), 'donor_reintroduces_trimmed_overlap')

    def test_report_projects_both_anchors_through_stage0_seam(self):
        import json, tempfile
        from report_repair_story import capture_step1_anchors, capture_step1_evidence
        from server.tools.run_outer_checkpoints import OuterCheckpointManager
        with tempfile.TemporaryDirectory() as parent:
            root = generated_dovetail_package(parent, stage0=True, mixed=True, overlap=24000)
            result = json.loads((root / 'grt/evidence/step1/result.json').read_bytes())
            winner = next(e['event_id'] for e in result['events'] if e['status'] == 'accepted' and e['source'])
            for anchors in (capture_step1_anchors(root, result)[winner],
                            capture_step1_evidence(root, result)[winner]['anchors']):
                self.assertEqual([a['q'] for a in anchors], [[26000, 30000], [54100, 60100], [60200, 70200]])
            manager = OuterCheckpointManager(root)
            manager.record_lgz_outputs('grt_step1')
            valid, reason = manager.fast_validate('grt_step1')
            self.assertTrue(valid, reason)

    def test_split_anchors_render_shared_source_without_piece_ribbons(self):
        import json, tempfile
        from report_repair_story import capture_step1_evidence
        from render_repair_story import _anchor_tip, _clip_anchor_source, _zoom
        with tempfile.TemporaryDirectory() as parent:
            root = generated_dovetail_package(parent, stage0=True, mixed=True, overlap=24000)
            result = json.loads((root / 'grt/evidence/step1/result.json').read_bytes())
            patch = next(e for e in result['events'] if e['status'] == 'accepted' and e['source'])
            anchors = capture_step1_evidence(root, result)[patch['event_id']]['anchors']
            for a in anchors[:2]:
                tip = _anchor_tip(a, 'Q0', 'Donor')
                self.assertIn('shared whole-hit span: Donor 1–10,000', tip)
                self.assertNotIn('↔', tip)
                self.assertEqual(_clip_anchor_source(a, a['q'][0]+1, a['q'][1]-1), (0, 10000))
            plot = dict(anchors=anchors, before=[60100, 60200], source=dict(start=10000, end=10200, strand='+'))
            # The extra distant anchor forces clamping without changing either split piece.
            for extra in ([], [dict(anchors[-1], q=[180000, 190000])]):
                svg = _zoom(dict(plot, anchors=anchors+extra))
                self.assertEqual(svg.count('<polygon '), 1)  # only the intact right anchor
                self.assertEqual(svg.count('<title>Donor 1–10,000 · shared whole-hit span</title>'), 1)

    def test_fast_receipt_hashes_command_even_when_stat_is_preserved(self):
        import os, tempfile
        from unittest.mock import patch
        from server.tools import run_outer_checkpoints as outer
        with tempfile.TemporaryDirectory() as parent:
            root = generated_dovetail_package(parent, stage0=True, mixed=True, overlap=24000)
            manager = outer.OuterCheckpointManager(root)
            cmd = root / 'step1.sh'
            cmd.write_bytes(b'exit 0\n')
            manager.record_lgz_outputs('grt_step1', cmd.name)
            stamp = cmd.stat()
            with patch.object(outer, 'sha256_file', wraps=outer.sha256_file) as hashed:
                self.assertTrue(manager.fast_validate('grt_step1', cmd.name)[0])
                cmd.write_bytes(b'exit 1\n')
                os.utime(cmd, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                self.assertFalse(manager.fast_validate('grt_step1', cmd.name)[0])
                self.assertEqual([call.args[0] for call in hashed.call_args_list], [cmd, cmd])
                self.assertTrue(all(call.kwargs == {"reuse": False} for call in hashed.call_args_list))

    def test_rehashed_candidates_and_registry_still_need_the_frozen_gap(self):
        import json, tempfile
        from server.tools.lgz_core.common import sha256_file, read_tsv, write_tsv
        from server.tools.lgz_core.contract.validator import validate_contract, ContractError
        with tempfile.TemporaryDirectory() as parent:
            root = generated_dovetail_package(parent, stage0=True, mixed=True, overlap=24000)
            rel = 'grt/evidence/step1/candidates.tsv'
            candidates = read_tsv(root / rel)
            winner, = [r for r in candidates if r['outcome'] == 'accepted']
            self.assertEqual((winner['q0_target_start'], winner['q0_target_end']), ('60101','60200'))
            for field in ('target_start', 'target_end', 'q0_target_start', 'q0_target_end'):
                winner[field] = '1'
            write_tsv(root / rel, list(winner), candidates)
            path = root / 'metadata/grt_evidence_registry.tsv'
            rows = read_tsv(path)
            modified = [r for r in rows if r['status'] == 'accepted' and r['q_version'] == 'q0'
                        and r['evidence_type'] in ('mummer_gap_anchor_pair', 'patch_flank_revalidation')]
            self.assertEqual(len(modified), 2)
            for row in modified:
                row.update(target_start='1', target_end='1')
            write_tsv(path, list(rows[0]), rows)
            status = root / 'metadata/grt_stage_status.tsv'
            rows = read_tsv(status)
            stage, = [r for r in rows if r['stage'] == 'step1']
            cp = root / stage['checkpoint_relpath']
            checkpoint = json.loads(cp.read_bytes())
            checkpoint['output_hashes'][rel] = sha256_file(root / rel)
            cp.write_text(json.dumps(checkpoint))
            stage['checkpoint_sha256'] = sha256_file(cp)
            write_tsv(status, list(stage), rows)
            with self.assertRaisesRegex(ContractError, 'frozen gap object'):
                validate_contract(root, publication=True)

    def test_blank_candidate_link_cannot_relocate_accepted_evidence_to_another_gap(self):
        import json, tempfile
        from server.tools.lgz_core.common import sha256_file, read_tsv, write_tsv
        from server.tools.lgz_core.stage_io import gap_objects
        from server.tools.lgz_core.contract.validator import validate_contract, ContractError
        with tempfile.TemporaryDirectory() as parent:
            root = generated_dovetail_package(parent, stage0=True, mixed=True, overlap=24000, second_gap=True)
            rel = 'grt/evidence/step1/candidates.tsv'
            candidates = read_tsv(root / rel)
            self.assertTrue(any(not c['event_id'] and c['outcome'] != 'accepted' for c in candidates))
            validate_contract(root, publication=True)  # non-applied rows need no event link
            winner, = [c for c in candidates if c['outcome'] == 'accepted']
            self.assertTrue(winner['event_id'])
            self.assertEqual((winner['q0_target_start'], winner['q0_target_end']), ('60101', '60200'))
            q0 = ''.join((root/'grt/q/q0.fa').read_text().splitlines()[1:])
            other, = [g for g in gap_objects('chr1', 'q0', q0) if (g['start0'], g['end0']) == (76000, 76100)]
            winner.update(event_id='', object_id=other['object_id'], target_start='51901', target_end='52000',
                          q0_target_start='76001', q0_target_end='76100')
            write_tsv(root / rel, list(winner), candidates)
            path = root/'metadata/grt_evidence_registry.tsv'
            rows = read_tsv(path)
            changed = [r for r in rows if r['status'] == 'accepted' and r['q_version'] == 'q0'
                       and r['evidence_type'] in ('mummer_gap_anchor_pair', 'patch_flank_revalidation')]
            self.assertEqual(len(changed), 2)
            for row in changed:
                row.update(target_start='76001', target_end='76100')
            write_tsv(path, list(rows[0]), rows)
            status = root/'metadata/grt_stage_status.tsv'
            stages = read_tsv(status)
            stage, = [r for r in stages if r['stage'] == 'step1']
            cp = root/stage['checkpoint_relpath']
            payload = json.loads(cp.read_bytes())
            payload['output_hashes'][rel] = sha256_file(root/rel)
            cp.write_text(json.dumps(payload))
            stage['checkpoint_sha256'] = sha256_file(cp)
            write_tsv(status, list(stage), stages)
            from server.tools.lgz_core.contract.fast import validate_contract_fast
            for validate in (validate_contract, validate_contract_fast):
                with self.assertRaisesRegex(ContractError, 'emitting Step1 event'):
                    validate(root, publication=True)

    def test_strict_rejects_false_public_patch_locus(self):
        import tempfile
        from server.tools.lgz_core.common import read_tsv, write_tsv
        from server.tools.lgz_core.contract.validator import validate_contract, ContractError
        with tempfile.TemporaryDirectory() as parent:
            root = generated_dovetail_package(parent, stage0=True, mixed=True, overlap=24000)
            path = root / 'metadata/grt_evidence_registry.tsv'
            rows = read_tsv(path)
            for kind in ('mummer_gap_anchor_pair', 'patch_flank_revalidation'):
                row, = [r for r in rows if r['evidence_type'] == kind and r['status'] == 'accepted']
                self.assertEqual((row['target_start'], row['target_end']), ('60101', '60200'))
                row.update(target_start='1', target_end='1')
                write_tsv(path, list(row), rows)
                with self.assertRaisesRegex(ContractError, 'projected candidate locus'):
                    validate_contract(root, publication=True)
                row.update(target_start='60101', target_end='60200')

    def test_late_fallback_can_still_verify_an_untouched_join(self):
        import tempfile
        with tempfile.TemporaryDirectory() as parent:
            generated_dovetail_package(parent, stage0=True, late_only=True)

    def test_stage0_missing_proof_is_screened(self):
        import tempfile
        with tempfile.TemporaryDirectory() as parent:
            generated_dovetail_package(parent, stage0=True, pair_evidence=False)

    def test_stage0_rival_and_oversize_fall_back_to_screen(self):
        import tempfile
        for kwargs in ({'rival': True}, {'distinct': True}, {'overlap': 350001}):
            with self.subTest(kwargs=kwargs), tempfile.TemporaryDirectory() as parent:
                generated_dovetail_package(parent, stage0=True, **kwargs)

    def test_opt_out_and_mode_switch_reuse_existing_q0_and_raw_mummer(self):
        import tempfile

        with tempfile.TemporaryDirectory() as parent:
            generated_dovetail_package(parent, toggle=True)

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

        for stage in ("step1", "step2"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as parent:
                root = generated_dovetail_package(parent, stage0=stage == "step1")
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
                row = next(r for r in rows if r["stage"] == stage)
                cp = root / row["checkpoint_relpath"]
                payload = json.loads(cp.read_bytes())
                payload["output_hashes"][rel] = h
                cp.write_text(json.dumps(payload))
                row["checkpoint_sha256"] = sha256_file(cp)
                write_tsv(stages, list(rows[0]), rows)
                with self.assertRaisesRegex(ContractError, "dovetail sequence or locus proof mismatch"):
                    validate_contract(root,publication=True)
