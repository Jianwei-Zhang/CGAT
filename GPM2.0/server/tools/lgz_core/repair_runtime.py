"""Shared staged repair context, metadata publication and CLI arguments."""

from __future__ import annotations

try:
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from ..workspace_layout import workspace_join


try:
    from project_minimap import project_policy
    from run_resources import execution_threads
except ModuleNotFoundError:
    from ..project_minimap import project_policy
    from ..run_resources import execution_threads

from .repair_common import *
from .source_intervals import SourceAuthorization
from .q0_publication import FREEZE, FREEZE_SCHEMA, SELECTION, row_hash, validate_prepared_q0


def publish_repair_metadata(
    server_dir: Path,
    results: list[dict[str, object]],
    tools: dict[str, dict[str, str]],
    minimap: dict[str, str],
) -> None:
    metadata = workspace_join(server_dir, "metadata")
    q_rows = [
        row
        for row in read_tsv(metadata / "grt_q_segments.tsv", Q_SEGMENT_FIELDS)
        if row["q_version"] == "q0"
    ]
    evidence_rows = [
        row
        for row in read_tsv(metadata / "grt_evidence_registry.tsv", EVIDENCE_FIELDS)
        if row["stage"] in {"assignment", "q0_construction"}
    ]
    # q0 selection is provenance, not a repair event. Publish actual edits only;
    # there is no preceding identity stage that initializes these output tables.
    usage_rows = []
    events = []
    attempts = []
    stage_rows = [
        row
        for row in read_tsv(metadata / "grt_stage_status.tsv", STAGE_FIELDS)
        if row["stage"] == "donor_freeze"
    ]
    for result in results:
        q_rows.extend(result["q_rows"])
        evidence_rows.extend(result["evidence_rows"])
        usage_rows.extend(result["usage_rows"])
        events.extend(result["events"])
        attempts.extend(result["attempts"])
        stage_rows.append(stage_status_row(server_dir, result))
    tool_rows = [
        row
        for row in read_tsv(metadata / "grt_tool_versions.tsv", TOOL_FIELDS)
        if row["tool"]
        not in {
            "grt_step_engine",
            "grt_step1",
            "grt_step2",
            "grt_step12",
            "step12_nucmer",
            "step12_delta_filter",
            "step12_show_coords",
            "step12_minimap2",
        }
    ]
    tool_rows.extend(
        [
            {
                "tool": "grt_step_engine",
                "version": str(ENGINE_VERSION),
                "executable": ".prepare_lib/tools/lgz_core/repair_common.py",
            },
            {
                "tool": "grt_step1",
                "version": str(ENGINE_VERSION),
                "executable": ".prepare_lib/tools/lgz_step1.py",
            },
            {
                "tool": "grt_step2",
                "version": str(ENGINE_VERSION),
                "executable": ".prepare_lib/tools/lgz_step2.py",
            },
            {
                "tool": "step12_nucmer",
                "version": tools["nucmer"]["version"],
                "executable": tools["nucmer"]["resolved"],
            },
            {
                "tool": "step12_delta_filter",
                "version": tools["delta-filter"]["version"],
                "executable": tools["delta-filter"]["resolved"],
            },
            {
                "tool": "step12_show_coords",
                "version": tools["show-coords"]["version"],
                "executable": tools["show-coords"]["resolved"],
            },
            {
                "tool": "step12_minimap2",
                "version": minimap["version"],
                "executable": minimap["resolved"],
            },
        ]
    )
    strategy_rows = [
        row
        for result in results
        for row in result.get("strategies", [])
    ]
    classification_rows = [
        row
        for result in results
        for row in result.get("classification_rows", [])
    ]
    atomic_write_tsv(metadata / "grt_q_segments.tsv", Q_SEGMENT_FIELDS, q_rows)
    atomic_write_tsv(metadata / "grt_evidence_registry.tsv", EVIDENCE_FIELDS, evidence_rows)
    atomic_write_tsv(metadata / "grt_donor_usage.tsv", USAGE_FIELDS, usage_rows)
    atomic_write_jsonl(metadata / "grt_events.jsonl", events)
    atomic_write_tsv(metadata / "grt_gap_attempts.tsv", ATTEMPT_FIELDS, attempts)
    atomic_write_tsv(metadata / "grt_stage_status.tsv", STAGE_FIELDS, stage_rows)
    atomic_write_tsv(metadata / "grt_tool_versions.tsv", TOOL_FIELDS, tool_rows)
    atomic_write_tsv(
        metadata / "grt_step1_strategies.tsv",
        STRATEGY_FIELDS,
        strategy_rows,
    )
    atomic_write_tsv(
        metadata / "grt_step2_classifications.tsv",
        CLASSIFICATION_FIELDS,
        classification_rows,
    )



def _verify_step1_sources(sources, rows, threads):
    # Check the already loaded strings, not the source files. Bound temporary
    # ASCII buffers per active thread even for a chromosome-sized contig.
    from hashlib import sha256
    todo, lock = iter(rows), Lock()
    def worker():
        while True:
            with lock:
                row = next(todo, None)
            if row is None:
                return
            key = row["source"]["dataset"], row["source"]["contig"]
            sequence, digest = sources[key], sha256()
            for start in range(0, len(sequence), 1 << 20):
                digest.update(sequence[start:start + (1 << 20)].encode("ascii"))
            if digest.hexdigest() != row["sequence_sha256"]:
                fail(f"Step1 original source differs from frozen sequence: {key}")

    slots = min(threads, len(rows))
    if slots < 2:
        return worker()
    with ThreadPoolExecutor(max_workers=slots) as pool:
        for task in [pool.submit(worker) for _ in range(slots)]:
            task.result()


def _step1_freeze(root, stage_row, recipe, q0_rows, sources, threads):
    """Consume the sealed inputs used by Step1, not the Step19 alignment tree or Dtel."""
    checkpoint = json.loads(workspace_join(root, stage_row["checkpoint_relpath"]).read_bytes())
    freeze_path = workspace_join(root, FREEZE)
    payload = freeze_path.read_bytes()
    outputs = checkpoint["output_hashes"]
    if (checkpoint["status"] != "success" or checkpoint["stage"] != "donor_freeze"
            or checkpoint["recipe_id"] != recipe["recipe_id"] or checkpoint["donor_set_id"] != recipe["donor_set_id"]
            or outputs.get(FREEZE, outputs.get(freeze_path.relative_to(root).as_posix())) != sha256_bytes(payload)):
        fail("Step1 requires the published donor freeze for this recipe")
    frozen = json.loads(payload)
    if frozen["schema"] != FREEZE_SCHEMA or frozen["selection"] != SELECTION:
        fail("unsupported Step1 donor freeze")
    # Immutable consumer inputs only. The per-version rows live in two mutable
    # registries: Q1/Q2 may already exist on resume, so bind only their Q0 rows.
    for name in (SELECTION, "metadata/grt_recipe.tsv", "metadata/grt_donor_sets.tsv",
                 "metadata/grt_donor_members.tsv", "metadata/grt_donor_fragments.tsv", "grt/q/q0.fa"):
        if sha256_file(workspace_join(root, name)) != frozen["artifacts"][name]:
            fail(f"Step1 frozen input changed: {name}")
    evidence = [r for r in read_tsv(workspace_join(root, "metadata/grt_evidence_registry.tsv"), EVIDENCE_FIELDS)
                if r["stage"] == "q0_construction"]
    if row_hash(q0_rows, Q_SEGMENT_FIELDS) != frozen["q0_rows_sha256"] or row_hash(evidence, EVIDENCE_FIELDS) != frozen["q0_evidence_sha256"]:
        fail("Step1 frozen Q0 segment or evidence rows changed")
    domains = {recipe["primary_dataset"], *json.loads(recipe["support_datasets_json"])}
    frozen_paths = {name: workspace_join(root, path) for name, path in frozen["source_fastas"].items()}
    current_paths = {r["dataset_name"]: workspace_join(root, r["fasta_relpath"])
                     for r in read_tsv(workspace_join(root, "metadata/datasets.tsv")) if r["dataset_name"] in domains}
    if (set(current_paths) != domains or current_paths != frozen_paths
            or {(r["source"]["dataset"], r["source"]["contig"]) for r in frozen["sources"]}
                != {key for key in sources if key[0] in domains}):
        fail("Step1 original source inventory differs from frozen recipe")
    _verify_step1_sources(sources, frozen["sources"], threads)
    return frozen


def execution_context(args: argparse.Namespace, *, step1: bool = False) -> dict[str, object]:
    server_dir = args.server_dir.resolve()
    package = read_single(workspace_join(server_dir, "metadata/package.tsv"))
    if (
        package.get("workflow") != WORKFLOW
        or package.get("schema_version") != CURRENT_PACKAGE_SCHEMA_VERSION
        or package.get("grt_precompute_enabled") != "true"
        or package.get("recipe_locked") != "true"
    ):
        fail("unsupported package workflow/schema; Step1/Step2 has no legacy fallback")
    recipe = read_single(
        workspace_join(server_dir, "metadata/grt_recipe.tsv"),
        [
            "recipe_id",
            "primary_dataset",
            "support_datasets_json",
            "reads_qc_enabled",
            "donor_set_id",
            "tel_donor_set_id",
            "q0_relpath",
            "final_q_relpath",
        ],
    )
    donor_set, donor_members, stage_row = verify_donor_freeze(server_dir, recipe, verify_fragments=not step1)
    frozen_q0 = None if step1 else validate_prepared_q0(server_dir)
    sources = source_catalog(server_dir)
    all_q_rows = read_tsv(workspace_join(server_dir, "metadata/grt_q_segments.tsv"), Q_SEGMENT_FIELDS)
    q0_rows = [row for row in all_q_rows if row["q_version"] == "q0"]
    if step1:
        frozen_q0 = _step1_freeze(server_dir, stage_row, recipe, q0_rows, sources, execution_threads(args.threads))
    authorization = SourceAuthorization.load(server_dir, sources, frozen=frozen_q0)
    assignments = assignment_map(server_dir)
    if not q0_rows or not (workspace_join(server_dir, "grt/q/q0.fa")).is_file():
        fail("Step1 requires a prepared q0 mapping")
    chromosome_order, q0_paths, q0_records = load_q_paths(server_dir, "q0", q0_rows, sources)
    authorization.validate_paths(q0_paths)
    tools = {
        "nucmer": executable_identity(args.nucmer),
        "delta-filter": executable_identity(args.delta_filter),
        "show-coords": executable_identity(args.show_coords),
    }
    minimap = {**executable_identity(args.minimap2), **project_policy(server_dir)}
    # q0 occupancy is enforced by SourceAuthorization, not synthetic Step1 usage.
    initial_consumed = []
    q0_digest = frozen_q0["artifacts"]["grt/q/q0.fa"]
    run_id = stable_id(
        "grt-run",
        {
            "recipe_id": recipe["recipe_id"],
            "donor_set_id": donor_set["donor_set_id"],
            "q0_sha256": q0_digest,
            "engine_version": ENGINE_VERSION,
            "engine_sha256": ENGINE_SHA256,
            "tools": {name: command_identity(value) for name, value in {**tools, "minimap2": minimap}.items()},
        },
        24,
    )
    return {
        "server_dir": server_dir,
        "recipe": recipe,
        "donor_set": donor_set,
        "donor_members": donor_members,
        "sources": sources,
        "source_authorization": authorization,
        "assignments": assignments,
        "q0_rows": q0_rows,
        "chromosome_order": chromosome_order,
        "q0_paths": q0_paths,
        "q0_records": q0_records,
        "tools": tools,
        "minimap": minimap,
        "q0_sha256": q0_digest,
        "initial_consumed": initial_consumed,
        "run_id": run_id,
    }



def add_common_cli_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--server-dir", required=True, type=Path)
    parser.add_argument("--nucmer", default="nucmer")
    parser.add_argument("--delta-filter", dest="delta_filter", default="delta-filter")
    parser.add_argument("--show-coords", dest="show_coords", default="show-coords")
    parser.add_argument("--minimap2", default="minimap2")
    parser.add_argument("--threads", type=int, default=10)
    parser.add_argument(
        "--execution-profile", choices=sorted(EXECUTION_PROFILES),
        default=DEFAULT_EXECUTION_PROFILE,
        help="Exact execution profile: optimized (default) or baseline rollback",
    )
    parser.add_argument(
        "--repair-mode",
        choices=sorted(REPAIR_MODES),
        default=DEFAULT_REPAIR_MODE,
        help="CorrectRefill structural repair mode (default: aggressive)",
    )



def validate_common_cli_arguments(args: argparse.Namespace) -> None:
    if args.threads < 1:
        fail("threads must be a positive integer")
