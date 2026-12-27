"""Frozen donor context and live, global source-interval authorization.

Alignments may use the complete member. New DNA cannot repeat a live source
interval. Replacements release only the portions actually removed by that edit;
subsequent rounds derive their state from the resulting paths, not a monotone
historical "consumed" list. Coordinates here are zero-based, half-open.
"""
from __future__ import annotations

try:
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from ..workspace_layout import workspace_join


from collections import defaultdict
from dataclasses import asdict, dataclass
import json
from pathlib import Path

from .common import canonical_json, read_tsv, sha256_file, stable_id
from .q0_publication import FREEZE, LEGACY_FREEZE, FREEZE_SCHEMAS, source_profile, validate_prepared_q0
from .q0_breakpoints import crosses
from .reference_rows import ReferenceRows
from .q0_sources import Interval, Q0EvidenceError, SourceKey, merged_intervals, subtract_intervals

POLICY_VERSION = "live_source_intervals_v2"


def overlaps(a, b):
    """Half-open edit collision, including insertions inside removed windows."""
    if a[0] == a[1]:
        return a == b or b[0] < a[0] < b[1]
    if b[0] == b[1]:
        return a[0] < b[0] < a[1]
    return max(a[0], b[0]) < min(a[1], b[1])


@dataclass(frozen=True)
class SourceSpan:
    chromosome: str
    query: Interval
    source: SourceKey
    interval: Interval
    orientation: str

    def project(self, query):
        if self.orientation == "+":
            return Interval(self.interval.start + query.start - self.query.start,
                            self.interval.start + query.end - self.query.start)
        return Interval(self.interval.end - (query.end - self.query.start),
                        self.interval.end - (query.start - self.query.start))


def source_spans(paths):
    spans, lengths, occupied = [], {}, defaultdict(list)
    for chromosome, path in paths.items():
        cursor = 0
        for item in path:
            length = int(item["length"])
            if length < 1:
                raise Q0EvidenceError("source ledger path has an empty segment")
            if item["segment_kind"] == "source":
                source = SourceKey(str(item["dataset_name"]), str(item["contig_name"]))
                interval = Interval(int(item["source_start"]) - 1, int(item["source_end"]))
                if interval.length != length or item["orientation"] not in {"+", "-"}:
                    raise Q0EvidenceError("source ledger coordinates disagree with path length/orientation")
                occupied[source].append(interval)
                spans.append(SourceSpan(str(chromosome), Interval(cursor, cursor + length), source, interval, item["orientation"]))
            elif item["segment_kind"] != "gap":
                raise Q0EvidenceError("source ledger path has an unsupported segment kind")
            cursor += length
        lengths[str(chromosome)] = cursor
    for source, intervals in occupied.items():
        ordered = sorted(intervals, key=lambda interval: (interval.start, interval.end))
        if any(left.end > right.start for left, right in zip(ordered, ordered[1:])):
            raise Q0EvidenceError(f"live path repeats source interval: {source.dataset}:{source.contig}")
    return spans, lengths


class SourceAuthorization:
    def __init__(self, source_lengths, members, informative, *, fingerprint, chromosomes=None, reference_placements=(), q0_intervals=None, fences=None, exclusions=None):
        self.assignment_policy = None
        self.suppressed_overlap_intervals = {}
        self.fences = fences or {}
        self.exclusions = exclusions or {}
        self.q0_intervals = q0_intervals or {}
        self.reference_placements = reference_placements
        self.source_lengths = source_lengths
        self.members = members
        self.informative = informative
        self.fingerprint = stable_id(POLICY_VERSION, [fingerprint, sha256_file(Path(__file__))])
        self.chromosomes = frozenset(chromosomes) if chromosomes is not None else None

    @classmethod
    def load(cls, root: Path, sources, *, frozen=None, stage=None):
        package = read_tsv(workspace_join(root, "metadata/package.tsv"))[0]
        members = read_tsv(workspace_join(root, "metadata/grt_donor_members.tsv"))
        source_lengths = {SourceKey(*key): len(sequence) for key, sequence in sources.items()}
        member_map = {}
        reference_placements = ()
        fences = {}
        exclusions = {}
        q0_intervals = {}
        for row in members:
            key = (row["donor_set_id"], row["member_id"])
            source = SourceKey(row["dataset_name"], row["contig_name"])
            domain = Interval(int(row["source_start"]) - 1, int(row["source_end"]))
            if key in member_map or source not in source_lengths or domain.end > source_lengths[source]:
                raise Q0EvidenceError("invalid frozen donor source membership")
            member_map[key] = (source, domain)
        if package["schema_version"] in {"3", "4"}:
            if frozen is None:
                frozen = validate_prepared_q0(root)
            if frozen.get("schema") not in FREEZE_SCHEMAS:
                raise Q0EvidenceError("unsupported donor freeze; rerun prepare_lgz_inputs.sh")
            if frozen['schema'] != LEGACY_FREEZE:
                exclusions = {SourceKey(**r['source']): tuple(Interval(**i) for i in r['donor_exclusions'])
                              for r in frozen['sources'] if r.get('donor_exclusions')}
                fences = {SourceKey(**r['source']): r['forbidden_edges'] for r in frozen['sources'] if r['forbidden_edges']}
            informative = {SourceKey(**row["source"]): tuple(Interval(**i) for i in row["informative_intervals"])
                           for row in frozen["sources"]}
            q0_intervals = {SourceKey(**row["source"]): tuple(Interval(**i) for i in row["occupied"])
                            for row in frozen["sources"]}
            selection = json.loads((workspace_join(root, frozen["selection"])).read_text())["construction"]
            if selection['schema'] == 'lgz_q0_construction_v1':
                # Historical, hash-validated delivery packages store exact blocks inline.
                reference_placements = selection['placements']
            else:
                reference_placements = ReferenceRows(
                    {ds: workspace_join(root, row['artifact']) for ds, row in selection['evidence'].items()},
                    selection['reference_row_index'])
            chromosomes = {chr_name for chr_name, search in selection["searches"].items() if search["path"] is not None}
            chromosomes.update(r["record"] for r in selection.get("primary_fallback", {}).get("records", ()))
            fingerprint = stable_id(POLICY_VERSION, [sha256_file(workspace_join(root, FREEZE)), sorted(chromosomes)])
        elif package["schema_version"] == "2":
            # Historical input decoding, not the removed first-dataset q0
            # builder. Mutable processing still enforces the live-path rule.
            informative = {}
            for key, sequence in sources.items():
                source = SourceKey(*key)
                informative[source] = source_profile(key, sequence)[2]
            chromosomes = None
            fingerprint = stable_id(POLICY_VERSION, [members, [(asdict(k), [asdict(i) for i in v]) for k, v in sorted(informative.items())]])
        else:
            raise Q0EvidenceError("unsupported source interval authorization package")
        authority = cls(source_lengths, member_map, informative, fingerprint=fingerprint, chromosomes=chromosomes,
                   reference_placements=reference_placements, q0_intervals=q0_intervals, fences=fences, exclusions=exclusions)

        if stage and frozen:
            from .stage_io import load_assignment_policy
            authority.assignment_policy = load_assignment_policy(root,frozen,stage,sources)
        return authority

    def load_suppression(self, rows):
        masks = defaultdict(list)
        for row in rows:
            key = SourceKey(row["dataset"], row["contig"])
            interval = Interval(row["start"], row["end"])
            if (
                key not in self.source_lengths
                or interval.end > self.source_lengths[key]
                or any(interval.intersection(i) for i in masks[key])
            ):
                raise Q0EvidenceError("invalid suppressed overlap interval")
            masks[key].append(interval)
        self.suppressed_overlap_intervals = masks

    def validate_paths(self, paths):
        spans, lengths = source_spans(paths)
        if self.chromosomes is not None and set(lengths) != self.chromosomes:
            raise Q0EvidenceError("source authorization requires all live chromosome paths")
        for path in paths.values():
            if (self.fences or self.exclusions) and self.rejoins(path):
                raise Q0EvidenceError('live path rejoins a forbidden junction')
        for span in spans:
            if any(span.interval.intersection(i) for i in self.exclusions.get(span.source, ())):
                raise Q0EvidenceError("live path crosses donor exclusion")
            if crosses(span.interval.start,span.interval.end,self.fences.get(span.source, ())):
                raise Q0EvidenceError('live path crosses a forbidden junction')
            if span.source not in self.source_lengths or span.interval.end > self.source_lengths[span.source]:
                raise Q0EvidenceError("live path source exceeds original sequence")
        return spans, lengths

    def rejoins(self, path):
        for left,right in zip(path,path[1:]):
            if left['segment_kind'] != 'source' or right['segment_kind'] != 'source':
                continue
            key = SourceKey(left['dataset_name'],left['contig_name'])
            if (key.dataset,key.contig) != (right['dataset_name'],right['contig_name']):
                continue
            for a,b in (*self.fences.get(key, ()), *((m.start, m.end) for m in self.exclusions.get(key, ()))):
                if ((int(left['source_end']) <= a and int(right['source_start']) > b)
                        or (int(right['source_end']) <= a and int(left['source_start']) > b)):
                    return True
        return False

    def protected_query_intervals(self, paths):
        """Project retained evidence-guided q0 DNA into the CURRENT query.

        This prevents a length-only filter from undoing an accepted q0 source
        choice. It does not veto source-aware structural corrections or protect
        every newly donated interval of the same original contig.
        """
        spans, lengths = self.validate_paths(paths)
        protected = defaultdict(list)
        for span in spans:
            for original in self.q0_intervals.get(span.source, ()):
                shared = span.interval.intersection(original)
                if shared is None:
                    continue
                offset = (shared.start - span.interval.start if span.orientation == "+"
                          else span.interval.end - shared.end)
                protected[span.chromosome].append(Interval(span.query.start + offset, span.query.start + offset + shared.length))
        return {chromosome: [(i.start, i.end) for i in merged_intervals(protected[chromosome])]
                for chromosome in lengths}

    def terminal_fences(self, dataset, contig):
        """Physical-source barriers for planning a bounded terminal remap."""
        yield from self.fences.get(SourceKey(dataset, contig), ())
        policy = self.assignment_policy
        if policy and policy.locality_active:
            profile = policy.locality().profiles.get((dataset, contig), {})
            yield from profile.get('junctions', ())

    def frame(self, paths, donor_set_id, working_version):
        if self.assignment_policy:
            self.assignment_policy.paths = paths
        return EditFrame(self, paths, donor_set_id, working_version)


def retained_context(target):
    a, b = target
    return ((a-2000, a), (b, b+2000))


def context_conflict(target, reads, writes, reserved):
    return (any(overlaps(target, context) for context in reserved) or
            any(overlaps(write, context) for write in writes for context in reads))


class EditFrame:
    def __init__(self, authorization, paths, donor_set_id, working_version):
        self.authorization = authorization
        self.paths = paths
        self.edits = defaultdict(list)
        self.spans, self.lengths = authorization.validate_paths(paths)
        self.donor_set_id = donor_set_id
        self.working_version = working_version
        self.snapshot = stable_id("source-state", [working_version, [asdict(span) for span in self.spans], self.lengths])
        self.removals = defaultdict(list)
        self.targets = defaultdict(list)
        self.contexts = defaultdict(list)
        self.additions = defaultdict(list)

    def _target(self, candidate):
        chromosome = str(candidate["chr"])
        if chromosome not in self.lengths:
            raise Q0EvidenceError("candidate targets a chromosome absent from the live paths")
        if candidate.get("terminal") in {"5prime", "3prime"}:
            cut = int(candidate["target_end"])
            start, end = (0, cut) if candidate["terminal"] == "5prime" else (cut, self.lengths[chromosome])
        else:
            start, end = int(candidate["input_start"]) - 1, int(candidate["input_end"])
        if not 0 <= start <= end <= self.lengths[chromosome]:
            raise Q0EvidenceError("candidate edit exceeds its live chromosome")
        return chromosome, (start, end)

    def try_accept(self, candidate):
        chromosome, target = self._target(candidate)
        decision = {"schema": POLICY_VERSION, "authorization_id": self.authorization.fingerprint,
                    "working_version": self.working_version, "input_source_state": self.snapshot,
                    "target_chr": chromosome, "target_interval": list(target),
                    "donor_set_id": self.donor_set_id, "member_id": str(candidate.get("member_id", ""))}
        candidate["source_interval_authorization"] = decision
        def reject(reason):
            decision.update(status="rejected", reason=reason)
            return reason
        if any(overlaps(target, other) for other in self.targets[chromosome]):
            return reject("source_guard_target_overlap")
        source = SourceKey(str(candidate["source_dataset"]), str(candidate["source_contig"]))
        reads = ()
        if candidate.get('action') == 'refill' and 'overlap_bp' in candidate:
            # A donor interval shifted away from its live coordinates is
            # still incident if it belongs to either flanking component.
            k = candidate['overlap_bp']
            a, b = int(candidate['target_start'])-1, int(candidate['target_end'])
            sides = [None, None]
            for span in self.spans:
                if span.chromosome == chromosome:
                    if span.query.start < a <= span.query.end:
                        sides[0] = span
                    if span.query.start <= b < span.query.end:
                        sides[1] = span
                if k and source == span.source:
                    return reject('donor_interval_still_present_in_live_path')
            if any(span and source == span.source for span in sides):
                return reject('donor_interval_still_present_in_live_path')
            if k or target != (a, b):
                reads = retained_context(target)
            if reads and (not all(sides) or (k and self.additions[source]) or
                          reads[0][0] < sides[0].query.start or reads[1][1] > sides[1].query.end):
                return reject('refill_overlap_insufficient_retained_context')
        if context_conflict(target, reads, self.targets[chromosome], self.contexts[chromosome]):
            return reject('refill_retained_context_conflict')
        removing_only = candidate.get("interval_edit_kind") == "remove"
        if candidate.get("source_consumable") is False and not removing_only:
            raise Q0EvidenceError("source-free edit must declare its actual removal semantics")
        policy = self.authorization.assignment_policy
        if policy and not (removing_only and candidate.get("structural_target") == "reference"):
            role = "guide" if removing_only else "terminal_addition" if "terminal" in candidate else "addition"
            reason = policy.check(candidate, role)
            decision["assignment_decision"] = candidate.get("assignment_decision")
            if reason:
                return reject(reason)
        edges = self.authorization.fences.get(source, ())
        masks = self.authorization.exclusions.get(source, ())
        if masks:
            context_spans = [
                candidate.get('anchor_source_interval'),
                (candidate.get('extract_source_start'), candidate.get('extract_source_end')),
            ]
            if removing_only:
                context_spans.append((candidate.get('source_start'), candidate.get('source_end')))
            for context in context_spans:
                if context and None not in context and any(int(context[0])-1 < m.end and m.start < int(context[1])
                                                           for m in masks):
                    return reject('donor_context_excluded')
        if edges:
            context = candidate.get('anchor_source_interval') or (
                candidate.get('extract_source_start',candidate.get('source_start')),
                candidate.get('extract_source_end',candidate.get('source_end')))
            if None not in context and crosses(int(context[0])-1,int(context[1]),edges):
                return reject('donor_crosses_forbidden_junction')
        addition = None
        if not removing_only:
            member = self.authorization.members.get((self.donor_set_id, str(candidate.get("member_id", ""))))
            if member is None or member[0] != source:
                return reject("donor_member_not_in_frozen_context")
            start = candidate["used_source_start"] if "used_source_start" in candidate else candidate["source_start"]
            end = candidate["used_source_end"] if "used_source_end" in candidate else candidate["source_end"]
            addition = Interval(int(start) - 1, int(end))
            decision.update(source=asdict(source), added_source_interval=asdict(addition))
            if any(
                addition.intersection(i)
                for i in self.authorization.suppressed_overlap_intervals.get(source, ())
            ):
                return reject("donor_reintroduces_trimmed_overlap")
            if any(addition.intersection(m) for m in masks):
                return reject("donor_interval_excluded")
            if crosses(addition.start,addition.end,edges):
                return reject('donor_crosses_forbidden_junction')
            if not member[1].contains(addition) or subtract_intervals(addition, self.authorization.informative[source]):
                return reject("donor_interval_outside_frozen_informative_context")
        # A structural correction inserts only N/deletes DNA. Its alignment
        # guide can be the reference, not a frozen donor; it authorizes no new
        # source DNA. The correction engine must validate that guide evidence.
        removed, remaining = defaultdict(list), defaultdict(list)
        for span in self.spans:
            previous_cuts = [Interval(*window) for window in self.removals[span.chromosome] if window[0] < window[1]]
            live = subtract_intervals(span.query, previous_cuts)
            for interval in live:
                if span.chromosome == chromosome and target[0] < target[1]:
                    overlap = interval.intersection(Interval(*target))
                    if overlap:
                        removed[span.source].append(span.project(overlap))
                        remaining[span.source].extend(span.project(i) for i in subtract_intervals(interval, (overlap,)))
                        continue
                remaining[span.source].append(span.project(interval))
        if addition is not None:
            if any(addition.intersection(i) for i in (*remaining[source], *self.additions[source])):
                return reject("donor_interval_still_present_in_live_path")
        if self.authorization.fences or self.authorization.exclusions:
            # Check the composed edit before publication, including adjacency
            # introduced by a deletion or by two edits touching at a boundary.
            from .stage_io import slice_path
            replacement = []
            if addition:
                replacement = [dict(segment_kind='source',length=addition.length,dataset_name=source.dataset,
                                    contig_name=source.contig,source_start=addition.start+1,source_end=addition.end,
                                    orientation=candidate['orientation'])]
            elif int(candidate.get('fill_length',0)) > 0:
                replacement = [dict(segment_kind='gap',length=int(candidate['fill_length']))]
            edits = sorted([*self.edits[chromosome],(target,replacement)],key=lambda e:e[0])
            path = self.paths[chromosome]
            proposed = []; cursor=0
            for (a,b),rep in edits:
                proposed.extend(slice_path(path,cursor,a)); proposed.extend(rep); cursor=b
            proposed.extend(slice_path(path,cursor,self.lengths[chromosome]))
            if self.authorization.rejoins(proposed):
                return reject('donor_rejoins_forbidden_junction')
            self.edits[chromosome].append((target,replacement))
        reused = merged_intervals(overlap for interval in removed[source]
                                  if addition is not None and (overlap := interval.intersection(addition)) is not None)
        decision.update(status="accepted", operation="remove" if removing_only else "replace",
                        source=asdict(source), added_source_interval=asdict(addition) if addition else None,
                        reused_within_replacement=[asdict(i) for i in reused],
                        released_source_intervals=[{"source": asdict(key), "intervals": [asdict(i) for interval in merged_intervals(intervals)
                            for i in subtract_intervals(interval, (addition,) if key == source and addition else ())]}
                            for key, intervals in sorted(removed.items())])
        if reads:
            decision['retained_context'] = [list(pair) for pair in reads]
            self.contexts[chromosome].extend(reads)
        self.targets[chromosome].append(target)
        self.removals[chromosome].append(target)
        if addition is not None:
            self.additions[source].append(addition)
        return None


def attach_authorizations(evidence_rows, candidates):
    by_evidence = {}
    assignments = {}
    for candidate in candidates:
        decision = candidate.get("source_interval_authorization")
        if decision is None and "assignment_decision" not in candidate:
            continue
        identifiers = [*candidate.get("evidence_ids", []),
                       *(candidate.get(field, "") for field in
                         ("evidence_id", "mummer_evidence_id", "minimap_evidence_id"))]
        for identifier in filter(None, identifiers):
            key = str(identifier)
            if key in by_evidence and by_evidence[key] != decision:
                raise Q0EvidenceError("an evidence identifier has conflicting interval authorizations")
            by_evidence[key] = decision
            if candidate.get("assignment_decision"):
                assignments[key] = candidate["assignment_decision"]
    for row in evidence_rows:
        if str(row["evidence_id"]) in by_evidence:
            parameters = json.loads(str(row["parameters_json"]))
            if str(row["evidence_id"]) in assignments:
                parameters["assignment_decision"] = assignments[str(row["evidence_id"])]
            if by_evidence[str(row["evidence_id"])] is not None:
                parameters["source_interval_authorization"] = by_evidence[str(row["evidence_id"])]
            row["parameters_json"] = canonical_json(parameters)
