from telomere_fixture import Case, BODY, TRACT, SUPPORT, RULES
from telomere_admission import admit, strong_anchor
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
            for t, related, ok in [(100, False, True), (101, False, False), (2000, True, True),
                                   (5000, True, True), (5001, True, False)]:
                with self.subTest(side=side, trim=t, related=related):
                    tip = body[:t] if side == "L" else body[-t:]
                    changed = tip.translate(bytes.maketrans(b"ACGT", b"TGCA"))
                    graft = changed[:10] + tip[10:] if related else changed
                    seq = TRACT + graft + body[t:] if side == "L" else body[:-t] + graft + TRACT
                    key = "chr." + side
                    native = self.genome(key + str(t), seq)
                    cert = {key: dict(net=len(TRACT), trim=t, proximal_clip_bp=t if ok else 0, **SUPPORT)}
                    rows, adds = admit(base, native, cert, [key], RULES)
                    self.assertEqual(adds, {key: TRACT} if ok else {})
                    if not ok:
                        self.assertEqual(rows[key]["reason"], "rejected_terminal_replacement")

    def test_tandem_certificate_and_signed_native_growth(self):
        bindings = [dict(original_id=m, input_sha256='a' * 64) for m in ('movie/1/ccs', 'movie/2/ccs')]
        core = b'ACGA' * 4000 + b'TGC'
        for side in 'LR':
            key = 'chr.' + side
            for trim, length in ((10329, 1962), (25000, 1962), (25001, 1962), (10329, 11000), (10329, 10329)):
                with self.subTest(side=side, trim=trim, length=length):
                    tip = b'C' * trim
                    ext = (b'TTAGGG' * (length // 6 + 1))[:length]
                    def graft(seq):
                        return seq + core if side == 'L' else core + seq
                    parent = self.genome('parent', graft(tip))
                    native = self.genome('native', graft(ext))
                    cert = dict(method='isolated_tandem_replacement', trim=trim, tip_trim_bp=trim,
                                net=length-trim, extension=ext, unique_probe_count=11,
                                anchor_aligned_bp=13000, anchor_identity=0.993, mapping_quality=0,
                                proximal_clip_bp=10329, support_tier='multi_molecule', bindings=bindings)
                    rows, adds = admit(parent, native, {key: cert}, [key], RULES)
                    if trim > 25000:
                        self.assertFalse(adds)
                        self.assertFalse(strong_anchor(cert))
                        continue
                    self.assertEqual(adds, {key: ext})
                    self.assertTrue(strong_anchor(cert))
                    self.assertTrue(rows[key]['after']['present'])
                    self.assertEqual(rows[key]['native_delta_bp'], length - trim)
                    self.assertEqual(rows[key]['accepted_delta_bp'], length)
                    for change in (dict(unique_probe_count=4), dict(unique_probe_count=None),
                                   dict(bindings=bindings[:1]), dict(support_tier='single_molecule_best'),
                                   dict(bindings=[bindings[0], dict(bindings[1], original_id='movie/1/0_123')]),
                                   dict(anchor_identity=0.979), dict(anchor_aligned_bp=9999),
                                   dict(tip_trim_bp=trim-1), dict(proximal_clip_bp=25001),
                                   dict(method='ordinary')):
                        bad = {**cert, **change}
                        self.assertFalse(strong_anchor(bad), change)
                        # A high MAPQ cannot waive any of the tandem checks either.
                        bad['mapping_quality'] = 60
                        self.assertFalse(admit(parent, native, {key: bad}, [key], RULES)[1], change)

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
