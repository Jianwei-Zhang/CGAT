from telomere_fixture import Case
from telomere_tools import load_lock, PLATFORMS, TOOLS, artifact
from refinement_tools import digest, ToolError
from pathlib import Path
from unittest.mock import patch


class Lock(Case):
    def test_pins_exclude_runtime_adapters(self):
        lock = load_lock()
        self.assertEqual(set(lock["tools"]), set(TOOLS))
        for d in lock["tools"].values():
            self.assertNotIn("adapter_files", d)
            self.assertRegex(d["source"]["sha256"], r"^[0-9a-f]{64}$")
        for w in lock["wheels"].values():
            self.assertEqual(set(w["packages"]), PLATFORMS)

    def test_warm_degap_lookup_uses_stamped_receipt_not_cached_executable_checks(self):
        import json
        import os
        import statistics
        import time
        import refinement_tools as gap
        import telomere_tools as tel

        prefix = self.dir/'runtime'
        meta = prefix/'conda-meta'; meta.mkdir(parents=True)
        (prefix/'bin').mkdir()
        for cmd in ('python', 'samtools', 'minimap2'):
            executable = prefix/'bin'/cmd
            executable.touch(); executable.chmod(0o755)
        lock = gap.load_lock()
        source = lock['tools']['degap']
        deps = {k:{'name': k} for k in gap.TOOL_DEPENDENCIES['degap']}
        deps['python']['files_sha256'] = {f'lib/module{i}.py': 'a'*64 for i in range(6000)}
        managed = dict(schema='cgat.refinement-runtime', schema_version=1, platform=gap.current_platform(),
                       lock_sha256=gap.fingerprint(lock), dependencies=deps,
                       tools={'degap':{k:source[k] for k in ('version','revision','manifest_sha256')}})
        (prefix/gap.RECEIPT).write_text(json.dumps(managed))
        tlock = tel.load_lock()
        expected = dict(schema='cgat.telomere-runtime.v1', tool='degap', platform=gap.current_platform(),
                        lock_sha256=gap.fingerprint(tlock), revision=tlock['tools']['degap']['revision'],
                        files={}, managed=managed)
        receipt = meta/'cgat-telomere-degap.json'
        canonical = gap.fingerprint(expected)
        with patch.dict(os.environ, PATH=str(prefix/'bin'), CGAT_STRICT_VERIFY='0'):
            for tag in (tel._LEGACY_LOCK, expected['lock_sha256']):
                saved = dict(expected, lock_sha256=tag)
                if tag == tel._LEGACY_LOCK:
                    saved['adapter_files'] = {'obsolete.py': 'f'*64}
                receipt.write_text(json.dumps(saved))
                actual = tel.resolve('degap', prefix=prefix)
                self.assertEqual(gap.fingerprint(actual), canonical)
                actual['managed']['dependencies']['python']['files_sha256'].clear()
                with patch.object(tel, '_normalize_telomere_receipt', side_effect=AssertionError('warm normalization')):
                    samples = []
                    for _ in range(31):
                        start = time.perf_counter_ns(); actual = tel.resolve('degap', prefix=prefix)
                        samples.append(time.perf_counter_ns() - start)
                    self.assertEqual(actual, expected)
                ms = statistics.median(samples) / 1e6
                print(f'telomere resolve (6000 entries, legacy={tag == tel._LEGACY_LOCK}): {ms:.3f} ms warm median')
                self.assertLess(ms, 1.)
            (prefix/'bin/samtools').chmod(0o644)
            with self.assertRaisesRegex(ToolError, 'samtools'):
                tel.resolve('degap', prefix=prefix)
            (prefix/'bin/samtools').chmod(0o755)
            with patch.dict(os.environ, CGAT_STRICT_VERIFY='1'), \
                    patch.object(gap, 'collect_receipt', return_value=managed) as audit:
                self.assertEqual(tel.resolve('degap', prefix=prefix), expected)
                audit.assert_called_once()
            # Atomic replacement must miss even if size and mtime are unchanged.
            st = receipt.stat(); other = receipt.with_suffix('.new')
            other.write_text(json.dumps(dict(expected, tool='wrong')))
            self.assertEqual(other.stat().st_size, st.st_size)
            os.utime(other, ns=(st.st_atime_ns, st.st_mtime_ns)); other.replace(receipt)
            with self.assertRaisesRegex(ToolError, 'incompatible'):
                tel.resolve('degap', prefix=prefix)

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

    def test_existing_adapter_pinned_install_is_adopted_without_redownload(self):
        import json
        from telomere_tools import resolve, runtime_path, inventory, _LEGACY_LOCK
        from refinement_tools import current_platform, fingerprint
        lock = load_lock()
        tool = "teloclip"
        prefix = self.dir / "old"
        meta = prefix / "conda-meta"
        meta.mkdir(parents=True)
        (prefix / "bin").mkdir()
        for cmd in ("minimap2", "samtools"):
            binary = prefix / "bin" / cmd
            binary.touch(); binary.chmod(0o755)
        home = prefix / "share/cgat/telomere" / tool / _LEGACY_LOCK
        cli = home / "source/src/teloclip/cli.py"
        cli.parent.mkdir(parents=True); cli.write_text("# controlled source\n")
        self.assertEqual(home, runtime_path(prefix, tool, lock))
        d = lock["tools"][tool]
        old = dict(schema="cgat.telomere-runtime.v1", tool=tool, platform=current_platform(),
                   revision=d["revision"], lock_sha256=_LEGACY_LOCK, files=inventory(home),
                   managed={name: {} for name in d["managed_dependencies"]},
                   adapter_files={"telomere_recipes.py": "0c7e92f1a07be5f48c79841f0e7eebe5d68afc8ae29f15ab9d792e7149615f37"})
        path = meta / "cgat-telomere-teloclip.json"
        path.write_text(json.dumps(old))
        with patch.dict('os.environ', PATH=str(prefix / "bin")), patch('telomere_tools.package_receipt', return_value={}), \
                patch('telomere_tools.unpack', side_effect=AssertionError('redownload')):
            fast = resolve(tool, prefix=prefix)
            self.assertNotIn("adapter_files", fast)
            self.assertEqual(fast["lock_sha256"], fingerprint(lock))
            with patch.dict('os.environ', CGAT_STRICT_VERIFY='1'):
                self.assertEqual(resolve(tool, prefix=prefix), fast)
            self.assertEqual(json.loads(path.read_bytes()), old)  # read-only until explicit install
            self.assertEqual(resolve(tool, prefix=prefix, install=True), fast)
            self.assertEqual(json.loads(path.read_bytes()), fast)
            self.assertEqual(json.loads((home.parent/'receipts'/(fingerprint(old)+'.json')).read_bytes()), old)

    def test_resolve_accepts_legacy_telomere_receipt_with_source_backed_pyc(self):
        import json
        from telomere_tools import resolve, _LEGACY_LOCK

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
                "lock_sha256": _LEGACY_LOCK,
                "adapter_files": {"telomere_recipes.py": "0c7e92f1a07be5f48c79841f0e7eebe5d68afc8ae29f15ab9d792e7149615f37"},
                "managed": {**installed["managed"], "dependencies": {"python": dep_legacy}},
            }
            receipt_path.write_text(json.dumps(legacy_saved))
            self.assertEqual(resolve("degap", prefix=prefix, lock=lock), installed)
            with patch.dict("os.environ", CGAT_STRICT_VERIFY="1"):
                self.assertEqual(resolve("degap", prefix=prefix, lock=lock), installed)
            self.assertEqual(resolve("degap", install=True, prefix=prefix, lock=lock), installed)
            # Also accept when an older in-memory refinement_tools lacks strip_source_backed_pyc
            # and returns legacy .pyc hashes in actual["managed"].
            mocked_legacy = {
                "tools": {"degap": {"revision": d["revision"], "manifest_sha256": d["source"]["sha256"]}},
                "dependencies": {"python": dep_legacy},
            }
            with patch("telomere_tools.validate_runtime", return_value=mocked_legacy):
                self.assertEqual(resolve("degap", prefix=prefix, lock=lock)["tool"], "degap")
