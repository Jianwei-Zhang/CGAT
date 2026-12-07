import tempfile
import unittest
from pathlib import Path

from server.tools.lgz_core.donor_assignment_policy import AssignmentPolicy, AnchorProof, assess_donor, snapshot
from server.tools.lgz_core.q0_sources import Q0EvidenceError


def row(target, bp):
    return dict(
        dataset_name="ds",
        seq_name="x",
        seq_length_bp="100000",
        assigned_chr_name=target,
        support_bp=str(bp),
        orientation_source="ref_alignment",
        source_orientation="+",
    )


class AssignmentTests(unittest.TestCase):
    def decision(self, rows, role="addition", proof=None):
        profile = snapshot(rows, {("ds", "x"): 100000}, ["A", "B"])["sources"][0]
        return assess_donor(profile, target_chr="A", role=role, anchor_proof=proof)

    def test_integer_support_and_role_boundaries(self):
        for role in ("addition", "guide", "terminal_addition"):
            self.assertEqual(self.decision([row("B", 79999)], role).reason, "cross_chr_no_target_locus_proof")
            self.assertEqual(self.decision([row("B", 80000)], role).reason, "assigned_elsewhere_high_support")
            self.assertEqual(self.decision([row("A", 1), row("B", 79999)], role).tier, 0)
            self.assertEqual(self.decision([row("A", 1), row("B", 80000)], role).status, "rejected")
        local = [row("A", 1), row("B", 80000)]
        proof = AnchorProof("A", "two_discriminating_target_flanks_v1", ("x", "y"))
        self.assertEqual(self.decision(local, "addition", proof).status, "allowed")
        self.assertEqual(
            self.decision(local, "terminal_addition", proof).reason,
            "ambiguous_assignment_single_terminal_anchor",
        )
        self.assertEqual(self.decision([]).tier, 2)
        self.assertEqual(self.decision([], "terminal_addition").reason, "unplaced_terminal_anchor_not_unique")

    def test_snapshot_scope_and_canonical_order(self):
        lens = {("ds", "x"): 100000, ("ds", "unplaced"): 1000}
        axes = ["A", "B"]
        rows = [row("B", 10), row("A", 80)]
        policy = AssignmentPolicy(snapshot(rows, lens, axes))
        self.assertEqual(policy.profiles["ds", "unplaced"]["targets"], [])
        self.assertEqual(
            AssignmentPolicy(
                snapshot([dict(row("B", 20), dataset_name="later"), *reversed(rows)], lens, axes)
            ).payload,
            policy.payload,
        )
        for invalid in (
            [*rows, rows[0]],
            [dict(row("B", 10), seq_length_bp=99999)],
            [dict(row("B", 10), seq_name="unknown")],
        ):
            with self.assertRaises(Q0EvidenceError):
                snapshot(invalid, lens, axes)

    def test_terminal_anchor_uses_bound_full_reference_not_window_mapq(self):
        from server.tests.test_q0_admission import dna
        from server.tools.lgz_core.donor_assignment_policy import LocusEvidence
        from server.tools.lgz_core.common import sha256_file

        seq = dna(7000, 411)
        seg = dict(
            dataset_name="ds",
            contig_name="retained",
            source_start=1,
            source_end=7000,
            length=7000,
            segment_kind="source",
            orientation="+",
            evidence_ids=[],
        )
        candidate = dict(
            chr="A",
            source_dataset="ds",
            source_contig="tip",
            extract_source_start=1,
            extract_source_end=7000,
            orientation="+",
            target_end=7000,
            terminal_alignment="candidate\t7000\t3000\t7000\t+\tq2\t7000\t3000\t7000\t4000\t4000\t60\tcg:Z:4000M",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "metadata").mkdir()
            run = root / "runs/ds_vs_ref"
            run.mkdir(parents=True)
            (root / "metadata/reference.tsv").write_text("fasta_relpath\nref.fa\n")
            ref = root / "ref.fa"
            ref.write_text(">A\n" + seq + "\n>B\n" + dna(7000, 412) + "\n")
            cmd = run / "command.sh"
            paf = run / "result.paf"
            rows = [
                f"{q}\t7000\t0\t7000\t+\tA\t7000\t0\t7000\t7000\t7000\t60\tcg:Z:7000M"
                for q in ("tip", "retained")
            ]
            for flag, competitor, eligible in (
                ("--secondary=yes", False, True),
                ("--secondary=no", False, False),
                ("--secondary=yes", True, False),
            ):
                cmd.write_text(f"minimap2 -x asm5 -c {flag} {ref} ds.fa\n")
                paf.write_text(
                    "\n".join(rows + ([rows[0].replace("\tA\t", "\tB\t") + "\ttp:A:S"] if competitor else []))
                    + "\n"
                )
                inputs = [
                    dict(path=p.relative_to(root).as_posix(), sha256=sha256_file(p)) for p in (cmd, paf, ref)
                ]
                provider = LocusEvidence(root, {("ds", "retained"): seq, ("ds", "tip"): seq}, inputs)
                proof = provider.prove(dict(candidate), "terminal_addition", {"A": [seg]})
                self.assertEqual(proof is not None, eligible)
                if proof:
                    self.assertEqual(self.decision([], "terminal_addition", proof).status, "allowed")

    def test_local_then_promoted_and_no_reservation_for_ineligible_source(self):
        from server.tests.test_source_intervals import A,B,authorization,candidate,gap
        from server.tools.lgz_core.repair_common import arbitrate
        auth=authorization(); length=1000
        def assignment(key,target):
            return dict(row(target,length),dataset_name=key.dataset,seq_name=key.contig,seq_length_bp=length)
        def run(rows,start=0):
            auth.assignment_policy=AssignmentPolicy(snapshot(rows,{(k.dataset,k.contig):length for k in (A,B)},['chr1','away']))
            pool=[candidate(k,start=start,end=start+10,name=k.dataset,object_id='one',identity=quality) for k,quality in ((A,.99),(B,1.0))]
            return {r['source_dataset']:r for r in arbitrate(pool,[],source_guard=auth.frame({'chr1':[gap(300)]},'D0','q1'))}
        results=run([assignment(A,'chr1')]); self.assertEqual(results[A.dataset]['outcome'],'accepted')
        results=run([assignment(B,'away')]); self.assertEqual(results[B.dataset]['reason'],'assigned_elsewhere_high_support')
        self.assertEqual(results[A.dataset]['outcome'],'accepted')
        auth.load_suppression([dict(dataset=A.dataset,contig=A.contig,start=0,end=5)])
        results=run([assignment(A,'chr1')]);self.assertEqual(results[B.dataset]['outcome'],'accepted')

    def test_two_flank_proof_is_about_this_edit_not_an_assignment_label(self):
        from server.tests.test_q0_admission import dna
        from server.tools.lgz_core.donor_assignment_policy import LocusEvidence
        from server.tools.lgz_core.structural_support import paf_fields
        from server.tests.test_source_intervals import segment, A, B
        text=dna(7000,414)
        sources={(k.dataset,k.contig):text for k in (A,B)}
        locus=object.__new__(LocusEvidence); locus.sources=sources; locus.reference={'A':text}
        # Inject already bound full-reference alignments, not a boolean proof.
        locus.alignments=lambda ds,q:[paf_fields(f'{q}\t7000\t0\t7000\t+\tA\t7000\t0\t7000\t7000\t7000\t60\tcg:Z:7000M')]
        locus.secondary_limit=lambda ds:5
        c=dict(chr='A',source_dataset=B.dataset,source_contig=B.contig,source_start=3001,source_end=4000,input_start=3001,input_end=4000,orientation='+')
        proof=locus.prove(c,'guide',{'A':[segment(A,0,7000)]})
        self.assertIsNotNone(proof)
        decision=self.decision([row('A',10),row('B',90000)],'guide',proof)
        self.assertEqual((decision.status,decision.tier),('allowed',1))
        self.assertIsNone(locus.prove(dict(c,input_end=6999),'guide',{'A':[segment(A,0,7000)]}))
