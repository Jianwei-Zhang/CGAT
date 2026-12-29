"""Single-attempt adapter reusing DEGAP read selection and local assembly.

Read preparation/index handles are shared; mutable round state belongs to one
family. Completed reads/assembly stages have content-verified receipts. An
interrupted, uncommitted stage is archived rather than mistaken for completion.
"""
import copy
from dataclasses import asdict
import json
from pathlib import Path
from types import SimpleNamespace
import uuid

from ExtensionFamilies import AttemptResult, atomic_json, fingerprint, read_json
from TandemTail import backoff_plan, digest, exact_repeat_growth, homologous_tract, terminal
from FamilyOverlap import file_hash, read_sequence

NORMAL_READ_STOPS = {
    "kmerFilterNoReads", "noExtensionReadsFoundAtMinimumThreshold",
    "noExtensionReadsFoundAfterParameterRelaxation",
}


def _state(obj, excluded=()):
    result = {
        key: value
        for key, value in vars(obj).items()
        if key not in excluded and not (key.startswith("_") and key.endswith("_cache"))
    }
    # No pickle/object resurrection: stage state must be plain diagnostic data.
    return json.loads(json.dumps(result, allow_nan=False))


def _repeat_loop(family, result, new):
    # Identical molecule support is deliberately stronger than just "no new
    # reads". Different reads may be advancing through a real satellite tract.
    if (not new or result.stop_reason or result.terminal_reason or family.anchor_backoff
            or not family.last_reads or set(result.used_reads) != set(family.last_reads)
            or len(family.versions) < 3):
        return False
    history = family.versions[-3:]
    lengths = [v.length for v in history] + [len(new)]
    step = min(b - a for a, b in zip(lengths, lengths[1:]))
    rightward = family.direction == 'rightward'
    tract = new[lengths[0]:] if rightward else new[:-lengths[0]]
    if not exact_repeat_growth(tract, step):
        return False
    # A net length delta is not necessarily a pure extension (seed rewrite).
    for version in history:
        version.verify()
        old = read_sequence(version.path)
        if not (new.startswith(old) if rightward else new.endswith(old)):
            return False
    return True


class SingleRound:
    def __init__(self, base, *, context, shared_cache=None):
        self.base = base
        from ResourceLeaseClient import assembly_policy
        from FamilyTools import SCAN_POLICY
        merged_context = dict(context, assembly_policy=assembly_policy(), rough_reader=SCAN_POLICY,
                              launch_helper=file_hash(Path(__file__).with_name("ResourceLeaseClient.py")))
        if "ont_quality_sources" not in merged_context and getattr(base, "ont_quality_sources", None) is not None:
            merged_context["ont_quality_sources"] = copy.deepcopy(base.ont_quality_sources)
        self.context = merged_context
        self._rough_misses = {}
        self.shared_cache = Path(shared_cache) if shared_cache is not None else None

    def parallel_sides(self):
        """Opt in only for fork-safe read handles and a sufficient CPU grant."""
        from ReadStore import FaiReadStore
        from ResourceLeaseClient import parallel_side_threads
        from functools import partial

        for key in ("readsDict", "ont_readsDict"):
            store = getattr(self.base, key, None)
            # FaiReadStore uses pread; a live legacy SeqIO/SQLite index may
            # share seek offsets after fork and must stay serial.
            if store is not None and not isinstance(store, (FaiReadStore, str, dict)):
                return None
        limit = parallel_side_threads(self.base.thread)
        if limit is not None:
            return partial(self._run_pair, limit)

    def _run_pair(self, limit, attempt, items):
        from ResourceLeaseClient import OwnedJobs, job_runtime

        # Native hifiasm uses preexec_fn: do not launch it from a thread
        # pool. Forked workers isolate read caches, environment and base;
        # the existing guardians drain native children before slots return.
        batch = uuid.uuid4().hex
        with job_runtime("degap-sides-") as runtime, OwnedJobs(2, runtime) as jobs:
            futures = [jobs.submit(self._run_side, attempt, item, limit, runtime, batch)
                       for item in items]
            for _ in futures:
                jobs.next_done()
            return [future.result() for future in futures]

    def _run_side(self, attempt, item, limit, runtime, batch):
        from ResourceLeaseClient import side_budget

        with side_budget(limit, runtime):
            self.base.thread = limit  # private worker, including pinned native argv
            return attempt(item, self, batch)

    def _elongation(self, family, directory):
        base = copy.copy(self.base)
        base._rough_misses = self._rough_misses
        base.family_mode = True
        base.name = getattr(base, "name", "extension")
        base.family_mapping_dir = str(Path(directory).parent / "mapping")
        base.flag = "left" if family.direction == "rightward" else "right"
        base.tag = base.flag
        base.initialSeq = family.versions[0].path
        # Intentionally no fixed terminal. OutputSequence defers family closure.
        base.terminalSeq = None
        input_path = family.current.path
        if family.anchor_backoff:
            from FamilyOverlap import read_sequence
            seq = read_sequence(input_path)
            backoff = family.anchor_backoff
            if not 0 < backoff < len(seq):
                raise ValueError("Invalid retry seed length")
            work = Path(directory)
            work.mkdir(parents=True, exist_ok=True)
            trimmed = seq[:-backoff] if family.direction == "rightward" else seq[backoff:]
            if family.retry_plan and digest(trimmed) != family.retry_plan["seed"]:
                raise ValueError("Retry seed changed")
            path = work/"anchor-backoff.fa"
            path.write_text(">anchor_backoff\n"+trimmed+"\n")
            input_path = str(path)
        return SimpleNamespace(
            base=base, roundDir=str(directory), roundNum=family.attempts,
            roundInputSeq=input_path, usedReads=list(family.used_reads),
            lastRoundUsedReads=list(family.last_reads), extensionLen=family.added_bases,
            endSignal=False,
        )

    def _stage(self, root, name, identity, factory):
        directory = root / name
        receipt_path = directory / "stage.json"
        if receipt_path.exists():
            receipt = read_json(receipt_path)
            if receipt.get("identity") != identity:
                raise ValueError(f"Stage inputs changed: {receipt_path}")
            if receipt.get("state_sha256") != fingerprint(receipt["state"]):
                raise ValueError(f"Stage metadata changed: {receipt_path}")
            for relative, digest in receipt["files"].items():
                path = directory / relative
                if not path.is_file() or file_hash(path) != digest:
                    raise ValueError(f"Completed round artifact changed: {path}")
            return receipt["state"]
        if directory.exists():
            # A file's existence is not proof that an interrupted tool finished.
            directory.rename(root / (name + ".incomplete." + uuid.uuid4().hex))
        directory.mkdir(parents=True)
        state = factory(directory)
        # Only persist closed/completed stage outputs; include BAM/GFA/FASTA and
        # evidence so recovery cannot silently accept a truncated alignment.
        files = {str(p.relative_to(directory)): file_hash(p)
                 for p in sorted(directory.rglob("*")) if p.is_file()}
        atomic_json(receipt_path, {"identity": identity, "state": state,
                                  "state_sha256": fingerprint(state), "files": files})
        return state

    def __call__(self, family, directory):
        result = self._call(family, directory)
        enabled = getattr(self.base, "allow_terminal_backoff", False)
        check_loop = self.context.get('repeat_loop')
        if not (enabled or check_loop):
            return result
        new = read_sequence(result.sequence_path) if result.sequence_path else None
        if check_loop and _repeat_loop(family, result, new):
            # Publish the extension first: all opposite versions still get
            # their normal closure check and the other family keeps running.
            return AttemptResult(result.sequence_path, result.used_reads, 'tandem_repeat_loop')
        if not enabled:
            return result
        side = "R" if family.direction == "rightward" else "L"
        stops = NORMAL_READ_STOPS | {
            "no_extension_contigs",
            "no_growth",
            "shortened_proposal",
            "no_new_extension_reads",
        }
        if family.anchor_backoff and new is not None:
            if len(new) <= family.current.length:
                return AttemptResult(stop_reason="anchor_backoff_no_net_growth")
            old = read_sequence(family.current.path)
            n = family.anchor_backoff
            core = old[:-n] if side == "R" else old[n:]
            if not (new.startswith(core) if side == "R" else new.endswith(core)):
                return AttemptResult(stop_reason="anchor_backoff_changed_core")
            if family.retry_plan and family.retry_plan["mode"] == "tandem":
                tract = family.retry_plan["tract"]
                # The inward guard is original non-tandem sequence, not expendable.
                t = tract["length"]
                kept = old[:-t] if side == "R" else old[t:]
                if not (new.startswith(kept) if side == "R" else new.endswith(kept)):
                    return AttemptResult(stop_reason="anchor_backoff_changed_core")
                rebuilt = new[len(kept) :] if side == "R" else new[: len(new) - len(kept)]
                if not result.used_reads or not homologous_tract(
                    tract, terminal(rebuilt, "L" if side == "R" else "R")
                ):
                    return AttemptResult(stop_reason="anchor_backoff_unverified_tract")
        failed = result.stop_reason in stops or (new is not None and len(new) <= family.current.length)
        if (
            failed
            and not result.terminal_reason
            and not family.anchor_backoff
            and not (new and len(new) > family.current.length)
        ):
            plan = backoff_plan(
                read_sequence(family.current.path),
                side,
                legacy=enabled is True and family.current.number == 0,
            )
            if plan:
                return AttemptResult(retry_reason="terminal_anchor_backoff",retry_plan=plan)
        return result

    def _call(self, family, directory):
        from ResourceLeaseClient import assembly_policy
        if self.context["assembly_policy"] != assembly_policy():
            raise ValueError("Assembler policy changed during family search")
        if self.shared_cache is None:
            return self._execute(family, Path(directory))
        # Opposite endpoints do not affect a single extension attempt. Reuse its
        # work across endpoint searches, but keep each search's budget independent.
        identity = fingerprint({"context": self.context, "input_sha256": family.current.sha256,
                                "direction": family.direction, "version": family.current.number,
                                "attempt": family.attempts, "backoff": family.anchor_backoff, "retry_plan": family.retry_plan, "used_reads": sorted(family.used_reads),
                                "last_reads": sorted(family.last_reads)})
        cache = self.shared_cache / identity
        cache.mkdir(parents=True, exist_ok=True)
        import fcntl
        with (cache / "stage.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            atomic_json(Path(directory) / "shared-stage.json", {"identity": identity, "directory": str(cache.resolve())})
            return self._execute(family, cache, identity=identity)

    def _execute(self, family, directory, identity=None):
        from GapFillerClass import InputSequence, OutputSequence
        from FindExtensionReads import FindExtensionReads
        from FindExtensionContigs import FindExtensionContigs

        directory = Path(directory)
        identity = identity or fingerprint({"context": self.context, "family": asdict(family)})

        def find_reads(work):
            elongation = self._elongation(family, work)
            seed = InputSequence(elongation)
            reads = FindExtensionReads(seed, list(family.last_reads), list(family.used_reads),
                                       elongation.base.kmer_size, elongation.base.kmer_num,
                                       out=elongation.base.out)
            note = reads.note
            if note and note not in NORMAL_READ_STOPS:
                raise RuntimeError(f"Read selection failed, not a normal family stop: {note}")
            return _state(reads, ("roundInput", "_ont_seed_cache"))

        reads_state = self._stage(directory, "reads", identity, find_reads)
        mixed = reads_state.get("mixed_mode_status")
        can_assemble = not reads_state["note"] or mixed in ("both_success", "hifi_only", "ont_only")
        if not can_assemble:
            return AttemptResult(stop_reason=reads_state["note"] or "no_extension_reads")

        def assemble(work):
            elongation = self._elongation(family, work)
            seed = InputSequence(elongation)
            reads = SimpleNamespace(**reads_state)
            reads.roundInput = seed
            def cache_assembler(contigs):
                def execute(assembler_work):
                    from ResourceLeaseClient import assembly_headroom
                    previous = elongation.roundDir
                    elongation.roundDir = str(assembler_work)
                    try:
                        with assembly_headroom(reads):
                            contigs.hifiasm()
                        return _state(contigs, ("extensionReads",))
                    finally:
                        elongation.roundDir = previous
                saved = self._stage(directory, "assembler", identity, execute)
                vars(contigs).update(saved)
            elongation.base.family_assembler = cache_assembler
            contigs = FindExtensionContigs(reads, elongation.base.data_type,
                                           getattr(elongation.base, "ont_reads", None),
                                           getattr(elongation.base, "original_reads_info", None))
            note = contigs.selectContigNote
            if "No extension contigs or reads found" in note:
                return {"stop_reason": "no_extension_contigs", "contigs": _state(contigs, ("extensionReads",))}
            output = OutputSequence(contigs, elongation)
            result = {
                "sequence_path": output.outputSequence,
                "used_reads": list(output.ExtensionUsedReads),
                "contigs": _state(contigs, ("extensionReads",)),
                "output": _state(output, ("extensionContigs", "Elongation")),
            }
            new_reads = set(output.ExtensionUsedReads).difference(family.used_reads)
            last_reads = set(output.ExtensionUsedReads).intersection(family.last_reads)
            # Preserve the original loop prevention rule, but within this family.
            if not new_reads and not last_reads:
                result["stop_reason"] = "no_new_extension_reads"
            elif not new_reads and contigs.extensionLength == 0:
                result["stop_reason"] = "no_growth"
            return result

        assembled = self._stage(directory, "assembly", identity, assemble)
        return AttemptResult(assembled.get("sequence_path"), tuple(assembled.get("used_reads", ())),
                             assembled.get("stop_reason"))
