"""Pure fixtures: no mapper, native assembler, cluster, or production claims."""

import copy
import gzip
import json
import random
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from refinement_admission import degap_family_proposal, preserve_joint_sources
from refinement_degap import bind_lineage, island_context, no_fill_diagnostics
from refinement_degap_units import family_result, outcome
from refinement_path import COMPLEMENT, Gap, identity, inspect_baseline
from refinement_publication import prepare_publication
from refinement_short_island import (
    SLIPPAGE,
    IslandContext,
    census,
    read_locators,
    sha,
    stable_id,
    validate_receipt,
)
from test_degap_results import write_family
from test_refinement_path import MemoryCatalog, baseline, segment, source


class Genome:
    def __init__(self, name, sequence):
        self.sequence = sequence
        self.records = {name: (len(sequence),)}

    def fetch(self, name, x, y):
        return self.sequence[x:y]

    def blocks(self, name, x, y):
        yield self.fetch(name, x, y)


class Catalog(MemoryCatalog):
    def source_rows(self, keys):
        return [
            {
                "dataset": d,
                "contig": c,
                "length": len(self.values[d, c]),
                "origin": "fixture",
                "path_scope": "workspace",
                "fasta_path": f"{c}.fa",
                "fasta_sha256": sha(b">" + c.encode() + b"\n" + self.values[d, c] + b"\n"),
            }
            for d, c in keys
        ]

    def manifest_rows(self, final):
        return self.source_rows(
            {
                (s["source"]["dataset"], s["source"]["contig"])
                for c in final["chromosomes"]
                for s in c["segments"]
                if s["kind"] != "gap"
            }
        )

    def verify_unchanged(self):
        pass


def rc(seq):
    return seq.translate(COMPLEMENT)[::-1]


class Fixture:
    def __init__(self, root, length=464, orientation="+", *, decoy=False, mounted=None):
        rng = random.Random(32)

        def dna(n):
            return "".join(rng.choices("ACGT", k=n)).encode()

        def item(name, n, strand):
            return {
                "placement_id": name,
                "source": {"dataset": "old", "contig": name},
                "orientation": strand,
                "interval": {"start": 0, "end": n},
            }

        self.root = root
        root.mkdir(exist_ok=True)
        mounted = mounted if mounted is not None else 10 * length
        left, right, donor, insert = dna(3000), dna(3000), dna(mounted), dna(103)
        self.insert = insert
        stub = (donor if orientation == "+" else rc(donor))[:length]
        self.stub = stub
        seq = left + b"N" * 100 + stub + b"N" * 100 + right
        self.genome = Genome("chr1", seq)
        self.fasta = root / "baseline.fa"
        self.fasta.write_bytes(b">chr1\n" + seq + b"\n" + (b">decoy\n" + rc(left[:31]) + b"\n" if decoy else b""))
        cat = self.catalog = Catalog(
            {
                ("old", "L"): left.decode(),
                ("old", "R"): right.decode(),
                ("old", "stub"): donor.decode(),
                ("degap", "patch"): insert.decode(),
            }
        )
        cat.root = root
        loc = (1, length) if orientation == "+" else (mounted - length + 1, mounted)
        part = segment("S", source("old", "stub", *loc, orientation))
        pid = ["chr1", "old", "stub", 0, mounted, orientation]
        sid = stable_id("q0-source", ["chr1", 1, pid, 0, mounted])
        part.update(evidence_ids=[stable_id("ev-q0-selection", [sid, "selector"])], event_id=None)
        self.base = baseline(
            cat,
            [
                segment("L", source("old", "L", 1, 3000)),
                segment("n1", length=100),
                part,
                segment("n2", length=100),
                segment("R", source("old", "R", 1, 3000)),
            ],
        )
        self.gaps = inspect_baseline(self.base, cat)[0]
        items = [item("L", 3000, "+"), item("stub", mounted, orientation), item("R", 3000, "+")]
        items[1]["placement_id"] = pid
        indexed = [[length, mounted, 0]] if orientation == "+" else [[0, mounted - length, 0]]
        sel = {
            "schema": "lgz_q0_selection_artifact_v1",
            "construction": {
                "schema": "lgz_q0_dataset_backbone_v2",
                "selector_identity": "selector",
                "reference_row_index": {"old": {"stub": indexed}},
                "searches": {"chr1": {"path": {"slices": items, "joins": [{"n_bp": 100}, {"n_bp": 100}]}}},
            },
        }
        stop = 3200 + length
        events = [
            {
                "event_id": "trim",
                "chr": "chr1",
                "stage": "step1",
                "action": "delete",
                "status": "accepted",
                "source": None,
                "q_before": {"version": "q0", "start": 3101 + length, "end": 3200 + mounted},
                "edit": {
                    "operation": "replace_interval",
                    "input_coordinate_space": "q0_1_based_closed",
                    "input_start": 3101 + length,
                    "input_end": 3200 + mounted,
                    "replacement_kind": "gap",
                    "replacement_length": 100,
                },
            },
            {
                "event_id": "filter",
                "chr": "chr1",
                "stage": "step2",
                "action": "filter_component",
                "status": "unresolved",
                "edit": {
                    "operation": "retain_components",
                    "q0_protection": {"authorization_id": "q0-auth", "retained_components": [[3101, 3100 + length]]},
                },
            },
        ]
        self.shared = {"hifi": {"fasta": str(root / "reads.fa")}}
        rows, certified = [], []
        with (
            (root / "reads.fa").open("wb") as f,
            (root / "reads.fa.fai").open("w") as index,
            gzip.open(root / "read_ids.tsv.gz", "wt") as ids,
        ):
            ids.write("converted_id\toriginal_id\n")
            for i, strand in enumerate(("+", "-", "+")):
                name, original = f"r{i}", f"orig{i}"
                read = b"C" * i + left + insert + right
                raw = read if strand == "+" else rc(read)
                f.write(b">" + name.encode() + b"\n")
                index.write(f"{name}\t{len(raw)}\t{f.tell()}\t{len(raw)}\t{len(raw) + 1}\n")
                f.write(raw + b"\n")
                ids.write(f"{name}\t{original}\n")

                raw_length = len(raw)

                def coordinates(a, b, orientation=strand, size=raw_length):
                    return [a, b] if orientation == "+" else [size - b, size - a]

                st, en = coordinates(i + 3000, i + 3000 + len(insert))
                row = {
                    "id": name,
                    "molecule_id": original,
                    "platform": "hifi",
                    "start": st,
                    "end": en,
                    "length": len(insert),
                    "strand": strand,
                    "sha256": sha(insert),
                    "molecule_sha256": sha(raw),
                    "molecule_length": len(raw),
                    "anchors": [],
                }
                sides = []
                for side, (wing, origin, offset) in enumerate(((left, 0, i), (right, stop, i + 3000 + len(insert)))):
                    row["anchors"].append(
                        {
                            "bp": 3000,
                            "identity": 1.0,
                            "mapq": 60,
                            "clip": 0,
                            "clip_mode": "exact",
                            "query": coordinates(offset, offset + 3000),
                            "strand": strand,
                            "cut": offset if side else offset + 3000,
                            "target": [0, 3000],
                            "cigar": "3000=",
                        }
                    )
                    sides.append(
                        {
                            "wing_interval0": [origin, origin + 3000],
                            "anchors_bp": 3000,
                            "mapq": 60,
                            "identity": 1.0,
                            "probes": [
                                {
                                    "word": wing[j : j + 31].decode(),
                                    "baseline_start0": origin + j,
                                    "oriented_read_start0": offset + j,
                                }
                                for j in (0, 1004, 2259)
                            ],
                        }
                    )
                certified.append({"molecule_id": original, "molecule_sha256": sha(read), "sides": sides})
                rows.append(row)
        proof = {
            "policy": "outer-probes-v1",
            "baseline_sha256": sha(self.fasta.read_bytes()),
            "chromosome": "chr1",
            "gap_span0": [3000, stop],
            "molecules": certified,
        }
        self.bridge = {
            "source": rows[0],
            "supporting_molecules": rows,
            "alternative_clusters": [],
            "bridge_method": "spanning_read_consensus",
            "confidence_tier": "multi_molecule",
            "support_reads": 3,
            "selection_reason": "fixture",
            "polish_method": "unanimous_full_span_consensus",
            "delivered_insert_sha256": sha(insert),
            "assessment": {
                "policy": "read-slippage-v1",
                "decision": "pass",
                "reason": None,
                "positive_voters": 3,
                "winner_votes": 3,
                "positive_clusters": 1,
                "singleton_clusters": 0,
                "min_bp": len(insert),
                "max_bp": len(insert),
                "seed_top10_5mer_fraction": 0.22,
                "wing_no_complex_block": [False, False],
                "best_paired_mapq": 60,
                "severe_dispersion": False,
                "proposal_sha256": sha(insert),
                "wing_sha256": [sha(left), sha(right)],
                "locus_proof": proof,
            },
        }
        j = {
            "mode": "gap",
            "gap_length": len(insert),
            "left_replace_bases": 0,
            "right_replace_bases": 0,
            "flank_length_delta": 0,
            "overlap_trim": 0,
            "policy": {"version": "test"},
        }
        self.row = {
            "chromosome": "chr1",
            "gap_id": 1,
            "gap_start": 3001,
            "gap_end": stop,
            "gap_len": stop - 3000,
            "left_flank_len": 3000,
            "right_flank_len": 3000,
            "replace_start": 3000,
            "replace_end": stop - 1,
            "replace_len": stop - 3000,
            "filled": True,
            "junction": j,
            "bridge": self.bridge,
        }
        # Load an actual sealed manifest and check integration bytes before normalizing its family edit.
        write_family(root, sequence=(left + insert + right).decode())
        f = root / "junction-integration.fa"
        f.write_bytes(b">patch\n" + insert + b"\n")
        (root / "junction-evidence.json").write_text(json.dumps(j))
        manifest = json.loads((root / "family-result.json").read_text())
        manifest.update(
            winner={"bridge_method": self.bridge["bridge_method"]},
            bridge=self.bridge,
            junction=j,
            integration_sequence=f.name,
        )
        for fname in (f.name, "junction-evidence.json"):
            manifest["artifacts"][fname] = sha((root / fname).read_bytes())
        seal(root, manifest)
        family_result(root)
        edit, reason = degap_family_proposal(
            self.row,
            self.genome,
            Genome("patch", insert),
            Genome("full", left + insert + right),
            self.gaps,
            source_dataset="degap",
            native_job="fixture",
            artifact_sha256=sha(f.read_bytes()),
            junction_policy="test",
            max_flank_replacement_bp=0,
        )
        assert reason == "accepted", reason
        self.edit = replace(
            edit, evidence={**edit.evidence, "family_manifest_sha256": sha((root / "family-result.json").read_bytes())}
        )
        hashes = {"metadata/grt_q0_selection.json": identity(sel), "metadata/grt_events.jsonl": identity(events)}
        self.ctx = IslandContext(
            self.base,
            identity(self.base),
            proof["baseline_sha256"],
            sel,
            events,
            hashes,
            read_locators(self.shared, [self.edit]),
            census(self.fasta, [self.edit]),
        )

    def admit(self, **kwargs):
        return preserve_joint_sources(
            [kwargs.get("edit", self.edit)],
            self.genome,
            self.catalog,
            kwargs.get("gaps", self.gaps),
            island_context=kwargs.get("ctx", self.ctx),
        )

    def publish(self, edits, rejected):
        execution = {
            "status": "success",
            "run_id": "1" * 32,
            "tool": "degap",
            "recipe_sha256": "a" * 64,
            "baseline_sha256": sha(self.fasta.read_bytes()),
            "artifacts": {"family-result.json": sha((self.root / "family-result.json").read_bytes())},
        }
        dest = self.root / "stage"
        prov = prepare_publication(dest, self.base, self.fasta, self.catalog, edits, execution, rejected)
        return (
            b"".join((dest / "assembly.fa").read_bytes().splitlines()[1:]),
            prov,
            json.loads((dest / "final_path.json").read_text()),
        )


def seal(root, value):
    value.pop("payload_sha256", None)
    value["payload_sha256"] = sha(json.dumps(value, sort_keys=True, allow_nan=False).encode())
    (root / "family-result.json").write_text(json.dumps(value))


def diagnostic_manifest(root, bridge):
    write_family(root, status="exhausted")
    m = json.loads((root / "family-result.json").read_text())
    b = copy.deepcopy(bridge)
    b.pop("delivered_insert_sha256")
    b.update(bridge_method="spanning_read_single", polish_method="low_complexity_not_polished")
    alts = [
        {"lengths": [n], "molecules": [f"s{n}"], "molecule_ids": [f"alternative{n}"]} for n in range(1000, 14000, 1000)
    ]
    b.update(alternative_clusters=alts)
    b["assessment"].update(
        decision="diagnostic_only",
        reason=SLIPPAGE,
        locus_proof=None,
        positive_voters=16,
        positive_clusters=14,
        singleton_clusters=13,
        max_bp=13000,
        severe_dispersion=True,
        wing_no_complex_block=[True, True],
    )
    m.update(total_rounds=1, junction=None, diagnostic_bridge=b)
    seal(root, m)
    return m


class ShortIslandTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_atomic_both_orientations_and_upper_bound(self):
        for orientation, length in (("+", 464), ("-", 464), ("-", 2499)):
            with self.subTest(orientation=orientation, length=length):
                f = Fixture(self.root / (orientation + str(length)), length, orientation)
                edits, rejected = f.admit()
                self.assertFalse(rejected)
                self.assertEqual(len(edits), 1)
                output, prov, final = f.publish(edits, rejected)
                self.assertEqual(output, f.genome.sequence[:3000] + f.insert + f.genome.sequence[-3000:])
                self.assertEqual(prov["counts"]["closed"], 2)
                audit = edits[0].evidence["short_island_bridge"]
                self.assertEqual(audit, prov["bridges"][0]["short_island_bridge"])
                self.assertEqual(audit, final["edits"][0]["evidence"]["short_island_bridge"])
                self.assertEqual(audit["gap_ids"], [g.gap_id for g in f.gaps])
                self.assertEqual(audit["island_sequence"], f.stub.decode())
                self.assertEqual(audit["island_sha256"], sha(f.stub))
                self.assertEqual(audit["original_source_slices"], [f.base["chromosomes"][0]["segments"][2]["source"]])
                self.assertEqual(audit["consensus_sha256"], sha(f.insert))
                self.assertEqual(audit["mounted_bp"] - audit["removed_bp"], length)
                self.assertEqual(audit["family_manifest_sha256"], sha((f.root / "family-result.json").read_bytes()))

    def test_threshold_and_untrimmed_keep_exact_original(self):
        for n, m in ((2500, 25000), (464, 4639), (464, 464)):
            f = Fixture(self.root / str(m), n, mounted=m)
            edits, rejected = f.admit()
            self.assertFalse(edits)
            data, _, _ = f.publish(edits, rejected)
            self.assertEqual(data, f.genome.sequence)

    def test_lineage_absence_ambiguity_and_independent_support(self):
        f = Fixture(self.root)
        self.assertFalse(f.admit(ctx=None)[0])
        c = f.ctx

        def refused(ctx):
            self.assertFalse(f.admit(ctx=ctx)[0])

        refused(replace(c, events=c.events[1:]))
        refused(replace(c, events=c.events + c.events[:1]))
        refused(replace(c, events=c.events[:1]))
        selection = copy.deepcopy(c.selection)
        selection["construction"]["reference_row_index"]["old"]["stub"].append([0, 64, 123])
        refused(replace(c, selection=selection))
        base = copy.deepcopy(f.base)
        seg = base["chromosomes"][0]["segments"][2]
        seg["evidence_ids"] = []
        refused(replace(c, final_path=base))
        seg.update(event_id="later-patch")
        refused(replace(c, final_path=base))
        ev = copy.deepcopy(c.events)
        ev[1]["edit"]["q0_protection"]["retained_components"] = [[1, 464]]
        refused(replace(c, events=ev))
        seg1, seg2 = copy.deepcopy(seg), copy.deepcopy(seg)
        seg1["length"] = 200
        seg2["length"] = 264
        base["chromosomes"][0]["segments"][2:3] = [seg1, seg2]
        refused(replace(c, final_path=base))

    def test_empty_residual_reverse_ambiguous_and_retained(self):
        f = Fixture(self.root)
        self.assertFalse(f.admit(edit=replace(f.edit, replacement=None))[0])
        for replacement, expected in [
            (b"T" + f.stub + b"G", 2),
            (f.stub + b"G" + f.stub, 0),
            (rc(f.stub), 0),
            (b"TTN", 0),
        ]:
            f.catalog.values["degap", "patch"] = replacement
            edit = replace(
                f.edit,
                replacement={**f.edit.replacement, "end": len(replacement)},
                evidence={
                    **f.edit.evidence,
                    "junction": {**f.edit.evidence["junction"], "gap_length": len(replacement)},
                },
            )
            edits, _ = f.admit(edit=edit)
            self.assertEqual(len(edits), expected)
            self.assertTrue(
                all(
                    e.evidence.get("unchanged_internal_islands_retained") and "short_island_bridge" not in e.evidence
                    for e in edits
                )
            )

    def test_only_two_gaps_and_only_degap(self):
        f = Fixture(self.root)
        for tool in ("lrgapcloser", "tgsgapcloser", "quartet"):
            self.assertFalse(f.admit(edit=replace(f.edit, tool=tool))[0])
        # Test actual three original N runs and two absent islands.
        x = f.gaps[0].end + 10
        f.genome.sequence = f.genome.sequence[:x] + b"N" * 20 + f.genome.sequence[x + 20 :]
        gaps = [f.gaps[0], Gap("third", "chr1", x, x + 20), f.gaps[1]]
        self.assertFalse(f.admit(gaps=gaps, edit=replace(f.edit, gap_ids=tuple(g.gap_id for g in gaps)))[0])

    def test_consensus_gates_legacy_and_ties(self):
        f = Fixture(self.root)
        for delta in (
            {"assessment": None},
            {"bridge_method": "spanning_read_single"},
            {"confidence_tier": "single_strong_anchor"},
            {"polish_method": "low_complexity_not_polished"},
            {"polish_method": "over_budget_consensus"},
            {"assessment": {**f.bridge["assessment"], "severe_dispersion": True}},
            {"alternative_clusters": [{"lengths": [-15, -15, -16]}]},
        ):
            b = {**f.bridge, **delta}
            self.assertFalse(f.admit(edit=replace(f.edit, evidence={**f.edit.evidence, "bridge": b}))[0])
        legacy = copy.deepcopy(f.bridge)
        legacy.pop("assessment")
        validate_receipt({"bridge": legacy})
        self.assertFalse(f.admit(edit=replace(f.edit, evidence={**f.edit.evidence, "bridge": legacy}))[0])

    def test_census_checks_reverse_cross_chromosome_decoy(self):
        f = Fixture(self.root, decoy=True)
        self.assertEqual(f.admit()[1][0]["island_reason"], "island_locus_not_unique")

    def test_reads_cigar_thresholds_and_probe_offsets(self):
        f = Fixture(self.root)
        for key, value in (
            ("clip", 101),
            ("bp", 2999),
            ("clip_mode", "repeat_tail"),
            ("mapq", 49),
            ("mapq", 255),
            ("identity", 0.9499),
            ("cigar", "2999=1I"),
        ):
            with self.subTest(key=key, value=value):
                b = copy.deepcopy(f.bridge)
                b["supporting_molecules"][0]["anchors"][1][key] = value
                self.assertFalse(f.admit(edit=replace(f.edit, evidence={**f.edit.evidence, "bridge": b}))[0])
        b = copy.deepcopy(f.bridge)
        b["assessment"]["locus_proof"]["molecules"][0]["sides"][0]["probes"][1]["oriented_read_start0"] += 1
        self.assertFalse(f.admit(edit=replace(f.edit, evidence={**f.edit.evidence, "bridge": b}))[0])

    def test_tampered_bound_hashes_are_not_no_fill(self):
        f = Fixture(self.root)
        for key in ("proposal_sha256", "wing_sha256", "baseline_sha256"):
            b = copy.deepcopy(f.bridge)
            a = b["assessment"]
            if key == "wing_sha256":
                a[key][1] = "0" * 64
            elif key == "baseline_sha256":
                a["locus_proof"][key] = "0" * 64
            else:
                a[key] = "0" * 64
            with self.assertRaises(ValueError):
                f.admit(edit=replace(f.edit, evidence={**f.edit.evidence, "bridge": b}))
        manifest = json.loads((self.root / "family-result.json").read_text())
        manifest["bridge"]["assessment"]["winner_votes"] = 4
        seal(self.root, manifest)
        with self.assertRaisesRegex(ValueError, "winner_votes"):
            family_result(self.root)
        path = self.root / "junction-integration.fa"
        path.write_bytes(b">patch\nGATTACA\n")
        with self.assertRaisesRegex(ValueError, "artifact changed"):
            family_result(self.root)

    def test_lineage_cache_identity_and_input_fence(self):
        f = Fixture(self.root / "data")
        meta = self.root / "metadata"
        meta.mkdir()
        sel = meta / "grt_q0_selection.json"
        sel.write_text(json.dumps(f.ctx.selection))
        events = meta / "grt_events.jsonl"
        events.write_text("\n".join(map(json.dumps, f.ctx.events)))
        files = {}
        h = bind_lineage(self.root, files)
        self.assertEqual(h, bind_lineage(self.root, {}))
        self.assertEqual(set(files), {sel, events})
        recipe = {
            "island_lineage": h,
            "baseline_sha256": f.ctx.baseline_fasta_sha256,
            "baseline_final_path_sha256": f.ctx.baseline_path_sha256,
        }
        ctx = island_context(self.root, f.base, f.fasta, recipe, f.shared, [f.edit])
        self.assertTrue(f.admit(ctx=ctx)[0])
        events.write_text(events.read_text() + "\n")
        self.assertNotEqual(h, bind_lineage(self.root, {}))
        with self.assertRaisesRegex(ValueError, "lineage changed"):
            island_context(self.root, f.base, f.fasta, recipe, f.shared, [f.edit])

    def test_published_freeze_and_finalization_seals(self):
        from lgz_core import source_intervals as auth

        f = Fixture(self.root / "data")
        meta = self.root / "metadata"
        meta.mkdir()
        sel = meta / "grt_q0_selection.json"
        sel.write_text(json.dumps(f.ctx.selection))
        freeze = meta / "grt_q0_freeze.json"
        freeze.write_text(json.dumps({"selection_sha256": sha(sel.read_bytes())}))
        prefix = stable_id(auth.POLICY_VERSION, [sha(freeze.read_bytes()), ["chr1"]])
        aid = stable_id(auth.POLICY_VERSION, [prefix, sha(Path(auth.__file__).read_bytes())])
        f.ctx.events[1]["edit"]["q0_protection"]["authorization_id"] = aid
        events = meta / "grt_events.jsonl"
        events.write_text("\n".join(map(json.dumps, f.ctx.events)))
        ck = self.root / "grt/checkpoints/finalize.json"
        ck.parent.mkdir(parents=True)
        payload = {"final_path_sha256": f.ctx.baseline_path_sha256, "events_sha256": identity(f.ctx.events)}
        ck.write_text(json.dumps({"input_fingerprint": identity(payload), "fingerprint_payload": payload}))

        def bound():
            recipe = {
                "island_lineage": bind_lineage(self.root, {}),
                "baseline_sha256": f.ctx.baseline_fasta_sha256,
                "baseline_final_path_sha256": f.ctx.baseline_path_sha256,
            }
            return island_context(self.root, f.base, f.fasta, recipe, f.shared, [f.edit])

        ctx = bound()
        self.assertTrue(f.admit(ctx=ctx)[0])
        self.assertFalse(f.admit(ctx=replace(ctx, protection_id="another-freeze"))[0])
        events.write_text(events.read_text().replace("trim", "another-trim"))
        with self.assertRaisesRegex(ValueError, "finalization"):
            bound()
        sel.write_text(sel.read_text() + "\n")
        with self.assertRaisesRegex(ValueError, "donor freeze"):
            bound()

    def test_unfilled_report_binds_configured_manifest_and_preserves_baseline(self):
        f = Fixture(self.root / "workspace")
        native = f.root / "native"
        directory = native / "03.gap_filling" / "record-a"
        directory.mkdir(parents=True)
        m = diagnostic_manifest(directory, f.bridge)
        job = {
            "job_name": directory.name,
            "gap_info": {"start": f.edit.start + 1, "end": f.edit.end},
            "direction": "bidirectional",
            "job_dir": str(directory),
            "chromosome": "chr1",
            "gap_id": 1,
        }
        config = directory.parent / "job_manager_config.json"
        config.write_text(json.dumps({"jobs": [job]}))
        manifest = directory / "family-result.json"
        artifacts = {p.relative_to(f.root).as_posix(): sha(p.read_bytes()) for p in (manifest, config)}
        row = {
            "chromosome": "chr1",
            "gap_id": 1,
            "report_direction": "bidirectional",
            "status": "exhausted",
            "gap_start": f.edit.start + 1,
            "gap_end": f.edit.end,
            "filled": False,
            "final_sequence_file": "",
            "diagnostic_bridge": m["diagnostic_bridge"],
        }
        diag = no_fill_diagnostics(f.root, native, [row], artifacts)[0]
        with self.assertRaisesRegex(ValueError, "summary differs"):
            no_fill_diagnostics(f.root, native, [{**row, "diagnostic_bridge": None}], artifacts)
        execution = {
            "status": "success",
            "run_id": "1" * 32,
            "tool": "degap",
            "recipe_sha256": "a" * 64,
            "artifacts": artifacts,
            "baseline_sha256": f.ctx.baseline_fasta_sha256,
            "diagnostic_bridges": [dict(diag, gap_ids=[g.gap_id for g in f.gaps])],
        }
        dest = f.root / "diagnostic-stage"
        prov = prepare_publication(dest, f.base, f.fasta, f.catalog, [], execution, [])
        self.assertEqual(prov["counts"]["unfilled"], 2)
        self.assertTrue(
            all(g["reason"] == SLIPPAGE and g["family_status"] == "exhausted" for g in prov["gap_outcomes"])
        )
        self.assertEqual(b"".join((dest / "assembly.fa").read_bytes().splitlines()[1:]), f.genome.sequence)

    def test_resealed_inconsistent_assessment_fields_are_integrity_errors(self):
        f = Fixture(self.root)
        manifest = json.loads((f.root / "family-result.json").read_text())
        for field in ("duplicate", "method", "alt_ids", "proposal_hash", "locus_hash", "dispersion"):
            m = copy.deepcopy(manifest)
            b = m["bridge"]
            if field == "duplicate":
                b["supporting_molecules"][1]["molecule_id"] = b["source"]["molecule_id"]
            if field == "method":
                b["polish_method"] = "over_budget_consensus"
            if field == "alt_ids":
                b["alternative_clusters"] = [{"lengths": [-20], "molecules": ["other"], "molecule_ids": []}]
            if field == "proposal_hash":
                b["assessment"]["proposal_sha256"] = "0" * 64
            if field == "locus_hash":
                b["assessment"]["locus_proof"]["molecules"][0]["molecule_sha256"] = "0" * 64
            if field == "dispersion":
                b["assessment"]["severe_dispersion"] = True
            seal(self.root, m)
            with self.subTest(field=field), self.assertRaises(ValueError):
                family_result(self.root)

    def test_cropped_mapping_window_does_not_change_whole_wing_digest(self):
        from refinement_short_island import placed

        f = Fixture(self.root)
        evidence = copy.deepcopy(f.edit.evidence)
        evidence["native_coordinates"]["left_flank_len"] += 10
        b = evidence["bridge"]
        proof = b["assessment"]["locus_proof"]
        extended = Genome("chr1", b"A" * 10 + f.genome.sequence)
        for m in proof["molecules"]:
            for side in m["sides"]:
                side["wing_interval0"] = [x + 10 for x in side["wing_interval0"]]
                for p in side["probes"]:
                    p["baseline_start0"] += 10
        proof["gap_span0"] = [v + 10 for v in proof["gap_span0"]]
        shifted = replace(f.edit, start=f.edit.start + 10, end=f.edit.end + 10, evidence=evidence)
        b["assessment"]["wing_sha256"][0] = sha(extended.sequence[:3010])
        self.assertTrue(placed(f.ctx, shifted, extended, proof, b))

    def test_withheld_native_retains_stop_and_cannot_deliver(self):
        f = Fixture(self.root)
        m = diagnostic_manifest(self.root, f.bridge)
        result = outcome(self.root, {"status": "failed", "error": "Family search ended: exhausted"}, family=True)
        self.assertEqual(result["analysis"]["bridge_reason"], SLIPPAGE)
        self.assertEqual(result["analysis"]["family_status"], "exhausted")
        self.assertIsNone(result["selected_fasta"])
        self.assertTrue(result["recoverable"])
        for corrupt in (
            {"bridge": f.bridge},
            {"winner": {}},
            {"junction": {}},
            {"diagnostic_bridge": {**m["diagnostic_bridge"], "delivered_insert_sha256": "0" * 64}},
        ):
            seal(self.root, {**m, **corrupt})
            with self.assertRaises(ValueError):
                family_result(self.root)

    def test_step2_micro_fragment_prune_upstream_downstream_and_rejection(self):
        def make_prune(pass_name, kept_intervals, *, replaced=None, event_id=None):
            return {
                "event_id": event_id or f"prune-{pass_name}",
                "chr": "chr1",
                "stage": "step2",
                "action": "filter_component",
                "status": "accepted",
                "reason": "pruned_isolated_micro_fragment",
                "source": None,
                "edit": {
                    "operation": "retain_components",
                    "pass": pass_name,
                    "kept_intervals": kept_intervals,
                    "connector_length": 100,
                    "replaced_source_segments": replaced or [],
                },
            }

        def build_shifted_ctx(f, extra_upstream_bp, extra_events):
            base = copy.deepcopy(f.base)
            sel = copy.deepcopy(f.ctx.selection)
            path = sel["construction"]["searches"]["chr1"]["path"]
            pid = path["slices"][1]["placement_id"]
            mounted = path["slices"][1]["interval"]["end"]
            path["slices"][0]["interval"]["end"] = 3000 + extra_upstream_bp
            sid = stable_id("q0-source", ["chr1", 1, pid, 0, mounted])
            base["chromosomes"][0]["segments"][2]["evidence_ids"] = [
                stable_id("ev-q0-selection", [sid, "selector"])
            ]
            events = copy.deepcopy(f.ctx.events)
            events[0]["q_before"]["start"] += extra_upstream_bp
            events[0]["q_before"]["end"] += extra_upstream_bp
            events[0]["edit"]["input_start"] += extra_upstream_bp
            events[0]["edit"]["input_end"] += extra_upstream_bp
            events[1]["edit"]["q0_protection"]["retained_components"] = [
                [3101 + extra_upstream_bp, 3100 + extra_upstream_bp + len(f.stub)]
            ]
            events.extend(extra_events)
            return replace(
                f.ctx,
                final_path=base,
                baseline_path_sha256=identity(base),
                selection=sel,
                events=events,
            )

        # 1.2 kb short island UPSTREAM of a pruned <1 kb micro-fragment (pre_round2 and post_round2).
        for pass_name in ("pre_round2", "post_round2"):
            with self.subTest(position="upstream_of_prune", pass_name=pass_name):
                f = Fixture(self.root / f"up-{pass_name}", length=1200)
                prune = make_prune(
                    pass_name,
                    [[1, 5500], [6301, 8000]],
                    replaced=[{"dataset_name": "old", "contig_name": "micro", "source_start": 1, "source_end": 600}],
                )
                ctx = replace(f.ctx, events=f.ctx.events + [prune])
                edits, rejected = f.admit(ctx=ctx)
                self.assertFalse(rejected)
                self.assertEqual(len(edits), 1)
                self.assertEqual(edits[0].evidence["short_island_bridge"]["step2_filter_event_id"], "filter")

        # 1.2 kb short island DOWNSTREAM of a pruned <1 kb micro-fragment (pre_round2 and post_round2).
        for pass_name in ("pre_round2", "post_round2"):
            with self.subTest(position="downstream_of_prune", pass_name=pass_name):
                f = Fixture(self.root / f"down-{pass_name}", length=1200)
                # Removing [1001, 1800] (100N + 600bp micro + 100N) and rejoining with 100N shifts downstream by -700 bp.
                prune = make_prune(
                    pass_name,
                    [[1, 1000], [1801, 8100]],
                    replaced=[{"dataset_name": "old", "contig_name": "micro", "source_start": 1, "source_end": 600}],
                )
                ctx = build_shifted_ctx(f, 700, [prune])
                edits, rejected = f.admit(ctx=ctx)
                self.assertFalse(rejected)
                self.assertEqual(len(edits), 1)
                self.assertEqual(edits[0].evidence["short_island_bridge"]["step2_filter_event_id"], "filter")

        # Combined pre_round2 (-700 bp) -> round2 refill (+200 bp) -> post_round2 (-600 bp) = net -1100 bp.
        with self.subTest(position="combined_pre_round2_refill_post_round2"):
            f = Fixture(self.root / "combined", length=1200)
            pre = make_prune("pre_round2", [[1, 1000], [1801, 9000]])
            round2_refill = {
                "event_id": "refill-r2",
                "chr": "chr1",
                "stage": "step2",
                "action": "refill",
                "status": "accepted",
                "source": {"dataset": "donor", "contig": "d1", "start": 1, "end": 300},
                "edit": {
                    "operation": "replace_interval",
                    "input_coordinate_space": "step2_corrected_1_based_closed",
                    "input_start": 2001,
                    "input_end": 2100,
                },
            }
            post = make_prune("post_round2", [[1, 2500], [3201, 9200]])
            ctx = build_shifted_ctx(f, 1100, [pre, round2_refill, post])
            edits, rejected = f.admit(ctx=ctx)
            self.assertFalse(rejected)
            self.assertEqual(len(edits), 1)

        # Negative cases: pruned stub itself, out-of-kept interval, duplicate pass, bad pass, wrong shift.
        f = Fixture(self.root / "rejections", length=1200)
        for label, extra_bp, extra_events in (
            (
                "stub_in_replaced_source_segments",
                0,
                [
                    make_prune(
                        "pre_round2",
                        [[1, 5500], [6301, 8000]],
                        replaced=[{"dataset_name": "old", "contig_name": "stub", "source_start": 1, "source_end": 1200}],
                    )
                ],
            ),
            ("island_outside_kept_intervals", 0, [make_prune("pre_round2", [[1, 3000], [5001, 7400]])]),
            (
                "duplicate_pre_round2",
                0,
                [
                    make_prune("pre_round2", [[1, 5500], [6301, 8000]], event_id="p1"),
                    make_prune("pre_round2", [[1, 5500], [6301, 8000]], event_id="p2"),
                ],
            ),
            ("unknown_pass_name", 0, [make_prune("mid_round2", [[1, 5500], [6301, 8000]])]),
            ("unshifted_downstream_coordinate_mismatch", 700, [make_prune("post_round2", [[1, 5500], [6301, 8100]])]),
        ):
            with self.subTest(rejection=label):
                ctx = build_shifted_ctx(f, extra_bp, extra_events)
                edits, rejected = f.admit(ctx=ctx)
                self.assertFalse(edits)
                self.assertEqual(rejected[0]["island_reason"], "island_not_proven_trim_residual")
