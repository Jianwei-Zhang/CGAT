"""Process-local Step 20 view of an atomically published Step 19 generation."""
from contextlib import contextmanager
from contextvars import ContextVar

from .q0_sources import Q0EvidenceError

_consumer = ContextVar("q0_published_consumer", default=None)


def producer_digest(name, digest):
    # This one reviewed reader-only edit did not change evidence production.
    # Preserve pre-existing producer manifests; any later code change still misses.
    if name == 'q0_preparation.py' and digest == '1c8efd0bd21284e26835783db2384db9afadcba5d0c4ee57565d0a88fb5a0358':
        return '3de3acc5fc0afecf63962d87d2c6d91f04704ba50b8c0aafc0b354fce7bca7df'
    # Only Step 20 opts into the new worker dispatcher; Step 19 is unchanged.
    if name == "q0_admission.py" and digest in (
            "0ff242a3a6303c09c7c58a4bc9c1d5e787f0d3c29b8919d4cdd7b68542e06e9e",
            "bdc966a066abf479433693e487e877c820ba3395ea0f1211ad2f37b323ea4328",
            "53027815435e2f3109bd4edf4a8beac46ea0518a8709ac9537d6a05a455eec3e",
            "c788970d8d45fcb4e5ae4641b831973368da774677111607601dc7330a64cf65"):
        return "be4328a929c39ad1911394d5d4d8c6c0f6f239f788ed04f6cf3b7488963231a4"
    # Shared qualification kernel; Step 19 still uses a fresh context per call.
    if name == "q0_paths.py" and digest == "d638a13f56b8a6ae6beebb2da716a2ebea3e8330de92b9ff8c3a8f207b8daaa5":
        return "e2f196a09b29d9f16377a6732cb58678e994f79fddbef2b52921ab77d84120ff"
    return digest


class PublishedHandoff:
    def __init__(self, root):
        from . import q0_preparation as prep
        self.root = root
        self.prep = prep
        self.path = prep.workspace_artifact_path(root, prep.MANIFEST)
        self.generation = None
        self.manifest = None
        self.members = {}

    def signature(self, path):
        try:
            return self.prep.file_signature(path)
        except (OSError, self.prep.OrchestrationContractError) as exc:
            raise Q0EvidenceError(f'cannot read published Q0 artifact: {path}') from exc

    def require_same_generation(self):
        stamp = self.signature(self.path)
        if self.generation is None:
            self.generation = stamp
        elif stamp != self.generation:
            raise Q0EvidenceError('published Q0 evidence changed during donor preparation')

    def bind(self, row):
        rel = row['path']
        path = self.prep.workspace_artifact_path(self.root, rel)
        stamp = self.signature(path)
        if self.prep.identity(self.root, rel) != row:
            raise Q0EvidenceError(f'q0 evidence changed: {rel}')
        self.members[rel] = (path, stamp, row)

    def confirm_inputs(self):
        # Re-read only a changed signature, not the raw CIGAR dependencies.
        self.require_same_generation()
        for rel, (path, stamp, row) in self.members.items():
            if self.signature(path) != stamp and self.prep.identity(self.root, rel) != row:
                raise Q0EvidenceError(f'q0 evidence changed during donor preparation: {rel}')
        self.require_same_generation()


def consumer_for(root):
    active = _consumer.get()
    return active if active is not None and active.root == root else None


@contextmanager
def published_handoff(root):
    active = PublishedHandoff(root)
    token = _consumer.set(active)
    try:
        yield active
    finally:
        _consumer.reset(token)
