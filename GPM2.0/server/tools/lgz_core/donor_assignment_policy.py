"""Chromosome assignment authority for reference-bound repair edits (not card labels)."""

from dataclasses import dataclass
from hashlib import sha256
from itertools import takewhile
import json

from .common import canonical_json
from .q0_sources import Q0EvidenceError

POLICY = "donor_assignment_policy_v1"
LOCUS_POLICY = "donor_locus_policy_v2"
SNAPSHOT = "grt/evidence/step1/assignment_snapshot.json"
LOCALITY_NAME = "reference_locality.json"
SCOPE_POLICY = "safe_donor_pool_v2"
PROOF_REASONS = frozenset({"unplaced_terminal_anchor_not_unique", "ambiguous_assignment_without_two_flanks"})
PROOF_REASONS_V2 = PROOF_REASONS | {"minority_arm_without_two_flanks", "unlocalized_interval_without_proof",
                                    "same_axis_overlap_without_proof"}


def locality_snapshot(stage):
    return f"grt/evidence/{stage}/{LOCALITY_NAME}"


PIN_VALUES = {
    "donor_policy": (POLICY, LOCUS_POLICY),
    "donor_scope_policy": ("global", SCOPE_POLICY),
    "chr_assignment_policy": ("v1", "v2"),
}


def locality_pins(options):
    """Frozen per-workspace pins from ``prepare_options.tsv`` (empty for legacy workspaces)."""
    pins = {}
    for key, allowed in PIN_VALUES.items():
        if key in options:
            if options[key] not in allowed:
                raise Q0EvidenceError(f"invalid pinned {key}: {options[key]!r}")
            pins[key] = options[key]
    return pins


def prepare_binding(policy, axes, pins):
    """donor_freeze binding: unchanged v1 bytes unless the recipe pins donor_locus_policy_v2."""
    binding = {**policy.binding, "axes": list(axes)}
    if pins.get("donor_policy") == LOCUS_POLICY:
        from .reference_locality import KERNEL

        binding.update(policy=LOCUS_POLICY, locality_kernel=KERNEL)
    return binding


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


@dataclass(frozen=True)
class ReadsSpliceProof(AnchorProof):
    probe_id: str


def reads_splice_proof(assay, *, probe_id, target_chr):
    """Convert a trusted live assay result, never a candidate flag, into a two-seam proof.

    The caller must build the probe from this candidate, using candidate_id as probe_id.
    """
    from .lgz_reads_assist import SCHEMA, MIN_SPANS

    if not probe_id or assay.get('schema') != SCHEMA or assay.get('reads_present') is not True:
        return None
    support = assay.get('splice_support', {}).get(probe_id, {})
    counts = [support.get(side) for side in ('left_span', 'right_span')]
    if (support.get('supported') is not True or support.get('reason') != 'supported'
            or not all(type(n) is int and n >= MIN_SPANS for n in counts)
            or support.get('min_span') != min(counts)):
        return None
    ids = tuple(sha256(snapshot_bytes([probe_id, target_chr, side, support])).hexdigest() for side in ('L', 'R'))
    return ReadsSpliceProof(target_chr, 'reads_splice_proof', ids, probe_id)


def assess_donor(profile, *, target_chr, role, anchor_proof=None):
    if role not in {"guide", "addition", "terminal_addition"} or profile is None:
        raise Q0EvidenceError("missing donor profile or invalid role")
    n = profile["seq_length"]
    rows = {r["target"]: r["support_bp"] for r in profile["targets"]}
    strong = any(100 * bp >= 80 * n for t, bp in rows.items() if t != target_chr)
    terminal = role == "terminal_addition"

    def proven(kind):
        return _proven(anchor_proof, kind, target_chr, terminal, role)

    if target_chr in rows:
        if not strong:
            return Decision("allowed", 0, "assigned_to_target")
        if not terminal and proven("two_discriminating_target_flanks_v1"):
            return Decision("allowed", 1, anchor_proof.kind)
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


def _proven(anchor_proof, kind, target_chr, terminal, role):
    return (
        isinstance(anchor_proof, AnchorProof)
        and (anchor_proof.kind == kind or (role != 'guide' and anchor_proof.kind == kind[:-1]+'2'))
        and anchor_proof.target == target_chr
        and len(set(anchor_proof.evidence_ids)) >= (1 if terminal else 2)
    )


def assess_donor_v2(profile, locality, *, target_chr, role, anchor_proof=None):
    """Interval-local authority first; unlocalized intervals use the strict v1/proof gate.

    ``locality`` is the kernel's ``IntervalDecision`` (or its ``doc()``) for
    the ACTUAL relied-on source interval.
    """
    if role not in {"guide", "addition", "terminal_addition"} or profile is None:
        raise Q0EvidenceError("missing donor profile or invalid role")
    status, reason, localized = (
        (locality["status"], locality["reason"], locality["localized"]) if isinstance(locality, dict)
        else (locality.status, locality.reason, locality.localized)
    )
    terminal = role == "terminal_addition"
    if status == "rejected":
        return Decision("rejected", 5, reason)
    if status == "allowed":
        if terminal:
            from .reference_locality import TERMINAL_OVERHANG

            if reason == TERMINAL_OVERHANG and profile["targets"]:
                # Do not overturn a conflicting assignment from the preliminary screen.
                gate = assess_donor(profile, target_chr=target_chr, role=role)
                if gate.status == "rejected":
                    return gate
        return Decision("allowed", 0, reason)
    if status == "needs_proof":
        if (reason == 'same_axis_overlap_without_proof' and role == 'addition'
                and isinstance(anchor_proof, ReadsSpliceProof) and anchor_proof.target == target_chr
                and anchor_proof.kind == 'reads_splice_proof' and len(set(anchor_proof.evidence_ids)) == 2):
            return Decision('allowed', 1, anchor_proof.kind)
        if not terminal and _proven(anchor_proof, "two_discriminating_target_flanks_v1", target_chr, False, role):
            return Decision("allowed", 1, anchor_proof.kind)
        return Decision("rejected", 1, "ambiguous_assignment_single_terminal_anchor" if terminal else reason)
    decision = assess_donor(profile, target_chr=target_chr, role=role, anchor_proof=anchor_proof)
    if decision.status == "allowed" and (localized or reason == "repeat_abstained"):
        # A whole-contig label does not locate a repeat or an out-of-core tail.
        kind = "terminal_unique_anchor_v1" if terminal else "two_discriminating_target_flanks_v1"
        if _proven(anchor_proof, kind, target_chr, terminal, role):
            return Decision("allowed", 2, "unlocalized_interval_with_proof")
        return Decision("rejected", 2, "unlocalized_interval_without_proof")
    return decision


def screen_proof_free_addition(decision, locus, candidate, role):
    """A target assignment or contiguous locality core can span unsupported bases."""
    from .splice_proof import insert_screen

    if (role == 'addition' and decision.status == 'allowed' and candidate.get('source_start')
            and candidate.get('source_end') and insert_screen(locus, candidate) is None):
        return Decision('rejected', 5, 'exclusive_foreign_insert')
    return decision


class AssignmentPolicy:
    name = POLICY

    def __init__(self, doc):
        self.locus = None
        self.paths = None
        self.document = doc
        self.payload = snapshot_bytes(doc)
        self.digest = sha256(self.payload).hexdigest()
        self.binding = {"policy": POLICY, "snapshot_sha256": self.digest}
        self.axes = frozenset(doc["axes"])
        self.profiles = {(r["dataset"], r["contig"]): r for r in doc["sources"]}
        # Optional reference locality (donor_locus_policy_v2 and/or the
        # chromosome-scoped donor pool). None keeps every v1 byte unchanged.
        self.locality_loader = None
        self._locality = None
        self.scope = None

    @property
    def locality_active(self):
        return self.locality_loader is not None

    def locality(self):
        if self._locality is None:
            if self.locality_loader is None:
                raise Q0EvidenceError("reference locality is not active for this workspace")
            self._locality = self.locality_loader()
        return self._locality

    def assigned_targets(self):
        return {key: frozenset(t["target"] for t in profile["targets"]) for key, profile in self.profiles.items()}

    def check(self, candidate, role, *, preliminary=False, proof=None):
        target = candidate["chr"]
        if target not in self.axes:
            return None  # Unlocalized primary record, not a chromosome assignment.
        profile = self.profiles.get((candidate["source_dataset"], candidate["source_contig"]))
        decision = assess_donor(profile, target_chr=target, role=role, anchor_proof=proof)
        candidate.pop("assignment_anchor_proof", None)
        candidate.pop("proof_failure", None)
        if (
            not preliminary
            and self.locus
            and decision.reason
            in {"unplaced_terminal_anchor_not_unique", "ambiguous_assignment_without_two_flanks"}
        ):
            proof = self.locus.prove(candidate, role, self.paths)
            decision = assess_donor(profile, target_chr=target, role=role, anchor_proof=proof)
        if not preliminary and self.locus and not candidate.get('assignment_anchor_proof'):
            decision = screen_proof_free_addition(decision, self.locus, candidate, role)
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
        from .stage_io import workspace_join, checkpoint_suppression
        from .repair_structural import (
            _guideless_inputs_and_sizes,
            _load_repair_stamps,
            bound_file,
            matrix_pairs,
            rival_pair_files,
        )

        root = self.locus.root
        if self.locality_active:
            from .reference_locality import LocalityError, ReferenceLocality

            path = workspace_join(root, locality_snapshot(stage))
            try:
                frozen = ReferenceLocality.from_bytes(path.read_bytes())
            except (OSError, ValueError, LocalityError) as exc:
                raise Q0EvidenceError(f"missing or altered {stage} reference locality snapshot") from exc
            if stage != "step1" and frozen.payload != workspace_join(root, locality_snapshot("step1")).read_bytes():
                raise Q0EvidenceError(f"{stage} reference locality differs from Step1")
        audit = json.loads(workspace_join(root, f"grt/evidence/{stage}/assignment_decisions.json").read_bytes())
        used = set()
        for c in audit:
            # Proof-free additions now depend on their sealed native rows too.
            if c['assignment_decision']['role'] == 'addition' and c.get('source_start') and c.get('source_end'):
                used.add(c['source_dataset'])
            if p := c.get("assignment_anchor_proof"):
                for flank in p["flanks"]:
                    placements = flank['placements'] if p['schema'].endswith('_v2') else flank
                    used.update(s["segment"]["dataset_name"] for s in placements)
        verified = set()
        stamps = None
        matrix = None
        matrix_sizes = None
        producers = ("step1",) if stage == "step1" else ("step1", "step2")
        for producer in producers:
            cp = json.loads(workspace_join(root, f"grt/checkpoints/{producer}.json").read_bytes())
            _, _, requested = checkpoint_suppression(root, producer, cp)
            if requested:
                selection = json.loads(workspace_join(root, "metadata/grt_q0_selection.json").read_bytes())["construction"]
                used.update(selection['evidence'])  # uniqueness depends on the other frozen datasets too
                if matrix is None:
                    _, matrix, matrix_sizes = _guideless_inputs_and_sizes(root, self.prepare)
                    stamps = _load_repair_stamps(root, matrix=matrix, base_stamps=self.locus._stamps())
                matrix_pairs(
                    root, matrix, requested,
                    stamps=stamps, verified=verified, sizes=matrix_sizes, verify_only=True,
                )
                for chrom in {c for c, _ in requested}:
                    list(
                        rival_pair_files(
                            root, matrix, chrom, {ds for c, ds in requested if c == chrom},
                            stamps=stamps, verified=verified, sizes=matrix_sizes,
                        )
                    )
        if used:
            if stamps is None:
                stamps = dict(self.locus._stamps())
            bound_file(self.locus.refpath, self.locus.inputs, stamps=stamps, verified=verified)
            for ds in used:
                path = workspace_join(root, f"runs/{ds}_vs_ref/result.paf")
                bound_file(path, self.locus.inputs, stamps=stamps, verified=verified)
                command = path.with_name("command.sh")
                if command in self.locus.inputs:
                    bound_file(command, self.locus.inputs, stamps=stamps, verified=verified)

    def annotate(self, candidates, role, *, preliminary=False):
        for candidate in candidates:
            reason = self.check(candidate, role, preliminary=preliminary)
            if reason and candidate.get("outcome") == "candidate":
                candidate.update(outcome="rejected", reason=reason, eligible=False)


class LocusAssignmentPolicy(AssignmentPolicy):
    """``donor_locus_policy_v2``: interval-local authorization from ONE locality profile."""

    name = LOCUS_POLICY

    def __init__(self, doc, locality_loader):
        from .reference_locality import KERNEL

        super().__init__(doc)
        self.binding = {"policy": LOCUS_POLICY, "snapshot_sha256": self.digest, "locality_kernel": KERNEL}
        self.locality_loader = locality_loader
        self.reads_assay = None

    def locality_decision(self, candidate, role, target, *, legacy_terminal=False):
        from .reference_locality import relied_intervals

        ds, q = candidate["source_dataset"], candidate["source_contig"]
        locality = self.locality()
        intervals = relied_intervals(candidate)
        if not intervals:
            gate = locality.contig_gate(ds, q, target)
            if gate.status != "defer":
                return gate, None, False
            profile = locality.profiles.get((ds, q))
            return gate, (0, profile["length"]) if profile else None, True
        # Never let a broad fallback mask a hard denial on the actual insert.
        decisions = {(lo, hi): locality.authorize_donor_interval(ds, q, lo, hi, target, role) for lo, hi in intervals}
        priority = {"rejected": 0, "needs_proof": 1, "fallback": 2, "allowed": 3}
        local = min(decisions.values(), key=lambda d: priority[d.status])
        if role == "terminal_addition" and local.status == "fallback" and not legacy_terminal:
            local = locality.terminal_overhang(candidate, target, decisions, local)
        return local, intervals[0], False

    def check(self, candidate, role, *, preliminary=False, proof=None):
        target = candidate["chr"]
        if target not in self.axes:
            return None
        profile = self.profiles.get((candidate["source_dataset"], candidate["source_contig"]))
        if role not in {"guide", "addition", "terminal_addition"} or profile is None:
            raise Q0EvidenceError("missing donor profile or invalid role")
        local, interval, deferred = self.locality_decision(candidate, role, target)
        candidate.pop("assignment_anchor_proof", None)
        candidate.pop("proof_failure", None)
        if deferred and preliminary:
            # Mixed/split-arm contig: a contig-level cache neither allows nor
            # rejects; the final interval-level authorization decides.
            candidate["assignment_decision"] = dict(
                **self.binding, role=role, target=target, tier=1, status="deferred",
                reason=local.reason, targets=profile["targets"], locality=dict(local.doc(), interval=None),
            )
            return None
        if deferred:
            ds, q = candidate["source_dataset"], candidate["source_contig"]
            local = self.locality().authorize_donor_interval(ds, q, interval[0], interval[1], target, role)
        if isinstance(proof, ReadsSpliceProof) and proof.probe_id != candidate.get('candidate_id'):
            proof = None
        if (proof is None and not preliminary and role == 'addition' and self.reads_assay
                and local.status == 'needs_proof' and local.reason == 'same_axis_overlap_without_proof'):
            proof = reads_splice_proof(self.reads_assay, probe_id=candidate.get('candidate_id'), target_chr=target)
        if (isinstance(proof, ReadsSpliceProof) and not preliminary and self.locus
                and screen_proof_free_addition(Decision('allowed', 1, 'reads_splice_proof'),
                                               self.locus, candidate, role).status != 'allowed'):
            proof = None
        decision = assess_donor_v2(profile, local, target_chr=target, role=role, anchor_proof=proof)
        if not preliminary and self.locus and decision.reason in PROOF_REASONS_V2:
            proof = self.locus.prove(candidate, role, self.paths)
            decision = assess_donor_v2(profile, local, target_chr=target, role=role, anchor_proof=proof)
        if not preliminary and self.locus and not candidate.get('assignment_anchor_proof'):
            decision = screen_proof_free_addition(decision, self.locus, candidate, role)
        candidate["assignment_decision"] = dict(
            **self.binding,
            role=role,
            target=target,
            tier=decision.tier,
            status=decision.status,
            reason=decision.reason,
            targets=profile["targets"],
            locality=dict(local.doc(), interval=list(interval) if interval else None),
        )
        if preliminary and decision.reason in PROOF_REASONS_V2:
            return None
        return decision.reason if decision.status == "rejected" else None


def policy_class(binding):
    return LocusAssignmentPolicy if (binding or {}).get("policy") == LOCUS_POLICY else AssignmentPolicy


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
                "validation_left_line", "validation_right_line",
                "left_paf_line", "right_paf_line", "overlap_bp",
                "target_start",
                "target_end",
                "input_start",
                "input_end",
                "orientation",
                "extract_source_start",
                "extract_source_end",
                "anchor_source_interval",
                "source_start",
                "source_end",
                "assignment_decision",
                "evidence_ids",
                "assignment_anchor_proof",
                "proof_failure",
                "report_outer_intervals",
                "terminal",
                "q2_cut_after",
                "rank",
                "event_id",
            )
            if k in c
        }
        for c in candidates
        if "assignment_decision" in c
    ]


def _proof_failure(candidate, code):
    # Diagnostic only: never change Decision.reason or the proof payload.
    if candidate is not None:
        candidate["proof_failure"] = code
    return None


class LocusEvidence:
    """Read only bound evidence, lazily (the common local tier needs no PAF reads)."""

    def __init__(self, root, sources, inputs):
        from .stage_io import workspace_join, read_single

        self.sources = sources
        self.root = root
        self.inputs = {workspace_join(root, r["path"]): r["sha256"] for r in inputs}
        ref_row = read_single(workspace_join(root, "metadata/reference.tsv"))
        self.refpath = workspace_join(root, ref_row["fasta_relpath"])
        self.reffaipath = (
            workspace_join(root, ref_row["fai_relpath"])
            if ref_row.get("fai_relpath")
            else self.refpath.with_name(self.refpath.name + ".fai")
        )
        self.reference = None
        self.competition = {}
        self.offsets = {}
        self.rows = {}
        # donor_locus_policy_v2 reads the exact receipt scope (wrapper aware,
        # preset -N, multi-part index => 0). v1 keeps its historical parser.
        self.receipt_v2 = False
        self._input_stamps = None

    def _stamps(self):
        if self._input_stamps is None:
            try:
                from runtime_verification import load_donor_freeze_seal
            except ModuleNotFoundError:
                from ..runtime_verification import load_donor_freeze_seal
            from .stage_io import sha256_file
            seal = load_donor_freeze_seal(self.root, hasher=sha256_file)
            self._input_stamps = seal["input_stamps"] if seal is not None else {}
        return self._input_stamps

    def _stamp_for(self, path):
        return self._stamps().get(path.resolve())

    def secondary_limit(self, ds):
        if self.receipt_v2:
            return self.receipt_scope(ds)["secondary_limit"]
        return self._legacy_secondary_limit(ds)

    def receipt_scope(self, ds):
        from .stage_io import workspace_join, sha256_file
        from .reference_locality import receipt_scope

        key = ("v2", ds)
        if key not in self.competition:
            run_dir = workspace_join(self.root, f"runs/{ds}_vs_ref")
            command = run_dir / "command.sh"
            if command not in self.inputs or sha256_file(command) != self.inputs[command]:
                # An unbound/changed receipt is not a search receipt.
                self.competition[key] = dict(secondary_limit=0, multipart=False, index_part_count=1,
                                             reason="command_unbound")
                return self.competition[key]
            receipt = run_dir / "result.alignment.json"
            if receipt.exists() and (receipt not in self.inputs or sha256_file(receipt) != self.inputs[receipt]):
                raise Q0EvidenceError("reference mapper receipt changed")
            paf = run_dir / "result.paf"
            self.competition[key] = receipt_scope(run_dir, self.refpath, self.reference_bases(),
                                                  paf_sha256=self.inputs.get(paf))
        return self.competition[key]

    def reference_bases(self):
        if self.reference is not None:
            first = next(iter(self.reference.values()), None)
            if first is None:
                return 0
            return sum(self.reference.values()) if isinstance(first, int) else sum(map(len, self.reference.values()))
        from .reference_locality import reference_length_total

        return reference_length_total(self.refpath)

    def alignments(self, ds, q):
        from .stage_io import workspace_join, sha256_file
        from .structural_support import paf_fields
        try:
            from runtime_verification import verify_sealed_file
        except ModuleNotFoundError:
            from ..runtime_verification import verify_sealed_file

        path = workspace_join(self.root, f"runs/{ds}_vs_ref/result.paf")
        if ds not in self.offsets:
            if not verify_sealed_file(
                path, self.inputs.get(path), stamp=self._stamp_for(path), check_header=True, hasher=sha256_file
            ):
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

    def _legacy_secondary_limit(self, ds):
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
                        if flag in ("-N", "-x", "-f", "-o", "-t", "-I", "-K") and flags:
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

    def _load_reference(self):
        from .stage_io import sha256_file
        if self.reference is None:
            try:
                from runtime_verification import verify_sealed_file
            except ModuleNotFoundError:
                from ..runtime_verification import verify_sealed_file
            if not verify_sealed_file(
                self.refpath,
                self.inputs.get(self.refpath),
                stamp=self._stamp_for(self.refpath),
                check_header=True,
                hasher=sha256_file,
            ):
                raise Q0EvidenceError("full reference changed")
            from .repair_structural import _open_reference_fasta
            self.reference = _open_reference_fasta(self.refpath, fai_path=getattr(self, "reffaipath", None))

    def compare_anchor(self, chrom, donor, retained, *, audit=None):
        from .structural_support import unique_projection, source_bases, project_edge, flank_columns

        n = donor["length"]
        seq, refseq = [source_bases(seg, self.sources, 0, n) for seg in (donor, retained)]
        if set(seq + refseq) - set("ACGT"):
            return _proof_failure(audit, "proof_ambiguous_bases")
        if 100 * sum(a == b for a, b in zip(seq, refseq)) < 99 * n:
            return _proof_failure(audit, "proof_low_identity")
        if len({seq[i : i + 31] for i in range(n - 30)}) != n - 30:
            return _proof_failure(audit, "proof_nonunique_kmer")
        results = []
        for seg in (donor, retained):
            rows = self.alignments(seg["dataset_name"], seg["contig_name"])
            if not rows:
                return _proof_failure(audit, "proof_no_reference_hit")
            self._load_reference()
            limit = self.secondary_limit(seg["dataset_name"])
            if not limit:
                return _proof_failure(audit, "proof_secondary_unknown")
            proof = unique_projection(rows, seg, chrom, (0, n), (0, n - 1), self.sources, self.reference, limit)
            # Saturation is an unconditional veto, even when unique_projection
            # could otherwise find independent words. Diagnose it first.
            lo, hi = seg["source_start"] - 1, seg["source_end"]
            if sum(h["secondary"] for h in rows if h["a"] < hi and lo < h["b"]) >= limit:
                return _proof_failure(audit, "proof_secondary_saturated")
            if not proof:
                return _proof_failure(audit, "proof_projection")
            row = rows[proof["row"]]
            if row.get("window"):
                return _proof_failure(audit, "proof_synthetic_window")
            original = self.sources[seg["dataset_name"], seg["contig_name"]]
            paired, m, cols = flank_columns(row, original, self.reference, lo, hi)
            if paired < n:
                return _proof_failure(audit, "proof_incomplete_flank")
            if 100 * m < 99 * cols:
                return _proof_failure(audit, "proof_low_identity")
            for h in rows:
                if 10 * (min(hi, h["b"]) - max(lo, h["a"])) < 9 * n:
                    continue
                if (h["t"], h["strand"]) == (row["t"], row["strand"]) and all(
                    project_edge(h, b) == project_edge(row, b) for b in (lo, hi - 1)
                ):
                    continue
                if not h["ops"]:
                    return _proof_failure(audit, "proof_unresolved_rival")
                paired, m, cols = flank_columns(h, original, self.reference, lo, hi)
                if 10 * paired >= 9 * n and (100 * m >= 99 * cols or 100 * h["m"] >= 99 * h["k"]):
                    return _proof_failure(audit, "proof_rival")
            results.append(dict(segment=seg, placement=proof))
        if (
            max(
                abs(a - b)
                for a, b in zip(results[0]["placement"]["projected"], results[1]["placement"]["projected"])
            )
            > 1000
        ):
            return _proof_failure(audit, "proof_ref_disagreement")
        return results

    def prove(self, c, role, paths):
        from .splice_proof import witnesses, insert_screen
        proof = self._prove_v1(c, role, paths)
        terminal = role == 'terminal_addition'
        retry = {'proof_low_identity', 'proof_nonunique_kmer', 'proof_projection'}
        if terminal:
            retry.add('proof_incomplete_flank')
        if not proof:
            if role == 'guide' or c.get('proof_failure') not in retry:
                return None
            flanks = witnesses(self, c, paths[c['chr']], terminal)
            if not flanks:
                return None
            kind = 'terminal_unique_anchor_v2' if terminal else 'two_discriminating_target_flanks_v2'
            c.pop('proof_failure', None)
            c['assignment_anchor_proof'] = dict(schema=kind, flanks=flanks,
                alignment=c['terminal_alignment'] if terminal else c['anchor_lines'])
            proof = AnchorProof(c['chr'], kind, tuple(sha256(snapshot_bytes(f)).hexdigest() for f in flanks))
        # Both routes prove the flanks, not the intervening physical insert.
        if role == 'addition':
            bound = c['assignment_anchor_proof']
            screen = insert_screen(self, c, bound['flanks'])
            if screen is None:
                del c['assignment_anchor_proof']
                return _proof_failure(c, 'proof_' + proof.kind[-2:] + '_foreign_insert')
            bound['insert_screen'] = screen
        return proof

    def _prove_v1(self, c, role, paths):
        c.pop("proof_failure", None)
        c.pop("assignment_anchor_proof", None)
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
            return _proof_failure(c, "proof_missing_context")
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
                return _proof_failure(c, "proof_missing_alignment")
            h = paf_fields(c["terminal_alignment"])
            left = c.get("terminal") == "5prime" and "q2_cut_after" in c
            ops = h["ops"] if left else reversed(h["ops"])
            if sum(size for size, op in takewhile(lambda o: o[1] in "M=X", ops)) < n:
                return _proof_failure(c, "proof_incomplete_flank")
            if 100 * h["m"] < 99 * h["k"]:
                return _proof_failure(c, "proof_low_identity")
            if h["strand"] != "+":
                return _proof_failure(c, "proof_orientation")
            start = h["a"] if left else h["b"] - n
            if any(a < start + n and start < b for a, b in c.get("report_outer_intervals", ())):
                return _proof_failure(c, "proof_outer_repeat")
            offset = c["extract_source_start"] - 1 if ori == "+" else length - c["extract_source_end"]
            pairs = [(offset + start, c["target_start"] - 1 if left else c["target_end"] - n)]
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
                return _proof_failure(c, "proof_short_flank")
            pieces = slice_path(path, t, t + n)
            if len(pieces) != 1 or pieces[0]["segment_kind"] != "source":
                return _proof_failure(c, "proof_source_seam")
            witness = self.compare_anchor(c["chr"], slice_segment(donor, d, d + n), pieces[0], audit=c)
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
