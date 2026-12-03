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

    def test_replacements(self):
        for t in [4, 30]:
            a = self.genome("a", BODY)
            b = self.genome("b", TRACT + BODY[:-t] + b"N" * t + TRACT)
            cert = {
                "chr.L": dict(net=len(TRACT), **SUPPORT),
                "chr.R": dict(net=len(TRACT), trim=t, **SUPPORT),
            }
            rows, adds = admit(a, b, cert, list(cert), RULES)
            self.assertEqual(set(adds), {"chr.L"})
            self.assertEqual(rows["chr.R"]["reason"], "rejected_terminal_replacement")
            b = self.genome("b1", BODY + TRACT)
            self.assertEqual(admit(a, b, {"chr.R": cert["chr.R"]}, ["chr.R"], RULES)[1], {"chr.R": TRACT})

    def test_short_coupled_and_absent_support(self):
        a = self.genome("a", b"ACGT")
        b = self.genome("b", TRACT + b"ACGT")
        for support, reason in [({}, "unverified_read_support"), (SUPPORT, "coupled_terminal_windows")]:
            rows, adds = admit(a, b, {"chr.L": dict(net=len(TRACT), **support)}, ["chr.L"], RULES)
            self.assertFalse(adds)
            self.assertEqual(rows["chr.L"]["reason"], reason)
