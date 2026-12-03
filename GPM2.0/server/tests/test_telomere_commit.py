from telomere_fixture import Case
from telomere_commit import Transaction, identity, recover
from unittest.mock import patch


class Commit(Case):
    def test_rollback_after_first_rename(self):
        p = self.layout.path("05_final/test")
        p.parent.mkdir(exist_ok=True)
        p.write_text("old")
        new = self.dir / "new"
        new.write_text("new")
        t = Transaction(self.layout, self.lock, "1" * 32)
        t.add("05_final/test", new, identity(p))
        with (
            patch("telomere_commit.layout_and_lock", side_effect=[None, ValueError("fault"), None]),
            self.assertRaises(ValueError),
        ):
            t.commit()
        self.assertEqual(p.read_text(), "old")
        recover(self.layout, self.lock)

    def test_unowned(self):
        p = self.layout.path("05_final/test")
        p.parent.mkdir(exist_ok=True)
        p.write_text("mine")
        new = self.dir / "new"
        new.write_text("different")
        with self.assertRaisesRegex(ValueError, "unowned"):
            Transaction(self.layout, self.lock, "2" * 32).add("05_final/test", new)
