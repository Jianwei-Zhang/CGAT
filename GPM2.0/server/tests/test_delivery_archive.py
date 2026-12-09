from __future__ import annotations

import gzip
import hashlib
import os
import json
from pathlib import Path
import shlex
import shutil
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch as verify_env
import zipfile
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[2]
TOOLS = PROJECT / 'server/tools'
sys.path.insert(0, str(TOOLS))
from delivery_archive import archive_options, create_archive, delivery_path, validate_tar_archive
from server_report import (
    _validate_delivery_archive, embed_report_in_delivery_archives, finalize_delivery_archives_from_staging,
)
import test_run_all_runner as runner_fixture


class DeliveryArchiveTests(unittest.TestCase):
    def test_legacy_format_and_allocated_thread_budget(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'gpm_server'
            (root / 'metadata').mkdir(parents=True)
            self.assertEqual(archive_options(root), ('zip', 1))
            options = root / 'metadata/prepare_options.tsv'
            for requested, available, expected in [(32, 32, 32), (32, 4, 4), (4, 32, 4)]:
                options.write_text(f'key\tvalue\narchive_format\ttar.gz\nthreads\t{requested}\n')
                with patch('delivery_archive.os.sched_getaffinity', return_value=set(range(available)), create=True):
                    self.assertEqual(archive_options(root), ('tar.gz', expected))
            self.assertEqual(delivery_path(root, 'light').name, 'gpm_server.light.tar.gz')

    def test_custom_workspace_basename_is_archive_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staging = root / 'staging' / 'run01'
            (staging / 'report').mkdir(parents=True)
            (staging / 'report/report.html').write_text('final report')
            for format_name in ['tar.gz', 'zip']:
                with self.subTest(format_name=format_name):
                    output = root / ('run01.' + format_name)
                    create_archive(staging, output, format_name, 2)
                    required = {'run01/report/report.html'}
                    if format_name == 'tar.gz':
                        validate_tar_archive(output, required)
                        with tarfile.open(output) as archive:
                            names = archive.getnames()
                    else:
                        with zipfile.ZipFile(output) as archive:
                            self.assertIsNone(archive.testzip())
                            names = archive.namelist()
                    self.assertTrue(required.issubset(names))
                    self.assertTrue(all(name.split('/')[0] == 'run01' for name in names))
                    self.assertFalse(any(name.startswith('gpm_server/') for name in names))

    def test_missing_compressor_and_corrupt_gzip_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staging = root / 'gpm_server'
            staging.mkdir()
            (staging / 'payload').write_bytes(b'genome' * 10000)
            output = root / 'delivery.tar.gz'
            with patch('delivery_archive.shutil.which', return_value=None):
                with self.assertRaisesRegex(RuntimeError, 'server/install.sh'):
                    create_archive(staging, output, 'tar.gz', 2)
            create_archive(staging, output, 'tar.gz', 2)
            validate_tar_archive(output, {'gpm_server/payload'})
            data = bytearray(output.read_bytes())
            data[-8] ^= 1  # gzip CRC, after the tar EOF
            output.write_bytes(data)
            with self.assertRaises(gzip.BadGzipFile):
                validate_tar_archive(output, {'gpm_server/payload'})

    @verify_env.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_tar_integrity_and_receipt_share_one_read_and_refuse_a_replaced_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staging = root / 'sample'
            staging.mkdir()
            (staging / 'random').write_bytes(os.urandom(2 * 1024 * 1024))
            archive = root / 'sample.tar.gz'
            create_archive(staging, archive, 'tar.gz', 1)
            # Even legal padding after the gzip trailer belongs to the archive SHA.
            with archive.open('ab') as stream:
                stream.write(bytes(1024))
            expected = hashlib.sha256(archive.read_bytes()).hexdigest()
            with patch('server_report.digest', side_effect=AssertionError('second read of tar.gz')):
                proof = _validate_delivery_archive(archive, {'sample/random'}, 'tar.gz')
                dest = root / 'published.tar.gz'
                proof.before_publish(archive)
                archive.rename(dest)
                self.assertEqual(proof.receipt(dest)['sha256'], expected)
                previous = dest.stat()
                shutil.copyfile(dest, archive)
                os.utime(archive, ns=(previous.st_atime_ns, previous.st_mtime_ns))
                os.replace(archive, dest)
                with self.assertRaisesRegex(ValueError, 'differs'):
                    proof.receipt(dest)

    def test_invalid_compressor_frames_do_not_replace_previous_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging = root / 'sample'; staging.mkdir()
            (staging / 'payload').write_text('sample')
            output = root / 'delivery'
            output.write_bytes(b'previous delivery')
            for fmt, emitted in [('tar.gz', b'\x1f\x8b'), ('zip', b'PK\x03\x04'),
                                 ('tar.gz', gzip.compress(b'wrong ISIZE')),
                                 ('zip', b'PK\x03\x04' + b'PK\x05\x06' + bytes(18))]:
                with self.subTest(fmt=fmt, length=len(emitted)):
                    compressor = root / ('zip' if fmt == 'zip' else 'pigz')
                    compressor.write_text(f'#!{sys.executable}\nimport sys\n' +
                                          ('sys.stdin.buffer.read()\n' if fmt == 'tar.gz' else '') +
                                          f'sys.stdout.buffer.write({emitted!r})\n')
                    compressor.chmod(0o755)
                    with patch.dict(os.environ, PATH=str(root)), self.assertRaisesRegex(ValueError, 'frame'):
                        create_archive(staging, output, fmt, 1)
                    self.assertEqual(output.read_bytes(), b'previous delivery')
                    bad = root / 'bad'; bad.write_bytes(emitted)
                    with self.assertRaisesRegex(ValueError, 'frame'):
                        _validate_delivery_archive(bad, set(), fmt)

    def test_tar_count_includes_padding_and_zip64_bounds_are_checked(self):
        from delivery_archive import validate_frame
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            framed = root/'archive'
            framed.write_bytes(gzip.compress(bytes(10240)))
            validate_frame(framed, 'tar.gz', 10240 + (1 << 32))
            with self.assertRaisesRegex(ValueError, 'frame'):
                validate_frame(framed, 'tar.gz', 10240 - 512)
            with patch.object(zipfile, 'ZIP64_LIMIT', 1), zipfile.ZipFile(framed, 'w') as z:
                z.writestr('small', 'contents')
                z.comment = b'with archive comment'
            validate_frame(framed, 'zip')
            damaged = bytearray(framed.read_bytes())
            locator = damaged.index(b'PK\x06\x07')
            damaged[locator+8:locator+16] = (2**63).to_bytes(8, 'little')
            framed.write_bytes(damaged)
            with self.assertRaisesRegex(ValueError, 'frame'):
                validate_frame(framed, 'zip')

    def test_legacy_attachment_preserves_compressed_file_sha(self):
        import server_report
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'workspace'; root.mkdir()
            (root / 'payload').write_bytes(b'example')
            paths = []
            for fmt in ('tar.gz', 'zip'):
                path = root.parent / ('legacy.' + fmt)
                create_archive(root, path, fmt, 1)
                paths.append(path)
            report = root / 'report'; report.mkdir()
            for name in ('manifest.json', 'report.html', 'render_report.py'):
                (report/name).write_text(name)
            with patch.object(server_report, 'digest', wraps=server_report.digest) as read:
                receipts = embed_report_in_delivery_archives(root, paths)
            self.assertEqual(read.call_count, 1)  # ZIP only; tar already has the compressor digest
            self.assertIn('legacy.zip', read.call_args.args[0].name)
            self.assertEqual([r['sha256'] for r in receipts], [hashlib.sha256(p.read_bytes()).hexdigest() for p in paths])

    def test_single_pass_finalization_keeps_old_archives_on_second_build_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = root / 'gpm_server'
            (server / 'metadata').mkdir(parents=True)
            (server / 'metadata/prepare_options.tsv').write_text(
                'key\tvalue\narchive_format\tzip\nthreads\t2\n'
            )
            report = server / 'report'
            report.mkdir()
            for name in ('manifest.json', 'report.html', 'render_report.py'):
                (report / name).write_text(name, encoding='utf-8')
            deliveries = []
            for kind, suffix in [('full', ''), ('light', '.light')]:
                staging = root / f'.gpm_server.delivery-staging/{kind}/gpm_server'
                staging.mkdir(parents=True)
                (staging / 'payload.txt').write_text(kind, encoding='utf-8')
                archive = root / f'gpm_server{suffix}.zip'
                archive.write_bytes((kind + '-old').encode())
                deliveries.append((archive, staging))
            before = [path.read_bytes() for path, _ in deliveries]
            calls = []

            def fail_second(staging, output, format_name, threads):
                calls.append(staging)
                if len(calls) == 2:
                    raise RuntimeError('second archive failed')
                create_archive(staging, output, format_name, threads)

            with patch('server_report.create_archive', side_effect=fail_second):
                with self.assertRaisesRegex(RuntimeError, 'second archive failed'):
                    finalize_delivery_archives_from_staging(server, deliveries)
            self.assertEqual(len(calls), 2)
            self.assertEqual([path.read_bytes() for path, _ in deliveries], before)
            for _, staging in deliveries:
                self.assertTrue(staging.is_dir())
                self.assertFalse((staging / 'report').exists())
            self.assertFalse(list(root.glob('.*.complete.*.tmp')))

    def test_tar_pipeline_embeds_final_report_and_rebuilds_without_duplicates(self):
        helper = runner_fixture.RunAllRunnerTests()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = helper.make_workspace(root, [('package_full', 'true'), ('package_light', 'true')])
            shutil.copytree(PROJECT / 'tests/fixtures/grt_contract_v2/valid/gpm_server', server, dirs_exist_ok=True)
            shutil.copytree(TOOLS, server / '.prepare_lib/tools', ignore=shutil.ignore_patterns('__pycache__'))
            shutil.copytree(PROJECT / 'server/contracts', server / '.prepare_lib/contracts')
            (server / 'metadata/prepare_options.tsv').write_text('key\tvalue\narchive_format\ttar.gz\nthreads\t4\n')
            for unit, name in [('package_full', 'package_full_zip.sh'), ('package_light', 'package_light_zip.sh')]:
                shutil.copyfile(PROJECT / 'server/templates' / name, server / name)
                (server / 'commands' / (unit + '.sh')).write_text('#!/bin/bash\nexec bash ' + shlex.quote(str(server / name)) + '\n')
            for attempt in range(2):
                result = helper.run_runner(server)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('gpm_server.light.tar.gz', result.stdout)
                self.assertEqual(result.stdout.count('Compressing tar.gz:'), 2)
                for kind in ['full', 'light']:
                    path = delivery_path(server, kind)
                    required = {'gpm_server/report/' + name for name in ['manifest.json', 'report.html', 'render_report.py']}
                    validate_tar_archive(path, required)
                    with tarfile.open(path) as archive:
                        self.assertEqual(archive.getnames().count('gpm_server/report/manifest.json'), 1)
                        manifest = json.load(archive.extractfile('gpm_server/report/manifest.json'))
                        self.assertEqual(manifest['status'], 'success')
                        self.assertEqual(any(name.endswith('.fa') for name in archive.getnames()), kind == 'full')
                        self.assertFalse(any('.fastq' in name for name in archive.getnames()))
            # An embedding error must leave both prior deliveries intact.
            paths = [delivery_path(server, kind) for kind in ['full', 'light']]
            original = [path.read_bytes() for path in paths]
            with self.assertRaisesRegex(ValueError, 'already contains a report'):
                embed_report_in_delivery_archives(server, paths)
            self.assertEqual([path.read_bytes() for path in paths], original)
            self.assertFalse(list(root.glob('.*.tmp')))

    def test_pigz_defaults_to_level_1_and_honors_or_rejects_compress_level_env(self):
        from delivery_archive import ARCHIVE_COMPRESS_LEVEL_ENV, archive_compress_level

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staging = root / 'sample'
            staging.mkdir()
            (staging / 'payload.fa').write_bytes(b'>chr1\n' + b'ACGT' * 4096 + b'\n')
            output = root / 'sample.tar.gz'
            real_pigz = shutil.which('pigz')
            self.assertIsNotNone(real_pigz)
            seen_argv = []
            real_popen = __import__('subprocess').Popen

            def record_popen(cmd, *args, **kwargs):
                seen_argv.append(list(cmd))
                return real_popen(cmd, *args, **kwargs)

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop(ARCHIVE_COMPRESS_LEVEL_ENV, None)
                self.assertEqual(archive_compress_level(), '1')
                with patch('delivery_archive.subprocess.Popen', side_effect=record_popen):
                    sha = create_archive(staging, output, 'tar.gz', 2)
                self.assertEqual(sha, hashlib.sha256(output.read_bytes()).hexdigest())
                self.assertEqual(seen_argv[-1][:4], [real_pigz, '-1', '-p', '2'])
                validate_tar_archive(output, {'sample/payload.fa'})

            for configured in ('3', '6', '9'):
                with patch.dict(os.environ, {ARCHIVE_COMPRESS_LEVEL_ENV: configured}):
                    self.assertEqual(archive_compress_level(), configured)
                    with patch('delivery_archive.subprocess.Popen', side_effect=record_popen):
                        sha = create_archive(staging, output, 'tar.gz', 2)
                    self.assertEqual(sha, hashlib.sha256(output.read_bytes()).hexdigest())
                    self.assertEqual(seen_argv[-1][:4], [real_pigz, f'-{configured}', '-p', '2'])
                    validate_tar_archive(output, {'sample/payload.fa'})

            previous_bytes = output.read_bytes()
            for invalid in ('0', '10', '-1', 'fast', '1.5', '   '):
                with self.subTest(invalid=invalid), patch.dict(os.environ, {ARCHIVE_COMPRESS_LEVEL_ENV: invalid}):
                    with self.assertRaisesRegex(ValueError, ARCHIVE_COMPRESS_LEVEL_ENV):
                        archive_compress_level()
                    with self.assertRaisesRegex(ValueError, ARCHIVE_COMPRESS_LEVEL_ENV):
                        create_archive(staging, output, 'tar.gz', 2)
                    self.assertEqual(output.read_bytes(), previous_bytes)
