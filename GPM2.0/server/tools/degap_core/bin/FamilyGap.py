"""Public two-boundary gap filling through the shared family engine."""
import copy
import os
from datetime import datetime
from pathlib import Path
import shutil
import time
from types import SimpleNamespace

from ExtensionFamilies import FamilySearch, _peak_rss_mb
from FamilyOverlap import MummerOverlap
from FamilyResult import publish_search
from FamilyRound import SingleRound
from FamilyTools import content_hash


def reject_legacy_output(directory):
    root = Path(directory)
    if not (root / "families.json").exists() and any(
            (root / name).exists() for name in ("checkpoint.info", "process", "process.log")):
        raise ValueError("Legacy single-sided output detected; use a new output directory. Old histories are not imported.")


def prepare_context(base, overlap_contract):
    """Identify actual read inputs once and pin their resolution for all families."""
    from FindExtensionReads import FindExtensionReads
    finder = FindExtensionReads.__new__(FindExtensionReads)
    finder.roundInput = SimpleNamespace(elongation=SimpleNamespace(base=base, roundDir=base.out))
    platforms = ["hifi", "ont"] if base.data_type == "mixed" else [base.data_type]
    files = {}
    shard_order = {}
    reads_info = dict(getattr(base, "original_reads_info", None) or {})
    reads_info.update(getattr(base, "reads_info", None) or {})
    base.reads_info = reads_info
    for platform in platforms:
        path = Path(finder._get_reads_path(platform)).resolve()
        files[str(path)] = content_hash(path)
        receipt = Path(base.out)/'read-subtraction'/platform/'read-subtraction.json'
        if not receipt.exists():
            receipt = path.parent/'read-subtraction.json'
        if receipt.is_file():
            files[str(receipt.resolve())] = content_hash(receipt)
        reads_info["working_" + platform] = str(path)
    base.reads_info = reads_info
    from PreparedReads import sources
    if "hifi" in platforms:
        for source in sources(reads_info.get("original_hifi") or getattr(base, "original_hifi_reads", None)):
            files[source["path"]] = source["sha256"]
    # Quality changes must invalidate assembly/checkpoint reuse even when the
    # normalized FASTA is unchanged. Build the shared quality index lazily.
    if "ont" in platforms:
        from ONTAssemblyReads import original_ont, resolve_quality_cache_dir, source_contract
        base.ont_quality_sources = source_contract(original_ont(base))
        receipt = Path(base.out) / 'processed_reads' / 'manifest.json'
        if receipt.is_file():
            from ExtensionFamilies import read_json
            prefix = read_json(receipt).get('normalized_ids', {}).get('ont')
            if prefix:
                for source in base.ont_quality_sources:
                    source['id_prefix'] = prefix
        base.ont_quality_cache = str(resolve_quality_cache_dir(base))
        for source in base.ont_quality_sources:
            files[source["path"]] = source["sha256"]
    if getattr(base, "kmer_filter", False):
        from GapFillDefaults import enabled
        for platform in platforms:
            if not enabled(base.kmer_filter, platform):
                continue
            part_directory = Path(base.out) / (platform + "_reads_part")
            parts = sorted(part_directory.glob("*.fa*"))
            if not parts:
                raise FileNotFoundError(f"Missing prepared reads parts: {part_directory}")
            shard_order[platform] = [[part.name, str(part.resolve())] for part in parts]
            for part in parts:
                files[str(part.resolve())] = content_hash(part)
    for filename in ("HiFi.reads.stat", "ONT.reads.stat"):
        path = Path(base.out) / filename
        if path.exists():
            files[str(path.resolve())] = content_hash(path)
    if getattr(base, "tandem_baseline", None):
        baseline=Path(base.tandem_baseline).resolve()
        files[str(baseline)] = content_hash(baseline)
    tools = {}
    names = ["minimap2", "samtools", "hifiasm"]
    if getattr(base, "kmer_filter", False):
        names += ["seqkit", "parallel", "rg"]
    for name in names:
        path = shutil.which(name)
        # Initial direct closure needs no assembly tools. If extension is needed,
        # checked execution reports a missing tool rather than a biological stop.
        tools[name] = {"path": path, "sha256": content_hash(path) if path else None}
    from FamilyTools import SCAN_POLICY
    from ResourceLeaseClient import assembly_policy
    code_files = ["ReadStore.py", "ReadSubtraction.py", "GapFillDefaults.py", "ResourceLeaseClient.py", "TandemTail.py", "ExtensionConsensus.py", "FamilyGap.py", "ExtensionFamilies.py", "FamilyOverlap.py", "FamilyRound.py", "FamilyTools.py",
                  "FindExtensionReads.py", "FindExtensionContigs.py", "GapFillerClass.py", "ONTAssemblyReads.py", "JunctionRepair.py",
                  "PreparedReads.py", "FamilyResult.py", "FamilyReport.py", "FamilyReportStyle.py",
                  "JunctionReport.py", "ReportStyle.py"]
    return {
        "no_kmer_fallback": os.environ.get("DEGAP_NO_KMER_FALLBACK") == "1",
        "assembly_policy": assembly_policy(), "rough_reader": SCAN_POLICY, "shard_order": shard_order,
        "driver": "family-gap-v2-tandem", "files": files, "tools": tools, "overlap": overlap_contract,
        "ont_quality_sources": copy.deepcopy(getattr(base, "ont_quality_sources", None)) if "ont" in platforms else None,
        "code": {name: content_hash(Path(__file__).parent / name) for name in code_files},
        "parameters": {name: getattr(base, name, None) for name in
                       ("data_type", "seedLen", "hifiSeedLen", "ontSeedLen", "edge", "thread",
                        "kmer_size", "kmer_num", "kmer_filter", "filterDepthHifi", "filterDepthOnt", "allow_terminal_backoff")},
    }


def run_gap(base):
    reject_legacy_output(base.out)
    local = copy.copy(base)
    local.out = str(Path(base.out).resolve())
    local.thread = int(local.thread)
    local.allow_terminal_backoff = True
    t_job0 = time.monotonic()
    job_started_at = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    overlap = MummerOverlap(Path(local.out) / "family-overlaps", int(local.edge))
    context = prepare_context(local, overlap.contract)
    context['repeat_loop'] = 'three-exact-steps-reused-reads-v1'
    import DirectBridge as _direct_bridge
    from DirectBridge import windows, scan, external_winners, read_bridge, plan_winner
    extract_baseline_internal_islands = getattr(_direct_bridge, "extract_baseline_internal_islands", None)
    bridge_preserves_or_proves_islands = getattr(_direct_bridge, "bridge_preserves_or_proves_islands", None)
    from ExtensionFamilies import read_json

    context["code"]["DirectBridge.py"] = content_hash(
        Path(__file__).with_name("DirectBridge.py")
    )
    racon = shutil.which("racon")
    if racon:
        context["tools"]["racon"] = {"path": racon, "sha256": content_hash(racon)}
    wing_pair = None
    budget = getattr(local, "MaximunExtensionLength", None)
    bridge = None
    alternatives = {}
    baseline = getattr(local,"tandem_baseline",None)
    internal_island_seqs = []
    if baseline:
        path = Path(local.out) / "bridge-locus.json"
        if path.is_file():
            locus = read_json(path)
            for key in ("chromosome", "gap_span0", "internal_islands", "certify_locus"):
                setattr(local, key, locus[key])
        if getattr(local, 'gap_span0', None) is not None:
            context['bridge_locus'] = {k: getattr(local, k, None) for k in
                                       ('chromosome','gap_span0','internal_islands','certify_locus')}
            local.locus_baseline_sha256 = context['files'][str(Path(baseline).resolve())]
        if (extract_baseline_internal_islands is not None
                and getattr(local, "internal_islands", False)
                and getattr(local, "chromosome", None)
                and getattr(local, "gap_span0", None)):
            internal_island_seqs = extract_baseline_internal_islands(
                baseline, local.chromosome, local.gap_span0
            )
            local.internal_island_seqs = internal_island_seqs
    if getattr(local, "bridge_plan", None) or getattr(local, "bridge_contigs", None) or getattr(local, "read_bridge_plan", None):
        wing_pair = windows(local.seqleft, local.seqright, int(local.edge))
    if getattr(local, "read_bridge_plan", None):
        context["read_bridge_plan"] = content_hash(local.read_bridge_plan)
    if getattr(local, "bridge_plan", None):
        context["bridge_plan"] = content_hash(local.bridge_plan)
        plan = read_json(Path(local.bridge_plan))
        bridge = plan_winner(plan, wing_pair, int(local.edge), budget)
    elif getattr(local, "bridge_contigs", None):
        context["bridge_pool"] = content_hash(local.bridge_contigs)
        bridge = external_winners(
            scan(
                local.bridge_contigs,
                {"gap": wing_pair},
                "external",
                int(local.edge),
                budget,
                local.thread,
                local.out, baseline=baseline, alternatives=alternatives,
            )
        ).get("gap")
    if bridge and getattr(local, "internal_islands", False):
        if internal_island_seqs:
            if bridge_preserves_or_proves_islands is not None and not bridge_preserves_or_proves_islands(bridge, internal_island_seqs):
                bridge = None
        elif bridge[0].get("length", 0) <= 0:
            bridge = None
    seeds = [("L", "rightward", local.seqleft), ("R", "leftward", local.seqright)]
    overlap.configure_boundaries(local, seeds)
    prep_elapsed = round(max(0.0, time.monotonic() - t_job0), 3)
    prep_ended_at = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    search = FamilySearch(
        local.out,
        seeds,
        primary="L",
        context=context,
        max_rounds=0 if bridge else getattr(local, "MaximumExtensionRound", None),
        max_length=getattr(local, "MaximunExtensionLength", None),
    )
    search.job_started_at = job_started_at
    search.job_start_mono = t_job0
    search.prep_timing = {
        "kind": "prep",
        "elapsed_s": prep_elapsed,
        "started_at": job_started_at,
        "ended_at": prep_ended_at,
        "peak_rss_mb": _peak_rss_mb(),
        "status": "completed",
    }
    search.runtime_params = {
        "threads": local.thread,
        "data_type": getattr(local, "data_type", None),
        "kmer_filter": bool(getattr(local, "kmer_filter", False)),
        "kmer_size": getattr(local, "kmer_size", None),
        "kmer_num": getattr(local, "kmer_num", None),
        "max_rounds": getattr(local, "MaximumExtensionRound", None),
        "max_length": getattr(local, "MaximunExtensionLength", None),
        "edge": getattr(local, "edge", None),
    }
    adapter = SingleRound(local, context=context)
    search.run(adapter, overlap, parallel_sides=getattr(adapter, "parallel_sides", None))
    if search.winner:
        bridge = None
    elif not bridge and not (Path(local.out) / "family-result.json").is_file():
        bridge = read_bridge(search, local, wing_pair)
        if bridge and getattr(local, "internal_islands", False):
            if internal_island_seqs:
                if bridge_preserves_or_proves_islands is not None and not bridge_preserves_or_proves_islands(bridge, internal_island_seqs):
                    bridge = None
            elif bridge[0].get("length", 0) <= 0:
                bridge = None
    for attr in ("bridge_plan", "read_bridge_plan"):
        path = getattr(local, attr, None)
        if path:
            alternatives.setdefault("gap", []).extend(read_json(Path(path)).get("tandem_alternatives", []))
    search.tandem_alternatives = alternatives.get('gap',[]) + getattr(search,'tandem_alternatives',[])
    result = publish_search(search, bridge=bridge)
    return SimpleNamespace(
        search=search,
        result=result,
        finalSeq=str(Path(local.out) / result["final_sequence"]),
        roundNum=search.total_rounds,
        extensionLen=search.total_length,
        endSignal=True,
        status=result["status"],
    )
