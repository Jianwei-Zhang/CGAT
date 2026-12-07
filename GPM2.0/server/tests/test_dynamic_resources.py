"""Small deterministic admission traces and real local process-lifetime tests."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, replace
from functools import partial
import errno
import json
import multiprocessing
import os
from pathlib import Path
import signal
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


def ledger(cpu=2, sampler=rb.IsolatedSampler(sample), **kw):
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
                    book = ledger(sampler=lambda: dr.Observation(sample(cls, **{bound: 50}), allocation_headroom_bytes=80), reserve=2, cache=5)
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
        # Committed peak is always charged against headroom (no accounted_live discounting).
        book.sampler = lambda: dr.Observation(sample(own=95, bound=95, host=95), {g.lease_id: 68})
        self.assertEqual(book.request(request('b', peak=16))[0], 'queued')
        status, diag = book.request(request('c', peak=15))
        self.assertEqual((status, diag.headroom_bytes), ('grant', 15))

    def test_promised_growth_never_assumed_from_job_rss(self):
        for cls in (meter.FastSample, meter.JobProcSample, meter.AdmissionSample, meter.ProcSample):
            book = ledger(sampler=lambda: dr.Observation(sample(cls), allocation_headroom_bytes=80))
            _, g = book.request(request(peak=40))
            book.started(g.lease_id, pid=7)
            book.sampler = lambda: dr.Observation(sample(cls, own=60), {g.lease_id: 22}, allocation_headroom_bytes=80)
            _, h = book.request(request('b'))
            self.assertEqual(h.headroom_bytes, 20)

    def test_stale_unknown_future_and_invalid(self):
        for s in (None, sample(at=time.monotonic()-10), sample(at=time.monotonic()+30), sample(at=float('nan'))):
            for strict in (True, False):
                book = ledger(sampler=lambda: s, strict_cap=strict)
                self.assertEqual(book.request(request())[0], 'denied' if strict else 'queued')
                self.assertTrue(book.snapshot()['draining'])
        self.assertEqual(ledger(sampler=lambda: sample(own=-1)).request(request())[0], 'denied')

    def test_pressure_and_spike_drain_without_eviction(self):
        # Transient page-cache `own` drops with sufficient headroom do NOT latch a global stall.
        book = ledger()
        _, g = book.request(request(peak=10))
        book.sampler = lambda: sample(own=35)
        self.assertEqual(book.request(request('b', peak=10))[0], 'grant')
        # Actual kernel OOM/limit event increments gate admission on that tick without eviction.
        book = ledger()
        _, g = book.request(request())
        book.sampler = lambda: sample(events=1)
        s, d = book.request(request('b'))
        self.assertEqual((s, d['reason']), ('queued', 'pressure'))
        self.assertEqual(book.snapshot()['active_leases'], 1)
        # Once events stabilize (no further OOM increment), normal headroom admission resumes.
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

    def test_mixed_root_pending_retries_preserve_request_identity(self):
        import dynamic_resources as flat
        for first, second in ((dr, flat), (flat, dr)):
            fields = asdict(request())
            book = ledger(sampler=lambda: sample(own=0))
            self.assertEqual(book.request(first.ResourceRequest(**fields))[0], 'queued')
            self.assertEqual(book.request(second.ResourceRequest(**fields))[0], 'queued')
            changed = second.ResourceRequest(**dict(fields, peak_bytes=11))
            self.assertEqual(book.request(changed)[1]['reason'], 'changed_request')
            book.sampler = sample
            self.assertEqual(book.request(second.ResourceRequest(**fields))[0], 'grant')

    def test_observation_interoperates_across_both_import_roots(self):
        import dynamic_resources as flat
        for reader, producer in ((dr, flat), (flat, dr)):
            obs = producer.Observation(producer.job_headroom.ProcSample(*sample()), allocation_headroom_bytes=80)
            book = reader.ResourceLedger(1, sampler=lambda: obs, reserve_bytes=0, cache_margin_bytes=0)
            self.assertEqual(book.request(request())[0], 'grant')

    def test_observed_overrun_does_not_permanently_block_future_runs(self):
        book = ledger()
        _, g = book.request(request())
        book.finished(g.lease_id, observed_peak_bytes=20)
        self.assertEqual(book.request(request('b'))[0], 'grant')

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

    def test_readable_split_leaves_do_not_price_a_smaller_job_cap(self):
        leaf = self.mount('/allocation/step_a')
        sibling = leaf.parent / 'step_b'
        sibling.mkdir()
        for node, used in ((leaf, 4096), (sibling, 7*G), (leaf.parent, 7*G+4096)):
            (node / 'memory.max').write_text(str(16*G))
            (node / 'memory.current').write_text(str(used))
        with patch.dict(os.environ, GPM_JOB_MEMORY_LIMIT_BYTES=str(8*G)):
            misleading = meter.fast_job_sample((None, 'local', None), env=os.environ, proc=self.proc)
            self.assertIs(type(misleading), meter.AdmissionSample)
            self.assertGreater(misleading.bound, 7*G)
            book = ledger(sampler=lambda: dr.discover_sample(proc=self.proc))
            self.assertEqual(book.request(request(peak=2*G))[0], 'denied')
            self.assertEqual(book.snapshot()['active_leases'], 0)
            # An independently verified allocation+remainder *can* price the
            # smaller declaration. Neither 9 GiB nor the leaf's 8 GiB is room.
            with patch.object(meter, 'scheduler_headroom', return_value=(9*G, 'verified', 16*G)), \
                    patch.object(meter, 'fast_job_sample', return_value=misleading):
                checked = dr.discover_sample(proc=self.proc)
                self.assertEqual((checked.own, checked.bound), (G, G))

    def test_unmetered_shared_sibling_never_authorizes_burst(self):
        leaf = self.mount('/shared')
        (leaf / 'memory.current').unlink()
        pages = os.sysconf('SC_PAGE_SIZE')
        for pid, rss in ((os.getpid(), 1), (os.getpid()+1000, 7*G//pages)):
            d = self.proc / str(pid)
            d.mkdir()
            (d / 'stat').write_text(f'{pid} (sibling) S 1 ' + '0 '*17 + '42 0')
            (d / 'statm').write_text(f'{rss} {rss}')
            (d / 'cgroup').write_text('0::/shared')
        reading = dr.discover_sample(proc=self.proc)
        self.assertIs(type(reading), meter.ProcSample)
        self.assertGreater(reading.own, 7*G)  # tree missed the visible sibling
        book = ledger(sampler=lambda: reading)
        self.assertEqual(book.request(request(peak=2*G))[1]['reason'], 'unmetered_shared_scope')
        self.assertEqual(book.snapshot()['active_leases'], 0)
        # A separate allocation-wide live measurement really can bind it;
        # a tree-derived limit or a fixed extra margin cannot.
        book.sampler = lambda: dr.Observation(reading, allocation_headroom_bytes=G)
        self.assertEqual(book.request(request(peak=2*G))[1]['reason'], 'memory_headroom')
        self.assertEqual(book.request(request('small', peak=G//2))[0], 'grant')

    def test_probe_intersection_cli_cap_and_invalid_declarations(self):
        self.mount('/shared')
        probe = self.root / 'probe'
        probe.write_text('#!/bin/sh\nprintf "123\\n"\n')
        probe.chmod(0o700)
        os.environ['GPM_JOB_MEMORY_PROBE'] = str(probe)
        s = dr.discover_sample(proc=self.proc, memory_limit_gib=4)
        self.assertIs(type(s), meter.AdmissionSample)
        self.assertEqual((s.limit, s.own, s.bound), (4*G, 123, 123))
        probe.unlink()
        # Missing/failed optional probe falls back cleanly to local cgroup/proc metering.
        fallback = dr.discover_sample(proc=self.proc)
        self.assertIsNotNone(fallback)
        del os.environ['GPM_JOB_MEMORY_PROBE']
        for bad in ('oops', '0', str(64*G)):
            with patch.dict(os.environ, GPM_JOB_MEMORY_LIMIT_BYTES=bad):
                self.assertEqual(ledger(sampler=lambda: dr.discover_sample(proc=self.proc)).request(request())[0], 'denied')

    def test_missing_procfs_unknown_or_unmeterable_declared(self):
        with patch.object(meter, 'host_available', return_value=None):
            book = ledger(sampler=lambda: dr.discover_sample(proc=self.root / 'missing'))
            self.assertNotEqual(book.request(request())[0], 'grant')
            with patch.dict(os.environ, GPM_JOB_MEMORY_LIMIT_BYTES=str(G)):
                strict_book = ledger(sampler=lambda: dr.discover_sample(proc=self.root / 'missing'), strict_cap=True)
                self.assertEqual(strict_book.request(request())[0], 'denied')

    def test_macos_explicit_probe_only(self):
        with patch.object(sys, 'platform', 'darwin'), patch.dict(os.environ, GPM_JOB_MEMORY_LIMIT_BYTES=str(G)):
            # Without a launcher probe on macOS, return None (unmetered) instead of hard-crashing.
            self.assertIsNone(dr.discover_sample())
            probe = self.root / 'probe'
            probe.write_text('#!/bin/sh\necho $((GPM_JOB_MEMORY_LIMIT_BYTES - 536870912))\n')
            probe.chmod(0o700)
            with patch.dict(os.environ, GPM_JOB_MEMORY_PROBE=str(probe)):
                for inherited, cli in ((G, None), (None, 1), (8*G, 1), (G//2, None)):
                    os.environ.pop('GPM_JOB_MEMORY_LIMIT_BYTES', None)
                    if inherited:
                        os.environ['GPM_JOB_MEMORY_LIMIT_BYTES'] = str(inherited)
                    before = os.environ.copy()
                    s = dr.discover_sample(memory_limit_gib=cli)
                    cap = cli*G if cli else inherited
                    self.assertEqual((s.limit, s.bound, type(s)), (cap, cap-G//2, meter.AdmissionSample))
                    self.assertEqual(dict(os.environ), before)
                probe.write_text('#!/bin/sh\necho 999999999999\n')
                self.assertIsNone(dr.discover_sample())
                probe.unlink()
                self.assertIsNone(dr.discover_sample())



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


def slow_sample(entered):
    entered.set()
    time.sleep(60)
    return sample()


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
        ctx = multiprocessing.get_context('spawn')
        entered = ctx.Event()
        book = ledger(sampler=rb.IsolatedSampler(partial(slow_sample, entered)))
        with ThreadPoolExecutor(1) as pool:
            with rb.ResourceBroker(book, runtime_dir=self.root) as broker:
                client = rb.BrokerClient.from_env(broker.env_overlay('run'))
                future = pool.submit(client.acquire, asdict(request()))
                self.assertTrue(entered.wait(3))
                sampler_pid = broker._meter.proc.pid
                self.assertEqual(client._call('status')['active_leases'], 0)
                start = time.monotonic()
            self.assertLess(time.monotonic() - start, 2)
            self.assertIsNone(rb._stat(sampler_pid))
            self.assertFalse(broker._thread.is_alive())
            with self.assertRaises(rb.BrokerUnavailableError):
                future.result(3)
            self.assertEqual(book.snapshot()['active_leases'], 0)

    def test_start_expiry_and_unstarted_finish_reclaim_cleanly(self):
        book = ledger()
        with rb.ResourceBroker(book, runtime_dir=self.root) as broker:
            client = rb.BrokerClient.from_env(broker.env_overlay('run'))
            # Pre-exec error: caller can cleanly release an unstarted lease.
            g1 = client.acquire(asdict(request('preexec')))
            client.finished(g1['lease_id'], status='failed')
            self.assertEqual(book.snapshot()['active_leases'], 0)
            self.assertFalse(client._call('status')['draining'])
            # START_TTL expiry reclaims only that unstarted lease without bricking the broker.
            with patch.object(rb, 'START_TTL', .01):
                client.acquire(asdict(request('expired')))
            until(lambda: book.snapshot()['active_leases'] == 0)
            self.assertFalse(client._call('status')['draining'])
            # Healthy subsequent task still succeeds.
            rc, _ = client.run_supervised(['true'], req_dict=asdict(request('healthy')))
            self.assertEqual(rc, 0)
        self.assertEqual(book.snapshot()['active_leases'], 0)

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


class ReviewBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_unsupported_platform_or_missing_pidfd_denied_before_any_grant(self):
        for platform in (patch.object(rb, 'LINUX', False),
                         patch.object(rb, '_pidfd_open', side_effect=OSError(errno.ENOSYS, 'unsupported'))):
            with platform, rb.ResourceBroker(ledger(), runtime_dir=self.root) as broker:
                c = rb.BrokerClient.from_env(broker.env_overlay('run'))
                wire = broker._dispatch(dict(op='request', **asdict(request())), None)
                self.assertEqual(wire['status'], 'unsupported')
                self.assertTrue(wire['detail'])
                with self.assertRaisesRegex(rb.BrokerUnavailableError, 'supervision_unavailable'):
                    c.acquire(asdict(request()))
                with patch.object(subprocess, 'Popen') as proc, self.assertRaisesRegex(rb.BrokerUnavailableError, 'supervision_unavailable'):
                    c.run_supervised(['never-launched'], req_dict=asdict(request()))
                proc.assert_not_called()
                self.assertEqual(c._call('status')['active_leases'], 0)

    def test_liveness_and_shutdown_escalate_for_stopped_guardian(self):
        # Exercise both watchdog paths; ordinary long work with heartbeats is
        # not timed out. The stopped guardian must wake and reap its orphan.
        for during_shutdown in (False, True):
            with self.subTest(shutdown=during_shutdown), ThreadPoolExecutor(1) as pool:
                with patch.object(rb, 'HEARTBEAT_SECONDS', .7), rb.ResourceBroker(ledger(), runtime_dir=self.root) as broker:
                    client = rb.BrokerClient.from_env(broker.env_overlay('run'))
                    dest = self.root / str(during_shutdown)
                    future = pool.submit(_tree, client, dest)
                    until(lambda: dest.exists() and len(dest.read_text().split()) == 2)
                    orphan, leader = map(int, dest.read_text().split())
                    with broker._lock:
                        attempt, = broker._attempts.values()
                        rb._signal_fd(attempt.guardian_fd, signal.SIGSTOP)
                    if not during_shutdown:
                        with self.assertRaises(rb.BrokerUnavailableError):
                            future.result(4)
                with self.assertRaises(rb.BrokerUnavailableError):
                    future.result(1)
                self.assertTrue(rb._gone(leader))
                self.assertIsNone(rb._stat(orphan))

    def test_unresolved_shutdown_preserves_body_exception(self):
        with self.assertRaisesRegex(rb.BrokerUnavailableError, '1 leases') as err:
            with rb.ResourceBroker(ledger(), runtime_dir=self.root) as broker:
                rb.BrokerClient.from_env(broker.env_overlay('run')).acquire(asdict(request()))
                raise RuntimeError('body failure')
        self.assertEqual(str(err.exception.__cause__), 'body failure')

    def test_heartbeats_renew_liveness_not_command_wall_timeout(self):
        with patch.object(rb, 'HEARTBEAT_SECONDS', .55), rb.ResourceBroker(ledger(), runtime_dir=self.root) as broker:
            c = rb.BrokerClient.from_env(broker.env_overlay('run'))
            rc, _ = c.run_supervised([sys.executable, '-c', 'import time; time.sleep(1.8)'],
                                     req_dict=asdict(request()))
            self.assertEqual(rc, 0)
            self.assertFalse(c._call('status')['draining'])

    def test_frame_deadline_bounded_workers_and_cleanup(self):
        with ExitStack() as peers, patch.object(rb, 'MAX_CONNECTIONS', 3), patch.object(rb, 'FRAME_SECONDS', .35):
            with rb.ResourceBroker(ledger(), runtime_dir=self.root) as broker:
                c = rb.BrokerClient.from_env(broker.env_overlay('run'))
                def connect():
                    sock = peers.enter_context(socket.socket(socket.AF_UNIX))
                    sock.settimeout(1)
                    sock.connect(c.address)
                    return sock
                slow = connect()
                slow.sendall(b'{')
                time.sleep(.22)
                slow.sendall(b' ')
                # Timeout is measured from accept, not from latest byte.
                time.sleep(.19)
                self.assertEqual(slow.recv(1), b'')
                idle = [connect() for _ in range(3)]
                self.assertEqual(c._call('status')['active_leases'], 0)
                self.assertLessEqual(len(broker._server.clients), 3)
                self.assertTrue(broker._thread.is_alive())
            self.assertFalse(broker._thread.is_alive())
            self.assertEqual(broker._server.clients, {})
            for sock in idle:
                self.assertEqual(sock.recv(1), b'')

    def test_stalled_probe_times_out_without_operator_or_shutdown(self):
        entered = multiprocessing.get_context('spawn').Event()
        book = ledger(sampler=rb.IsolatedSampler(partial(slow_sample, entered)))
        with patch.object(rb, 'PROBE_SECONDS', .65), rb.ResourceBroker(book, runtime_dir=self.root) as broker:
            client = rb.BrokerClient.from_env(broker.env_overlay('run'))
            with self.assertRaisesRegex(rb.BrokerUnavailableError, 'draining'):
                client.acquire(asdict(request()), timeout_seconds=3, poll_interval=.05)
            self.assertTrue(entered.is_set())
            self.assertEqual(book.snapshot()['active_leases'], 0)
            self.assertTrue(client._call('status')['draining'])
            until(lambda: not broker._meter.proc.is_alive())

    def test_journal_stall_is_bounded_and_cleanup_unconditional(self):
        with self.assertRaisesRegex(rb.BrokerUnavailableError, 'journal_failure'):
            with rb.ResourceBroker(ledger(), runtime_dir=self.root) as broker:
                broker._journal.proc.send_signal(signal.SIGSTOP)
                client = rb.BrokerClient.from_env(broker.env_overlay('run'))
                start = time.monotonic()
                with self.assertRaisesRegex(rb.BrokerUnavailableError, 'journal_failure'):
                    client.acquire(asdict(request()), timeout_seconds=4)
                self.assertEqual(client._call('status')['active_leases'], 0)
        self.assertLess(time.monotonic()-start, 4)
        self.assertFalse(Path(broker._address).exists())
        self.assertIsNotNone(broker._journal.proc.returncode)

    def test_private_parents_and_existing_journal(self):
        linked = self.root / 'link'
        linked.symlink_to(self.root)
        public = self.root / 'public'
        public.mkdir(mode=0o755)
        journal = self.root / 'log'
        journal.touch(mode=0o644)
        fifo = self.root / 'fifo'
        os.mkfifo(fifo, 0o600)
        alias = self.root / 'alias'
        alias.symlink_to(journal)
        for directory, path in ((linked/'nested', None), (public, None), (self.root, journal),
                                (self.root, fifo), (self.root, alias)):
            with self.subTest(path=path), self.assertRaises((ValueError, OSError)):
                with rb.ResourceBroker(ledger(), runtime_dir=directory, journal_path=path):
                    self.fail('unsafe directory or journal accepted')
        self.assertFalse((self.root / 'nested').exists())
        self.assertEqual(journal.read_bytes(), b'')

    def test_journal_enospc_at_each_transition(self):
        for transition in ('grant', 'started', 'finished', 'shutdown'):
            with self.subTest(transition=transition):
                book = ledger()
                broker = rb.ResourceBroker(book, runtime_dir=self.root)
                original = broker._record
                def write(op, **fields):
                    if op == transition:
                        raise OSError(errno.ENOSPC, 'journal full')
                    original(op, **fields)
                with patch.object(broker, '_record', side_effect=write), self.assertRaisesRegex(rb.BrokerUnavailableError, 'journal_failure'):
                    with broker:
                        c = rb.BrokerClient.from_env(broker.env_overlay('run'))
                        if transition == 'grant':
                            with self.assertRaisesRegex(rb.BrokerUnavailableError, 'journal_failure'):
                                c.acquire(asdict(request()))
                        elif transition != 'shutdown':
                            key = c.acquire(asdict(request()))['lease_id']
                            with subprocess.Popen([sys.executable,'-c','import time; time.sleep(10)'], start_new_session=True) as p:
                                try:
                                    if transition == 'started':
                                        with self.assertRaisesRegex(rb.BrokerUnavailableError, 'journal_failure'):
                                            c.started(key, pid=p.pid, pgid=p.pid)
                                    else:
                                        c.started(key, pid=p.pid, pgid=p.pid)
                                finally:
                                    p.kill()
                            if transition == 'finished':
                                with self.assertRaisesRegex(rb.BrokerUnavailableError, 'journal_failure'):
                                    c.finished(key)
                        if transition != 'shutdown':
                            self.assertTrue(c._call('status')['draining'])
                            with self.assertRaisesRegex(rb.BrokerUnavailableError, 'draining'):
                                c.acquire(asdict(request('after_failure')))
                self.assertEqual(book.snapshot()['active_leases'], int(transition in ('started','finished')))
                self.assertEqual(broker._journal.sock.fileno(), -1)
                self.assertFalse(Path(broker._address).parent.exists())
                self.assertFalse(broker._thread.is_alive())


def _env_sample():
    return sample(own=int(os.environ['GPM_TEST_METER_ROOM']))


def _busy_probe(root):
    child = subprocess.Popen([sys.executable,'-ISc','import time; time.sleep(30)'])
    # Neither owner open files nor its journal socket should survive in forked
    # probes. A sleeping descendant exercises group cleanup, not just PDEATHSIG.
    fds = [os.readlink(p) for p in Path('/proc/self/fd').iterdir() if p.exists()]
    (root/'probe').write_text(json.dumps([os.getpid(), child.pid, fds]))
    time.sleep(30)
    return sample()


def _busy_owner(root, method, paused):
    if paused:
        rb.PROBE_SECONDS = 1.5
    with (root/'owner-only').open('w'), rb.ResourceBroker(
            ledger(sampler=rb.IsolatedSampler(partial(_busy_probe, root), method)), runtime_dir=root) as b:
        journal_socket = os.readlink(f'/proc/self/fd/{b._journal.sock.fileno()}')
        (root/'helpers').write_text(json.dumps([b._meter.proc.pid, b._journal.proc.pid, journal_socket]))
        rb.BrokerClient.from_env(b.env_overlay('run')).acquire(asdict(request()))


def _abrupt_owner_replay(root, method, paused=False):
    # This disposable test process, not the application/test runner, adopts
    # helper orphans. Reap and verify absence rather than treating Z as exit.
    import ctypes
    assert ctypes.CDLL(None).prctl(36,1,0,0,0) == 0
    owner = multiprocessing.get_context('spawn').Process(target=_busy_owner, args=(root, method, paused))
    owner.start()
    try:
        until(lambda: (root/'probe').exists() and (root/'probe').stat().st_size > 0)
        probe, child, fds = json.loads((root/'probe').read_text())
        monitor, writer, journal_socket = json.loads((root/'helpers').read_text())
        watcher_fds = [os.readlink(p) for p in Path(f'/proc/{monitor}/fd').iterdir() if p.exists()]
        for observed in (fds, watcher_fds):
            assert str(root/'owner-only') not in observed and journal_socket not in observed
        if paused:
            os.kill(owner.pid, signal.SIGSTOP)
            # The owner is alive but cannot enforce any timeout. The watchdog
            # alone must kill and reap the probe and its sleeping descendant.
            until(lambda: rb._stat(probe) is None and rb._stat(child) is None, 2.5)
            assert rb._stat(writer) is not None
        owner.kill(); owner.join(2)
        def gone():
            for pid in (probe,child,monitor,writer):
                try:
                    os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    pass
            return all(rb._stat(pid) is None for pid in (probe,child,monitor,writer))
        until(gone, rb.PROBE_SECONDS)
    finally:
        if owner.is_alive():
            owner.kill(); owner.join(2)
        # Test failure must not leak a helper even if the code regresses.
        until(lambda: _reclaim_test_children(), 3)


def _reclaim_test_children():
    for pid in Path('/proc/thread-self/children').read_text().split():
        os.kill(int(pid), signal.SIGKILL)
        os.waitpid(int(pid), 0)
    return not Path('/proc/thread-self/children').read_text().split()


class RoundTwoTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_owner_state_changes_are_not_detached(self):
        room = [86]
        with self.assertRaisesRegex(ValueError, 'detached callback'):
            with rb.ResourceBroker(ledger(sampler=lambda: sample(own=room[0])),runtime_dir=self.root):
                self.fail('mutable closure silently copied')
        source = rb.OwnerSamples(sample(own=room[0]))
        with rb.ResourceBroker(ledger(sampler=source), runtime_dir=self.root) as b:
            client = rb.BrokerClient.from_env(b.env_overlay('run'))
            room[0] = 0
            source.publish(sample(own=room[0]))
            self.assertEqual(client._call('request', **asdict(request()))['reason'], 'memory_headroom')
            self.assertEqual(client._call('status')['active_leases'], 0)
            source.publish(sample())
            self.assertEqual(client.run_supervised(['true'],req_dict=asdict(request()))[0], 0)

    def test_isolated_probe_gets_current_context(self):
        with patch.dict(os.environ, GPM_TEST_METER_ROOM='86'), rb.ResourceBroker(
                ledger(sampler=rb.IsolatedSampler(_env_sample)), runtime_dir=self.root) as b:
            client = rb.BrokerClient.from_env(b.env_overlay('run'))
            os.environ['GPM_TEST_METER_ROOM'] = '0'
            self.assertEqual(client._call('request', wait_seconds=.4, **asdict(request()))['reason'], 'memory_headroom')
            os.environ['GPM_TEST_METER_ROOM'] = '86'
            self.assertEqual(client.run_supervised(['true'],req_dict=asdict(request()))[0], 0)

    def test_slow_and_fast_idle_acquire_do_not_starve(self):
        for poll in (.65,.05):
            with rb.ResourceBroker(ledger(),runtime_dir=self.root) as b:
                c = rb.BrokerClient.from_env(b.env_overlay('run'))
                state = c._call('status')
                self.assertFalse(state['draining']); self.assertFalse(state['meter_ready'])
                key = c.acquire(asdict(request()), timeout_seconds=2.4,poll_interval=poll)['lease_id']
                with subprocess.Popen(['sleep','2'], start_new_session=True) as p:
                    try:
                        c.started(key,pid=p.pid,pgid=p.pid)
                    finally:
                        p.kill()
                c.finished(key)

    def test_slow_successful_journal_acks_do_not_kill_healthy_companion(self):
        self._slow_terminal_replay(finish_in_backlog=False)

    def test_guardian_finishes_inside_terminal_backlog_without_draining(self):
        self._slow_terminal_replay(finish_in_backlog=True)

    def _slow_terminal_replay(self, *, finish_in_backlog):
        # Five leases need not consume five real CPUs in this deterministic replay.
        with patch.object(os, 'sched_getaffinity', return_value=set(range(5))):
            book = ledger(cpu=5)
        started, finish = self.root/'started', self.root/'finish'
        complete = self.root/'complete'
        script = """from pathlib import Path
import sys,time
s,f,c = map(Path,sys.argv[1:]); s.touch()
end = time.monotonic()+10
while not f.exists() and time.monotonic()<end: time.sleep(.02)
assert f.exists(); c.touch()"""
        with rb.ResourceBroker(book, runtime_dir=self.root) as b, ThreadPoolExecutor(5) as pool:
            c = rb.BrokerClient.from_env(b.env_overlay('run'))
            keys = []
            for i in range(4):
                key = c.acquire(asdict(request(i)))['lease_id']
                keys.append(key)
                with subprocess.Popen(['sleep','2'], start_new_session=True) as p:
                    try:
                        c.started(key, pid=p.pid, pgid=p.pid)
                    finally:
                        p.kill()
            companion = pool.submit(c.run_supervised, [sys.executable,'-c',script,started,finish,complete],
                                    req_dict=asdict(request('companion')))
            until(started.exists)
            write, committing = b._journal.write, threading.Event()
            charged_before_ack = []

            def slow_success(line):
                record = json.loads(line)
                if record['op'] == 'finished':
                    charged_before_ack.append(book.snapshot()['active_leases'])
                    if record['lease_id'] in keys:
                        committing.set()
                        time.sleep(.64)
                write(line)
            # Observe complete queued frames on the selector thread, not just
            # client writes: the companion must wait behind all four commits.
            handle = b._server.handle
            received = set()
            backlog, terminal = threading.Event(), threading.Event()

            def observe(sock):
                handle(sock)
                state = b._server.clients.get(sock)
                if state and state[2] and state[2][1]['op'] == 'finished':
                    key = state[2][1]['lease_id']
                    if key in keys:
                        received.add(key)
                        if len(received) == 4:
                            backlog.set()
                    else:
                        terminal.set()

            try:
                with patch.object(b._server, 'handle', observe), patch.object(b._journal, 'write', slow_success):
                    replies = [pool.submit(c.finished, key) for key in keys]
                    self.assertTrue(committing.wait(2))
                    # No prematurely freed lease or blocked status during fsync.
                    self.assertEqual(c._call('status',timeout=.4)['active_leases'], 5)
                    self.assertFalse(any(f.done() for f in replies))
                    if finish_in_backlog:
                        self.assertTrue(backlog.wait(2))
                        finish.touch()
                        self.assertTrue(terminal.wait(2))
                        self.assertTrue(complete.exists())
                        self.assertFalse(all(f.done() for f in replies))
                    for f in replies:
                        f.result(5)
                    if finish_in_backlog:
                        self.assertEqual(companion.result(3)[0], 0)
                        self.assertEqual(charged_before_ack, [5, 4, 3, 2, 1])
            finally:
                finish.touch()
            self.assertEqual(companion.result(3)[0], 0)
            self.assertTrue(complete.exists())
            state = c._call('status')
            self.assertFalse(state['draining'])
            self.assertEqual(state['active_leases'], 0)
            if finish_in_backlog:
                self.assertEqual(c.run_supervised(['true'], req_dict=asdict(request('next')))[0], 0)

    def test_sole_preparation_progresses_when_incumbent_finishes(self):
        source = rb.OwnerSamples(sample(own=85))
        journal = self.root/'handoff.jsonl'
        with patch.object(os, 'sched_getaffinity', return_value={0, 1}):
            book = ledger(cpu=2, sampler=source)
        with rb.ResourceBroker(book, runtime_dir=self.root, journal_path=journal) as b, ThreadPoolExecutor(2) as pool:
            c = rb.BrokerClient.from_env(b.env_overlay('run'))
            key = c.acquire(asdict(request('incumbent', peak=70)))['lease_id']
            selected, proceed = threading.Event(), threading.Event()
            prepare = c._prepare

            def gated_prepare(req):
                ticket = prepare(req)
                if req['attempt'] == 'younger':
                    selected.set()
                    if not proceed.wait(5):
                        raise TimeoutError('incumbent did not finish')
                else:
                    # No second uncharged helper pair: the older caller may
                    # spawn only after the younger group has been charged.
                    records = map(json.loads, journal.read_text().splitlines())
                    self.assertTrue(any(r['op'] == 'grant' and r['attempt'] == 'younger' for r in records))
                return ticket

            with patch.object(c, '_prepare', gated_prepare):
                jobs = []
                try:
                    with subprocess.Popen(['sleep', '20'], start_new_session=True) as p:
                        try:
                            c.started(key, pid=p.pid, pgid=p.pid)
                            jobs.append(pool.submit(c.run_supervised, ['true'], req_dict=asdict(request('older', 50))))
                            until(lambda: c._call('status')['queued'] == 1)
                            jobs.append(pool.submit(c.run_supervised, ['true'], req_dict=asdict(request('younger', 10))))
                            self.assertTrue(selected.wait(3))
                        finally:
                            p.kill()
                    c.finished(key)  # exited and reaped, before younger guardian registration
                    source.publish(sample(own=85))
                    state = c._call('status')
                    self.assertEqual((state['queued'], state['active_leases'], state['granted_cpu']), (2, 0, 0))
                    proceed.set()
                    for job in jobs:
                        rc, receipt = job.result(3)
                        self.assertEqual((rc, receipt['cpu']), (0, 1))
                        self.assertLessEqual(receipt['peak_bytes'], receipt['headroom_bytes'])
                finally:
                    proceed.set()
                    if any(not job.done() for job in jobs):
                        c._call('cancel', scope='run')  # failure cleanup only
            state = c._call('status')
            self.assertEqual((state['queued'], state['active_leases'], state['draining']), (0, 0, False))
            self.assertIsNone(b._prep)

    def test_owner_death_during_probe_reaps_helpers_and_descendant(self):
        for method in ('fork', 'spawn'):
            with self.subTest(method=method):
                path = self.root / method
                path.mkdir(mode=0o700)
                child = multiprocessing.get_context('spawn').Process(target=_abrupt_owner_replay,args=(path,method))
                child.start(); child.join(15)
                if child.is_alive():
                    child.kill(); child.join(2)
                    self.fail('owner death replay timed out')
                self.assertEqual(child.exitcode, 0)

    def test_probe_deadline_survives_stopped_owner(self):
        p = multiprocessing.get_context('spawn').Process(target=_abrupt_owner_replay,
                                                         args=(self.root, 'spawn', True))
        p.start(); p.join(12)
        if p.is_alive():
            p.kill(); p.join(2)
            self.fail('independent probe deadline replay timed out')
        self.assertEqual(p.exitcode, 0)

    def test_zero_room_waiters_do_not_create_preparation_processes(self):
        source = rb.OwnerSamples(sample(own=0))
        with rb.ResourceBroker(ledger(sampler=source),runtime_dir=self.root) as b, ThreadPoolExecutor(5) as pool:
            c = rb.BrokerClient.from_env(b.env_overlay('run'))
            with patch.object(subprocess, 'Popen', side_effect=AssertionError('unadmitted helper')) as spawn:
                jobs = [pool.submit(c.run_supervised,['true'],req_dict=asdict(request(i))) for i in range(5)]
                until(lambda: c._call('status')['queued'] == 5)
                self.assertIsNone(b._prep)
                self.assertEqual(c._call('status')['active_leases'],0)
                c._call('cancel', scope='run')
                for j in jobs:
                    with self.assertRaisesRegex(rb.BrokerUnavailableError, 'cancelled'):
                        j.result(3)
                spawn.assert_not_called()
            # Even with room, the owner can have only one uncharged preparation.
            req = asdict(replace(request(), scope='next'))
            source.publish(sample())
            ticket = c._prepare(req)
            self.assertEqual(c._call('prepare', **dict(req,attempt='other'))['reason'],'preparation_slot')
            c._call('release_prepare',prep_id=ticket)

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
        with self.assertRaises(rb.BrokerUnavailableError):
            rb.BrokerClient.from_env({rb.ADDRESS: ''})
        # Omitted token is accepted over the private 0700 Unix socket; wrong token is still rejected.
        tokenless = rb.BrokerClient.from_env({rb.ADDRESS: str(path), rb.SCOPE: 'run'})
        self.assertEqual(tokenless._call('status')['active_leases'], 0)
        bad = rb.BrokerClient.from_env(dict(self.env, CGAT_RESOURCE_TOKEN='wrong'))
        with self.assertRaisesRegex(rb.BrokerUnavailableError, 'invalid_token'):
            bad.acquire(asdict(request()))
        with patch.object(subprocess, 'Popen') as popen, self.assertRaises(rb.BrokerUnavailableError):
            bad.run_supervised(['not-launched'], req_dict=asdict(request()))
        popen.assert_not_called()
        self.assertEqual(self.client._call('status')['active_leases'], 0)

    def test_original_request_validated_before_fixed_cpu_or_spawn(self):
        req = asdict(request())
        for patch_req in ({'min_cpu': 2}, {'desired_cpu': True}, {'min_cpu': True},
                          {'desired_cpu': 0}, {'min_cpu': 1.0}, {'min_cpu': None}):
            fields = dict(req, **patch_req)
            if fields['min_cpu'] is None:
                del fields['min_cpu']
            with self.subTest(fields=fields), patch.object(subprocess, 'Popen') as proc:
                with self.assertRaises((ValueError, TypeError)):
                    self.client.acquire(fields)
                with self.assertRaises((ValueError, TypeError)):
                    self.client.run_supervised(['unused'], req_dict=fields)
                with self.assertRaisesRegex(rb.BrokerUnavailableError, 'invalid_request'):
                    self.client._call('request', **fields)
                proc.assert_not_called()
        self.assertEqual(self.journal.read_bytes(), b'')

    def test_provable_prelaunch_failures_and_large_internal_argv(self):
        req = asdict(request())
        for argv, opts in ((['unused'], {'cwd': self.root/'absent'}), (['bad\0arg'], {}),
                           ([], {}), (['unused'], {'env': {'illegal=key': 'v'}})):
            with self.assertRaises((OSError, ValueError)):
                self.client.run_supervised(argv, req_dict=req, **opts)
            self.assertEqual(self.client._call('status')['active_leases'], 0)
        self.assertEqual(self.journal.read_bytes(), b'')
        arg = 'x' * (rb.MAX_LINE+100)
        rc, _ = self.client.run_supervised([sys.executable, '-c',
            'import sys; sys.exit(len(sys.argv[1]) != 65636)', arg], req_dict=req)
        self.assertEqual(rc, 0)

    def test_started_replay_is_idempotent_and_validation_precedes_mutation(self):
        for bad in (True, '0'):
            with self.assertRaisesRegex(rb.BrokerUnavailableError, 'invalid_request'):
                self.client._call('request', wait_seconds=bad, **asdict(request()))
        key = self.client.acquire(asdict(request()))['lease_id']
        with subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], start_new_session=True) as p:
            try:
                original = dict(lease_id=key, pid=p.pid, pgid=p.pid, start_ticks=rb._stat(p.pid)[-1])
                for op, fields in [('cancel', {'scope': []}), ('cancel', {'scope':'run','disconnected':1}),
                                   ('started', dict(original, pgid=float(p.pid))),
                                   ('started', dict(original, guarded=1)),
                                   ('finished', dict(lease_id=key, exit_status={}))]:
                    with self.assertRaisesRegex(rb.BrokerUnavailableError, 'invalid_request'):
                        self.client._call(op, **fields)
                self.client._call('started', **original)
                with self.broker._lock:
                    self.broker._attempts[key].deadline = time.monotonic() - 1
                self.client._call('started', **original)
                for changed in (dict(original, guarded=True), dict(original, start_ticks='0')):
                    with self.assertRaises(rb.BrokerUnavailableError):
                        self.client._call('started', **changed)
                self.assertFalse(self.client._call('status', lease_id=key)['cancelled'])
                self.client._call('cancel', scope='run')
                with self.assertRaisesRegex(rb.BrokerUnavailableError, 'cancelled'):
                    self.client._call('started', **original)
            finally:
                p.kill()
        self.client.finished(key)
        ops = [json.loads(line)['op'] for line in self.journal.read_bytes().splitlines()]
        self.assertEqual(ops, ['grant', 'started', 'cancel', 'finished'])

    def test_documented_raw_client_no_cgat_imports(self):
        script = """import json,os,socket,sys,subprocess
from pathlib import Path
def rpc(op, **fields):
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(os.environ['CGAT_RESOURCE_BROKER'])
        fields.update(op=op,token=os.environ['CGAT_RESOURCE_TOKEN'])
        s.sendall(json.dumps(fields).encode()+b'\\n')
        s.shutdown(socket.SHUT_WR)
        return json.loads(s.makefile('rb').readline())
g=rpc('request',scope='run',attempt='raw',stage='tiny',min_cpu=1,desired_cpu=1,peak_bytes=1,wait_seconds=2)
assert g['status']=='grant',g
with subprocess.Popen([sys.executable,'-c','input()'], stdin=subprocess.PIPE,start_new_session=True) as p:
    ticks=Path(f'/proc/{p.pid}/stat').read_text().rsplit(')',1)[1].split()[19]
    assert rpc('started',lease_id=g['lease_id'],pid=p.pid,pgid=p.pid,start_ticks=ticks)['status']=='ok'
    p.communicate(b'\\n',timeout=2)
assert rpc('finished',lease_id=g['lease_id'],exit_status='ok')['status']=='ok'
assert rpc('status')['active_leases']==0"""
        subprocess.run([sys.executable, '-ISc', script], env=dict(os.environ, **self.env), check=True, timeout=6)

    def test_foreground_helper_completes_after_leader_exit(self):
        dest = self.root / 'helper'
        script = "import os,sys,time; pid=os.fork(); pid and os._exit(0); time.sleep(.25); open(sys.argv[1],'w').write('done')"
        rc, _ = self.client.run_supervised([sys.executable, '-c', script, dest], req_dict=asdict(request()))
        self.assertEqual((rc, dest.read_text()), (0, 'done'))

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
                                          caller_pid=os.getpid(), prep_id=self.client._prepare(asdict(request())),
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

    @unittest.skipUnless(rb.LINUX, 'requires Linux procfs and pidfd')
    def test_lost_prepared_grant_reconciles_by_prep_id_and_dead_guardian_retires(self):
        # Subtest A: guardian loses grant reply (no lease_id) and reconciles via finished(prep_id=...)
        prep_id = self.client._prepare(asdict(request('lost-reply')))
        guardian_code = """
import json, socket, subprocess, sys
from pathlib import Path
sock_path, token, scope, prep_id = sys.argv[1:5]
def rpc(payload):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(sock_path)
        s.sendall(json.dumps(payload).encode() + b'\\n')
        with s.makefile('rb') as f:
            return json.loads(f.readline())
p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(0.05)'], start_new_session=True)
ticks = Path(f'/proc/{p.pid}/stat').read_text().rsplit(') ', 1)[1].split()[19]
grant = rpc({
    'op': 'request', 'token': token, 'scope': scope, 'prep_id': prep_id,
    'ready_group': {'pid': p.pid, 'pgid': p.pid, 'start_ticks': ticks},
    'attempt': 'lost-reply', 'stage': 'assemble', 'min_cpu': 1, 'desired_cpu': 1,
    'peak_bytes': 10, 'wait_seconds': 1,
})
assert grant['status'] == 'grant', grant
p.wait()
# Reconcile purely by prep_id + process identity (idempotent replay too)
for _ in range(2):
    fin = rpc({
        'op': 'finished', 'token': token, 'scope': scope, 'prep_id': prep_id,
        'attempt': 'lost-reply', 'stage': 'assemble', 'pid': p.pid, 'pgid': p.pid, 'start_ticks': ticks,
        'exit_status': 'ok',
    })
    assert fin['status'] == 'ok', fin
"""
        subprocess.run(
            [sys.executable, '-c', guardian_code, self.env[rb.ADDRESS], self.env[rb.TOKEN], self.env[rb.SCOPE], prep_id],
            check=True, timeout=10,
        )
        self.assertEqual(self.book.snapshot()['active_leases'], 0)

        # Subtest B: cancelled guarded attempt whose guardian is killed and whose group exits retires cleanly
        prep_id2 = self.client._prepare(asdict(request('dead-guardian')))
        ready_file = self.root / 'dead_guardian_ready'
        guardian_die = """
import json, socket, subprocess, sys, time
from pathlib import Path
sock_path, token, scope, prep_id, marker = sys.argv[1:6]
def rpc(payload):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(sock_path)
        s.sendall(json.dumps(payload).encode() + b'\\n')
        with s.makefile('rb') as f:
            return json.loads(f.readline())
p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(0.08)'], start_new_session=True)
ticks = Path(f'/proc/{p.pid}/stat').read_text().rsplit(') ', 1)[1].split()[19]
grant = rpc({
    'op': 'request', 'token': token, 'scope': scope, 'prep_id': prep_id,
    'ready_group': {'pid': p.pid, 'pgid': p.pid, 'start_ticks': ticks},
    'attempt': 'dead-guardian', 'stage': 'assemble', 'min_cpu': 1, 'desired_cpu': 1,
    'peak_bytes': 10, 'wait_seconds': 1,
})
assert grant['status'] == 'grant', grant
Path(marker).write_text(str(p.pid))
time.sleep(20)
"""
        g = subprocess.Popen([
            sys.executable, '-c', guardian_die,
            self.env[rb.ADDRESS], self.env[rb.TOKEN], self.env[rb.SCOPE], prep_id2, str(ready_file),
        ])
        try:
            until(ready_file.exists)
            self.assertEqual(self.book.snapshot()['active_leases'], 1)
            self.client._call('cancel', scope='run')
            g.kill()
            g.wait(5)
        finally:
            if g.poll() is None:
                g.kill()
                g.wait(5)
        until(lambda: self.book.snapshot()['active_leases'] == 0, timeout=5)
        self.assertEqual(self.book.snapshot()['active_leases'], 0)

    @unittest.skipUnless(rb.LINUX, 'requires Linux procfs and pidfd')
    def test_ordinary_request_accepts_first_time_guarded_started_and_rejects_mode_flip(self):
        grant = self.client.acquire(asdict(request('degap-guarded')))
        key = grant['lease_id']
        p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], start_new_session=True)
        try:
            ticks = Path(f'/proc/{p.pid}/stat').read_text().rsplit(') ', 1)[1].split()[19]
            # First-time guarded=True registration on an ordinary request succeeds (DEGAP ResourceLeaseClient wire shape)
            r1 = self.client._call('started', lease_id=key, pid=p.pid, pgid=p.pid, start_ticks=ticks, guarded=True)
            self.assertEqual(r1['status'], 'ok', r1)
            # Replaying with same guarded=True is idempotent
            r2 = self.client._call('started', lease_id=key, pid=p.pid, pgid=p.pid, start_ticks=ticks, guarded=True)
            self.assertEqual(r2['status'], 'ok', r2)
            # Flipping supervision mode after already bound is still rejected
            with self.assertRaises(rb.BrokerUnavailableError):
                self.client._call('started', lease_id=key, pid=p.pid, pgid=p.pid, start_ticks=ticks, guarded=False)
        finally:
            p.kill()
            p.wait(3)
        self.client.finished(key)
        self.assertEqual(self.book.snapshot()['active_leases'], 0)

    @unittest.skipUnless(rb.LINUX, 'requires Linux procfs')
    def test_old_kernel_signal_fallback_never_kills_reused_pid_or_own_pgrp(self):
        p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], start_new_session=True)
        try:
            with patch('os.killpg') as mock_killpg, patch.object(rb, '_signal_fd') as mock_sigfd, patch('os.kill') as mock_kill:
                # Mismatched start_ticks (simulated recycled PID occupant) -> ZERO signals
                reused = rb._Attempt('run', (os.getpid(), '0'), time.monotonic() + 10)
                reused.pid = p.pid
                reused.ticks = '999999999999'
                reused.pidfd = None
                reused.signal_registered()
                # Broker's own PGID -> ZERO signals
                own = rb._Attempt('run', (os.getpid(), '0'), time.monotonic() + 10)
                own.pid = os.getpgrp()
                own.pidfd = None
                own.signal_registered()
                # PID <= 1 -> ZERO signals
                init = rb._Attempt('run', (os.getpid(), '0'), time.monotonic() + 10)
                init.pid = 1
                init.pidfd = None
                init.signal_registered()
                mock_killpg.assert_not_called()
                mock_sigfd.assert_not_called()
                mock_kill.assert_not_called()
        finally:
            p.kill()
            p.wait(3)

    @unittest.skipUnless(rb.LINUX, 'requires Linux procfs and pidfd')
    def test_old_kernel_cancel_reaped_leader_terminates_surviving_helper(self):
        # Real subreaper guardian + isolated session leader + surviving sleep helper:
        # leader exits and is reaped while helper stays alive (reparented to live guardian).
        # Old-kernel EINVAL on pidfd group flag still terminates helper via guardian anchor.
        marker = self.root / 'reaped_leader_info'
        guardian_script = (
            'import ctypes, json, os, socket, subprocess, sys, time\n'
            'from pathlib import Path\n'
            'ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)\n'  # PR_SET_CHILD_SUBREAPER
            'sock_path, token, scope, marker_path = sys.argv[1:5]\n'
            'def rpc(payload):\n'
            '    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:\n'
            '        s.connect(sock_path)\n'
            '        s.sendall(json.dumps(payload).encode() + b"\\n")\n'
            '        with s.makefile("rb") as f:\n'
            '            return json.loads(f.readline())\n'
            'grant = rpc({"op": "request", "token": token, "scope": scope, "attempt": "reaped-leader",\n'
            '             "stage": "assemble", "min_cpu": 1, "desired_cpu": 1, "peak_bytes": 10, "wait_seconds": 1})\n'
            'assert grant["status"] == "grant", grant\n'
            'hfile = marker_path + ".h"\n'
            'lcode = "import subprocess, sys; h=subprocess.Popen([sys.executable, \'-c\', \'import time; time.sleep(30)\']); open(sys.argv[1], \'w\').write(str(h.pid))"\n'
            'leader = subprocess.Popen([sys.executable, "-c", lcode, hfile], start_new_session=True)\n'
            'ticks = Path(f"/proc/{leader.pid}/stat").read_text().rsplit(") ", 1)[1].split()[19]\n'
            'st = rpc({"op": "started", "token": token, "scope": scope, "lease_id": grant["lease_id"],\n'
            '          "pid": leader.pid, "pgid": leader.pid, "start_ticks": ticks, "guarded": True})\n'
            'assert st["status"] == "ok", st\n'
            'leader.wait(5)\n'
            'while not os.path.exists(hfile) or not Path(hfile).read_text().strip().isdigit(): time.sleep(0.01)\n'
            'hpid = int(Path(hfile).read_text().strip())\n'
            'Path(marker_path).write_text(f"{leader.pid} {hpid} {grant[\'lease_id\']}")\n'
            '# Wait for helper to be killed by broker cancel, then reap & finish\n'
            'deadline = time.monotonic() + 10\n'
            'while time.monotonic() < deadline:\n'
            '    try:\n'
            '        pid, _ = os.waitpid(-1, os.WNOHANG)\n'
            '        if pid == hpid:\n'
            '            break\n'
            '    except ChildProcessError:\n'
            '        break\n'
            '    time.sleep(0.02)\n'
            'rpc({"op": "finished", "token": token, "scope": scope, "lease_id": grant["lease_id"], "exit_status": "cancelled"})\n'
        )
        g = subprocess.Popen([
            sys.executable, '-c', guardian_script,
            self.env[rb.ADDRESS], self.env[rb.TOKEN], self.env[rb.SCOPE], str(marker),
        ])
        helper_pid = None
        try:
            until(lambda: marker.exists() and len(marker.read_text().split()) == 3, timeout=5)
            leader_pid, helper_pid, _lease_id = marker.read_text().split()
            leader_pid, helper_pid = int(leader_pid), int(helper_pid)
            self.assertIsNone(rb._stat(leader_pid))
            self.assertFalse(rb._gone(leader_pid))
            real_signal_fd = rb._signal_fd
            def old_kernel_signal_fd(fd, sig, flags=0):
                if flags:
                    raise OSError(errno.EINVAL, 'unsupported pidfd group flag')
                return real_signal_fd(fd, sig, 0)
            with patch.object(rb, '_signal_fd', side_effect=old_kernel_signal_fd):
                self.client._call('cancel', scope='run')
                until(lambda: rb._gone(leader_pid), timeout=5)
                until(lambda: self.book.snapshot()['active_leases'] == 0, timeout=5)
            g.wait(5)
            self.assertEqual(g.returncode, 0)
            self.assertTrue(rb._gone(leader_pid))
            self.assertEqual(self.book.snapshot()['active_leases'], 0)
        finally:
            if helper_pid is not None:
                try:
                    os.kill(helper_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if g.poll() is None:
                g.kill()
                g.wait(3)

    @unittest.skipUnless(rb.LINUX, 'requires Linux procfs and pidfd')
    def test_old_kernel_member_scan_skips_eacces_and_refuses_unanchored_pgid(self):
        # Part A: unrelated /proc/<pid>/stat raising EACCES before owned helper must NOT abort cleanup
        helper_file = self.root / 'eacces_helper_pid'
        script = (
            'import subprocess, sys, time\n'
            'h = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])\n'
            'open(sys.argv[1], "w").write(str(h.pid))\n'
            'time.sleep(30)\n'
        )
        leader = subprocess.Popen([sys.executable, '-c', script, str(helper_file)], start_new_session=True)
        helper_pid = None
        try:
            until(lambda: helper_file.exists() and helper_file.read_text().strip().isdigit(), timeout=5)
            helper_pid = int(helper_file.read_text().strip())
            ticks = Path(f'/proc/{leader.pid}/stat').read_text().rsplit(') ', 1)[1].split()[19]
            attempt = rb._Attempt('run', (os.getpid(), '0'), time.monotonic() + 10)
            attempt.pid = leader.pid
            attempt.ticks = ticks
            attempt.pidfd = rb._pidfd_open(leader.pid)
            real_stat = rb._stat
            real_listdir = os.listdir
            real_signal_fd = rb._signal_fd
            try:
                def listdir_with_forbidden(path):
                    if path == '/proc':
                        return ['99999998', *real_listdir(path)]
                    return real_listdir(path)
                def stat_with_eacces(pid):
                    if pid == 99999998:
                        raise PermissionError(errno.EACCES, 'unreadable foreign proc entry')
                    return real_stat(pid)
                def old_kernel_signal_fd(fd, sig, flags=0):
                    if flags:
                        raise OSError(errno.EINVAL, 'unsupported pidfd group flag')
                    return real_signal_fd(fd, sig, 0)
                with (
                    patch('os.listdir', side_effect=listdir_with_forbidden),
                    patch.object(rb, '_stat', side_effect=stat_with_eacces),
                    patch.object(rb, '_signal_fd', side_effect=old_kernel_signal_fd),
                ):
                    attempt.signal_registered()
                leader.wait(5)
                until(lambda: rb._stat(helper_pid) is None or rb._stat(helper_pid)[0] == b'Z', timeout=5)
            finally:
                attempt.close()
        finally:
            if helper_pid is not None:
                try:
                    os.kill(helper_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if leader.poll() is None:
                leader.kill()
                leader.wait(3)

        # Part B: unanchored dead leader + mocked later-session member reusing same numeric PGID -> ZERO signals
        unanchored = rb._Attempt('run', None, time.monotonic() + 10)
        unanchored.pid = 424242
        unanchored.ticks = '100'
        unanchored.pidfd = None
        unanchored.guardian_fd = None
        def fake_stat(pid):
            if pid == 424242:
                return None  # registered leader already exited & reaped
            if pid == 555555:
                return (b'S', 1, 424242, 424242, '200')  # later session reusing numeric PGID/SID
            return None
        with (
            patch('os.listdir', return_value=['555555']),
            patch.object(rb, '_stat', side_effect=fake_stat),
            patch.object(rb, '_pidfd_open') as mock_pidfd,
            patch.object(rb, '_signal_fd') as mock_sigfd,
            patch('os.kill') as mock_kill,
            patch('os.killpg') as mock_killpg,
        ):
            unanchored.signal_registered()
            mock_pidfd.assert_not_called()
            mock_sigfd.assert_not_called()
            mock_kill.assert_not_called()
            mock_killpg.assert_not_called()

    def test_cached_oom_event_holds_brake_until_fresh_stable_sample_or_drain(self):
        now = time.monotonic()
        cached = [sample(at=now - 3.0, events=0)]
        book = ledger(8, sampler=lambda: cached[0])
        st1, lease1 = book.request(request('a1', peak=20))
        self.assertEqual(st1, 'grant')
        # OOM event arrives at now - 2.0
        cached[0] = sample(at=now - 2.0, events=1)
        st2, info2 = book.request(request('a2', peak=20))
        self.assertEqual((st2, info2['reason']), ('queued', 'pressure'))
        # Re-polling the IDENTICAL cached timestamped observation MUST hold the pressure brake
        st3, info3 = book.request(request('a2', peak=20))
        self.assertEqual((st3, info3['reason']), ('queued', 'pressure'))
        # Fresh stable sample (newer timestamp, no new OOM events) clears the brake and grants
        cached[0] = sample(at=now - 1.0, events=1)
        st4, lease2 = book.request(request('a2', peak=20))
        self.assertEqual(st4, 'grant')
        # Ordinary page-cache 'own' dip (without OOM events) still grants immediately
        cached[0] = sample(at=now, own=70, events=1)
        st5, lease3 = book.request(request('a3', peak=20))
        self.assertEqual(st5, 'grant')
        for l in (lease1, lease2, lease3):
            book.finished(l.lease_id)


if __name__ == '__main__':
    unittest.main()
