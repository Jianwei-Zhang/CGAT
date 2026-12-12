//! Reconstruct only witnessed automatic decisions, never the user's editable path.
use super::*;
use crate::grt_package::lookup_auto_source;

fn matches_adoption(
    conn: &Connection,
    project: i64,
    slot: &ExistingSlot,
    write: &PlannedSlotWrite,
) -> Result<bool> {
    if slot.owner_scope != "auto"
        || slot.mode != "priority"
        || slot.generation != write.generation
        || slot.candidate_id != write.candidate_id
        || slot.postimage != write.postimage
        || slot.preimage["chr"] != write.preimage["chr"]
        || !slot.dependencies.is_empty()
    {
        return Ok(false);
    }
    // Compare the consumed source slices, not transient assembly placement IDs.
    if write.postimage["kind"] == "gap" {
        let witnesses = |pre: &Value| -> Result<Vec<Value>> {
            pre["segments"]
                .as_array()
                .context("missing consumed slices")?
                .iter()
                .map(witness)
                .collect()
        };
        if witnesses(&slot.preimage)? != witnesses(&write.preimage)? {
            return Ok(false);
        }
    } else if slot.preimage != write.preimage {
        return Ok(false);
    }
    if let Some((alias, name, native, len, sha)) = &write.source_registration
        && lookup_auto_source(conn, project, alias, name)?
            != Some((native.clone(), sha.clone(), *len))
    {
        return Ok(false);
    }
    let event: Option<String> = conn.query_row(
        "SELECT e.next_json FROM project_ref_event e JOIN project_ref_revision r USING(project_id)
         WHERE e.project_id=?1 AND e.revision=?2 AND e.physical_slot=?3 AND e.scope_id='auto'
         AND e.action IN ('adopt','switch') AND e.reason='priority' AND e.revision<=r.revision
         AND NOT EXISTS (SELECT 1 FROM project_ref_event n WHERE n.project_id=e.project_id
                         AND n.physical_slot=e.physical_slot AND n.revision>e.revision)",
        params![project, slot.revision, slot.physical_slot], |r| r.get(0),
    ).optional()?;
    Ok(event
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .as_ref()
        == Some(&write.next_state))
}

pub(crate) fn project_auto_paths(
    conn: &Connection,
    project: i64,
    parent: &BTreeMap<String, Value>,
) -> Result<BTreeMap<String, Option<Value>>> {
    let slots = load_existing_slots(conn, project)?;
    let mut result = BTreeMap::new();
    let mut expected = BTreeMap::<String, BTreeSet<String>>::new();
    for slot in slots.values().filter(|s| s.owner_scope == "auto") {
        let Some(chr) = slot.preimage["chr"]
            .as_str()
            .filter(|c| parent.contains_key(*c))
        else {
            // An unlocatable adoption must not enable a destructive LGZ fallback.
            return Ok(parent.keys().map(|c| (c.clone(), None)).collect());
        };
        result.insert(chr.to_owned(), None);
        expected
            .entry(chr.to_owned())
            .or_default()
            .insert(slot.physical_slot.clone());
    }
    // A missing slot is not the same thing as a project with no refinements.
    let orphaned: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM project_ref_event e WHERE project_id=?1 AND scope_id='auto'
         AND action IN ('adopt','switch') AND NOT EXISTS (SELECT 1 FROM project_ref_slot s
             WHERE s.project_id=e.project_id AND s.physical_slot=e.physical_slot)
         AND NOT EXISTS (SELECT 1 FROM project_ref_event n WHERE n.project_id=e.project_id
             AND n.physical_slot=e.physical_slot AND n.revision>e.revision))",
        [project],
        |r| r.get(0),
    )?;
    if orphaned {
        return Ok(parent.keys().map(|c| (c.clone(), None)).collect());
    }
    if expected.is_empty() {
        return Ok(result);
    }
    let active: Option<String> = conn
        .query_row(
            "SELECT generation FROM project_ref_scope JOIN ref_generation USING(generation)
         WHERE project_id=?1 AND scope_id='auto' AND active=1 AND kind='auto'",
            [project],
            |r| r.get(0),
        )
        .optional()?;
    let Some(generation) = active else {
        return Ok(result);
    };
    let req = SelectionPreviewRequest {
        scope_id: "auto".into(),
        generation: Some(generation),
        masks: BTreeMap::new(),
        overrides: vec![],
    };
    let Ok(mut replay) = plan_selection(conn, project, &req, Some(parent)) else {
        // Corrupt/incomplete evidence blocks restoration, not opening the project.
        return Ok(result);
    };
    for (chr, mut pending) in expected {
        let valid = replay
            .slot_writes
            .iter()
            .filter(|w| w.preimage["chr"] == chr)
            .all(|w| {
                pending.remove(&w.physical_slot)
                    && matches_adoption(conn, project, &slots[&w.physical_slot], w).unwrap_or(false)
            });
        if valid
            && pending.is_empty()
            && !replay
                .preview
                .conflicts
                .iter()
                .any(|c| c.chr == chr && c.blocking)
            && let Some(entry) = replay.new_paths.remove(&chr)
        {
            result.insert(chr, Some(json!({"segments":entry["segments"]})));
        }
    }
    Ok(result)
}
