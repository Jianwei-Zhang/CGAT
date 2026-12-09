//! Schema 6/7 have two independent axes. Bind both before mutating a workspace.
use super::*;
use anyhow::ensure;
use serde_json::json;

const ENTRY: &str = "metadata/backbone_entry.json";
const COMPARISON: &str = "metadata/backbone_comparison.json";
pub(super) const ORIGIN: [&str; 3] = ["backbone_entry", "backbone_mode", "reference_mode"];
const POLICY: &str = "user_backbone_structural_n100_v1";

pub(super) fn same_entry_ref(a: Option<&Value>, b: Option<&Value>) -> bool {
    match (a, b) {
        (None, None) => true,
        (Some(x), Some(y)) => match (x.get("relpath"), y.get("relpath")) {
            (Some(rx), Some(ry)) => rx == ry,
            _ => x == y,
        },
        _ => false,
    }
}
pub(super) fn same_origin(a: &Value, b: &Value) -> bool {
    same_entry_ref(a.get("backbone_entry"), b.get("backbone_entry"))
        && a.get("backbone_mode") == b.get("backbone_mode")
        && a.get("reference_mode") == b.get("reference_mode")
}

fn bound(root: &Path, seal: &Value, rel: &str) -> Result<Value> {
    ensure!(
        seal["relpath"] == rel,
        "incorrect backbone sidecar path: {rel}"
    );
    let bytes = fs::read(required_bundle_file(root, rel, rel)?)?;
    Ok(serde_json::from_slice(&bytes)?)
}
fn array(v: &Value) -> Result<&Vec<Value>> {
    v.as_array().context("expected backbone array")
}
fn text(v: &Value) -> Result<&str> {
    v.as_str()
        .filter(|s| !s.is_empty())
        .context("expected backbone string")
}
fn number(v: &Value) -> Result<u64> {
    v.as_u64().context("expected backbone unsigned integer")
}
fn axis_pairs(v: &Value) -> Result<Vec<(&str, u64)>> {
    let mut pairs = Vec::new();
    let mut seen = HashSet::new();
    for r in array(v)? {
        let id = text(&r["id"])?;
        let n = number(&r["length"])?;
        ensure!(
            n > 0 && seen.insert(id),
            "duplicate or empty backbone record"
        );
        pairs.push((id, n));
    }
    ensure!(!pairs.is_empty(), "empty backbone axis");
    Ok(pairs)
}
fn records(v: &Value) -> Result<HashMap<&str, u64>> {
    Ok(axis_pairs(v)?.into_iter().collect())
}
fn validate_view(v: &Value, query: &Value, target: &Value, self_axis: bool) -> Result<()> {
    let q_pairs = axis_pairs(query)?;
    let t_pairs = axis_pairs(target)?;
    let v_pairs = axis_pairs(&v["query_records"])?;
    let q: HashMap<&str, u64> = q_pairs.iter().copied().collect();
    let t: HashMap<&str, u64> = t_pairs.iter().copied().collect();
    ensure!(
        v["coordinate_system"] == "paf_0_based_half_open" && v_pairs == q_pairs,
        "backbone comparison view axes differ"
    );
    let bins = array(&v["blocks"])?;
    let total = number(&v["total_blocks"])?;
    if self_axis && q_pairs == t_pairs {
        ensure!(
            v["status"] == "identity_by_construction"
                && bins.is_empty()
                && total == 0
                && v["aggregated"] == false,
            "invalid self identity"
        );
        return Ok(());
    }
    ensure!(
        v["status"] == if total > 0 { "measured" } else { "no_hits" }
            && v["limit"] == 2000
            && v["aggregation"] == "equal_population_longest_first_tie"
            && bins.len() as u64 == total.min(2000)
            && v["aggregated"] == (total > 2000),
        "incorrect measured comparison status"
    );
    let mut count = 0u64;
    for bin in bins {
        let r = &bin["representative"];
        let n = number(&bin["count"])?;
        let l = number(&bin["aligned_bp"])?;
        ensure!(
            n > 0
                && number(&bin["matches"])? <= l
                && number(&r["block_bp"])? <= l
                && matches!(text(&r["strand"])?, "+" | "-")
                && number(&r["mapq"])? <= 255,
            "invalid comparison bin"
        );
        for (map, id, a, b) in [
            (&q, "query", "start0", "end0"),
            (&t, "target", "target_start0", "target_end0"),
        ] {
            let end = number(&r[b])?;
            ensure!(
                number(&r[a])? < end && map.get(text(&r[id])?).is_some_and(|len| end <= *len),
                "comparison block outside axis"
            );
        }
        count = count.checked_add(n).context("comparison count overflow")?;
    }
    ensure!(count == total, "comparison bin counts differ");
    Ok(())
}
pub(super) fn validate(
    root: &Path,
    app: &Value,
    path: &Value,
    tables: &HashMap<&'static str, TsvTable>,
    cancel: &mut dyn FnMut() -> bool,
) -> Result<Option<Value>> {
    let schema = text(&app["schema_version"])?;
    if !matches!(schema, "6" | "7") {
        ensure!(
            ORIGIN
                .iter()
                .all(|k| app.get(*k).is_none() && path.get(*k).is_none())
                && path.get("backbone_admission").is_none()
                && app.get("backbone_comparison").is_none()
                && !root.join(ENTRY).exists()
                && !root.join(COMPARISON).exists(),
            "legacy delivery carries a user backbone origin"
        );
        return Ok(None);
    }
    let e = bound(root, &app["backbone_entry"], ENTRY)?;
    let c = bound(root, &app["backbone_comparison"], COMPARISON)?;
    let origin = if schema == "7" {
        &path["backbone_admission"]
    } else {
        path
    };
    ensure!(
        same_origin(app, origin)
            && app["reference_mode"] == e["reference_mode"]
            && c["reference_mode"] == e["reference_mode"]
            && app["backbone_mode"] == "user_supplied"
            && e["backbone_mode"] == app["backbone_mode"]
            && e["schema"] == "cgat.backbone-entry.v1"
            && c["schema"] == "cgat.backbone-comparison.v1"
            && e["gap_policy"] == POLICY,
        "invalid backbone entry origin"
    );
    if schema == "7" {
        ensure!(
            origin["policy"] == POLICY
                && read_json(root, "metadata/refinement/provenance.json")?["backbone_admission"]
                    == *origin,
            "refined backbone admission mismatch"
        );
    }
    let initial = &e["records"];
    let axis = records(initial)?;
    let target = &c["target_records"];
    let self_axis = match text(&e["reference_mode"])? {
        "self_backbone" => true,
        "external" => false,
        _ => bail!("invalid backbone comparison mode"),
    };
    ensure!(
        e["working_axis"]["role"] == "initial_backbone"
            && e["working_axis"]["dataset"] == "cgat_backbone"
            && e["comparison"]["role"]
                == if self_axis {
                    "initial_backbone"
                } else {
                    "external"
                }
            && (!self_axis || axis_pairs(initial)? == axis_pairs(target)?),
        "incorrect backbone role or axis"
    );
    text(&e["comparison"]["label"])?;
    let recipe = one_row(tables, "metadata/grt_recipe.tsv")?;
    let donors = array(&e["donor_datasets"])?;
    // Refinement appends only newly accepted source datasets; these are not LGZ donors.
    let mut support = donors.clone();
    if schema == "7" {
        let manifest = read_json(root, "metadata/refinement/manifest.json")?;
        let added: std::collections::BTreeSet<_> = array(&manifest["sources"])?
            .iter()
            .filter(|s| s["origin"] != "lgz")
            .map(|s| text(&s["dataset"]))
            .collect::<Result<_>>()?;
        support.extend(added.into_iter().map(Value::from));
    }
    ensure!(
        field(recipe, "primary_dataset")? == "cgat_backbone"
            && json!(support)
                == serde_json::from_str::<Value>(field(recipe, "support_datasets_json")?)?
            && ((e["entry_mode"] == "C" && e["repair_execution"] == "direct" && donors.is_empty())
                || (e["entry_mode"] == "B"
                    && e["repair_execution"] == "donor_lgz"
                    && !donors.is_empty())),
        "backbone recipe mismatch"
    );
    let order: Vec<_> = array(initial)?.iter().map(|r| &r["id"]).collect();
    ensure!(
        json!(order) == e["target_order"],
        "backbone target order mismatch"
    );
    let reference = one_row(tables, "metadata/reference.tsv")?;
    ensure!(
        field(reference, "reference_name")? == "Initial_user_backbone",
        "wrong working catalog"
    );
    let primary = table(tables, "metadata/datasets.tsv")?
        .rows
        .iter()
        .find(|r| r.get("dataset_name").is_some_and(|s| s == "cgat_backbone"))
        .context("missing backbone source")?;
    if app["fasta_available"] == false {
        for name in [
            "metadata/reference.tsv",
            "metadata/datasets.tsv",
            "metadata/reference_chr_locator.tsv",
            "metadata/source_seq_locator.tsv",
        ] {
            for row in &table(tables, name)?.rows {
                let rel = field(row, "fasta_relpath")?;
                validate_relpath(rel, "Light sequence locator")?;
                ensure!(
                    !root.join(rel).exists(),
                    "Light backbone delivery contains a sequence payload: {rel}"
                );
            }
        }
    }
    for row in [reference, primary] {
        let f = required_bundle_file(root, field(row, "fai_relpath")?, "working axis FAI")?;
        let content = fs::read_to_string(f)?;
        let rows: Vec<_> = content.lines().map(|s| s.split('\t')).collect();
        ensure!(rows.len() == order.len(), "wrong working axis FAI count");
        for (mut row, id) in rows.into_iter().zip(&order) {
            let name = text(id)?;
            ensure!(
                row.next() == Some(name)
                    && row.next().and_then(|s| s.parse().ok()) == Some(axis[name]),
                "wrong working axis FAI order/length"
            );
        }
        if app["fasta_available"] == true {
            let lengths = read_fasta_lengths_with_cancel(
                &required_bundle_file(root, field(row, "fasta_relpath")?, "working axis FASTA")?,
                "working axis",
                false,
                cancel,
            )?;
            ensure!(
                lengths.len() == order.len()
                    && array(initial)?.iter().all(|r| lengths
                        .get(r["id"].as_str().unwrap())
                        .is_some_and(|len| r["length"] == *len)),
                "backbone working FASTA length mismatch"
            );
        }
    }
    let chrs = array(&path["chromosomes"])?;
    ensure!(
        chrs.len() == order.len() && chrs.iter().zip(&order).all(|(c, id)| &c["chr"] == *id),
        "Final Path target order differs"
    );
    let delivered = json!(
        chrs.iter()
            .map(|r| json!({"id":r["chr"],"length":r["q4_length"]}))
            .collect::<Vec<_>>()
    );
    if schema == "6" && e["entry_mode"] == "C" {
        ensure!(
            axis_pairs(&delivered)? == axis_pairs(initial)?,
            "direct baseline differs from initial axis"
        );
    }
    for chr in chrs {
        for seg in array(&chr["segments"])? {
            if seg["kind"] == "gap" && number(&seg["length"])? < 100 {
                ensure!(
                    schema == "7" && seg["refinement_source"].is_object(),
                    "short mask must retain source provenance"
                );
            }
        }
    }
    let views = array(&c["views"])?;
    let expected = if schema == "6" {
        vec![("initial", initial), ("baseline", &delivered)]
    } else {
        vec![(text(&path["tool"])?, &delivered)]
    };
    ensure!(
        views.len() == expected.len(),
        "incorrect comparison view count"
    );
    for (v, (id, q)) in views.iter().zip(expected) {
        ensure!(v["version_id"] == id, "incorrect comparison version");
        validate_view(v, q, target, self_axis)?;
    }
    Ok(Some(
        json!({"entry":e,"comparison":c,"fasta_available":app["fasta_available"]}),
    ))
}
pub(super) fn load(db: &Path) -> Result<Option<Value>> {
    let conn = open_workspace_db(db)?;
    load_with_connection(&conn)
}

pub(super) fn load_with_connection(conn: &Connection) -> Result<Option<Value>> {
    let (schema, raw): (String, Option<String>) = conn.query_row(
        "SELECT schema_version,backbone_json FROM grt_package LEFT JOIN grt_backbone_axes ON package_id=id WHERE id=1",
        [],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    ensure!(
        matches!(schema.as_str(), "6" | "7") == raw.is_some(),
        "persisted backbone metadata missing or contradictory"
    );
    raw.map(|s| serde_json::from_str(&s))
        .transpose()
        .map_err(Into::into)
}

/// The sealed refinement document names even a short replacement N run a gap.
/// Keep the scientific document intact, but expose its real source in the working path.
pub(super) fn project_short_masks(chr: &mut Value) -> Result<()> {
    for seg in chr["segments"]
        .as_array_mut()
        .context("missing backbone segments")?
    {
        if seg["kind"] == "gap" && number(&seg["length"])? < 100 {
            let source = seg["refinement_source"]
                .as_object()
                .context("short mask lacks source")?
                .clone();
            seg["source"] = Value::Object(source);
            seg["kind"] = json!("patch");
        }
    }
    Ok(())
}
