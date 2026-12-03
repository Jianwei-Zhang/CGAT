from telomere_fixture import Case
from telomere_batch import run
from telomere_config import save
from post_lgz_telomere_refinement import validate_completion


class Batch(Case):
    def test_disabled_without_parent_or_installation(self):
        groups = {"ont": ["/missing"], "hifi": []}
        save(self.layout.root, {"--telomere-tools": [["all"]]}, "first", groups)
        req = save(self.layout.root, {"--telomere-tools": [["none"]]}, "second", groups)
        self.assertEqual(run(self.layout, self.lock, req, 1), 0)
        self.assertTrue(validate_completion(self.layout.root, "second")[0])
        self.assertFalse(self.layout.path("05_final/results.tsv").exists())
