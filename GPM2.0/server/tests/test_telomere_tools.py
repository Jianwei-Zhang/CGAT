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
                self.assertTrue((Path(__file__).resolve().parents[1] / "tools" / name).is_file())
                self.assertRegex(sha, r"^[0-9a-f]{64}$")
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

    def test_resolve_accepts_legacy_telomere_receipt_with_source_backed_pyc(self):
        import json
        from telomere_tools import resolve

        lock = load_lock()
        d = lock["tools"]["degap"]
        dep_clean = {
            "name": "python",
            "version": "3.11.14",
            "build": "controlled",
            "files_sha256": {"lib/python3.11/_sysconfigdata.py": "a" * 64},
        }
        dep_legacy = {
            **dep_clean,
            "files_sha256": {
                **dep_clean["files_sha256"],
                "lib/python3.11/__pycache__/_sysconfigdata.cpython-311.pyc": "b" * 64,
            },
        }
        mocked = {
            "tools": {"degap": {"revision": d["revision"], "manifest_sha256": d["source"]["sha256"]}},
            "dependencies": {"python": dep_clean},
        }
        prefix = self.dir / "legacy_pyc"
        (prefix / "conda-meta").mkdir(parents=True)
        (prefix / "bin").mkdir()
        binary = prefix / "bin/minimap2"
        binary.touch()
        binary.chmod(0o755)
        with (
            patch.dict("os.environ", PATH=str(prefix / "bin")),
            patch("telomere_tools.validate_runtime", return_value=mocked),
        ):
            installed = resolve("degap", install=True, prefix=prefix, lock=lock)
            receipt_path = prefix / "conda-meta/cgat-telomere-degap.json"
            legacy_saved = {
                **installed,
                "managed": {**installed["managed"], "dependencies": {"python": dep_legacy}},
            }
            receipt_path.write_text(json.dumps(legacy_saved))
            self.assertEqual(resolve("degap", prefix=prefix, lock=lock), installed)
            # Also accept when an older in-memory refinement_tools lacks strip_source_backed_pyc
            # and returns legacy .pyc hashes in actual["managed"].
            mocked_legacy = {
                "tools": {"degap": {"revision": d["revision"], "manifest_sha256": d["source"]["sha256"]}},
                "dependencies": {"python": dep_legacy},
            }
            with patch("telomere_tools.validate_runtime", return_value=mocked_legacy):
                self.assertEqual(resolve("degap", prefix=prefix, lock=lock)["tool"], "degap")
