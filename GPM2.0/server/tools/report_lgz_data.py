"""Allow-listed LGZ projection: never forward commands, original argv, native payloads or audit events."""

from collections import Counter, defaultdict
import csv
import json
import re

from report_repair_story import capture_step1_anchors, capture_step1_evidence, output_layout, repair_stage
from report_structural_story import capture_step2_evidence, structural_stage
from report_terminal_story import terminal_scene
from report_q0_tracks import GAP_KINDS, bound_tracks, overlay_gaps, references, snapshot_tracks
from report_inventory import SHA, file_href, obj, physical
from lgz_core.q0_publication import SELECTION
from server_report_io import SCHEMA, timing_summary
from render_server_report import REPORT_PREVIEW_ROWS

STATS = ("length_bp", "sequence_count", "n50_bp", "n90_bp", "n_bp", "gap_bp", "gap_count")


def _maybe_refresh_step_evidence(root, stage, facts):
    """Opportunistically enrich step1/step2 visual evidence from sealed workspace artifacts without mutating sequences."""
    if not isinstance(facts, dict):
        return
    result = facts.get("result")
    if not isinstance(result, dict):
        return
    if stage == "step1":
        if facts.get("step1_evidence"):
            return
        try:
            ev = capture_step1_evidence(root, result)
            if ev:
                facts["step1_evidence"] = ev
            if not facts.get("step1_anchors"):
                anc = capture_step1_anchors(root, result)
                if anc:
                    facts["step1_anchors"] = anc
        except (KeyError, OSError, ValueError, TypeError):
            pass
    elif stage == "step2":
        existing = facts.get("step2_evidence") if isinstance(facts.get("step2_evidence"), dict) else {}
        events = result.get("events") if isinstance(result.get("events"), list) else []
        needs_refresh = any(
            e.get("status") in ("accepted", "superseded")
            and e.get("action") == "refill"
            and e.get("event_id") not in existing
            for e in events
            if isinstance(e, dict)
        ) or any(
            isinstance(v, dict) and "decision" not in v
            for v in existing.values()
        )
        if not needs_refresh:
            return
        try:
            ev2 = capture_step2_evidence(root, result)
            if ev2:
                merged = dict(existing)
                merged.update(ev2)
                facts["step2_evidence"] = merged
        except (KeyError, OSError, ValueError, TypeError):
            pass


def _extract_version_tracks(facts, stage_id):
    """Extract allow-listed 0-based half-open chromosome segment tracks per q-version."""
    tab = (facts.get("tables") or {}).get("q_segments")
    if not isinstance(tab, dict):
        return {}
    rows = tab.get("rows")
    if not isinstance(rows, list) or not rows:
        return {}
    grouped = defaultdict(lambda: defaultdict(list))
    for row in rows:
        if not isinstance(row, dict):
            continue
        qv = row.get("q_version")
        chrom = row.get("chr")
        if not isinstance(qv, str) or not re.fullmatch(r"q[0-4]", qv) or not safe_name(chrom):
            continue
        try:
            q_start = int(row["q_start"])
            q_end = int(row["q_end"])
        except (KeyError, TypeError, ValueError):
            continue
        if q_start < 1 or q_end < q_start:
            continue
        raw_kind = str(row.get("segment_kind") or "source")
        kind = "gap" if "gap" in raw_kind else "source"
        is_patch = "patch" in raw_kind
        if not is_patch and kind != "gap":
            ev_raw = row.get("evidence_ids_json")
            if isinstance(ev_raw, str) and ev_raw:
                try:
                    ev_ids = json.loads(ev_raw)
                except ValueError:
                    ev_ids = []
            elif isinstance(ev_raw, list):
                ev_ids = ev_raw
            else:
                ev_ids = []
            if any(
                isinstance(e, str)
                and (e.startswith("ev-step") or "refill" in e or "patch" in e or "telomere" in e)
                for e in ev_ids
            ):
                is_patch = True
        src = row.get("dataset_name")
        grouped[qv][chrom].append(
            dict(
                start=q_start - 1,
                end=q_end,
                kind=kind,
                source=src if safe_name(src) else None,
                patch=is_patch,
            )
        )
    result = {}
    for qv, by_chr in grouped.items():
        inventory = references((facts.get('sequence_versions') or {}).get(qv) or {})
        chroms = {}
        for chrom, segs in by_chr.items():
            segs.sort(key=lambda s: (s["start"], s["end"]))
            length_bp = max((s["end"] for s in segs), default=0)
            row = inventory.get(chrom)
            complete = (row and length_bp == row['length_bp'] and segs[0]['start'] == 0
                        and all(a['end'] == b['start'] for a,b in zip(segs,segs[1:])))
            if complete and row['gaps'] is not None:
                segs = overlay_gaps(segs,row['gaps'])
            gap_count = sum(1 for s in segs if s['kind'] in GAP_KINDS)
            patch_count = sum(1 for s in segs if s.get("patch"))
            chroms[chrom] = dict(
                length_bp=length_bp,
                segment_count=len(segs),
                gap_count=gap_count,
                patch_count=patch_count,
                truncated=len(segs) > REPORT_PREVIEW_ROWS,
                segments=segs[:REPORT_PREVIEW_ROWS],
            )
        result[qv] = dict(version=qv, stage_id=stage_id, chromosomes=chroms)
    return result


def counts(value, keys=None):
    return {
        k: v
        for k, v in (value or {}).items()
        if type(v) is int and v >= 0 and (keys is None and safe_name(k) or keys is not None and k in keys)
    }


def safe_name(s):
    return isinstance(s, str) and 0 < len(s) <= 255 and not any(c in s for c in "/\\\r\n\t")


def stats(value):
    if not isinstance(value, dict):
        return {}
    out = counts(value, STATS)
    if "n90_bp" not in out:
        seqs = value.get("sequences")
        if isinstance(seqs, list) and seqs:
            lens = [
                r["length_bp"]
                for r in seqs
                if isinstance(r, dict) and type(r.get("length_bp")) is int and r["length_bp"] >= 0
            ]
            if len(lens) == len(seqs):
                total = sum(lens)
                cum = 0
                n90 = 0
                for length in sorted(lens, reverse=True):
                    cum += length
                    if cum * 10 >= total * 9:
                        n90 = length
                        break
                out["n90_bp"] = n90
    return out


def _parse_provenance_entry(raw):
    if isinstance(raw, list):
        return raw[0] if raw and isinstance(raw[0], dict) else {}
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
            return parsed[0]
        if isinstance(parsed, dict):
            return parsed
    return {}


def extract_input_annotations(facts):
    """Allow-listed telomere rule & centromere reference details; never forwards raw paths."""
    snap = facts.get("annotation_library_snapshot") or {}
    snap_tel = {r.get("rule_id"): r for r in (snap.get("tel") or []) if isinstance(r, dict) and r.get("rule_id")}
    snap_cen = {r.get("cen_id"): r for r in (snap.get("cen") or []) if isinstance(r, dict) and r.get("cen_id")}

    tel_raw = facts.get("telomere_rules") or {}
    tel_rows = tel_raw.get("rows") if isinstance(tel_raw.get("rows"), list) else []
    tel_items = []
    for row in tel_rows:
        if not isinstance(row, dict):
            continue
        rid = str(row.get("rule_id") or "")
        prov = _parse_provenance_entry(row.get("provenance"))
        if not prov and rid in snap_tel:
            entries = snap_tel[rid].get("entries") or []
            if entries and isinstance(entries[0], dict):
                prov = entries[0]
        motif = str(row.get("motif") or (snap_tel.get(rid) or {}).get("motif") or "").strip().upper()
        raw_min_rep = row.get("min_repeat") if row.get("min_repeat") not in (None, "") else row.get("chromosome_min_repeat")
        try:
            min_rep = int(raw_min_rep)
        except (TypeError, ValueError):
            raw_rep = (snap_tel.get(rid) or {}).get("min_repeat")
            min_rep = int(raw_rep) if isinstance(raw_rep, int) else None
        try:
            min_tel_bp = int(row.get("min_telomere_bp"))
        except (TypeError, ValueError):
            min_tel_bp = None
        rc_val = str(row.get("reverse_complement", "true")).strip().lower()
        tel_items.append({
            "rule_id": rid,
            "id": str(prov.get("id") or rid or motif),
            "source": str(prov.get("source") or ""),
            "motif": motif,
            "min_repeat": min_rep,
            "min_telomere_bp": min_tel_bp,
            "reverse_complement": rc_val not in ("false", "0", "no"),
            "note": str(prov.get("note") or ""),
        })

    cen_raw = facts.get("centromere_reference") or {}
    cen_rows = cen_raw.get("rows") if isinstance(cen_raw.get("rows"), list) else []
    cen_items = []
    for row in cen_rows:
        if not isinstance(row, dict):
            continue
        cid = str(row.get("cen_id") or "")
        prov = _parse_provenance_entry(row.get("provenance"))
        snap_item = snap_cen.get(cid) or {}
        if not prov:
            entries = snap_item.get("entries") or []
            if entries and isinstance(entries[0], dict):
                prov = entries[0]
        raw_len = snap_item.get("length")
        length_bp = int(raw_len) if isinstance(raw_len, int) and raw_len > 0 else None
        try:
            min_len = int(row.get("min_len"))
        except (TypeError, ValueError):
            min_len = None
        min_id = str(row.get("min_identity") or "").strip()
        cen_items.append({
            "id": str(prov.get("id") or row.get("sequence_name") or cid),
            "source": str(prov.get("source") or ""),
            "chr_name": str(row.get("chr_name") or "*"),
            "length_bp": length_bp,
            "min_len": min_len,
            "min_identity": min_id,
            "note": str(prov.get("note") or ""),
        })

    return {
        "telomere_rules": dict(
            configured=tel_raw.get("available"),
            row_count=tel_raw.get("row_count", len(tel_rows)),
            items=tel_items,
        ),
        "centromere_reference": dict(
            configured=cen_raw.get("available"),
            row_count=cen_raw.get("row_count", len(cen_rows)),
            items=cen_items,
        ),
    }


def assignment_groups(table, reference_order, complete=None):
    """Preserve the complete run-bound membership; a ctg name is scoped to its assembly."""
    if not isinstance(table, dict) or table.get("available") is not True or not isinstance(table.get("rows"), list):
        return None
    preview = table["rows"]
    count = table.get("row_count", len(preview))
    if table.get("preview_only") or count != len(preview):
        if not isinstance(complete, dict):
            return None
        members = ((ds, ctg, chrom) for chrom, datasets in complete.items() for ds, names in datasets.items() for ctg in names)
    else:
        members = ((r["dataset_name"], r["seq_name"], r["assigned_chr_name"]) for r in preview)
    meta = {}
    for r in preview:
        if not isinstance(r, dict):
            continue
        key = (r.get("dataset_name"), r.get("seq_name"), r.get("assigned_chr_name"))
        info = {}
        try:
            length_val = int(r["seq_length_bp"])
            if length_val >= 0:
                info["length_bp"] = length_val
        except (KeyError, TypeError, ValueError):
            pass
        orient = str(r.get("source_orientation") or "").strip()
        if orient in ("+", "-"):
            info["orientation"] = orient
        try:
            cov = float(r["support_percent"])
            if 0 <= cov <= 100:
                info["coverage_percent"] = round(cov, 2)
        except (KeyError, TypeError, ValueError):
            pass
        if info:
            meta[key] = info
    groups = {chrom: {} for chrom in reference_order}
    owners = defaultdict(set)
    seen = 0
    for dataset, ctg, chrom in members:
        seen += 1
        if not all(safe_name(name) for name in (dataset, ctg, chrom)):
            raise ValueError("invalid assignment identifier")
        targets = owners[dataset, ctg]
        if chrom in targets:
            raise ValueError("duplicate chromosome assignment")
        targets.add(chrom)
        groups.setdefault(chrom, {}).setdefault(dataset, []).append(ctg)
    if seen != count or any(r["assigned_chr_name"] not in owners.get((r["dataset_name"], r["seq_name"]), ()) for r in preview):
        raise ValueError("assignment membership does not match the snapshot")
    return [{"chr": chrom, "member_count": sum(map(len, sources.values())),
             "sources": [{"dataset": ds, "members": [{"name": ctg, "multi": len(owners[ds, ctg]) > 1, **meta.get((ds, ctg, chrom), {})}
                                                       for ctg in names]} for ds, names in sources.items()]}
            for chrom, sources in groups.items()]


def extract_unassigned(table):
    """Allow-listed summary of contigs not assigned to any reference chromosome."""
    if not isinstance(table, dict) or table.get("available") is not True or not isinstance(table.get("rows"), list):
        return None
    rows = table["rows"]
    count = table.get("row_count", len(rows))
    if type(count) is not int or count < 0:
        count = len(rows)
    items = []
    for r in rows[:REPORT_PREVIEW_ROWS]:
        if not isinstance(r, dict):
            continue
        ds = r.get("dataset_name")
        seq = r.get("sequence") or r.get("seq_name")
        if not safe_name(ds) or not safe_name(seq):
            continue
        entry = {"dataset": ds, "name": seq}
        if type(r.get("length_bp")) is int and r["length_bp"] >= 0:
            entry["length_bp"] = r["length_bp"]
        if isinstance(r.get("reason"), str) and r["reason"].strip():
            entry["reason"] = r["reason"].strip()
        items.append(entry)
    return {"count": count, "truncated": count > len(items), "items": items}


def recorded_coverage(package):
    rows = package.get("rows", []) if isinstance(package, dict) else []
    if len(rows) == 1 and isinstance(rows[0], dict):
        try:
            value = float(rows[0]["chr_assignment_min_coverage_percent"])
        except (KeyError, ValueError, TypeError):
            return None
        if 0 <= value <= 100:
            return value
    return None


def chromosome_rows(final):
    annotations = final.get("annotations", {})
    tel, cen = defaultdict(dict), defaultdict(list)
    for r in annotations.get("telomere", {}).get("terminal_rows", []):
        if safe_name(r.get("terminal")) and safe_name(r.get("final_status")):
            tel[r["chr"]][r["terminal"]] = r["final_status"]
    for r in annotations.get("centromere", {}).get("markers", []):
        cen[r["chr"]].append(counts(r, ("q4_start", "q4_end")))
    final_stats = final.get("sequence_versions", {}).get(final.get("final_q_version", "q4")) or {}
    seqs = {r["sequence"]: r for r in final_stats.get("sequences", [])}
    rows = []
    for r in final.get("final_path", {}).get("chromosomes", []):
        name = r["chr"]
        start = 0
        sources = Counter()
        kinds = Counter()
        segments = []
        if not safe_name(name):
            raise ValueError("invalid chromosome")
        for seg in r.get("segments", []):
            length = seg["length"]
            kind = seg.get("kind", "source")
            source = (seg.get("source") or {}).get("dataset")
            if type(length) != int or length < 0 or not safe_name(kind):
                raise ValueError("invalid segment")
            if safe_name(source):
                sources[source] += length
            kinds[kind] += 1
            if len(segments) < REPORT_PREVIEW_ROWS:
                segments.append(
                    dict(
                        start=start,
                        end=start + length,
                        kind=kind,
                        source=source if safe_name(source) else None,
                        patch=bool(seg.get("event_id")),
                    )
                )
            start += length
        rows.append(
            dict(
                chromosome=name,
                length_bp=r.get("q4_length", start),
                segment_count=sum(kinds.values()),
                segments=segments,
                segment_kinds=dict(kinds),
                source_bp=dict(sources),
                telomeres=tel[name],
                centromere_marker_count=len(cen[name]),
                centromere_markers=cen[name][:REPORT_PREVIEW_ROWS],
                remaining_gap_count=seqs.get(name, {}).get("gap_count"),
            )
        )
    return rows


_LGZ_PRODUCER_UNITS = frozenset({
    "grt_prepare", "lgz_prepare", "backbone_q0",
    "grt_step1", "grt_step2", "grt_step3", "grt_step12", "backbone_baseline",
})
_DOWNSTREAM_ONLY_UNITS = frozenset({
    "finalize_evidence", "refinement", "telomere_refinement", "package_full", "package_light",
})


def _collect_report_dir(layout, base, *, recover_gap_positions=False):
    root = layout.root
    errors = []
    reference_order = []
    ref_tracks = {}
    meta = {
        "records": [],
        "stage_files": [],
        "final_summary_loaded": False,
        "final_available": False,
        "final_q_version": None,
    }
    out = dict(
        status=None,
        run_id=None,
        ended_at=None,
        href=file_href(root, base + "/report.html"),
        diagnostics=errors,
        inputs={"reference": [], "assemblies": [], "typed_reads": [], "annotations": {}},
        assignment={"min_coverage_percent": None, "groups": None},
        funnel={},
        q0={},
        q0_scene=None,
        step1_scene=None,
        step2_scene=None,
        terminal_scene=None,
        stage_paths={},
        sequence_versions={},
        version_tracks={},
        stage_events={},
        outcome={},
        chromosomes=[],
        timing=timing_summary(layout, []),
    )

    def load(rel, run_id=None):
        value = obj(root, base + "/" + rel)
        if (
            value.get("schema_version") != SCHEMA
            or not safe_name(value.get("run_id"))
            or run_id
            and value["run_id"] != run_id
        ):
            raise ValueError("schema_or_run_mismatch")
        return value

    failures = (ValueError, TypeError, OSError, KeyError, AttributeError, IndexError)
    try:
        m = load("manifest.json")
        if not safe_name(m.get("status")) or not isinstance(m.get("errors", []), list):
            raise ValueError("invalid manifest")
        run = m["run_id"]
        out.update(status=m["status"], run_id=run, ended_at=m.get("ended_at"))
    except failures:
        errors.append("manifest.json: missing_or_invalid")
        return out, meta
    input_facts: dict = {}
    try:
        inp = load("inputs.json", run)
        f = inp["facts"]
        if isinstance(f, dict):
            input_facts = f
        datasets = f.get("datasets", [])
        primary_ds = str((f.get("parameters") or {}).get("grt_primary_dataset") or "").strip()
        for d in datasets:
            if not safe_name(d["name"]) or not safe_name(d["role"]):
                raise ValueError("invalid dataset")
            role = d["role"]
            if role == "reference":
                out["inputs"]["reference"].append(dict(name=d["name"], role="reference", stats=stats(d.get("stats"))))
            else:
                if role == "assembly_candidate":
                    is_primary = (d["name"] == primary_ds) if primary_ds else (len(out["inputs"]["assemblies"]) == 0)
                    role = "primary" if is_primary else "support"
                out["inputs"]["assemblies"].append(dict(name=d["name"], role=role, stats=stats(d.get("stats"))))
            if d["role"] == "reference":
                try:
                    ref_tracks.update(references(d.get("stats") or {}))
                except failures:
                    errors.append("reference: invalid_track_statistics")
                reference_order.extend(row["sequence"] for row in (d.get("stats") or {}).get("sequences", [])
                                       if isinstance(row, dict) and safe_name(row.get("sequence")))
        out["assignment"]["min_coverage_percent"] = recorded_coverage(f.get("package"))
        typed = f.get("typed_reads")
        if typed is None:
            groups = Counter(
                s["option"][2:]
                for s in inp.get("sources", [])
                if s.get("option") in ("--ont", "--hifi", "--reads")
            )
            typed = [dict(technology=k, file_count=v) for k, v in groups.items()]
        out["inputs"]["typed_reads"] = [
            dict(technology=r["technology"], file_count=r["file_count"])
            for r in typed
            if r.get("technology") in ("ont", "hifi", "reads") and type(r.get("file_count")) is int
        ]
        out["inputs"]["annotations"] = extract_input_annotations(f)
        assemblies = out["inputs"]["assemblies"]
        ns = [a["stats"].get("sequence_count") for a in assemblies]
        out["funnel"]["input_contigs"] = sum(ns) if ns and None not in ns else None
    except failures:
        errors.append("inputs.json: missing_or_invalid")
    records = []
    aligned = {}
    q0 = {}
    donor_summary = {}
    q0_stats = {}
    q0_table = None

    recovered = {}

    def versions(facts):
        nonlocal q0_stats
        for k, v in facts.get("sequence_versions", {}).items():
            if re.fullmatch(r"q[0-4]", k) and v:
                if recover_gap_positions and any(r.get('gap_count') and 'gap_intervals' not in r for r in v.get('sequences', ())):
                    from server_report_io import fasta_stats
                    sha = v.get('sha256')
                    if sha not in recovered:
                        path = physical(root, layout.relative(f'grt/q/{k}.fa'))
                        if path.is_file():
                            full = fasta_stats(path, gap_positions=True)
                            if full['sha256'] != sha:
                                raise ValueError('stage FASTA differs from historical report')
                            recovered[sha] = full
                    if sha in recovered:
                        v = facts['sequence_versions'][k] = recovered[sha]
                out["sequence_versions"][k] = stats(v)
                if v.get('sha256') and any('gap_intervals' in row for row in v.get('sequences', ())):
                    out.setdefault('gap_inventory', {})[v['sha256']] = references(v)
                if k == "q0":
                    q0_stats = v

    try:
        units = m["steps"]
        directory = physical(root, base + "/steps")
        stages = [str(p.relative_to(directory.parent)) for p in sorted(directory.glob("grt-*.json"))]
        if not isinstance(units, list) or len(set(units)) != len(units):
            raise ValueError("invalid units")
    except failures:
        units, stages = [], []
        errors.append("steps: invalid_list")
    unit_names = set(units)
    meta["stage_files"] = list(stages)
    for rel in [*units, *stages]:
        try:
            if not re.fullmatch(r"steps/(?:\d+|grt-[\w-]+)\.json", rel):
                raise ValueError("invalid path")
            rec = load(rel, run)
            unit = rec["stage_id"]
            facts = rec.get("facts", {})
            summ = facts.get("summary", {})
            if not safe_name(unit):
                raise ValueError("invalid unit")
            if rel in unit_names:
                if not isinstance(rec.get("runtime", {}), dict) or not safe_name(rec.get("status")):
                    raise ValueError("invalid execution")
                records.append(
                    {
                        k: rec[k]
                        for k in (
                            "stage_id",
                            "status",
                            "runtime",
                            "execution",
                            "not_executed_reason",
                            "failure_reason",
                        )
                        if k in rec
                    }
                )
            is_reused_upstream = (
                rec.get("status") == "skipped"
                and rec.get("not_executed_reason") == "upstream_of_breakpoint"
                and bool(rec.get("facts_source_run_id"))
                and isinstance(facts, dict)
            )
            if rec.get("status") != "success" and not is_reused_upstream:
                continue
            versions(facts)
            if unit in ("step1", "step2", "step3") and rel in stages:
                version = {"step1":"q1", "step2":"q2", "step3":"q3"}[unit]
                try:
                    path = output_layout(facts, version)
                    if path:
                        out["stage_paths"][version] = path
                except failures:
                    errors.append(f"{unit}: incomplete_output_path")
            if unit == "step3" and rel in stages:
                try:
                    tel_rules = (out["inputs"].get("annotations") or {}).get("telomere_rules", {}).get("items") or []
                    out["terminal_scene"] = terminal_scene(facts, tel_rules=tel_rules)
                except failures:
                    errors.append("step3: invalid_terminal_evidence")
            if unit == "step2" and rel in stages:
                try:
                    _maybe_refresh_step_evidence(root, "step2", facts)
                    out["step2_scene"] = structural_stage(facts)
                except failures:
                    errors.append("step2: invalid_structural_evidence")
            if unit == "step1" and rel in stages:
                try:
                    _maybe_refresh_step_evidence(root, "step1", facts)
                    out["step1_scene"] = repair_stage(facts)
                except failures:
                    errors.append("step1: invalid_event_coordinates")
            extracted_tracks = _extract_version_tracks(facts, unit)
            if extracted_tracks:
                out["version_tracks"].update(extracted_tracks)
            if unit.startswith("ref:") and type(summ.get("aligned_query_count")) is int:
                aligned[unit[4:]] = summ["aligned_query_count"]
            if unit == "assign" and facts.get("tables", {}).get("assignments", {}).get("available") is not False:
                out["funnel"].update(counts(summ, ("assigned_unique_contigs", "unassigned_contigs")))
                out["assignment"]["groups"] = assignment_groups(
                    facts.get("tables", {}).get("assignments"), reference_order, facts.get("assignment_members"))
                unassigned_info = extract_unassigned(facts.get("tables", {}).get("unassigned"))
                if unassigned_info is not None:
                    out["assignment"]["unassigned"] = unassigned_info
            if q0_table is None and unit in ("grt_prepare", "lgz_prepare", "backbone_q0"):
                q0_table = facts.get("tables", {}).get("q_segments")
            q0 = facts.get("q0_construction") or q0
            for key in ("donor_sets", "donor_members"):
                tab = facts.get("tables", {}).get(key, {})
                if tab.get("available"):
                    donor_summary[key] = tab.get("row_count", len(tab.get("rows", [])))
            if rel in stages:
                out["stage_events"][unit] = {
                    "event_count": summ.get("event_count"),
                    "by_status": counts(summ.get("by_status")),
                    "by_action": counts(summ.get("by_action")),
                }
        except failures:
            errors.append(
                (rel if isinstance(rel, str) and re.fullmatch(r"steps/[\w-]+\.json", rel) else "steps")
                + ": missing_or_invalid"
            )
    meta["records"] = list(records)
    if out["assignment"]["groups"] is None and any(
        r.get("stage_id") == "assign"
        and (
            (r.get("status") == "skipped" and r.get("not_executed_reason") == "upstream_of_breakpoint")
            or (r.get("status") == "success" and r.get("execution") == "cache_reused")
        )
        for r in records
    ):
        try:
            assign_tsv = physical(root, layout.relative("metadata/chr_assignments.tsv"))
            if assign_tsv.is_file():
                from server_report_collect import collect_assignment
                assign_facts = collect_assignment(root, input_facts)
                assign_tab = assign_facts.get("tables", {}).get("assignments", {})
                if assign_tab.get("available") is not False:
                    out["funnel"].update(counts(assign_facts.get("summary", {}), ("assigned_unique_contigs", "unassigned_contigs")))
                    out["assignment"]["groups"] = assignment_groups(
                        assign_tab, reference_order, assign_facts.get("assignment_members")
                    )
                    unassigned_info = extract_unassigned(assign_facts.get("tables", {}).get("unassigned"))
                    if unassigned_info is not None:
                        out["assignment"]["unassigned"] = unassigned_info
        except failures:
            pass
    out["timing"] = timing_summary(layout, records)
    out["donor_freeze"] = donor_summary
    out["failure_reasons"] = [
        "See LGZ process report" if not isinstance(msg, str) or "/" in msg or "\\" in msg else msg[:500]
        for msg in m.get("errors", [])[:10]
    ]
    out["funnel"]["reference_aligned_contigs"] = (
        sum(aligned.values())
        if aligned and set(aligned) == {d["name"] for d in out["inputs"]["assemblies"]}
        else None
    )
    try:
        final = load("final_summary.json", run)
        meta["final_summary_loaded"] = True
        meta["final_available"] = bool(final.get("available"))
        meta["final_q_version"] = final.get("final_q_version")
        versions(final)
        out["final_fasta_sha256"] = (final.get("sequence_versions", {}).get(final.get("final_q_version")) or {}).get("sha256")
        q0 = final.get("q0_construction") or q0
        out["chromosomes"] = chromosome_rows(final)
        out["outcome"] = counts(final.get("outcome_summary"))
        for k in ("process_summary", "final_event_summary"):
            ev = final.get(k) or {}
            out[k] = dict(
                event_count=ev.get("event_count"),
                by_status=counts(ev.get("by_status")),
                by_action=counts(ev.get("by_action")),
            )
    except failures:
        errors.append("final_summary.json: missing_or_invalid")
    try:
        selection_sha = q0.get("source_sha256")
        if q0.get("source") == SELECTION and isinstance(selection_sha, str) and SHA.fullmatch(selection_sha):
            out["q0_selection_sha256"] = selection_sha
        out["q0"] = counts(q0.get("summary"))
        sources = defaultdict(int)
        tab = q0.get("tables", {}).get("q0_source_composition", {})
        for row in tab.get("rows", []):
            if safe_name(row.get("dataset_name")):
                sources[row["dataset_name"]] += row["source_bp"]
        out["q0"].update(
            source_bp=counts(q0.get("source_bp_by_dataset", sources)),
            source_rows_truncated="source_bp_by_dataset" not in q0 and bool(tab.get("preview_only")),
        )
    except failures:
        errors.append("q0: invalid_summary")
    try:
        out["q0_scene"] = bound_tracks(layout, q0, ref_tracks, q0_stats)
        if out["q0_scene"] is None:
            out["q0_scene"] = snapshot_tracks(q0_table, ref_tracks, q0_stats)
        if out["q0_scene"] is not None:
            out["q0_scene_sha256"] = q0_stats.get("sha256")
    except failures:
        errors.append("q0 selection: missing_or_invalid_tracks")
    out["reference_tracks"] = ref_tracks
    return out, meta


def _is_reduced_downstream_report(out, meta):
    """Return True iff the current report is a downstream-only continuation missing LGZ snapshot data.

    Never returns True after an LGZ/upstream failure, interruption, or tampered final_summary.
    Allows post-LGZ downstream partial failures (e.g., a refinement tool failed while all LGZ
    units were skipped upstream of the breakpoint or reused from cache).
    """
    status = out.get("status")
    if status not in ("success", "failed"):
        return False
    if not meta.get("final_summary_loaded"):
        return False
    if meta.get("final_available") or out.get("chromosomes") or meta.get("stage_files"):
        return False
    sv = out.get("sequence_versions") or {}
    final_q = meta.get("final_q_version") or "q3"
    if final_q in sv or "q3" in sv or "q4" in sv:
        return False
    records = meta.get("records") or []
    if not records:
        return False
    upstream_recs = [r for r in records if r.get("stage_id") not in _DOWNSTREAM_ONLY_UNITS]
    downstream_recs = [r for r in records if r.get("stage_id") in _DOWNSTREAM_ONLY_UNITS]
    if not downstream_recs:
        return False
    for r in upstream_recs:
        is_bp_skipped = (
            r.get("status") == "skipped"
            and r.get("not_executed_reason") == "upstream_of_breakpoint"
        )
        is_cached_reuse = (
            r.get("status") == "success"
            and r.get("execution") in ("cache_reused", "frozen_original_lgz")
        )
        if not (is_bp_skipped or is_cached_reuse):
            return False
    if status == "failed":
        return any(r.get("status") == "failed" for r in downstream_recs)
    return True


def _select_historical_lgz_report(layout):
    """Locate the newest archived LGZ report cryptographically matching current published workspace proofs."""
    try:
        from server_report_collect import lgz_snapshot_matches_workspace
    except ModuleNotFoundError:
        from .server_report_collect import lgz_snapshot_matches_workspace

    root = layout.root
    history_rel = layout.relative(".report_history")
    try:
        history_dir = physical(root, history_rel)
    except (OSError, ValueError):
        return None
    if not history_dir.is_dir() or history_dir.is_symlink():
        return None

    ranked = []
    for entry in history_dir.iterdir():
        if entry.is_symlink() or not entry.is_dir() or not safe_name(entry.name):
            continue
        rel = f"{history_rel}/{entry.name}"
        try:
            manifest = obj(root, rel + "/manifest.json")
            if manifest.get("schema_version") != SCHEMA or not safe_name(manifest.get("run_id")):
                continue
            run_id = manifest["run_id"]
            final = obj(root, rel + "/final_summary.json")
            if final.get("schema_version") != SCHEMA or final.get("run_id") != run_id:
                continue
        except (OSError, ValueError, TypeError, KeyError):
            continue
        if not lgz_snapshot_matches_workspace(root, final, layout=layout):
            continue
        has_stage_files = False
        try:
            steps_dir = physical(root, rel + "/steps")
            has_stage_files = steps_dir.is_dir() and any(steps_dir.glob("grt-*.json"))
        except (OSError, ValueError):
            has_stage_files = False
        stamp = str(manifest.get("ended_at") or manifest.get("started_at") or "")
        ranked.append((1 if has_stage_files else 0, stamp, entry.name, rel))
    if not ranked:
        return None
    ranked.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return ranked[0][3]


def _merge_recovered_lgz(out, hist):
    """Merge verified historical LGZ scientific projection while keeping the current run identity and timing."""
    if safe_name(hist.get("run_id")):
        out["snapshot_source_run_id"] = hist["run_id"]
    for key in (
        "assignment",
        "funnel",
        "q0",
        "q0_scene",
        "q0_scene_sha256",
        "q0_selection_sha256",
        "step1_scene",
        "step2_scene",
        "terminal_scene",
        "stage_paths",
        "sequence_versions",
        "version_tracks",
        "stage_events",
        "outcome",
        "chromosomes",
        "donor_freeze",
        "final_fasta_sha256",
        "process_summary",
        "final_event_summary",
        "gap_inventory",
    ):
        if key in hist and (hist[key] or key not in out):
            out[key] = hist[key]
    if not out.get("reference_tracks") and hist.get("reference_tracks"):
        out["reference_tracks"] = hist["reference_tracks"]
    cur_inputs = out.get("inputs") or {}
    hist_inputs = hist.get("inputs") or {}
    for ikey in ("reference", "assemblies", "typed_reads", "annotations"):
        if not cur_inputs.get(ikey) and hist_inputs.get(ikey):
            cur_inputs[ikey] = hist_inputs[ikey]
    return out


def _stats_from_version_track(track_block):
    chroms = (track_block or {}).get("chromosomes") or {}
    if not chroms:
        return {}
    lengths = []
    gap_count = 0
    gap_bp = 0
    for rec in chroms.values():
        length = int(rec.get("length_bp") or 0)
        lengths.append(length)
        gap_count += int(rec.get("gap_count") or 0)
        for seg in rec.get("segments") or []:
            if seg.get("kind") in GAP_KINDS:
                gap_bp += max(0, int(seg.get("end") or 0) - int(seg.get("start") or 0))
    total = sum(lengths)
    ordered = sorted(lengths, reverse=True)
    n50 = n90 = 0
    cum = 0
    for length in ordered:
        cum += length
        if not n50 and cum * 2 >= total:
            n50 = length
        if not n90 and cum * 10 >= total * 9:
            n90 = length
            break
    return {
        "length_bp": total,
        "sequence_count": len(lengths),
        "n50_bp": n50,
        "n90_bp": n90,
        "gap_count": gap_count,
        "gap_bp": gap_bp,
    }


def _recover_from_published_lgz_metadata(layout, out):
    """Fallback when no historical report exists: recover LGZ stages from committed workspace metadata without opening FASTAs."""
    try:
        from server_report_collect import has_committed_lgz_completion, read_cached_sequence_stats
    except ModuleNotFoundError:
        from .server_report_collect import has_committed_lgz_completion, read_cached_sequence_stats

    root = layout.root
    if not has_committed_lgz_completion(root, layout=layout):
        return out
    try:
        fp = obj(root, layout.relative("metadata/grt_final_path.json"))
    except (OSError, ValueError):
        return out
    if not isinstance(fp, dict) or not fp.get("chromosomes"):
        return out

    final_q = "q3" if str(fp.get("q4_relpath") or "").endswith("q3.fa") else "q4"

    # Collect SHA expectations from committed checkpoints / baseline publication (JSON only).
    expected_shas = {}
    if layout.version == 2:
        try:
            baseline = obj(root, ".runtime/refinement/lgz_baseline.json")
            if baseline.get("schema") == "cgat.lgz-baseline-publication" and baseline.get("state") == "committed":
                asm_sha = (baseline.get("binding") or {}).get("assembly_sha256")
                if isinstance(asm_sha, str) and asm_sha:
                    expected_shas[final_q] = asm_sha
        except (OSError, ValueError):
            pass
    for ck_name, qv in (
        ("donor_freeze", "q0"),
        ("step1", "q1"),
        ("step2", "q2"),
        ("step3", "q3"),
        ("backbone_baseline", "q3"),
        ("step4_telomere", "q4"),
        ("finalize", final_q),
    ):
        try:
            ck = obj(root, layout.relative(f"grt/checkpoints/{ck_name}.json"))
        except (OSError, ValueError):
            continue
        if ck.get("status") not in (None, "success"):
            continue
        hashes = ck.get("output_hashes") or {}
        q_logical = f"grt/q/{qv}.fa"
        sha = hashes.get(layout.relative(q_logical)) or hashes.get(q_logical)
        if isinstance(sha, str) and sha and qv not in expected_shas:
            expected_shas[qv] = sha

    raw_sv = {}
    for qv in ("q0", "q1", "q2", "q3", "q4"):
        cached = read_cached_sequence_stats(root, f"grt/q/{qv}.fa", expected_shas.get(qv), layout=layout)
        if cached:
            raw_sv[qv] = cached
            out["sequence_versions"][qv] = stats(cached)
            if cached.get("sha256") and any("gap_intervals" in r for r in cached.get("sequences", ())):
                out.setdefault("gap_inventory", {})[cached["sha256"]] = references(cached)
    if final_q in expected_shas:
        out["final_fasta_sha256"] = expected_shas[final_q]
    elif final_q in raw_sv and raw_sv[final_q].get("sha256"):
        out["final_fasta_sha256"] = raw_sv[final_q]["sha256"]

    q_rows = []
    try:
        q_seg_path = physical(root, layout.relative("metadata/grt_q_segments.tsv"))
        if q_seg_path.is_file():
            with q_seg_path.open(encoding="utf-8", newline="") as handle:
                q_rows = list(csv.DictReader(handle, delimiter="\t"))
    except (OSError, ValueError):
        q_rows = []
    if q_rows:
        extracted = _extract_version_tracks(
            {"tables": {"q_segments": {"rows": q_rows}}, "sequence_versions": raw_sv},
            "recovered",
        )
        if extracted:
            out["version_tracks"].update(extracted)
            for qv, block in extracted.items():
                if qv not in out["sequence_versions"]:
                    derived = _stats_from_version_track(block)
                    if derived:
                        out["sequence_versions"][qv] = derived
        if out.get("q0_scene") is None:
            try:
                out["q0_scene"] = snapshot_tracks(
                    {"available": True, "rows": q_rows},
                    out.get("reference_tracks") or {},
                    raw_sv.get("q0") or {},
                )
            except (ValueError, TypeError, KeyError):
                pass

    terminal_rows = []
    for stage_dir in ("step3", "step4_telomere"):
        try:
            res = obj(root, layout.relative(f"grt/evidence/{stage_dir}/result.json"))
            if isinstance(res.get("terminal_rows"), list) and res["terminal_rows"]:
                terminal_rows = res["terminal_rows"]
                break
        except (OSError, ValueError):
            continue
    final_stub = {
        "final_path": fp,
        "final_q_version": final_q,
        "sequence_versions": raw_sv,
        "annotations": {"telomere": {"terminal_rows": terminal_rows}, "centromere": {"markers": []}},
    }
    try:
        out["chromosomes"] = chromosome_rows(final_stub)
    except (ValueError, TypeError, KeyError):
        pass
    if final_q not in out["sequence_versions"] and out["chromosomes"]:
        lengths = [int(c.get("length_bp") or 0) for c in out["chromosomes"]]
        gap_cnt = sum(
            c["remaining_gap_count"] if isinstance(c.get("remaining_gap_count"), int)
            else sum(1 for s in c.get("segments") or [] if s.get("kind") in GAP_KINDS)
            for c in out["chromosomes"]
        )
        gap_bp = sum(
            max(0, int(s.get("end") or 0) - int(s.get("start") or 0))
            for c in out["chromosomes"]
            for s in c.get("segments") or []
            if s.get("kind") in GAP_KINDS
        )
        total = sum(lengths)
        ordered = sorted(lengths, reverse=True)
        n50 = n90 = cum = 0
        for length in ordered:
            cum += length
            if not n50 and cum * 2 >= total:
                n50 = length
            if not n90 and cum * 10 >= total * 9:
                n90 = length
                break
        out["sequence_versions"][final_q] = {
            "length_bp": total,
            "sequence_count": len(lengths),
            "n50_bp": n50,
            "n90_bp": n90,
            "gap_count": gap_cnt,
            "gap_bp": gap_bp,
        }
    return out


def collect(layout, *, recover_gap_positions=False):
    out, meta = _collect_report_dir(
        layout, layout.relative("report"), recover_gap_positions=recover_gap_positions
    )
    if _is_reduced_downstream_report(out, meta):
        hist_rel = _select_historical_lgz_report(layout)
        if hist_rel:
            hist_out, _ = _collect_report_dir(
                layout, hist_rel, recover_gap_positions=recover_gap_positions
            )
            _merge_recovered_lgz(out, hist_out)
        else:
            _recover_from_published_lgz_metadata(layout, out)
    return out
