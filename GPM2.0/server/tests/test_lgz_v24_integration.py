import unittest
import json
import os
import shutil
from unittest.mock import patch
from pathlib import Path
import tempfile

from lgz_core.stage_alignment import _copy_disambig_allowed, _refill_pair, refill_consistency, _competition
from lgz_core.donor_assignment_policy import LocusAssignmentPolicy, reads_splice_proof
from lgz_core.lgz_reads_assist import SCHEMA as READS_SCHEMA, discover_workspace_reads
from lgz_core.common import sha256_ascii
from refinement_admission import _verified_overhang_trim
from telomere_admission import strong_anchor, conserved_tip


class FakeSeqParent:
    def __init__(self, seq: bytes):
        self._seq = seq

    def seq(self, chrom, start, end):
        return self._seq[start:end]


class TestLgzV24Integration(unittest.TestCase):
    def test_copy_disambig_bounds(self):
        left = {"ds_targets": {"t1", "t2"}, "offsets": {("t1", "+", 1000), ("t1", "+", 20000)}, "trim": 0}
        right = {"ds_targets": {"t1", "t3"}, "offsets": {("t1", "+", 70000), ("t1", "+", 90000)}, "trim": 0}
        self.assertTrue(_copy_disambig_allowed(left, right, overlap=False, reference=True, legacy=False))
        self.assertTrue(_copy_disambig_allowed(left, right, overlap=True, reference=True, legacy=False))
        self.assertFalse(_copy_disambig_allowed(left, right, overlap=True, reference=True, legacy=True))
        self.assertFalse(_copy_disambig_allowed(left, right, overlap=False, reference=False, legacy=False))
        # Non-flush trimmed anchors must not use local copy disambiguation
        self.assertTrue(_copy_disambig_allowed({**left, "trim": 100}, right, overlap=False, reference=True, legacy=False))
        self.assertFalse(_copy_disambig_allowed({**left, "trim": 101}, right, overlap=True, reference=True, legacy=False))
        # Boundary: 15 paired targets OK, 16 blocked
        t15 = {f"t{i}" for i in range(15)}
        self.assertTrue(_copy_disambig_allowed({"ds_targets": t15, "offsets": left["offsets"], "trim": 0},
                                               {"ds_targets": t15, "offsets": right["offsets"], "trim": 0},
                                               overlap=False, reference=True, legacy=False))
        many_targets = {f"t{i}" for i in range(16)}
        left_hi = {"ds_targets": many_targets, "offsets": {("t1", "+", 1000)}, "trim": 0}
        right_hi = {"ds_targets": many_targets, "offsets": {("t1", "+", 70000)}, "trim": 0}
        self.assertFalse(_copy_disambig_allowed(left_hi, right_hi, overlap=False, reference=True, legacy=False))
        # Boundary: 1000 rival pairs OK (1001*1 - 1 = 1000), 1001 blocked
        left_1000 = {"ds_targets": {"t1"}, "offsets": {("t1", "+", i * 1000) for i in range(1001)}, "trim": 0}
        right_1 = {"ds_targets": {"t1"}, "offsets": {("t1", "+", 5000000)}, "trim": 0}
        self.assertTrue(_copy_disambig_allowed(left_1000, right_1, overlap=False, reference=True, legacy=False))
        left_1001 = {"ds_targets": {"t1"}, "offsets": {("t1", "+", i * 1000) for i in range(1002)}, "trim": 0}
        self.assertFalse(_copy_disambig_allowed(left_1001, right_1, overlap=False, reference=True, legacy=False))

    def test_local_copy_disambig_rejects_shifted_equal_and_conflicting_projection(self):
        class FakeLocus:
            def __init__(self, map_by_key):
                self.map_by_key = map_by_key
            def alignments(self, ds, contig):
                return self.map_by_key.get((ds, contig), [])

        class FakePolicy:
            def __init__(self, profiles, locus):
                self.profiles = profiles
                self.locus = locus

        def make_hit(a, b, c, d, t="chr1", strand="+", mq=60):
            return {"ops": [(b - a, "M")], "a": a, "b": b, "c": c, "d": d,
                    "t": t, "strand": strand, "mq": mq, "secondary": False, "window": False}

        path = [
            {"segment_kind": "source", "length": 10000, "dataset_name": "Q", "contig_name": "cL", "source_start": 1, "source_end": 10000, "orientation": "+", "evidence_ids": []},
            {"segment_kind": "gap", "length": 100, "evidence_ids": []},
            {"segment_kind": "source", "length": 10000, "dataset_name": "Q", "contig_name": "cR", "source_start": 1, "source_end": 10000, "orientation": "+", "evidence_ids": []},
        ]
        gap = {"chr": "chr1", "start0": 10000, "end0": 10100}
        member = {"dataset_name": "D", "contig_name": "d1", "orientation": "+", "source_start": 1, "source_end": 200000}
        # Expected ref_delta = (20000 - 9999 - 1) = 10000
        base_hits = {
            ("Q", "cL"): [make_hit(0, 10000, 0, 10000)],
            ("Q", "cR"): [make_hit(0, 10000, 20000, 30000)],
        }
        # 1. Equal-length shifted copy [23k, 33k) vs [20k, 30k): MUST reject even with donor projection!
        left = {"side": "L", "target": "t1", "strand": "+", "qlen": 10000, "qend": 10000, "tend": 20000, "tstart": 10000,
                "trim": 0, "global_rival": True, "multi": False, "other_target": False,
                "offsets": {("t1", "+", 20000), ("t1", "+", 23000)}}
        right = {"side": "R", "target": "t1", "strand": "+", "qlen": 10000, "qstart": 0, "tstart": 30000, "tend": 40000,
                 "trim": 0, "global_rival": True, "multi": False, "other_target": False,
                 "offsets": {("t1", "+", 30000), ("t1", "+", 33000)}}
        locus_eq = FakeLocus({**base_hits, ("D", "d1"): [make_hit(10000, 40000, 0, 30000)]})
        # Use real donor_assignment_policy.snapshot() dict-shaped targets!
        chr1_target = [{"target": "chr1", "support_bp": 150000, "orientation": "+", "provenance": "ref_alignment"}]
        chr2_target = [{"target": "chr2", "support_bp": 150000, "orientation": "+", "provenance": "ref_alignment"}]
        pol_ok = FakePolicy({("D", "d1"): {"targets": chr1_target}}, locus_eq)
        self.assertIsNone(refill_consistency(left, right, gap, member, 20000, 30000, [0, 0], pol_ok, path, 500000, local_copy_disambig=True))

        # 2. Clearly separated rival (7 kb vs 10 kb), donor projection conflicts by 80 kb: MUST reject!
        left_sep = {**left, "offsets": {("t1", "+", 20000)}}
        right_sep = {**right, "offsets": {("t1", "+", 30000), ("t1", "+", 27000)}}
        locus_conflict = FakeLocus({**base_hits, ("D", "d1"): [make_hit(10000, 40000, 80000, 110000)]})
        pol_conflict = FakePolicy({("D", "d1"): {"targets": chr1_target}}, locus_conflict)
        self.assertIsNone(refill_consistency(left_sep, right_sep, gap, member, 20000, 30000, [0, 0], pol_conflict, path, 500000, local_copy_disambig=True))

        # 3. Donor assigned ONLY to another chromosome ("chr2"): MUST reject!
        pol_wrong_chr = FakePolicy({("D", "d1"): {"targets": chr2_target}}, FakeLocus(base_hits))
        self.assertIsNone(refill_consistency(left_sep, right_sep, gap, member, 20000, 30000, [0, 0], pol_wrong_chr, path, 500000, local_copy_disambig=True))

        # 4. Clearly separated rival (7 kb vs 10 kb), right chr, consistent/absent projection: MUST accept!
        pol_good = FakePolicy({("D", "d1"): {"targets": chr1_target}}, locus_eq)
        self.assertEqual(refill_consistency(left_sep, right_sep, gap, member, 20000, 30000, [0, 0], pol_good, path, 500000, local_copy_disambig=True), 0)

    def test_discover_workspace_reads_scans_01_inputs_03_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reads_dir = root / "01_inputs" / "03_reads"
            reads_dir.mkdir(parents=True)
            hifi = reads_dir / "HiFi_sample.fastq.gz"
            ont = reads_dir / "ONT_sample.fq.gz"
            ul = reads_dir / "sample_ul.fq.gz"
            non_ont = reads_dir / "cultivar_full.fastq.gz"
            for p in (hifi, ont, ul, non_ont):
                p.write_bytes(b"fake-reads")
            found = discover_workspace_reads(root)
            presets = {row["path"].name: row["preset"] for row in found}
            self.assertEqual(presets, {
                "HiFi_sample.fastq.gz": "map-hifi",
                "ONT_sample.fq.gz": "map-ont",
                "sample_ul.fq.gz": "map-ont",
            })

    def test_auto_reads_assay_resolves_minimap_dict_and_step3_status_filter(self):
        import lgz_step3 as s3

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reads_dir = root / "01_inputs" / "03_reads"
            reads_dir.mkdir(parents=True)
            (reads_dir / "hifi.fq.gz").write_bytes(b"fake-hifi")
            minimap_dict = {"resolved": "/usr/bin/minimap2", "version": "2.28"}
            seen_bins = []

            def fake_assay(server_dir, **kwargs):
                seen_bins.append(kwargs.get("minimap2_bin"))
                return {"schema": READS_SCHEMA, "reads_present": True, "flank_trims": {}, "terminal_support": {}}

            rows_no_need = [
                {"chr": "chr1", "terminal": "5prime", "object_id": "o1", "initial_status": "present"},
                {"chr": "chr1", "terminal": "3prime", "object_id": "o2", "initial_status": "missing_telomere", "internal_telomere": None},
            ]
            with patch.object(s3, "run_lgz_reads_assay", side_effect=fake_assay):
                out = s3._auto_step3_reads_assay(root, root, rows_no_need, [], {"chr1": "A" * 12000}, minimap_dict, 2)
            self.assertIsNone(out)
            self.assertEqual(seen_bins, [])

            # An internal tip by itself does not require a raw-read pass.
            rows_need = [
                {"chr": "chr1", "terminal": "5prime", "object_id": "o1", "initial_status": "present"},
                {"chr": "chr1", "terminal": "3prime", "object_id": "o2", "initial_status": "missing_telomere",
                 "internal_telomere": {"tail_bp": 2000, "trim_authorized": False}},
            ]
            captured = {}
            def fake_step3_assay(server_dir, **kwargs):
                captured.update(kwargs)
                return {"schema": READS_SCHEMA, "reads_present": True, "flank_trims": {}, "terminal_support": {}}

            with patch.object(s3, "run_lgz_reads_assay", side_effect=fake_step3_assay):
                out = s3._auto_step3_reads_assay(root, root, rows_need, [], {"chr1": "A" * 12000}, minimap_dict, 2)
            self.assertIsNone(out)
            self.assertFalse(captured)
            rows_need.append(dict(rows_need[1], chr="chr2", object_id="o3"))
            candidate = dict(rows_need[1], candidate_id="c", extract_sequence="A" * 5000 + "C" * 2000)
            hit = dict(strand="+", identity=1, overlap=5000, mapq=60, target_start=6801, target_end=11800,
                       query_start0=0, query_end0=5000, line_number=1)
            with patch.object(s3, "run_lgz_reads_assay", side_effect=fake_step3_assay):
                out = s3._auto_step3_reads_assay(root, root, rows_need, [(candidate, None, False, [hit], None)],
                    {"chr1": "A" * 12000, "chr2": "G" * 12000}, minimap_dict, 2)
            self.assertIsNotNone(out)
            self.assertEqual(captured["minimap2_bin"], "/usr/bin/minimap2")
            self.assertEqual([f["object_id"] for f in captured["gap_flanks"]], ["o2"])

    @unittest.skipUnless(shutil.which("minimap2"), "tiny synthetic alignment")
    def test_step2_demand_sealed_trim_and_contract_replay(self):
        from types import SimpleNamespace
        from server.tests.test_q0_admission import EvidenceFixture, dna
        from server.tests.test_q0_publication import complete_workspace, run_prepare
        from server.tests.test_lgz_reads_assist import hit
        from server.tools.lgz_core import step1_engine as s1, step2_engine as s2, lgz_reads_assist as assist
        from server.tools.lgz_core.contract.validator import validate_contract
        from server.tools.lgz_core.contract.errors import ContractError
        from server.tools import lgz_step3, lgz_evidence_package

        a, b, tip = dna(22000, 101), dna(22000, 102), dna(190, 103)
        fill = 'A' * 100
        fixture = EvidenceFixture({'chr1': 44100})
        fixture.reference_sequences = {'chr1': a + fill + b}
        left = fixture.source('left', a + tip, dataset='backbone')
        right = fixture.source('right', b, dataset='backbone')
        fixture.ref(left, (0, len(a)), (0, len(a)))
        fixture.ref(right, (0, len(b)), (22100, 44100))
        fixture.source('bridge', a[-12000:] + fill + b[:12000], dataset='guide')
        with tempfile.TemporaryDirectory() as tmp:
            root = complete_workspace(fixture, Path(tmp) / 'ws')
            prepared = run_prepare(root)
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
            # No structural aligner: model empty Step1/2 screens and no Dtel hits.
            args = SimpleNamespace(server_dir=root, threads=1, repair_mode='aggressive',
                step1_mummer_scope='full', step2_mummer_scope='full', refill_max_length=200000,
                execution_profile='optimized', minimap2=shutil.which('minimap2'),
                nucmer='/bin/true', delta_filter='/bin/true', show_coords='/bin/true')
            with patch.object(s1, 'collect_mummer', return_value=([], {}, [])):
                s1.execute_step1(args)

            def assay(server_dir, **kwargs):
                flank, = kwargs['gap_flanks']
                oid = flank['object_id']
                n = len(flank['L'])
                lines = [hit(i, f'flank:{oid}:L', n, 0, n-188, clip_r=500) for i in range(5)]
                return assist.run_lgz_reads_assay(server_dir, _paf_stream=lines, **kwargs)

            with patch.object(s2, 'collect_mummer', return_value=([], {}, [])), \
                    patch.object(s2, 'has_raw_reads', return_value=True), \
                    patch.object(s2, 'run_lgz_reads_assay', side_effect=assay) as stream, \
                    patch.object(s2, '_map_refill_pass', wraps=s2._map_refill_pass) as mapping:
                s2.execute_step2(args)
            self.assertEqual(stream.call_count, 1)
            self.assertEqual(len({(c.args[3], c.args[5]) for c in mapping.call_args_list}), mapping.call_count)
            self.assertEqual(dict(s2.read_fasta(root / 'grt/q/q2.fa'))['chr1'], a + fill + b)
            sealed = 'grt/evidence/step2/reads_assay.json'
            checkpoint = json.loads((root / 'grt/checkpoints/step2.json').read_bytes())
            self.assertEqual(checkpoint['output_hashes'][sealed], s2.sha256_file(root / sealed))
            self.assertEqual(next(iter(json.loads((root / sealed).read_bytes())['reads_flank_trims'].values()))['L'], 188)
            lgz_step3.execute(args)
            lgz_evidence_package.execute(args)
            summary = validate_contract(root, publication=True)
            self.assertEqual(summary['q4_sha256'], s2.sha256_file(root / 'grt/q/q2.fa'))
            (root / sealed).write_text('{}\n')
            with self.assertRaises(ContractError):
                validate_contract(root, publication=True)

    @unittest.skipUnless(shutil.which("minimap2"), "tiny synthetic alignment")
    def test_step3_verified_long_terminal_trim_passes_publication_contract_and_blocks_tamper(self):
        from types import SimpleNamespace
        from server.tests.test_q0_admission import EvidenceFixture, dna
        from server.tests.test_q0_publication import complete_workspace, run_prepare
        from server.tests.test_lgz_reads_assist import hit
        from server.tools.lgz_core import step1_engine as s1, step2_engine as s2, lgz_reads_assist as assist
        from server.tools.lgz_core.contract.validator import validate_contract
        from server.tools.lgz_core.contract.errors import ContractError
        from server.tools import lgz_step3, lgz_evidence_package

        retained = dna(22000, 201)
        # 9,988 bp repetitive false tip on 3' end of Q2; donor shares 15 kb anchor and adds real telomere.
        false_tip = ('C' * 4994) + ('A' * 4994)
        telomere_ext = dna(11000, 202) + 'TTTAGGG' * 60
        fixture = EvidenceFixture({'chr1': len(retained) + len(false_tip)})
        fixture.reference_sequences = {'chr1': retained + false_tip}
        bb = fixture.source('bb', retained + false_tip, dataset='backbone')
        fixture.ref(bb, (0, len(retained) + len(false_tip)), (0, len(retained) + len(false_tip)))
        donor = fixture.source('tel_donor', retained[-15000:] + telomere_ext, dataset='tel_ds')
        fixture.ref(donor, (0, 15000), (len(retained) - 15000, len(retained)))
        with tempfile.TemporaryDirectory() as tmp:
            root = complete_workspace(fixture, Path(tmp) / 'ws')
            prepared = run_prepare(root)
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
            args = SimpleNamespace(server_dir=root, threads=1, repair_mode='aggressive',
                step1_mummer_scope='full', step2_mummer_scope='full', refill_max_length=200000,
                execution_profile='optimized', minimap2=shutil.which('minimap2'),
                nucmer='/bin/true', delta_filter='/bin/true', show_coords='/bin/true')
            with patch.object(s1, 'collect_mummer', return_value=([], {}, [])):
                s1.execute_step1(args)
            with patch.object(s2, 'collect_mummer', return_value=([], {}, [])):
                s2.execute_step2(args)

            def step3_assay(server_dir, **kwargs):
                flank, = kwargs['gap_flanks']
                probe, = kwargs['terminal_probes']
                oid = flank['object_id']
                n = len(flank['L'])
                # Clip peak within ±20 bp slop (9,982 vs 9,988) and 3 seam-spanning reads.
                lines = [hit(f'c{i}', f'flank:{oid}:L', n, 0, n - 9982, clip_r=500) for i in range(5)]
                lines += [hit(f's{i}', f'terminal:{probe["probe_id"]}', len(probe['sequence']),
                              probe['seam'] - 2000, probe['seam'] + 2000) for i in range(3)]
                return assist.run_lgz_reads_assay(server_dir, _paf_stream=lines, **kwargs)

            with patch.object(lgz_step3, 'has_raw_reads', return_value=True), \
                    patch.object(lgz_step3, 'run_lgz_reads_assay', side_effect=step3_assay) as stream:
                lgz_step3.execute(args)
            self.assertEqual(stream.call_count, 1)
            self.assertEqual(dict(s2.read_fasta(root / 'grt/q/q3.fa'))['chr1'], retained + telomere_ext)
            sealed = 'grt/evidence/step3/reads_assay.json'
            step3_cp = json.loads((root / 'grt/checkpoints/step3.json').read_bytes())
            self.assertEqual(step3_cp['output_hashes'][sealed], s2.sha256_file(root / sealed))
            lgz_evidence_package.execute(args)
            summary = validate_contract(root, publication=True)
            self.assertEqual(summary['q4_sha256'], s2.sha256_file(root / 'grt/q/q3.fa'))

            # Tampering reads_assay.json fails publication validation.
            orig_assay = (root / sealed).read_bytes()
            (root / sealed).write_text('{}\n')
            with self.assertRaises(ContractError):
                validate_contract(root, publication=True)
            (root / sealed).write_bytes(orig_assay)

            # Tampering terminal_read_proof in evidence registry fails replay check.
            reg = root / 'metadata/grt_evidence_registry.tsv'
            orig_reg = reg.read_text(encoding='utf-8')
            self.assertIn('""tip_trim_bp"":9982', orig_reg)
            reg.write_text(orig_reg.replace('""tip_trim_bp"":9982', '""tip_trim_bp"":9988', 1), encoding='utf-8')
            with self.assertRaisesRegex(ContractError, 'unverified terminal read proof'):
                validate_contract(root, publication=True)

    def test_step2_flush_skips_and_combined_panel_reuses_round_one_evidence(self):
        from server.tests.test_lgz_overlap_anchor_v24 import AnchorTests, dna, aln, engine

        class AxisPolicy:
            axes = {}
            reads_assay = None

            def annotate(self, rows, role, preliminary=False):
                for row in rows:
                    if not preliminary and not reads_splice_proof(
                            self.reads_assay or {}, probe_id=row['candidate_id'], target_chr='C'):
                        row.update(outcome='rejected', reason='same_axis_overlap_without_proof')

        fixture = AnchorTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        a, b, broken = dna(8000, 15), dna(8000, 16), dna(190, 17)
        fixture.locus(a + broken, b)
        fixture.pair('ds', a + 'T'*100 + b, len(a), len(a)+100, trim=190)
        fixture.pair('other', a + broken + 'T'*100 + b, len(a)+190, len(a)+290)
        members = list(fixture.members.values())
        fragments = [dict(member_id=t, fragment_id=t, fragment_start=1, fragment_end=len(seq))
                     for t, seq in fixture.donors.items()]
        cache = {}
        bundle = dict(schema=READS_SCHEMA, reads_present=False, flank_trims={}, reads_flank_trims={}, splice_support={})

        def score(name, flush=False, verified=True):
            _, gaps, mapping = aln.build_flanks('q1_corrected_' + name, ['C'], fixture.work)
            obj = gaps[0]['object_id']
            raw = fixture.root / 'result.paf'
            lines = fixture.lines[2:] if flush else fixture.lines
            raw.write_text('\n'.join(lines).replace(fixture.obj, obj) + '\n')
            hits = aln.iter_paf(raw, mapping, {k: len(v) for k, v in fixture.donors.items()})
            spool = engine.RefillSpool(fixture.root, members, fragments)
            try:
                with patch.object(engine, '_map_refill_pass', return_value=(hits, {'C': {}})) as mapper:
                    _, _, _, table = engine.run_refill_alignment(fixture.root, fixture.root, 'stage', 'sha', ['C'],
                        fixture.work, [], {}, members, {'resolved': 'synthetic-mm2'}, 1, round_name=name,
                        assignment_policy=None if flush else AxisPolicy(), candidate_sink=spool,
                        reads_bundle=bundle, assay_cache=cache, loaded_donor_records=fixture.donors)
                mapper.assert_called_once()
                self.assertEqual(len(table), len(list(table)))
                if not verified:
                    self.assertIn('refill_unverified_flank_loss', [r['reason'] for r in table])
                    self.assertEqual([r['member_id'] for r in spool._ranked(obj)], ['t1'])
                    return
                self.assertNotIn('refill_unverified_flank_loss', [r['reason'] for r in table])
                rows = list(spool._ranked(obj))
                self.assertEqual(len(rows), 1 if flush else 2)
                if not flush:
                    self.assertEqual(bundle['reads_flank_trims'][obj]['L'], 190)
                    self.assertIn(next(r for r in rows if r['member_id'] == 't1')['candidate_id'], bundle['splice_support'])
            finally:
                spool.close()

        def assay(root, **kwargs):
            flank, = kwargs['gap_flanks']
            # t0 needs BOTH a verified trim and a splice proof; t1 only the latter.
            self.assertEqual(len(kwargs['splice_probes']), 2)
            result = fixture.assay(cut)
            result['splice_support'] = {p['probe_id']: dict(supported=True, reason='supported', left_span=3,
                right_span=3, min_span=3) for p in kwargs['splice_probes']}
            return result

        with patch.object(engine, 'has_raw_reads', return_value=True), \
                patch.object(engine, 'run_lgz_reads_assay', side_effect=assay) as stream:
            cut = 190
            score('round1', flush=True)
            stream.assert_not_called()
            score('round1')
            score('round2')
            stream.assert_called_once()
            self.assertEqual(stream.call_args.kwargs['minimap2_bin'], 'synthetic-mm2')
            self.assertEqual(len(bundle['splice_support']), 4)
            cut = 0
            cache.clear()
            bundle.update(flank_trims={}, reads_flank_trims={}, splice_support={})
            score('round1', verified=False)
            score('round2', verified=False)
            self.assertEqual(stream.call_count, 2)  # negative trim results are reusable too

    def test_step2_demand_rescues_overlap_trim_over_1000bp(self):
        from server.tests.test_lgz_overlap_anchor_v24 import AnchorTests, dna, aln, engine

        fixture = AnchorTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        a, shared, b, broken = dna(7000, 41), dna(500, 42), dna(7000, 43), dna(1200, 44)
        fixture.locus(a + shared + broken, shared + b)
        fixture.pair('ds', a + shared + b, len(a) + len(shared), len(a), trim=len(broken))
        members = list(fixture.members.values())
        fragments = [dict(member_id=t, fragment_id=t, fragment_start=1, fragment_end=len(seq))
                     for t, seq in fixture.donors.items()]
        _, gaps, mapping = aln.build_flanks('q1_corrected_round1', ['C'], fixture.work)
        obj = gaps[0]['object_id']
        raw = fixture.root / 'overlap_trim.paf'
        raw.write_text('\n'.join(fixture.lines).replace(fixture.obj, obj) + '\n')
        hits = aln.iter_paf(raw, mapping, {k: len(v) for k, v in fixture.donors.items()})
        bundle = dict(schema=READS_SCHEMA, reads_present=False, flank_trims={}, reads_flank_trims={}, splice_support={})
        spool = engine.RefillSpool(fixture.root, members, fragments)
        try:
            with patch.object(engine, 'has_raw_reads', return_value=True), \
                    patch.object(engine, 'run_lgz_reads_assay', side_effect=lambda *a, **kw: fixture.assay(len(broken))) as stream, \
                    patch.object(engine, '_map_refill_pass', return_value=(hits, {'C': {}})):
                engine.run_refill_alignment(fixture.root, fixture.root, 'stage', 'sha', ['C'],
                    fixture.work, [], {}, members, {'resolved': 'synthetic-mm2'}, 1, round_name='round1',
                    candidate_sink=spool, reads_bundle=bundle, assay_cache={}, loaded_donor_records=fixture.donors)
            stream.assert_called_once()
            rows = list(spool._ranked(obj))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['overlap_bp'], len(shared))
            self.assertEqual(bundle['reads_flank_trims'][obj]['L'], len(broken))
        finally:
            spool.close()

    def test_second_panel_contains_only_physically_changed_targets(self):
        from types import SimpleNamespace
        from lgz_core import step2_engine as s2
        spool = SimpleNamespace(same_axis_pending=[], conditional_splices=[])
        bundle = dict(schema=READS_SCHEMA, reads_present=False, flank_trims={}, splice_support={})
        cache = {}

        def assay(root, **kwargs):
            return dict(schema=READS_SCHEMA, reads_present=True, splice_support={},
                flank_trims={g['object_id']: dict(L=0, R=0, evidence={}) for g in kwargs['gap_flanks']})

        with tempfile.TemporaryDirectory() as tmp, patch.object(s2, 'run_lgz_reads_assay', side_effect=assay) as stream:
            for r in ('first', 'second'):
                gaps = {r + i: dict(chr='C', origin=dict(object_id=i), start0=10000) for i in ('1', '2')}
                flanks = {obj: dict(object_id=obj, L='A' * 2000, R='C' * 2000) for obj in gaps}
                if r == 'second':
                    flanks['second2']['L'] = 'T' + 'A' * 1999
                s2._assay_refill_demand(Path(tmp), Path(tmp), spool, gaps, flanks, {}, {}, 'mm2', 1, bundle, cache)
            self.assertEqual(stream.call_count, 2)
            self.assertEqual([f['object_id'] for f in stream.call_args.kwargs['gap_flanks']], ['second2'])
            self.assertEqual(bundle['flank_trims']['first1'], bundle['flank_trims']['second1'])

    @unittest.skipUnless(shutil.which('minimap2'), 'synthetic chimera panel')
    def test_auto_chimera_certificate_cache_binds_reads_proposals_and_all_pafs(self):
        from server.tests.test_q0_chimera_assay import EndToEndMinimap2AndCLITests, _sample_reads
        from server.tools.lgz_core import q0_chimera_assay as q0
        fixture = EndToEndMinimap2AndCLITests()
        with tempfile.TemporaryDirectory() as tmp:
            root, refs, _ = fixture._build_two_chr_workspace(tmp, chr_len=300000)
            read = _sample_reads(refs, fixture._true_misjoin_intervals(150000, overlap_bp=2000, n=8),
                                 Path(tmp) / 'hifi.fa', gzip_output=False)
            cache = root / 'metadata/_cached_read_breakpoints_cert.json'
            config = q0.ChimeraConfig(min_arm_bp=100000, min_subblock_bp=50000,
                witness_ref_tol_bp=50000, min_witness_arm_bp=20000, shared_ref_tol_bp=50000, min_shared_arm_bp=20000)
            plan = q0.analyze_workspace_pafs(root, config=config)

            def generate():
                digests = q0.cached_qc_read_hashes(cache, [read]) or {read: q0.sha256_file(read)}
                return q0.generate_q0_breakpoints_certificate(root, [read], cache_path=cache, preset='map-hifi',
                    threads=1, work_dir=Path(tmp) / 'work', chimera_config=config, precomputed_stage12=plan,
                    library_hashes=digests, short_circuit_no_opposing=True)

            with patch.object(q0, 'strict_verify', return_value=False), \
                    patch.object(q0, 'stream_hash_and_align_library', wraps=q0.stream_hash_and_align_library) as stream:
                cert, report = generate()
                self.assertTrue(cert['junctions'])
                self.assertEqual(q0.cached_qc_read_hashes(cache, [read]), {read: q0.sha256_file(read)})
                warm, warm_report = generate()
                self.assertEqual(cert, warm)
                self.assertEqual(report['assay_diagnostics'], warm_report['assay_diagnostics'])
                self.assertEqual(stream.call_count, 1)
                st = read.stat()
                os.utime(read, ns=(st.st_atime_ns, st.st_mtime_ns+1000000000))
                self.assertEqual(q0.cached_qc_read_hashes(cache, [read]), {})
                generate()
                self.assertEqual(stream.call_count, 2)
                with read.open('a') as f:
                    f.write('>short\nACGT\n')
                os.utime(read, ns=(st.st_atime_ns, st.st_mtime_ns+1000000000))
                generate()
                self.assertEqual(stream.call_count, 3)
                paf = root / 'runs/DS2_verkko_vs_ref/result.paf'
                paf.write_text(paf.read_text().replace('\n', '\tzz:Z:changed\n', 1))
                generate()
                self.assertEqual(stream.call_count, 4)
                from dataclasses import replace
                entry = plan['assessments'][0]
                plan['assessments'][0] = replace(entry, candidate_method='changed')
                generate()
                self.assertEqual(stream.call_count, 5)
                cache.write_text('{invalid')
                generate()
                self.assertEqual(stream.call_count, 6)
                with patch.object(q0, 'strict_verify', return_value=True):
                    self.assertEqual(q0.cached_qc_read_hashes(cache, [read]), {})
                    generate()
                    self.assertEqual(stream.call_count, 7)

    def test_refill_spool_promote_preserves_fill_slice(self):
        from lgz_core import step2_engine as s2
        from lgz_core.stage_alignment import materialize_fill

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            members = [{"member_id": "m1", "dataset_name": "D", "contig_name": "c1",
                        "source_start": "1", "source_end": "5000", "orientation": "+", "fasta_record_name": "c1"}]
            fragments = [{"member_id": "m1", "fragment_id": "f1", "fragment_start": "1", "fragment_end": "5000"}]
            spool = s2.RefillSpool(root, members, fragments)
            try:
                gap = {"chr": "chr1", "object_id": "g1", "start0": 1000, "end0": 1100}
                spool.prepare([gap], set(), "round1", None, None)
                row = {
                    "candidate_id": "cand1", "object_id": "g1", "chr": "chr1",
                    "target_start": 1001, "target_end": 1100, "member_id": "m1",
                    "source_dataset": "D", "source_contig": "c1",
                    "source_start": 100, "source_end": 200, "orientation": "+",
                    "trim_left": 0, "trim_right": 0, "fill_length": 101,
                    "identity": 0.99, "aligned_length": 2000, "mapq": 60,
                    "left_paf_line": 1, "right_paf_line": 2,
                    "_fill_slice": ("c1", 99, 200, "+"),
                }
                spool.add(row)
                row["outcome"] = "candidate"
                row["reason"] = "passed_refill_flank_pair"
                spool.promote(row)
                stored = list(spool.rows("g1"))
                self.assertEqual(len(stored), 1)
                self.assertEqual(stored[0]["_fill_slice"], ["c1", 99, 200, "+"])
                materialize_fill(stored[0], {"c1": "A" * 5000})
                self.assertEqual(len(stored[0]["fill_sequence"]), 101)
            finally:
                spool.close()

    def test_reads_splice_proof_producer_validator_parity_on_foreign_insert(self):
        from unittest.mock import patch
        from lgz_core.donor_assignment_policy import Decision
        from lgz_core.reference_locality import IntervalDecision
        from lgz_core.contract.validator import _replay_donor_decision

        doc = {
            "schema": "donor_assignment_policy_v1",
            "axes": ["chr1"],
            "sources": [{"dataset": "D", "contig": "c1", "seq_length": 50000,
                         "targets": [{"target": "chr1", "support_bp": 40000, "orientation": "+", "provenance": "ref_alignment"}]}],
        }
        same_axis = IntervalDecision("needs_proof", "same_axis_overlap_without_proof", "single_chr_split", True)

        class FakeLocality:
            def authorize_donor_interval(self, ds, q, lo, hi, target, role):
                return same_axis

        class FakeLocus:
            def prove(self, candidate, role, paths):
                return None

        assay = {
            "schema": READS_SCHEMA,
            "reads_present": True,
            "splice_support": {"cand1": {"supported": True, "left_span": 5, "right_span": 4, "min_span": 4, "reason": "supported"}},
        }
        policy = LocusAssignmentPolicy(doc, lambda: FakeLocality())
        policy.locus = FakeLocus()
        policy.reads_assay = assay

        # When insert_screen rejects as exclusive_foreign_insert, producer drops proof -> same_axis_overlap_without_proof,
        # matching validator replay with proof=None; and validator rejects tampered reads_splice_proof!
        cand = {
            "candidate_id": "cand1", "chr": "chr1", "source_dataset": "D", "source_contig": "c1",
            "source_start": 1000, "source_end": 5000, "orientation": "+", "outcome": "candidate",
        }
        with patch("lgz_core.splice_proof.insert_screen", return_value=None):
            reason = policy.check(cand, "addition")
            self.assertEqual(reason, "same_axis_overlap_without_proof")
            self.assertEqual(cand["assignment_decision"]["reason"], "same_axis_overlap_without_proof")
            # Validator replays with proof=None cleanly
            _replay_donor_decision(cand, policy.profiles[("D", "c1")], same_axis, None, policy.locus, self.assertTrue)
            # Tampered bundle claiming reads_splice_proof MUST fail validator replay!
            tampered = dict(cand, assignment_decision={**cand["assignment_decision"], "status": "allowed", "reason": "reads_splice_proof"})
            proof = reads_splice_proof(assay, probe_id="cand1", target_chr="chr1")
            with self.assertRaises(AssertionError):
                _replay_donor_decision(tampered, policy.profiles[("D", "c1")], same_axis, proof, policy.locus, self.assertTrue)

        # When insert_screen passes, producer and validator both allow with reads_splice_proof
        with patch("lgz_core.splice_proof.insert_screen", return_value={"interval": [999, 5000], "target": "chr1", "exclusive_foreign_bp": 0}):
            reason = policy.check(cand, "addition")
            self.assertIsNone(reason)
            self.assertEqual(cand["assignment_decision"]["reason"], "reads_splice_proof")
            proof = reads_splice_proof(assay, probe_id="cand1", target_chr="chr1")
            _replay_donor_decision(cand, policy.profiles[("D", "c1")], same_axis, proof, policy.locus, self.assertTrue)

    def test_verified_overhang_trim_refinement_admission(self):
        row_ok = {
            "flank_trim_proof": {"L": {"trim": 450, "authority": "reads"}},
        }
        self.assertTrue(_verified_overhang_trim(row_ok, "L", 450))
        self.assertFalse(_verified_overhang_trim(row_ok, "L", 451))
        self.assertFalse(_verified_overhang_trim(row_ok, "R", 450))
        self.assertFalse(_verified_overhang_trim({}, "L", 450))

    def test_telomere_admission_aligned_gates(self):
        bindings = [
            {"original_id": "m1/1/ccs", "input_sha256": "a" * 64},
            {"original_id": "m2/2/ccs", "input_sha256": "b" * 64},
        ]
        self.assertTrue(strong_anchor({
            "anchor_identity": 0.955,
            "anchor_aligned_bp": 3500,
            "proximal_clip_bp": 100,
            "bindings": bindings,
        }))
        self.assertFalse(strong_anchor({
            "anchor_identity": 0.949,
            "anchor_aligned_bp": 3500,
            "proximal_clip_bp": 100,
            "bindings": bindings,
        }))
        parent = FakeSeqParent(b"A" * 1000 + b"C" * 5000)
        ext = b"G" * 1000 + b"T" * 500  # non-homologous 500 bp overhang
        self.assertFalse(conserved_tip(parent, "chr1", 6000, "L", 500, ext))
        self.assertTrue(conserved_tip(parent, "chr1", 6000, "L", 500, ext, {
            "tip_trim_bp": 500,
            "support_tier": "multi_molecule",
            "bindings": bindings,
        }))
        # Single molecule must NOT unlock non-homologous overhang trim
        self.assertFalse(conserved_tip(parent, "chr1", 6000, "L", 500, ext, {
            "tip_trim_bp": 500,
            "support_tier": "multi_molecule",
            "bindings": [bindings[0]],
        }))


if __name__ == "__main__":
    unittest.main()
