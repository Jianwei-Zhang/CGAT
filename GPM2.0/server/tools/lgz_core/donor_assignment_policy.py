"""Chromosome assignment authority for reference-bound repair edits (not card labels)."""

from dataclasses import dataclass
from hashlib import sha256
from itertools import takewhile
import json

from .common import canonical_json
from .q0_sources import Q0EvidenceError

POLICY = "donor_assignment_policy_v1"
SNAPSHOT = "grt/evidence/step1/assignment_snapshot.json"


def snapshot(rows, lengths, axes):
    """Scope by *dataset* first: an unknown contig of an initial dataset is corruption."""
    datasets = {ds for ds, _ in lengths}
    profiles = {key: {} for key in lengths}
    for row in rows:
        key = row["dataset_name"], row["seq_name"]
        if key[0] not in datasets:
            continue
        target = row["assigned_chr_name"]
        n, support = int(row["seq_length_bp"]), int(row["support_bp"])
        if (
            key not in lengths
            or n != lengths[key]
            or not 0 < support <= n
            or target not in axes
            or target in profiles[key]
            or row["orientation_source"] != "ref_alignment"
            or row["source_orientation"] not in {"+", "-"}
        ):
            raise Q0EvidenceError(f"invalid frozen assignment: {key} on {target}")
        profiles[key][target] = (support, row["source_orientation"], row["orientation_source"])
    return {
        "schema": POLICY,
        "axes": sorted(axes),
        "sources": [
            dict(
                dataset=ds,
                contig=q,
                seq_length=lengths[ds, q],
                targets=[
                    dict(target=t, support_bp=v[0], orientation=v[1], provenance=v[2])
                    for t, v in sorted(profiles[ds, q].items())
                ],
            )
            for ds, q in sorted(lengths)
        ],
    }


def snapshot_bytes(doc):
    return (canonical_json(doc) + "\n").encode("utf-8")


@dataclass(frozen=True)
class Decision:
    status: str
    tier: int
    reason: str


@dataclass(frozen=True)
class AnchorProof:
    """Result of a locus verifier on the actual source and target, never an input TSV flag."""

    target: str
    kind: str
    evidence_ids: tuple


def assess_donor(profile, *, target_chr, role, anchor_proof=None):
    if role not in {"guide", "addition", "terminal_addition"} or profile is None:
        raise Q0EvidenceError("missing donor profile or invalid role")
    n = profile["seq_length"]
    rows = {r["target"]: r["support_bp"] for r in profile["targets"]}
    strong = any(100 * bp >= 80 * n for t, bp in rows.items() if t != target_chr)
    terminal = role == "terminal_addition"

    def proven(kind):
        return (
            isinstance(anchor_proof, AnchorProof)
            and anchor_proof.kind == kind
            and anchor_proof.target == target_chr
            and len(set(anchor_proof.evidence_ids)) >= (1 if terminal else 2)
        )

    if target_chr in rows:
        if not strong:
            return Decision("allowed", 0, "assigned_to_target")
        if not terminal and proven("two_discriminating_target_flanks_v1"):
            return Decision("allowed", 1, "two_discriminating_target_flanks_v1")
        return Decision(
            "rejected",
            1,
            "ambiguous_assignment_single_terminal_anchor"
            if terminal
            else "ambiguous_assignment_without_two_flanks",
        )
    if not rows:
        if terminal and not proven("terminal_unique_anchor_v1"):
            return Decision("rejected", 2, "unplaced_terminal_anchor_not_unique")
        return Decision("allowed", 2, "grt_promoted")
    return Decision(
        "rejected",
        4 if strong else 3,
        "assigned_elsewhere_high_support" if strong else "cross_chr_no_target_locus_proof",
    )


class AssignmentPolicy:
    def __init__(self, doc):
        self.locus = None
        self.paths = None
        self.document = doc
        self.payload = snapshot_bytes(doc)
        self.digest = sha256(self.payload).hexdigest()
        self.binding = {"policy": POLICY, "snapshot_sha256": self.digest}
        self.axes = frozenset(doc["axes"])
        self.profiles = {(r["dataset"], r["contig"]): r for r in doc["sources"]}

    def check(self, candidate, role, *, preliminary=False, proof=None):
        target = candidate["chr"]
        if target not in self.axes:
            return None  # Unlocalized primary record, not a chromosome assignment.
        profile = self.profiles.get((candidate["source_dataset"], candidate["source_contig"]))
        decision = assess_donor(profile, target_chr=target, role=role, anchor_proof=proof)
        candidate.pop("assignment_anchor_proof", None)
        if (
            not preliminary
            and self.locus
            and decision.reason
            in {"unplaced_terminal_anchor_not_unique", "ambiguous_assignment_without_two_flanks"}
        ):
            proof = self.locus.prove(candidate, role, self.paths)
            decision = assess_donor(profile, target_chr=target, role=role, anchor_proof=proof)
        candidate["assignment_decision"] = dict(
            **self.binding,
            role=role,
            target=target,
            tier=decision.tier,
            status=decision.status,
            reason=decision.reason,
            targets=profile["targets"],
        )
        if preliminary and decision.reason in {
            "unplaced_terminal_anchor_not_unique",
            "ambiguous_assignment_without_two_flanks",
        }:
            return None
        return decision.reason if decision.status == "rejected" else None

    def verify_cached_evidence(self, stage):
        from .stage_io import workspace_join, sha256_file
        from .repair_structural import bound_file, guideless_inputs, matrix_pairs

        root = self.locus.root
        audit = json.loads(workspace_join(root, f"grt/evidence/{stage}/assignment_decisions.json").read_bytes())
        used = set()
        for c in audit:
            if p := c.get("assignment_anchor_proof"):
                used.update(s["segment"]["dataset_name"] for flank in p["flanks"] for s in flank)
        pairs = {}
        if stage == "step2":
            for row in json.loads(
                workspace_join(root, "grt/evidence/step2/suppressed_overlap_intervals.json").read_bytes()
            ):
                # The checkpoint already verified the witness files. Follow its
                # applied event, never glob a stale or failed candidate directory.
                pairs[row["witness_sha256"]] = None
            if pairs:
                requested = {}
                for raw in workspace_join(root, "grt/evidence/step2/events.jsonl").read_text().splitlines():
                    e = json.loads(raw)
                    if e["reason"] != "step2_guideless_dovetail_v1":
                        continue
                    path = workspace_join(root, f"grt/evidence/step2/dovetail/{e['object_id']}/witness.json")
                    h = sha256_file(path)
                    if h not in pairs:
                        raise Q0EvidenceError("cached mask lacks applied witness")
                    w = json.loads(path.read_bytes())
                    ds = w["source_dataset"]
                    used.add(ds)
                    pairs[h] = True
                    requested.setdefault((e["chr"], ds), set()).add(
                        frozenset((w["left"]["contig_name"], w["right"]["contig_name"]))
                    )
                if not all(pairs.values()):
                    raise Q0EvidenceError("cached mask references unknown witness")
                _, matrix = guideless_inputs(root, self.prepare)
                matrix_pairs(root, matrix, requested)
        if used:
            bound_file(self.locus.refpath, self.locus.inputs)
            for ds in used:
                path = workspace_join(root, f"runs/{ds}_vs_ref/result.paf")
                bound_file(path, self.locus.inputs)
                command = path.with_name("command.sh")
                if command in self.locus.inputs:
                    bound_file(command, self.locus.inputs)

    def annotate(self, candidates, role, *, preliminary=False):
        for candidate in candidates:
            reason = self.check(candidate, role, preliminary=preliminary)
            if reason and candidate.get("outcome") == "candidate":
                candidate.update(outcome="rejected", reason=reason, eligible=False)


def audit_rows(candidates):
    return [
        {
            k: c[k]
            for k in (
                "candidate_id",
                "refill_round",
                "object_id",
                "chr",
                "source_dataset",
                "source_contig",
                "outcome",
                "reason",
                "used_source_start",
                "used_source_end",
                "mummer_evidence_id",
                "minimap_evidence_id",
                "evidence_id",
                "minimap_line",
                "target_start",
                "target_end",
                "input_start",
                "input_end",
                "orientation",
                "extract_source_start",
                "extract_source_end",
                "source_start",
                "source_end",
                "assignment_decision",
                "evidence_ids",
                "assignment_anchor_proof",
                "report_outer_intervals",
                "terminal",
                "rank",
                "event_id",
            )
            if k in c
        }
        for c in candidates
        if "assignment_decision" in c
    ]


class LocusEvidence:
    """Read only bound evidence, lazily (the common local tier needs no PAF reads)."""

    def __init__(self, root, sources, inputs):
        from .stage_io import workspace_join, read_single

        self.sources = sources
        self.root = root
        self.inputs = {workspace_join(root, r["path"]): r["sha256"] for r in inputs}
        self.refpath = workspace_join(
            root, read_single(workspace_join(root, "metadata/reference.tsv"))["fasta_relpath"]
        )
        self.reference = None
        self.competition = {}
        self.offsets = {}
        self.rows = {}

    def alignments(self, ds, q):
        from .stage_io import workspace_join, sha256_file
        from .structural_support import paf_fields

        path = workspace_join(self.root, f"runs/{ds}_vs_ref/result.paf")
        if ds not in self.offsets:
            if self.inputs.get(path) != sha256_file(path):
                raise Q0EvidenceError("full reference PAF changed")
            index = {}
            with path.open("rb") as f:
                offset = 0
                for line in f:
                    index.setdefault(line.partition(b"\t")[0], []).append(offset)
                    offset += len(line)
            self.offsets[ds] = index
        if (ds, q) not in self.rows:
            with path.open("rb") as f:
                rows = []
                for offset in self.offsets[ds].get(q.encode(), ()):
                    f.seek(offset)
                    rows.append(paf_fields(f.readline().decode()))
                self.rows[ds, q] = rows
        return self.rows[ds, q]

    def secondary_limit(self, ds):
        # A lone primary row is not a search receipt. Accept only an explicit,
        # hash-bound whole-reference minimap invocation (no wrappers/unknown flags).
        import shlex
        from pathlib import Path
        from .stage_io import workspace_join, sha256_file

        if ds not in self.competition:
            command = workspace_join(self.root, f"runs/{ds}_vs_ref/command.sh")
            limit = 0
            if command in self.inputs:
                if sha256_file(command) != self.inputs[command]:
                    raise Q0EvidenceError("reference mapper command changed")
                for line in command.read_text().splitlines():
                    try:
                        args = shlex.split(line, comments=True)
                    except ValueError:
                        continue
                    if not args or args[0].rsplit("/", 1)[-1] != "minimap2" or "-c" not in args:
                        continue
                    if (
                        "--secondary=no" in args
                        or "-P" in args
                        or "-X" in args
                        or not any(x in args for x in ("asm5", "asm10"))
                    ):
                        continue
                    # Multi-part indices do not establish a globally meaningful MAPQ.
                    flags = args[1:]
                    positional = []
                    cap = 5
                    size = 8000000000
                    while flags:
                        flag = flags.pop(0)
                        if flag in (">", "2>"):
                            break
                        if flag in ("-N", "-x", "-f", "-o", "-t", "-I") and flags:
                            value = flags.pop(0)
                            if flag == "-N":
                                if not value.isdecimal():
                                    cap = 0
                                    break
                                cap = int(value)
                            if flag == "-I":
                                import re

                                m = re.fullmatch(r"(\d+)([kKmMgG]?)", value)
                                if not m:
                                    cap = 0
                                    break
                                size = (
                                    int(m[1]) * {"": 1, "k": 1000, "m": 1000000, "g": 1000000000}[m[2].lower()]
                                )
                        elif flag in ("-c", "--secondary=yes"):
                            pass
                        elif flag.startswith("-"):
                            cap = 0
                            break
                        else:
                            positional.append(flag)
                    if (
                        len(positional) == 2
                        and (command.parent / Path(positional[0])).resolve() == self.refpath.resolve()
                        and sum(map(len, self.reference.values())) <= size
                    ):
                        limit = cap
            self.competition[ds] = limit
        return self.competition[ds]

    def compare_anchor(self, chrom, donor, retained):
        from .structural_support import unique_projection, source_bases, project_edge, flank_columns
        from .stage_io import read_fasta, sha256_file

        n = donor["length"]
        seq, refseq = [source_bases(seg, self.sources, 0, n) for seg in (donor, retained)]
        if (
            set(seq + refseq) - set("ACGT")
            or 100 * sum(a == b for a, b in zip(seq, refseq)) < 99 * n
            or len({seq[i : i + 31] for i in range(n - 30)}) != n - 30
        ):
            return None
        results = []
        for seg in (donor, retained):
            rows = self.alignments(seg["dataset_name"], seg["contig_name"])
            if not rows:
                return None
            if self.reference is None:
                if self.inputs.get(self.refpath) != sha256_file(self.refpath):
                    raise Q0EvidenceError("full reference changed")
                self.reference = dict(read_fasta(self.refpath))
            limit = self.secondary_limit(seg["dataset_name"])
            if not limit:
                return None
            proof = unique_projection(rows, seg, chrom, (0, n), (0, n - 1), self.sources, self.reference, limit)
            if not proof:
                return None
            # A truncated secondary search cannot authorize promotion. Rows from
            # synthetic query windows have no chromosome-wide mapping quality.
            row = rows[proof["row"]]
            lo, hi = seg["source_start"] - 1, seg["source_end"]
            if row.get("window") or sum(h["secondary"] for h in rows if h["a"] < hi and lo < h["b"]) >= limit:
                return None
            original = self.sources[seg["dataset_name"], seg["contig_name"]]
            paired, m, cols = flank_columns(row, original, self.reference, lo, hi)
            if paired < n or 100 * m < 99 * cols:
                return None
            for h in rows:
                if 10 * (min(hi, h["b"]) - max(lo, h["a"])) < 9 * n:
                    continue
                if (h["t"], h["strand"]) == (row["t"], row["strand"]) and all(
                    project_edge(h, b) == project_edge(row, b) for b in (lo, hi - 1)
                ):
                    continue
                if not h["ops"]:
                    return None
                paired, m, cols = flank_columns(h, original, self.reference, lo, hi)
                if 10 * paired >= 9 * n and (100 * m >= 99 * cols or 100 * h["m"] >= 99 * h["k"]):
                    return None
            results.append(dict(segment=seg, placement=proof))
        if (
            max(
                abs(a - b)
                for a, b in zip(results[0]["placement"]["projected"], results[1]["placement"]["projected"])
            )
            > 1000
        ):
            return None
        return results

    def prove(self, c, role, paths):
        from .stage_io import slice_path, slice_segment
        from .structural_support import paf_fields

        if (
            (
                role != "terminal_addition"
                and not all(k in c for k in ("input_start", "input_end", "source_start", "source_end"))
            )
            or not paths
            or not c.get("orientation")
            or c["chr"] not in paths
        ):
            return None
        path = paths[c["chr"]]
        n = 3000
        ds, q = c["source_dataset"], c["source_contig"]
        length = len(self.sources[ds, q])
        ori = c["orientation"]
        donor = dict(
            dataset_name=ds,
            contig_name=q,
            length=length,
            source_start=1,
            source_end=length,
            orientation=ori,
            segment_kind="source",
            evidence_ids=[],
        )
        if role == "terminal_addition":
            if not c.get("terminal_alignment"):
                return None
            h = paf_fields(c["terminal_alignment"])
            if (
                sum(size for size, op in takewhile(lambda o: o[1] in "M=X", reversed(h["ops"]))) < n
                or 100 * h["m"] < 99 * h["k"]
                or h["strand"] != "+"
            ):
                return None
            if any(a < h["b"] and h["b"] - n < b for a, b in c.get("report_outer_intervals", ())):
                return None
            end = (c["extract_source_start"] - 1 if ori == "+" else length - c["extract_source_end"]) + h["b"]
            pairs = [(end - n, c["target_end"] - n)]
        else:
            lo, hi = int(c["source_start"]) - 1, int(c["source_end"])
            if ori == "-":
                lo, hi = length - hi, length - lo
            a, b = int(c["input_start"]) - 1, int(c["input_end"])
            # Prove disjoint collinear sequence on both sides of this exact
            # replacement; a single guide hull never counts as two anchors.
            pairs = [(lo - n, a - n), (hi, b)]
        flanks = []
        total = sum(s["length"] for s in path)
        for d, t in pairs:
            if d < 0 or d + n > length or t < 0 or t + n > total:
                return None
            pieces = slice_path(path, t, t + n)
            if len(pieces) != 1 or pieces[0]["segment_kind"] != "source":
                return None
            witness = self.compare_anchor(c["chr"], slice_segment(donor, d, d + n), pieces[0])
            if not witness:
                return None
            flanks.append(witness)
        kind = (
            "terminal_unique_anchor_v1"
            if role == "terminal_addition"
            else "two_discriminating_target_flanks_v1"
        )
        c["assignment_anchor_proof"] = dict(schema=kind, flanks=flanks, alignment=c.get("terminal_alignment"))
        return AnchorProof(c["chr"], kind, tuple(sha256(snapshot_bytes(flank)).hexdigest() for flank in flanks))
