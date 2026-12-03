from telomere_fixture import Case
from telomere_recipes import bind_reads
from refinement_reads import prepare_fasta


class Reads(Case):
    def test_winners_bound_to_original_platform(self):
        from pathlib import Path

        read = self.dir / "ont.fa"
        read.write_text(">original\nACGT\n")
        conv = prepare_fasta([str(read)], self.dir / "cache")
        winner = Path(conv["fasta"]).read_text().splitlines()[0][1:]
        evidence = {"chr.R": {"reads": [winner]}}
        bind_reads(evidence, {"ont": conv})
        row = evidence["chr.R"]["bindings"][0]
        self.assertEqual((row["original_id"], row["platform"]), ("original", "ont"))
        with self.assertRaisesRegex(ValueError, "unbound"):
            bind_reads({"chr.R": {"reads": ["fake"]}}, {"ont": conv})
