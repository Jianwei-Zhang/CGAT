"""Small deterministic admission traces and real local process-lifetime tests."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, replace
import json
import multiprocessing
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from server.tools import dynamic_resources as dr, resource_broker as rb

G = 1 << 30
meter = dr.job_headroom


def sample(cls=meter.FastSample, **changes):
    return cls(time.monotonic(), 100, 90, 88, 86, 0, '/job')._replace(**changes)


def request(i='a', peak=10, cpu=1):
    return dr.ResourceRequest('run', str(i), 'assemble', 1, cpu, peak)


def ledger(cpu=2, sampler=sample, **kw):
    return dr.ResourceLedger(cpu, sampler=sampler, reserve_bytes=kw.pop('reserve', 0),
                             cache_margin_bytes=kw.pop('cache', 0), **kw)


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(os, 'sched_getaffinity', return_value=set(range(8)), create=True))

    def test_minimum_independent_bound_and_margins(self):
        for cls, extra in [(meter.FastSample, 1), (meter.AdmissionSample, 1),
                           (meter.JobProcSample, 2), (meter.ProcSample, 2)]:
            for bound in ('own', 'bound', 'host'):
                with self.subTest(cls=cls, bound=bound):
                    book = ledger(sampler=lambda: sample(cls, **{bound: 50}), reserve=2, cache=5)
                    _, grant = book.request(request())
                    self.assertEqual(grant.headroom_bytes, 50 - 2 - extra * 5)
                    self.assertEqual(grant.source, cls.__name__)

    def test_unsplittable_stage_and_committed_cap(self):
        book = ledger(reserve=5, cache=5)
        for r in (request(peak=101), request(peak=91), replace(request(), min_cpu=9, desired_cpu=9)):
            status, diag = book.request(r)
            self.assertEqual((status, diag['reason']), ('unsupported', 'exceeds_job_cap'))
        self.assertEqual(book.snapshot()['queued'], 0)
        _, g = book.request(request(peak=70))
        book.started(g.lease_id, pid=123)
        # Discount only charged live bytes, never the committed hard-cap check.
        book.sampler = lambda: dr.Observation(sample(own=32), {g.lease_id: 68})
        self.assertEqual(book.request(request('b', peak=21))[0], 'queued')
        status, diag = book.request(request('c', peak=20))
        self.assertEqual((status, diag.headroom_bytes), ('grant', 20))

    def test_promised_growth_never_assumed_from_job_rss(self):
        for cls in (meter.FastSample, meter.JobProcSample, meter.AdmissionSample, meter.ProcSample):
            book = ledger(sampler=lambda: sample(cls))
            _, g = book.request(request(peak=40))
            book.started(g.lease_id, pid=7)
            book.sampler = lambda: dr.Observation(sample(cls, own=60), {g.lease_id: 22})
            _, h = book.request(request('b'))
            self.assertEqual(h.headroom_bytes, 42 if cls == meter.FastSample else 20)

    def test_stale_unknown_future_and_invalid(self):
        for s in (None, sample(at=time.monotonic()-10), sample(at=time.monotonic()+30), sample(at=float('nan'))):
            for strict in (True, False):
                book = ledger(sampler=lambda: s, strict_cap=strict)
                self.assertEqual(book.request(request())[0], 'denied' if strict else 'queued')
                self.assertTrue(book.snapshot()['draining'])
        self.assertEqual(ledger(sampler=lambda: sample(own=-1)).request(request())[0], 'denied')

    def test_pressure_and_spike_drain_without_eviction(self):
        for changed in (dict(events=1), dict(own=35)):
            book = ledger()
            _, g = book.request(request())
            book.sampler = lambda: sample(**changed)
            for _ in range(2):
                s, d = book.request(request('b'))
                self.assertEqual((s, d['reason']), ('queued', 'pressure'))
                self.assertEqual(book.snapshot()['active_leases'], 1)
            book.finished(g.lease_id)
            self.assertEqual(book.request(request('b'))[0], 'grant')

    def test_concurrent_preexec_mem_and_cpu_never_overbook(self):
        peak = dr.default_hifiasm_peak_bytes(1000)
        self.assertGreater(peak, 16 * G)
        self.assertGreater(dr.default_minimap2_peak_bytes(123), 123)
        for count, cap in ((4, peak), (2, peak * 8)):
            with patch.object(os, 'sched_getaffinity', return_value=set(range(8)), create=True):
                book = ledger(cpu=count, sampler=lambda: sample(limit=cap, own=cap, bound=cap, host=cap))
            barrier = threading.Barrier(8)
            def run(i):
                barrier.wait()
                return book.request(replace(request(i, peak=peak), stage='hifiasm'))[0]
            with ThreadPoolExecutor(8) as pool:
                statuses = list(pool.map(run, range(8)))
            self.assertEqual(statuses.count('grant'), min(cap // peak, count))
            self.assertEqual(book.snapshot()['granted_cpu'], statuses.count('grant'))

    def test_boundary_reclamation_and_identity(self):
        with patch.object(os, 'sched_getaffinity', return_value={1, 2}, create=True):
            book = ledger(cpu=10)
        _, g = book.request(request(cpu=6))
        self.assertEqual(g.cpu, 2)
        book.started(g.lease_id, pid=2, start_ticks='old')
        with self.assertRaises(ValueError):
            book.started(g.lease_id, pid=2, start_ticks='new')
        self.assertEqual(book.request(request('b'))[0], 'queued')
        self.assertEqual(book.cancel('run'), [g.lease_id])
        self.assertEqual(book.snapshot()['granted_cpu'], 2)
        book.finished(g.lease_id)
        self.assertEqual(book.request(request('b'))[0], 'denied')
        _, next_g = book.request(replace(request(cpu=2), scope='next'))
        self.assertGreater(next_g.epoch, g.epoch)
        self.assertEqual(next_g.cpu, 2)

    def test_observed_overrun_cannot_repeat_underpriced_burst(self):
        book = ledger()
        _, g = book.request(request())
        book.finished(g.lease_id, observed_peak_bytes=20)
        self.assertEqual(book.request(request('b'))[1]['reason'], 'underpriced_peak')
        self.assertEqual(book.request(request('b', peak=20))[0], 'grant')

    def test_bounded_bypass_and_aging(self):
        for age in (False, True):
            with patch.object(dr.time, 'monotonic', return_value=100) as clock:
                book = ledger()
                _, g = book.request(request(peak=60))
                big = request('big', peak=80)
                self.assertEqual(book.request(big)[0], 'queued')
                if age:
                    clock.return_value += dr.AGE_BARRIER
                else:
                    for i in range(dr.MAX_BYPASS):
                        status, small = book.request(request(i))
                        self.assertEqual(status, 'grant')
                        book.finished(small.lease_id)
                self.assertEqual(book.request(request('later'))[1]['reason'], 'fair_queue')
                book.finished(g.lease_id)
                self.assertEqual(book.request(big)[0], 'grant')


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.proc = self.root / 'proc'
        (self.proc / 'self').mkdir(parents=True)
        (self.proc / 'meminfo').write_text('MemTotal:       33554432 kB\n')
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        stack.enter_context(patch.object(meter, 'host_available', return_value=32*G))

    def mount(self, member, v2=True):
        cg = self.root / 'cg'
        leaf = cg / member.lstrip('/')
        leaf.mkdir(parents=True, exist_ok=True)
        (self.proc / 'self/cgroup').write_text(('0::' if v2 else '5:memory:') + member + '\n')
        (self.proc / 'self/mountinfo').write_text(f'1 0 0:1 / {cg} rw - ' + (
            'cgroup2 rw rw\n' if v2 else 'cgroup rw rw,memory\n'))
        for k, val in ({'memory.max': 8*G, 'memory.current': G, 'memory.events': 'max 0\noom 0\noom_kill 0'}
                       if v2 else {'memory.limit_in_bytes': 8*G, 'memory.usage_in_bytes': G,
                                   'memory.failcnt': 0}).items():
            (leaf / k).write_text(str(val))
        return leaf

    def test_scheduler_and_cgroup_replay(self):
        for v2 in (True, False):
            for env, group, decl in (
                ({'SLURM_JOB_ID': '42', 'SLURM_MEM_PER_NODE': '8192'}, '/job_42', None),
                ({'LSB_JOBID': '42', 'LSB_DJOB_MEMLIMIT': '8', 'LSF_UNIT_FOR_LIMITS':'GB'}, '/job.42', None),
                ({'PBS_JOBID': '42.s', 'PBS_JOB_MEMORY_LIMIT_BYTES': str(8*G)}, '/pbspro.jobs/42.s', None),
                ({'JOB_ID': '42', 'SGE_JOB_MEMORY_LIMIT_BYTES': str(8*G)}, '/sge/q/42', None),
                ({}, '/batch/container_42_rg0_node', (3*G, 'donau', 8*G)),
            ):
                with self.subTest(v2=v2, group=group), patch.dict(os.environ, env, clear=True):
                    self.mount(group, v2)
                    with patch.object(meter, 'scheduler_headroom', return_value=decl or (None,'unavailable',None)):
                        s = dr.discover_sample(proc=self.proc)
                    self.assertIs(type(s), meter.FastSample)
                    self.assertEqual((s.limit, s.bound), (8*G, 3*G if decl else 7*G))

    def test_shared_and_dedicated_proc_fallback(self):
        pid = self.proc / str(os.getpid())
        pid.mkdir()
        (pid / 'stat').write_text(f'{pid.name} (test) S 1 ' + '0 '*17 + '42 0')
        (pid / 'statm').write_text('10 1')
        os.environ['GPM_JOB_MEMORY_LIMIT_BYTES'] = str(G)
        for group, cls in (('/shared', meter.ProcSample), ('/job_4', meter.JobProcSample)):
            leaf = self.mount(group)
            (leaf / 'memory.max').unlink()
            (pid / 'cgroup').write_text('0::'+group)
            with patch.dict(os.environ, SLURM_JOB_ID='4'):
                s = dr.discover_sample(proc=self.proc)
            self.assertIs(type(s), cls)
            self.assertEqual(s.own, G - os.sysconf('SC_PAGE_SIZE'))

    def test_probe_intersection_cli_cap_and_invalid_declarations(self):
        self.mount('/shared')
        probe = self.root / 'probe'
        probe.write_text('#!/bin/sh\nprintf "123\\n"\n')
        probe.chmod(0o700)
        os.environ['GPM_JOB_MEMORY_PROBE'] = str(probe)
        s = dr.discover_sample(proc=self.proc, memory_limit_gib=4)
        self.assertIs(type(s), meter.AdmissionSample)
        self.assertEqual((s.limit, s.own, s.bound), (4*G, 3*G, 123))
        probe.unlink()
        with self.assertRaises(ValueError):
            dr.discover_sample(proc=self.proc)
        del os.environ['GPM_JOB_MEMORY_PROBE']
        for bad in ('oops', '0', str(64*G)):
            with patch.dict(os.environ, GPM_JOB_MEMORY_LIMIT_BYTES=bad):
                self.assertEqual(ledger(sampler=lambda: dr.discover_sample(proc=self.proc)).request(request())[0], 'denied')

    def test_missing_procfs_unknown_or_unmeterable_declared(self):
        with patch.object(meter, 'host_available', return_value=None):
            book = ledger(sampler=lambda: dr.discover_sample(proc=self.root / 'missing'))
            self.assertNotEqual(book.request(request())[0], 'grant')
            with patch.dict(os.environ, GPM_JOB_MEMORY_LIMIT_BYTES=str(G)):
                self.assertEqual(book.request(request())[0], 'denied')

    def test_macos_explicit_probe_only(self):
        with patch.object(sys, 'platform', 'darwin'), patch.dict(os.environ, GPM_JOB_MEMORY_LIMIT_BYTES=str(G)):
            with self.assertRaisesRegex(ValueError, "cannot meter"):
                dr.discover_sample()
            with patch.dict(os.environ, GPM_JOB_MEMORY_PROBE='/site/probe'), patch.object(
                    meter, 'scheduler_headroom', return_value=(G//2,'launcher',None)):
                s = dr.discover_sample()
                self.assertEqual((s.limit, s.bound, type(s)), (G, G//2, meter.AdmissionSample))


def _worker(env, output):
    client = rb.BrokerClient.from_env(env)
    with open(output, 'w') as stream:
        rc, grant = client.run_supervised([sys.executable, '-c', 'print(27)'],
                                          req_dict=asdict(request()), stdout=stream)
    if rc or grant['cpu'] != 1:
        raise AssertionError('unsuccessful grant')


def until(predicate, timeout=5):
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= end:
            raise AssertionError('timed out waiting for lifecycle evidence')
        time.sleep(.02)


def _tree(client, path):
    # Middle process exits: leaf becomes a real orphan under the guardian,
    # not a child that the command leader can waitpid itself.
    script = '''import os,sys,time
if os.fork() == 0:
    if os.fork() == 0:
        with open(sys.argv[1], 'w') as f: print(os.getpid(), os.getpgrp(), file=f)
        time.sleep(25)
    os._exit(0)
os.wait(); time.sleep(25)'''
    return client.run_supervised([sys.executable, '-c', script, str(path)], req_dict=asdict(request()))


def _broker_process(conn, root):
    with rb.ResourceBroker(ledger(), runtime_dir=root) as broker:
        conn.send(broker.env_overlay('run'))
        conn.recv()


class FailureBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    @unittest.skipUnless(rb.LINUX, 'Linux process-group integration')
    def test_broker_sigkill_during_command_drains_tree_and_refuses_next(self):
        ctx = multiprocessing.get_context('spawn')
        owner, child = ctx.Pipe()
        with owner, child:
            p = ctx.Process(target=_broker_process, args=(child, self.root))
            p.start()
            try:
                self.assertTrue(owner.poll(5))
                client = rb.BrokerClient.from_env(owner.recv())
                path = self.root / 'pids'
                with ThreadPoolExecutor(1) as pool:
                    future = pool.submit(_tree, client, path)
                    until(lambda: path.exists() and len(path.read_text().split()) == 2)
                    orphan, group = map(int, path.read_text().split())
                    p.kill(); p.join(3)
                    with self.assertRaises(rb.BrokerUnavailableError):
                        future.result(5)
                    self.assertTrue(rb._gone(group))
                    self.assertIsNone(rb._stat(orphan))
                    with self.assertRaises(rb.BrokerUnavailableError):
                        client.acquire(asdict(request('next')))
            finally:
                if p.is_alive():
                    p.kill()
                p.join(3)

    def test_shutdown_not_blocked_by_a_stalled_probe(self):
        entered, resume = threading.Event(), threading.Event()
        def slow_sample():
            entered.set()
            resume.wait(6)
            return sample()
        book = ledger(sampler=slow_sample)
        with ThreadPoolExecutor(1) as pool:
            try:
                with rb.ResourceBroker(book, runtime_dir=self.root) as broker:
                    client = rb.BrokerClient.from_env(broker.env_overlay('run'))
                    future = pool.submit(client.acquire, asdict(request()))
                    self.assertTrue(entered.wait(2))
                    start = time.monotonic()
                self.assertLess(time.monotonic() - start, 2)
            finally:
                resume.set()
            with self.assertRaises(rb.BrokerUnavailableError):
                future.result(3)
            self.assertEqual(book.snapshot()['active_leases'], 0)

    def test_start_expiry_and_disconnect_are_not_exit_proof(self):
        book = ledger()
        with self.assertRaisesRegex(rb.BrokerUnavailableError, 'without exit proof'):
            with rb.ResourceBroker(book, runtime_dir=self.root) as broker:
                client = rb.BrokerClient.from_env(broker.env_overlay('run'))
                with patch.object(rb, 'START_TTL', .01):
                    grant = client.acquire(asdict(request()))
                until(lambda: client._call('status')['draining'])
                with self.assertRaisesRegex(rb.BrokerUnavailableError, 'exit_unverified'):
                    client.finished(grant['lease_id'])
                self.assertEqual(book.snapshot()['active_leases'], 1)
        self.assertEqual(book.snapshot()['active_leases'], 1)

    @unittest.skipUnless(rb.LINUX, 'Linux process-group integration')
    def test_shutdown_drains_verified_group_before_unlink(self):
        book = ledger()
        with ThreadPoolExecutor(1) as pool:
            with rb.ResourceBroker(book, runtime_dir=self.root) as broker:
                client = rb.BrokerClient.from_env(broker.env_overlay('run'))
                path = self.root / 'ids'
                future = pool.submit(_tree, client, path)
                until(lambda: path.exists() and len(path.read_text().split()) == 2)
                orphan, group = map(int, path.read_text().split())
                start = time.monotonic()
            self.assertLess(time.monotonic()-start, 3)
            with self.assertRaises(rb.BrokerUnavailableError):
                future.result(1)
            self.assertTrue(rb._gone(group))
            self.assertIsNone(rb._stat(orphan))
            self.assertEqual(book.snapshot()['active_leases'], 0)


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.book = ledger()
        self.journal = self.root / 'log'
        self.broker = rb.ResourceBroker(self.book, runtime_dir=self.root / ('long' * 24), journal_path=self.journal)
        self.enterContext(self.broker)
        self.env = self.broker.env_overlay('run')
        self.client = rb.BrokerClient.from_env(self.env)

    def test_private_socket_protocol_token_and_absent_env(self):
        path = Path(self.env[rb.ADDRESS])
        self.assertLess(len(os.fsencode(path)), 96)
        self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertIsNone(rb.BrokerClient.from_env({}))
        for env in ({rb.ADDRESS: ''}, {rb.ADDRESS: str(path)}):
            with self.assertRaises(rb.BrokerUnavailableError):
                rb.BrokerClient.from_env(env)
        bad = rb.BrokerClient.from_env(dict(self.env, CGAT_RESOURCE_TOKEN='wrong'))
        with self.assertRaisesRegex(rb.BrokerUnavailableError, 'invalid_token'):
            bad.acquire(asdict(request()))
        with patch.object(subprocess, 'Popen') as popen, self.assertRaises(rb.BrokerUnavailableError):
            bad.run_supervised(['not-launched'], req_dict=asdict(request()))
        popen.assert_not_called()
        self.assertEqual(self.client._call('status')['active_leases'], 0)

    def test_supervised_fork_and_spawn(self):
        for method in ('spawn', 'fork'):
            with self.subTest(method=method):
                out = self.root / method
                p = multiprocessing.get_context(method).Process(target=_worker, args=(self.env, out))
                p.start(); p.join(8)
                self.assertEqual(p.exitcode, 0)
                self.assertEqual(out.read_text(), '27\n')
                self.assertEqual(self.book.snapshot()['active_leases'], 0)
        events = [json.loads(line)['op'] for line in self.journal.read_text().splitlines()]
        self.assertEqual(events, ['grant','started','finished']*2)
        self.assertNotIn(self.env[rb.TOKEN], self.journal.read_text())

    @unittest.skipUnless(rb.LINUX, 'requires procfs epochs')
    def test_manual_wire_reject_wrong_epoch_and_premature_finished(self):
        grant = self.client.acquire(asdict(request()))
        key = grant['lease_id']
        p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], start_new_session=True)
        try:
            with self.assertRaises(rb.BrokerUnavailableError):
                self.client.started(key, pid=p.pid, pgid=p.pid, start_ticks='0')
            self.client.started(key, pid=p.pid, pgid=p.pid)
            with self.assertRaisesRegex(rb.BrokerUnavailableError, 'exit_unverified'):
                self.client.finished(key)
            self.assertEqual(self.book.snapshot()['active_leases'], 1)
        finally:
            p.kill(); p.wait(3)
        self.client.finished(key)
        self.assertEqual(self.book.snapshot()['active_leases'], 0)

    @unittest.skipUnless(rb.LINUX, 'Linux pidfd group signal')
    def test_wire_cancel_does_not_release_unreaped_raw_leader(self):
        key = self.client.acquire(asdict(request()))['lease_id']
        p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], start_new_session=True)
        try:
            self.client.started(key, pid=p.pid, pgid=p.pid)
            self.client._call('cancel', scope='run')
            until(lambda: rb._stat(p.pid)[0] == b'Z')
            self.assertEqual(self.client._call('status')['active_leases'], 1)
            self.assertEqual(p.wait(2), -9)
        finally:
            p.kill(); p.wait(2)
        self.client.finished(key)
        self.assertEqual(self.book.snapshot()['active_leases'], 0)

    @unittest.skipUnless(rb.LINUX, 'requires Linux subreaper')
    def test_orphan_reaped_on_cancel(self):
        pidfile = self.root / 'pids'
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(_tree, self.client, pidfile)
            until(lambda: pidfile.exists() and len(pidfile.read_text().split()) == 2)
            orphan, group = map(int, pidfile.read_text().split())
            self.assertEqual(self.client._call('cancel', scope='run')['cancelled'], 1)
            with self.assertRaises(rb.BrokerUnavailableError):
                future.result(timeout=5)
            self.assertIsNone(rb._stat(orphan))  # absence, not just a zombie
            self.assertTrue(rb._gone(group))
            self.assertEqual(self.book.snapshot()['active_leases'], 0)

    @unittest.skipUnless(rb.LINUX, 'Linux subreaper')
    def test_parent_disconnect_with_already_exited_native_leader(self):
        path = self.root / 'orphan'
        script = '''import os,sys,time
if os.fork(): os._exit(0)
with open(sys.argv[1], 'w') as f: print(os.getpid(),os.getpgrp(),file=f)
time.sleep(25)'''
        owner, child = socket.socketpair()
        with owner, child, subprocess.Popen([sys.executable, '-B', rb.__file__, str(child.fileno())],
                                           pass_fds=(child.fileno(),)) as guardian:
            child.close()
            owner.sendall(rb._encode(dict(address=self.env[rb.ADDRESS], token=self.env[rb.TOKEN],
                                          caller_pid=os.getpid(), grant=self.client.acquire(asdict(request())),
                                          req=asdict(request()), argv=[sys.executable, '-c', script, str(path)])))
            until(lambda: path.exists() and len(path.read_text().split()) == 2)
            orphan, group = map(int, path.read_text().split())
            until(lambda: rb._stat(group)[0] == b'Z')
            self.assertEqual(self.book.snapshot()['active_leases'], 1)
            owner.close()
            guardian.wait(5)
        self.assertIsNone(rb._stat(orphan))
        self.assertTrue(rb._gone(group))
        self.assertTrue(self.client._call('status')['draining'])
        self.assertEqual(self.book.snapshot()['active_leases'], 0)

    def test_unsupported_and_queued_timeout_no_launch(self):
        with self.assertRaisesRegex(rb.BrokerUnavailableError, 'exceeds_job_cap'):
            self.client.acquire(asdict(request(peak=200)))
        with self.assertRaisesRegex(rb.BrokerUnavailableError, 'timeout'):
            self.client.acquire(asdict(request(peak=90)), timeout_seconds=.15, poll_interval=.05)

    def test_disappeared_listener_after_configured_is_not_standalone(self):
        Path(self.env[rb.ADDRESS]).unlink()
        with self.assertRaises(rb.BrokerUnavailableError):
            self.client.acquire(asdict(request()))


if __name__ == '__main__':
    unittest.main()
