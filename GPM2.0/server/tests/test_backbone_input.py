import gzip
import hashlib
import io
import tempfile
import unittest
from pathlib import Path

from backbone_gap_policy import spans
from backbone_input import scan


class Input(unittest.TestCase):
    def test_wrapped_mixed_case_order_and_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mixed.fa.gz"
            seq = "n" * 100 + "aRn" + "G" + "N" * 99 + "C" + "n" * 137
            path.write_bytes(
                gzip.compress(
                    (
                        ">z desc\r\n"
                        + seq[:14]
                        + "\r\n"
                        + seq[14:]
                        + "\r\n>A\r\nacgt\n"
                    ).encode()
                )
            )
            out = io.BytesIO()
            rows = scan(path, out)
            self.assertEqual([r["id"] for r in rows], ["z", "A"])
            self.assertEqual(
                rows[0]["sha256"], hashlib.sha256(seq.upper().encode()).hexdigest()
            )
            self.assertNotIn(b"desc", out.getvalue())
            self.assertEqual(
                list(spans(seq)),
                [("gap", 0, 100), ("source", 100, 204), ("gap", 204, 341)],
            )

    def test_invalid_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x"
            for data in (
                "",
                "A\n",
                ">z\nNn",
                ">z\n",
                ">../x\nA",
                ">con\nC",
                ">x\nAC\n>X\nT",
                ">a\nA*",
                ">\nA",
                ">a.\nC",
            ):
                with self.subTest(data=data), self.assertRaises(ValueError):
                    path.write_text(data)
                    scan(path)

    def test_chunk_seam(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "long"
            seq = b"A" * ((1 << 20) - 40) + b"N" * 101
            path.write_bytes(b">A\n" + seq)
            out = io.BytesIO()
            rows = scan(path, out)
            self.assertEqual(rows[0]["length"], len(seq))
            self.assertEqual(b"".join(out.getvalue().splitlines()[1:]), seq)
