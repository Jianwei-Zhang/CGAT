import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from server.tools import lgz_prepare_inputs as producer
from server.tools.lgz_core import q0_admission as adm, q0_freeze_workers as cpu
from server.tools.lgz_core.q0_published_handoff import producer_digest
from server.tools.workspace_layout import WorkspaceLayout, workspace_join
from server.tests.test_q0_admission import bridge_fixture, dna
from server.tools.lgz_core.q0_retained_hits import RetainedHit


class FreezeTests(unittest.TestCase):
    def test_readonly_payload_charged_once_and_job_headroom_not_exceeded(self):
        gib = 1 << 30
        self.assertEqual(cpu.fork_lanes(32, 40*gib, 20*gib, 0, 18*gib), (15, 2*gib))
        self.assertEqual(cpu.fork_lanes(32, gib, 20*gib, 0, 18*gib)[0], 1)
        self.assertEqual(cpu.fork_lanes(32, 40*gib, 20*gib, 8*gib, 18*gib), (3, 10*gib))

    @unittest.skipUnless(sys.platform == 'linux', 'Linux cgroup admission')
    def test_scheduler_uses_remaining_group_room_and_never_borrows_node_ram(self):
        scheduler = cpu.FreezeWorkers(32)
        scheduler.discovered, scheduler.in_job = True, True
        with patch.object(cpu.job_headroom, 'host_available', return_value=200 << 30), \
                patch.object(cpu.job_headroom, 'scheduler_headroom', return_value=(None, 'unknown')) as probe, \
                patch.object(cpu, '_owner_memory', return_value=(20 << 30, 0)), \
                patch.object(cpu.os, 'sched_getaffinity', return_value=set(range(32))):
            scheduler.immutable_bytes = 18 << 30
            with patch.object(cpu, 'cgroup_envelopes', return_value=([], 'no_visible_finite_cgroup_memory_limit')):
                self.assertEqual(scheduler.lanes(32), 1)
            scheduler.limit = 128 << 30
            with patch.object(cpu, 'cgroup_envelopes', return_value=([{'source': 'cgroup_v2', 'available_bytes': 1 << 30}], None)):
                self.assertEqual(scheduler.lanes(32), 1)
            with patch.object(cpu, 'cgroup_envelopes', return_value=([{'source': 'cgroup_v2', 'available_bytes': 40 << 30}], None)):
                self.assertEqual(scheduler.lanes(32), 15)

            with patch.object(cpu, 'cgroup_envelopes', return_value=([], 'cgroup_memory_envelope_unavailable_or_ambiguous')):
                self.assertEqual(scheduler.lanes(32), 1)  # The allocation alone is not free memory.
                probe.return_value = 40 << 30, 'donau'
                self.assertEqual(scheduler.lanes(32), 15)
                self.assertIn('memory_source=donau', scheduler.memory_reason)

    @unittest.skipUnless(sys.platform == 'linux', 'fork worker')
    def test_late_memory_resumes_remaining_keys_in_order(self):
        worker = cpu.FreezeWorkers(3)
        samples = iter([(1, 'unknown_headroom'), (3, 'memory_source=donau')])
        def lanes(_count):
            count, worker.memory_reason = next(samples)
            return count
        log = []
        with patch.object(worker, 'lanes', side_effect=lanes), patch.object(cpu.job_headroom, 'RETRY_SECONDS', 0):
            rows = list(worker.ordered(list(range(8)), lambda k: (k, os.getpid()), log.append, 'screen'))
        self.assertEqual([k for k, _ in rows], list(range(8)))
        self.assertEqual(rows[0][1], os.getpid())
        self.assertGreater(len({pid for _, pid in rows}), 1)

    @unittest.skipUnless(sys.platform == 'linux', 'fork worker')
    def test_ready_lane_processes_later_batches_while_first_is_busy(self):
        from multiprocessing import get_context
        unblock = get_context('fork').Event()
        def work(key):
            if key == 0 and not unblock.wait(5):
                raise AssertionError('slow first batch blocked all later work')
            if key == 3:
                unblock.set()
            return key * 2
        workers = cpu.FreezeWorkers(2)
        with patch.object(workers, 'lanes', return_value=2):
            results = list(workers.completed_batches(range(6), work, lambda msg: None, 'fixture'))
        self.assertNotEqual(results[0][0], 0)
        self.assertEqual(sorted(results), [(k, k * 2) for k in range(6)])

    def test_fork_check_rechecks_exiting_tasks_but_never_forks_a_busy_owner(self):
        with patch.object(cpu.os, 'listdir', side_effect=[['owner', 'exiting'], ['owner']]), \
                patch.object(cpu.time, 'sleep') as wait:
            self.assertTrue(cpu._single_task_owner())
            wait.assert_called_once()
        scheduler = cpu.FreezeWorkers(2)
        log = []
        with patch.object(scheduler, 'lanes', return_value=2), \
                patch.object(cpu.os, 'listdir', return_value=['owner', 'busy']), \
                patch.object(cpu.time, 'sleep'), patch.object(cpu, 'ProcessPoolExecutor') as pool:
            self.assertEqual(list(scheduler.ordered([1, 2], lambda k: k, log.append, 'probe')), [1, 2])
            pool.assert_not_called()
        self.assertIn('lanes=1 multithreaded_owner', log[0])

    def test_publish_never_visits_or_replaces_upstream_in_either_layout(self):
        for numbered in (False, True):
            for abort in (False, True):
                with self.subTest(numbered=numbered, abort=abort), tempfile.TemporaryDirectory() as tmp:
                    w, stage = Path(tmp) / 'work', Path(tmp) / 'stage'
                    def put(p):
                        p.parent.mkdir(parents=True, exist_ok=True); p.write_text('original')
                        return p
                    if numbered:
                        marker = put(w / '.runtime/workspace.json'); marker.write_text(json.dumps(WorkspaceLayout(w, 2).manifest()))
                    evidence = put(workspace_join(w, 'grt/evidence/q0_prepare/runs/upstream.paf'))
                    manifest = put(workspace_join(w, 'metadata/grt_q0_evidence.json'))
                    ann = put(workspace_join(w, 'tel/input.tsv'))
                    old = put(workspace_join(w, 'grt/evidence/old/result.tsv'))
                    put(stage / 'grt/q/q0.fa'); put(stage / 'metadata/grt_new.tsv')
                    def stamp(p):
                        st = p.stat(); return st.st_ino, st.st_ctime_ns, st.st_nlink
                    before = [stamp(p) for p in (manifest, evidence, evidence.parent.parent, ann)]
                    scan, replace = os.scandir, os.replace
                    def check(path):
                        if isinstance(path, (str, os.PathLike)):
                            self.assertFalse(Path(path).is_relative_to(evidence.parent.parent))
                        return scan(path)
                    def install(a, b):
                        if abort and Path(a).name == 'grt_new.tsv':
                            raise OSError('injected install failure')
                        return replace(a, b)
                    with patch.object(os, 'scandir', check), patch.object(os, 'replace', install):
                        if abort:
                            with self.assertRaisesRegex(OSError, 'injected'):
                                producer.commit_prepared_outputs(stage/'grt', stage/'metadata', w)
                        else:
                            producer.commit_prepared_outputs(stage/'grt', stage/'metadata', w)
                    self.assertEqual(old.exists(), abort)
                    self.assertEqual(workspace_join(w, 'grt/q/q0.fa').exists(), not abort)
                    self.assertEqual(before, [stamp(p) for p in (manifest, evidence, evidence.parent.parent, ann)])

    @unittest.skipUnless(sys.platform == 'linux' and len(getattr(os, 'sched_getaffinity', lambda _: [])(0)) > 1, 'Linux multi-core')
    def test_frozen_rounds_match_owner_for_packed_and_unpacked_evidence(self):
        fixture, _ = bridge_fixture()
        anchor = next(iter(fixture.sources))
        for i in range(6):
            source = fixture.source(f's{i}', dna(600, seed=i))
            fixture.pair(source, anchor, (0, 400), (0, 400))
        data = fixture.data()
        for packed in (False, True):
            if packed:
                for source, hits in data.reference_hits.items():
                    data.reference_hits[source] = [RetainedHit.from_validated(h, h.query_name, h.target_name) for h in hits]
            expected = adm.construct_q0(data)
            log = []
            with patch.object(cpu.resources, 'execution_memory_limit', return_value=128 << 30), cpu.scheduling(2) as scheduler:
                def task(i):
                    time.sleep(.01); return i, os.getpid()
                replies = list(scheduler.ordered(list(range(8)), task, log.append, 'probe'))
                self.assertEqual([i for i, _ in replies], list(range(8)))
                self.assertIn(os.getpid(), {pid for _, pid in replies})
                self.assertEqual(len({pid for _, pid in replies}), 2)
                got = adm.construct_q0(data, screen_threads=2, progress=log.append)
            self.assertEqual(got, expected)
            for label in ('reference screen:', 'placement pair work round=1:', 'anchor extension batches:'):
                self.assertTrue(any(label in row and 'lanes=2' in row for row in log), log)

    def test_scoped_step19_identity_changes_for_unreviewed_edits(self):
        from hashlib import sha256
        h = sha256(Path(adm.__file__).read_bytes()).hexdigest()
        self.assertEqual(producer_digest('q0_admission.py', h), 'be4328a929c39ad1911394d5d4d8c6c0f6f239f788ed04f6cf3b7488963231a4')
        self.assertEqual(producer_digest('q0_admission.py', 'other'), 'other')
