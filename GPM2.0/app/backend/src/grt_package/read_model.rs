use super::*;

pub fn load_grt_locked_recipe(project_db_path: &Path) -> Result<GrtLockedRecipe> {
    let conn = open_workspace_db(project_db_path)?;
    optional_locked_recipe(&conn)?.context("LGZ package recipe is not available")
}

pub(crate) fn optional_locked_recipe(conn: &Connection) -> Result<Option<GrtLockedRecipe>> {
    conn.query_row(
        "SELECT workflow, schema_version, final_path_schema_version, recipe_id, primary_dataset,
                support_datasets_json, reads_qc_enabled, donor_set_id, tel_donor_set_id,
                q0_relpath, final_q_relpath, q0_artifact_sha256, q4_artifact_sha256,
                CASE WHEN schema_version IN ('6','7') THEN json_extract(backbone_json,'$.entry.backbone_mode') ELSE 'de_novo' END,
                CASE WHEN schema_version IN ('6','7') THEN json_extract(backbone_json,'$.entry.reference_mode') ELSE 'external' END
         FROM grt_package LEFT JOIN grt_backbone_axes ON package_id=id WHERE id = 1",
        [],
        |row| {
            let support_json: String = row.get(5)?;
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, String>(3)?,
                row.get::<_, String>(4)?,
                support_json,
                row.get::<_, i64>(6)? > 0,
                row.get::<_, String>(7)?,
                row.get::<_, String>(8)?,
                row.get::<_, String>(9)?,
                row.get::<_, String>(10)?,
                row.get::<_, String>(11)?,
                row.get::<_, String>(12)?,
                row.get::<_, String>(13)?,row.get::<_,String>(14)?,
            ))
        },
    )
    .optional()
    .context("failed to query locked LGZ recipe")?
    .map(|row| {
        Ok(GrtLockedRecipe {
            workflow: row.0,
            backbone_mode: row.13, reference_mode: row.14,
            schema_version: row.1,
            final_path_schema_version: row.2,
            recipe_id: row.3,
            primary_dataset: row.4,
            support_datasets: serde_json::from_str(&row.5)
                .context("persisted LGZ support dataset JSON is invalid")?,
            reads_qc_enabled: row.6,
            donor_set_id: row.7,
            tel_donor_set_id: row.8,
            q0_relpath: row.9,
            final_q_relpath: row.10,
            q0_artifact_sha256: row.11,
            q4_artifact_sha256: row.12,
        })
    })
    .transpose()
}

pub fn load_grt_final_path(project_db_path: &Path) -> Result<Value> {
    let conn = open_workspace_db(project_db_path)?;
    let json: String = conn
        .query_row(
            "SELECT final_path_json FROM grt_package WHERE id = 1",
            [],
            |row| row.get(0),
        )
        .optional()
        .context("failed to query precomputed LGZ Final Path")?
        .ok_or_else(|| anyhow!("precomputed LGZ Final Path is not available"))?;
    serde_json::from_str(&json).context("persisted LGZ Final Path JSON is invalid")
}

pub fn load_grt_final_path_by_chr(project_db_path: &Path) -> Result<BTreeMap<String, Value>> {
    let conn = open_workspace_db(project_db_path)?;
    let source_lengths = load_persisted_source_lengths(&conn)?;
    load_grt_final_path_by_chr_with_connection(&conn, &source_lengths, None)
}

pub fn load_grt_final_path_by_chr_for_project(
    project_db_path: &Path,
    project_id: i64,
) -> Result<BTreeMap<String, Value>> {
    let conn = open_workspace_db(project_db_path)?;
    load_grt_final_path_for_project_with_connection(&conn, project_id)
}

pub(crate) fn load_grt_final_path_for_project_with_connection(
    conn: &Connection,
    project_id: i64,
) -> Result<BTreeMap<String, Value>> {
    let source_lengths = load_persisted_source_lengths(conn)?;
    let final_path_schema_version: String = conn
        .query_row(
            "SELECT final_path_schema_version FROM grt_package WHERE id = 1",
            [],
            |row| row.get(0),
        )
        .optional()
        .context("failed to query LGZ Final Path schema version")?
        .ok_or_else(|| anyhow!("LGZ package recipe is not available"))?;
    let placements = if is_display_app_final_path_schema(&final_path_schema_version) {
        Some(load_grt_assembly_source_placements(conn, project_id)?)
    } else {
        None
    };
    load_grt_final_path_by_chr_with_connection(conn, &source_lengths, placements.as_ref())
}

fn load_grt_final_path_by_chr_with_connection(
    conn: &Connection,
    source_lengths: &HashMap<(String, String), i64>,
    placements: Option<&GrtAssemblySourcePlacements>,
) -> Result<BTreeMap<String, Value>> {
    let mut stmt = conn
        .prepare("SELECT chr, chromosome_json FROM grt_final_path_chr ORDER BY chr")
        .context("failed to prepare precomputed LGZ Final Path chromosome query")?;
    let rows = stmt
        .query_map([], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
        })?
        .collect::<std::result::Result<Vec<_>, _>>()?;
    let user_axis: bool =
        conn.query_row("SELECT EXISTS(SELECT 1 FROM grt_backbone_axes)", [], |r| {
            r.get(0)
        })?;
    rows.into_iter()
        .map(|(chr_name, json)| {
            let mut chromosome: Value = serde_json::from_str(&json)
                .context("persisted LGZ Final Path chromosome JSON is invalid")?;
            if user_axis {
                backbone_entry::project_short_masks(&mut chromosome)?;
            }
            let projected =
                project_grt_final_path_chromosome(chromosome, &chr_name, source_lengths)?;
            let projected = if let Some(placements) = placements {
                project_grt_display_placements(
                    split_grt_source_gaps(conn, projected)?,
                    &chr_name,
                    placements,
                )?
            } else {
                projected
            };
            Ok((chr_name, projected))
        })
        .collect()
}

// Display partitioning keeps the immutable server document intact. Source
// locators and original segment ids remain available for export and traceability.
fn split_grt_source_gaps(conn: &Connection, mut chromosome: Value) -> Result<Value> {
    let Some(segments) = chromosome.get_mut("segments").and_then(Value::as_array_mut) else {
        return Ok(chromosome);
    };
    let mut output = Vec::new();
    for segment in std::mem::take(segments) {
        if segment["kind"] == "gap" {
            output.push(segment);
            continue;
        }
        let source = &segment["source"];
        let dataset = source["dataset"].as_str().unwrap_or("");
        let contig = source["contig"].as_str().unwrap_or("");
        let start = source["start"].as_i64().unwrap_or(1);
        let end = source["end"].as_i64().unwrap_or(start);
        let source_id: i64 = conn.query_row(
            "SELECT ss.id FROM source_seq ss JOIN dataset d ON d.id=ss.dataset_id WHERE d.name=?1 AND ss.seq_name=?2",
            params![dataset, contig], |r| r.get(0))?;
        let gaps = crate::source_fragments::source_gaps(conn, source_id)?;
        let mut parts: Vec<(i64, i64, bool)> =
            crate::source_fragments::non_n_intervals(start, end, &gaps)
                .into_iter()
                .map(|(a, b)| (a, b, false))
                .collect();
        for (a, b) in gaps {
            if a <= end && b >= start {
                parts.push((a.max(start), b.min(end), true));
            }
        }
        if parts.len() == 1 && !parts[0].2 {
            output.push(segment);
            continue;
        }
        parts.sort_by_key(|p| p.0);
        if source["orientation"] == "-" {
            parts.reverse();
        }
        for (a, b, gap) in parts {
            let mut part = segment.clone();
            let id = segment["segment_id"].as_str().unwrap_or("source");
            part["origin_segment_id"] = Value::from(id);
            part["segment_id"] = Value::from(format!(
                "{id}:{}:{a}-{b}",
                if gap { "gap" } else { "fragment" }
            ));
            part["length"] = Value::from(b - a + 1);
            part["source"]["start"] = Value::from(a);
            part["source"]["end"] = Value::from(b);
            if gap {
                part["kind"] = Value::from("gap");
            }
            output.push(part);
        }
    }
    *segments = output;
    Ok(chromosome)
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct GrtAssemblySourcePlacement {
    assembly_ctg_id: i64,
    source_start: i64,
    source_end: i64,
}

type GrtAssemblySourceKey = (String, String, String);
type GrtAssemblySourcePlacements = HashMap<GrtAssemblySourceKey, Vec<GrtAssemblySourcePlacement>>;

fn project_grt_display_evidence_item(
    evidence: &mut Value,
    chr_name: &str,
    placements: &GrtAssemblySourcePlacements,
) -> Result<bool> {
    let evidence = evidence
        .as_object_mut()
        .ok_or_else(|| anyhow!("persisted LGZ display evidence JSON is invalid"))?;
    for endpoint_name in ["source", "target"] {
        let endpoint = evidence
            .get_mut(endpoint_name)
            .and_then(Value::as_object_mut)
            .ok_or_else(|| anyhow!("persisted LGZ display evidence endpoint is invalid"))?;
        let dataset_name = endpoint
            .get("dataset")
            .and_then(Value::as_str)
            .filter(|value| !value.is_empty())
            .ok_or_else(|| anyhow!("persisted LGZ display evidence dataset is invalid"))?;
        let contig_name = endpoint
            .get("contig")
            .and_then(Value::as_str)
            .filter(|value| !value.is_empty())
            .ok_or_else(|| anyhow!("persisted LGZ display evidence contig is invalid"))?;
        let start = endpoint
            .get("start")
            .and_then(Value::as_i64)
            .filter(|value| *value > 0)
            .ok_or_else(|| anyhow!("persisted LGZ display evidence start is invalid"))?;
        let end = endpoint
            .get("end")
            .and_then(Value::as_i64)
            .filter(|value| *value >= start)
            .ok_or_else(|| anyhow!("persisted LGZ display evidence end is invalid"))?;
        let candidates = placements
            .get(&(
                dataset_name.to_string(),
                contig_name.to_string(),
                chr_name.to_string(),
            ))
            .into_iter()
            .flatten()
            .filter(|placement| placement.source_start <= start && placement.source_end >= end)
            .collect::<Vec<_>>();
        if candidates.len() != 1 {
            return Ok(false);
        }
        let placement = candidates[0];
        endpoint.insert(
            "assembly_ctg_id".to_string(),
            Value::from(placement.assembly_ctg_id),
        );
        endpoint.insert(
            "assembly_source_start".to_string(),
            Value::from(placement.source_start),
        );
        endpoint.insert(
            "assembly_source_end".to_string(),
            Value::from(placement.source_end),
        );
    }
    Ok(true)
}

fn split_grt_display_evidence(
    mut item: Value,
    chr: &str,
    placements: &GrtAssemblySourcePlacements,
) -> Result<Vec<Value>> {
    if project_grt_display_evidence_item(&mut item, chr, placements)? {
        return Ok(vec![item]);
    }
    let source = &item["source"];
    let target = &item["target"];
    let candidates = |endpoint: &Value| {
        placements
            .get(&(
                endpoint["dataset"].as_str().unwrap_or("").into(),
                endpoint["contig"].as_str().unwrap_or("").into(),
                chr.into(),
            ))
            .map(Vec::as_slice)
            .unwrap_or(&[])
    };
    let reversed = source["orientation"] != target["orientation"];
    let mut output = Vec::new();
    for q in candidates(source) {
        for t in candidates(target) {
            for part in crate::source_fragments::clip_alignment(
                source["start"].as_i64().unwrap_or(0),
                source["end"].as_i64().unwrap_or(0),
                target["start"].as_i64().unwrap_or(0),
                target["end"].as_i64().unwrap_or(0),
                if reversed { "-" } else { "+" },
                None,
                (q.source_start, q.source_end),
                (t.source_start, t.source_end),
            )? {
                let mut next = item.clone();
                next["evidence_id"] = Value::from(format!(
                    "{}:{}:{}",
                    item["evidence_id"].as_str().unwrap_or("evidence"),
                    q.assembly_ctg_id,
                    t.assembly_ctg_id
                ));
                next["source"]["start"] = Value::from(part.query_start);
                next["source"]["end"] = Value::from(part.query_end);
                next["target"]["start"] = Value::from(part.target_start);
                next["target"]["end"] = Value::from(part.target_end);
                next["aligned_length"] = Value::from(
                    (part.query_end - part.query_start + 1)
                        .max(part.target_end - part.target_start + 1),
                );
                next["projection_approximate"] = Value::from(true);
                if project_grt_display_evidence_item(&mut next, chr, placements)? {
                    output.push(next);
                }
            }
        }
    }
    Ok(output)
}

fn load_grt_assembly_source_placements(
    conn: &Connection,
    project_id: i64,
) -> Result<GrtAssemblySourcePlacements> {
    let mut stmt = conn
        .prepare(
            "SELECT d.name, ss.seq_name, c.assigned_chr_name, c.id,
                    s.source_start, s.source_end
             FROM assembly_ctg c
             JOIN assembly_seq s ON s.id = c.assembly_seq_id
             JOIN source_seq ss ON ss.id = s.source_seq_id
             JOIN dataset d ON d.id = ss.dataset_id
             WHERE c.project_id = ?1
               AND c.assigned_chr_name IS NOT NULL
               AND c.assigned_chr_name != ''
               AND s.hidden = 0
             ORDER BY d.name, ss.seq_name, c.assigned_chr_name, c.id",
        )
        .context("failed to prepare LGZ assembly source placement query")?;
    let rows = stmt
        .query_map(params![project_id], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                GrtAssemblySourcePlacement {
                    assembly_ctg_id: row.get(3)?,
                    source_start: row.get(4)?,
                    source_end: row.get(5)?,
                },
            ))
        })?
        .collect::<std::result::Result<Vec<_>, _>>()?;
    let mut placements = HashMap::new();
    for (dataset_name, contig_name, chr_name, placement) in rows {
        if placement.assembly_ctg_id <= 0
            || placement.source_start <= 0
            || placement.source_end < placement.source_start
        {
            bail!("invalid LGZ assembly placement for {dataset_name}:{contig_name}:{chr_name}");
        }
        placements
            .entry((dataset_name, contig_name, chr_name))
            .or_insert_with(Vec::new)
            .push(placement);
    }
    Ok(placements)
}

fn project_grt_display_placements(
    mut chromosome: Value,
    chr_name: &str,
    placements: &GrtAssemblySourcePlacements,
) -> Result<Value> {
    let object = chromosome
        .as_object_mut()
        .ok_or_else(|| anyhow!("persisted LGZ Final Path chromosome JSON is invalid"))?;
    let segments = object
        .get_mut("segments")
        .and_then(Value::as_array_mut)
        .ok_or_else(|| anyhow!("persisted LGZ Final Path chromosome segments are invalid"))?;
    let mut display_available = true;
    for segment in segments.iter_mut() {
        let segment_object = segment
            .as_object_mut()
            .ok_or_else(|| anyhow!("persisted LGZ Final Path segment JSON is invalid"))?;
        if segment_object.get("kind").and_then(Value::as_str) == Some("gap") {
            continue;
        }
        let source = segment_object
            .get("source")
            .and_then(Value::as_object)
            .ok_or_else(|| anyhow!("persisted LGZ Final Path segment source is invalid"))?;
        let dataset_name = source
            .get("dataset")
            .and_then(Value::as_str)
            .ok_or_else(|| anyhow!("persisted LGZ Final Path source dataset is invalid"))?;
        let contig_name = source
            .get("contig")
            .and_then(Value::as_str)
            .ok_or_else(|| anyhow!("persisted LGZ Final Path source contig is invalid"))?;
        let start = source
            .get("start")
            .and_then(Value::as_i64)
            .ok_or_else(|| anyhow!("persisted LGZ Final Path source start is invalid"))?;
        let end = source
            .get("end")
            .and_then(Value::as_i64)
            .ok_or_else(|| anyhow!("persisted LGZ Final Path source end is invalid"))?;
        let candidates = placements
            .get(&(
                dataset_name.to_string(),
                contig_name.to_string(),
                chr_name.to_string(),
            ))
            .into_iter()
            .flatten()
            .filter(|placement| placement.source_start <= start && placement.source_end >= end)
            .collect::<Vec<_>>();
        if candidates.len() != 1 {
            display_available = false;
            continue;
        }
        let placement = candidates[0];
        segment_object.insert(
            "assembly_ctg_id".to_string(),
            Value::from(placement.assembly_ctg_id),
        );
        segment_object.insert(
            "assembly_source_start".to_string(),
            Value::from(placement.source_start),
        );
        segment_object.insert(
            "assembly_source_end".to_string(),
            Value::from(placement.source_end),
        );
    }
    if !display_available {
        for segment in segments {
            if let Some(segment) = segment.as_object_mut() {
                segment.remove("assembly_ctg_id");
                segment.remove("assembly_source_start");
                segment.remove("assembly_source_end");
            }
        }
    }
    if let Some(evidence) = object
        .get_mut("display_evidence")
        .and_then(Value::as_array_mut)
    {
        let mut projected = Vec::with_capacity(evidence.len());
        for item in std::mem::take(evidence) {
            projected.extend(split_grt_display_evidence(item, chr_name, placements)?);
        }
        *evidence = projected;
    }
    object.insert(
        "grt_display_available".to_string(),
        Value::from(display_available),
    );
    Ok(chromosome)
}

pub(super) fn load_persisted_source_lengths(
    conn: &Connection,
) -> Result<HashMap<(String, String), i64>> {
    let mut stmt = conn
        .prepare(
            "SELECT d.name, ss.seq_name, ss.length
             FROM source_seq ss
             JOIN dataset d ON d.id = ss.dataset_id
             ORDER BY d.name, ss.seq_name",
        )
        .context("failed to prepare persisted source length query")?;
    let rows = stmt
        .query_map([], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, i64>(2)?,
            ))
        })?
        .collect::<std::result::Result<Vec<_>, _>>()?;
    let mut source_lengths = HashMap::with_capacity(rows.len());
    for (dataset_name, contig_name, source_length) in rows {
        if source_length < 1 {
            bail!("persisted source length must be positive for {dataset_name}:{contig_name}");
        }
        if source_lengths
            .insert((dataset_name.clone(), contig_name.clone()), source_length)
            .is_some()
        {
            bail!("duplicate persisted source identity {dataset_name}:{contig_name}");
        }
    }
    Ok(source_lengths)
}

pub(super) fn project_grt_final_path_chromosome(
    mut chromosome: Value,
    chr_name: &str,
    source_lengths: &HashMap<(String, String), i64>,
) -> Result<Value> {
    let object = chromosome
        .as_object_mut()
        .ok_or_else(|| anyhow!("persisted LGZ Final Path chromosome JSON is invalid"))?;
    let segments = object
        .get_mut("segments")
        .and_then(Value::as_array_mut)
        .ok_or_else(|| anyhow!("persisted LGZ Final Path chromosome segments are invalid"))?;
    for (index, segment) in segments.iter_mut().enumerate() {
        let segment_object = segment
            .as_object_mut()
            .ok_or_else(|| anyhow!("persisted LGZ Final Path segment JSON is invalid"))?;
        let label = format!("persisted LGZ Final Path {chr_name} segment {}", index + 1);
        let kind = segment_object
            .get("kind")
            .and_then(Value::as_str)
            .ok_or_else(|| anyhow!("{label}.kind must be a string"))?;
        if kind != "gap" {
            let source = segment_object
                .get("source")
                .and_then(Value::as_object)
                .ok_or_else(|| anyhow!("{label}.source must be an object"))?;
            let dataset_name = source
                .get("dataset")
                .and_then(Value::as_str)
                .filter(|value| !value.is_empty())
                .ok_or_else(|| anyhow!("{label}.source.dataset must be a non-empty string"))?;
            let contig_name = source
                .get("contig")
                .and_then(Value::as_str)
                .filter(|value| !value.is_empty())
                .ok_or_else(|| anyhow!("{label}.source.contig must be a non-empty string"))?;
            let start = source
                .get("start")
                .and_then(Value::as_i64)
                .filter(|value| *value > 0)
                .ok_or_else(|| anyhow!("{label}.source.start must be a positive integer"))?;
            let end = source
                .get("end")
                .and_then(Value::as_i64)
                .filter(|value| *value > 0)
                .ok_or_else(|| anyhow!("{label}.source.end must be a positive integer"))?;
            let source_length = source_lengths
                .get(&(dataset_name.to_string(), contig_name.to_string()))
                .copied()
                .ok_or_else(|| {
                    anyhow!("{label} references missing source {dataset_name}:{contig_name}")
                })?;
            if start > source_length || end > source_length {
                bail!(
                    "{label} interval {start}-{end} exceeds source length {source_length} for {dataset_name}:{contig_name}"
                );
            }
            segment_object.insert("source_length".to_string(), Value::from(source_length));
        }
        for key in [
            "event_id",
            "eventId",
            "evidence_ids",
            "evidenceIds",
            "source_card_key",
            "sourceCardKey",
        ] {
            segment_object.remove(key);
        }
    }
    Ok(chromosome)
}

pub fn load_grt_object_attempts(project_db_path: &Path) -> Result<Vec<Value>> {
    let conn = open_workspace_db(project_db_path)?;
    let mut stmt = conn
        .prepare(
            "SELECT object_kind, row_json
             FROM grt_object_attempt
             ORDER BY chr, object_kind, object_id, stage, attempt_id",
        )
        .context("failed to prepare LGZ object attempt query")?;
    let rows = stmt
        .query_map([], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
        })?
        .collect::<std::result::Result<Vec<_>, _>>()?;
    rows.into_iter()
        .map(|(object_kind, json)| {
            let mut value: Value = serde_json::from_str(&json)
                .context("persisted LGZ object attempt JSON is invalid")?;
            value
                .as_object_mut()
                .ok_or_else(|| anyhow!("persisted LGZ object attempt must be an object"))?
                .insert("object_kind".to_string(), Value::String(object_kind));
            Ok(value)
        })
        .collect()
}

pub fn load_grt_source_cards(project_db_path: &Path) -> Result<Vec<Value>> {
    let conn = open_workspace_db(project_db_path)?;
    load_matching_json(
        &conn,
        "SELECT row_json FROM grt_source_card ORDER BY source_card_key",
        |_| true,
    )
}

pub fn load_grt_source_card_statuses(project_db_path: &Path) -> Result<Vec<GrtSourceCardStatus>> {
    load_grt_source_cards(project_db_path)?
        .into_iter()
        .map(|value| {
            let object = value
                .as_object()
                .ok_or_else(|| anyhow!("persisted LGZ source card JSON is invalid"))?;
            Ok(GrtSourceCardStatus {
                source_card_key: object
                    .get("source_card_key")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string(),
                dataset_name: object
                    .get("dataset_name")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string(),
                contig_name: object
                    .get("contig_name")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string(),
                target_chr: object
                    .get("target_chr")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string(),
                placement_mode: object
                    .get("placement_mode")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string(),
                ref_alignment_status: object
                    .get("ref_alignment_status")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string(),
            })
        })
        .collect()
}

fn load_auto_effects(path: &Path, project: Option<i64>) -> Result<Vec<AutoRefinementEffect>> {
    let conn = open_workspace_db(path)?;
    let mut stmt = conn.prepare("SELECT effect_json, NULL FROM grt_auto_refinement_effect WHERE package_id=1
        UNION ALL SELECT effect_json, light_manifest FROM project_auto_version WHERE project_id=?1 ORDER BY 1,2")?;
    let rows = stmt.query_map([project], |r| {
        Ok((r.get::<_, String>(0)?, r.get::<_, Option<String>>(1)?))
    })?;
    let mut versions = BTreeMap::new();
    let mut legacy = BTreeMap::new();
    for row in rows {
        let (json, manifest) = row?;
        let mut effect: AutoRefinementEffect = serde_json::from_str(&json)?;
        if let (Some(project), Some(key)) = (project, manifest.as_ref()) {
            let mut chrs = conn.prepare("SELECT DISTINCT chr FROM project_auto_gap_review WHERE project_id=?1 AND tool=?2 AND light_manifest=?3 ORDER BY chr")?;
            effect.chromosomes = chrs
                .query_map(params![project, effect.tool, key], |r| r.get(0))?
                .collect::<rusqlite::Result<_>>()?;
            effect.project_adopted_gaps=Some(conn.query_row("SELECT COUNT(*) FROM project_auto_gap_adoption WHERE project_id=?1 AND tool=?2 AND light_manifest=?3",params![project,effect.tool,key],|r|r.get::<_,i64>(0))? as usize);
        }
        effect.version_id = manifest.clone();
        let k = (effect.tool.clone(), effect.run_id.clone());
        if let Some(key) = manifest {
            versions.insert((k, key), effect);
        } else {
            legacy.insert(k, effect);
        }
    }
    if legacy.is_empty() {
        // Older importers kept the sealed delivery but did not persist its outcome
        // summary. Recover display statistics without changing the DB or adoption
        // history. Missing/invalid evidence remains unknown, not zero or edit count.
        let projected: Option<String> = conn
            .query_row(
                "SELECT final_path_json FROM grt_package WHERE id=1 AND schema_version IN ('5','7')",
                [],
                |row| row.get(0),
            )
            .optional()?;
        if let (Some(root), Some(json)) = (path.parent(), projected) {
            let recovered = serde_json::from_str(&json).ok().and_then(|projected| {
                super::refined_delivery::recover_legacy_effect(root, &projected)
                    .ok()
                    .flatten()
            });
            if let Some(effect) = recovered {
                legacy.insert((effect.tool.clone(), effect.run_id.clone()), effect);
            }
        }
    }
    for (k, _) in versions.keys() {
        legacy.remove(k);
    }
    Ok(versions.into_values().chain(legacy.into_values()).collect())
}

pub fn load_grt_project_view(project_db_path: &Path) -> Result<GrtProjectView> {
    Ok(GrtProjectView {
        backbone: backbone_entry::load(project_db_path)?,
        auto_refinement_effects: load_auto_effects(project_db_path, None)?,
        recipe: load_grt_locked_recipe(project_db_path)?,
        final_path_by_chr: load_grt_final_path_by_chr(project_db_path)?,
        auto_final_path_by_chr: BTreeMap::new(),
        source_cards: load_grt_source_card_statuses(project_db_path)?,
        verification: load_persisted_grt_final_path_verification(project_db_path)?,
    })
}

pub fn load_grt_project_view_for_project(
    project_db_path: &Path,
    project_id: i64,
) -> Result<GrtProjectView> {
    let mut conn = open_workspace_db(project_db_path)?;
    let tx = conn.transaction()?;
    let final_path_by_chr = load_grt_final_path_for_project_with_connection(&tx, project_id)?;
    let mut auto_final_path_by_chr =
        crate::refinement_election::project_auto_paths(&tx, project_id, &final_path_by_chr)?;
    auto_patch::project_legacy_gaps(
        &tx,
        project_id,
        &final_path_by_chr,
        &mut auto_final_path_by_chr,
    )?;
    tx.commit()?;
    Ok(GrtProjectView {
        backbone: backbone_entry::load(project_db_path)?,
        auto_refinement_effects: load_auto_effects(project_db_path, Some(project_id))?,
        recipe: load_grt_locked_recipe(project_db_path)?,
        final_path_by_chr,
        auto_final_path_by_chr,
        source_cards: load_grt_source_card_statuses(project_db_path)?,
        verification: load_persisted_grt_final_path_verification(project_db_path)?,
    })
}

pub fn load_persisted_grt_final_path_verification(
    project_db_path: &Path,
) -> Result<GrtFinalPathVerification> {
    let conn = open_workspace_db(project_db_path)?;
    let (chromosome_count, segment_count, q4_artifact_sha256): (i64, i64, String) = conn
        .query_row(
            "SELECT
                (SELECT COUNT(*) FROM grt_final_path_chr),
                (SELECT COUNT(*) FROM grt_final_path_segment),
                q4_artifact_sha256
             FROM grt_package
             WHERE id = 1",
            [],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()
        .context("failed to load persisted LGZ Final Path verification summary")?
        .ok_or_else(|| anyhow!("precomputed LGZ Final Path is not available"))?;
    Ok(GrtFinalPathVerification {
        chromosome_count: usize::try_from(chromosome_count)
            .context("persisted LGZ chromosome count is invalid")?,
        segment_count: usize::try_from(segment_count)
            .context("persisted LGZ segment count is invalid")?,
        q4_artifact_sha256,
    })
}

#[cfg(test)]
mod fragment_tests {
    use super::*;
    #[test]
    fn grt_source_projection_keeps_gap_lengths_and_every_non_n_fragment() {
        for orient in ["+", "-"] {
            let conn = Connection::open_in_memory().unwrap();
            crate::source_fragments::tests::seed(&conn, "NACNTNNGGN", orient);
            crate::source_fragments::split_new_source_instances(&conn, 1, 0).unwrap();
            let chr = serde_json::json!({"segments":[{
                "segment_id":"whole","kind":"source","length":10,"source_length":10,
                "source":{"dataset":"primary","contig":"scaffold","start":1,"end":10,"orientation":orient}
            }]});
            let placements = load_grt_assembly_source_placements(&conn, 1).unwrap();
            let split = project_grt_display_placements(
                split_grt_source_gaps(&conn, chr).unwrap(),
                "Chr01",
                &placements,
            )
            .unwrap();
            assert_eq!(split["grt_display_available"], true);
            let segments = split["segments"].as_array().unwrap();
            assert_eq!(
                segments
                    .iter()
                    .map(|s| s["length"].as_i64().unwrap())
                    .sum::<i64>(),
                10
            );
            assert_eq!(segments.iter().filter(|s| s["kind"] == "gap").count(), 4);
            assert_eq!(
                segments
                    .iter()
                    .filter(|s| s["assembly_ctg_id"].as_i64().is_some())
                    .count(),
                3
            );
            let starts: Vec<_> = segments
                .iter()
                .filter(|s| s["kind"] != "gap")
                .map(|s| s["source"]["start"].as_i64().unwrap())
                .collect();
            assert_eq!(
                starts,
                if orient == "+" {
                    vec![2, 5, 8]
                } else {
                    vec![8, 5, 2]
                }
            );
        }
    }
}
