"""Workspace-local parameter alignment, validation and native recipe evidence."""
from pathlib import Path
import os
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
                'max_extension_rounds': 10,
                'max_extension_bp': 500000,
                'kmer_filter': True,
                'kmer_mode': 'auto',
                'kmer_auto_max_gb': 40.0,
                'read_subtraction': 'auto',
            },
        )
        self.assertEqual(degap.command[degap.command.index('--kmer-mode') + 1], 'auto')
        self.assertEqual(degap.command[degap.command.index('--kmer-auto-max-gb') + 1], '40.0')
        self.assertNotIn('--kmer_filter', degap.command)
        for option, expected in (('--MaximumExtensionRound', '10'), ('--MaximumExtensionLength', '500000')):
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
                'kmer_auto_max_gb': 40.0,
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
        self.assertEqual(gap_defaults['max_extension_rounds'], 10)
        self.assertEqual(tel_defaults['max_extension_bp'], 1000000)
        self.assertEqual(tel_defaults['max_extension_rounds'], 10)
        self.assertEqual(tel_defaults['kmer_mode'], 'auto')
        self.assertTrue(tel_defaults['kmer_filter'])
        self.assertEqual(tel_defaults['kmer_auto_max_gb'], 40.0)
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
            self.assertEqual(cmd[cmd.index('--MaximumExtensionRound') + 1], '10')
            self.assertEqual(recipe['degap_presets']['max_extension_bp'], 1000000)
