"""Loss-aware Q0 supplement scope derived from unresolved path decisions.

Select mapper work and audit the evidence used by published paths. Never edit
a PAF, drop targets from a retained window, or treat an unsearched region as a
negative result. A bounded repair can publish only independently supported pieces.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict

from .q0_catalog import _IntervalUnion

from .q0_sources import Interval, Q0EvidenceError, merged_intervals

FRONTIER_FLANK_BP = 100_000
OPEN_JOIN_KINDS = frozenset(("reference_unknown", "input_assembly_gap"))


class UnsearchedQ0Context(Q0EvidenceError):
    """A valid partial search may require more contexts before publication."""


def decision_frontier(construction, *, flank_bp: int = FRONTIER_FLANK_BP):
    """Return source-coordinate shoulders around unresolved Q0 decisions.

    ``None`` means the provisional graph did not produce a path and therefore
    cannot justify lossy pruning. A mapping means paths exist; every terminal
    and every unresolved join keeps both participating source shoulders.
    """
    if type(flank_bp) is not int or flank_bp < 1:
        raise Q0EvidenceError("q0 frontier flank must be a positive integer")
    paths = [result.path for result in construction.paths.values() if result.path is not None]
    if not paths:
        return None
    placements = {p.placement_id: p for p in construction.admission.placements}
    frontier = defaultdict(list)

    def add(slice_, *, entering: bool):
        placement = placements.get(slice_.placement_id)
        if placement is None or slice_.source != placement.source or slice_.orientation != placement.orientation or slice_.orientation not in {"+", "-"}:
            raise Q0EvidenceError("q0 frontier slice is not bound to an admitted placement")
        if not placement.interval.contains(slice_.interval):
            raise Q0EvidenceError("q0 frontier slice escapes its placement")
        # The path's entering side is low in a forward placement and high in a
        # reverse placement; exiting is the opposite source-coordinate side.
        low_side = entering == (slice_.orientation == "+")
        cut = slice_.interval.start if low_side else slice_.interval.end
        start = max(placement.interval.start, cut - flank_bp)
        end = min(placement.interval.end, cut + flank_bp)
        if start < end:
            frontier[slice_.source].append(Interval(start, end))

    for path in paths:
        if len(path.slices) != len(path.joins) + 1:
            raise Q0EvidenceError("q0 path has mismatched slices and joins")
        add(path.slices[0], entering=True)
        add(path.slices[-1], entering=False)
        for left, join, right in zip(path.slices, path.joins, path.slices[1:]):
            if join.kind in OPEN_JOIN_KINDS:
                add(left, entering=False)
                add(right, entering=True)
    return {source: merged_intervals(intervals) for source, intervals in frontier.items()}


def _window_span(window, parts):
    part = parts.get(window.segment_id)
    if part is None or window.segment_length != part.interval.length:
        raise Q0EvidenceError("regional window source geometry differs from q0 parts")
    relative = Interval(window.start, window.end)
    if relative.end > window.segment_length:
        raise Q0EvidenceError("regional window exceeds its source part")
    return part.source, Interval(part.interval.start + relative.start, part.interval.start + relative.end)


def window_touches_frontier(query, targets, parts, frontier) -> bool:
    """Keep a whole original query/target window if any source shoulder hits."""
    if frontier is None:
        return True
    for window in (query, *targets):
        source, span = _window_span(window, parts)
        if any(span.intersection(shoulder) for shoulder in frontier.get(source, ())):
            return True
    return False


class UnsearchedWindows:
    """Conservative union of both axes of every deliberately omitted window.

    Compressed by source part; no per-pair cross product or PAF-derived mask.
    Coordinates describe planning omissions, not positive or negative evidence.
    """

    def __init__(self):
        self._parts = defaultdict(_IntervalUnion)

    def observe(self, query, targets, parts):
        for window in (query, *targets):
            _window_span(window, parts)  # Validate the segment/frame before recording it.
            self._parts[window.segment_id].append(Interval(window.start, window.end))

    def record(self):
        return [[key, [[v.start, v.end] for v in spans]] for key, spans in sorted(self._parts.items())]


def _unsearched_axes(report, parts, *, include_native=True):
    if not isinstance(report, dict):
        raise Q0EvidenceError("q0 scope is not a bound report")
    rows = report.get("unsearched_part_intervals")
    if not isinstance(rows, list):
        raise Q0EvidenceError("q0 scope has no bound unsearched intervals")
    by_source = defaultdict(list)
    if include_native and report.get('deferred_native_matrices') and report.get('requested') != 'positive_threshold':
        from .q0_native_frontier import omitted
        keys = {key for matrix in omitted(report,parts) for side in ('query_ids','target_ids') for key in matrix[side]}
        for key in keys:
            part = parts[key]; by_source[part.source].append(part.interval)
    seen = set()
    for row in rows:
        if not isinstance(row, list) or len(row) != 2 or not isinstance(row[0], str):
            raise Q0EvidenceError("invalid q0 unsearched interval row")
        segment_id, spans = row
        if (segment_id not in parts or segment_id in seen or not isinstance(spans, list) or not spans
                or any(not isinstance(span, list) or len(span) != 2 for span in spans)):
            raise Q0EvidenceError("invalid q0 unsearched interval inventory")
        seen.add(segment_id)
        part = parts[segment_id]
        relative = tuple(Interval(*r) for r in spans)
        if relative != merged_intervals(relative) or relative[-1].end > part.interval.length:
            raise Q0EvidenceError("invalid q0 unsearched interval bounds")
        start = part.interval.start
        by_source[part.source].extend(Interval(start + r.start, start + r.end) for r in relative)
    return {source: (tuple(i.start for i in compact), compact) for source, spans in by_source.items()
            if (compact := merged_intervals(spans))}


def _selected_proof_axes(data, admission, searches):
    """Positive-proof geometry shared by the dispatch repair and final guard."""
    placements = {p.placement_id: p for p in admission.placements}
    exact, optional = set(), set()
    for search in searches.values():
        path = search.path
        if path is None:
            continue
        for join in path.joins:
            if join.kind == "sequence_overlap":
                if not join.evidence_ids:
                    raise Q0EvidenceError("q0 sequence overlap has no recorded pair evidence")
                exact.update(join.evidence_ids)
        for s in path.slices:
            placement = placements[s.placement_id]
            if placement.localization_kind != "pairwise":
                continue
            yield "placement", placement.source, placement.interval
            optional.update(placement.evidence_ids)

    wanted = exact | optional
    if not wanted:
        return
    seen = set()
    # Keep only IDs needed by the selected paths, not another index over all
    # source PAF records (the large self matrices can dominate this inventory).
    for link in data.pair_links:
        eid = link.hit.evidence_id
        if eid not in wanted:
            continue
        seen.add(eid)
        for source, interval, offset in ((link.query_source, link.hit.query, link.query_offset),
                                         (link.target_source, link.hit.target, link.target_offset)):
            yield "pair evidence", source, Interval(interval.start + offset, interval.end + offset)
    if exact - seen:
        raise Q0EvidenceError("q0 sequence overlap has no recorded pair evidence")


def selected_proof_frontier(data, admission, searches):
    """Find omitted whole contexts that could affect the selected claims.

    This is work selection, not authorization: after adding those contexts the
    paths can change and the ordinary omission guard must run again.
    """
    spans = defaultdict(_IntervalUnion)
    for _kind, source, span in _selected_proof_axes(data, admission, searches):
        spans[source].append(span)
    return {source: tuple(intervals) for source, intervals in spans.items()}


def audit_selected_scope(data, admission, searches):
    """Reject exact cuts or pairwise-localized slices exposed to omitted work.

    A missing competitor could overlap either axis of a positive proof. To
    avoid inferring absence from skipped work, use the conservative union
    (even another-pair context on that axis can make the decision uncertain).
    This guard does not claim equivalence with full discovery or certify the
    mapper's search. A trial can abstain and request full evidence instead.
    """
    axes = _unsearched_axes(data.catalog.get("supplement_scope"), data.parts)
    if not axes:
        return

    for kind, source, span in _selected_proof_axes(data, admission, searches):
        axis = axes.get(source)
        if axis is None:
            continue
        starts, intervals = axis
        i = bisect_right(starts, span.end - 1) - 1
        if i >= 0 and intervals[i].end > span.start:
            raise UnsearchedQ0Context(f"q0 scoped {kind} has unsearched competing context; additional proof required")


def _intersections(axes, source, span):
    if source not in axes:
        return
    starts, intervals = axes[source]
    i = max(0, bisect_right(starts, span.start) - 1)
    while i < len(intervals) and intervals[i].start < span.end:
        overlap = intervals[i].intersection(span)
        if overlap: yield overlap
        i += 1


def missing_proof_frontier(data, selection):
    axes = _unsearched_axes(data.catalog['supplement_scope'], data.parts, include_native=False)
    spans = defaultdict(_IntervalUnion)
    for _, source, span in _selected_proof_axes(data, selection.admission, selection.paths):
        for overlap in _intersections(axes, source, span): spans[source].append(overlap)
    return {source:tuple(values) for source,values in spans.items()}


def conservative_selection(data, selection, policy):
    """Remove unsupported claims from the winner, never search for new competitors."""
    from .q0_admission import PathSelection, _links_for_path_graphs, _occupy_path, _intervals_only
    from .q0_paths import PathGraph, SearchResult
    from .common import stable_id
    axes = _unsearched_axes(data.catalog["supplement_scope"], data.parts)
    placed = {p.placement_id:p for p in selection.admission.placements}
    used = {node for r in selection.paths.values() if r.path for node in r.path.nodes}
    links = None
    wanted = {e for r in selection.paths.values() if r.path for j in r.path.joins if j.kind=='sequence_overlap' for e in j.evidence_ids}
    wanted.update(e for n in used if placed[n].localization_kind=='pairwise' for e in placed[n].evidence_ids)
    unsafe = set()
    for link in data.pair_links:
        if link.hit.evidence_id not in wanted: continue
        for src, iv, offset in ((link.query_source,link.hit.query,link.query_offset),(link.target_source,link.hit.target,link.target_offset)):
            if any(_intersections(axes,src,Interval(iv.start+offset,iv.end+offset))):
                unsafe.add(link.hit.evidence_id); break
    results = {}; occupied = defaultdict(list)
    for chrom, result in selection.paths.items():
        path = result.path
        rejected = {n for n in path.nodes if placed[n].localization_kind=='pairwise' and
                    (unsafe.intersection(placed[n].evidence_ids) or any(_intersections(axes,placed[n].source,placed[n].interval)))} if path else set()
        if not rejected and not (path and any(j.kind=='sequence_overlap' and unsafe.intersection(j.evidence_ids) for j in path.joins)):
            results[chrom] = result; _occupy_path(data,result,occupied); continue
        # Recreate the original graph (including observed competitors); only
        # materialize nodes from the winner, never choose a new placement.
        if links is None:
            active = {name for name, result in selection.paths.items() if result.path}
            links = _links_for_path_graphs((p for p in selection.admission.placements if p.chromosome in active),
                                          data.pair_links)
        graph = PathGraph([p for p in selection.admission.placements if p.chromosome == chrom],
                          links.get(chrom,()), data.original_adjacencies, policy)
        pieces = []; nodes = []; joins = []
        def finish():
            if nodes:
                piece = graph.materialize(tuple(nodes),tuple(joins))
                if piece: pieces.append(piece)
                else:  # Restoring an uncut end can make a combined path redundant.
                    pieces.extend(p for n in nodes if (p := graph.materialize((n,),())))
            nodes.clear(); joins.clear()
        for i,n in enumerate(path.nodes):
            if n in rejected:
                finish(); continue
            if nodes:
                join = path.joins[i-1]
                if join.kind=='sequence_overlap' and unsafe.intersection(join.evidence_ids):
                    # Only an ordinary, independently justified original/reference-order gap may replace a cut.
                    join = next((j for j in graph.joins(nodes[-1],n) if j.kind!='sequence_overlap'),None)
                if join is None: finish()
                else: joins.append(join)
            nodes.append(n)
        finish()
        if not pieces: results[chrom] = SearchResult(None,(),[],{'stop_reasons':['insufficient_local_proof']})
        for i,piece in enumerate(pieces):
            key = chrom if len(pieces)==1 else stable_id('q0-piece',[chrom,i,piece.path_id])
            if key != chrom and key in data.reference_lengths: raise Q0EvidenceError('Q0 piece ID collides with reference')
            r = SearchResult(piece,(),[],{'stop_reasons':['conservative_local_proof'],'reference_group':chrom})
            if key != chrom:
                r.diagnostics['piece_index'] = i
                r.diagnostics['path_id'] = piece.path_id
            _occupy_path(data,r,occupied); results[key]=r
    audit_selected_scope(data,selection.admission,results)
    return PathSelection(selection.admission,results,_intervals_only(occupied))
