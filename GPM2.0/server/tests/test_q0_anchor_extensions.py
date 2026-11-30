"""Formal anchor extension: sparse proposals, complete competitors, stable reports."""
from collections import defaultdict
from dataclasses import replace
import unittest
from unittest.mock import patch

from server.tests.test_q0_paths import placement, link
from server.tools.lgz_core import q0_paths as paths
from server.tools.lgz_core.q0_admission import _pair_neighbors, _PlacementProgress, _quiet
from server.tools.lgz_core.q0_anchor_extensions import collect_extensions
from server.tools.lgz_core.q0_freeze_workers import FreezeWorkers
from server.tools.lgz_core.q0_sources import Interval, merged_intervals


class AnchorExtensionTests(unittest.TestCase):
    def test_fragmented_source_pair_matches_ordered_owner_with_external_competitor(self):
        a, b, c = [placement(k, 0, 2000) for k in 'abc']
        c = replace(c, orientation='-')
        def piece(p, name, start, chromosome='chr1'):
            return replace(p, placement_id=name, interval=Interval(start, start+200),
                           chromosome=chromosome, localization_kind='pairwise', anchor_intervals=(Interval(start,start+200),), reference_intervals=(), reference_blocks=())
        placed = sorted([piece(a,'p01',0), piece(b,'p02',300), piece(a,'p03',300),
                         piece(b,'p04',0), piece(a,'p05',600), piece(b,'p06',600),
                         piece(c,'p07',1800), piece(c,'p08',1500,'chr2')], key=lambda p: p.placement_id)
        links = [link(a,b,(0,1000),(0,1000),number=1), link(b,a,(0,1000),(0,1000),number=2),
                 # The alternative target at 1500 is outside all b placements, but competes at a:600.
                 link(a,b,(600,800),(1500,1700),number=3),
                 link(a,c,(0,200),(0,200),number=4),link(a,c,(300,500),(300,500),number=5)]
        neighbors, policy = _pair_neighbors(links), paths.PathPolicy()
        def clean(p, iv):
            return () if p.placement_id == 'p02' else (iv,)
        old, old_ids = defaultdict(list), defaultdict(set)
        for i, left in enumerate(placed):
            for right in placed[i+1:]:
                if left.chromosome != right.chromosome:
                    continue
                for block, eid in paths.qualify_pair_blocks(left,right,neighbors.get(left.source,{}).get(right.source,()),policy,require_supported=False):
                    for p, local in ((left,block.left),(right,block.right)):
                        old[p.placement_id].extend(clean(p,p.source_interval(local)))
                        old_ids[p.placement_id].add(eid)
        with _PlacementProgress(_quiet) as phases, patch.object(paths, '_competing_axes', wraps=paths._competing_axes) as axes:
            got, ids = collect_extensions(placed, neighbors, policy, clean, FreezeWorkers(1), phases, _quiet)
        self.assertEqual(list(got), list(old))
        self.assertEqual({k:merged_intervals(v) for k,v in got.items()}, {k:merged_intervals(v) for k,v in old.items()})
        self.assertEqual(ids, old_ids)
        self.assertEqual(set(got), {'p01','p02','p03','p04','p07'})
        self.assertFalse(got['p02']); self.assertEqual(len(ids['p02']), 2)
        self.assertIn('p07', old)  # Reverse orientation; p08 on another chromosome is not extended.
        keys=[c.args[1:3] for c in axes.call_args_list]
        self.assertEqual(len(keys), len(set(keys)))  # One index per ordered source pair, not per placement.
