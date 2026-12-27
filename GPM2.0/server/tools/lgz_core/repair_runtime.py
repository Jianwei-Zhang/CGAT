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

from itertools import chain
from .repair_common import *
from .source_intervals import SourceAuthorization
from .stage_metadata import published_repair_freeze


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
    q0_evidence = (
        row
        for row in iter_tsv(metadata / "grt_evidence_registry.tsv", EVIDENCE_FIELDS)
        if row["stage"] in {"assignment", "q0_construction"}
    )
    # q0 selection is provenance, not a repair event. Publish actual edits only;
    # there is no preceding identity stage that initializes these output tables.
    evidence_rows = chain(q0_evidence, *(r["evidence_rows"] for r in results))
    usage_rows = chain.from_iterable(r["usage_rows"] for r in results)
    events = []
    attempts = []
    stage_rows = [
        row
        for row in read_tsv(metadata / "grt_stage_status.tsv", STAGE_FIELDS)
        if row["stage"] == "donor_freeze"
    ]
    for result in results:
        q_rows.extend(result["q_rows"])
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
    if results[-1]["stage"] == "step2":
        stage_rows[-1]["checkpoint_sha256"] = seal_reconciled_baseline(server_dir)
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



def execution_context(args: argparse.Namespace, *, load_q0: bool = True) -> dict[str, object]:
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
    donor_set, donor_members, stage_row = verify_donor_freeze(server_dir, recipe, verify_fragments=False)
    sources = source_catalog(server_dir)
    all_q_rows = read_tsv(workspace_join(server_dir, "metadata/grt_q_segments.tsv"), Q_SEGMENT_FIELDS)
    q0_rows = [row for row in all_q_rows if row["q_version"] == "q0"]
    if not q0_rows:
        fail("LGZ repair requires a prepared q0 mapping")
    frozen_q0 = published_repair_freeze(
        server_dir, stage_row, recipe, q0_rows, sources, execution_threads(getattr(args, "threads", 1))
    )
    authorization = SourceAuthorization.load(server_dir, sources, frozen=frozen_q0)
    from .stage_io import load_assignment_policy

    authorization.assignment_policy = load_assignment_policy(server_dir, frozen_q0, "step1" if load_q0 else "step2", sources)
    assignments = assignment_map(server_dir)
    q0_context = {}
    if load_q0:
        order, paths, records = load_q_paths(server_dir, "q0", q0_rows, sources)
        authorization.validate_paths(paths)
        q0_context = {"chromosome_order": order, "q0_paths": paths, "q0_records": records}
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
        **q0_context,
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
    parser.add_argument("--extra-screen-cache", action="append", type=Path, default=[],
                        help="Read-only raw_mummer_screen/v1 root; repeat for additional roots")
    parser.add_argument("--extra-raw-cache", action="append", type=Path, default=[],
                        help="Read-only raw_mummer/v1 root; repeat for additional roots")
    parser.add_argument("--memory-limit-gib", type=float, help="Local job cap in GiB; cannot increase another cap")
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
    from . import memory_scope, raw_cache
    if getattr(args, 'extra_screen_cache', None):
        roots = [raw_cache.namespace_root(p.resolve(strict=True), True) for p in args.extra_screen_cache]
        os.environ['GPM_LGZ_EXTRA_RAW_MUMMER_SCREEN_CACHE'] = os.pathsep.join(map(str, [*roots, *raw_cache.extra_roots(True)]))
    if getattr(args, 'extra_raw_cache', None):
        roots = [raw_cache.namespace_root(p.resolve(strict=True), False) for p in args.extra_raw_cache]
        os.environ['GPM_LGZ_EXTRA_RAW_MUMMER_CACHE'] = os.pathsep.join(map(str, [*roots, *raw_cache.extra_roots()]))
    if getattr(args, 'memory_limit_gib', None) is not None:
        memory_scope.apply_cli_cap(args.memory_limit_gib)
    if args.threads < 1:
        fail("threads must be a positive integer")
