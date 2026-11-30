"""Private, per-construction scratch for validated Q0 pair alignments."""
from collections import defaultdict
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
import os
import pickle
import sqlite3
from threading import local

from .q0_catalog import evidence_ref


@dataclass
class PairGroup:
    store: object
    group: int
    count: int = 0

    def __len__(self):
        return self.count

    def __iter__(self):
        return self.store.links('WHERE grp=? ORDER BY rowid', (self.group,))


class PairStore:
    def __init__(self, path):
        self.path = path
        self.writer = sqlite3.connect(path)
        self.writer.executescript('PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; '
                                  'CREATE TABLE hits(grp INTEGER, eid TEXT, payload BLOB);')
        self.readers = local()
        self.groups = {}
        self.neighbors = defaultdict(dict)
        self.count = 0

    def append(self, link):
        a, b = sorted((link.query_source, link.target_source))
        key = a, b
        group = self.groups.get(key)
        if group is None:
            group = self.groups[key] = PairGroup(self, len(self.groups))
            if a != b:
                self.neighbors[a][b] = self.neighbors[b][a] = group
        # Only this process's validated Python values enter this private file;
        # never reopen a previous run's scratch or accept a supplied database.
        self.writer.execute('INSERT INTO hits VALUES (?,?,?)',
                            (group.group, link.hit.evidence_id, pickle.dumps(link, protocol=5)))
        group.count += 1
        self.count += 1

    def seal(self):
        self.writer.executescript('CREATE INDEX pair_idx ON hits(grp); CREATE INDEX eid_idx ON hits(eid);')
        self.writer.close()
        self.writer = None

    def reader(self):
        if getattr(self.readers, 'pid', None) != os.getpid():
            self.readers.db = sqlite3.connect(self.path.as_uri() + '?mode=ro&immutable=1', uri=True)
            self.readers.pid = os.getpid()
        return self.readers.db

    def close(self):
        if self.writer is not None:
            self.writer.close()
        if hasattr(self.readers, 'db'):
            self.readers.db.close()

    def __len__(self):
        return self.count

    def __iter__(self):
        return self.links('ORDER BY rowid')

    def links(self, clause, args=()):
        with closing(self.reader().execute('SELECT payload FROM hits ' + clause, args)) as rows:
            for (blob,) in rows:
                yield pickle.loads(blob)

    def for_graphs(self, placements):
        chromosomes = defaultdict(set)
        for p in placements:
            chromosomes[p.source].add(p.chromosome)
        groups = defaultdict(list)
        for (a, b), group in self.groups.items():
            for chrom in chromosomes[a] & chromosomes[b]:
                groups[chrom].append(group.group)
        # IDs are local integers. Only the graph currently requested decodes hits.
        return {chrom: self.links('WHERE grp IN (' + ','.join(map(str, ids)) + ') ORDER BY rowid')
                for chrom, ids in groups.items()}


class PairEvidence(Mapping):
    def __init__(self, store, other):
        self.store, self.other = store, other

    def __getitem__(self, key):
        if key in self.other:
            return self.other[key]
        row = self.store.reader().execute('SELECT payload FROM hits WHERE eid=? ORDER BY rowid DESC LIMIT 1',
                                          (key,)).fetchone()
        if row is None:
            raise KeyError(key)
        return evidence_ref(pickle.loads(row[0]).hit)

    def __iter__(self):
        yield from self.other
        for (key,) in self.store.reader().execute('SELECT DISTINCT eid FROM hits'):
            if key not in self.other:
                yield key

    def __len__(self):
        return sum(1 for _ in self)
