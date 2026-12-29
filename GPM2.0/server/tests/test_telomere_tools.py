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
        for cmd in ('python', 'samtools', 'minimap2'):
            deps[cmd].setdefault('files_sha256', {})['bin/' + cmd] = digest(prefix / 'bin' / cmd)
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

    def test_degap_uses_live_gap_inventory_without_rewriting_prior_receipts(self):
        import json
        import refinement_tools as gap
        import telomere_tools as tel
        from tests.test_refinement_tools import make_runtime_fixture

        prefix = self.dir / "env"
        lock = make_runtime_fixture(prefix)
        tel_lock = load_lock()
        current = gap.collect_receipt(prefix, lock)
        expected = gap._select(current, "degap")
        old = json.loads(json.dumps(current))
        for row in (old["tools"]["degap"], lock["tools"]["degap"]):
            row.update(revision="1" * 40, manifest_sha256="2" * 64)
        old["lock_sha256"] = gap.fingerprint(lock)
        (prefix / gap.RECEIPT).write_text(json.dumps(old))
        tel_lock["tools"]["degap"]["revision"] = "1" * 40
        tel_lock["tools"]["degap"]["source"]["sha256"] = "2" * 64
        saved = dict(schema="cgat.telomere-runtime.v1", tool="degap", platform=gap.current_platform(),
                     lock_sha256=gap.fingerprint(tel_lock), revision="1" * 40, files={},
                     managed=gap._select(old, "degap"))
        path = prefix / "conda-meta/cgat-telomere-degap.json"
        path.write_text(json.dumps(saved))
        with patch.dict("os.environ", PATH=str(prefix / "bin"), CGAT_STRICT_VERIFY="0"):
            actual = tel.resolve("degap", prefix=prefix)
            self.assertEqual(actual["managed"], expected)
            self.assertNotEqual(gap.fingerprint(actual), gap.fingerprint(saved))
            self.assertEqual(json.loads(path.read_text()), saved)
            with patch.dict("os.environ", CGAT_STRICT_VERIFY="1"), self.assertRaises(ToolError):
                tel.resolve("degap", prefix=prefix)
            (prefix / "bin/python").write_text("wrong interpreter")
            with self.assertRaises(ToolError):
                tel.resolve("degap", prefix=prefix)

    def test_external_home_and_hash_survive_degap_only_update_but_not_pin_or_binary_changes(self):
        import json
        import refinement_tools as gap
        import telomere_tools as tel
        from tests.test_refinement_tools import make_runtime_fixture

        prefix = self.dir / "env"
        installed = gap.collect_receipt(prefix, make_runtime_fixture(prefix))
        for name in ("teloclip", "telocomp"):
            lock = load_lock()
            definition = lock["tools"][name]
            home = tel.runtime_path(prefix, name, lock)
            scripts = ["src/teloclip/cli.py"] if name == "teloclip" else definition["entrypoints"]
            for script in scripts:
                path = home / "source" / script
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("# controlled")
            saved = dict(schema="cgat.telomere-runtime.v1", tool=name, platform=gap.current_platform(),
                         revision=definition["revision"], lock_sha256=gap.fingerprint(lock), files=tel.inventory(home),
                         managed={k: installed["dependencies"][k] for k in definition["managed_dependencies"]})
            receipt = prefix / f"conda-meta/cgat-telomere-{name}.json"
            receipt.write_text(json.dumps(saved))
            lock["tools"]["degap"]["revision"] = "1" * 40
            lock["tools"]["degap"]["source"]["sha256"] = "2" * 64
            with (self.subTest(name=name), patch.dict("os.environ", PATH=str(prefix / "bin"), CGAT_STRICT_VERIFY="0"),
                  patch.object(tel, "unpack", side_effect=AssertionError("redownload"))):
                self.assertEqual(home, tel.runtime_path(prefix, name, lock))
                self.assertEqual(tel.resolve(name, prefix=prefix, lock=lock), saved)
                self.assertEqual(json.loads(receipt.read_text()), saved)
                with patch.dict("os.environ", CGAT_STRICT_VERIFY="1"), self.assertRaises(ToolError):
                    tel.resolve(name, prefix=prefix, lock=lock)
                self.assertEqual(tel.resolve(name, prefix=prefix, lock=lock, install=True), saved)
                with patch.dict("os.environ", CGAT_STRICT_VERIFY="1"):
                    self.assertEqual(tel.resolve(name, prefix=prefix, lock=lock), saved)
                wheel = lock["wheels"][definition["wheel_dependencies"][0]]["packages"][gap.current_platform()]
                for pin in (definition["source"], wheel):
                    with patch.dict(pin, sha256="f" * 64), self.assertRaises(ToolError):
                        tel.resolve(name, prefix=prefix, lock=lock)
                path.write_text("# changed")
                with self.assertRaises(ToolError):
                    tel.resolve(name, prefix=prefix, lock=lock)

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
        for cmd in ("python", "minimap2", "samtools"):
            binary = prefix / "bin" / cmd
            binary.touch(); binary.chmod(0o755)
        home = prefix / "share/cgat/telomere" / tool / _LEGACY_LOCK
        cli = home / "source/src/teloclip/cli.py"
        cli.parent.mkdir(parents=True); cli.write_text("# controlled source\n")
        self.assertEqual(home, runtime_path(prefix, tool, lock))
        d = lock["tools"][tool]
        from refinement_tools import load_lock as gap_lock
        deps = gap_lock()["dependencies"]
        managed = {name: dict(name=name, version=deps[name]["version"], files_sha256={
            "bin/" + name: digest(prefix / "bin" / name)
        } if (prefix / "bin" / name).is_file() else {}) for name in d["managed_dependencies"]}
        old = dict(schema="cgat.telomere-runtime.v1", tool=tool, platform=current_platform(),
                   revision=d["revision"], lock_sha256=_LEGACY_LOCK, files=inventory(home),
                   managed=managed,
                   adapter_files={"telomere_recipes.py": "0c7e92f1a07be5f48c79841f0e7eebe5d68afc8ae29f15ab9d792e7149615f37"})
        path = meta / "cgat-telomere-teloclip.json"
        path.write_text(json.dumps(old))
        with patch.dict('os.environ', PATH=str(prefix / "bin")), patch('telomere_tools.package_receipt', side_effect=lambda p, n, *_: managed[n]), \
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
