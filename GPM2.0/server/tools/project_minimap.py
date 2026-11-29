"""One frozen seed-frequency policy for CGAT-managed minimap2 mappings."""
import csv

try:
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from .workspace_layout import workspace_join


def _fraction(value):
    try:
        from long_cigar_recovery.minimap_options import seed_fraction
    except ModuleNotFoundError:
        from .long_cigar_recovery.minimap_options import seed_fraction
    return seed_fraction(value)


def from_options(options):
    # Before the project scope existed, even an explicit -f was reference-only.
    if options.get("minimap_filter_scope") != "project":
        return {}
    return {"minimap_filter": _fraction(options["minimap_filter"])}


def project_policy(root):
    path = workspace_join(root, "metadata/prepare_options.tsv")
    if not path.is_file():
        return {}
    with path.open(encoding="utf-8", newline="") as stream:
        return from_options({r["key"]: r["value"] for r in csv.DictReader(stream, delimiter="\t")})


def mapping_flags(recipe):
    return ["-f", _fraction(recipe["minimap_filter"])] if "minimap_filter" in recipe else []
