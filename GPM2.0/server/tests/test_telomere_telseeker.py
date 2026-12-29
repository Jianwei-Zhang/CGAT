import hashlib
import json
from pathlib import Path

from telomere_fixture import BODY, TRACT, RULES, Case
from telomere_admission import admit
from telomere_batch import materialize
from telomere_path import Genome
from telomere_telseeker import _assembled_telomere_reads, _tandem_certificate, collect_evidence


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sign(payload: dict) -> dict:
    body = dict(payload)
    body["payload_sha256"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()
    return body


class TelSeekerAssembledSupportTests(Case):
    def test_left_tandem_plan_binds_one_based_cut_and_retained_suffix(self):
        trim, core = 10329, b'GTAC' * 4000
        seed, linker = b'C' * trim + core, TRACT + core
        conn = dict(tandem_plan=dict(tip_trim_bp=trim), alignment=dict(s1=trim+1, ref_len=len(seed)))
        self.assertEqual(_tandem_certificate(conn, seed, linker, 'L')['extension'], TRACT)
        conn['alignment']['s1'] = trim
        with self.assertRaisesRegex(ValueError, 'contradicts alignment'):
            _tandem_certificate(conn, seed, linker, 'L')
        del conn['alignment']['s1']
        with self.assertRaisesRegex(ValueError, 'contradicts alignment'):
            _tandem_certificate(conn, seed, linker, 'L')
        conn['alignment'] = dict(s1=trim + 1, ref_len=len(seed) - 1)
        with self.assertRaisesRegex(ValueError, 'contradicts alignment'):
            _tandem_certificate(conn, seed, linker, 'L')
        del conn['tandem_plan']['tip_trim_bp']
        self.assertNotIn('tip_trim_bp', _tandem_certificate(conn, seed, linker, 'L'))

    def test_tandem_seed_is_not_the_trim_and_materialization_preserves_parent(self):
        native, _ = self._build_native('tandem', conn_supporting=[])
        end = native / 'part2.chr.end.job/chr.R'
        part3 = native / 'part3.integration.results'
        trim = 10329
        core, tail, graft = b'ACGT' * 4000, b'C' * trim, b'TTAGGG' * 327
        parent = self.genome('tandem-parent', BODY + core + tail)
        (end / 'seed.fa').write_bytes(b'>seed\n' + core + tail + b'\n')
        linker = end / 'linker.fa'
        linker.write_bytes(b'>linker\n' + core + graft + b'\n')
        (part3 / 'final.genome.fa').write_bytes(b'>chr\n' + BODY + core + graft + b'\n')
        (part3 / 'check_part2_jobs.csv').write_text(
            'Chr_end,Extended,Connected_read,Round_num,Connection_type,Support_tier\n'
            'chr.R,yes,r1,0,isolated_tandem_replacement,multi_molecule\n')
        conn = dict(method='isolated_tandem_replacement', read_id='r1', supporting_read_ids=['r1', 'r2'],
                    support_tier='multi_molecule', linker_file=str(linker), tip_trim_bp=trim,
                    alignment=dict(e1=len(core), ref_len=len(core) + trim, len1=13100, len2=13000, identity=99.3),
                    tandem_plan=dict(tip_trim_bp=trim, unique_probes=[f'probe{i}' for i in range(11)]))

        def collect():
            (end / 'direct.check/telomere-check.json').write_text(json.dumps(_sign(
                dict(schema='telomere-check-v1', connection=conn, connection_info=conn, files={}))))
            path, _, evidence = collect_evidence(native, parent, ['chr.R'])
            c = evidence['chr.R']
            c['bindings'] = [dict(original_id=r, input_sha256='a' * 64) for r in c['reads']]
            with Genome(path, self.dir) as candidate:
                return c, admit(parent, candidate, evidence, ['chr.R'], RULES)

        cert, (rows, adds) = collect()
        self.assertEqual((cert['trim'], cert['tip_trim_bp'], cert['unique_probe_count']), (trim, trim, 11))
        self.assertEqual((cert['anchor_aligned_bp'], cert['anchor_identity']), (13000, 0.993))
        self.assertEqual(cert['net'], len(graft) - trim)
        self.assertLess(cert['net'], 0)
        self.assertEqual(adds, {'chr.R': graft})
        output = self.dir / 'output'
        lineage = dict(parent_id='lgz', assembly_sha256=_sha256_bytes(parent.path.read_bytes()))
        desc = materialize(output, self.dir / 'patch/patches.fa', parent, lineage, 'tel-lgz-degap',
                           adds, rows, RULES, [], {}, '1' * 32)
        self.assertEqual(desc['chr.R']['length'], len(graft))
        self.assertEqual(b''.join((output / 'assembly.fa').read_bytes().splitlines()[1:]), BODY + core + tail + graft)
        # Positive-growth tandem replacement (graft > tip_trim_bp) also preserves parent and grafts full novel tail.
        long_graft = b'AGTC' * 2700 + b'TTAGGG' * 367
        linker.write_bytes(b'>linker\n' + core + long_graft + b'\n')
        (part3 / 'final.genome.fa').write_bytes(b'>chr\n' + BODY + core + long_graft + b'\n')
        cert_pos, (rows_pos, adds_pos) = collect()
        self.assertEqual(cert_pos['net'], len(long_graft) - trim)
        self.assertGreater(cert_pos['net'], 0)
        self.assertEqual(adds_pos, {'chr.R': long_graft})
        self.assertEqual(rows_pos['chr.R']['accepted_delta_bp'], len(long_graft))
        linker.write_bytes(b'>linker\n' + core + graft + b'\n')
        (part3 / 'final.genome.fa').write_bytes(b'>chr\n' + BODY + core + graft + b'\n')
        conn['supporting_read_ids'] = ['r2']
        self.assertFalse(collect()[1][1])
        conn['supporting_read_ids'] = ['r1', 'r2']
        conn['tandem_plan']['unique_probes'] = ['x'] * 11
        self.assertFalse(collect()[1][1])
        del conn['tandem_plan']['unique_probes']
        self.assertFalse(collect()[1][1])
        linker.write_bytes(b'>linker\nT' + core[1:] + graft + b'\n')
        with self.assertRaisesRegex(ValueError, 'retained seed'):
            collect()

    def _build_native(
        self,
        name: str,
        *,
        conn_supporting=(),
        round_used_reads=(),
        round_terminal_reason="assembled_telomere_reached",
        mismatch_round_sha=False,
    ):
        root = self.dir / name
        native = root / "native"
        end = native / "part2.chr.end.job" / "chr.R"
        direct_dir = end / "direct.check"
        ext_dir = end / "extension"
        round_dir = ext_dir / "attempts" / "0" / "2"
        asm_dir = round_dir / "assembly"
        conn_dir = round_dir / "telomere" / "connection_check"
        part3 = native / "part3.integration.results"
        for d in (direct_dir, asm_dir, conn_dir, part3):
            d.mkdir(parents=True, exist_ok=True)

        parent = self.genome(name + "_parent", BODY)
        seed_seq = BODY[-200:]
        linker_seq = seed_seq + TRACT
        seed_fa = end / "seed.fa"
        seed_fa.write_bytes(b">seed\n" + seed_seq + b"\n")
        linker_fa = end / "linker.fa"
        linker_fa.write_bytes(b">linker\n" + linker_seq + b"\n")
        round_linker = conn_dir / "round2.linker.fa"
        round_linker.write_bytes(linker_fa.read_bytes())
        out_fa = asm_dir / "outputExtensionSequence.fasta"
        out_fa.write_bytes(linker_fa.read_bytes())

        final_genome = part3 / "final.genome.fa"
        final_genome.write_bytes(b">chr\n" + BODY + TRACT + b"\n")

        (end / "linker.info").write_text(
            "Chromosome End: chr.R\n"
            "Connection Method: assembled_telomere\n"
            "Connected Read: assembled_telomere\n"
        )
        (part3 / "check_part2_jobs.csv").write_text(
            "Chr_end,Extended,Connected_read,Round_num,Connection_type,Support_tier\n"
            "chr.R,yes,assembled_telomere,2,assembled_telomere,NA\n"
        )
        direct_receipt = _sign({"schema": "telomere-check-v1", "connection": None, "files": {}})
        (direct_dir / "telomere-check.json").write_text(json.dumps(direct_receipt))

        linker_sha = _sha256_bytes(linker_fa.read_bytes())
        round_result = {
            "terminal_reason": round_terminal_reason,
            "used_reads": list(round_used_reads),
            "version": {
                "number": 2,
                "path": str(out_fa),
                "sha256": ("0" * 64) if mismatch_round_sha else linker_sha,
            },
        }
        round_json = round_dir / "result.json"
        round_json.write_text(json.dumps(round_result))

        fam_payload = _sign(
            {
                "schema": "telomere-family-result-v1",
                "result": {
                    "chr_end": "chr.R",
                    "success": True,
                    "connection_info": {
                        "success": True,
                        "method": "assembled_telomere",
                        "read_id": "assembled_telomere",
                        "linker_file": str(round_linker),
                        "supporting_read_ids": list(conn_supporting),
                    },
                },
                "artifacts": {
                    str(round_json.resolve()): _sha256_bytes(round_json.read_bytes()),
                    str(out_fa.resolve()): _sha256_bytes(out_fa.read_bytes()),
                },
            }
        )
        (ext_dir / "telomere-result.json").write_text(json.dumps(fam_payload))
        return native, parent

    def test_assembled_telomere_uses_direct_supporting_read_ids(self):
        native, parent = self._build_native(
            "direct_support",
            conn_supporting=["read_a", "read_b", "assembled_telomere"],
        )
        _, status, evidence = collect_evidence(native, parent, ["chr.R"])
        self.assertEqual(status, "completed")
        self.assertEqual(evidence["chr.R"]["reads"], ["read_a", "read_b"])
        self.assertIn("extension/telomere-result.json", evidence["chr.R"]["evidence_files"])

    def test_assembled_telomere_extracts_verified_sealed_round_used_reads(self):
        native, parent = self._build_native(
            "sealed_round",
            conn_supporting=[],
            round_used_reads=["cgat_r2", "cgat_r1", "cgat_r2"],
        )
        _, status, evidence = collect_evidence(native, parent, ["chr.R"])
        self.assertEqual(status, "completed")
        self.assertEqual(evidence["chr.R"]["reads"], ["cgat_r1", "cgat_r2"])

    def test_assembled_telomere_fails_closed_when_round_reads_empty_or_mismatched(self):
        native_empty, parent_empty = self._build_native(
            "empty_reads",
            conn_supporting=[],
            round_used_reads=[],
        )
        _, _, ev_empty = collect_evidence(native_empty, parent_empty, ["chr.R"])
        self.assertEqual(ev_empty["chr.R"]["reads"], [])

        native_bad, parent_bad = self._build_native(
            "bad_sha",
            conn_supporting=[],
            round_used_reads=["cgat_r1"],
            mismatch_round_sha=True,
        )
        _, _, ev_bad = collect_evidence(native_bad, parent_bad, ["chr.R"])
        self.assertEqual(ev_bad["chr.R"]["reads"], [])
        self.assertEqual(_assembled_telomere_reads(None, "0" * 64), [])

    def test_swapped_connection_linker_file_raises_mismatch(self):
        native, parent = self._build_native(
            "swapped_linker",
            conn_supporting=["read_a"],
        )
        round_linker = (
            native
            / "part2.chr.end.job"
            / "chr.R"
            / "extension"
            / "attempts"
            / "0"
            / "2"
            / "telomere"
            / "connection_check"
            / "round2.linker.fa"
        )
        round_linker.write_bytes(b">linker\n" + b"A" * 200 + b"\n")
        with self.assertRaisesRegex(ValueError, "TelSeeker linker mismatch"):
            collect_evidence(native, parent, ["chr.R"])

    def test_missing_connection_linker_file_withholds_unverified_supporting_reads(self):
        native, parent = self._build_native(
            "missing_linker_field",
            conn_supporting=["read_A"],
            round_used_reads=[],
        )
        fam_path = native / "part2.chr.end.job" / "chr.R" / "extension" / "telomere-result.json"
        fam_payload = json.loads(fam_path.read_text())
        fam_payload["result"]["connection_info"].pop("linker_file", None)
        fam_path.write_text(json.dumps(fam_payload))
        _, status, evidence = collect_evidence(native, parent, ["chr.R"])
        self.assertEqual(status, "completed")
        self.assertEqual(evidence["chr.R"]["reads"], [])

    def test_direct_connection_without_linker_file_withholds_primary_read(self):
        root = self.dir / "direct_no_linker"
        native = root / "native"
        end = native / "part2.chr.end.job" / "chr.R"
        direct_dir = end / "direct.check"
        part3 = native / "part3.integration.results"
        for d in (direct_dir, part3):
            d.mkdir(parents=True, exist_ok=True)
        parent = self.genome("direct_no_linker_parent", BODY)
        seed_seq = BODY[-200:]
        linker_seq = seed_seq + TRACT
        (end / "seed.fa").write_bytes(b">seed\n" + seed_seq + b"\n")
        linker_fa = end / "linker.fa"
        linker_fa.write_bytes(b">linker\n" + linker_seq + b"\n")
        (part3 / "final.genome.fa").write_bytes(b">chr\n" + BODY + TRACT + b"\n")
        (part3 / "check_part2_jobs.csv").write_text(
            "Chr_end,Extended,Connected_read,Round_num,Connection_type,Support_tier\n"
            "chr.R,yes,read_A,0,direct,NA\n"
        )
        # 1. Missing linker_file in direct connection -> read_A MUST NOT be credited
        direct_receipt = _sign({
            "schema": "telomere-check-v1",
            "connection": {"success": True, "method": "direct", "read_id": "read_A"},
            "files": {},
        })
        (direct_dir / "telomere-check.json").write_text(json.dumps(direct_receipt))
        _, status, evidence = collect_evidence(native, parent, ["chr.R"])
        self.assertEqual(status, "completed")
        self.assertEqual(evidence["chr.R"]["reads"], [])

        # 2. Matching linker_file present -> read_A IS credited
        direct_receipt["connection"]["linker_file"] = str(linker_fa)
        (direct_dir / "telomere-check.json").write_text(json.dumps(_sign({k: v for k, v in direct_receipt.items() if k != "payload_sha256"})))
        _, status2, evidence2 = collect_evidence(native, parent, ["chr.R"])
        self.assertEqual(status2, "completed")
        self.assertEqual(evidence2["chr.R"]["reads"], ["read_A"])
