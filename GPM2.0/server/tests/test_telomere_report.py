from telomere_fixture import Case
from refine_report import automatic_overview_digest, _with_manual_section
from telomere_report import overlay, strip_block


class Sections(Case):
    def test_manual_and_tel_independent_of_gap_hash(self):
        p = self.dir / "report"
        html = "<main>base\n</main>"
        p.write_text(html)
        old = automatic_overview_digest(p)
        value = overlay(_with_manual_section(html, "m"), "a" * 32)
        p.write_text(value)
        self.assertEqual(automatic_overview_digest(p), old)
        self.assertEqual(overlay(value, "a" * 32), value)
        with self.assertRaises(ValueError):
            strip_block(value.replace("END -->", "corrupt -->"))
