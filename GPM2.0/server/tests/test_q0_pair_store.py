from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from server.tests.test_q0_admission import EvidenceFixture
from server.tools.lgz_core.q0_admission import _links_for_path_graphs, _pair_neighbors
from server.tools.lgz_core.q0_pair_store import PairEvidence, PairStore


class PairStoreTests(unittest.TestCase):
    def test_both_directions_self_hits_and_competing_chromosomes(self):
        f = EvidenceFixture()
        a, b, c = (f.source(n, 'A' * 120) for n in 'abc')
        for q, t in [(a, b), (a, c), (a, a), (b, a), (a, b)]:
            f.pair(q, t, (0, 100), (10, 110), strand='-')
        placements = [SimpleNamespace(source=s, chromosome=ch) for s, ch in
                      [(a, '1'), (b, '1'), (a, '2'), (c, '2')]]
        with TemporaryDirectory() as t, closing(PairStore(Path(t) / 'hits')) as store:
            for link in f.links:
                store.append(link)
            store.seal()
            self.assertEqual(list(store), f.links)
            self.assertEqual(dict(PairEvidence(store, {})), f.evidence)
            for s, others in _pair_neighbors(f.links).items():
                self.assertEqual({k: list(v) for k, v in _pair_neighbors(store)[s].items()}, others)
            self.assertEqual({k: list(v) for k, v in _links_for_path_graphs(placements, store).items()},
                             _links_for_path_graphs(placements, f.links))
