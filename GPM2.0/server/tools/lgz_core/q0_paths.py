"""Bounded, reversible q0 path search over evidence-admitted source intervals.

This is the path kernel, not a substitute for placement qualification. Callers
must supply uniquely localized placements and their actually supported anchor
intervals. The production evidence adapter owns that admission decision. The
kernel never treats reference containment as sequence redundancy, never creates
consensus bases, and never treats an N count as a measured physical distance.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import asdict, dataclass
from functools import cached_property
from operator import attrgetter
from .q0_interval_index import IntervalIndex
from .q0_reference_locus import ReferenceDomains
from itertools import product
from time import monotonic
from typing import Callable, Iterable, Mapping

from .common import reverse_complement, stable_id
from .q0_alignments import PafAlignment
from .q0_coverage import CoverageModel, Equivalence, preliminary_ambiguity
from .q0_sources import Interval, OriginalAdjacency, Q0EvidenceError, SourceKey, merged_intervals


REFERENCE_ROOT_KINDS = frozenset(("reference", "continuous_reference"))
LOCALIZED_ANCHOR_KINDS = REFERENCE_ROOT_KINDS | {"pairwise"}


@dataclass(frozen=True)
class PathPolicy:
    version: int = 3
    minimum_pair_identity: float = 0.95
    minimum_anchor_bp: int = 100
    unknown_join_n: int = 100
    beam_width: int = 8
    maximum_evaluations: int = 20000
    maximum_rounds: int = 32
    maximum_replaced_nodes: int = 3
    maximum_edge_variants: int = 4
    maximum_seed_positions: int = 8
    maximum_coverage_boundaries: int | None = None  # optional diagnostic budget, never a production cutoff
    reference_locus_padding_bp: int | None = 100_000
    reference_backbone: bool = True

    def __post_init__(self):
        if self.reference_locus_padding_bp is not None and (type(self.reference_locus_padding_bp) is not int or self.reference_locus_padding_bp < 0):
            raise Q0EvidenceError("invalid reference-locus padding")
        if type(self.reference_backbone) is not bool:
            raise Q0EvidenceError("invalid reference backbone flag")
        if not 0 < self.minimum_pair_identity <= 1:
            raise Q0EvidenceError("q0 pair identity must be in (0, 1]")
        for name in ("version", "minimum_anchor_bp", "unknown_join_n", "beam_width",
                     "maximum_evaluations", "maximum_rounds", "maximum_replaced_nodes", "maximum_edge_variants", "maximum_seed_positions", "maximum_coverage_boundaries"):
            if name == "maximum_coverage_boundaries" and getattr(self, name) is None:
                continue
            if type(getattr(self, name)) is not int or getattr(self, name) < 1:
                raise Q0EvidenceError(f"q0 path policy requires positive integer {name}")


@dataclass(frozen=True)
class ReferenceAnchor:
    source: Interval
    reference: Interval
    evidence_id: str

    def __post_init__(self):
        if self.source.length != self.reference.length or not self.evidence_id:
            raise Q0EvidenceError("reference anchor must be an actual equal-length paired block")


@dataclass(frozen=True)
class Placement:
    placement_id: str
    segment_id: str
    source: SourceKey
    interval: Interval
    orientation: str
    chromosome: str
    reference_intervals: tuple[Interval, ...]
    anchor_intervals: tuple[Interval, ...]
    evidence_ids: tuple[str, ...]
    reference_blocks: tuple[ReferenceAnchor, ...] = ()
    seed_eligible: bool = True
    localization_kind: str = "reference"

    def __post_init__(self):
        if not self.placement_id or not self.segment_id or not self.chromosome or self.orientation not in {"+", "-"}:
            raise Q0EvidenceError("invalid q0 placement identity/orientation")
        if not self.evidence_ids or (self.seed_eligible and not self.anchor_intervals):
            raise Q0EvidenceError("q0 placement needs localization evidence and supported source anchors")
        if not self.seed_eligible and self.localization_kind != "input_adjacency":
            raise Q0EvidenceError("only original-adjacency placements may lack independent anchors")
        if merged_intervals(self.reference_intervals) != merged_intervals(a.reference for a in self.reference_blocks):
            raise Q0EvidenceError("reference footprint must come from actual paired blocks")
        if any(not self.interval.contains(a.source) for a in self.reference_blocks):
            raise Q0EvidenceError("reference block escapes q0 placement")
        if any(not self.interval.contains(interval) for interval in self.anchor_intervals):
            raise Q0EvidenceError("q0 anchor escapes source placement")

    @cached_property
    def _local_anchor_index(self):
        return IntervalIndex(merged_intervals(self.local(iv) for iv in self.anchor_intervals), _identity_interval)

    @cached_property
    def _reference_loci(self):
        return _ReferenceLoci(self)

    def local(self, interval: Interval) -> Interval:
        if not self.interval.contains(interval):
            raise Q0EvidenceError("q0 source interval escapes placement")
        if self.orientation == "+":
            return Interval(interval.start - self.interval.start, interval.end - self.interval.start)
        return Interval(self.interval.end - interval.end, self.interval.end - interval.start)

    def source_interval(self, local: Interval) -> Interval:
        if local.end > self.interval.length:
            raise Q0EvidenceError("q0 local interval escapes placement")
        if self.orientation == "+":
            return Interval(self.interval.start + local.start, self.interval.start + local.end)
        return Interval(self.interval.end - local.end, self.interval.end - local.start)


@dataclass(frozen=True)
class PairLink:
    """A real PAF, including offsets when its FASTAs contain source fragments."""
    hit: PafAlignment
    query_source: SourceKey
    target_source: SourceKey
    query_offset: int = 0
    target_offset: int = 0

    def __post_init__(self):
        if min(self.query_offset, self.target_offset) < 0:
            raise Q0EvidenceError("negative q0 PAF fragment offset")

    def source_blocks(self):
        for block in self.hit.aligned_blocks():
            if block.operation == "X":
                continue
            yield (Interval(block.query.start + self.query_offset, block.query.end + self.query_offset),
                   Interval(block.target.start + self.target_offset, block.target.end + self.target_offset))


@dataclass(frozen=True, order=True)
class Block:
    """Corresponding intervals in the two oriented placement coordinate systems."""
    left: Interval
    right: Interval

    def clip_left(self, interval: Interval) -> Block | None:
        overlap = self.left.intersection(interval)
        if overlap is None:
            return None
        return Block(overlap, Interval(self.right.start + overlap.start - self.left.start,
                                      self.right.start + overlap.end - self.left.start))


def pair_blocks(link: PairLink, left: Placement, right: Placement) -> tuple[Block, ...]:
    if (link.hit.strand == "+") != (left.orientation == right.orientation):
        return ()
    swaps = []
    if (link.query_source, link.target_source) == (left.source, right.source):
        swaps.append(False)
    if (link.target_source, link.query_source) == (left.source, right.source):
        swaps.append(True)
    result = set()
    for query, target in link.source_blocks():
        for swap in swaps:
            a, b = (target, query) if swap else (query, target)
            overlap = a.intersection(left.interval)
            if overlap is None:
                continue
            mapped = (Interval(b.start + overlap.start - a.start, b.start + overlap.end - a.start)
                      if link.hit.strand == "+" else
                      Interval(b.end - (overlap.end - a.start), b.end - (overlap.start - a.start)))
            clipped = mapped.intersection(right.interval)
            if clipped is None:
                continue
            back = (Interval(overlap.start + clipped.start - mapped.start, overlap.start + clipped.end - mapped.start)
                    if link.hit.strand == "+" else
                    Interval(overlap.end - (clipped.end - mapped.start), overlap.end - (clipped.start - mapped.start)))
            result.add(Block(left.local(back), right.local(clipped)))
    return tuple(sorted(result))


class _ReferenceLoci:
    """Oriented local spans and exact reference offsets; preserve all overlaps."""

    def __init__(self, placement: Placement):
        rows = []
        for anchor in placement.reference_blocks:
            local = placement.local(anchor.source)
            rows.append((local.start, local.end, anchor.reference.start - local.start))
        self.rows = sorted(rows)
        self.starts, self.prefix_ends = [], []
        farthest = 0
        for start, end, _ in self.rows:
            farthest = max(farthest, end)
            self.starts.append(start)
            self.prefix_ends.append(farthest)

    def intersecting(self, start, end):
        first = bisect_right(self.prefix_ends, start)
        stop = bisect_left(self.starts, end, lo=first)
        for i in range(first, stop):
            lo, hi, offset = self.rows[i]
            if hi > start:
                yield max(lo, start), min(hi, end), offset


def reference_consistent(block: Block, left: Placement, right: Placement) -> bool:
    """Compare corresponding paired bases, never reference bounding hulls."""
    if not left.reference_blocks or not right.reference_blocks:
        return True
    shift = block.right.start - block.left.start
    right_loci = right._reference_loci
    for lo, hi, offset in left._reference_loci.intersecting(block.left.start, block.left.end):
        for _, _, other_offset in right_loci.intersecting(lo + shift, hi + shift):
            # The pair block maps x to x + shift, so the projections agree
            # across this whole intersection iff both offsets agree here.
            if offset != other_offset + shift:
                return False
    return True


def _source_pairs(link: PairLink, left: SourceKey, right: SourceKey):
    for q, t in link.source_blocks():
        if (link.query_source, link.target_source) == (left, right):
            yield q, t
        if (link.target_source, link.query_source) == (left, right):
            yield t, q


def _paired_map(reverse: bool, left: Interval, right: Interval):
    return reverse, (right.end + left.start if reverse else right.start - left.start)


class _CompetingAxis:
    """Prefix maxima for two different maps, querying overlap with any other map."""

    def __init__(self, spans):
        self.starts = []
        self.by_prefix = []
        best = alternate = None
        for start, last_start, mapping in sorted(spans):
            if best is None:
                best = last_start, mapping
            elif mapping == best[1]:
                best = max(best[0], last_start), mapping
            elif last_start > best[0]:
                alternate, best = best, (last_start, mapping)
            elif alternate is None or last_start > alternate[0]:
                alternate = last_start, mapping
            self.starts.append(start)
            self.by_prefix.append((best, alternate))

    def intersects_other_map(self, interval, minimum, mapping):
        i = bisect_right(self.starts, interval.end - minimum) - 1
        if i < 0:
            return False
        best, alternate = self.by_prefix[i]
        other = alternate if best[1] == mapping else best
        return other is not None and other[0] >= interval.start


def _competing_axes(links, left, right, minimum):
    left_spans, right_spans = [], []
    for link in links:
        reverse = link.hit.strand == "-"
        for a, b in _source_pairs(link, left, right):
            if a.length < minimum:
                continue
            # Overlap >= minimum iff a minimum-length run can start within
            # both closed [start, end-minimum] ranges. Do NOT merge CIGAR runs:
            # a different map competes only via an individual paired block.
            mapping = _paired_map(reverse, a, b)
            left_spans.append((a.start, a.end - minimum, mapping))
            right_spans.append((b.start, b.end - minimum, mapping))
    return _CompetingAxis(left_spans), _CompetingAxis(right_spans)


def _identity_interval(interval):
    return interval


def _anchor_supported(block, left, right):
    """Visit intersecting anchors only; preserve the exact supported union."""
    supported = []
    for _, a in left._local_anchor_index.overlapping(block.left):
        clipped = block.clip_left(a)
        if clipped is None:
            continue
        for _, b in right._local_anchor_index.overlapping(clipped.right):
            overlap = clipped.right.intersection(b)
            start = clipped.left.start + overlap.start - clipped.right.start
            supported.append(Interval(start, start + overlap.length))
    return supported


def _incident_placement_pairs(lefts, rights, links):
    """Exact sparse proposals; every original competitor still qualifies."""
    if not lefts or not rights:
        return ()
    li = IntervalIndex(lefts, attrgetter("interval"))
    ri = IntervalIndex(rights, attrgetter("interval"))
    a, b = lefts[0].source, rights[0].source
    found = set()
    for link in links:
        if (link.query_source, link.target_source) == (a, b):
            swap = False
        elif (link.query_source, link.target_source) == (b, a):
            swap = True
        else:
            raise Q0EvidenceError("foreign source-pair link")
        for query, target in link.source_blocks():
            q, t = (target, query) if swap else (query, target)
            for i, left in li.overlapping(q):
                ov = left.interval.intersection(q)
                start = (t.start + ov.start-q.start if link.hit.strand == "+"
                         else t.end-(ov.end-q.start))
                projected = Interval(start, start+ov.length)
                for j, right in ri.overlapping(projected):
                    if (link.hit.strand == "+") == (left.orientation == right.orientation):
                        found.add((i, j))
    return tuple((lefts[i], rights[j]) for i, j in sorted(found))


class SourcePairEvidence:
    """One source pair and policy; keep every eligible competitor on both axes."""

    def __init__(self, links, policy):
        self.minimum = policy.minimum_anchor_bp
        self.links = tuple(link for link in links if link.hit.matches / link.hit.block_length >= policy.minimum_pair_identity)
        self._axes = {}

    def axes(self, left, right):
        key = left, right
        if key not in self._axes:
            self._axes[key] = _competing_axes(self.links, left, right, self.minimum)
        return self._axes[key]


def qualify_pair_blocks(left: Placement, right: Placement, links: Iterable[PairLink], policy: PathPolicy,
                        *, require_supported: bool = True) -> tuple[tuple[Block, str], ...]:
    """Retain coordinate-unique blocks; all observed loci compete, even outside
    the proposed fragments, with opposite orientation, or inconsistent with ref.
    require_supported=False only proposes anchors to the admission layer; it is
    not an authorization to edit or to bypass that layer's sequence checks.
    """
    return _qualify_pair_blocks(left, right, SourcePairEvidence(links, policy), require_supported)


def _qualify_pair_blocks(left, right, evidence, require_supported):
    result = []
    axes = None
    minimum = evidence.minimum
    reverse = left.orientation != right.orientation
    for link in evidence.links:
        blocks = pair_blocks(link, left, right)
        if not blocks or any(not reference_consistent(block, left, right) for block in blocks):
            continue
        supported = []
        for block in blocks:
            if not require_supported:
                supported.append(block.left)
                continue
            supported.extend(_anchor_supported(block, left, right))
        if _size(supported) < minimum:
            continue
        for block in blocks:
            if block.left.length >= minimum:
                if axes is None:
                    axes = evidence.axes(left.source, right.source)
                left_global = left.source_interval(block.left)
                right_global = right.source_interval(block.right)
                mapping = _paired_map(reverse, left_global, right_global)
                if (axes[0].intersects_other_map(left_global, minimum, mapping)
                        or axes[1].intersects_other_map(right_global, minimum, mapping)):
                    continue
            result.append((block, link.hit.evidence_id))
    return tuple(sorted(set(result), key=lambda item: (item[0], item[1])))


@dataclass(frozen=True)
class Join:
    join_id: str
    left_id: str
    right_id: str
    kind: str
    left_end: int
    right_start: int
    n_bp: int
    evidence_ids: tuple[str, ...]
    original_adjacency_id: str | None = None
    gap_source: SourceKey | None = None
    gap_interval: Interval | None = None


@dataclass(frozen=True)
class Slice:
    placement_id: str
    source: SourceKey
    interval: Interval
    orientation: str


@dataclass(frozen=True)
class _ScoredPath:
    """Internal candidate: ranking and decision history never read the missing intervals."""
    chromosome: str
    nodes: tuple[str, ...]
    joins: tuple[Join, ...]
    slices: tuple[Slice, ...]
    score: tuple[int, ...]

    @property
    def path_id(self):
        return stable_id("q0-path", [self.chromosome, list(self.nodes), [join.join_id for join in self.joins]])


@dataclass(frozen=True)
class Path(_ScoredPath):
    # Public paths always carry the complete inventory, including sources with no missing bases.
    missing: tuple[tuple[SourceKey, tuple[Interval, ...]], ...]


@dataclass(frozen=True)
class RequestPathResult:
    """The scored winner only. Deliberately has no publishable record or missing inventory."""
    path: _ScoredPath | None


@dataclass
class SearchResult:
    path: Path | None
    alternatives: tuple[Path, ...]
    decisions: list[dict]
    diagnostics: dict

    def record(self) -> dict:
        return {"schema": "lgz_q0_path_search_v1", "path": asdict(self.path) if self.path else None,
                "alternatives": [asdict(path) for path in self.alternatives],
                "decisions": self.decisions, "diagnostics": self.diagnostics}


def _size(intervals: Iterable[Interval]) -> int:
    return sum(interval.length for interval in merged_intervals(intervals))


def _overlap_size(left: Iterable[Interval], right: Iterable[Interval]) -> int:
    return _size(overlap for a in left for b in right if (overlap := a.intersection(b)) is not None)


def _end_spanning_evidence(blocks, left_end):
    # pair_blocks clips both axes to placement-local bounds. Reaching the
    # maximum left end and minimum right start needs a witness for each end
    # from the same chain, not necessarily from the same paired block.
    reaches_left = {eid for block, eid in blocks if block.left.end == left_end}
    if not reaches_left:
        return reaches_left
    return {eid for block, eid in blocks if block.right.start == 0 and eid in reaches_left}


class PathGraph:
    """Immutable evidence facts; no ds-order ranking or whole-source exclusion."""
    def __init__(self, placements: Iterable[Placement], links: Iterable[PairLink],
                 original_adjacencies: Iterable[OriginalAdjacency] = (), policy: PathPolicy = PathPolicy(),
                 *, progress: Callable[[str], None] | None = None, first_request: bool = False):
        if progress:
            started = monotonic()
        placements = tuple(placements)
        self.placements = {p.placement_id: p for p in placements}
        if len(self.placements) != len(placements):
            raise Q0EvidenceError("duplicate q0 placement ID")
        chromosomes = {p.chromosome for p in placements}
        if len(chromosomes) > 1:
            raise Q0EvidenceError("one q0 path graph must belong to one chromosome")
        self.chromosome = next(iter(chromosomes), "")
        self.policy = policy
        self.first_request = first_request
        self.links = defaultdict(list)
        for link in links:
            if link.hit.matches / link.hit.block_length >= policy.minimum_pair_identity:
                self.links[tuple(sorted((link.query_source, link.target_source)))].append(link)
        self.original = tuple(original_adjacencies)
        self.required = defaultdict(list)
        for p in placements:
            self.required[p.source].append(p.interval)
        self.required = {key: merged_intervals(value) for key, value in self.required.items()}
        self._blocks = {}
        self._joins = {}
        self.edge_pruning = []
        self.ambiguous_equivalence_ids = set()
        relations = []
        by_source = defaultdict(list)
        for p in placements:
            by_source[p.source].append(p)
        if progress:
            progress(f"graph inputs indexed: source_pairs={len(self.links)} setup_s={monotonic()-started:.2f}")
            relations_started = monotonic()
        pair_progress_at = monotonic()
        for pair_number, ((a, b), links_for_pair) in enumerate(list(self.links.items()), 1):
            if progress and monotonic() - pair_progress_at >= 30:
                progress(f"graph paired relations: source_pairs={pair_number}/{len(self.links)} evidence_spans={len(relations)}")
                pair_progress_at = monotonic()
            if a == b:
                continue  # Distinct loci in one source are not redundant copies.
            for left, right in _incident_placement_pairs(by_source[a], by_source[b], links_for_pair):
                for block, evidence_id in self.homologous_blocks(left, right):
                    relations.append(Equivalence(left.source, left.source_interval(block.left),
                                                 right.source, right.source_interval(block.right),
                                                 left.orientation != right.orientation, evidence_id))
        if progress:
            progress(f"graph paired relations ready: evidence_spans={len(relations)} "
                     f"relations_s={monotonic()-relations_started:.2f}")
        limit = policy.maximum_coverage_boundaries
        # Atom granularity affects reference-domain feasibility. Use one exact
        # compact partition for draft AND formal selection under this policy.
        compact_coverage = first_request or policy.reference_locus_padding_bp is not None
        self.ambiguous_equivalence_ids = preliminary_ambiguity(
            self.required, relations, maximum_boundaries=limit, progress=progress, compact_first=compact_coverage)
        if self.ambiguous_equivalence_ids:
            self._blocks.clear()
            relations = [r for r in relations if r.evidence_id not in self.ambiguous_equivalence_ids]
        # Only the full chromosome model is used to score paths. In particular,
        # the affine proof must NOT erase equivalence among nonambiguous slices.
        domains = (ReferenceDomains(placements, policy.reference_locus_padding_bp)
                   if policy.reference_locus_padding_bp is not None else None)
        self.coverage = CoverageModel(self.required, relations, maximum_boundaries=limit,
                                      progress=progress, compact_first=compact_coverage, reference_domains=domains)
        self.reference_locus_audit = {"padding_bp": policy.reference_locus_padding_bp,
                                      "domains": dict(domains.stats) if domains else {},
                                      "unions": dict(self.coverage.locus_audit)}
        if self.coverage.ambiguous_evidence_ids:
            raise Q0EvidenceError("preliminary ambiguity disagrees with the full chromosome coverage model")

    def homologous_blocks(self, left: Placement, right: Placement) -> tuple[tuple[Block, str], ...]:
        key = (left.placement_id, right.placement_id)
        if key not in self._blocks:
            links = [link for link in self.links[tuple(sorted((left.source, right.source)))]
                     if link.hit.evidence_id not in self.ambiguous_equivalence_ids]
            self._blocks[key] = qualify_pair_blocks(left, right, links, self.policy)
        return self._blocks[key]

    def joins(self, left_id: str, right_id: str) -> tuple[Join, ...]:
        key = (left_id, right_id)
        if key in self._joins:
            return self._joins[key]
        left, right = self.placements[left_id], self.placements[right_id]
        result = []
        if left_id == right_id or (left.source == right.source and left.interval.intersection(right.interval)):
            self._joins[key] = ()
            return ()
        # Only supported paired-base coordinates can authorize an overlap cut.
        blocks = self.homologous_blocks(left, right)
        if blocks and (reaches_both := _end_spanning_evidence(blocks, left.interval.length)):
            for block, evidence_id in blocks:
                if evidence_id not in reaches_both:
                    continue
                supported = _anchor_supported(block, left, right)
                # The cut needs one continuous anchor; a sum across disjoint runs cannot qualify it.
                anchor = max(merged_intervals(supported), key=lambda i: (i.length, -i.start), default=None)
                if anchor is None or anchor.length < self.policy.minimum_anchor_bp:
                    continue
                cut = anchor.start + anchor.length // 2
                right_cut = block.right.start + cut - block.left.start
                if not 0 < cut <= left.interval.length or not 0 <= right_cut < right.interval.length:
                    continue
                result.append(self._join(left, right, "sequence_overlap", cut, right_cut, 0, (evidence_id,)))
        for edge in self.original:
            forward = (left.segment_id, right.segment_id) == (edge.left_segment_id, edge.right_segment_id)
            reverse = (left.segment_id, right.segment_id) == (edge.right_segment_id, edge.left_segment_id)
            if (left.source != edge.source or right.source != edge.source
                    or left.orientation != right.orientation
                    or not ((forward and left.orientation == "+") or (reverse and left.orientation == "-"))):
                continue
            # Check the actual source boundaries, not just the segment names.
            lo, hi = (left, right) if forward else (right, left)
            if lo.interval.end != edge.gap_interval.start or hi.interval.start != edge.gap_interval.end:
                continue
            if left.reference_intervals and right.reference_intervals and not self.reference_order(left, right):
                continue
            result.append(self._join(left, right, "input_assembly_gap", left.interval.length, 0,
                                     edge.gap_interval.length, (edge.adjacency_id,), edge))
        if self.reference_order(left, right):
            result.append(self._join(left, right, "reference_unknown", left.interval.length, 0,
                                     self.policy.unknown_join_n, tuple(sorted(set(left.evidence_ids + right.evidence_ids)))))
        # Collapse identical cuts supported by duplicated/reciprocal PAFs.
        unique = {}
        for join in result:
            geometry = (join.kind, join.left_end, join.right_start, join.n_bp, join.original_adjacency_id)
            if geometry not in unique:
                unique[geometry] = join
            else:
                previous = unique[geometry]
                unique[geometry] = self._join(left, right, join.kind, join.left_end, join.right_start, join.n_bp,
                                             tuple(sorted(set(previous.evidence_ids + join.evidence_ids))),
                                             next((e for e in self.original if e.adjacency_id == join.original_adjacency_id), None))
        ordered = sorted(unique.values(), key=lambda j: (j.kind == "reference_unknown", j.n_bp > 0,
                                                         j.left_end, j.right_start, j.join_id))
        if not self.first_request and len(ordered) > self.policy.maximum_edge_variants:
            self.edge_pruning.append({"left_id": left_id, "right_id": right_id,
                                      "reason": "maximum_edge_variants", "omitted": len(ordered) - self.policy.maximum_edge_variants})
        self._joins[key] = tuple(ordered[:self.policy.maximum_edge_variants])
        return self._joins[key]

    @staticmethod
    def reference_order(left: Placement, right: Placement) -> bool:
        return bool(left.reference_intervals and right.reference_intervals
                    and max(i.end for i in left.reference_intervals) <= min(i.start for i in right.reference_intervals))

    def _join(self, left, right, kind, left_end, right_start, n_bp, evidence_ids, original=None):
        identity = [left.placement_id, right.placement_id, kind, left_end, right_start, n_bp,
                    sorted(evidence_ids), original.adjacency_id if original else None]
        return Join(stable_id("q0-join", identity), left.placement_id, right.placement_id, kind,
                    left_end, right_start, n_bp, tuple(sorted(evidence_ids)),
                    original.adjacency_id if original else None, original.source if original else None,
                    original.gap_interval if original else None)

    def _score_candidate(self, nodes: tuple[str, ...], joins: tuple[Join, ...]) -> _ScoredPath | None:
        if (not nodes or len(joins) != len(nodes) - 1 or len(set(nodes)) != len(nodes)
                or not any(self.placements[node].seed_eligible for node in nodes)):
            return None
        for left_id, right_id, join in zip(nodes, nodes[1:], joins):
            if join not in self.joins(left_id, right_id):
                raise Q0EvidenceError("unregistered q0 evidence join")
        slices, used = [], defaultdict(list)
        for index, node in enumerate(nodes):
            placement = self.placements[node]
            start = joins[index - 1].right_start if index else 0
            end = joins[index].left_end if index < len(joins) else placement.interval.length
            if start >= end:
                return None
            if index < len(joins) and (joins[index].left_id, joins[index].right_id) != (node, nodes[index + 1]):
                raise Q0EvidenceError("q0 join does not belong to path nodes")
            interval = placement.source_interval(Interval(start, end))
            if any(interval.intersection(other) for other in used[placement.source]):
                return None
            used[placement.source].append(interval)
            slices.append(Slice(node, placement.source, interval, placement.orientation))
        represented = self.coverage.unique_selected_bp((s.source, s.interval) for s in slices)
        if represented is None:
            return None
        switches = sum(a.source != b.source for a, b in zip(slices, slices[1:]))
        score = (represented, -sum(j.kind == "reference_unknown" for j in joins),
                 -sum(j.n_bp > 0 for j in joins), -switches, -len(slices), max(s.interval.length for s in slices))
        return _ScoredPath(self.chromosome, nodes, joins, tuple(slices), score)

    def _with_missing(self, candidate: _ScoredPath) -> Path:
        represented, duplicate, missing = self.coverage.assess((s.source, s.interval) for s in candidate.slices)
        if duplicate or represented != candidate.score[0]:
            raise Q0EvidenceError("retained q0 path score differs from full coverage assessment")
        return Path(candidate.chromosome, candidate.nodes, candidate.joins, candidate.slices, candidate.score, missing)

    def materialize(self, nodes: tuple[str, ...], joins: tuple[Join, ...]) -> Path | None:
        """Direct callers request a complete Path rather than a search candidate."""
        candidate = self._score_candidate(nodes, joins)
        return self._with_missing(candidate) if candidate is not None else None

    def source_rank(self, node: str):
        p = self.placements[node]
        return (p.source.dataset, p.source.contig, p.interval.start, p.interval.end, p.orientation, p.chromosome)

    def rank(self, path: _ScoredPath):
        # Provenance IDs include PAF record identity and can change with row
        # ordering. They must not choose the source or clipping geometry.
        return (tuple(-value for value in path.score), tuple(self.source_rank(node) for node in path.nodes),
                tuple((j.kind, j.left_end, j.right_start, j.n_bp) for j in path.joins),
                path.nodes, tuple(j.join_id for j in path.joins))


def search_paths(graph: PathGraph, *, progress: Callable[[str], None] | None = None) -> SearchResult:
    if graph.first_request:
        raise Q0EvidenceError("request-only q0 graph cannot produce a full search record")
    return _search_paths(graph, progress=progress)


def search_request_path(graph: PathGraph, *, progress: Callable[[str], None] | None = None) -> RequestPathResult:
    if not graph.first_request:
        raise Q0EvidenceError("first-request search needs a request-only q0 graph")
    return _search_paths(graph, progress=progress)


def _search_reference_backbone(graph, *, progress):
    from .q0_backbone import reference_spine
    candidate, audit = reference_spine(graph)
    if candidate is None:
        return None  # The original exact-gated search remains the fallback.
    represented, duplicates, _ = graph.coverage.assess((s.source, s.interval) for s in candidate.slices)
    if duplicates or represented != candidate.score[0]:
        raise Q0EvidenceError("reference backbone failed final exact coverage gate")
    if progress:
        progress(f"reference backbone: nodes={len(candidate.nodes)} score_calls={audit['score_calls']}")
    if graph.first_request:
        return RequestPathResult(candidate)
    winner = graph._with_missing(candidate)
    missing = dict(winner.missing)
    selected = set(winner.nodes)
    decisions = []
    for key, p in sorted(graph.placements.items()):
        if key not in selected:
            uncovered = [ov for iv in missing[p.source] if (ov := iv.intersection(p.interval)) is not None]
            decisions.append({"operation": "not_selected", "placement_id": key,
                              "reason": "represented_by_selected_sources" if not uncovered else "unresolved_or_search_limited",
                              "unrepresented_intervals": [asdict(iv) for iv in uncovered]})
    return SearchResult(winner, (), decisions,
                        {"policy": asdict(graph.policy), "strategy": "reference_backbone",
                         "backbone": audit, "reference_locus": graph.reference_locus_audit,
                         "evaluations": audit["score_calls"], "rounds": 0,
                         "stop_reasons": ["reference_backbone_complete"],
                         "coverage_atoms": len(graph.coverage.atoms),
                         "unique_required_bp": graph.coverage.total_bp, "global_optimality_claimed": False})


def _search_paths(graph: PathGraph, *, progress) -> SearchResult | RequestPathResult:
    """Length-first seed, then reversible local beam search with explicit limits.

    Coverage is source bookkeeping under nonambiguous paired-base equivalence,
    not a vote across datasets. Unrepresented source intervals stay visible.
    A reference hull alone never discharges another source's contribution.
    """
    if graph.policy.reference_backbone and any(
            p.localization_kind == "continuous_reference" for p in graph.placements.values()):
        result = _search_reference_backbone(graph, progress=progress)
        if result is not None:
            return result
    started = monotonic()
    policy = graph.policy
    ordered = sorted(graph.placements, key=lambda key: (-graph.placements[key].interval.length, graph.source_rank(key), key))
    evaluations, seen, decisions = 0, set(), []
    stopped = set()

    def evaluate(nodes, *, quota=None):
        nonlocal evaluations
        if nodes in seen or len(set(nodes)) != len(nodes):
            return []
        if evaluations >= policy.maximum_evaluations or (quota is not None and evaluations >= quota):
            if evaluations >= policy.maximum_evaluations:
                stopped.add("maximum_evaluations")
            return []
        seen.add(nodes)
        evaluations += 1  # Failed/disconnected proposals consume the budget too.
        choices = [graph.joins(a, b) for a, b in zip(nodes, nodes[1:])]
        if any(not variants for variants in choices):
            return []
        paths = []
        for variant, joins in enumerate(product(*choices)):
            if variant:
                if evaluations >= policy.maximum_evaluations:
                    stopped.add("maximum_evaluations")
                    break
                evaluations += 1
            path = graph._score_candidate(nodes, joins)
            if path is not None:
                paths.append(path)
        return paths

    seeds = [node for node in ordered if graph.placements[node].seed_eligible]
    if not seeds:
        if progress:
            progress("no admitted seed; evaluations=0 detailed_paths=0")
        if graph.first_request:
            return RequestPathResult(None)
        return SearchResult(None, (), [], {"policy": asdict(policy), "evaluations": 0,
                                          "stop_reasons": ["no_admitted_placements"], "global_optimality_claimed": False})
    seed = evaluate((seeds[0],))[0]
    observed = {seed.path_id: seed}
    seed_position_pruning = []

    def seed_positions(node):
        candidate = graph.placements[node]
        positions = set()
        referenced = [(min(i.start for i in graph.placements[key].reference_intervals), index)
                      for index, key in enumerate(seed.nodes) if graph.placements[key].reference_intervals]
        if candidate.reference_intervals and referenced:
            referenced.sort()
            pivot = bisect_left([start for start, _ in referenced], min(i.start for i in candidate.reference_intervals))
            insertion = referenced[pivot][1] if pivot < len(referenced) else len(seed.nodes)
            positions.update(i for i in (insertion - 1, insertion, insertion + 1) if 0 <= i <= len(seed.nodes))
        # Pairwise-only and original-N neighbors use actual incident evidence,
        # not invented ref coordinates. These are proposals; joins still prove
        # the cuts and connectivity before a path can be accepted.
        for index, key in enumerate(seed.nodes):
            neighbor = graph.placements[key]
            if (graph.links.get(tuple(sorted((candidate.source, neighbor.source))))
                    or candidate.source == neighbor.source):
                positions.update((index, index + 1))
        ordered_positions = sorted(positions)
        if not graph.first_request and len(ordered_positions) > policy.maximum_seed_positions:
            seed_position_pruning.append({"placement_id": node, "omitted": len(ordered_positions) - policy.maximum_seed_positions})
        return ordered_positions[:policy.maximum_seed_positions]

    for node in (node for node in ordered if node != seeds[0]):
        choices = [path for index in seed_positions(node)
                   for path in evaluate(seed.nodes[:index] + (node,) + seed.nodes[index:])]
        if choices:
            best = min([seed, *choices], key=graph.rank)
            observed.update((p.path_id, p) for p in choices)
            if best.score > seed.score:
                if not graph.first_request:
                    decisions.append(_decision("length_first_add", seed, best, node))
                seed = best
        if "maximum_evaluations" in stopped:
            break
    initial = seed
    # Alternative single-source starts can displace the initial long source.
    for node in ordered:
        observed.update((p.path_id, p) for p in evaluate((node,)))
        if "maximum_evaluations" in stopped:
            break
    beam = sorted(observed.values(), key=graph.rank)[:policy.beam_width]
    beam_pruning = []
    if not graph.first_request and len(observed) > len(beam):
        beam_pruning.append({"phase": "seeds", "omitted": len(observed) - len(beam)})
    del observed  # discarded seed candidates do not take part in local search
    best = beam[0]
    if not graph.first_request and best.path_id != initial.path_id:
        decisions.append(_decision("alternative_seed", initial, best, None))
    rounds = 0
    for rounds in range(1, policy.maximum_rounds + 1):
        if "maximum_evaluations" in stopped:
            break
        next_paths = {p.path_id: p for p in beam}
        for current in beam:
            # Pure removal is necessary after a bridge makes an earlier source
            # redundant; requiring a new node here would freeze the old choice.
            for start in range(len(current.nodes)):
                for removed in range(1, min(policy.maximum_replaced_nodes, len(current.nodes) - start) + 1):
                    nodes = current.nodes[:start] + current.nodes[start + removed:]
                    if nodes:
                        next_paths.update((p.path_id, p) for p in evaluate(nodes))
                    if "maximum_evaluations" in stopped:
                        break
                if "maximum_evaluations" in stopped:
                    break
            for node in ordered:
                if node in current.nodes:
                    continue
                for start in range(len(current.nodes) + 1):
                    for removed in range(min(policy.maximum_replaced_nodes, len(current.nodes) - start) + 1):
                        nodes = current.nodes[:start] + (node,) + current.nodes[start + removed:]
                        for candidate in evaluate(nodes):
                            next_paths[candidate.path_id] = candidate
                        if "maximum_evaluations" in stopped:
                            break
                    if "maximum_evaluations" in stopped:
                        break
                if "maximum_evaluations" in stopped:
                    break
            if "maximum_evaluations" in stopped:
                break
        next_beam = sorted(next_paths.values(), key=graph.rank)[:policy.beam_width]
        if not graph.first_request and len(next_paths) > len(next_beam):
            beam_pruning.append({"phase": "local_search", "round": rounds, "omitted": len(next_paths) - len(next_beam)})
        if next_beam[0].score > best.score:
            updated = next_beam[0]
            if not graph.first_request:
                decisions.append(_decision("local_replacement", best, updated, None))
            best = updated
        if [p.path_id for p in next_beam] == [p.path_id for p in beam]:
            stopped.add("beam_fixed_point")
            beam = next_beam
            break
        beam = next_beam
    else:
        stopped.add("maximum_rounds")
    # Only paths that escape the search need detail. Preserve the original winner
    # even when a score tie puts a different path first in the final beam.
    ranked_at = monotonic()
    if progress:
        progress(f"ranking complete: evaluations={evaluations} local_rounds={rounds} search_s={ranked_at-started:.2f}")
    if graph.first_request:
        # questions() reads only this winner's slices and joins. Every scored
        # candidate already passed the exact coverage, cut and duplicate gates.
        return RequestPathResult(best)
    winner = graph._with_missing(best)
    winner_id = winner.path_id
    alternatives = tuple(graph._with_missing(p) for p in beam if p.path_id != winner_id)
    if progress:
        progress(f"coverage detail complete: paths={1+len(alternatives)} detail_s={monotonic()-ranked_at:.2f}")
    selected = set(winner.nodes)
    missing_by_source = dict(winner.missing)
    for node in ordered:
        if node not in selected:
            p = graph.placements[node]
            remaining = missing_by_source[p.source]
            uncovered = [overlap for interval in remaining if (overlap := interval.intersection(p.interval))]
            decisions.append({"operation": "not_selected", "placement_id": node,
                              "reason": "represented_by_selected_sources" if not uncovered else "unresolved_or_search_limited",
                              "unrepresented_intervals": [asdict(i) for i in uncovered]})
    return SearchResult(winner, alternatives, decisions,
                        {"policy": asdict(policy), "evaluations": evaluations, "rounds": rounds,
                         "initial_path_id": initial.path_id, "initial_score": list(initial.score),
                         "stop_reasons": sorted(stopped), "edge_pruning": graph.edge_pruning, "beam_pruning": beam_pruning,
                         "seed_position_pruning": seed_position_pruning,
                         "ambiguous_equivalence_ids": sorted(graph.ambiguous_equivalence_ids),
                         "coverage_atoms": len(graph.coverage.atoms), "unique_required_bp": graph.coverage.total_bp,
                         "global_optimality_claimed": False})


def _decision(operation: str, old: _ScoredPath, new: _ScoredPath, candidate: str | None) -> dict:
    old_gaps = {j.join_id for j in old.joins if j.n_bp}
    new_ids = set(new.nodes) - set(old.nodes)
    bridge = any(new.joins[i - 1].kind == new.joins[i].kind == "sequence_overlap"
                 for i, node in enumerate(new.nodes) if node in new_ids and 0 < i < len(new.nodes) - 1)
    removed = old_gaps - {j.join_id for j in new.joins if j.n_bp}
    return {"operation": "bridge_replacement" if bridge and removed else operation,
            "candidate_id": candidate, "before_path_id": old.path_id, "after_path_id": new.path_id,
            "before_nodes": list(old.nodes), "after_nodes": list(new.nodes),
            "before_slices": [asdict(s) for s in old.slices], "after_slices": [asdict(s) for s in new.slices],
            "before_score": list(old.score), "after_score": list(new.score),
            "evidence_ids": sorted({e for join in new.joins for e in join.evidence_ids}),
            "replaced_connections": [asdict(j) for j in old.joins if j.join_id in removed],
            "removed_reference_unknown_ids": sorted(j.join_id for j in old.joins if j.join_id in removed and j.kind == "reference_unknown"),
            "removed_input_gap_ids": sorted(j.join_id for j in old.joins if j.join_id in removed and j.kind == "input_assembly_gap"),
            "reason": "greater_source_representation_then_fewer_unsupported_connections"}


def reconstruct(path: Path, sequences: Mapping[SourceKey, str]) -> str:
    parts = []
    for index, item in enumerate(path.slices):
        sequence = sequences[item.source]
        if item.interval.end > len(sequence):
            raise Q0EvidenceError("q0 path source exceeds sequence length")
        piece = sequence[item.interval.start:item.interval.end]
        parts.append(piece if item.orientation == "+" else reverse_complement(piece))
        if index < len(path.joins):
            join = path.joins[index]
            if join.kind == "input_assembly_gap":
                gap = sequences[join.gap_source][join.gap_interval.start:join.gap_interval.end]
                if len(gap) != join.n_bp or set(gap.upper()) != {"N"}:
                    raise Q0EvidenceError("original q0 gap differs from input assembly")
            parts.append("N" * join.n_bp)
    return "".join(parts)
