"""Workspace-local parameter alignment, validation and native recipe evidence."""
from pathlib import Path
import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import post_lgz_telseeker
import refinement_presets as presets
from refinement_recipes import make_invocation
from refinement_tools import fingerprint, load_lock
from test_refinement_native import workspace


class RefinementPresetTests(unittest.TestCase):
    def test_default_arguments_explicit_and_other_tool_recipe_unchanged(self):
        lock = load_lock()
        runtime = {'lock_sha256': fingerprint(lock)}
        reads = {'hifi': ['/reads/one.fq.gz'], 'ont': []}
        args = [Path('/base.fa'), reads, Path('/run/native'), 2]
        degap = make_invocation('degap', *args, runtime=runtime, lock=lock)
        self.assertEqual(
            degap.recipe['extension_parameters'],
            {
                'max_extension_rounds': 20,
                'max_extension_bp': 500000,
                'kmer_filter': True,
                'kmer_mode': 'auto',
                'kmer_auto_max_gb': 4.0,
                'read_subtraction': 'auto',
            },
        )
        self.assertEqual(degap.command[degap.command.index('--kmer-mode') + 1], 'auto')
        self.assertEqual(degap.command[degap.command.index('--kmer-auto-max-gb') + 1], '4.0')
        self.assertNotIn('--kmer_filter', degap.command)
        for option, expected in (('--MaximumExtensionRound', '20'), ('--MaximumExtensionLength', '500000')):
            self.assertEqual(degap.command[degap.command.index(option) + 1], expected)
        tgs = make_invocation('tgsgapcloser', *args, runtime=runtime, lock=lock)
        self.assertNotIn('extension_parameters', tgs.recipe)

    def test_sync_and_offline_fallback_preserve_comments_and_installed_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, installed = base/'workspace', base/'installed'
            workspace(root)
            layout = presets.WorkspaceLayout.detect(root)
            binding = layout.path('.prepare_lib/server-tools.path')
            binding.parent.mkdir(parents=True, exist_ok=True)
            binding.write_text(str(installed)+'\n')
            copy = presets.workspace_file(layout)
            copy.parent.mkdir(parents=True, exist_ok=True)
            (installed/'tools').mkdir(parents=True)
            launcher = installed/'run.sh'
            launcher.touch()
            config = installed/'tools/gapfill.toml'
            content = b'# local\n[degap]\nmax_extension_rounds = "unlimited"\nkmer_filter = false\n'
            config.write_bytes(content)
            expected = {
                'max_extension_rounds': 'unlimited',
                'max_extension_bp': 500000,
                'kmer_filter': False,
                'kmer_mode': 'off',
                'kmer_auto_max_gb': 4.0,
                'read_subtraction': 'auto',
            }
            self.assertEqual(presets.sync_workspace(root), expected)
            self.assertEqual(presets.effective(root), expected)
            self.assertEqual(config.read_bytes(), content)
            self.assertEqual(copy.read_bytes(), content)
            launcher.unlink()
            self.assertEqual(presets.sync_workspace(root), expected)
            launcher.touch()
            config.unlink()
            self.assertEqual(presets.sync_workspace(root), presets.defaults())

    def test_unknown_invalid_and_symlink_are_not_silent_fallbacks(self):
        for raw in (b'[degap]\nmax_extension_rounds = 0', b'[degap]\nmax_extension_bp = false',
                    b'[degap]\nkmer_filter = "false"', b'[degap]\ncommand = "x"', b'[other]\nn = 1'):
            with self.subTest(config=raw), self.assertRaisesRegex(ValueError, 'gapfill.toml'):
                presets.parse(raw, Path('gapfill.toml'))
        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp)/'gapfill.toml'
            link.symlink_to(Path(tmp)/'missing')
            with self.assertRaisesRegex(ValueError, 'regular'):
                presets.regular_bytes(link)

    def test_read_subtraction_is_internal_default_auto_not_exposed_in_template(self):
        template_text = presets.TEMPLATE.read_text(encoding='utf-8')
        self.assertNotIn('read_subtraction', template_text)
        self.assertEqual(presets.defaults(include_env=False)['read_subtraction'], 'auto')
        # Legacy workspace gapfill.toml entries with read_subtraction="off" are accepted without
        # crashing and ignored so internal algorithm scheduling retains default "auto".
        legacy = b'[degap]\nmax_extension_rounds = 12\nread_subtraction = "off"\n'
        parsed = presets.parse(legacy, Path('gapfill.toml'))
        self.assertEqual(parsed, {'max_extension_rounds': 12})
        self.assertNotIn('read_subtraction', parsed)
        with self.assertRaisesRegex(ValueError, 'read_subtraction'):
            presets.parse(b'[degap]\nread_subtraction = "bogus"\n', Path('gapfill.toml'))

    def test_telomere_defaults_and_precedence_independent_from_gapfiller(self):
        gap_defaults = presets.defaults(include_env=False)
        tel_defaults = presets.defaults_telomere(include_env=False)
        self.assertEqual(gap_defaults['max_extension_bp'], 500000)
        self.assertEqual(gap_defaults['max_extension_rounds'], 20)
        self.assertEqual(tel_defaults['max_extension_bp'], 1000000)
        self.assertEqual(tel_defaults['max_extension_rounds'], 20)
        self.assertEqual(tel_defaults['kmer_mode'], 'auto')
        self.assertTrue(tel_defaults['kmer_filter'])
        self.assertEqual(tel_defaults['kmer_auto_max_gb'], 4.0)
        self.assertEqual(tel_defaults['read_subtraction'], 'auto')

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'workspace'
            workspace(root)
            layout = presets.WorkspaceLayout.detect(root)
            copy = presets.workspace_file(layout)
            copy.parent.mkdir(parents=True, exist_ok=True)

            # Without gapfill.toml: GapFiller=500000, TelSeeker=1000000
            self.assertEqual(presets.effective(root)['max_extension_bp'], 500000)
            self.assertEqual(presets.effective_telomere(root)['max_extension_bp'], 1000000)

            # 1. User sets ONLY [degap] kmer_mode = "off" -> GapFiller gets 500000 + off, TelSeeker gets 1000000 + off
            copy.write_bytes(b'[degap]\nkmer_mode = "off"\n')
            eff_gap = presets.effective(root)
            eff_tel = presets.effective_telomere(root)
            self.assertEqual((eff_gap['max_extension_bp'], eff_gap['kmer_mode'], eff_gap['kmer_filter']),
                             (500000, 'off', False))
            self.assertEqual((eff_tel['max_extension_bp'], eff_tel['kmer_mode'], eff_tel['kmer_filter']),
                             (1000000, 'off', False))

            # 2. User sets ONLY [degap] max_extension_bp = 2000000 -> BOTH get 2000000
            copy.write_bytes(b'[degap]\nmax_extension_bp = 2000000\n')
            self.assertEqual(presets.effective(root)['max_extension_bp'], 2000000)
            self.assertEqual(presets.effective_telomere(root)['max_extension_bp'], 2000000)

            # 3. User sets [degap] max_extension_bp = 500000 AND [degap.telomere] max_extension_bp = 1500000
            copy.write_bytes(b'[degap]\nmax_extension_bp = 500000\n\n[degap.telomere]\nmax_extension_bp = 1500000\n')
            self.assertEqual(presets.effective(root)['max_extension_bp'], 500000)
            self.assertEqual(presets.effective_telomere(root)['max_extension_bp'], 1500000)

            # 4. kmer_filter / kmer_mode sync cleanly across [degap] -> [degap.telomere] -> env
            copy.write_bytes(b'[degap]\nkmer_filter = false\n\n[degap.telomere]\nkmer_filter = true\n')
            self.assertEqual((presets.effective(root)['kmer_filter'], presets.effective(root)['kmer_mode']),
                             (False, 'off'))
            self.assertEqual(
                (presets.effective_telomere(root)['kmer_filter'], presets.effective_telomere(root)['kmer_mode']),
                (True, 'auto'),
            )
            with patch.dict(os.environ, {presets.ENV_KMER_MODE: 'off'}):
                tel_env = presets.effective_telomere(root)
                self.assertEqual((tel_env['kmer_filter'], tel_env['kmer_mode']), (False, 'off'))

            # 5. Packaged template synced into workspace keeps GapFiller=500000 and TelSeeker=1000000
            copy.write_bytes(presets.TEMPLATE.read_bytes())
            self.assertEqual(presets.effective(root)['max_extension_bp'], 500000)
            self.assertEqual(presets.effective_telomere(root)['max_extension_bp'], 1000000)

    def test_invalid_telomere_section_fails_closed_in_parse_and_sync(self):
        bad_configs = (
            b'[degap.telomere]\ncommand = "x"\n',
            b'[degap]\ntelomere = 123\n',
            b'[degap]\ntelomere = "yes"\n',
            b'[degap.telomere]\nmax_extension_bp = -1\n',
            b'[degap.telomere]\nmax_extension_bp = false\n',
            b'[degap.telomere]\nmax_extension_rounds = 0\n',
            b'[degap.telomere]\nkmer_mode = "bogus"\n',
            b'[degap.telomere.nested]\nmax_extension_bp = 1000\n',
            b'[degap.telomere.max_extension_bp]\nx = 1\n',
            b'[telomere]\nmax_extension_bp = 1000000\n',
        )
        for raw in bad_configs:
            with self.subTest(config=raw):
                with self.assertRaisesRegex(ValueError, 'gapfill.toml'):
                    presets.parse_sections(raw, Path('gapfill.toml'))
                with self.assertRaisesRegex(ValueError, 'gapfill.toml'):
                    presets.parse(raw, Path('gapfill.toml'))

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, installed = base / 'workspace', base / 'installed'
            workspace(root)
            layout = presets.WorkspaceLayout.detect(root)
            binding = layout.path('.prepare_lib/server-tools.path')
            binding.parent.mkdir(parents=True, exist_ok=True)
            binding.write_text(str(installed) + '\n')
            (installed / 'tools').mkdir(parents=True)
            (installed / 'run.sh').touch()
            config = installed / 'tools/gapfill.toml'
            config.write_bytes(b'[degap]\nmax_extension_bp = 500000\n[degap.telomere]\nunknown = 1\n')
            with self.assertRaisesRegex(ValueError, 'gapfill.toml'):
                presets.sync_workspace(root)
            self.assertFalse(presets.workspace_file(layout).exists())

            # Absent installed gapfill.toml copies TEMPLATE; GapFiller=500000, TelSeeker=1000000
            config.unlink()
            self.assertEqual(presets.sync_workspace(root)['max_extension_bp'], 500000)
            self.assertEqual(presets.effective(root)['max_extension_bp'], 500000)
            self.assertEqual(presets.effective_telomere(root)['max_extension_bp'], 1000000)

    def test_post_lgz_telseeker_invocation_defaults_to_1mb(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / 'run'
            workspace(root)
            out = base / 'out'
            out.mkdir()
            genome = base / 'g.fa'
            genome.write_text('>chr1\nACGT\n')
            cmd, _env, recipe = post_lgz_telseeker.invocation(
                root, out, genome, 'TTTAGGG', {'conversions': {}}, 1, 8, None, 1
            )
            self.assertEqual(cmd[cmd.index('--MaximumExtensionLength') + 1], '1000000')
            self.assertEqual(cmd[cmd.index('--MaximumExtensionRound') + 1], '20')
            self.assertEqual(recipe['degap_presets']['max_extension_bp'], 1000000)
            self.assertEqual(recipe['degap_presets']['max_extension_rounds'], 20)

    def test_legacy_unedited_default_templates_preserve_1mb_telomere_default_and_upgrade_on_sync(self):
        legacy_header = (
            '# CGAT Server: edit the local tools/gapfill.toml, not this packaged template.\n'
            '# If tools/gapfill.toml does not exist, create it by copying this file.\n'
            '# The next DEGAP run snapshots the installed file into the prepared workspace.\n'
            '# 不加命令行参数。请编辑安装目录中的 tools/gapfill.toml，不改此模板。\n'
            '# 工作区副本在开始 DEGAP 时自动对齐；安装目录不可用时，沿用最后保存的副本。\n'
            '\n'
            '[degap]\n'
            '# Per gap, left and right share this many attempts, including unsuccessful attempts.\n'
            '# 每处缺口左右合计；正常失败也计数。使用正整数，或 "unlimited" 取消此限制。\n'
            'max_extension_rounds = 10\n'
            '\n'
            '# A cumulative budget in bp, not a gap-size filter. The last complete attempt may cross it.\n'
            '# 使用正整数（bp），或 "unlimited"。仅在一次尝试完成后检查预算，最后一轮可能越过它。\n'
            'max_extension_bp = 500000\n'
            '\n'
            '# true enables candidate-read k-mer filtering before alignment; false disables it.\n'
            '# true 开启候选 reads 的 k-mer 过滤；false 关闭。\n'
            'kmer_filter = true\n'
        )
        legacy_kmer_auto = (
            '\n'
            '# K-mer filtering policy: "auto" uses direct minimap2 up to kmer_auto_max_gb GiB per library,\n'
            '# "on" forces k-mer screening (with automatic direct fallback on <3 hits), "off" disables k-mer screening.\n'
            'kmer_mode = "auto"\n'
            'kmer_auto_max_gb = 40.0\n'
        )
        legacy_2c32af65 = (
            '# CGAT Server: edit the local tools/gapfill.toml, not this packaged template.\n'
            '# If tools/gapfill.toml does not exist, create it by copying this file.\n'
            '# You can edit [degap] (gap filling) and/or [degap.telomere] (telomere extension) independently.\n'
            '# The next DEGAP run snapshots the installed file into the prepared workspace.\n'
            '# 不加命令行参数。请复制本模板为安装目录中的 tools/gapfill.toml 后编辑，不改此模板。\n'
            '# 可分别调整 [degap]（补洞）与 [degap.telomere]（端粒延伸）参数；未在 [degap.telomere] 单独指定的项继承 [degap]。\n'
            '# 工作区副本在开始 DEGAP（含端粒延伸）时自动对齐；安装目录不可用时，沿用最后保存的副本。\n'
            '\n'
            '[degap]\n'
            '# Per gap, left and right share this many attempts, including unsuccessful attempts.\n'
            '# 每处缺口左右合计；正常失败也计数。使用正整数，或 "unlimited" 取消此限制。\n'
            'max_extension_rounds = 10\n'
            '\n'
            '# A cumulative budget in bp, not a gap-size filter. The last complete attempt may cross it.\n'
            '# 使用正整数（bp），或 "unlimited"。仅在一次尝试完成后检查预算，最后一轮可能越过它。\n'
            'max_extension_bp = 500000\n'
            '\n'
            '# true enables candidate-read k-mer filtering before alignment; false disables it.\n'
            '# true 开启候选 reads 的 k-mer 过滤；false 关闭。\n'
            'kmer_filter = true\n'
            '\n'
            '# K-mer filtering policy: "auto" uses direct minimap2 up to kmer_auto_max_gb GiB per library,\n'
            '# "on" forces k-mer screening (with automatic direct fallback on <3 hits), "off" disables k-mer screening.\n'
            'kmer_mode = "auto"\n'
            'kmer_auto_max_gb = 40.0\n'
            '\n'
            '[degap.telomere]\n'
            '# TelSeeker-specific overrides (defaults to 1 Mb extension budget, matching DEGAP2.0 TelSeeker).\n'
            '# Settings omitted here inherit from [degap].\n'
            '# TelSeeker 端粒延伸专用覆盖项（默认单端最大累计延伸 1 Mb，与 DEGAP2.0 TelSeeker 保持一致）；未列出的项继承 [degap]。\n'
            'max_extension_rounds = 10\n'
            'max_extension_bp = 1000000\n'
        )
        legacy_4gb_10r = (
            '# CGAT Server: edit the local tools/gapfill.toml, not this packaged template.\n'
            '# If tools/gapfill.toml does not exist, create it by copying this file.\n'
            '# You can edit [degap] (gap filling) and/or [degap.telomere] (telomere extension) independently.\n'
            '# The next DEGAP run snapshots the installed file into the prepared workspace.\n'
            '# 不加命令行参数。请复制本模板为安装目录中的 tools/gapfill.toml 后编辑，不改此模板。\n'
            '# 可分别调整 [degap]（补洞）与 [degap.telomere]（端粒延伸）参数；未在 [degap.telomere] 单独指定的项继承 [degap]。\n'
            '# 工作区副本在开始 DEGAP（含端粒延伸）时自动对齐；安装目录不可用时，沿用最后保存的副本。\n'
            '\n'
            '[degap]\n'
            '# Per gap, left and right share this many attempts, including unsuccessful attempts.\n'
            '# 每处缺口左右合计；正常失败也计数。使用正整数，或 "unlimited" 取消此限制。\n'
            'max_extension_rounds = 10\n'
            '\n'
            '# A cumulative budget in bp, not a gap-size filter. The last complete attempt may cross it.\n'
            '# 使用正整数（bp），或 "unlimited"。仅在一次尝试完成后检查预算，最后一轮可能越过它。\n'
            'max_extension_bp = 500000\n'
            '\n'
            '# true enables candidate-read k-mer filtering before alignment; false disables it.\n'
            '# true 开启候选 reads 的 k-mer 过滤；false 关闭。\n'
            'kmer_filter = true\n'
            '\n'
            '# K-mer filtering policy: "auto" uses direct minimap2 for pools <= kmer_auto_max_gb GiB (default 4.0 GiB)\n'
            '# and fast rg K-mer screening for larger pools (with automatic direct minimap2 fallback on <3 hits);\n'
            '# "on" forces k-mer screening, "off" disables k-mer screening.\n'
            '# K-mer 过滤策略："auto" 在单平台池 <= kmer_auto_max_gb GiB（默认 4.0 GiB）时直接 minimap2 比对，\n'
            '# 超过阈值时启用高速 rg K-mer 预筛（命中 <3 条 reads 时自动回退直接比对）；"on" 强制开启，"off" 关闭。\n'
            'kmer_mode = "auto"\n'
            'kmer_auto_max_gb = 4.0\n'
            '\n'
            '[degap.telomere]\n'
            '# TelSeeker-specific overrides (defaults to 1 Mb extension budget, matching DEGAP2.0 TelSeeker).\n'
            '# Settings omitted here inherit from [degap].\n'
            '# TelSeeker 端粒延伸专用覆盖项（默认单端最大累计延伸 1 Mb，与 DEGAP2.0 TelSeeker 保持一致）；未列出的项继承 [degap]。\n'
            'max_extension_rounds = 10\n'
            'max_extension_bp = 1000000\n'
        )
        legacy_blobs = {
            '241455fb2c6300c5c95d2e63acd4e12e3a95542cc6bb53c1d0760645cbeb8bd8': legacy_header.encode('utf-8'),
            'eeab8d1a85e215fbd027ac46a72e2410716bb00ce58259ec29d0d72437694ad3': (
                legacy_header
                + legacy_kmer_auto
                + '\n# Whole-genome interior read subtraction: "off" (default), "shadow" (audit only), or "auto" (subtract interior reads).\n'
                'read_subtraction = "off"\n'
            ).encode('utf-8'),
            '30d9b29779828fb611dce7877760ad61834081edb9d36272a13503c87d7581b7': (
                legacy_header + legacy_kmer_auto
            ).encode('utf-8'),
            '2db9198426360661e62e46cff04ba9b2f6b75a1e1b9e52a704be2df77014c564': legacy_2c32af65.encode('utf-8'),
            '0123f48cff1f0172d189fd7bd6eb8591af4d0692b47cde231eafb208fb8ff86e': legacy_4gb_10r.encode('utf-8'),
        }
        self.assertEqual(set(legacy_blobs), set(presets._LEGACY_DEFAULT_TEMPLATE_SHAS))
        for expected_sha, blob in legacy_blobs.items():
            self.assertEqual(hashlib.sha256(blob).hexdigest(), expected_sha)
            with self.subTest(legacy_sha=expected_sha), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                root, installed = base / 'workspace', base / 'installed'
                workspace(root)
                layout = presets.WorkspaceLayout.detect(root)
                copy = presets.workspace_file(layout)
                copy.parent.mkdir(parents=True, exist_ok=True)

                # 1. Standalone/offline workspace holding an unedited legacy snapshot still gets 1 Mb for TelSeeker, 4.0 GiB kmer_auto_max_gb, and 20 rounds
                copy.write_bytes(blob)
                self.assertEqual(presets.effective(root)['max_extension_bp'], 500000)
                self.assertEqual(presets.effective(root)['max_extension_rounds'], 20)
                self.assertEqual(presets.effective(root)['kmer_auto_max_gb'], 4.0)
                self.assertEqual(presets.effective_telomere(root)['max_extension_bp'], 1000000)
                self.assertEqual(presets.effective_telomere(root)['max_extension_rounds'], 20)
                self.assertEqual(presets.effective_telomere(root)['kmer_auto_max_gb'], 4.0)

                # 2. sync_workspace() upgrades an unedited legacy installed/tools/gapfill.toml to current TEMPLATE
                binding = layout.path('.prepare_lib/server-tools.path')
                binding.parent.mkdir(parents=True, exist_ok=True)
                binding.write_text(str(installed) + '\n')
                (installed / 'tools').mkdir(parents=True)
                (installed / 'run.sh').touch()
                installed_cfg = installed / 'tools/gapfill.toml'
                installed_cfg.write_bytes(blob)
                synced = presets.sync_workspace(root)
                self.assertEqual(synced['max_extension_bp'], 500000)
                self.assertEqual(synced['kmer_auto_max_gb'], 4.0)
                self.assertEqual(copy.read_bytes(), presets.TEMPLATE.read_bytes())
                self.assertEqual(installed_cfg.read_bytes(), blob)  # never mutates installation
                self.assertEqual(presets.effective_telomere(root)['max_extension_bp'], 1000000)
                self.assertEqual(presets.effective_telomere(root)['kmer_auto_max_gb'], 4.0)

        # 3. Genuine user-edited [degap] max_extension_bp = 500000 / kmer_auto_max_gb = 25.0 still overrides BOTH
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'workspace'
            workspace(root)
            layout = presets.WorkspaceLayout.detect(root)
            copy = presets.workspace_file(layout)
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(b'# user explicit cap\n[degap]\nmax_extension_bp = 500000\nkmer_auto_max_gb = 25.0\n')
            self.assertEqual(presets.effective(root)['max_extension_bp'], 500000)
            self.assertEqual(presets.effective(root)['kmer_auto_max_gb'], 25.0)
            self.assertEqual(presets.effective_telomere(root)['max_extension_bp'], 500000)
            self.assertEqual(presets.effective_telomere(root)['kmer_auto_max_gb'], 25.0)
