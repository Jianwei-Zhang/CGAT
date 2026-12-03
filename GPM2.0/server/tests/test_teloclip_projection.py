from telomere_fixture import Case
from telomere_teloclip import TeloclipProjection, HEADER


class Projection(Case):
    def test_mismatched_trim_geometry(self):
        stats = self.dir / "extend"
        stats.write_text(
            "| Contigs extended | 1 |\n## Extensions Applied\n|"
            + "|".join(HEADER)
            + "|\n|---|\n|chr|2000|2030|0|30|30|-|read|-|4|\n"
        )
        over = self.dir / "over"
        cols = (
            "contig end read contig_length aln_start aln_end gap_from_end clip_length overhang_length".split()
        )
        over.write_text("\t".join(cols) + "\nchr\tR\tread\t2000\t100\t1996\t4\t34\t30\n")
        result = TeloclipProjection(stats, over)
        self.assertIn(("chr", "R", "read", 2000, 4, 34, 30), result.geometry)
        over.write_text(over.read_text().replace("1996", "1995"))
        with self.assertRaisesRegex(ValueError, "coordinates"):
            TeloclipProjection(stats, over)
