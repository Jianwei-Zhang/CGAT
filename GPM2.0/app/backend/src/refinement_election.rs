//! Unified reversible Gap + Telomere refinement election, composition, and preview/commit engine.
//!
//! Operates on SQLite schema 17 (`ref_generation`, `project_ref_scope`, `ref_candidate`,
//! `project_ref_mask`, `project_ref_slot`, `project_ref_revision`, `project_ref_event`,
//! `project_ref_hydrated`) while protecting manual/undo/legacy slots and enforcing strict
//! CAS concurrency (`BEGIN IMMEDIATE` + expected revision + current Final Path witness hash).

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::fs;
use std::path::Path;

use anyhow::{Context, Result, bail};
use rusqlite::{Connection, OptionalExtension, Transaction, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};

use crate::db::open_workspace_db;
use crate::degap_jobs::{
    canonicalize_entry, load_project_paths, update_length, witness, write_project_paths,
};
use crate::grt_package::load_grt_final_path_for_project_with_connection;
use crate::refinement_policy::{
    DEFAULT_POLICY_ID, LEGACY_POLICY_ID, canonical_sha256, canonical_utf8_json, family_for_kind,
    is_known_policy, policy_order,
};

mod auto_baseline;
pub(crate) use auto_baseline::project_auto_paths;

pub const CONFLICT_STALE_PREVIEW: &str = "CONFLICT_STALE_PREVIEW";

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(tag = "action", rename_all = "snake_case")]
pub enum OverrideAction {
    Pin {
        #[serde(alias = "candidateId")]
        candidate_id: String,
    },
    Undo,
    ResumePriority,
    ClearPin,
    Takeover {
        #[serde(alias = "scopeId")]
        scope_id: String,
        #[serde(default, alias = "candidateId")]
        candidate_id: Option<String>,
    },
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct SelectionOverride {
    pub slot: String,
    #[serde(flatten)]
    pub action: OverrideAction,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SelectionPreviewRequest {
    pub scope_id: String,
    #[serde(default)]
    pub generation: Option<String>,
    #[serde(default)]
    pub masks: BTreeMap<String, bool>,
    #[serde(default)]
    pub overrides: Vec<SelectionOverride>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SelectionCommitRequest {
    pub preview_token: String,
    pub expected_revision: i64,
    pub scope_id: String,
    #[serde(default)]
    pub generation: Option<String>,
    #[serde(default)]
    pub masks: BTreeMap<String, bool>,
    #[serde(default)]
    pub overrides: Vec<SelectionOverride>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SlotChange {
    pub slot: String,
    pub chr: String,
    pub family: String,
    pub from_tool: Option<String>,
    pub to_tool: Option<String>,
    pub from_candidate_id: Option<String>,
    pub to_candidate_id: Option<String>,
    pub bp_delta: i64,
    pub reason: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ProtectedSlotInfo {
    pub slot: String,
    pub chr: String,
    pub owner_scope: String,
    pub mode: String,
    pub reason: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SelectionConflict {
    pub slot: String,
    pub chr: String,
    pub kind: String,
    pub message: String,
    pub blocking: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SelectionPreview {
    pub preview_token: String,
    pub scope_id: String,
    pub generation: String,
    pub policy_id: String,
    pub expected_revision: i64,
    pub current_paths_sha256: String,
    pub masks: BTreeMap<String, bool>,
    pub gained: Vec<SlotChange>,
    pub lost: Vec<SlotChange>,
    pub switched: Vec<SlotChange>,
    pub protected: Vec<ProtectedSlotInfo>,
    pub conflicts: Vec<SelectionConflict>,
    pub bp_delta: i64,
    pub missing_bytes: Vec<String>,
    pub changed_chromosomes: Vec<String>,
    pub can_commit: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SelectionCommitResult {
    pub revision: i64,
    pub changed_chromosomes: Vec<String>,
    pub gained: usize,
    pub lost: usize,
    pub switched: usize,
    pub idempotent: bool,
    pub missing_bytes: Vec<String>,
}

#[derive(Debug, Clone)]
struct CandidateRecord {
    candidate_id: String,
    family: String,
    tool: String,
    version_sha: String,
    locus_key: String,
    chr: String,
    op: String,
    status: String,
    proof: Value,
    source_sha: Option<String>,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
struct ExistingSlot {
    physical_slot: String,
    owner_scope: String,
    generation: Option<String>,
    candidate_id: Option<String>,
    mode: String,
    preimage: Value,
    postimage: Value,
    dependencies: Vec<String>,
    revision: i64,
}

#[derive(Debug, Clone)]
struct PlannedSlotWrite {
    physical_slot: String,
    owner_scope: String,
    generation: Option<String>,
    candidate_id: Option<String>,
    mode: String,
    preimage: Value,
    postimage: Value,
    dependencies: Vec<String>,
    action: String,
    reason: Option<String>,
    prior_state: Value,
    next_state: Value,
    source_registration: Option<(String, String, String, i64, String)>,
}

struct PlanOutcome {
    preview: SelectionPreview,
    new_paths: Map<String, Value>,
    slot_writes: Vec<PlannedSlotWrite>,
    slot_deletes: Vec<(String, Value, String)>,
    normalized_masks: BTreeMap<(String, String), bool>,
}

fn hex_sha(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

fn auto_source_alias(dataset: &str, sha: &str) -> String {
    format!("@cgat.auto:{sha}:{dataset}")
}

fn parse_mask_key(key: &str) -> Result<(String, String)> {
    let (fam, tool) = key
        .split_once(':')
        .with_context(|| format!("invalid mask key '{key}'; expected '<family>:<tool>'"))?;
    if !matches!(fam, "gap" | "tel") || tool.is_empty() {
        bail!("invalid mask key '{key}'");
    }
    Ok((fam.to_owned(), tool.to_owned()))
}

fn read_revision(conn: &Connection, project_id: i64) -> Result<i64> {
    Ok(conn
        .query_row(
            "SELECT revision FROM project_ref_revision WHERE project_id = ?1",
            [project_id],
            |r| r.get(0),
        )
        .optional()?
        .unwrap_or(0))
}

fn paths_digest(paths: &Map<String, Value>) -> Result<String> {
    canonical_sha256(&Value::Object(paths.clone()), true)
}

fn load_hydrated_set(conn: &Connection, project_id: i64) -> Result<HashSet<String>> {
    let mut stmt =
        conn.prepare("SELECT object_sha FROM project_ref_hydrated WHERE project_id = ?1")?;
    let rows = stmt
        .query_map([project_id], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<HashSet<_>>>()?;
    Ok(rows)
}

fn load_existing_slots(
    conn: &Connection,
    project_id: i64,
) -> Result<BTreeMap<String, ExistingSlot>> {
    let mut stmt = conn.prepare(
        "SELECT physical_slot, owner_scope, generation, candidate_id, mode,
                preimage_json, postimage_json, dependencies_json, revision
         FROM project_ref_slot WHERE project_id = ?1",
    )?;
    let mut out = BTreeMap::new();
    for row in stmt.query_map([project_id], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, Option<String>>(2)?,
            r.get::<_, Option<String>>(3)?,
            r.get::<_, String>(4)?,
            r.get::<_, String>(5)?,
            r.get::<_, String>(6)?,
            r.get::<_, String>(7)?,
            r.get::<_, i64>(8)?,
        ))
    })? {
        let (slot, owner, gen_sha, cid, mode, pre, post, deps, rev) = row?;
        out.insert(
            slot.clone(),
            ExistingSlot {
                physical_slot: slot,
                owner_scope: owner,
                generation: gen_sha,
                candidate_id: cid,
                mode,
                preimage: serde_json::from_str(&pre).unwrap_or(Value::Null),
                postimage: serde_json::from_str(&post).unwrap_or(Value::Null),
                dependencies: serde_json::from_str(&deps).unwrap_or_default(),
                revision: rev,
            },
        );
    }
    Ok(out)
}

fn load_candidates(conn: &Connection, generation: &str) -> Result<Vec<CandidateRecord>> {
    let mut stmt = conn.prepare(
        "SELECT candidate_id, family, tool, version_sha, locus_key, chr, op, status, proof_json, source_sha
         FROM ref_candidate WHERE generation = ?1 ORDER BY chr, locus_key, family, tool, candidate_id",
    )?;
    let mut out = Vec::new();
    for row in stmt.query_map([generation], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, String>(2)?,
            r.get::<_, String>(3)?,
            r.get::<_, String>(4)?,
            r.get::<_, String>(5)?,
            r.get::<_, String>(6)?,
            r.get::<_, String>(7)?,
            r.get::<_, String>(8)?,
            r.get::<_, Option<String>>(9)?,
        ))
    })? {
        let (cid, family, tool, version_sha, locus_key, chr, op, status, proof_json, source_sha) =
            row?;
        out.push(CandidateRecord {
            candidate_id: cid,
            family,
            tool,
            version_sha,
            locus_key,
            chr,
            op,
            status,
            proof: serde_json::from_str(&proof_json)?,
            source_sha,
        });
    }
    Ok(out)
}

fn load_scope_masks(
    conn: &Connection,
    project_id: i64,
    scope_id: &str,
) -> Result<BTreeMap<(String, String), bool>> {
    let mut stmt = conn.prepare(
        "SELECT family, tool, enabled FROM project_ref_mask WHERE project_id = ?1 AND scope_id = ?2",
    )?;
    let mut out = BTreeMap::new();
    for row in stmt.query_map(params![project_id, scope_id], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, i64>(2)? != 0,
        ))
    })? {
        let (fam, tool, enabled) = row?;
        out.insert((fam, tool), enabled);
    }
    Ok(out)
}

fn resolve_scope_generation(
    conn: &Connection,
    project_id: i64,
    scope_id: &str,
    requested_gen: Option<&str>,
) -> Result<(String, String, Value)> {
    let gen_sha = match requested_gen {
        Some(g) => {
            let exists: bool = conn.query_row(
                "SELECT EXISTS(SELECT 1 FROM project_ref_scope WHERE project_id = ?1 AND scope_id = ?2 AND generation = ?3)",
                params![project_id, scope_id, g],
                |r| r.get(0),
            )?;
            if !exists {
                bail!("generation {g} is not admitted in project scope {scope_id}");
            }
            g.to_owned()
        }
        None => conn
            .query_row(
                "SELECT generation FROM project_ref_scope WHERE project_id = ?1 AND scope_id = ?2 AND active = 1",
                params![project_id, scope_id],
                |r| r.get::<_, String>(0),
            )
            .with_context(|| format!("no active refinement generation for scope '{scope_id}'"))?,
    };
    let (policy, desc_raw): (String, String) = conn.query_row(
        "SELECT policy, descriptor_json FROM ref_generation WHERE generation = ?1",
        [&gen_sha],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    if !is_known_policy(&policy) {
        bail!("unsupported generation policy: {policy}");
    }
    Ok((gen_sha, policy, serde_json::from_str(&desc_raw)?))
}

fn segment_len(seg: &Value) -> Option<i64> {
    if seg["type"] == "gap" || seg["kind"] == "gap" {
        seg.get("gapSizeBp")
            .or_else(|| seg.get("length"))
            .and_then(Value::as_i64)
            .filter(|&n| n > 0)
    } else {
        let a = seg.get("start").and_then(Value::as_i64)?;
        let b = seg.get("end").and_then(Value::as_i64)?;
        if a < 1 || b < 1 {
            return None;
        }
        Some(a.max(b) - a.min(b) + 1)
    }
}

fn compute_offsets(segments: &[Value]) -> Option<Vec<i64>> {
    let mut offsets: Vec<i64> = Vec::with_capacity(segments.len() + 1);
    offsets.push(0i64);
    for seg in segments {
        let n = segment_len(seg)?;
        offsets.push(offsets.last()?.checked_add(n)?);
    }
    Some(offsets)
}

fn slice_segment(seg: &Value, lo: i64, hi: i64, n: i64) -> Result<Value> {
    if lo == 0 && hi == n {
        return Ok(seg.clone());
    }
    if lo < 0 || lo >= hi || hi > n {
        bail!("invalid retained segment slice [{lo}, {hi}) for length {n}");
    }
    let mut row = seg.clone();
    if seg["type"] == "gap" {
        row["gapSizeBp"] = json!(hi - lo);
    } else {
        let start = seg["start"].as_i64().context("missing segment start")?;
        let end = seg["end"].as_i64().context("missing segment end")?;
        let (a, b) = if start <= end {
            (start + lo, start + (hi - 1))
        } else {
            (start - lo, start - (hi - 1))
        };
        row["start"] = json!(a);
        row["end"] = json!(b);
        if row["source"].is_object() {
            row["source"]["start"] = json!(a.min(b));
            row["source"]["end"] = json!(a.max(b));
        }
    }
    if row.get("length").is_some() {
        row["length"] = json!(hi - lo);
    }
    Ok(row)
}

fn boundary_matches_anchor(seg: &Value, side: &str, anchor_end: &Value) -> bool {
    if !anchor_end
        .get("attachable")
        .and_then(Value::as_bool)
        .unwrap_or(false)
    {
        return false;
    }
    if seg["type"] == "gap" || seg["kind"] == "gap" {
        return false;
    }
    let bseg = &anchor_end["boundary_segment"];
    let bsrc = &bseg["source"];
    if !bsrc.is_object() {
        return false;
    }
    let expected_cut = match bsrc.get("source_cut").and_then(Value::as_i64) {
        Some(v) => v,
        None => return false,
    };
    let expected_orient = match bsrc.get("orientation").and_then(Value::as_str) {
        Some(v) => v,
        None => return false,
    };
    let expected_dataset = match bsrc.get("dataset").and_then(Value::as_str) {
        Some(v) => v,
        None => return false,
    };
    let expected_contig = match bsrc.get("contig").and_then(Value::as_str) {
        Some(v) => v,
        None => return false,
    };

    // Extract current boundary segment's source dataset/contig/orientation/interbase cut.
    let (cur_ds, cur_ctg, cur_start, cur_end) = if seg["source"].is_object() {
        let ds = seg["source"]["dataset"].as_str().unwrap_or("");
        let ctg = seg["source"]["contig"].as_str().unwrap_or("");
        let s = seg["start"].as_i64().unwrap_or(0);
        let e = seg["end"].as_i64().unwrap_or(0);
        (ds, ctg, s, e)
    } else {
        let ds = seg["datasetName"].as_str().unwrap_or("");
        let ctg = seg["originId"]
            .as_str()
            .or_else(|| seg["ctgName"].as_str())
            .unwrap_or("");
        let s = seg["start"].as_i64().unwrap_or(0);
        let e = seg["end"].as_i64().unwrap_or(0);
        (ds, ctg, s, e)
    };
    if cur_start < 1 || cur_end < 1 {
        return false;
    }
    // Accept exact dataset match OR auto-alias `@cgat.auto:<sha>:<dataset>`.
    let ds_matches = cur_ds == expected_dataset
        || cur_ds
            .strip_prefix("@cgat.auto:")
            .and_then(|rest| rest.split_once(':'))
            .is_some_and(|(_, native)| native == expected_dataset);
    if !ds_matches || cur_ctg != expected_contig {
        return false;
    }
    let cur_orient = if cur_start <= cur_end { "+" } else { "-" };
    if cur_orient != expected_orient {
        return false;
    }
    let start0 = cur_start.min(cur_end) - 1;
    let end0 = cur_start.max(cur_end);
    let cur_cut = match (side, cur_orient) {
        ("L", "+") => start0,
        ("L", "-") => end0,
        ("R", "+") => end0,
        ("R", "-") => start0,
        _ => return false,
    };
    cur_cut == expected_cut
}

fn check_gap_bounds_on_body(
    proof: &Value,
    base_rows: &[Value],
    base_offsets: &[i64],
    cur_rows: &[Value],
    cur_offsets: &[i64],
    protected_gap_ids: &HashSet<String>,
) -> Option<(i64, i64)> {
    let start = proof["start"].as_i64()?;
    let end = proof["end"].as_i64()?;
    let gap_start = proof["gap_start"].as_i64()?;
    let gap_end = proof["gap_end"].as_i64()?;
    let base_total = *base_offsets.last()?;
    let cur_total = *cur_offsets.last()?;
    if start < 0 || end > base_total || start >= end || gap_start < start || gap_end > end {
        return None;
    }
    let base_idx = |pos: i64| -> Option<usize> {
        if pos < 0 || pos >= base_total {
            return None;
        }
        Some(base_offsets.partition_point(|&o| o <= pos) - 1)
    };
    let (i, j) = (base_idx(start)?, base_idx(end - 1)?);
    let (g, h) = (base_idx(gap_start)?, base_idx(gap_end - 1)?);
    if base_offsets[g] != gap_start || base_offsets[h + 1] != gap_end {
        return None;
    }
    if !(g..=h).all(|n| {
        base_rows[n]["type"] == "gap"
            && !protected_gap_ids.contains(base_rows[n]["segmentId"].as_str().unwrap_or(""))
    }) {
        return None;
    }
    if (i..=j).any(|n| !(g..=h).contains(&n) && base_rows[n]["type"] == "gap") {
        return None;
    }

    let mut cur_ids: HashMap<&str, Option<usize>> = HashMap::new();
    for (idx, r) in cur_rows.iter().enumerate() {
        if let Some(id) = r["segmentId"].as_str() {
            cur_ids
                .entry(id)
                .and_modify(|v| *v = None)
                .or_insert(Some(idx));
        }
    }
    let left = start.saturating_sub(1).max(0);
    let right = end.saturating_add(1).min(base_total);
    let mut previous = None;
    let mut first = None;
    for k in base_idx(left)?..=base_idx(right - 1)? {
        let old = &base_rows[k];
        let id = old["segmentId"].as_str()?;
        let cj = cur_ids.get(id).copied().flatten()?;
        let actual = &cur_rows[cj];
        let lo = left.max(base_offsets[k]) - base_offsets[k];
        let hi = right.min(base_offsets[k + 1]) - base_offsets[k];
        let mut w = witness(old).ok()?;
        let mut cw = witness(actual).ok()?;
        let mut delta = 0i64;
        if w["kind"] == "ctg" && cw["kind"] == "ctg" {
            let (a, b) = (w["start"].as_i64()?, w["end"].as_i64()?);
            let (x, y) = (cw["start"].as_i64()?, cw["end"].as_i64()?);
            if (a > b) != (x > y) {
                return None;
            }
            for key in ["start", "end"] {
                w.as_object_mut()?.remove(key);
                cw.as_object_mut()?.remove(key);
            }
            delta = if a > b { x - a } else { a - x };
        }
        if w != cw {
            return None;
        }
        let a = lo.checked_add(delta)?;
        let b = hi.checked_add(delta)?;
        if a < 0 || b > cur_offsets[cj + 1] - cur_offsets[cj] {
            return None;
        }
        let (a, b) = (cur_offsets[cj] + a, cur_offsets[cj] + b);
        if previous.is_some_and(|v| v != a) {
            return None;
        }
        first.get_or_insert(a);
        previous = Some(b);
    }
    let a = first?.checked_add(start - left)?;
    let b = a.checked_add(end - start)?;
    if (start == 0 && a != 0) || (end == base_total && b != cur_total) {
        return None;
    }
    Some((a, b))
}

fn peel_slot_on_chromosome(segments: &mut Vec<Value>, slot: &ExistingSlot) -> bool {
    let post_kind = slot.postimage.get("kind").and_then(Value::as_str);
    match post_kind {
        Some("tel_left") => {
            let Some(seg_id) = slot.postimage.get("segment_id").and_then(Value::as_str) else {
                return false;
            };
            if segments
                .first()
                .and_then(|s| s.get("segmentId"))
                .and_then(Value::as_str)
                == Some(seg_id)
            {
                segments.remove(0);
                return true;
            }
            false
        }
        Some("tel_right") => {
            let Some(seg_id) = slot.postimage.get("segment_id").and_then(Value::as_str) else {
                return false;
            };
            if segments
                .last()
                .and_then(|s| s.get("segmentId"))
                .and_then(Value::as_str)
                == Some(seg_id)
            {
                segments.pop();
                return true;
            }
            false
        }
        Some("gap") => {
            let Some(pre_segs) = slot.preimage.get("segments").and_then(Value::as_array) else {
                return false;
            };
            let Some(post_segs) = slot.postimage.get("segments").and_then(Value::as_array) else {
                return false;
            };
            let left_neighbor = slot.postimage.get("left_neighbor").and_then(Value::as_str);
            let right_neighbor = slot.postimage.get("right_neighbor").and_then(Value::as_str);
            let post_ids: Vec<&str> = post_segs
                .iter()
                .filter_map(|s| s.get("segmentId").and_then(Value::as_str))
                .collect();
            if !post_ids.is_empty() {
                if let Some(pos) = segments.windows(post_ids.len()).position(|win| {
                    win.iter()
                        .zip(&post_ids)
                        .all(|(s, id)| s.get("segmentId").and_then(Value::as_str) == Some(*id))
                }) {
                    let left_ok = match left_neighbor {
                        None => pos == 0,
                        Some(ln) => {
                            pos > 0
                                && segments[pos - 1].get("segmentId").and_then(Value::as_str)
                                    == Some(ln)
                        }
                    };
                    let right_ok = match right_neighbor {
                        None => pos + post_ids.len() == segments.len(),
                        Some(rn) => {
                            pos + post_ids.len() < segments.len()
                                && segments[pos + post_ids.len()]
                                    .get("segmentId")
                                    .and_then(Value::as_str)
                                    == Some(rn)
                        }
                    };
                    if left_ok && right_ok {
                        segments.splice(pos..pos + post_ids.len(), pre_segs.iter().cloned());
                        return true;
                    }
                }
                return false;
            }
            // Zero-length bridge: locate exact adjacent (left_neighbor, right_neighbor) cut!
            if let (Some(ln), Some(rn)) = (left_neighbor, right_neighbor)
                && let Some(pos) = segments.windows(2).position(|w| {
                    w[0].get("segmentId").and_then(Value::as_str) == Some(ln)
                        && w[1].get("segmentId").and_then(Value::as_str) == Some(rn)
                })
            {
                segments.splice(pos + 1..pos + 1, pre_segs.iter().cloned());
                return true;
            }
            false
        }
        _ => false,
    }
}

fn plan_selection_in_conn(
    conn: &Connection,
    project_id: i64,
    req: &SelectionPreviewRequest,
) -> Result<PlanOutcome> {
    plan_selection(conn, project_id, req, None)
}

// A read-only replay starts on the projected LGZ parent. It must never inherit
// edits, pins, or other managed overlays from the working Final Path.
fn plan_selection(
    conn: &Connection,
    project_id: i64,
    req: &SelectionPreviewRequest,
    replay: Option<&BTreeMap<String, Value>>,
) -> Result<PlanOutcome> {
    let expected_revision = read_revision(conn, project_id)?;
    let (generation, policy_id, _descriptor) =
        resolve_scope_generation(conn, project_id, &req.scope_id, req.generation.as_deref())?;

    // Merge stored masks with request masks.
    let mut masks = load_scope_masks(conn, project_id, &req.scope_id)?;
    for (k, &v) in &req.masks {
        let pair = parse_mask_key(k)?;
        masks.insert(pair, v);
    }
    let masks_public: BTreeMap<String, bool> = masks
        .iter()
        .map(|((f, t), &v)| (format!("{f}:{t}"), v))
        .collect();

    let existing_slots = if replay.is_some() {
        BTreeMap::new()
    } else {
        load_existing_slots(conn, project_id)?
    };
    let all_candidates = load_candidates(conn, &generation)?;
    let cand_by_id: HashMap<&str, &CandidateRecord> = all_candidates
        .iter()
        .map(|c| (c.candidate_id.as_str(), c))
        .collect();
    let hydrated = load_hydrated_set(conn, project_id)?;

    let mut overrides_by_slot: BTreeMap<String, OverrideAction> = BTreeMap::new();
    for ov in &req.overrides {
        overrides_by_slot.insert(ov.slot.clone(), ov.action.clone());
    }

    let original_paths = if replay.is_some() {
        Map::new()
    } else {
        load_project_paths(conn, project_id)?
    };
    let current_paths_sha256 = paths_digest(&original_paths)?;
    let mut baselines = match replay {
        Some(parent) => parent.clone(),
        None => load_grt_final_path_for_project_with_connection(conn, project_id)?,
    };
    let phased =
        crate::phased_assembly::list_project_phased_chr_tracks_with_connection(conn, project_id)?
            .into_iter()
            .map(|t| t.parent_chr_name)
            .collect::<HashSet<_>>();

    // Also protect legacy manual adoptions recorded in v16 table.
    let mut legacy_manual_gaps = HashSet::new();
    if replay.is_none() {
        let mut q = conn.prepare(
            "SELECT json_extract(state_json, '$.locus.target')
             FROM project_refinement_adoption
             WHERE project_id = ?1 AND json_extract(state_json, '$.locus.kind') = 'gap'",
        )?;
        for row in q.query_map([project_id], |r| r.get::<_, Option<String>>(0))? {
            if let Some(target) = row? {
                legacy_manual_gaps.insert(target);
            }
        }
    }

    // Group candidates by chromosome, then by family + physical_slot.
    let mut chrs: BTreeSet<String> = all_candidates.iter().map(|c| c.chr.clone()).collect();
    for slot in existing_slots.values() {
        if let Some(c) = slot.preimage.get("chr").and_then(Value::as_str) {
            chrs.insert(c.to_owned());
        }
    }

    let mut new_paths = original_paths.clone();
    let mut gained = Vec::new();
    let mut lost = Vec::new();
    let mut switched = Vec::new();
    let mut protected = Vec::new();
    let mut conflicts = Vec::new();
    let mut slot_writes = Vec::new();
    let mut slot_deletes = Vec::new();
    let mut changed_chromosomes = Vec::new();
    let mut total_bp_delta = 0i64;
    let mut missing_bytes_set = BTreeSet::new();

    // Precompute reverse dependency map: slot -> dependent slots.
    let mut dependents_of: HashMap<String, Vec<String>> = HashMap::new();
    for slot in existing_slots.values() {
        for dep in &slot.dependencies {
            dependents_of
                .entry(dep.clone())
                .or_default()
                .push(slot.physical_slot.clone());
        }
    }

    let gap_order = policy_order("gap", &policy_id)?;
    let tel_order = policy_order("tel", &policy_id)?;

    for chr in chrs {
        // The cached read model describes the unphased parent even while a
        // track is open. Actual selection/commit still excludes phased paths;
        // the UI also gates both overlays and restore until all tracks close.
        if replay.is_none() && phased.contains(&chr) {
            continue;
        }
        let Some(base_raw) = baselines.remove(&chr) else {
            continue;
        };
        let base_entry = canonicalize_entry(&chr, base_raw)?;
        let base_rows = base_entry["segments"]
            .as_array()
            .context("invalid baseline segments")?;
        let Some(base_offsets) = compute_offsets(base_rows) else {
            continue;
        };

        let mut working_entry = match new_paths.get(&chr) {
            Some(saved) => canonicalize_entry(&chr, saved.clone())?,
            None => base_entry.clone(),
        };
        let before_len = working_entry["totalLength"].as_i64().unwrap_or(0);
        let mut working_rows = working_entry["segments"]
            .as_array()
            .cloned()
            .unwrap_or_default();

        // Collect candidates on this chromosome.
        let mut gap_cands_by_slot: BTreeMap<String, Vec<&CandidateRecord>> = BTreeMap::new();
        let mut tel_cands_by_side: BTreeMap<String, Vec<&CandidateRecord>> = BTreeMap::new();
        for c in all_candidates.iter().filter(|c| c.chr == chr) {
            if c.family == "gap" {
                gap_cands_by_slot
                    .entry(format!("gap:{}", c.locus_key))
                    .or_default()
                    .push(c);
            } else if c.family == "tel" {
                let side = c
                    .proof
                    .get("side")
                    .and_then(Value::as_str)
                    .unwrap_or(if c.op == "prepend_tel" { "L" } else { "R" });
                tel_cands_by_side
                    .entry(side.to_owned())
                    .or_default()
                    .push(c);
            }
        }

        // Slots on this chromosome currently stored.
        let chr_existing: Vec<&ExistingSlot> = existing_slots
            .values()
            .filter(|s| s.preimage.get("chr").and_then(Value::as_str) == Some(chr.as_str()))
            .collect();

        // Step A: Decide which existing slots are protected vs peeled.
        let mut peeled_slots: HashSet<String> = HashSet::new();
        let mut pinned_kept: HashMap<String, &ExistingSlot> = HashMap::new();
        let mut locked_slots: HashSet<String> = HashSet::new();

        // Peel Tel ends BEFORE Gap body edits so body coordinates recover cleanly!
        let mut ordered_existing = chr_existing.clone();
        ordered_existing.sort_by_key(|s| {
            if s.physical_slot.starts_with("tel:") {
                0
            } else {
                1
            }
        });

        for slot in ordered_existing {
            let ov = overrides_by_slot.get(&slot.physical_slot);
            if slot.owner_scope != req.scope_id {
                let takeover = matches!(ov, Some(OverrideAction::Takeover { scope_id, .. }) if scope_id == &req.scope_id);
                if !takeover {
                    locked_slots.insert(slot.physical_slot.clone());
                    protected.push(ProtectedSlotInfo {
                        slot: slot.physical_slot.clone(),
                        chr: chr.clone(),
                        owner_scope: slot.owner_scope.clone(),
                        mode: slot.mode.clone(),
                        reason: "owned_by_other_scope".into(),
                    });
                    continue;
                }
            }
            if slot.mode == "legacy_locked" {
                locked_slots.insert(slot.physical_slot.clone());
                protected.push(ProtectedSlotInfo {
                    slot: slot.physical_slot.clone(),
                    chr: chr.clone(),
                    owner_scope: slot.owner_scope.clone(),
                    mode: slot.mode.clone(),
                    reason: "legacy_locked".into(),
                });
                continue;
            }
            if slot.mode == "none" {
                if matches!(
                    ov,
                    Some(OverrideAction::ResumePriority | OverrideAction::Pin { .. })
                ) {
                    peeled_slots.insert(slot.physical_slot.clone());
                } else {
                    locked_slots.insert(slot.physical_slot.clone());
                    protected.push(ProtectedSlotInfo {
                        slot: slot.physical_slot.clone(),
                        chr: chr.clone(),
                        owner_scope: slot.owner_scope.clone(),
                        mode: slot.mode.clone(),
                        reason: "explicit_undo_tombstone".into(),
                    });
                }
                continue;
            }
            // Check dependents before peeling/changing an active slot.
            if let Some(deps) = dependents_of.get(&slot.physical_slot)
                && !deps.is_empty()
            {
                let would_change = matches!(
                    ov,
                    Some(
                        OverrideAction::Undo
                            | OverrideAction::ClearPin
                            | OverrideAction::Pin { .. }
                    )
                ) || slot
                    .candidate_id
                    .as_deref()
                    .and_then(|cid| cand_by_id.get(cid))
                    .is_some_and(|c| {
                        !masks
                            .get(&(c.family.clone(), c.tool.clone()))
                            .copied()
                            .unwrap_or(true)
                    });
                if would_change {
                    conflicts.push(SelectionConflict {
                        slot: slot.physical_slot.clone(),
                        chr: chr.clone(),
                        kind: "dependent_edit_blocked".into(),
                        message: format!(
                            "Cannot modify {} while dependent edit(s) {:?} are active; undo dependent first.",
                            slot.physical_slot, deps
                        ),
                        blocking: true,
                    });
                    locked_slots.insert(slot.physical_slot.clone());
                    continue;
                }
            }
            if slot.mode == "pin"
                && let Some(cid) = slot.candidate_id.as_deref()
                && let Some(c) = cand_by_id.get(cid)
            {
                let tool_enabled = masks
                    .get(&(c.family.clone(), c.tool.clone()))
                    .copied()
                    .unwrap_or(true);
                if !tool_enabled
                    && !matches!(
                        ov,
                        Some(
                            OverrideAction::ClearPin
                                | OverrideAction::Undo
                                | OverrideAction::ResumePriority
                        )
                    )
                {
                    conflicts.push(SelectionConflict {
                        slot: slot.physical_slot.clone(),
                        chr: chr.clone(),
                        kind: "pinned_tool_disabled".into(),
                        message: format!(
                            "Pinned tool {}:{} on {} was unchecked; pass clear_pin or keep it enabled.",
                            c.family, c.tool, slot.physical_slot
                        ),
                        blocking: true,
                    });
                    locked_slots.insert(slot.physical_slot.clone());
                    pinned_kept.insert(slot.physical_slot.clone(), slot);
                    continue;
                }
                if tool_enabled
                    && !matches!(
                        ov,
                        Some(
                            OverrideAction::ClearPin
                                | OverrideAction::Undo
                                | OverrideAction::ResumePriority
                                | OverrideAction::Pin { .. }
                        )
                    )
                {
                    locked_slots.insert(slot.physical_slot.clone());
                    pinned_kept.insert(slot.physical_slot.clone(), slot);
                    if let Some(sha) = &c.source_sha
                        && !hydrated.contains(sha)
                    {
                        missing_bytes_set.insert(sha.clone());
                    }
                    continue;
                }
            }
            // Attempt to peel managed overlay safely.
            if peel_slot_on_chromosome(&mut working_rows, slot) {
                peeled_slots.insert(slot.physical_slot.clone());
            } else {
                locked_slots.insert(slot.physical_slot.clone());
                protected.push(ProtectedSlotInfo {
                    slot: slot.physical_slot.clone(),
                    chr: chr.clone(),
                    owner_scope: slot.owner_scope.clone(),
                    mode: slot.mode.clone(),
                    reason: "assembly_modified_overlay".into(),
                });
            }
        }

        // Step B: Re-elect Gap edits on recovered body.
        let mut chosen_gaps: Vec<(String, &CandidateRecord, i64, i64, String)> = Vec::new();
        if let Some(cur_offsets) = compute_offsets(&working_rows) {
            for (slot_key, cands) in &gap_cands_by_slot {
                if locked_slots.contains(slot_key) {
                    continue;
                }
                let ov = overrides_by_slot.get(slot_key);
                if matches!(ov, Some(OverrideAction::Undo)) {
                    let prev_slot = existing_slots.get(slot_key);
                    let prev_cid = prev_slot.and_then(|s| s.candidate_id.clone());
                    let prev_tool = prev_cid
                        .as_deref()
                        .and_then(|id| cand_by_id.get(id))
                        .map(|c| c.tool.clone());
                    if prev_cid.is_some() {
                        lost.push(SlotChange {
                            slot: slot_key.clone(),
                            chr: chr.clone(),
                            family: "gap".into(),
                            from_tool: prev_tool,
                            to_tool: None,
                            from_candidate_id: prev_cid,
                            to_candidate_id: None,
                            bp_delta: 0,
                            reason: Some("explicit_undo".into()),
                        });
                    }
                    slot_writes.push(PlannedSlotWrite {
                        physical_slot: slot_key.clone(),
                        owner_scope: req.scope_id.clone(),
                        generation: None,
                        candidate_id: None,
                        mode: "none".into(),
                        preimage: json!({"chr": chr}),
                        postimage: json!({"kind": "none"}),
                        dependencies: Vec::new(),
                        action: "undo".into(),
                        reason: Some("explicit_undo".into()),
                        prior_state: prev_slot
                            .map(|s| json!({"mode": s.mode, "candidate_id": s.candidate_id}))
                            .unwrap_or(Value::Null),
                        next_state: json!({"mode": "none", "candidate_id": null}),
                        source_registration: None,
                    });
                    continue;
                }

                let mut picked: Option<(&CandidateRecord, i64, i64, String)> = None;
                if let Some(OverrideAction::Pin { candidate_id }) = ov {
                    if let Some(&c) = cands.iter().find(|c| c.candidate_id == *candidate_id) {
                        let enabled = masks
                            .get(&("gap".to_owned(), c.tool.clone()))
                            .copied()
                            .unwrap_or(true);
                        if !enabled {
                            conflicts.push(SelectionConflict {
                                slot: slot_key.clone(),
                                chr: chr.clone(),
                                kind: "pin_requires_enabled_tool".into(),
                                message: format!(
                                    "Cannot pin disabled tool gap:{} on {slot_key}",
                                    c.tool
                                ),
                                blocking: true,
                            });
                            continue;
                        }
                        if c.status == "closed"
                            && let Some((a, b)) = check_gap_bounds_on_body(
                                &c.proof,
                                base_rows,
                                &base_offsets,
                                &working_rows,
                                &cur_offsets,
                                &legacy_manual_gaps,
                            )
                        {
                            picked = Some((c, a, b, "pin".into()));
                        }
                    } else {
                        conflicts.push(SelectionConflict {
                            slot: slot_key.clone(),
                            chr: chr.clone(),
                            kind: "unknown_pin_candidate".into(),
                            message: format!("Unknown pin candidate {candidate_id} on {slot_key}"),
                            blocking: true,
                        });
                        continue;
                    }
                } else {
                    for tool in gap_order {
                        if !masks
                            .get(&("gap".to_owned(), tool.clone()))
                            .copied()
                            .unwrap_or(false)
                        {
                            continue;
                        }
                        if let Some(&c) = cands
                            .iter()
                            .find(|c| c.tool == *tool && c.status == "closed")
                            && let Some((a, b)) = check_gap_bounds_on_body(
                                &c.proof,
                                base_rows,
                                &base_offsets,
                                &working_rows,
                                &cur_offsets,
                                &legacy_manual_gaps,
                            )
                        {
                            picked = Some((c, a, b, "priority".into()));
                            break;
                        }
                    }
                }
                if let Some((c, a, b, mode)) = picked {
                    chosen_gaps.push((slot_key.clone(), c, a, b, mode));
                } else if peeled_slots.contains(slot_key) {
                    let prev_slot = existing_slots.get(slot_key);
                    let prev_cid = prev_slot.and_then(|s| s.candidate_id.clone());
                    let prev_tool = prev_cid
                        .as_deref()
                        .and_then(|id| cand_by_id.get(id))
                        .map(|c| c.tool.clone());
                    if prev_cid.is_some() {
                        lost.push(SlotChange {
                            slot: slot_key.clone(),
                            chr: chr.clone(),
                            family: "gap".into(),
                            from_tool: prev_tool,
                            to_tool: None,
                            from_candidate_id: prev_cid,
                            to_candidate_id: None,
                            bp_delta: 0,
                            reason: Some("no_enabled_eligible_candidate".into()),
                        });
                    }
                    slot_deletes.push((
                        slot_key.clone(),
                        prev_slot
                            .map(|s| json!({"mode": s.mode, "candidate_id": s.candidate_id}))
                            .unwrap_or(Value::Null),
                        "mask_disabled_or_no_candidate".into(),
                    ));
                }
            }
        }

        // Reject overlapping Gap intervals on both sides (deterministic, not iteration-order winner).
        chosen_gaps.sort_by_key(|(slot, _, a, b, _)| (*a, *b, slot.clone()));
        let mut overlap_drop = HashSet::new();
        for i in 0..chosen_gaps.len() {
            for j in (i + 1)..chosen_gaps.len() {
                if chosen_gaps[j].2 < chosen_gaps[i].3 {
                    overlap_drop.insert(chosen_gaps[i].0.clone());
                    overlap_drop.insert(chosen_gaps[j].0.clone());
                }
            }
        }
        chosen_gaps.retain(|(slot, _, _, _, _)| {
            if overlap_drop.contains(slot) {
                conflicts.push(SelectionConflict {
                    slot: slot.clone(),
                    chr: chr.clone(),
                    kind: "overlapping_edits".into(),
                    message: format!(
                        "Gap edit {slot} overlaps another candidate interval; left unchanged."
                    ),
                    blocking: false,
                });
                false
            } else {
                true
            }
        });

        // Apply non-overlapping Gap splices in one pass!
        if !chosen_gaps.is_empty()
            && let Some(cur_offsets) = compute_offsets(&working_rows)
        {
            let total_cur = *cur_offsets.last().unwrap_or(&0);
            let mut next_rows = Vec::new();
            let mut cursor = 0i64;
            let retain_span = |dst: &mut Vec<Value>, lo: i64, hi: i64| -> Result<()> {
                if hi <= lo {
                    return Ok(());
                }
                let si = cur_offsets.partition_point(|&o| o <= lo) - 1;
                let sj = cur_offsets.partition_point(|&o| o < hi) - 1;
                for k in si..=sj {
                    let a = cur_offsets[k];
                    let b = cur_offsets[k + 1];
                    dst.push(slice_segment(
                        &working_rows[k],
                        lo.max(a) - a,
                        hi.min(b) - a,
                        b - a,
                    )?);
                }
                Ok(())
            };
            for (slot_key, cand, a, b, mode) in &chosen_gaps {
                retain_span(&mut next_rows, cursor, *a)?;
                let left_neighbor = next_rows
                    .last()
                    .and_then(|s| s.get("segmentId"))
                    .and_then(Value::as_str)
                    .map(str::to_owned);
                let mut pre_segs = Vec::new();
                retain_span(&mut pre_segs, *a, *b)?;
                let mut post_segs = Vec::new();
                let mut src_reg = None;
                let mut rep_len = 0i64;
                if let Some(rep) = cand.proof.get("replacement").filter(|v| v.is_object()) {
                    let native_ds = rep["dataset"].as_str().context("missing gap dataset")?;
                    let contig = rep["contig"].as_str().context("missing gap contig")?;
                    let r_start = rep["start"].as_i64().context("missing gap rep start")?;
                    let r_end = rep["end"].as_i64().context("missing gap rep end")?;
                    let r_len = rep["length"].as_i64().unwrap_or(r_end - r_start + 1);
                    let r_orient = rep["orientation"].as_str().unwrap_or("+");
                    let fasta_sha = cand
                        .source_sha
                        .as_deref()
                        .context("gap replacement lacks source_sha")?;
                    let alias = auto_source_alias(native_ds, fasta_sha);
                    let (ds_start, ds_end) = if r_orient == "-" {
                        (r_end, r_start)
                    } else {
                        (r_start, r_end)
                    };
                    let seg_id = format!(
                        "auto-gap-{}-{}",
                        cand.locus_key,
                        &cand.candidate_id[..cand.candidate_id.len().min(12)]
                    );
                    let seg = json!({
                        "segmentId": seg_id,
                        "type": "ctg",
                        "ctgName": contig,
                        "originId": contig,
                        "datasetName": alias,
                        "start": ds_start,
                        "end": ds_end,
                        "overallLen": r_len,
                        "source": {
                            "dataset": alias,
                            "contig": contig,
                            "start": r_start,
                            "end": r_end,
                            "orientation": r_orient
                        },
                        "refinement": {
                            "family": "gap",
                            "tool": cand.tool,
                            "generation": generation,
                            "candidateId": cand.candidate_id,
                            "gapId": cand.locus_key,
                            "editId": cand.proof.get("edit_id")
                        }
                    });
                    rep_len = r_end - r_start + 1;
                    post_segs.push(seg.clone());
                    next_rows.push(seg);
                    src_reg = Some((
                        alias,
                        contig.to_owned(),
                        native_ds.to_owned(),
                        r_len,
                        fasta_sha.to_owned(),
                    ));
                    if !hydrated.contains(fasta_sha) {
                        missing_bytes_set.insert(fasta_sha.to_owned());
                    }
                }
                let next_start_idx = next_rows.len();
                cursor = *b;
                // Peek right neighbor after b.
                let right_neighbor = if *b < total_cur {
                    let mut tmp_right = Vec::new();
                    let rk = cur_offsets.partition_point(|&o| o <= *b) - 1;
                    let ra = cur_offsets[rk];
                    let rb = cur_offsets[rk + 1];
                    tmp_right.push(slice_segment(
                        &working_rows[rk],
                        (*b).max(ra) - ra,
                        rb - ra,
                        rb - ra,
                    )?);
                    tmp_right[0]
                        .get("segmentId")
                        .and_then(Value::as_str)
                        .map(str::to_owned)
                } else {
                    None
                };
                let _ = next_start_idx;

                let prev_slot = existing_slots.get(slot_key);
                let prev_cid = prev_slot.and_then(|s| s.candidate_id.clone());
                let prev_tool = prev_cid
                    .as_deref()
                    .and_then(|id| cand_by_id.get(id))
                    .map(|c| c.tool.clone());
                let delta = rep_len - (*b - *a);
                if prev_cid.as_deref() != Some(cand.candidate_id.as_str()) {
                    let change = SlotChange {
                        slot: slot_key.clone(),
                        chr: chr.clone(),
                        family: "gap".into(),
                        from_tool: prev_tool,
                        to_tool: Some(cand.tool.clone()),
                        from_candidate_id: prev_cid.clone(),
                        to_candidate_id: Some(cand.candidate_id.clone()),
                        bp_delta: delta,
                        reason: Some(mode.clone()),
                    };
                    if prev_cid.is_none() {
                        gained.push(change);
                    } else {
                        switched.push(change);
                    }
                }
                slot_writes.push(PlannedSlotWrite {
                    physical_slot: slot_key.clone(),
                    owner_scope: req.scope_id.clone(),
                    generation: Some(generation.clone()),
                    candidate_id: Some(cand.candidate_id.clone()),
                    mode: mode.clone(),
                    preimage: json!({"chr": chr, "segments": pre_segs}),
                    postimage: json!({
                        "kind": "gap",
                        "segments": post_segs,
                        "left_neighbor": left_neighbor,
                        "right_neighbor": right_neighbor
                    }),
                    dependencies: Vec::new(),
                    action: if prev_cid.is_none() { "adopt" } else { "switch" }.into(),
                    reason: Some(mode.clone()),
                    prior_state: prev_slot
                        .map(|s| json!({"mode": s.mode, "candidate_id": s.candidate_id}))
                        .unwrap_or(Value::Null),
                    next_state: json!({"mode": mode, "candidate_id": cand.candidate_id, "tool": cand.tool}),
                    source_registration: src_reg,
                });
            }
            retain_span(&mut next_rows, cursor, total_cur)?;
            working_rows = next_rows;
        }

        // Step C: Resolve Tel L & R on the resulting body using anchor certificates + coupled_end_matrix!
        let mut tel_picked: BTreeMap<String, (&CandidateRecord, String)> = BTreeMap::new();
        for side in ["L", "R"] {
            let slot_key = format!("tel:{chr}:{side}");
            if locked_slots.contains(&slot_key) {
                continue;
            }
            let Some(cands) = tel_cands_by_side.get(side) else {
                continue;
            };
            let ov = overrides_by_slot.get(&slot_key);
            if matches!(ov, Some(OverrideAction::Undo)) {
                let prev_slot = existing_slots.get(&slot_key);
                let prev_cid = prev_slot.and_then(|s| s.candidate_id.clone());
                let prev_tool = prev_cid
                    .as_deref()
                    .and_then(|id| cand_by_id.get(id))
                    .map(|c| c.tool.clone());
                if prev_cid.is_some() {
                    lost.push(SlotChange {
                        slot: slot_key.clone(),
                        chr: chr.clone(),
                        family: "tel".into(),
                        from_tool: prev_tool,
                        to_tool: None,
                        from_candidate_id: prev_cid,
                        to_candidate_id: None,
                        bp_delta: 0,
                        reason: Some("explicit_undo".into()),
                    });
                }
                slot_writes.push(PlannedSlotWrite {
                    physical_slot: slot_key.clone(),
                    owner_scope: req.scope_id.clone(),
                    generation: None,
                    candidate_id: None,
                    mode: "none".into(),
                    preimage: json!({"chr": chr, "side": side}),
                    postimage: json!({"kind": "none"}),
                    dependencies: Vec::new(),
                    action: "undo".into(),
                    reason: Some("explicit_undo".into()),
                    prior_state: prev_slot
                        .map(|s| json!({"mode": s.mode, "candidate_id": s.candidate_id}))
                        .unwrap_or(Value::Null),
                    next_state: json!({"mode": "none", "candidate_id": null}),
                    source_registration: None,
                });
                continue;
            }
            let boundary_seg = if side == "L" {
                working_rows.first()
            } else {
                working_rows.last()
            };
            let Some(bseg) = boundary_seg else {
                continue;
            };
            let mut chosen: Option<(&CandidateRecord, String)> = None;
            if let Some(OverrideAction::Pin { candidate_id }) = ov {
                if let Some(&c) = cands.iter().find(|c| c.candidate_id == *candidate_id) {
                    let enabled = masks
                        .get(&("tel".to_owned(), c.tool.clone()))
                        .copied()
                        .unwrap_or(true);
                    if !enabled {
                        conflicts.push(SelectionConflict {
                            slot: slot_key.clone(),
                            chr: chr.clone(),
                            kind: "pin_requires_enabled_tool".into(),
                            message: format!(
                                "Cannot pin disabled tool tel:{} on {slot_key}",
                                c.tool
                            ),
                            blocking: true,
                        });
                        continue;
                    }
                    if c.status == "extended"
                        && c.proof
                            .get("eligible")
                            .and_then(Value::as_bool)
                            .unwrap_or(false)
                        && boundary_matches_anchor(bseg, side, &c.proof["anchor_end"])
                    {
                        chosen = Some((c, "pin".into()));
                    } else {
                        conflicts.push(SelectionConflict {
                            slot: slot_key.clone(),
                            chr: chr.clone(),
                            kind: "anchor_changed".into(),
                            message: format!("Pinned tel candidate on {slot_key} no longer matches current anchor"),
                            blocking: true,
                        });
                    }
                }
            } else {
                for tool in tel_order {
                    if !masks
                        .get(&("tel".to_owned(), tool.clone()))
                        .copied()
                        .unwrap_or(false)
                    {
                        continue;
                    }
                    if let Some(&c) = cands.iter().find(|c| {
                        c.tool == *tool
                            && c.status == "extended"
                            && c.proof
                                .get("eligible")
                                .and_then(Value::as_bool)
                                .unwrap_or(false)
                    }) && boundary_matches_anchor(bseg, side, &c.proof["anchor_end"])
                    {
                        chosen = Some((c, "priority".into()));
                        break;
                    }
                }
            }
            if let Some(pair) = chosen {
                tel_picked.insert(side.to_owned(), pair);
            } else if peeled_slots.contains(&slot_key) {
                let prev_slot = existing_slots.get(&slot_key);
                let prev_cid = prev_slot.and_then(|s| s.candidate_id.clone());
                let prev_tool = prev_cid
                    .as_deref()
                    .and_then(|id| cand_by_id.get(id))
                    .map(|c| c.tool.clone());
                if prev_cid.is_some() {
                    lost.push(SlotChange {
                        slot: slot_key.clone(),
                        chr: chr.clone(),
                        family: "tel".into(),
                        from_tool: prev_tool,
                        to_tool: None,
                        from_candidate_id: prev_cid,
                        to_candidate_id: None,
                        bp_delta: 0,
                        reason: Some("no_enabled_compatible_candidate".into()),
                    });
                }
                slot_deletes.push((
                    slot_key.clone(),
                    prev_slot
                        .map(|s| json!({"mode": s.mode, "candidate_id": s.candidate_id}))
                        .unwrap_or(Value::Null),
                    "mask_disabled_or_anchor_changed".into(),
                ));
            }
        }

        // Check short-chromosome coupled_end_matrix if present!
        if !tel_picked.is_empty() {
            let matrix_opt = tel_picked
                .values()
                .find_map(|(c, _)| c.proof.get("coupled_end_matrix").and_then(Value::as_array));
            if let Some(matrix) = matrix_opt
                && !matrix.is_empty()
            {
                let left_tool = tel_picked.get("L").map(|(c, _)| c.tool.as_str());
                let right_tool = tel_picked.get("R").map(|(c, _)| c.tool.as_str());
                let compatible = matrix.iter().any(|row| {
                    row.get("left").and_then(Value::as_str) == left_tool
                        && row.get("right").and_then(Value::as_str) == right_tool
                        && row.get("compatible").and_then(Value::as_bool) == Some(true)
                });
                if !compatible {
                    for side in tel_picked.keys() {
                        conflicts.push(SelectionConflict {
                            slot: format!("tel:{chr}:{side}"),
                            chr: chr.clone(),
                            kind: "coupled_conflict".into(),
                            message: format!(
                                "Short chromosome {chr} L/R terminal windows interact incompatibly; left unchanged."
                            ),
                            blocking: false,
                        });
                    }
                    tel_picked.clear();
                }
            }
        }

        // Compose [L addition?] + body + [R addition?]!
        for side in ["L", "R"] {
            let Some((cand, mode)) = tel_picked.get(side) else {
                continue;
            };
            let slot_key = format!("tel:{chr}:{side}");
            let add = &cand.proof["addition"];
            let rec_id = add["record_id"]
                .as_str()
                .context("tel addition missing record_id")?;
            let ext_len = add["length"]
                .as_i64()
                .filter(|&n| n > 0)
                .context("tel addition requires positive length")?;
            let fasta_sha = add["fasta_object_sha256"]
                .as_str()
                .or(cand.source_sha.as_deref())
                .context("tel addition missing fasta_object_sha256")?;
            let native_ds = format!("tel:{}", cand.tool);
            let alias = auto_source_alias(&native_ds, fasta_sha);
            let seg_id = format!(
                "auto-tel-{}-{}-{}",
                chr,
                side,
                &cand.candidate_id[..cand.candidate_id.len().min(12)]
            );
            let seg = json!({
                "segmentId": seg_id,
                "type": "ctg",
                "ctgName": rec_id,
                "originId": rec_id,
                "datasetName": alias,
                "start": 1,
                "end": ext_len,
                "overallLen": ext_len,
                "source": {
                    "dataset": alias,
                    "contig": rec_id,
                    "start": 1,
                    "end": ext_len,
                    "orientation": "+"
                },
                "refinement": {
                    "family": "tel",
                    "tool": cand.tool,
                    "side": side,
                    "operation": cand.op,
                    "generation": generation,
                    "candidateId": cand.candidate_id
                }
            });
            if side == "L" {
                working_rows.insert(0, seg);
            } else {
                working_rows.push(seg);
            }
            if !hydrated.contains(fasta_sha) {
                missing_bytes_set.insert(fasta_sha.to_owned());
            }
            let prev_slot = existing_slots.get(&slot_key);
            let prev_cid = prev_slot.and_then(|s| s.candidate_id.clone());
            let prev_tool = prev_cid
                .as_deref()
                .and_then(|id| cand_by_id.get(id))
                .map(|c| c.tool.clone());
            if prev_cid.as_deref() != Some(cand.candidate_id.as_str()) {
                let change = SlotChange {
                    slot: slot_key.clone(),
                    chr: chr.clone(),
                    family: "tel".into(),
                    from_tool: prev_tool,
                    to_tool: Some(cand.tool.clone()),
                    from_candidate_id: prev_cid.clone(),
                    to_candidate_id: Some(cand.candidate_id.clone()),
                    bp_delta: ext_len,
                    reason: Some(mode.clone()),
                };
                if prev_cid.is_none() {
                    gained.push(change);
                } else {
                    switched.push(change);
                }
            }
            slot_writes.push(PlannedSlotWrite {
                physical_slot: slot_key.clone(),
                owner_scope: req.scope_id.clone(),
                generation: Some(generation.clone()),
                candidate_id: Some(cand.candidate_id.clone()),
                mode: mode.clone(),
                preimage: json!({"chr": chr, "side": side, "anchor": cand.proof.get("anchor_end")}),
                postimage: json!({
                    "kind": if side == "L" { "tel_left" } else { "tel_right" },
                    "segment_id": seg_id,
                    "length": ext_len
                }),
                dependencies: Vec::new(),
                action: if prev_cid.is_none() { "adopt" } else { "switch" }.into(),
                reason: Some(mode.clone()),
                prior_state: prev_slot
                    .map(|s| json!({"mode": s.mode, "candidate_id": s.candidate_id}))
                    .unwrap_or(Value::Null),
                next_state: json!({"mode": mode, "candidate_id": cand.candidate_id, "tool": cand.tool}),
                source_registration: Some((
                    alias,
                    rec_id.to_owned(),
                    native_ds,
                    ext_len,
                    fasta_sha.to_owned(),
                )),
            });
        }

        let before_segments = working_entry["segments"].clone();
        working_entry["segments"] = Value::Array(working_rows);
        update_length(&mut working_entry)?;
        if working_entry["segments"] != before_segments {
            if let Some(obj) = working_entry.as_object_mut() {
                obj.remove("q4_sha256");
                obj.remove("serverBaseline");
            }
            let after_len = working_entry["totalLength"].as_i64().unwrap_or(0);
            total_bp_delta += after_len - before_len;
            changed_chromosomes.push(chr.clone());
            new_paths.insert(chr.clone(), working_entry);
        }
    }

    let can_commit = !conflicts.iter().any(|c| c.blocking);
    let token_payload = json!({
        "project_id": project_id,
        "scope_id": req.scope_id,
        "generation": generation,
        "expected_revision": expected_revision,
        "current_paths_sha256": current_paths_sha256,
        "masks": masks_public,
        "overrides": req.overrides,
    });
    let preview_token = canonical_sha256(&token_payload, false)?;
    let preview = SelectionPreview {
        preview_token,
        scope_id: req.scope_id.clone(),
        generation,
        policy_id,
        expected_revision,
        current_paths_sha256,
        masks: masks_public,
        gained,
        lost,
        switched,
        protected,
        conflicts,
        bp_delta: total_bp_delta,
        missing_bytes: missing_bytes_set.into_iter().collect(),
        changed_chromosomes,
        can_commit,
    };

    Ok(PlanOutcome {
        preview,
        new_paths,
        slot_writes,
        slot_deletes,
        normalized_masks: masks,
    })
}

pub fn preview_refinement_selection(
    workspace: &Path,
    project_id: i64,
    req: &SelectionPreviewRequest,
) -> Result<SelectionPreview> {
    let conn = open_workspace_db(&workspace.join("project.sqlite"))?;
    Ok(plan_selection_in_conn(&conn, project_id, req)?.preview)
}

pub fn commit_refinement_selection(
    workspace: &Path,
    project_id: i64,
    req: &SelectionCommitRequest,
) -> Result<SelectionCommitResult> {
    let mut conn = open_workspace_db(&workspace.join("project.sqlite"))?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let result = commit_refinement_selection_in_tx(&tx, project_id, req)?;
    tx.commit()?;
    Ok(result)
}

pub(crate) fn commit_refinement_selection_in_tx(
    tx: &Transaction<'_>,
    project_id: i64,
    req: &SelectionCommitRequest,
) -> Result<SelectionCommitResult> {
    let preview_req = SelectionPreviewRequest {
        scope_id: req.scope_id.clone(),
        generation: req.generation.clone(),
        masks: req.masks.clone(),
        overrides: req.overrides.clone(),
    };
    let outcome = plan_selection_in_conn(tx, project_id, &preview_req)?;
    if outcome.preview.expected_revision != req.expected_revision
        || outcome.preview.preview_token != req.preview_token
    {
        bail!(
            "{CONFLICT_STALE_PREVIEW}: refinement preview is stale (expected rev {}, actual rev {}); reload and preview again",
            req.expected_revision,
            outcome.preview.expected_revision
        );
    }
    if !outcome.preview.can_commit {
        let reasons: Vec<&str> = outcome
            .preview
            .conflicts
            .iter()
            .filter(|c| c.blocking)
            .map(|c| c.message.as_str())
            .collect();
        bail!(
            "refinement selection blocked by conflict(s): {}",
            reasons.join("; ")
        );
    }

    let current_masks = load_scope_masks(tx, project_id, &req.scope_id)?;
    let masks_changed = current_masks != outcome.normalized_masks;
    let idempotent = outcome.preview.changed_chromosomes.is_empty()
        && outcome.preview.gained.is_empty()
        && outcome.preview.lost.is_empty()
        && outcome.preview.switched.is_empty()
        && !masks_changed
        && req.overrides.is_empty();
    if idempotent {
        return Ok(SelectionCommitResult {
            revision: outcome.preview.expected_revision,
            changed_chromosomes: Vec::new(),
            gained: 0,
            lost: 0,
            switched: 0,
            idempotent: true,
            missing_bytes: outcome.preview.missing_bytes,
        });
    }

    let next_rev = outcome.preview.expected_revision + 1;
    tx.execute(
        "INSERT INTO project_ref_revision(project_id, revision) VALUES(?1, ?2)
         ON CONFLICT(project_id) DO UPDATE SET revision = excluded.revision",
        params![project_id, next_rev],
    )?;

    // Activate requested generation head if explicitly switching heads.
    if let Some(ref gen_sha) = req.generation {
        tx.execute(
            "UPDATE project_ref_scope SET active = 0 WHERE project_id = ?1 AND scope_id = ?2",
            params![project_id, req.scope_id],
        )?;
        tx.execute(
            "UPDATE project_ref_scope SET active = 1 WHERE project_id = ?1 AND scope_id = ?2 AND generation = ?3",
            params![project_id, req.scope_id, gen_sha],
        )?;
    }

    // Persist masks.
    for ((fam, tool), enabled) in &outcome.normalized_masks {
        tx.execute(
            "INSERT INTO project_ref_mask(project_id, scope_id, family, tool, enabled)
             VALUES(?1, ?2, ?3, ?4, ?5)
             ON CONFLICT(project_id, scope_id, family, tool) DO UPDATE SET enabled = excluded.enabled",
            params![project_id, req.scope_id, fam, tool, i64::from(*enabled)],
        )?;
    }

    // Apply slot deletes and writes + audit events.
    for (slot_key, prior, reason) in &outcome.slot_deletes {
        tx.execute(
            "DELETE FROM project_ref_slot WHERE project_id = ?1 AND physical_slot = ?2",
            params![project_id, slot_key],
        )?;
        tx.execute(
            "INSERT INTO project_ref_event(project_id, revision, physical_slot, action, scope_id, prior_json, next_json, reason)
             VALUES(?1, ?2, ?3, 'clear', ?4, ?5, 'null', ?6)",
            params![project_id, next_rev, slot_key, req.scope_id, serde_json::to_string(prior)?, reason],
        )?;
    }

    for w in &outcome.slot_writes {
        if let Some((alias, contig, native_ds, len, sha)) = &w.source_registration {
            tx.execute(
                "INSERT INTO project_auto_source(project_id, alias, contig, dataset, length, fasta_sha256)
                 VALUES(?1, ?2, ?3, ?4, ?5, ?6)
                 ON CONFLICT(project_id, alias, contig) DO NOTHING",
                params![project_id, alias, contig, native_ds, len, sha],
            )?;
        }
        tx.execute(
            "INSERT INTO project_ref_slot(
                project_id, physical_slot, owner_scope, generation, candidate_id, mode,
                preimage_json, postimage_json, dependencies_json, revision
             ) VALUES(?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)
             ON CONFLICT(project_id, physical_slot) DO UPDATE SET
                owner_scope = excluded.owner_scope,
                generation = excluded.generation,
                candidate_id = excluded.candidate_id,
                mode = excluded.mode,
                preimage_json = excluded.preimage_json,
                postimage_json = excluded.postimage_json,
                dependencies_json = excluded.dependencies_json,
                revision = excluded.revision",
            params![
                project_id,
                w.physical_slot,
                w.owner_scope,
                w.generation,
                w.candidate_id,
                w.mode,
                serde_json::to_string(&w.preimage)?,
                serde_json::to_string(&w.postimage)?,
                serde_json::to_string(&w.dependencies)?,
                next_rev
            ],
        )?;
        tx.execute(
            "INSERT INTO project_ref_event(project_id, revision, physical_slot, action, scope_id, prior_json, next_json, reason)
             VALUES(?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
            params![
                project_id,
                next_rev,
                w.physical_slot,
                w.action,
                req.scope_id,
                serde_json::to_string(&w.prior_state)?,
                serde_json::to_string(&w.next_state)?,
                w.reason
            ],
        )?;
    }

    if outcome.slot_writes.is_empty() && outcome.slot_deletes.is_empty() && masks_changed {
        tx.execute(
            "INSERT INTO project_ref_event(project_id, revision, physical_slot, action, scope_id, prior_json, next_json, reason)
             VALUES(?1, ?2, '__mask__', 'mask_update', ?3, ?4, ?5, 'tool_mask_updated')",
            params![
                project_id,
                next_rev,
                req.scope_id,
                serde_json::to_string(&current_masks.iter().map(|((f, t), v)| (format!("{f}:{t}"), *v)).collect::<BTreeMap<_, _>>())?,
                serde_json::to_string(&outcome.preview.masks)?,
            ],
        )?;
    }

    if !outcome.preview.changed_chromosomes.is_empty() {
        write_project_paths(tx, project_id, &outcome.new_paths)?;
    }

    Ok(SelectionCommitResult {
        revision: next_rev,
        changed_chromosomes: outcome.preview.changed_chromosomes,
        gained: outcome.preview.gained.len(),
        lost: outcome.preview.lost.len(),
        switched: outcome.preview.switched.len(),
        idempotent: false,
        missing_bytes: outcome.preview.missing_bytes,
    })
}

/// Persist a validated v2 automatic generation descriptor and all its Gap + Tel candidates.
pub(crate) fn persist_auto_generation_v2(
    tx: &Transaction<'_>,
    generation: &str,
    descriptor: &Value,
    objects_dir: &Path,
) -> Result<Vec<String>> {
    let policy = descriptor["policy_id"]
        .as_str()
        .unwrap_or(DEFAULT_POLICY_ID);
    let canonical_desc = String::from_utf8(canonical_utf8_json(descriptor, false)?)?;
    let origin_json = String::from_utf8(canonical_utf8_json(&descriptor["origin"], false)?)?;

    let inserted = tx.execute(
        "INSERT INTO ref_generation(generation, kind, policy, descriptor_json, origin_json)
         VALUES(?1, 'auto', ?2, ?3, ?4)
         ON CONFLICT(generation) DO NOTHING",
        params![generation, policy, canonical_desc, origin_json],
    )?;
    if inserted == 0 {
        let same: bool = tx.query_row(
            "SELECT kind = 'auto' AND policy = ?2 AND descriptor_json = ?3 AND origin_json = ?4
             FROM ref_generation WHERE generation = ?1",
            params![generation, policy, canonical_desc, origin_json],
            |r| r.get(0),
        )?;
        if !same {
            bail!(
                "conflicting canonical descriptor for existing refinement generation {generation}"
            );
        }
    }

    let mut sequence_objects = BTreeSet::new();

    // 1. Index Gap candidates from each Gap variant's Light manifest + server final_path.json.
    if let Some(gap_variants) = descriptor["gap_variants"].as_object() {
        for (tool, variant) in gap_variants {
            let lm_sha = variant["light_manifest"]
                .as_str()
                .context("gap variant missing light_manifest")?;
            let lm: Value = serde_json::from_slice(&fs::read(objects_dir.join(lm_sha))?)?;
            if let Some(seqs) = variant["accepted_sequence_objects"].as_array() {
                for s in seqs {
                    if let Some(h) = s.as_str() {
                        sequence_objects.insert(h.to_owned());
                    }
                }
            }
            let fp_sha = lm["files"]["metadata/refinement/final_path.json"]
                .as_str()
                .context("gap light manifest missing final_path.json")?;
            let prov_sha = lm["files"]["metadata/refinement/provenance.json"]
                .as_str()
                .context("gap light manifest missing provenance.json")?;
            let fp: Value = serde_json::from_slice(&fs::read(objects_dir.join(fp_sha))?)?;
            let prov: Value = serde_json::from_slice(&fs::read(objects_dir.join(prov_sha))?)?;
            let mut src_sha_by_key: HashMap<(String, String), (String, i64)> = HashMap::new();
            if let Some(srcs) = lm["sources"].as_array() {
                for s in srcs {
                    if s["origin"].as_str() == Some(&format!("refinement:{tool}"))
                        && let (Some(ds), Some(ctg), Some(sha), Some(len)) = (
                            s["dataset"].as_str(),
                            s["contig"].as_str(),
                            s["fasta_sha256"].as_str(),
                            s["length"].as_i64(),
                        )
                    {
                        src_sha_by_key
                            .insert((ds.to_owned(), ctg.to_owned()), (sha.to_owned(), len));
                    }
                }
            }
            let edits_by_id: HashMap<&str, &Value> = fp["edits"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|e| e["edit_id"].as_str().map(|id| (id, e)))
                .collect();
            for outcome in prov["gap_outcomes"].as_array().into_iter().flatten() {
                let Some(gap_id) = outcome["gap_id"].as_str() else {
                    continue;
                };
                let chr = outcome["chromosome"].as_str().unwrap_or("");
                let status = outcome["status"].as_str().unwrap_or("unfilled");
                let gap_start = outcome["start"].as_i64().unwrap_or(0);
                let gap_end = outcome["end"].as_i64().unwrap_or(0);
                let edit_ids: Vec<&str> = outcome["edit_ids"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(Value::as_str)
                    .collect();
                let mut proof = json!({
                    "gap_id": gap_id,
                    "chr": chr,
                    "status": status,
                    "reason": outcome.get("reason"),
                    "gap_start": gap_start,
                    "gap_end": gap_end,
                    "eligible": false,
                });
                let mut source_sha: Option<String> = None;
                if status == "closed"
                    && edit_ids.len() == 1
                    && let Some(&edit) = edits_by_id.get(edit_ids[0])
                    && edit["gap_ids"]
                        .as_array()
                        .is_some_and(|g| g.len() == 1 && g[0].as_str() == Some(gap_id))
                {
                    let mut rep_val = Value::Null;
                    if let Some(rep) = edit.get("replacement").filter(|v| v.is_object()) {
                        let ds = rep["dataset"].as_str().unwrap_or("");
                        let ctg = rep["contig"].as_str().unwrap_or("");
                        if let Some((sha, len)) =
                            src_sha_by_key.get(&(ds.to_owned(), ctg.to_owned()))
                        {
                            source_sha = Some(sha.clone());
                            rep_val = json!({
                                "dataset": ds,
                                "contig": ctg,
                                "start": rep["start"],
                                "end": rep["end"],
                                "orientation": rep["orientation"],
                                "length": len
                            });
                        }
                    }
                    proof = json!({
                        "gap_id": gap_id,
                        "chr": chr,
                        "edit_id": edit["edit_id"],
                        "status": "closed",
                        "eligible": true,
                        "start": edit["start"],
                        "end": edit["end"],
                        "gap_start": gap_start,
                        "gap_end": gap_end,
                        "replacement": rep_val
                    });
                }
                let cid = hex_sha(format!("{generation}|gap|{tool}|{lm_sha}|{gap_id}").as_bytes());
                tx.execute(
                    "INSERT INTO ref_candidate(
                        generation, candidate_id, family, tool, version_sha, locus_key, chr, op, status, proof_json, source_sha
                     ) VALUES(?1, ?2, 'gap', ?3, ?4, ?5, ?6, 'replace_gap', ?7, ?8, ?9)
                     ON CONFLICT(generation, candidate_id) DO NOTHING",
                    params![
                        generation,
                        cid,
                        tool,
                        lm_sha,
                        gap_id,
                        chr,
                        status,
                        serde_json::to_string(&proof)?,
                        source_sha
                    ],
                )?;
            }
        }
    }

    // 2. Index Tel candidates from each Tel version's candidate_rows + anchor_certificate.
    if let Some(tel_versions) = descriptor["tel_versions"].as_object() {
        for (vsha, tv) in tel_versions {
            let tool = tv["tool"].as_str().context("tel version missing tool")?;
            let rows_sha = tv["candidate_rows"]
                .as_str()
                .context("tel version missing candidate_rows")?;
            let cert_sha = tv["anchor_certificate"]
                .as_str()
                .context("tel version missing anchor_certificate")?;
            if let Some(seqs) = tv["accepted_sequence_objects"].as_array() {
                for s in seqs {
                    if let Some(h) = s.as_str() {
                        sequence_objects.insert(h.to_owned());
                    }
                }
            }
            let rows_doc: Value = serde_json::from_slice(&fs::read(objects_dir.join(rows_sha))?)?;
            let cert_doc: Value = serde_json::from_slice(&fs::read(objects_dir.join(cert_sha))?)?;
            let cert_by_chr: HashMap<&str, &Value> = cert_doc["chromosomes"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|c| c["chrom"].as_str().map(|name| (name, c)))
                .collect();
            let coupled_map = cert_doc
                .get("coupled_end_matrix")
                .and_then(Value::as_object);

            for row in rows_doc["rows"].as_array().into_iter().flatten() {
                let chrom = row["chrom"].as_str().unwrap_or("");
                let side = row["side"].as_str().unwrap_or("L");
                let eligible = row["eligible"].as_bool().unwrap_or(false);
                let status = if eligible {
                    "extended"
                } else {
                    row["decision"].as_str().unwrap_or("unchanged")
                };
                let op = if side == "L" {
                    "prepend_tel"
                } else {
                    "append_tel"
                };
                let locus_key = format!("{chrom}:{side}");
                let anchor_end = cert_by_chr
                    .get(chrom)
                    .and_then(|c| c.get("ends"))
                    .and_then(|e| e.get(side))
                    .cloned()
                    .unwrap_or(Value::Null);
                let coupled_chr = coupled_map
                    .and_then(|m| m.get(chrom))
                    .cloned()
                    .unwrap_or(Value::Null);
                let source_sha = row
                    .get("addition")
                    .and_then(|a| a.get("fasta_object_sha256"))
                    .and_then(Value::as_str)
                    .map(str::to_owned);
                let mut proof = row.clone();
                if let Some(obj) = proof.as_object_mut() {
                    obj.insert("anchor_end".into(), anchor_end);
                    if !coupled_chr.is_null() {
                        obj.insert("coupled_end_matrix".into(), coupled_chr);
                    }
                    obj.insert("parent".into(), tv["parent"].clone());
                    obj.insert("original_key".into(), tv["original_key"].clone());
                }
                let cid = hex_sha(format!("{generation}|tel|{tool}|{vsha}|{locus_key}").as_bytes());
                tx.execute(
                    "INSERT INTO ref_candidate(
                        generation, candidate_id, family, tool, version_sha, locus_key, chr, op, status, proof_json, source_sha
                     ) VALUES(?1, ?2, 'tel', ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)
                     ON CONFLICT(generation, candidate_id) DO NOTHING",
                    params![
                        generation,
                        cid,
                        tool,
                        vsha,
                        locus_key,
                        chrom,
                        op,
                        status,
                        serde_json::to_string(&proof)?,
                        source_sha
                    ],
                )?;
            }
        }
    }

    Ok(sequence_objects.into_iter().collect())
}

/// Bind a project to an admitted v2 auto generation, mark hydrated sequences, seed masks,
/// and apply initial unified Gap + Tel election without overwriting existing user masks/slots.
pub(crate) fn bind_and_elect_project_auto_v2(
    tx: &Transaction<'_>,
    project_id: i64,
    generation: &str,
    descriptor: &Value,
    hydrated_shas: &[String],
    activate_head: bool,
) -> Result<(bool, usize)> {
    tx.execute(
        "INSERT OR IGNORE INTO project_ref_revision(project_id, revision) VALUES(?1, 0)",
        [project_id],
    )?;
    for sha in hydrated_shas {
        tx.execute(
            "INSERT OR IGNORE INTO project_ref_hydrated(project_id, object_sha) VALUES(?1, ?2)",
            params![project_id, sha],
        )?;
    }

    let already_member: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM project_ref_scope WHERE project_id = ?1 AND scope_id = 'auto' AND generation = ?2)",
        params![project_id, generation],
        |r| r.get(0),
    )?;
    if already_member {
        // Duplicate import only hydrates missing objects; never replays decisions/tombstones!
        return Ok((true, 0));
    }

    let has_active: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM project_ref_scope WHERE project_id = ?1 AND scope_id = 'auto' AND active = 1)",
        [project_id],
        |r| r.get(0),
    )?;
    let should_activate = activate_head || !has_active;
    if should_activate && has_active {
        tx.execute(
            "UPDATE project_ref_scope SET active = 0 WHERE project_id = ?1 AND scope_id = 'auto'",
            [project_id],
        )?;
    }
    tx.execute(
        "INSERT INTO project_ref_scope(project_id, scope_id, generation, active) VALUES(?1, 'auto', ?2, ?3)",
        params![project_id, generation, i64::from(should_activate)],
    )?;

    // Seed default masks ONLY for newly supplied tools that don't yet have a saved mask.
    if let Some(active_map) = descriptor["active_versions"].as_object() {
        for entry in active_map.values() {
            if let (Some(fam), Some(tool)) = (entry["family"].as_str(), entry["tool"].as_str()) {
                tx.execute(
                    "INSERT OR IGNORE INTO project_ref_mask(project_id, scope_id, family, tool, enabled)
                     VALUES(?1, 'auto', ?2, ?3, 1)",
                    params![project_id, fam, tool],
                )?;
            }
        }
    }

    if !should_activate {
        return Ok((false, 0));
    }

    let preview_req = SelectionPreviewRequest {
        scope_id: "auto".into(),
        generation: Some(generation.to_owned()),
        masks: BTreeMap::new(),
        overrides: Vec::new(),
    };
    let outcome = plan_selection_in_conn(tx, project_id, &preview_req)?;
    if !outcome.preview.can_commit {
        return Ok((false, 0));
    }
    let commit_req = SelectionCommitRequest {
        preview_token: outcome.preview.preview_token.clone(),
        expected_revision: outcome.preview.expected_revision,
        scope_id: "auto".into(),
        generation: Some(generation.to_owned()),
        masks: BTreeMap::new(),
        overrides: Vec::new(),
    };
    let committed = commit_refinement_selection_in_tx(tx, project_id, &commit_req)?;
    Ok((false, committed.gained + committed.switched))
}

/// Record an imported manual v3 batch into the unified scope/candidate tables for unified UI/election.
#[allow(clippy::too_many_arguments)]
pub(crate) fn record_manual_scope_v3(
    tx: &Transaction<'_>,
    project_id: i64,
    batch_sha256: &str,
    result_sha256: &str,
    policy_id: &str,
    export_manifest: &Value,
    results: &[Value],
    applied_by_locus: &HashMap<String, (String, Value, Option<Value>)>,
) -> Result<()> {
    let scope_id = format!("manual:{batch_sha256}");
    let gen_input = json!({
        "schema": "cgat.manual-scope-generation.v3",
        "batch_sha256": batch_sha256,
        "result_sha256": result_sha256,
        "policy_id": policy_id,
    });
    let generation = canonical_sha256(&gen_input, false)?;
    let desc = json!({
        "schema": "cgat.manual-scope-generation.v3",
        "batch_sha256": batch_sha256,
        "result_sha256": result_sha256,
        "policy_id": policy_id,
        "loci_count": export_manifest["loci"].as_array().map(|a| a.len()).unwrap_or(0),
    });
    tx.execute(
        "INSERT OR IGNORE INTO ref_generation(generation, kind, policy, descriptor_json, origin_json)
         VALUES(?1, 'manual', ?2, ?3, '{}')",
        params![generation, policy_id, serde_json::to_string(&desc)?],
    )?;
    tx.execute(
        "INSERT OR IGNORE INTO project_ref_scope(project_id, scope_id, generation, active)
         VALUES(?1, ?2, ?3, 1)",
        params![project_id, scope_id, generation],
    )?;
    let revision = read_revision(tx, project_id)?;
    let loci_by_id: HashMap<&str, &Value> = export_manifest["loci"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|l| l["id"].as_str().map(|id| (id, l)))
        .collect();
    for row in results {
        let Some(lid) = row["locus_id"].as_str() else {
            continue;
        };
        let Some(&locus) = loci_by_id.get(lid) else {
            continue;
        };
        let kind = locus["kind"].as_str().unwrap_or("gap");
        let family = family_for_kind(kind)?;
        let tool = row["tool"].as_str().unwrap_or("");
        let status = row["status"].as_str().unwrap_or("no_candidate");
        let chr = locus["chr"].as_str().unwrap_or("");
        let op = match kind {
            "gap" => "replace_gap",
            "tel_left" => "prepend_tel",
            _ => "append_tel",
        };
        let cid = hex_sha(format!("{generation}|manual|{lid}|{tool}").as_bytes());
        let version_key = format!("{batch_sha256}:{tool}");
        // Manual patch payloads are already stored locally in project_refinement_patch,
        // so source_sha is left NULL (never flagged as unhydrated Light auto bytes).
        let source_sha: Option<String> = None;
        tx.execute(
            "INSERT OR IGNORE INTO ref_candidate(
                generation, candidate_id, family, tool, version_sha, locus_key, chr, op, status, proof_json, source_sha
             ) VALUES(?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11)",
            params![
                generation,
                cid,
                family,
                tool,
                version_key,
                lid,
                chr,
                op,
                status,
                serde_json::to_string(row)?,
                source_sha
            ],
        )?;
        tx.execute(
            "INSERT OR IGNORE INTO project_ref_mask(project_id, scope_id, family, tool, enabled)
             VALUES(?1, ?2, ?3, ?4, 1)",
            params![project_id, scope_id, family, tool],
        )?;
        if let Some((applied_tool, original_seg, replacement_seg)) = applied_by_locus.get(lid)
            && applied_tool == tool
        {
            let physical_slot = format!("{family}:{lid}");
            let postimage = match replacement_seg {
                Some(seg) => vec![seg.clone()],
                None => Vec::new(),
            };
            tx.execute(
                "INSERT INTO project_ref_slot(
                    project_id, physical_slot, owner_scope, generation, candidate_id, mode,
                    preimage_json, postimage_json, dependencies_json, revision
                 ) VALUES(?1, ?2, ?3, ?4, ?5, 'priority', ?6, ?7, '[]', ?8)
                 ON CONFLICT(project_id, physical_slot) DO UPDATE SET
                    owner_scope = excluded.owner_scope,
                    generation = excluded.generation,
                    candidate_id = excluded.candidate_id,
                    mode = excluded.mode,
                    preimage_json = excluded.preimage_json,
                    postimage_json = excluded.postimage_json,
                    revision = excluded.revision",
                params![
                    project_id,
                    physical_slot,
                    scope_id,
                    generation,
                    cid,
                    serde_json::to_string(&vec![original_seg])?,
                    serde_json::to_string(&postimage)?,
                    revision
                ],
            )?;
        }
    }
    Ok(())
}

/// The same active-candidate / physical-slot test used for export readiness. Count
/// a missing object only once even when several applied candidates reference it.
pub(crate) fn missing_applied_objects(conn: &Connection, project: i64) -> Result<Vec<String>> {
    let mut stmt = conn.prepare(
        "SELECT DISTINCT c.source_sha FROM project_ref_scope s
         JOIN ref_candidate c ON c.generation=s.generation
         JOIN project_ref_slot slot ON slot.project_id=s.project_id
           AND slot.physical_slot=c.family || ':' || c.locus_key AND slot.candidate_id=c.candidate_id
         WHERE s.project_id=?1 AND s.active=1 AND c.source_sha IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM project_ref_hydrated h
                           WHERE h.project_id=s.project_id AND h.object_sha=c.source_sha)
         ORDER BY c.source_sha",
    )?;
    Ok(stmt
        .query_map([project], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?)
}

/// Bounded read-only view of all unified refinement scopes (auto + manual), masks,
/// candidates, active slots, hydration status, and export readiness for one project.
pub fn list_project_refinement_scopes(workspace: &Path, project_id: i64) -> Result<Value> {
    let conn = open_workspace_db(&workspace.join("project.sqlite"))?;
    let revision = read_revision(&conn, project_id)?;
    let hydrated = load_hydrated_set(&conn, project_id)?;
    let slots = load_existing_slots(&conn, project_id)?;

    let mut scope_stmt = conn.prepare(
        "SELECT s.scope_id, s.generation, s.active, g.kind, g.policy, g.descriptor_json
         FROM project_ref_scope s
         JOIN ref_generation g ON g.generation = s.generation
         WHERE s.project_id = ?1
         ORDER BY CASE WHEN s.scope_id = 'auto' THEN 0 ELSE 1 END, s.scope_id, s.active DESC, s.created_at DESC",
    )?;
    let mut scopes_by_id: BTreeMap<String, Value> = BTreeMap::new();
    let all_missing_bytes = missing_applied_objects(&conn, project_id)?;
    for row in scope_stmt.query_map([project_id], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, i64>(2)? != 0,
            r.get::<_, String>(3)?,
            r.get::<_, String>(4)?,
            r.get::<_, String>(5)?,
        ))
    })? {
        let (scope_id, gen_sha, active, kind, policy, desc_raw) = row?;
        let desc: Value = serde_json::from_str(&desc_raw)?;
        let entry = scopes_by_id.entry(scope_id.clone()).or_insert_with(|| {
            json!({
                "scopeId": scope_id,
                "kind": kind,
                "policyId": policy,
                "activeGeneration": null,
                "history": [],
                "masks": {},
                "gapOrder": policy_order("gap", &policy).unwrap_or_default(),
                "telOrder": policy_order("tel", &policy).unwrap_or_default(),
                "tools": {"gap": [], "tel": []},
                "loci": [],
                "counts": {"gap": {"scheduled": 0, "admitted": 0, "applied": 0}, "tel": {"scheduled": 0, "admitted": 0, "applied": 0}},
            })
        });
        entry["history"].as_array_mut().unwrap().push(json!({
            "generation": gen_sha,
            "active": active,
            "policyId": policy,
        }));
        if active {
            entry["activeGeneration"] = json!(gen_sha);
            let masks = load_scope_masks(&conn, project_id, &scope_id)?;
            entry["masks"] = json!(
                masks
                    .iter()
                    .map(|((f, t), &v)| (format!("{f}:{t}"), v))
                    .collect::<BTreeMap<_, _>>()
            );
            let cands = load_candidates(&conn, &gen_sha)?;
            let mut gap_tools_seen = BTreeSet::new();
            let mut tel_tools_seen = BTreeSet::new();
            let mut loci_map: BTreeMap<(String, String, String), Vec<Value>> = BTreeMap::new();
            for c in &cands {
                if c.family == "gap" {
                    gap_tools_seen.insert(c.tool.clone());
                } else {
                    tel_tools_seen.insert(c.tool.clone());
                }
                let is_hydrated = c
                    .source_sha
                    .as_ref()
                    .map(|s| hydrated.contains(s))
                    .unwrap_or(true);
                let physical_slot = if c.family == "gap" {
                    format!("gap:{}", c.locus_key)
                } else {
                    format!("tel:{}", c.locus_key)
                };
                let slot_state = slots.get(&physical_slot);
                let applied = slot_state.and_then(|s| s.candidate_id.as_deref())
                    == Some(c.candidate_id.as_str());
                let mut candidate = json!({
                    "candidateId": c.candidate_id,
                    "tool": c.tool,
                    "status": c.status,
                    "op": c.op,
                    "hydrated": is_hydrated,
                    "applied": applied,
                    "sourceSha": c.source_sha,
                    "proof": c.proof,
                });
                // The same tool can have several historical Gap manifests. Only
                // the elected candidate links its chromosome to a live version.
                if applied && c.family == "gap" {
                    candidate["appliedVersionSha"] = json!(c.version_sha);
                }
                loci_map
                    .entry((c.chr.clone(), c.family.clone(), physical_slot))
                    .or_default()
                    .push(candidate);
            }
            let gap_ord = policy_order("gap", &policy).unwrap_or(&[]);
            let tel_ord = policy_order("tel", &policy).unwrap_or(&[]);
            entry["tools"]["gap"] = json!(
                gap_ord
                    .iter()
                    .filter(|t| gap_tools_seen.contains(*t)
                        || masks.contains_key(&("gap".into(), (*t).clone())))
                    .map(|t| json!({
                        "tool": t,
                        "enabled": masks.get(&("gap".into(), t.clone())).copied().unwrap_or(false),
                    }))
                    .collect::<Vec<_>>()
            );
            entry["tools"]["tel"] = json!(
                tel_ord
                    .iter()
                    .filter(|t| tel_tools_seen.contains(*t)
                        || masks.contains_key(&("tel".into(), (*t).clone())))
                    .map(|t| json!({
                        "tool": t,
                        "enabled": masks.get(&("tel".into(), t.clone())).copied().unwrap_or(false),
                    }))
                    .collect::<Vec<_>>()
            );

            let mut loci_out = Vec::new();
            let mut gap_admitted = 0usize;
            let mut gap_applied = 0usize;
            let mut tel_admitted = 0usize;
            let mut tel_applied = 0usize;
            for ((chr, fam, physical_slot), mut rows) in loci_map {
                let ord = if fam == "gap" { gap_ord } else { tel_ord };
                rows.sort_by_key(|r| {
                    let t = r["tool"].as_str().unwrap_or("");
                    ord.iter().position(|x| x == t).unwrap_or(ord.len())
                });
                let has_admitted = rows
                    .iter()
                    .any(|r| matches!(r["status"].as_str(), Some("closed" | "extended")));
                let slot_state = slots.get(&physical_slot);
                let active_cid = slot_state.and_then(|s| s.candidate_id.clone());
                let active_tool = active_cid.as_deref().and_then(|cid| {
                    rows.iter()
                        .find(|r| r["candidateId"].as_str() == Some(cid))
                        .and_then(|r| r["tool"].as_str())
                        .map(str::to_owned)
                });
                if fam == "gap" {
                    if has_admitted {
                        gap_admitted += 1;
                    }
                    if active_tool.is_some() {
                        gap_applied += 1;
                    }
                } else {
                    if has_admitted {
                        tel_admitted += 1;
                    }
                    if active_tool.is_some() {
                        tel_applied += 1;
                    }
                }
                loci_out.push(json!({
                    "slot": physical_slot,
                    "chr": chr,
                    "family": fam,
                    "ownerScope": slot_state.map(|s| s.owner_scope.as_str()),
                    "mode": slot_state.map(|s| s.mode.as_str()).unwrap_or("priority"),
                    "activeCandidateId": active_cid,
                    "activeTool": active_tool,
                    "candidates": rows,
                }));
            }
            entry["loci"] = Value::Array(loci_out);
            entry["counts"] = json!({
                "gap": {
                    "scheduled": gap_tools_seen.len(),
                    "admitted": gap_admitted,
                    "applied": gap_applied,
                },
                "tel": {
                    "scheduled": tel_tools_seen.len(),
                    "admitted": tel_admitted,
                    "applied": tel_applied,
                },
            });
            if let Some(attempts) = desc.get("attempts") {
                entry["attempts"] = attempts.clone();
            }
        }
    }

    let scopes: Vec<Value> = scopes_by_id.into_values().collect();
    let patch_bytes_available = all_missing_bytes.is_empty();
    let _ = LEGACY_POLICY_ID;
    Ok(json!({
        "projectId": project_id,
        "revision": revision,
        "policyId": DEFAULT_POLICY_ID,
        "scopes": scopes,
        "hydration": {
            "preview": true,
            "patchBytesAvailable": patch_bytes_available,
            "missingSequenceObjects": all_missing_bytes,
        }
    }))
}
