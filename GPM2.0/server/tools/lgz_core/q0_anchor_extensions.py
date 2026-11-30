"""Step 20: evaluate independent source pairs against one frozen placement snapshot."""
from collections import defaultdict

from .q0_paths import SourcePairEvidence, _incident_placement_pairs, _qualify_pair_blocks
from .q0_sources import merged_intervals


def collect_extensions(placements, neighbors, policy, clean, scheduler, phases, log):
    by_source = defaultdict(list)
    by_id = {p.placement_id: p for p in placements}
    chromosomes = defaultdict(set)
    for p in placements:
        by_source[p.source].append(p)
        chromosomes[p.source].add(p.chromosome)
    pairs = [(a, b) for a in by_source for b in neighbors.get(a, ()) if a < b and b in by_source
             and not chromosomes[a].isdisjoint(chromosomes[b])]
    def cost(pair):
        return len(neighbors[pair[0]][pair[1]])

    # Dense pairs go first; batch small ones. Only range bounds cross the fork queue.
    pairs.sort(key=cost, reverse=True)
    target = max(1, sum(map(cost, pairs)) // (8 * scheduler.threads))
    batches, start, weight = [], 0, 0
    for i, pair in enumerate(pairs):
        size = cost(pair)
        if i > start and (weight + size > target or i - start == 64):
            batches.append((start, i))
            start, weight = i, 0
        weight += size
    if start < len(pairs):
        batches.append((start, len(pairs)))

    def evaluate(pair):
        a, b = pair
        evidence = SourcePairEvidence(neighbors[a][b], policy)
        lefts, rights = by_source[a], by_source[b]
        if len(lefts) == len(rights) == 1:
            candidates = ((lefts[0], rights[0]),)  # No proposal index or extra CIGAR pass.
        else:
            candidates = _incident_placement_pairs(lefts, rights, evidence.links)
        origins, ids, first = defaultdict(set), defaultdict(set), {}
        for left, right in candidates:
            if left.chromosome != right.chromosome:
                continue
            if left.placement_id > right.placement_id:
                left, right = right, left
            order = left.placement_id, right.placement_id
            for block, eid in _qualify_pair_blocks(left, right, evidence, require_supported=False):
                for side, (p, local) in enumerate(((left, block.left), (right, block.right))):
                    key, rank = p.placement_id, (*order, side)
                    first[key] = min(first.get(key, rank), rank)
                    # Clean before union: the complexity grid starts at each original interval.
                    origins[key].add(p.source_interval(local))
                    ids[key].add(eid)  # Even a fully masked interval retains its provenance.
        return [(key, first[key], merged_intervals(piece for iv in intervals for piece in clean(by_id[key], iv)), ids[key])
                for key, intervals in origins.items()]

    def batch(bounds):
        lo, hi = bounds
        return [row for i in range(lo, hi) for row in evaluate(pairs[i])]

    phases.start('extend localized anchors by source pair', len(pairs))
    updates = scheduler.completed_batches(batches, batch, log, 'anchor extension batches', fork_window=phases.fork_window)
    spans, ids, first = defaultdict(list), defaultdict(set), {}
    completed = 0
    for (start, stop), rows in updates:
        for key, order, intervals, evidence_ids in rows:
            spans[key].extend(intervals)
            ids[key].update(evidence_ids)
            first[key] = min(first.get(key, order), order)
        completed += stop - start
        phases.completed(completed)
    # The legacy placement walk publishes records in first-contribution order,
    # not by task completion or placement ID alone.
    return {key: spans[key] for key in sorted(first, key=first.__getitem__)}, ids
