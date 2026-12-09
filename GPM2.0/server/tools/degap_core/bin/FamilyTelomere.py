"""Single-ended telomere objective on the persistent family/round engine.

A telomeric read is a detection target, not a fictitious opposing seed family.
The Part2 direct (round-zero) check remains outside this extension adapter.
"""
import copy
from dataclasses import replace
import json
from pathlib import Path
import re
import shutil

from ExtensionFamilies import AttemptResult, FamilySearch, sequence_identity, atomic_json, fingerprint, read_json
from FamilyGap import prepare_context
from FamilyRound import SingleRound
from FamilyTools import content_hash

ASSEMBLED_TELOMERE_WINDOW_BP = 2000
ASSEMBLED_TELOMERE_MIN_REPEAT = 5
ASSEMBLED_TELOMERE_MIN_BP = 500
ASSEMBLED_TELOMERE_TIP_MAX_OFFSET_BP = 200
ASSEMBLED_TELOMERE_MAX_DEGENERATE_GAP_BP = 28
ASSEMBLED_TELOMERE_MIN_DENSITY = 0.60
_COMPLEMENT = str.maketrans("ACGTacgt", "TGCAtgca")


def _reverse_complement(sequence: str) -> str:
    return sequence.translate(_COMPLEMENT)[::-1]


def _read_single_fasta(path: Path) -> str:
    chunks = []
    headers = 0
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            if line.startswith(">"):
                headers += 1
                if headers > 1:
                    raise ValueError(f"Expected single-record FASTA for terminal telomere check: {path}")
            else:
                chunks.append(line.upper())
    return "".join(chunks)


def detect_assembled_terminal_telomere(
    sequence_path: Path,
    end_type: str,
    motif: str,
    *,
    window_bp: int = ASSEMBLED_TELOMERE_WINDOW_BP,
    min_repeat: int = ASSEMBLED_TELOMERE_MIN_REPEAT,
    min_telomere_bp: int = ASSEMBLED_TELOMERE_MIN_BP,
):
    """Q3-donor-aligned terminal telomere detector for newly assembled extension ends.

    Requires strict strand orientation (RC motif at 5'/L, forward motif at 3'/R),
    outermost terminal window placement (default 2,000 bp), and a tandem repeat
    tract of at least min_telomere_bp (default 500 bp) to prevent premature stops
    on short subtelomeric interstitial telomeric sequences (ITS).
    """
    if not motif or end_type not in ("L", "R"):
        return None
    motif_upper = motif.strip().upper()
    if not motif_upper or re.search(r"[^ACGT]", motif_upper):
        raise ValueError(f"Invalid telomere motif: {motif}")
    if window_bp < 1 or min_repeat < 1 or min_telomere_bp < 1:
        raise ValueError("Assembled telomere thresholds must be positive")
    sequence = _read_single_fasta(sequence_path)
    if not sequence:
        return None
    expected_motif = _reverse_complement(motif_upper) if end_type == "L" else motif_upper
    width = min(window_bp, len(sequence))
    offset = 0 if end_type == "L" else len(sequence) - width
    window = sequence[offset : offset + width]
    best = None
    pattern = f"(?:{re.escape(expected_motif)}){{{min_repeat},}}"
    exact_runs = list(re.finditer(pattern, window))
    for match in exact_runs:
        length = match.end() - match.start()
        if length < min_telomere_bp:
            continue
        candidate = {
            "motif": motif_upper,
            "expected_motif": expected_motif,
            "end_type": end_type,
            "window_bp": window_bp,
            "min_repeat": min_repeat,
            "min_telomere_bp": min_telomere_bp,
            "start1": offset + match.start() + 1,
            "end1": offset + match.end(),
            "max_telomere_bp": length,
            "repeat_count": length // len(expected_motif),
            "sequence_length": len(sequence),
        }
        if best is None or (candidate["max_telomere_bp"], -candidate["start1"]) > (
            best["max_telomere_bp"], -best["start1"]
        ):
            best = candidate
    if best is not None or not exact_runs:
        return best

    # Natural plant/eukaryotic telomeres often intersperse canonical repeats
    # (e.g. TTTAGGG) with short variant units (e.g. TTAGGG, TTTTAGGG, TTTCGGG)
    # every 10-30 copies. Accept a tip-anchored degenerate array only when it
    # contains at least one >=min_repeat exact run, reaches within 200 bp of the
    # physical tip, spans >=min_telomere_bp with >=60% canonical motif coverage,
    # and accumulates >=min_telomere_bp of oriented canonical motif bases.
    rotations = sorted({expected_motif[i:] + expected_motif[:i] for i in range(len(expected_motif))})
    rot_pat = re.compile("|".join(re.escape(r) for r in rotations))
    clusters = []
    for m in rot_pat.finditer(window):
        s, e = m.start(), m.end()
        if clusters and s - clusters[-1][1] <= ASSEMBLED_TELOMERE_MAX_DEGENERATE_GAP_BP:
            clusters[-1][1] = e
            clusters[-1][2] += e - s
        else:
            clusters.append([s, e, e - s])

    opp_motif = _reverse_complement(expected_motif)
    opp_rots = sorted({opp_motif[i:] + opp_motif[:i] for i in range(len(opp_motif))})
    opp_pat = re.compile("|".join(re.escape(r) for r in opp_rots))

    for c_start, c_end, canon_bp in clusters:
        tip_dist = c_start if end_type == "L" else (len(window) - c_end)
        if tip_dist > ASSEMBLED_TELOMERE_TIP_MAX_OFFSET_BP:
            continue
        arr_len = c_end - c_start
        if arr_len < min_telomere_bp or canon_bp < min_telomere_bp:
            continue
        density = canon_bp / arr_len
        if density < ASSEMBLED_TELOMERE_MIN_DENSITY:
            continue
        if not any(r.start() >= c_start and r.end() <= c_end for r in exact_runs):
            continue
        opp_bp = sum(m.end() - m.start() for m in opp_pat.finditer(window[c_start:c_end]))
        if opp_bp >= 0.10 * canon_bp:
            continue
        candidate = {
            "motif": motif_upper,
            "expected_motif": expected_motif,
            "end_type": end_type,
            "window_bp": window_bp,
            "min_repeat": min_repeat,
            "min_telomere_bp": min_telomere_bp,
            "start1": offset + c_start + 1,
            "end1": offset + c_end,
            "max_telomere_bp": arr_len,
            "canonical_motif_bp": canon_bp,
            "motif_density": round(density, 4),
            "repeat_count": canon_bp // len(expected_motif),
            "sequence_length": len(sequence),
        }
        if best is None or (candidate["max_telomere_bp"], -candidate["start1"]) > (
            best["max_telomere_bp"], -best["start1"]
        ):
            best = candidate
    return best


def reject_legacy_telomere(directory):
    root = Path(directory)
    if not (root / "families.json").exists() and (
            (root / "extension.log").exists() or any(root.glob("round[0-9]*"))):
        raise ValueError("Legacy single-ended telomere output detected; use a new output directory. "
                         "Old extension histories are not imported.")


def reject_legacy_telomere_project(directory):
    root = Path(directory)
    for status in (root / "telseeker_ctg.jobs").glob("*/result/status.tsv"):
        if not (status.parent.parent / "task-contract.json").exists():
            raise ValueError(f"Legacy telomere endpoint result: {status}; use a new output directory")
    for name in ("part2.chr.end.job", "telseeker_ctg.jobs"):
        for extension in (root / name).glob("*/extension"):
            reject_legacy_telomere(extension)


def load_telomere_result(directory):
    root = Path(directory)
    path = root / "telomere-result.json"
    payload = read_json(path)
    body = {key: value for key, value in payload.items() if key != "payload_sha256"}
    if payload.get("schema") != "telomere-family-result-v1" or payload.get("payload_sha256") != fingerprint(body):
        raise ValueError(f"Invalid telomere result manifest: {path}")
    for name, digest in payload["artifacts"].items():
        artifact = Path(name)
        if not artifact.is_file() or content_hash(artifact) != digest:
            raise ValueError(f"Telomere result artifact changed: {artifact}")
    return payload


def deferred_direct(work, artifacts):
    """Only consult a sealed round-zero check after verified family exhaustion."""
    direct=Path(work)/'direct.check'; marker=direct/'telomere-check.json'
    if not marker.is_file():return None
    receipt=read_json(marker)
    if receipt.get('payload_sha256')!=fingerprint({k:v for k,v in receipt.items() if k!='payload_sha256'}):
        raise ValueError('Changed deferred direct receipt')
    if 'single-best.fa' not in receipt['files']:return None
    for name in ('single-best.fa','connection-support.json'):
        if content_hash(direct/name)!=receipt['files'].get(name):raise ValueError('Changed deferred direct artifact')
        artifacts.append(direct/name)
    artifacts.append(marker)
    item=read_json(direct/'connection-support.json')['deferred_clean_candidate']
    if item['method']!='direct_single_best' or item['support_tier']!='single_molecule_best':
        raise ValueError('Unexpected deferred direct tier')
    return dict(item,success=True,linker_file=str(direct/'single-best.fa'))


def run_telomere(extender, *, extend=None):
    root = Path(extender.extension_dir).resolve()
    reject_legacy_telomere(root)
    if (root / "telomere-result.json").exists():
        load_telomere_result(root)
    base = copy.copy(extender.base)
    # Prepared reads/index/parts live at the chromosome-end workspace, not
    # inside the extension checkpoint directory. Do not duplicate those inputs.
    base.out = str(Path(extender.work_path).resolve())
    base.terminalSeq = None
    base.allow_terminal_backoff = "tandem_only"
    from TelomereTargets import minimap2_version, resolve_tel_aligner, select_minimap2_preset
    checker = getattr(extender, "extension_checker", None)
    tel_aligner = resolve_tel_aligner(getattr(checker, "aligner", None))
    tools = {}
    if tel_aligner == "minimap2":
        path = shutil.which("minimap2")
        digest = content_hash(path) if path else None
        tools["minimap2"] = {
            "path": path,
            "sha256": digest,
            "version": minimap2_version(path, digest) if path else None,
        }
        read_type = getattr(checker, "read_type", None) or getattr(base, "data_type", None)
        tel_preset = select_minimap2_preset(read_type=read_type, preset=getattr(checker, "preset", None))
    else:
        for name in ("nucmer", "delta-filter", "show-coords"):
            path = shutil.which(name)
            tools[name] = {"path": path, "sha256": content_hash(path) if path else None}
        tel_preset = None
    motif = getattr(extender, "motif", None)
    terminal_min_bp = int(getattr(extender, "terminal_telomere_min_bp", ASSEMBLED_TELOMERE_MIN_BP))
    context = prepare_context(base, {"objective": "telomere", "tel_aligner": tel_aligner, "tel_preset": tel_preset, "tools": tools})
    context.update({
        "driver": "family-telomere-v3-tandem", "end_type": extender.end_type,
        "tel_aligner": tel_aligner, "tel_preset": tel_preset,
        "telomeric_reads": {"path": str(Path(extender.telo_reads_file).resolve()),
                            "sha256": content_hash(extender.telo_reads_file)},
        "telomere_code": {name: content_hash(Path(__file__).parent / name)
                          for name in ("FamilyTelomere.py", "TelSeekerPart2.py", "TelomereTargets.py", "TelomereEvidence.py")},
    })
    if motif:
        context["assembled_telomere"] = {
            "motif": motif.strip().upper(),
            "window_bp": ASSEMBLED_TELOMERE_WINDOW_BP,
            "min_repeat": ASSEMBLED_TELOMERE_MIN_REPEAT,
            "min_telomere_bp": terminal_min_bp,
        }
    seed_has_assembled = bool(
        motif and detect_assembled_terminal_telomere(
            Path(extender.seed_file), extender.end_type, motif, min_telomere_bp=terminal_min_bp
        )
    )
    runner = SingleRound(base, context=context)
    extension = extend or runner
    search = FamilySearch(root, [("end", "leftward" if extender.end_type == "L" else "rightward",
                                 extender.seed_file)], primary="end", context=context,
                          max_rounds=extender.max_rounds, max_length=extender.max_extension_length)

    def _supporting_reads(values):
        return sorted({
            str(r).strip()
            for r in (values or ())
            if str(r).strip() and str(r).strip() != "assembled_telomere"
        })

    def check(sequence, attempt, directory, *, verify_only=False, used_reads=(), retry_parent_length=None):
        identity = fingerprint([context, content_hash(sequence), attempt])
        if verify_only and not (Path(directory) / "telomere" / "stage.json").is_file():
            raise ValueError("Missing completed telomere detection receipt")
        round_reads = _supporting_reads(used_reads)

        def detect(work):
            if verify_only:
                raise ValueError("Missing completed telomere detection receipt")
            extender.round_num = attempt
            result = extender._check_connection(work, Path(sequence))
            if result is None and motif and not seed_has_assembled:
                matched = detect_assembled_terminal_telomere(
                    Path(sequence), extender.end_type, motif, min_telomere_bp=terminal_min_bp
                )
                if matched and retry_parent_length is not None:
                    # Only truly distal sequence beyond the pre-retry physical
                    # tip counts. Growth somewhere else cannot expose an ITS.
                    if extender.end_type == "R":
                        fresh = matched["end1"] - max(matched["start1"] - 1, retry_parent_length)
                    else:
                        fresh = (
                            min(matched["end1"], matched["sequence_length"] - retry_parent_length)
                            - matched["start1"]
                            + 1
                        )
                    if fresh<terminal_min_bp:matched=None
                if matched:
                    check_dir = Path(work) / "connection_check"
                    check_dir.mkdir(parents=True, exist_ok=True)
                    linker_out = (check_dir / f"round{attempt}.linker.fa").resolve()
                    shutil.copy2(Path(sequence), linker_out)
                    evidence_path = check_dir / "assembled-telomere.json"
                    atomic_json(evidence_path, matched)
                    result = {
                        "success": True,
                        "method": "assembled_telomere",
                        "read_id": "assembled_telomere",
                        "linker_file": str(linker_out),
                        "alignment": {
                            "identity": 100.0,
                            "len1": matched["max_telomere_bp"],
                            "s1": matched["start1"],
                            "e1": matched["end1"],
                            "s2": 1,
                            "e2": matched["max_telomere_bp"],
                        },
                        "assembled_telomere": matched,
                        "supporting_read_ids": list(round_reads),
                        "support_count_lower_bound": len(round_reads),
                        "checked_reads": 0,
                        "total_reads": 0,
                    }
            # Paths occur in the existing Part2 connection result contract.
            return {"connection": json.loads(json.dumps(result, default=str))}

        return runner._stage(Path(directory), "telomere", identity, detect)["connection"]

    def attempt(family, directory):
        if extend is None:  # Real GapFiller; do not change an in-flight native invocation.
            extender.refresh_round_threads()
            # Keep runner.base (and the recoverable mapper command) logical.
            # Native launches consult this same endpoint pool via round_threads.
            print(f"[grant] telomere round={family.attempts} local_thread_ceiling={extender.base.thread}", flush=True)
        result = extension(family, directory)
        if result.sequence_path:
            # Local reassembly can clip more of the seed than it adds. Keep
            # the last accepted version; never test a non-growing proposal for closure.
            length = sequence_identity(result.sequence_path)[2]
            if length <= family.current.length:
                return AttemptResult(stop_reason=('shortened_proposal' if length < family.current.length else 'no_growth'))
            if family.anchor_backoff:
                original = _read_single_fasta(Path(family.versions[0].path))
                proposed = _read_single_fasta(Path(result.sequence_path))
                if not (
                    proposed.startswith(original)
                    if extender.end_type == "R"
                    else proposed.endswith(original)
                ):
                    return AttemptResult(stop_reason='tandem_original_seed_protected')
            connection = check(
                result.sequence_path,
                family.attempts,
                directory,
                used_reads=result.used_reads, retry_parent_length=family.current.length if family.anchor_backoff else None,
            )
            if connection:
                term_reason = (
                    "assembled_telomere_reached"
                    if connection.get("method") == "assembled_telomere"
                    else "telomere_connected"
                )
                result = replace(result, terminal_reason=term_reason)
        return result

    def no_opposite(left, right):
        raise AssertionError("A telomere objective has no opposing family")

    search.run(attempt, no_opposite)
    # Even a completed scheduler must verify its terminal linker/evidence before
    # returning success. Also verify earlier completed negative detection stages.
    connection = None
    rounds = []
    last_length = search.families["end"].versions[0].length
    cumulative = 0
    artifacts = [root / "families.json", Path(extender.seed_file).resolve(),
                 Path(extender.telo_reads_file).resolve()]
    for number in range(1, search.completed_attempts + 1):
        directory = root / "attempts" / "0" / str(number)
        receipt = read_json(directory / "result.json")
        artifacts.append(directory / "result.json")
        record = {"round": number, "extension_length": 0, "extension_status": "no_extension",
                  "connection_found": False}
        if receipt["version"]:
            found = check(receipt["version"]["path"], number, directory, verify_only=True)
            version = receipt["version"]
            growth = version["length"] - last_length
            cumulative += growth
            last_length = version["length"]
            artifacts.append(Path(version["path"]))
            artifacts.extend(p for p in (directory / "telomere").rglob("*") if p.is_file())
            record.update(extension_length=growth, extension_status="extended",
                          extended_seq_file=version["path"], connection_found=bool(found))
            diagnostics_file = directory / "telomere" / "connection_check" / "connection-diagnostics.json"
            if diagnostics_file.is_file():
                record["target_search"] = read_json(diagnostics_file)
                record["target_evidence"] = str(diagnostics_file)
            if found:
                if found.get("method") == "assembled_telomere" and not found.get("supporting_read_ids"):
                    round_reads = _supporting_reads(receipt.get("used_reads"))
                    if round_reads:
                        found = dict(
                            found,
                            supporting_read_ids=round_reads,
                            support_count_lower_bound=len(round_reads),
                        )
                record.update(supporting_read_ids=found.get("supporting_read_ids", []),
                              support_count_lower_bound=found.get("support_count_lower_bound", 0))
                aln = found["alignment"]
                record.update(connected_read=found["read_id"], identity=aln["identity"],
                              aln_length=aln["len1"], linker_file=found["linker_file"],
                              checked_reads=found.get("checked_reads"), total_reads=found.get("total_reads"))
                for source, target in (("s1", "ref_start"), ("e1", "ref_end"),
                                       ("s2", "qry_start"), ("e2", "qry_end")):
                    if source in aln:
                        record[target] = aln[source]
            if receipt["terminal_reason"]:
                if not found:
                    raise ValueError("Terminal telomere attempt has no detection evidence")
                connection = found
        record["cumulative_extension"] = cumulative
        rounds.append(record)
    family = search.families["end"]
    extender.round_num = search.total_rounds
    extender.total_extension_length = search.total_length
    extender.connection_result = connection
    extender.end_signal = True
    terminal_reason = (
        "assembled_telomere_reached"
        if connection and connection.get("method") == "assembled_telomere"
        else "telomere_connected"
    )
    stop_reason = {"terminal": terminal_reason, "round_limit": "max_rounds_reached",
                   "length_limit": "max_length_reached"}.get(search.status, family.stop_reason)
    final_path=Path(family.current.path)
    if not connection and motif:
        single=deferred_direct(extender.work_path, artifacts)
        if single:
            extender.connection_result=single
            single['family_extension_bp_attempted']=search.total_length
            extender.total_extension_length=0
            single['family_stop_reason']=stop_reason
            stop_reason=single['method']; final_path=Path(single['linker_file'])
    result = extender._generate_result(final_path, stop_reason)
    if stop_reason=='direct_single_best':
        result.update(method=stop_reason,support_tier='single_molecule_best',family_extension_bp_attempted=search.total_length,
                      total_extension_length=0)
    (root / "extension.log").write_text(
        f"Chromosome End: {extender.chr_end}\nEngine: single-ended extension family\n"
        f"Total rounds: {search.total_rounds}\nTotal extension length: {search.total_length} bp\n"
        f"Stop reason: {stop_reason}\nCheckpoint: families.json\n")
    artifacts += [root / "extension.log", root / "extension.summary"]
    artifacts.extend(p for p in (Path(extender.work_path) / "telomere-alignments").rglob("*") if p.is_file())
    payload = {"schema": "telomere-family-result-v1", "result": result, "rounds": rounds,
               "config": {"max_rounds": extender.max_rounds,
                          "max_extension_length": extender.max_extension_length,
                          "edge": extender.edge, "kmer_num": extender.kmer_num,
                          "kmer_size": extender.kmer_size},
               "artifacts": {str(path.resolve()): content_hash(path) for path in artifacts}}
    payload["payload_sha256"] = fingerprint(payload)
    atomic_json(root / "telomere-result.json", payload)
    return result
