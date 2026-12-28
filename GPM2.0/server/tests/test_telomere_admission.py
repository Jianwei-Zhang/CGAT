from telomere_fixture import Case, BODY, TRACT, SUPPORT, RULES
from telomere_admission import admit
from telomere_path import write_assembly


class Admission(Case):
    def test_negative_and_positive_opposite(self):
        base = self.genome("a", BODY)
        other = self.genome("b", b"C" * 150941 + BODY.upper() + TRACT)
        rows, adds = admit(
            base,
            other,
            {"chr.L": dict(net=150941, **SUPPORT), "chr.R": dict(net=len(TRACT), **SUPPORT)},
            ["chr.L", "chr.R"],
            RULES,
        )
        self.assertEqual(rows["chr.L"]["reason"], "no_new_terminal_signal")
        self.assertEqual(adds, {"chr.R": TRACT})
        out = self.dir / "out"
        write_assembly(base, adds, out)
        self.assertIn(BODY, out.read_bytes())

    def test_reject_body_snp_even_with_motif(self):
        a = self.genome("a", BODY)
        b = self.genome("b", TRACT + BODY[:200] + b"N" + BODY[201:])
        with self.assertRaisesRegex(ValueError, "interior"):
            admit(a, b, {"chr.L": dict(net=len(TRACT), **SUPPORT)}, ["chr.L"], RULES)

    def test_bounded_replacement_preserves_parent_on_both_sides(self):
        import random
        body = bytes(random.Random(12).choices(b"ACGT", k=12000))
        base = self.genome("base", body)
        for side in "LR":
            for t, related, ok in [(100, False, True), (101, False, False), (5000, True, True), (5001, True, False)]:
                with self.subTest(side=side, trim=t, related=related):
                    tip = body[:t] if side == "L" else body[-t:]
                    changed = tip.translate(bytes.maketrans(b"ACGT", b"TGCA"))
                    graft = changed[:10] + tip[10:] if related else changed
                    seq = TRACT + graft + body[t:] if side == "L" else body[:-t] + graft + TRACT
                    key = "chr." + side
                    native = self.genome(key + str(t), seq)
                    cert = {key: dict(net=len(TRACT), trim=t, **SUPPORT)}
                    rows, adds = admit(base, native, cert, [key], RULES)
                    self.assertEqual(adds, {key: TRACT} if ok else {})
                    if not ok:
                        self.assertEqual(rows[key]["reason"], "rejected_terminal_replacement")

    def test_low_mapq_needs_concordant_anchor_support_and_new_signal(self):
        base = self.genome("base", BODY)
        native = self.genome("native", BODY + TRACT)
        strong = dict(net=len(TRACT), mapping_quality=0, proximal_clip_bp=5000,
                      anchor_identity=0.95, anchor_aligned_bp=3000, **SUPPORT)
        def check(candidate=native, **changes):
            return admit(base, candidate, {"chr.R": {**strong, **changes}}, ["chr.R"], RULES)[1]
        self.assertEqual(check(), {"chr.R": TRACT})
        self.assertFalse(check(anchor_identity=0.949))
        self.assertFalse(check(anchor_aligned_bp=2999))
        self.assertFalse(check(proximal_clip_bp=None))
        self.assertFalse(check(bindings=[]))
        self.assertFalse(check(bindings=[{}]))
        self.assertFalse(check(support_tier="multi_molecule"))
        self.assertFalse(check(self.genome("absent", BODY + b"A" * len(TRACT))))

    def test_short_coupled_and_absent_support(self):
        a = self.genome("a", b"ACGT")
        b = self.genome("b", TRACT + b"ACGT")
        for support, reason in [({}, "unverified_read_support"), (SUPPORT, "coupled_terminal_windows")]:
            rows, adds = admit(a, b, {"chr.L": dict(net=len(TRACT), **support)}, ["chr.L"], RULES)
            self.assertFalse(adds)
            self.assertEqual(rows["chr.L"]["reason"], reason)

    def test_reject_unanchored_low_mapq_and_large_proximal_clip(self):
        base = self.genome("a", BODY)
        other = self.genome("b", BODY + TRACT)

        # Multi-mapping read trapped in shared subtelomeric repeat (MQ=1, proximal clip=1314) -> rejected
        rows, adds = admit(
            base,
            other,
            {"chr.R": dict(net=len(TRACT), mapping_quality=1, proximal_clip_bp=1314, **SUPPORT)},
            ["chr.R"],
            RULES,
        )
        self.assertFalse(adds)
        self.assertEqual(rows["chr.R"]["decision"], "rejected")
        self.assertEqual(rows["chr.R"]["reason"], "unanchored_low_mapq")

        # High MAPQ but large proximal soft-clip (>5000 bp) -> rejected
        rows, adds = admit(
            base,
            other,
            {"chr.R": dict(net=len(TRACT), mapping_quality=60, proximal_clip_bp=5001, **SUPPORT)},
            ["chr.R"],
            RULES,
        )
        self.assertFalse(adds)
        self.assertEqual(rows["chr.R"]["decision"], "rejected")
        self.assertEqual(rows["chr.R"]["reason"], "unanchored_proximal_clip")

        # Uniquely anchored read with small proximal clip (and exact boundary MQ=20, clip=5000) -> accepted
        for mq, clip in ((60, 39), (56, 11), (20, 5000)):
            rows, adds = admit(
                base,
                other,
                {"chr.R": dict(net=len(TRACT), mapping_quality=mq, proximal_clip_bp=clip, **SUPPORT)},
                ["chr.R"],
                RULES,
            )
            self.assertEqual(adds, {"chr.R": TRACT})
            self.assertEqual(rows["chr.R"]["decision"], "accepted")
            self.assertEqual(rows["chr.R"]["reason"], "verified_terminal_addition")
