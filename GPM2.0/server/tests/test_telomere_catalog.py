from telomere_fixture import Case
from telomere_catalog import valid_key, catalog_rows


class Catalog(Case):
    def test_no_magic_prefix(self):
        self.assertTrue(valid_key("tel-degap-teloclip"))
        self.assertTrue(valid_key("tel-degap-degap"))
        self.assertTrue(valid_key("tel-lgz-telseeker"))  # previously published FASTA
        self.assertFalse(valid_key("tel-degap-../teloclip"))
        self.assertEqual(catalog_rows(self.layout), [])
