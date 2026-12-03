import zipfile
from telomere_fixture import Case
from telomere_delivery import verify, encode


class Delivery(Case):
    def test_reject_traversal_before_extraction(self):
        p = self.dir / "bad.zip"
        with zipfile.ZipFile(p, "x") as z:
            z.writestr("../escape", b"")
            z.writestr(
                "manifest.json",
                encode(
                    {
                        "schema": "cgat.telomere-server-delivery.v1",
                        "members": {"../escape": "1" * 64},
                        "variants": {},
                    }
                ),
            )
        with self.assertRaisesRegex(ValueError, "unsafe"):
            verify(p)
