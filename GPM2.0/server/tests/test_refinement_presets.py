"""Workspace-local parameter alignment, validation and native recipe evidence."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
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
