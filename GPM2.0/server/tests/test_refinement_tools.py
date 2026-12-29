"""Small installer/recipe checks, without solving or changing a real environment."""
import hashlib
import io
import json
from pathlib import Path
import tarfile
import subprocess
import tempfile
import unittest
from unittest import mock

from server.tools import refinement_tools as tools
from server.tools.refinement_recipes import ToolError as RecipeError, select_tools, select_reads, make_invocation, materialize_native_driver


def make_runtime_fixture(prefix):
    """Tiny conda metadata and source inventories; nothing is downloaded or executed."""
    lock = tools.load_lock()
    arch = tools.current_platform()
    (prefix / "bin").mkdir(parents=True)
    (prefix / "conda-meta").mkdir()
    packages = dict(lock["dependencies"])
    for name in ("tgsgapcloser", "lrgapcloser"):
        definition = lock["tools"][name]
        packages[tools.package_pin(definition, arch)["name"]] = definition
    for name, definition in packages.items():
        pin = tools.package_pin(definition, arch) or definition
        binary = prefix / "bin" / ("LR_Gapcloser.sh" if name == "lr_gapcloser" else name)
        binary.write_text("fixture:" + name)
        binary.chmod(0o755)
        record = dict(name=name, version=pin["version"], build=pin.get("build", "fixture"),
                      sha256=pin.get("sha256", "a" * 64), paths_data={"paths": [{
                          "_path": "bin/" + binary.name, "path_type": "hardlink", "sha256": tools.digest(binary)}]})
        (prefix / "conda-meta" / (name + "-fixture.json")).write_text(json.dumps(record))
    quartet = lock["tools"]["quartet"]
    root = tools.source_location(prefix, quartet)
    (root / "source").mkdir(parents=True)
    (root / "source/main.py").write_text("# controlled source")
    (root / "quartet_runner.py").write_bytes(tools.WRAPPER)
    (root / "SOURCE.json").write_text(json.dumps(dict(
        schema="cgat.refinement-installed-source", schema_version=1, revision=quartet["revision"],
        archive_sha256=quartet["archive"]["sha256"], patches=quartet["patches"],
        files_sha256={"main.py": tools.digest(root / "source/main.py")})))
    return lock


class LockedToolTests(unittest.TestCase):
    def test_fast_lookup_indexes_large_receipt_and_preserves_recipe_identity(self):
        import os
        import statistics
        import time
        from server.tools.refinement_path import identity
        lock = tools.load_lock()
        tool = 'tgsgapcloser'
        pin = tools.package_pin(lock['tools'][tool], tools.current_platform())
        row = dict(name=tool, version=pin['version'], build=pin['build'], archive_sha256=pin['sha256'])
        deps = {k: {'name': k, 'version': 'fixture'} for k in tools.TOOL_DEPENDENCIES[tool]}
        deps['python']['files_sha256'] = {f'lib/python/site-packages/dependency/module{i}.py': 'a'*64 for i in range(6000)}
        detailed = dict(schema='cgat.refinement-runtime', schema_version=1, platform=tools.current_platform(),
                        lock_sha256=tools.fingerprint(lock), tools={tool: row}, dependencies=deps)
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp); path = prefix/tools.RECEIPT; path.parent.mkdir()
            (prefix/'bin').mkdir()
            samtools, entry = (prefix/'bin'/cmd for cmd in ('samtools', tool))
            for name in ('samtools', 'python', 'minimap2', tool):
                exe = prefix / 'bin' / name
                exe.touch(); exe.chmod(0o755)
                owner = row if name == tool else deps[name]
                owner.setdefault('files_sha256', {})['bin/' + name] = tools.digest(exe)
            path.write_text(json.dumps(detailed))
            with mock.patch.dict(os.environ, PATH=str(prefix/'bin'), CGAT_STRICT_VERIFY='0'):
                lookup = lambda: tools.validate_runtime(prefix, lock, tool)
                expected = tools.fingerprint(detailed)
                self.assertEqual(tools.fingerprint(lookup()), expected)  # legacy, no sidecar
                self.assertEqual(identity(lookup()), expected)
                with mock.patch.object(tools, '_runtime_index', side_effect=AssertionError('reindexed')):
                    samples = []
                    for _ in range(21):
                        start = time.perf_counter_ns(); lookup(); samples.append(time.perf_counter_ns() - start)
                ms = statistics.median(samples) / 1e6
                print(f'6000-entry receipt: warm median {ms:.3f} ms (21 lookups)')
                self.assertLess(ms, 2.)
                # Installer projection works cold, without opening the detailed inventory.
                with mock.patch.object(tools, 'install_source'), mock.patch.object(tools, 'collect_receipt', return_value=detailed):
                    tools.install_runtime(prefix, lock)
                with mock.patch.object(tools, '_runtime_index', side_effect=AssertionError('read detailed inventory')):
                    self.assertNotIn('files_sha256', lookup()['dependencies']['python'])
                    for exe in (samtools, entry):
                        exe.chmod(0o644)
                        with self.assertRaises(tools.ToolError):
                            lookup()
                        exe.chmod(0o755)
                with mock.patch.dict(lock['tools'][tool], recipe='different-recipe'):
                    with self.assertRaisesRegex(tools.ToolError, 'stale'):
                        lookup()
                row['version'] = 'wrong'
                path.write_text(json.dumps(detailed))  # stale sidecar and in-process index cannot win
                with self.assertRaisesRegex(tools.ToolError, 'stale'):
                    lookup()

    def test_legacy_degap_update_revalidates_selected_content_and_full_digests(self):
        from copy import deepcopy
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict("os.environ", PATH=tmp + "/bin"):
            prefix = Path(tmp)
            lock = make_runtime_fixture(prefix)
            current = tools.collect_receipt(prefix, lock)
            old_lock = deepcopy(lock)
            old = deepcopy(current)
            for row in (old_lock["tools"]["degap"], old["tools"]["degap"]):
                row.update(revision="1" * 40, manifest_sha256="2" * 64)
            old["lock_sha256"] = tools.fingerprint(old_lock)
            path = prefix / tools.RECEIPT
            path.write_text(json.dumps(old))
            with mock.patch.dict("os.environ", CGAT_STRICT_VERIFY="1"), self.assertRaises(tools.ToolError):
                tools.validate_runtime(prefix, lock, "tgsgapcloser")
            with mock.patch.dict("os.environ", CGAT_STRICT_VERIFY="0"):
                for name in (*tools.TOOLS, None):
                    expected = tools._select(current if name in (None, "degap") else old, name)
                    actual = tools.validate_runtime(prefix, lock, name)
                    self.assertEqual(tools.fingerprint(actual), tools.fingerprint(expected))
                    for selected in expected["tools"]:
                        sha = tools.tool_runtime_sha256(actual, selected)
                        self.assertEqual(sha, tools.tool_runtime_sha256(current, selected))
                        self.assertEqual(sha != tools.tool_runtime_sha256(old, selected), selected == "degap")
                self.assertEqual(json.loads(path.read_text()), old)
                with mock.patch.dict(lock["tools"]["degap"], manifest_sha256="f" * 64):
                    with self.assertRaisesRegex(tools.ToolError, "manifest"):
                        tools.validate_runtime(prefix, lock, "degap")
                    tools.validate_runtime(prefix, lock, "quartet")
                for name, binary in (("tgsgapcloser", "tgsgapcloser"), ("lrgapcloser", "LR_Gapcloser.sh"),
                                     ("degap", "minimap2")):
                    (prefix / "bin" / binary).write_text("tampered")
                    with self.assertRaises(tools.ToolError):
                        tools.validate_runtime(prefix, lock, name)

    def test_new_installer_scopes_recipe_and_detects_changed_binary(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            "os.environ", PATH=tmp + "/bin", CGAT_STRICT_VERIFY="0"
        ):
            prefix = Path(tmp)
            lock = make_runtime_fixture(prefix)
            saved = tools.install_runtime(prefix, lock)
            lock["tools"]["lrgapcloser"]["recipe"] += "-changed"
            tgs = tools.validate_runtime(prefix, lock, "tgsgapcloser")
            self.assertEqual(tools.fingerprint(tgs), tools.fingerprint(tools._select(saved, "tgsgapcloser")))
            with self.assertRaisesRegex(tools.ToolError, "stale"):
                tools.validate_runtime(prefix, lock, "lrgapcloser")
            (prefix / "bin/tgsgapcloser").write_text("changed")
            with self.assertRaises(tools.ToolError):
                tools.validate_runtime(prefix, tools.load_lock(), "tgsgapcloser")

    def test_conda_content_and_archive_build_are_both_bound(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "bin").mkdir()
            (root / "conda-meta").mkdir()
            binary = root / "bin/bwa"
            binary.write_bytes(b"fixture bwa")
            pin = {"name": "bwa", "version": "0.7.19", "build": "fixture_1", "sha256": "a" * 64}
            record = {**pin, "paths_data": {"paths": [{"_path": "bin/bwa", "path_type": "hardlink", "sha256_in_prefix": tools.digest(binary)}]}}
            metadata = root / "conda-meta/bwa-0.7.19-fixture_1.json"
            metadata.write_text(json.dumps(record))
            definition = {"packages": {"linux-64": pin}}
            receipt = tools.package_receipt(root, "bwa", definition, "linux-64")
            self.assertEqual(receipt["archive_sha256"], "a" * 64)
            binary.write_bytes(b"different bwa")
            with self.assertRaisesRegex(tools.ToolError, "content changed"):
                tools.package_receipt(root, "bwa", definition, "linux-64")
            record["sha256"] = "b" * 64
            metadata.write_text(json.dumps(record))
            with self.assertRaisesRegex(tools.ToolError, "build/archive"):
                tools.package_receipt(root, "bwa", definition, "linux-64")

    def test_directory_softlink_is_structurally_bound_without_dropping_file_hashes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "conda-meta").mkdir()
            library = root / "lib/python3.11"
            library.mkdir(parents=True)
            source = library / "os.py"
            source.write_text("# controlled pinned standard-library member\n")
            alias = root / "lib/python3.1"
            alias.symlink_to("python3.11", target_is_directory=True)
            record = {"name":"python", "version":"3.11.14", "build":"controlled", "sha256":"a" * 64,
                      "paths_data":{"paths":[{"_path":"lib/python3.11/os.py", "path_type":"hardlink", "sha256_in_prefix":tools.digest(source)},
                                               {"_path":"lib/python3.1", "path_type":"softlink", "sha256_in_prefix":hashlib.sha256(b"").hexdigest()}]}}
            (root / "conda-meta/python-3.11.14-controlled.json").write_text(json.dumps(record))
            receipt = tools.package_receipt(root, "python", {"version":"3.11.14"}, "linux-64")
            self.assertNotIn("lib/python3.1", receipt["files_sha256"])
            self.assertEqual(receipt["directory_links"]["lib/python3.1"], {"target":"python3.11", "resolved_directory":"lib/python3.11"})
            runtime = {"dependencies":{"python":receipt}}
            tools.verify_directory_links(runtime, root)
            (library / "__pycache__").mkdir()
            tools.verify_directory_links(runtime, root)  # Directory mtime is not source content.
            source.write_text("# changed source\n")
            with self.assertRaisesRegex(tools.ToolError, "content changed"):
                tools.package_receipt(root, "python", {"version":"3.11.14"}, "linux-64")

    @mock.patch.dict("os.environ", CGAT_STRICT_VERIFY="1")
    def test_source_backed_pyc_regeneration_is_ignored_while_source_and_orphan_pyc_stay_bound(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "conda-meta").mkdir()
            (root / "bin").mkdir()
            samtools = root / "bin/samtools"
            samtools.write_text("#!/bin/sh\nexit 0\n")
            samtools.chmod(0o755)
            library = root / "lib/python3.11"
            cache = library / "__pycache__"
            cache.mkdir(parents=True)
            source = library / "_sysconfigdata__linux_aarch64-linux-gnu.py"
            source.write_text("build_time_vars = {'HOST': 'aarch64'}\n")
            pyc = cache / "_sysconfigdata__linux_aarch64-linux-gnu.cpython-311.pyc"
            pyc.write_bytes(b"original-conda-pyc")
            orphan_pyc = cache / "sourceless.cpython-311.pyc"
            orphan_pyc.write_bytes(b"sourceless-bytecode")
            src_sha = tools.digest(source)
            pyc_sha = tools.digest(pyc)
            orphan_sha = tools.digest(orphan_pyc)
            record = {
                "name": "python",
                "version": "3.11.14",
                "build": "controlled",
                "sha256": "a" * 64,
                "paths_data": {
                    "paths": [
                        {"_path": "lib/python3.11/_sysconfigdata__linux_aarch64-linux-gnu.py", "path_type": "hardlink", "sha256_in_prefix": src_sha},
                        {"_path": "lib/python3.11/__pycache__/_sysconfigdata__linux_aarch64-linux-gnu.cpython-311.pyc", "path_type": "hardlink", "sha256_in_prefix": pyc_sha},
                        {"_path": "lib/python3.11/__pycache__/sourceless.cpython-311.pyc", "path_type": "hardlink", "sha256_in_prefix": orphan_sha},
                    ]
                },
            }
            (root / "conda-meta/python-3.11.14-controlled.json").write_text(json.dumps(record))
            receipt = tools.package_receipt(root, "python", {"version": "3.11.14"}, "linux-64")
            self.assertIn("lib/python3.11/_sysconfigdata__linux_aarch64-linux-gnu.py", receipt["files_sha256"])
            self.assertNotIn("lib/python3.11/__pycache__/_sysconfigdata__linux_aarch64-linux-gnu.cpython-311.pyc", receipt["files_sha256"])
            self.assertIn("lib/python3.11/__pycache__/sourceless.cpython-311.pyc", receipt["files_sha256"])

            # Rewriting the source-backed .pyc (as CPython does without -B) must not fail,
            # and legacy saved receipts that still recorded that .pyc must remain valid.
            pyc.write_bytes(b"recompiled-by-cpython-without-B")
            self.assertEqual(tools.package_receipt(root, "python", {"version": "3.11.14"}, "linux-64"), receipt)

            legacy_dep = {
                **receipt,
                "files_sha256": {
                    **receipt["files_sha256"],
                    "lib/python3.11/__pycache__/_sysconfigdata__linux_aarch64-linux-gnu.cpython-311.pyc": pyc_sha,
                },
            }
            lock = {"schema": "cgat.refinement-tool-lock", "schema_version": 1, "tools": {t: {} for t in tools.TOOLS}, "dependencies": {}}
            actual = {"schema": "cgat.refinement-runtime", "schema_version": 1, "platform": "linux-64",
                      "lock_sha256": tools.fingerprint(lock), "tools": {"quartet": {"version": "1"}},
                      "dependencies": {"python": receipt}}
            saved = {**actual, "dependencies": {"python": legacy_dep}}
            (root / tools.RECEIPT).write_text(json.dumps(saved))
            with mock.patch.object(tools, "collect_receipt", return_value=actual), \
                    mock.patch.object(tools.shutil, "which", return_value=str(samtools)):
                self.assertEqual(tools.validate_runtime(prefix=root, lock=lock), actual)

            # Tampering either an orphan sourceless .pyc or the .py source must still fail.
            orphan_pyc.write_bytes(b"tampered-sourceless")
            with self.assertRaisesRegex(tools.ToolError, "content changed"):
                tools.package_receipt(root, "python", {"version": "3.11.14"}, "linux-64")
            orphan_pyc.write_bytes(b"sourceless-bytecode")
            source.write_text("build_time_vars = {'HOST': 'tampered'}\n")
            with self.assertRaisesRegex(tools.ToolError, "content changed"):
                tools.package_receipt(root, "python", {"version": "3.11.14"}, "linux-64")

    def test_directory_link_retargeting_escape_and_type_changes_are_not_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "prefix"
            (root / "lib/python3.11").mkdir(parents=True)
            alias = root / "lib/python3.1"
            alias.symlink_to("python3.11", target_is_directory=True)
            runtime = {"dependencies":{"python":{"directory_links":{"lib/python3.1":tools.directory_link(root,"lib/python3.1")}}}}
            (root / "lib/other").mkdir()
            alias.unlink();alias.symlink_to("other", target_is_directory=True)
            with self.assertRaisesRegex(tools.ToolError, "directory link changed"):
                tools.verify_directory_links(runtime, root)
            alias.unlink();alias.symlink_to(Path(directory), target_is_directory=True)
            with self.assertRaisesRegex(tools.ToolError, "outside its installation"):
                tools.verify_directory_links(runtime, root)
            alias.unlink();alias.mkdir()
            with self.assertRaisesRegex(tools.ToolError, "changed or disappeared"):
                tools.verify_directory_links(runtime, root)

    def test_offline_source_install_applies_only_hash_bound_packaging_patch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "source.tar.gz"
            before, after = b"version = 'before'\n", b"version = 'after'\n"
            with tarfile.open(archive, "w:gz") as stream:
                member = tarfile.TarInfo("upstream/quartet/main.py")
                member.size = len(before)
                stream.addfile(member, io.BytesIO(before))
            definition = {"version": "fixture", "revision": "a" * 40, "archive": {"sha256": tools.digest(archive)},
                          "patches": [{"file": "quartet/main.py", "before_sha256": hashlib.sha256(before).hexdigest(),
                                       "after_sha256": hashlib.sha256(after).hexdigest(), "old": "before", "new": "after"}]}
            tools.install_source(root, definition, archive)
            receipt = tools.source_receipt(root, definition)
            self.assertEqual(receipt["files_sha256"]["quartet/main.py"], hashlib.sha256(after).hexdigest())
            installed = tools.source_location(root, definition) / "source/quartet/main.py"
            installed.write_text("tampered")
            with self.assertRaisesRegex(tools.ToolError, "content changed"):
                tools.source_receipt(root, definition)

    def test_archive_traversal_is_refused_even_for_a_fixture_with_known_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "source.tar.gz"
            with tarfile.open(archive, "w:gz") as stream:
                member = tarfile.TarInfo("upstream/../../outside")
                member.size = 1
                stream.addfile(member, io.BytesIO(b"x"))
            definition = {"version": "fixture", "revision": "a" * 40, "archive": {"sha256": tools.digest(archive)}}
            with self.assertRaises(tools.ToolError):
                tools.install_source(root, definition, archive)
            self.assertFalse((root / "outside").exists())

    def test_one_tool_runtime_does_not_validate_unrelated_native_engines(self):
        lock = tools.load_lock()
        calls = []
        def package(prefix, name, definition, architecture):
            calls.append(name)
            return {"name": name, "version": "fixture"}
        with mock.patch.object(tools, "package_receipt", side_effect=package), \
                mock.patch.object(tools, "bundled_receipt", side_effect=AssertionError("unrelated DEGAP check")), \
                mock.patch.object(tools, "source_receipt", side_effect=AssertionError("unrelated quarTeT check")):
            receipt = tools.collect_receipt(Path("/fixture"), lock, tool="tgsgapcloser")
        self.assertEqual(set(receipt["tools"]), {"tgsgapcloser"})
        self.assertEqual(set(calls), {"tgsgapcloser", "python", "samtools", "minimap2", "racon"})

    def test_both_platform_specs_match_exact_locked_packages(self):
        lock = tools.load_lock()
        server = Path(__file__).resolve().parents[1]
        for architecture, filename in (("linux-64", "cgat-server.conda-spec.txt"),
                                        ("linux-aarch64", "cgat-server.linux-aarch64.conda-spec.txt")):
            spec = (server / filename).read_text().splitlines()
            for definition in [lock["tools"][name] for name in ("tgsgapcloser", "lrgapcloser")] + [lock["dependencies"][name] for name in ("bwa", "racon")]:
                pin = tools.package_pin(definition, architecture)
                self.assertIn(f"{pin['name']}={pin['version']}={pin['build']}", spec)
                self.assertEqual(len(pin["sha256"]), 64)


class NativeRecipeTests(unittest.TestCase):
    def setUp(self):
        self.lock = tools.load_lock()
        self.runtime = {"lock_sha256": tools.fingerprint(self.lock)}
        self.reads = {"hifi": ["/reads/hifi.fa"], "ont": ["/reads/ont.fa"]}

    def invocation(self, name, groups=None):
        return make_invocation(name, Path("/work/baseline.fa"), groups or self.reads, Path("/work/native/attempt"), 4,
                               prefix=Path("/env"), runtime=self.runtime, lock=self.lock)

    def test_native_recipes_apply_one_project_filter(self):
        import subprocess
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); (root / "metadata").mkdir()
            (root / "metadata/prepare_options.tsv").write_text("key\tvalue\nminimap_filter_scope\tproject\nminimap_filter\t0.005\n")
            prefix = root / "env"; (prefix / "bin").mkdir(parents=True)
            mapper = prefix / "bin/minimap2"; mapper.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n'); mapper.chmod(0o700)
            def recipe(name, **options):
                return make_invocation(name, root / "ref.fa", self.reads, root / "native", 4, project_root=root,
                                       prefix=prefix, runtime=self.runtime, lock=self.lock, tool_parameters=options)
            native = recipe("degap")
            self.assertEqual(subprocess.check_output(["minimap2", "-x", "asm5"], env=native.environment, text=True).splitlines(),
                             ["-f", "0.005", "-x", "asm5"])
            for name, key in (("quartet", "--minimapoption"), ("tgsgapcloser", "--minmap_arg")):
                invocation = recipe(name, minimap="-x asm5 -f 0.01", hifi_minimap="-x asm5 -f0.01")
                flags = invocation.command[invocation.command.index(key) + 1].split()
                self.assertEqual(flags[-2:], ["-f", "0.005"])
                self.assertEqual(flags.count("-f"), 1)
                self.assertNotIn("0.01", " ".join(flags))

    def test_defaults_and_fixed_order_require_no_final_tool_parameter(self):
        self.assertEqual(select_tools(None, has_reads=False), ())
        self.assertEqual(select_tools(None, has_reads=True), ("degap",))
        self.assertEqual(select_tools("none", has_reads=True), ())
        self.assertEqual(select_tools("quartet,degap", has_reads=True), ("degap", "quartet"))
        for value in ("none,degap", "degap,degap", "unknown"):
            with self.assertRaises(RecipeError):
                select_tools(value, has_reads=True)

    def test_supported_inputs_are_selected_once_and_unused_reads_reported(self):
        for name in ("degap", "quartet"):
            self.assertEqual(select_reads(name, self.reads)["mode"], "mixed")
        for name in ("tgsgapcloser", "lrgapcloser"):
            selected = select_reads(name, self.reads)
            self.assertEqual(selected["mode"], "hifi")
            self.assertEqual(selected["unused"]["ont"], ["/reads/ont.fa"])

    def test_tgs_hifi_and_ont_have_explicit_distinct_native_correction_recipes(self):
        hifi = self.invocation("tgsgapcloser")
        self.assertIn("--ne", hifi.command)
        self.assertEqual(hifi.command[hifi.command.index("--minmap_arg") + 1], " -x asm20 -I 2G")
        self.assertNotIn("--racon", hifi.command)
        ont = self.invocation("tgsgapcloser", {"hifi": [], "ont": ["/reads/ont.fa"]})
        self.assertEqual(ont.command[ont.command.index("--minmap_arg") + 1], " -x ava-ont -I 2G")
        self.assertIn("--racon", ont.command)
        self.assertIn("/env/bin/racon", ont.command)
        self.assertNotIn("--ne", ont.command)

    def test_lr_driver_patch_is_content_bound_and_not_confused_by_255_log_path(self):
        with tempfile.TemporaryDirectory(prefix="cgat255-") as directory:
            prefix = Path(directory) / "env"
            (prefix / "bin").mkdir(parents=True)
            jobs = Path(directory) / "jobs"
            jobs.mkdir()
            patch = self.lock["tools"]["lrgapcloser"]["driver_patch"]
            before = ("#!/bin/bash\n" + patch["old"] + '\nprintf "%s" "$program"\n').encode()
            after = before.replace(patch["old"].encode(), patch["new"].encode())
            patch.update(before_sha256=hashlib.sha256(before).hexdigest(), after_sha256=hashlib.sha256(after).hexdigest())
            original = prefix / "bin/LR_Gapcloser.sh"
            original.write_bytes(before)
            invocation = make_invocation("lrgapcloser", Path("/baseline.fa"), self.reads,
                                         Path(directory) / "native", 1, prefix=prefix,
                                         runtime={"lock_sha256": tools.fingerprint(self.lock)},
                                         lock=self.lock, jobs_dir=jobs)
            driver = materialize_native_driver(invocation)
            self.assertEqual(original.read_bytes(), before)
            self.assertEqual(driver.read_bytes(), after)
            with (jobs / "native255.log").open("wb") as output:
                subprocess.run(invocation.command, env=invocation.environment, stdout=output, check=True)
            self.assertEqual((jobs / "native255.log").read_text(), str(prefix / "bin"))
            original.write_bytes(before + b"# changed\n")
            with self.assertRaisesRegex(RecipeError, "pinned packaging patch input"):
                materialize_native_driver(invocation)

    def test_quartet_and_lr_use_one_task_and_safe_native_file_namespaces(self):
        quartet = self.invocation("quartet")
        self.assertIn("/reads/hifi.fa", quartet.command)
        self.assertIn("/reads/ont.fa", quartet.command)
        self.assertNotIn("--enablejoin", quartet.command)
        with self.assertRaisesRegex(RecipeError, "basenames"):
            self.invocation("quartet", {"hifi": ["/hifi/reads.fa"], "ont": ["/ont/reads.fa"]})
        lr = self.invocation("lrgapcloser")
        self.assertEqual(lr.command[lr.command.index("-n") + 1], "1")
        self.assertEqual(lr.command[lr.command.index("-r") + 1], "3")
        self.assertNotIn("/reads/ont.fa", lr.command)

    def test_quartet_streaming_patches_preserve_fasta_semantics(self):
        import gzip
        import os
        from unittest import mock
        patches = {p["id"]: p for p in self.lock["tools"]["quartet"]["patches"]}
        self.assertIn("util-streaming-fasta-helpers-v1", patches)
        self.assertIn("gapfiller-stream-gapfill-split-v1", patches)
        self.assertIn("gapfiller-load-aligned-subset-v1", patches)
        self.assertEqual(
            patches["gapfiller-stream-gapfill-split-v1"]["after_sha256"],
            patches["gapfiller-load-aligned-subset-v1"]["before_sha256"],
        )
        ns = {"os": os, "gzip": gzip}
        exec(
            "def openread(file):\n"
            "    with open(file, 'rb') as fh:\n"
            "        magic = fh.read(2)\n"
            "    return gzip.open(file, 'rt') if magic == b'\\x1f\\x8b' else open(file, 'r')\n"
            + patches["util-streaming-fasta-helpers-v1"]["new"],
            ns,
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plain = root / "reads.fa"
            # Multi-line wrapped, lowercase, header description, and header-only 100 Ns (no sequence gap)
            plain.write_text(
                f">r1 desc {'N'*100}\nacgt\nTGCA\n"
                ">r2 second\nGGCC\nAATT\n"
            )
            self.assertFalse(ns["fastaHasLongGap"](str(plain), 100))
            self.assertEqual(ns["readFastaAsDict"](str(plain)), {"r1": "ACGTTGCA", "r2": "GGCCAATT"})
            # Build matching .fai for r1 and r2 and verify indexed lookup avoids full streaming scan
            r1_off = plain.read_bytes().index(b"acgt")
            r2_off = plain.read_bytes().index(b"GGCC")
            (root / "reads.fa.fai").write_text(f"r1\t8\t{r1_off}\t4\t5\nr2\t8\t{r2_off}\t4\t5\n")
            with mock.patch.dict(ns, {"iterFasta": mock.MagicMock(side_effect=AssertionError("should use .fai"))}):
                self.assertEqual(ns["readFastaSubset"](str(plain), {"r2"}), {"r2": "GGCCAATT"})
            # Stale .fai falls back cleanly to streaming
            (root / "reads.fa.fai").write_text("r2\t99\t0\t4\t5\n")
            self.assertEqual(ns["readFastaSubset"](str(plain), {"r1"}), {"r1": "ACGTTGCA"})
            # Wrapped lowercase n*100 across lines is detected in both plain and gzipped inputs
            gapped = root / "gapped.fa"
            gapped.write_text(">c1\nACGT\n" + ("n" * 40 + "\n") * 3 + "TGCA\n")
            self.assertTrue(ns["fastaHasLongGap"](str(gapped), 100))
            gapped_gz = root / "gapped.fa.gz"
            with gzip.open(gapped_gz, "wt") as handle:
                handle.write(gapped.read_text())
            self.assertTrue(ns["fastaHasLongGap"](str(gapped_gz), 100))
            self.assertEqual(ns["readFastaSubset"](str(gapped_gz), {"c1"})["c1"], "ACGT" + "N" * 120 + "TGCA")

    def test_degap_multi_gap_splits_workers_without_oversubscribing(self):
        self.enterContext(mock.patch("server.tools.refinement_recipes._available_memory_bytes", return_value=440 << 30))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one_gap = root / "one.fa"
            one_gap.write_text(">c1\n" + "A" * 500 + "N" * 100 + "C" * 500 + "\n")
            two_gaps = root / "two.fa"
            two_gaps.write_text(">c1\n" + ("A" * 200 + "N" * 120) * 2 + "C" * 200 + "\n")
            many_gaps = root / "many.fa"
            many_gaps.write_text(">c1\n" + ("A" * 100 + "n" * 100) * 10 + "C" * 100 + "\n")
            inv = lambda fa, t: make_invocation("degap", fa, self.reads, root / "native", t,
                                                prefix=Path("/env"), runtime=self.runtime, lock=self.lock)
            for fa, threads, exp_w, exp_t in (
                (Path("/work/nonexistent.fa"), 32, "1", "32"),
                (many_gaps, 8, "1", "8"),
                (one_gap, 32, "1", "32"),
                (two_gaps, 32, "2", "16"),
                (many_gaps, 32, "4", "8"),
                (many_gaps, 72, "9", "8"),
            ):
                res = inv(fa, threads)
                self.assertEqual(res.command[res.command.index("--work") + 1], exp_w)
                self.assertEqual(res.command[res.command.index("--thread") + 1], exp_t)
                self.assertEqual(res.environment["OMP_NUM_THREADS"], exp_t)
                self.assertLessEqual(int(exp_w) * int(exp_t), threads)


if __name__ == "__main__":
    unittest.main()
