from telomere_fixture import Case
from telomere_tools import load_lock, PLATFORMS, TOOLS, artifact
from refinement_tools import digest, ToolError
from pathlib import Path
from unittest.mock import patch


class Lock(Case):
    def test_pins_and_adapters(self):
        lock = load_lock()
        self.assertEqual(set(lock["tools"]), set(TOOLS))
        for d in lock["tools"].values():
            for name, sha in d["adapter_files"].items():
                self.assertEqual(digest(Path(__file__).resolve().parents[1] / "tools" / name), sha)
        for w in lock["wheels"].values():
            self.assertEqual(set(w["packages"]), PLATFORMS)

    def test_offline_tamper(self):
        sha = "1" * 64
        (self.dir / sha).write_bytes(b"wrong")
        with patch.dict("os.environ", CGAT_TELOMERE_ARCHIVES=str(self.dir)), self.assertRaises(ToolError):
            artifact({"sha256": sha}, self.dir)

    def test_upgrade_requires_explicit_install_and_preserves_receipt(self):
        import copy
        from telomere_tools import resolve
        from refinement_tools import fingerprint

        lock = load_lock()
        tool = "degap"
        d = lock["tools"][tool]
        mocked = {"tools": {"degap": {"revision": d["revision"], "manifest_sha256": d["source"]["sha256"]}}}
        prefix = self.dir / "p"
        (prefix / "conda-meta").mkdir(parents=True)
        (prefix / "bin").mkdir()
        binary = prefix / "bin/minimap2"
        binary.touch()
        binary.chmod(0o755)
        with (
            patch.dict("os.environ", PATH=str(prefix / "bin")),
            patch("telomere_tools.validate_runtime", return_value=mocked),
        ):
            old = resolve(tool, install=True, prefix=prefix, lock=lock)
            new = copy.deepcopy(lock)
            new["tools"][tool]["recipe"] += "-new"
            with self.assertRaisesRegex(ToolError, "lock changed"):
                resolve(tool, prefix=prefix, lock=new)
            actual = resolve(tool, install=True, prefix=prefix, lock=new)
            self.assertNotEqual(actual, old)
            self.assertTrue(
                (prefix / "share/cgat/telomere/degap/receipts" / (fingerprint(old) + ".json")).is_file()
            )
            self.assertEqual(resolve(tool, prefix=prefix, lock=new), actual)
            self.assertEqual(resolve("telseeker", prefix=prefix, lock=new), actual)
