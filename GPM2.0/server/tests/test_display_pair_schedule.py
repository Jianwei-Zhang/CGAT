import os
from pathlib import Path
import random
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

from server.tools import lgz_evidence_package as package
from server.tools import lgz_display_schedule as schedule


class DisplayScheduleTests(unittest.TestCase):
    def test_cpu_and_memory_bound_with_ordered_results(self):
        for cap, room in [(2, 100), (8, 29)]:
            # Each pair costs 10, so the second case is limited by memory (20 usable).
            end_second = threading.Event()
            lock = threading.Lock()
            active = peak = 0

            def run(i):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)
                if i == 0:
                    self.assertTrue(end_second.wait(3))
                if i == 1:
                    end_second.set()
                with lock:
                    active -= 1
                return str(i)

            with (patch.object(schedule, 'available_room', return_value=(room, 'test')),
                  patch.object(schedule.os, 'sched_getaffinity', return_value=set(range(8)), create=True)):
                self.assertEqual(schedule.ordered_display_map(range(5), lambda _: 10, run, cap), list('01234'))
                self.assertEqual(peak, 2)

    def test_unknown_or_oversized_pair_runs_alone(self):
        for room in (None, 3):
            finished = []
            def run(i):
                self.assertEqual(finished, list(range(i)))
                finished.append(i)
                return i
            with patch.object(schedule, 'available_room', return_value=(room, 'test')):
                self.assertEqual(schedule.ordered_display_map(range(4), lambda _: 10, run, 8), list(range(4)))

    def test_recovers_unknown_budget_before_first_pair_finishes(self):
        ready = threading.Event()
        def run(i):
            if i == 0:
                self.assertTrue(ready.wait(3))
            else:
                ready.set()
            return i
        with (patch.object(schedule, 'available_room', side_effect=[(None, 'unknown'), (100, 'job')]),
              patch.object(schedule.job_headroom, 'RETRY_SECONDS', 0.05),
              patch.object(schedule.os, 'sched_getaffinity', return_value={0, 1}, create=True)):
            self.assertEqual(schedule.ordered_display_map(range(2), lambda _: 10, run, 2), [0, 1])

    def test_supplements_span_cards_without_including_self_or_normal_placements(self):
        first = {'placement_mode': 'grt_promoted', 'source_card_key': 'A',
                 'dataset_name': 'dsA', 'contig_name': 'a', 'target_chr': 'chr1'}
        second = dict(first, source_card_key='B', contig_name='b', placement_mode='cross_chr_grt_usage')
        normal = dict(first, source_card_key='normal', placement_mode='normal')
        vertices = {('chr1', 'dsA'): [('a', 'AA'), ('b', 'GG')], ('chr1', 'dsB'): [('c', 'TT')]}
        sources = {('dsA', 'a'): 'AA', ('dsA', 'b'): 'GG'}
        peers = [{'dataset_name': n} for n in ('dsB', 'dsA', 'empty')]
        def pair(_root, _exe, _threads, card, seq, dataset, targets):
            return seq, dataset, [r[0] for r in targets]
        with (patch.object(package, 'supplemental_pair', side_effect=pair) as mapper,
              patch.object(schedule, 'available_room', return_value=(32 << 30, 'test'))):
            got = package.supplemental_rows_by_card(None, [first, normal, second], sources,
                                                    peers, vertices, {}, 4)
        self.assertEqual(mapper.call_count, 4)
        self.assertEqual(dict(got), {'A': [('AA', 'dsB', ['c']), ('AA', 'dsA', ['b'])],
                                     'B': [('GG', 'dsB', ['c']), ('GG', 'dsA', ['a'])]})

    def test_failed_pair_propagates(self):
        with patch.object(schedule, 'available_room', return_value=(10, 'job')):
            with self.assertRaisesRegex(ValueError, 'mapper failed'):
                schedule.ordered_display_map([1, 2], lambda _: 10, lambda _: self.fail_mapper(), 4)

    @staticmethod
    def fail_mapper():
        raise ValueError('mapper failed')

    @unittest.skipUnless(shutil.which('minimap2'), 'real minimap2 required')
    def test_real_mapper_unchanged_paf_and_old_checkpoint(self):
        exe = {'resolved': shutil.which('minimap2'), 'sha256': 'test', 'minimap_filter': '0.005'}
        sequence = ''.join(random.Random(42).choices('ACGT', k=25000))
        targets, query = [('ref', sequence)], ('q', sequence[1000:19000])
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'GPM_RUN_THREADS': '4'}):
            path = Path(tmp) / 'pair'
            # Legacy command uses prepared -t 4; recovery with a new effective -t does not rerun it.
            args = exe, 4, path, targets, query
            paf = package.run_display_minimap(*args)[2]
            expected = paf.read_bytes()
            self.assertTrue(expected and b'cg:Z:' in expected)
            with patch.object(package.subprocess, 'run', side_effect=AssertionError('cache miss')):
                with patch.dict(os.environ, {'GPM_RUN_THREADS': '32'}):
                    package.run_display_minimap(*args, mapper_threads=1)
            (path / 'checkpoint.json').unlink()
            package.run_display_minimap(*args, mapper_threads=1)
            self.assertIn(' -t 1 ', (path / 'command.txt').read_text())
            self.assertEqual(expected, paf.read_bytes())
