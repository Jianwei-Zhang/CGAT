"""Small conversion/cache cases; no real long-read dataset conversion."""
import csv
import gzip
import io
from pathlib import Path
import tempfile
import unittest
from server.tools.refinement_reads import ToolError, prepare_fasta, read_records
from server.tools.refinement_recipes import quartet_inputs


class RefinementReadsTests(unittest.TestCase):
    def test_quartet_parts_preserve_records_and_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / 'input.fa'
            raw.write_text('>a\nAAAA\n>b\nCCCCCCCCCCCCCCCC\n>c\nGGG\n')
            fasta = Path(prepare_fasta([raw], root / 'cache')['fasta'])
            self.assertEqual(quartet_inputs(fasta), [str(fasta)])
            parts = quartet_inputs(fasta, target_bytes=8)
            self.assertEqual(len(parts), 3)
            self.assertTrue(all(Path(p).read_bytes().startswith(b'>') for p in parts))
            self.assertEqual(b''.join(Path(p).read_bytes() for p in parts), fasta.read_bytes())
            self.assertEqual(quartet_inputs(fasta, target_bytes=8), parts)

    def test_wrapped_fastq_and_fasta_preserve_sequence_and_duplicate_original_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            a, b = root / "hifi.fastq.gz", root / "ont.fasta"
            with gzip.open(a, "wt") as stream:
                stream.write("@same\nacg\ntn\n+same\nIII\nII\n@same\nTG\n+\nII\n")
            b.write_text(">same\naac\nct\n")
            result = prepare_fasta([str(a), str(b)], root / "cache")
            with Path(result["fasta"]).open() as stream:
                records = list(read_records(stream))
            self.assertEqual([sequence for _, sequence in records], ["ACGTN", "TG", "AACCT"])
            self.assertEqual(len({name for name, _ in records}), 3)
            with gzip.open(Path(result["fasta"]).parent / "read_ids.tsv.gz", "rt") as stream:
                ids = list(csv.DictReader(stream, delimiter="\t"))
            self.assertEqual([row["original_id"] for row in ids], ["same", "same", "same"])
            self.assertEqual(result["reads"], 3)
            self.assertTrue(prepare_fasta([str(a), str(b)], root / "cache")["cache_hit"])

    def test_converted_file_names_cannot_collide_in_quartet_native_tmp(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            a, b = root / "hifi.fq", root / "ont.fa"
            a.write_text("@r\nACG\n+\nIII\n")
            b.write_text(">r\nACG\n")
            first = prepare_fasta([str(a)], root / "cache")
            second = prepare_fasta([str(b)], root / "cache")
            self.assertNotEqual(Path(first["fasta"]).name, Path(second["fasta"]).name)

    def test_input_changes_create_new_conversion_and_tampered_output_is_not_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reads = root / "reads.fa"
            reads.write_text(">r\nAAA\n")
            first = prepare_fasta([str(reads)], root / "cache")
            Path(first["fasta"]).chmod(0o600)  # simulate out-of-band tampering
            Path(first["fasta"]).write_text(">fake\nCCC\n")
            with self.assertRaisesRegex(ToolError, "content changed"):
                prepare_fasta([str(reads)], root / "cache")
            reads.write_text(">r\nTTTT\n")
            second = prepare_fasta([str(reads)], root / "cache")
            self.assertNotEqual(first["fasta"], second["fasta"])

    def test_unicode_original_identifiers_remain_reversible(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reads = root / "reads.fa"
            reads.write_text(">原始读段\nACGT\n", encoding="utf-8")
            result = prepare_fasta([str(reads)], root / "cache")
            fasta = Path(result["fasta"])
            self.assertTrue(Path(str(fasta) + ".fai").is_file())
            with gzip.open(fasta.parent / "read_ids.tsv.gz", "rt", encoding="utf-8") as stream:
                rows = list(csv.DictReader(stream, delimiter="\t"))
            self.assertEqual(rows[0]["original_id"], "原始读段")

    def test_invalid_fastq_is_not_silently_reinterpreted_as_fasta(self):
        for text in ("@r\nACG\n+\nII\n", "@r\nACG\n+different\nIII\n", "@r\nACG\n+\nIIII\n"):
            with self.assertRaises(ToolError):
                list(read_records(io.StringIO(text)))

    def test_binary_fast_path_rejects_bad_quality_empty_seq_and_corrupt_gzip_and_writes_exact_fai(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # Valid mixed gzipped FASTQ (4-line + wrapped) and plain FASTA: verify exact .fai offsets.
            fq = root / "mix.fq.gz"
            with gzip.open(fq, "wb") as stream:
                stream.write(b"@r1 desc\nacgtN\n+\n!~III\n@r2\nAA\nTT\n+r2\nII\nII\n")
            fa = root / "extra.fa"
            fa.write_text(">r3\nGGcc\n", encoding="utf-8")
            res = prepare_fasta([str(fq), str(fa)], root / "cache")
            fasta_path = Path(res["fasta"])
            fai_lines = Path(str(fasta_path) + ".fai").read_text(encoding="ascii").splitlines()
            self.assertEqual(len(fai_lines), 3)
            raw_bytes = fasta_path.read_bytes()
            expected_seqs = [b"ACGTN", b"AATT", b"GGCC"]
            for line, exp in zip(fai_lines, expected_seqs):
                name, length, offset, linebases, linewidth = line.split("\t")
                self.assertEqual(int(length), len(exp))
                self.assertEqual(int(linebases), len(exp))
                self.assertEqual(int(linewidth), len(exp) + 1)
                self.assertEqual(raw_bytes[int(offset) : int(offset) + int(length)], exp)

            # Invalid ASCII quality (<33 or >126) rejected.
            for bad_q in (b"II\x1f", b"II\x7f"):
                bad = root / f"badq_{bad_q[-1]}.fq"
                bad.write_bytes(b"@r\nACG\n+\n" + bad_q + b"\n")
                with self.assertRaisesRegex(ToolError, "quality"):
                    prepare_fasta([str(bad)], root / f"c_badq_{bad_q[-1]}")

            # Empty sequence before '+' rejected.
            empty_seq = root / "empty_seq.fq"
            empty_seq.write_bytes(b"@r\n+\n\n")
            with self.assertRaisesRegex(ToolError, "IUPAC"):
                prepare_fasta([str(empty_seq)], root / "c_empty_seq")

            # Corrupted gzip rejected cleanly.
            corrupt = root / "corrupt.fq.gz"
            corrupt.write_bytes(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xffcorrupt_payload")
            with self.assertRaises(ToolError):
                prepare_fasta([str(corrupt)], root / "c_corrupt")


if __name__ == "__main__":
    unittest.main()
