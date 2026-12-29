"""Local synthetic publication tests. No native engine or cluster timing."""
import errno
import hashlib
import json
import os
from pathlib import Path
import statistics
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import run_orchestration as orchestration
import test_refinement_commit as fixture
import test_highcopy_fallback as highcopy
import job_final_catalog as catalog
import post_lgz_refinement as worker
import refinement_batch as batch
import refinement_commit as live_commit
import refinement_delivery as delivery
import runtime_verification as verification
from lgz_core import final_fallback as fallback, common
from run_all_runner import WorkspaceLock
from test_refinement_native import workspace
from workspace_layout import initialize_workspace, WorkspaceLayout

commit = fixture.commit
LARGE = 16 << 20


def write_large(path):
    with path.open('wb') as stream:
        stream.write(b'>chr1\n')
        for _ in range(256):
            stream.write((b'ACGT' * 15 + b'\n') * 1080)


def publication(case):
    h = fixture.RefinementCommitTests()
    h.setUp()
    case.addCleanup(h.doCleanups)
    final = Path(h.result['staging'])
    assembly = final / 'assembly.fa'
    write_large(assembly)
    prov = h.result['provenance']
    prov['artifacts']['assembly.fa'] = commit.digest(assembly)
    (final / 'provenance.json').write_text(json.dumps(prov))
    marker = next(h.root.glob('04_refinement/*/02_jobs/*/invocation.json'))
    marker.write_text(json.dumps(dict(json.loads(marker.read_text()), provenance_sha256=commit.digest(final / 'provenance.json'))))
    h.report = fixture.reports.build_tool_report(h.root, h.result)
    (h.delivery / 'report.sha256').write_text(h.report['manifest_sha256'])
    return h, assembly


class Publication(unittest.TestCase):
    def test_publish_microbenchmark(self):
        # The report builder has already hashed the stage. Count both calls and
        # actual stable byte reads (the orchestration memo can satisfy a call).
        timings = []
        for _ in range(3):
            h, assembly = publication(self)
            with patch.object(commit, 'digest', wraps=commit.digest) as calls, \
                    patch.object(orchestration, '_sha256_read', wraps=orchestration._sha256_read) as reads:
                start = time.perf_counter()
                receipt = h.publish()
                timings.append(time.perf_counter() - start)
            count = sum(Path(c.args[0]).name == 'assembly.fa' for c in calls.call_args_list)
            actual = sum(Path(c.args[0][0]).name == 'assembly.fa' for c in reads.call_args_list)
            if not verification.strict_verify():
                self.assertEqual(count, 1)
                self.assertEqual(actual, 0)
            else:
                self.assertGreaterEqual(actual, 1)
            self.assertTrue(assembly.samefile(h.root / '05_final/01_degap/assembly.fa'))
            self.assertEqual(receipt['areas']['final']['new']['files']['assembly.fa'], commit.digest(assembly))
        print(f'W5 {assembly.stat().st_size} bytes: digest calls={count}, reads={actual}, median={statistics.median(timings):.4f}s')

    def test_copy_fallback_and_strict_parity(self):
        inventories = []
        for mode in ('0', '1'):
            h, assembly = publication(self)
            with patch.dict(os.environ, CGAT_STRICT_VERIFY=mode), \
                    patch.object(commit.os, 'link', side_effect=OSError(errno.EXDEV, 'cross-device')), \
                    patch.object(commit, 'validate_set', wraps=commit.validate_set) as validate:
                receipt = h.publish()
            self.assertEqual(validate.call_count, 1 + int(mode))
            live = h.root / '05_final/01_degap/assembly.fa'
            self.assertFalse(live.samefile(assembly))
            self.assertEqual(commit.digest(assembly), commit.digest(live))
            inventories.append(receipt['areas']['final']['new'])
        self.assertEqual(inventories[0], inventories[1])

    def test_tamper_and_invalid_entries_rejected(self):
        for mode in ('0', '1'):
            with self.subTest(mode=mode), patch.dict(os.environ, CGAT_STRICT_VERIFY=mode):
                h, assembly = publication(self)
                with assembly.open('r+b') as stream:
                    stream.seek(100)
                    stream.write(b'Z')
                with self.assertRaisesRegex(commit.PublicationError, 'artifact changed'):
                    h.publish()
                assembly.rename(assembly.with_suffix('.other'))
                assembly.symlink_to(assembly.with_suffix('.other'))
                with self.assertRaisesRegex(commit.PublicationError, 'symlink'):
                    h.publish()
                assembly.unlink()
                os.mkfifo(assembly)
                with self.assertRaisesRegex(commit.PublicationError, 'non-regular'):
                    h.publish()
                self.assertIsNone(commit.current_publication(h.root, 'degap'))

    def test_mid_prepare_mutation_detected_and_rollback_isolated(self):
        h, assembly = publication(self)
        stage = commit._stage_tree

        def corrupt(*args):
            stamps = stage(*args)
            if args[1].name == 'final':
                with assembly.open('ab') as stream:
                    stream.write(b'X')
            return stamps

        with patch.object(commit, '_stage_tree', side_effect=corrupt), self.assertRaisesRegex(ValueError, 'changed'):
            h.publish()
        self.assertIsNone(commit.current_publication(h.root, 'degap'))
        h, assembly = publication(self)
        old = h.publish()
        (h.delivery / 'extra').touch()
        with patch.object(commit, '_commit_pointer', side_effect=fixture.ProcessStopped), self.assertRaises(fixture.ProcessStopped):
            h.publish()
        commit.recover_publication(h.root, h.lock, 'degap', fixture.fixture_delivery_validator)
        new = commit.current_publication(h.root, 'degap')
        self.assertNotEqual(new['transaction'], old['transaction'])
        commit.undo_batch_publication(h.root, h.lock, new)
        self.assertEqual(commit.current_publication(h.root, 'degap'), old)
        self.assertTrue(assembly.samefile(h.root / '05_final/01_degap/assembly.fa'))

    def test_release_requires_exact_stage_and_live(self):
        for changed in ('private', 'live', None):
            h, assembly = publication(self)
            receipt = h.publish()
            receipt['delivery_validation']['generation_sha256'] = 'a'*64
            if changed:
                path = assembly if changed == 'private' else h.root / '05_final/01_degap/assembly.fa'
                path.unlink()
                path.write_bytes(b'>bad\nA\n')
            with patch.object(commit, 'digest', wraps=commit.digest) as calls:
                commit.release_published_stages(WorkspaceLayout.detect(h.root), 'degap', h.result, {'report': h.report},
                                                receipt, h.delivery, {'batch_id': 'b'*32})
            self.assertEqual(assembly.exists(), bool(changed))
            if changed is None and not verification.strict_verify():
                self.assertFalse(any(c.args[0].name == 'assembly.fa' for c in calls.call_args_list))

    def test_sync_barrier_deduplicates_and_propagates_failure(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for i in range(36):
            (root / str(i)).touch()
        os.link(root / '1', root / 'alias')
        with patch.object(commit, '_sync_file') as sync:
            commit.sync_tree(root)
            self.assertEqual(sync.call_count, 36)
        with patch.object(commit, '_sync_file', side_effect=OSError('flush')), self.assertRaisesRegex(OSError, 'flush'):
            commit.sync_tree(root)

    def test_many_small_files_immutable_delivery_hardlinks_and_single_pass_digest(self):
        h, assembly = publication(self)
        gen = 'a' * 64
        imm = h.root / '.runtime/refinement/delivery/degap' / h.result['run_id'] / gen
        imm.mkdir(parents=True)
        for src in h.delivery.iterdir():
            (imm / src.name).write_bytes(src.read_bytes())
        light = imm / 'light'
        light.mkdir()
        n_small = 120
        for i in range(n_small):
            (light / f'item_{i:04d}.json').write_text(json.dumps({'i': i}))
        h.delivery = imm
        with patch.object(commit, 'digest', wraps=commit.digest) as calls:
            receipt = h.publish()
        delivery_calls = [c.args[0] for c in calls.call_args_list if 'item_' in Path(c.args[0]).name]
        if not verification.strict_verify():
            self.assertEqual(len(delivery_calls), n_small)
        else:
            self.assertGreaterEqual(len(delivery_calls), n_small * 2)
        self.assertTrue((light / 'item_0000.json').samefile(h.root / '07_delivery/01_degap/light/item_0000.json'))
        self.assertNotIn('large_file_stats', receipt['areas']['delivery'])
        # Releasing staging right after commit reuses verified 5-tuple stamps (0 digests in fast mode).
        receipt['delivery_validation']['generation_sha256'] = gen
        with patch.object(commit, 'digest', wraps=commit.digest) as rel_calls:
            commit.release_published_stages(
                WorkspaceLayout.detect(h.root), 'degap', h.result, {'report': h.report},
                receipt, imm, {'batch_id': 'c' * 32},
            )
        self.assertFalse(imm.exists())
        if not verification.strict_verify():
            self.assertEqual([c.args[0] for c in rel_calls.call_args_list if 'item_' in Path(c.args[0]).name], [])
        self.assertTrue((h.root / '07_delivery/01_degap/light/item_0000.json').is_file())

    def test_small_file_restored_mtime_tamper_rejected_during_prepare(self):
        h, _ = publication(self)
        gen = 'd' * 64
        imm = h.root / '.runtime/refinement/delivery/degap' / h.result['run_id'] / gen
        imm.mkdir(parents=True)
        for src in h.delivery.iterdir():
            (imm / src.name).write_bytes(src.read_bytes())
        victim = imm / 'small.json'
        victim.write_text('{"v": 1}')
        h.delivery = imm
        stage = commit._stage_tree

        def tamper(*args):
            stamps = stage(*args)
            if args[1].name == 'delivery':
                st = victim.stat()
                victim.write_text('{"v": 2}')
                os.utime(victim, ns=(st.st_atime_ns, st.st_mtime_ns))
            return stamps

        with patch.object(commit, '_stage_tree', side_effect=tamper), self.assertRaisesRegex(ValueError, 'changed'):
            h.publish()
        self.assertIsNone(commit.current_publication(h.root, 'degap'))


class Catalog(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'job'
        self.layout = initialize_workspace(self.root, job_outputs=True)
        self.lock = WorkspaceLock(self.root, 'w5')
        self.lock.acquire()
        self.addCleanup(self.lock.release)
        home = self.layout.path('05_final/00_lgz')
        home.mkdir(parents=True)
        self.source = home / 'assembly.fa'
        write_large(self.source)
        (home / 'provenance.json').write_text('{"tool":"lgz","status":"lgz_only_baseline"}')
        self.sha = commit.digest(self.source)
        self.name = 'job.lgz.fa'
        self.public = self.root / '05_final' / self.name
        self.owner = self.layout.path(f'{catalog.OWNERS}/{self.name}.json')
        commit.durable_json(self.layout.path('.runtime/refinement/lgz_baseline.json'), dict(
            state='committed', schema='cgat.lgz-baseline-publication', files=commit.inventory(home),
            binding={'final_path_sha256': 'a'*64}, fasta_stat=verification.file_stat_stamp(self.source)))
        catalog.publish_catalog(self.root, self.lock, 'first', {})
        self.assertEqual(commit.read_json(self.owner)['fasta_stat'], verification.file_stat_stamp(self.public))
        # Replace the source inode, leaving a separately owned public name.
        new = self.source.with_suffix('.new')
        write_large(new)
        new.replace(self.source)

    def test_single_preflight_and_stamp_reuse(self):
        with patch.object(catalog, '_inspect_entry', wraps=catalog._inspect_entry) as inspect, \
                patch.object(catalog, 'sha256_file', wraps=catalog.sha256_file) as digest:
            catalog.publish_catalog(self.root, self.lock, 'second', {})
        self.assertEqual([c.args[1] for c in inspect.call_args_list], [self.name, 'results.tsv'])
        self.assertEqual(sum(c.args[0] == self.public for c in digest.call_args_list), int(verification.strict_verify()))
        self.assertTrue(self.public.samefile(self.source))

    def test_old_receipt_and_race_guard(self):
        commit.durable_json(self.owner, {'next': self.sha})
        with patch.object(catalog, 'sha256_file', wraps=catalog.sha256_file) as digest:
            inspection = catalog._inspect_entry(self.layout, self.name, self.sha, self.source)
            digest.assert_called_once_with(self.public)
        self.public.write_text('user file')
        with self.assertRaisesRegex(live_commit.PublicationError, 'changed after inspection'):
            catalog._owned_entry(self.layout, self.name, self.sha, source=self.source, inspection=inspection)
        self.assertEqual(self.public.read_text(), 'user file')

    def test_header_tamper_with_restored_stamp(self):
        st = self.public.stat()
        with self.public.open('r+b') as stream:
            stream.write(b'!')
        os.utime(self.public, ns=(st.st_atime_ns, st.st_mtime_ns))
        with self.assertRaisesRegex(live_commit.PublicationError, 'modified'):
            catalog.publish_catalog(self.root, self.lock, 'bad', {})

    def test_same_size_valid_header_swap_with_restored_mtime_rejected(self):
        st = self.public.stat()
        fake = self.public.with_suffix('.fake')
        fake.write_bytes(self.public.read_bytes()[:100] + b'Z' + self.public.read_bytes()[101:])
        os.utime(fake, ns=(st.st_atime_ns, st.st_mtime_ns))
        fake.replace(self.public)
        with self.assertRaisesRegex(live_commit.PublicationError, 'modified'):
            catalog.publish_catalog(self.root, self.lock, 'swap', {})

    def test_valid_copied_inode_escalates_to_hash_and_succeeds(self):
        st = self.public.stat()
        copied = self.public.with_suffix('.copy')
        copied.write_bytes(self.public.read_bytes())
        os.utime(copied, ns=(st.st_atime_ns, st.st_mtime_ns))
        copied.replace(self.public)
        with patch.object(catalog, 'sha256_file', wraps=catalog.sha256_file) as digest:
            catalog.publish_catalog(self.root, self.lock, 'moved', {})
        self.assertGreaterEqual(sum(c.args[0] == self.public for c in digest.call_args_list), 1)
        self.assertTrue(self.public.samefile(self.source))


class Fallback(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.layout = initialize_workspace(self.tmp / 'job')
        self.q3 = self.layout.path('grt/q/q3.fa')
        self.q3.parent.mkdir(parents=True)

    def test_exact_streamed_bytes_and_identical_sibling_dedup(self):
        case = highcopy.HighCopy()
        case.setUp()
        doc = case.collect()
        records = [('before', 'CA'*51), ('C', case.seq), ('after', 'G'*161)]
        common.write_fasta(self.q3, records)
        sha = common.sha256_file(self.q3)
        refined = self.tmp / 'assembly.fa'
        refined.write_bytes(self.q3.read_bytes())
        path = self.tmp / 'final_path.json'
        lift = dict(kind='retained', baseline_start=0, baseline_end=len(case.seq), output_start=0)
        path.write_text(json.dumps(dict(original_gaps=[dict(gap_id='g', chromosome='C', start=1200, end=1300)],
                                        edits=[], chromosomes=[dict(chr='C', coordinate_lift=[lift])])))
        proof = dict(baseline={'assembly_sha256': sha}, artifacts={'assembly.fa': sha, 'final_path.json': common.sha256_file(path)},
                     fasta_stat=verification.file_stat_stamp(refined))
        with patch.object(fallback, '_sidecars', return_value={fallback.GAP: (doc, '1'*64, sha)}), \
                patch('lgz_core.stage_io.source_catalog', return_value={('D', 'd'): case.donors['t']}):
            results, public = fallback.stage(self.layout, 'batch', {'degap': (refined, proof)}, self.tmp)
        expected = self.tmp / 'legacy.fa'
        resolved, _ = case.resolve(case.seq, doc, mode='lgz_only')
        common.write_fasta(expected, [records[0], ('C', resolved['C']), records[-1]])
        directory = self.tmp / fallback.GAP
        output = directory / 'lgz.provisional.fa'
        self.assertTrue(output.samefile(directory / 'degap.provisional.fa'))
        self.assertEqual(output.read_bytes(), expected.read_bytes())
        self.assertEqual(public['lgz']['sha256'], hashlib.sha256(expected.read_bytes()).hexdigest())
        self.assertEqual(public['degap']['fasta_stat'], verification.file_stat_stamp(output))
        self.assertEqual(json.loads((directory / 'resolution.json').read_bytes()), results[fallback.GAP])

    def test_stamped_q3_and_refined_strict_tamper(self):
        write_large(self.q3)
        sha = common.sha256_file(self.q3)
        checkpoint = self.layout.path('grt/checkpoints/step3.json')
        commit.durable_json(checkpoint, {'output_hashes': {'grt/q/q3.fa': sha}})
        verification.write_stage_stamps(self.layout.root, 'step3', checkpoint, ['grt/q/q3.fa'])
        stamp = fallback._baseline_stamp(self.layout)
        final = self.q3.with_name('final_path.json')
        final.write_text('{}')
        proof = dict(baseline={'assembly_sha256': sha}, fasta_stat=verification.file_stat_stamp(self.q3),
                     artifacts={'assembly.fa': sha, 'final_path.json': common.sha256_file(final)})
        with patch.object(fallback, 'sha256_file', wraps=fallback.sha256_file) as digest:
            self.assertTrue(fallback._verified_fasta(self.q3, sha, stamp))
            fallback._gap_input(None, None, self.q3, proof, sha)
            self.assertEqual(sum(c.args[0] == self.q3 for c in digest.call_args_list), 2 * int(verification.strict_verify()))
        with self.q3.open('r+b') as stream:
            stream.seek(20)
            stream.write(b'X')
        with self.assertRaisesRegex(ValueError, 'binding changed'):
            fallback._gap_input(None, None, self.q3, proof, sha)
        with patch.dict(os.environ, CGAT_STRICT_VERIFY='1'):
            os.utime(self.q3, ns=(0, proof['fasta_stat'][1]))
            self.assertFalse(fallback._verified_fasta(self.q3, sha, proof['fasta_stat']))

    def test_mismatched_step3_checkpoint_stamp_not_trusted(self):
        write_large(self.q3)
        sha = common.sha256_file(self.q3)
        checkpoint = self.layout.path('grt/checkpoints/step3.json')
        commit.durable_json(checkpoint, {'output_hashes': {'grt/q/q3.fa': sha}})
        verification.write_stage_stamps(self.layout.root, 'step3', checkpoint, ['grt/q/q3.fa'])
        other_sha = 'f' * 64
        self.assertIsNone(fallback._baseline_stamp(self.layout, expected_sha=other_sha))
        self.assertFalse(fallback._verified_fasta(self.q3, other_sha, fallback._baseline_stamp(self.layout, expected_sha=other_sha)))

    def test_sibling_dedup_copy_fallback_on_link_error(self):
        case = highcopy.HighCopy()
        case.setUp()
        doc = case.collect()
        records = [('before', 'CA'*51), ('C', case.seq), ('after', 'G'*161)]
        common.write_fasta(self.q3, records)
        sha = common.sha256_file(self.q3)
        refined = self.tmp / 'assembly.fa'
        refined.write_bytes(self.q3.read_bytes())
        path = self.tmp / 'final_path.json'
        lift = dict(kind='retained', baseline_start=0, baseline_end=len(case.seq), output_start=0)
        path.write_text(json.dumps(dict(original_gaps=[dict(gap_id='g', chromosome='C', start=1200, end=1300)],
                                        edits=[], chromosomes=[dict(chr='C', coordinate_lift=[lift])])))
        proof = dict(baseline={'assembly_sha256': sha}, artifacts={'assembly.fa': sha, 'final_path.json': common.sha256_file(path)},
                     fasta_stat=verification.file_stat_stamp(refined))
        with patch.object(fallback, '_sidecars', return_value={fallback.GAP: (doc, '1'*64, sha)}), \
                patch('lgz_core.stage_io.source_catalog', return_value={('D', 'd'): case.donors['t']}), \
                patch.object(fallback.os, 'link', side_effect=OSError(errno.EPERM, 'no hardlinks')):
            _, public = fallback.stage(self.layout, 'batch', {'degap': (refined, proof)}, self.tmp)
        self.assertEqual(public['lgz']['sha256'], public['degap']['sha256'])
        directory = self.tmp / fallback.GAP
        self.assertEqual((directory / 'lgz.provisional.fa').read_bytes(), (directory / 'degap.provisional.fa').read_bytes())

    def test_refined_index_hint_preserves_irregular_wrapping(self):
        for wrap in (60, 47):
            self.q3.write_text('>first\n' + 'C'*wrap + '\n' + 'A'*(101-wrap) + '\n>tail\nG\n')
            with patch.object(fallback, 'FAST_VERIFY_MIN_BYTES', 1), fallback._catalog(
                    self.tmp, self.q3, [{'chr': 'first', 'length': 101}, {'chr': 'tail', 'length': 1}]) as genome:
                self.assertEqual(str(genome['input', 'first']), 'C'*wrap + 'A'*(101-wrap))
                self.assertEqual(str(genome['input', 'tail']), 'G')
            self.assertFalse(Path(str(self.q3) + '.fai').exists())


class Batch(unittest.TestCase):
    def test_parallel_work_ordered_commits_telemetry_and_deferred_overview(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'job'
        groups, _, _ = workspace(root)
        lock = WorkspaceLock(root, 'w5')
        lock.acquire()
        self.addCleanup(lock.release)
        names = ['degap', 'tgsgapcloser']
        coordinator = threading.get_ident()
        commits, endpoints = [], []
        barriers = {k: threading.Barrier(2, timeout=5) for k in ('evidence', 'report', 'delivery')}

        def stage(root, tool, groups, threads, *, run_id):
            return dict(tool=tool, run_id=run_id, staging=str(root / tool), provenance={'accepted_edit_count': 0})

        def evidence(root, result, threads):
            self.assertEqual(threads, 2)
            barriers['evidence'].wait()
            return result['tool']

        def report(root, result):
            barriers['report'].wait()
            return {'tool': result['source_evidence']}

        def build(root, result, report):
            barriers['delivery'].wait()
            self.assertEqual(result['tool'], report['tool'])
            return root / result['tool']

        def publish(root, lock, result, report, directory, validator):
            self.assertEqual(threading.get_ident(), coordinator)
            self.assertTrue(lock.acquired)
            commits.append(result['tool'])
            return dict(transaction=result['run_id'])

        def end(phase, status, execution, **kwargs):
            self.assertEqual(threading.get_ident(), coordinator)
            endpoints.append((phase, status, execution))

        with patch.object(batch, 'sync_workspace'), patch.object(batch, 'find_completed', return_value=None), \
                patch.object(batch, 'stage_refinement', side_effect=stage), patch.object(batch, 'build_source_evidence', side_effect=evidence), \
                patch.object(batch, 'build_tool_report', side_effect=report), patch.object(batch, 'render_overview') as overview, \
                patch.object(delivery, 'build_delivery', side_effect=build), patch.object(live_commit, 'publish_result', side_effect=publish):
            answer = batch.execute_batch(root, groups, 2, tools=','.join(names), render_overview_now=False)
            self.assertEqual(answer['exit_code'], 0, answer)
            answer['batch']['overview'] = {'stale': True}
            with patch.object(batch.telemetry, 'begin', side_effect=lambda unit, source, **kw: source), \
                    patch.object(batch.telemetry, 'end', side_effect=end):
                batch.publish_batch(root, lock, answer, render_overview_now=False)
            self.assertEqual(answer['exit_code'], 0, answer)
            self.assertEqual(commits, names)
            self.assertEqual(endpoints, [('gap.'+name, 'success', 'computed') for name in names])
            self.assertNotIn('overview', answer['batch'])
            overview.assert_not_called()

    def test_heavy_source_evidence_preserves_batch_threads_and_serializes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'job'
        groups, _, _ = workspace(root)
        active = 0
        max_active = 0
        seen_threads = []
        guard = threading.Lock()
        report_barrier = threading.Barrier(2, timeout=5)

        def stage(root, tool, groups, threads, *, run_id):
            return dict(tool=tool, run_id=run_id, staging=str(root / tool), provenance={'accepted_edit_count': 3})

        def evidence(root, result, threads):
            nonlocal active, max_active
            with guard:
                active += 1
                max_active = max(max_active, active)
                seen_threads.append(threads)
            time.sleep(0.05)
            with guard:
                active -= 1
            return {'tool': result['tool'], 'threads': threads}

        use_barrier = False

        def report(root, result):
            if use_barrier:
                report_barrier.wait()
            return {'tool': result['source_evidence']['tool']}

        with patch.object(batch, 'sync_workspace'), patch.object(batch, 'find_completed', return_value=None), \
                patch.object(batch, 'stage_refinement', side_effect=stage), \
                patch.object(batch, 'build_source_evidence', side_effect=evidence), \
                patch.object(batch, 'build_tool_report', side_effect=report), \
                patch.object(batch, 'render_overview'):
            single = batch.execute_batch(root, groups, 4, tools='degap', render_overview_now=False)
            use_barrier = True
            multi = batch.execute_batch(root, groups, 4, tools='degap,tgsgapcloser', render_overview_now=False)
        self.assertEqual(single['exit_code'], 0)
        self.assertEqual(multi['exit_code'], 0)
        self.assertEqual(seen_threads, [4, 4, 4])
        self.assertEqual(max_active, 1)

    def test_worker_renders_overview_once_with_and_without_fallbacks(self):
        from refinement_config import save_request
        for has_fb in (False, True):
            with self.subTest(has_fb=has_fb):
                root = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'job'
                groups, _, _ = workspace(root)
                layout = WorkspaceLayout.detect(root)
                layout.path('metadata/prepare_options.tsv').write_text('key\tvalue\nthreads\t1\n')
                lock = WorkspaceLock(root, 'w5-ov')
                lock.acquire()
                self.addCleanup(lock.release)
                req = save_request(root, {'--gapfill-tools': [['none']]}, 'r' + str(int(has_fb)))
                fake_batch = {'schema': 'cgat.refinement-batch', 'schema_version': 1, 'batch_id': 'e' * 32,
                              'status': 'not_requested', 'tools': {}, 'exit_code': 0}
                overview_file = layout.path('06_report/report.html')
                def fake_overview(r, b, s):
                    for rel in worker.overview_members(layout, b):
                        p = layout.path(rel)
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_text('<html></html>' if rel.endswith('.html') else '{}')
                    return {'report': str(overview_file)}
                with patch.object(worker, '_fast_lgz_ready'), patch('lgz_contract.validate_contract'), \
                        patch.object(worker, 'publish_baseline'), \
                        patch.object(worker, 'execute_batch', return_value={'batch': dict(fake_batch), 'staged_results': {}, 'exit_code': 0}), \
                        patch.object(worker, 'publish_batch', side_effect=lambda r, l, br, **kw: (self.assertFalse(kw.get('render_overview_now')), br)[1]), \
                        patch('lgz_core.highcopy_fallback.publish_fallbacks', side_effect=(lambda l, b, i: b.update(highcopy_fallback={'ok': True})) if has_fb else (lambda l, b, i: None)), \
                        patch.object(worker, 'render_overview', side_effect=fake_overview) as ov, \
                        patch.object(worker, 'automatic_overview_digest', return_value='0' * 64), \
                        patch.object(worker, 'write_automatic_index', return_value=None):
                    rc = worker.run(root, lock, req)
                self.assertEqual(rc, 0)
                self.assertEqual(ov.call_count, 1)
