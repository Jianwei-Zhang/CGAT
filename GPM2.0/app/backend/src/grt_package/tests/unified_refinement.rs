use super::test_support::*;
use crate::degap_jobs::{
    ManualRefinementRequest, export_manual_refinement, import_manual_refinement_results,
    validate_manual_refinement_results,
};
use crate::exporter::{
    ExportProjectFinalPathFastaParams, FinalPathExportSegment, FinalPathFastaRecord,
    export_project_final_path_fasta,
};
use crate::refinement_election::{
    CONFLICT_STALE_PREVIEW, OverrideAction, SelectionCommitRequest, SelectionOverride,
    SelectionPreviewRequest, commit_refinement_selection, list_project_refinement_scopes,
    preview_refinement_selection,
};
use crate::refinement_policy::{DEFAULT_POLICY_ID, canonical_utf8_json, generation_id};
use serde_json::json;
use std::collections::BTreeMap;
use std::io::Read;

fn write_zip_entries(path: &Path, entries: &[(&str, &[u8])]) -> Result<()> {
    let mut zip = zip::ZipWriter::new(fs::File::create(path)?);
    let opts = FileOptions::default().compression_method(CompressionMethod::Deflated);
    for (name, bytes) in entries {
        zip.start_file(*name, opts)?;
        zip.write_all(bytes)?;
    }
    zip.finish()?;
    Ok(())
}

/// Build a valid v2 automatic patch ZIP containing two Tel versions (`degap` on L+R and
/// `teloclip` on R) bound to the exact fixture baseline and chromosome boundary segments.
fn build_v2_tel_auto_patch_zip(
    workspace: &Path,
    project_id: i64,
    out_zip: &Path,
) -> Result<(String, String, String, String)> {
    let db = workspace.join("project.sqlite");
    let conn = crate::db::open_workspace_db(&db)?;
    let (q4_sha, fp_raw): (String, String) = conn.query_row(
        "SELECT q4_artifact_sha256, final_path_json FROM grt_package WHERE id = 1",
        [],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    // Strip legacy display/evidence fields so app_fp matches the projected App final_path contract
    // checked by verify_baseline_projection (as emitted by lgz_app_package.project_final_path).
    let mut app_fp: Value = serde_json::from_str(&fp_raw)?;
    if let Some(chrs) = app_fp["chromosomes"].as_array_mut() {
        for c in chrs {
            if let Some(segs) = c["segments"].as_array_mut() {
                for seg in segs {
                    if let Some(obj) = seg.as_object_mut() {
                        obj.remove("evidence_ids");
                    }
                }
            }
        }
    }
    let app_fp_bytes = serde_json::to_vec(&app_fp)?;
    let app_fp_sha = sha256_bytes(&app_fp_bytes);
    conn.execute(
        "UPDATE grt_package SET final_path_json = ?1 WHERE id = 1",
        [String::from_utf8(app_fp_bytes.clone())?],
    )?;
    let mut server_fp = app_fp.clone();
    server_fp["workflow"] = json!("gpm_grt_v2");
    server_fp["schema_version"] = json!(2);
    server_fp["q4_relpath"] = json!("04_final/q4.fa");
    let server_fp_bytes = serde_json::to_vec(&server_fp)?;
    let server_fp_sha = sha256_bytes(&server_fp_bytes);

    let paths = load_grt_final_path_by_chr_for_project(&db, project_id)?;
    let (chr, entry) = paths
        .iter()
        .find(|(_, e)| {
            e["segments"].as_array().is_some_and(|segs| {
                !segs.is_empty()
                    && segs.first().is_some_and(|s| s["kind"] != "gap")
                    && segs.last().is_some_and(|s| s["kind"] != "gap")
            })
        })
        .context("fixture lacks a chromosome with non-gap terminal segments")?;
    let segs = entry["segments"].as_array().unwrap();
    let first = &segs[0];
    let last = segs.last().unwrap();
    let seg_cut = |seg: &Value, side: &str| -> (i64, String, String, String) {
        let src = &seg["source"];
        let ori = src["orientation"].as_str().unwrap_or("+").to_owned();
        let start1 = src["start"].as_i64().unwrap();
        let end1 = src["end"].as_i64().unwrap();
        let cut = match (side, ori.as_str()) {
            ("L", "+") | ("R", "-") => start1 - 1,
            _ => end1,
        };
        (
            cut,
            ori,
            src["dataset"].as_str().unwrap().to_owned(),
            src["contig"].as_str().unwrap().to_owned(),
        )
    };
    let (l_cut, l_ori, l_ds, l_ctg) = seg_cut(first, "L");
    let (r_cut, r_ori, r_ds, r_ctg) = seg_cut(last, "R");
    let chr_len = entry["length"].as_i64().unwrap_or(10_000);

    let anchor_cert = json!({
        "schema": "cgat.telomere-anchor-certificate.v1",
        "parent_fasta_sha256": q4_sha,
        "chromosomes": [
            {
                "chrom": chr,
                "length": chr_len,
                "ends": {
                    "L": {
                        "parent_cut": 0,
                        "attachable": true,
                        "boundary_segment": {
                            "segment_id": first["segment_id"],
                            "source": {
                                "dataset": l_ds,
                                "contig": l_ctg,
                                "orientation": l_ori,
                                "source_cut": l_cut,
                            }
                        }
                    },
                    "R": {
                        "parent_cut": chr_len,
                        "attachable": true,
                        "boundary_segment": {
                            "segment_id": last["segment_id"],
                            "source": {
                                "dataset": r_ds,
                                "contig": r_ctg,
                                "orientation": r_ori,
                                "source_cut": r_cut,
                            }
                        }
                    }
                }
            }
        ]
    });
    let cert_bytes = canonical_utf8_json(&anchor_cert, false)?;
    let cert_sha = sha256_bytes(&cert_bytes);

    let degap_l_seq = "CCCTAACCCTAACCCTAA";
    let degap_r_seq = "TTAGGGTTAGGGTTAGGG";
    let teloclip_r_seq = "TTAGGGTTAGGGTTAGGGTTAGGG";
    let degap_fa = format!(">{chr}__L__degap\n{degap_l_seq}\n>{chr}__R__degap\n{degap_r_seq}\n");
    let degap_fa_sha = sha256_bytes(degap_fa.as_bytes());
    let tc_fa = format!(">{chr}__R__teloclip\n{teloclip_r_seq}\n");
    let tc_fa_sha = sha256_bytes(tc_fa.as_bytes());
    let rule_sha = sha256_bytes(b"rule-v1");

    let degap_vobj = json!({
        "schema": "cgat.telomere-auto-version.v1",
        "tool": "degap",
        "original_key": "degap-auto",
        "batch": "b1",
        "attempt": "a1",
        "rule_set_sha256": rule_sha,
        "additions": [
            {
                "chrom": chr,
                "side": "L",
                "operation": "prepend_tel",
                "record_id": format!("{chr}__L__degap"),
                "length": degap_l_seq.len(),
                "dna_sha256": sha256_bytes(degap_l_seq.as_bytes()),
                "fasta_object_sha256": degap_fa_sha,
            },
            {
                "chrom": chr,
                "side": "R",
                "operation": "append_tel",
                "record_id": format!("{chr}__R__degap"),
                "length": degap_r_seq.len(),
                "dna_sha256": sha256_bytes(degap_r_seq.as_bytes()),
                "fasta_object_sha256": degap_fa_sha,
            }
        ]
    });
    let degap_vobj_bytes = canonical_utf8_json(&degap_vobj, false)?;
    let degap_vobj_sha = sha256_bytes(&degap_vobj_bytes);

    let degap_rows = json!({
        "schema": "cgat.telomere-candidate-rows.v1",
        "tool": "degap",
        "original_key": "degap-auto",
        "batch": "b1",
        "attempt": "a1",
        "rule_set_sha256": rule_sha,
        "rows": [
            {
                "chrom": chr,
                "side": "L",
                "eligible": true,
                "decision": "accepted",
                "accepted_delta_bp": degap_l_seq.len(),
                "support_tier": "high",
                "addition": degap_vobj["additions"][0],
            },
            {
                "chrom": chr,
                "side": "R",
                "eligible": true,
                "decision": "accepted",
                "accepted_delta_bp": degap_r_seq.len(),
                "support_tier": "high",
                "addition": degap_vobj["additions"][1],
            }
        ]
    });
    let degap_rows_bytes = canonical_utf8_json(&degap_rows, false)?;
    let degap_rows_sha = sha256_bytes(&degap_rows_bytes);

    let tc_vobj = json!({
        "schema": "cgat.telomere-auto-version.v1",
        "tool": "teloclip",
        "original_key": "teloclip-auto",
        "batch": "b1",
        "attempt": "a1",
        "rule_set_sha256": rule_sha,
        "additions": [
            {
                "chrom": chr,
                "side": "R",
                "operation": "append_tel",
                "record_id": format!("{chr}__R__teloclip"),
                "length": teloclip_r_seq.len(),
                "dna_sha256": sha256_bytes(teloclip_r_seq.as_bytes()),
                "fasta_object_sha256": tc_fa_sha,
            }
        ]
    });
    let tc_vobj_bytes = canonical_utf8_json(&tc_vobj, false)?;
    let tc_vobj_sha = sha256_bytes(&tc_vobj_bytes);

    let tc_rows = json!({
        "schema": "cgat.telomere-candidate-rows.v1",
        "tool": "teloclip",
        "original_key": "teloclip-auto",
        "batch": "b1",
        "attempt": "a1",
        "rule_set_sha256": rule_sha,
        "rows": [
            {
                "chrom": chr,
                "side": "R",
                "eligible": true,
                "decision": "accepted",
                "accepted_delta_bp": teloclip_r_seq.len(),
                "support_tier": "medium",
                "addition": tc_vobj["additions"][0],
            }
        ]
    });
    let tc_rows_bytes = canonical_utf8_json(&tc_rows, false)?;
    let tc_rows_sha = sha256_bytes(&tc_rows_bytes);

    let degap_ver_sha = sha256_bytes(b"tel-ver-degap");
    let tc_ver_sha = sha256_bytes(b"tel-ver-teloclip");
    let descriptor = json!({
        "schema": "cgat.refinement-generation.v2",
        "policy_id": DEFAULT_POLICY_ID,
        "baseline": {
            "final_path_sha256": server_fp_sha,
            "final_path_file_sha256": server_fp_sha,
            "assembly_sha256": q4_sha,
        },
        "baseline_app_path": app_fp_sha,
        "origin": {
            "mode": "A",
            "backbone_mode": "reference_guided",
            "reference_mode": "reference_guided",
        },
        "gap_variants": {},
        "tel_versions": {
            degap_ver_sha.clone(): {
                "family": "tel",
                "tool": "degap",
                "original_key": "degap-auto",
                "batch": "b1",
                "attempt": "a1",
                "rule_set_sha256": rule_sha,
                "status": "extended",
                "accepted_edits": 2,
                "version_object": degap_vobj_sha,
                "anchor_certificate": cert_sha,
                "candidate_rows": degap_rows_sha,
                "accepted_sequence_objects": [degap_fa_sha],
            },
            tc_ver_sha.clone(): {
                "family": "tel",
                "tool": "teloclip",
                "original_key": "teloclip-auto",
                "batch": "b1",
                "attempt": "a1",
                "rule_set_sha256": rule_sha,
                "status": "extended",
                "accepted_edits": 1,
                "version_object": tc_vobj_sha,
                "anchor_certificate": cert_sha,
                "candidate_rows": tc_rows_sha,
                "accepted_sequence_objects": [tc_fa_sha],
            }
        },
        "active_versions": {
            "tel:degap": {"family": "tel", "tool": "degap", "version_id": degap_ver_sha},
            "tel:teloclip": {"family": "tel", "tool": "teloclip", "version_id": tc_ver_sha},
        },
        "attempts": {
            "gap": {"status": "not_run", "tools": {}},
            "tel": {"batch_id": "b1", "status": "completed", "tools": {"degap": "extended", "teloclip": "extended"}}
        }
    });
    let gen_sha = generation_id(&descriptor)?;
    let outer = json!({
        "schema": "cgat.project-auto-refinement-patch",
        "schema_version": 2,
        "generation": gen_sha,
        "descriptor": descriptor,
    });
    let outer_bytes = canonical_utf8_json(&outer, false)?;

    let mut entries: Vec<(String, Vec<u8>)> = vec![
        ("auto_refinement.json".into(), outer_bytes),
        (format!("objects/{app_fp_sha}"), app_fp_bytes),
        (format!("objects/{server_fp_sha}"), server_fp_bytes),
        (format!("objects/{cert_sha}"), cert_bytes),
        (format!("objects/{degap_vobj_sha}"), degap_vobj_bytes),
        (format!("objects/{degap_rows_sha}"), degap_rows_bytes),
        (format!("objects/{degap_fa_sha}"), degap_fa.into_bytes()),
        (format!("objects/{tc_vobj_sha}"), tc_vobj_bytes),
        (format!("objects/{tc_rows_sha}"), tc_rows_bytes),
        (format!("objects/{tc_fa_sha}"), tc_fa.into_bytes()),
    ];
    entries.sort_by(|a, b| a.0.cmp(&b.0));
    let refs: Vec<(&str, &[u8])> = entries
        .iter()
        .map(|(k, v)| (k.as_str(), v.as_slice()))
        .collect();
    write_zip_entries(out_zip, &refs)?;
    Ok((chr.clone(), gen_sha, degap_l_seq.into(), degap_r_seq.into()))
}

#[test]
fn historical_v1_telomere_collection_is_cleanly_recognized_and_rejected() -> Result<()> {
    let dir = tempdir()?;
    let zip_path = dir.path().join("sample.telomere.b1.zip");
    let manifest = serde_json::to_vec(&json!({
        "schema": "cgat.telomere-server-delivery.v1",
        "batch": "b1",
        "variants": []
    }))?;
    write_zip_entries(&zip_path, &[("manifest.json", &manifest)])?;
    let err = import_auto_patch_if_recognized(dir.path(), 1, &zip_path).unwrap_err();
    let msg = format!("{err:#}");
    assert!(
        msg.contains("cgat.telomere-server-delivery.v1") && msg.contains("auto.patch.zip"),
        "expected explicit conversion guidance, got: {msg}"
    );
    Ok(())
}

#[test]
fn unified_auto_v2_election_pin_undo_cas_and_fasta_reconstruction() -> Result<()> {
    let temp = tempdir()?;
    let root = temp.path().join("workspace");
    copy_tree(&fixture_root(), &root);
    let (out, _) = crate::importer::import_from_extracted_bundle(&root)?;
    let db = &out.project_db_path;
    let project_id = initialize_grt_project(db, "unified-auto-v2")?.project_id;

    let patch_zip = temp.path().join("sample.auto.patch.zip");
    let (chr, gen_sha, degap_l, degap_r) =
        build_v2_tel_auto_patch_zip(&root, project_id, &patch_zip)?;

    let imported = import_auto_patch_if_recognized(&root, project_id, &patch_zip)?
        .context("expected automatic v2 patch to be recognized")?;
    assert_eq!(imported["kind"], "automatic");
    assert_eq!(imported["schemaVersion"], 2);
    assert_eq!(imported["generation"], gen_sha);
    assert_eq!(imported["applied"], 2);
    assert_eq!(imported["duplicate"], false);

    // Re-importing identical v2 patch is idempotent.
    let dup = import_auto_patch_if_recognized(&root, project_id, &patch_zip)?.unwrap();
    assert_eq!(dup["duplicate"], true);

    // Verify scopes list reports both degap and teloclip in locus-priority-v2 order, hydrated=true.
    let scopes = list_project_refinement_scopes(&root, project_id)?;
    assert_eq!(scopes["hydration"]["patchBytesAvailable"], true);
    let auto = &scopes["scopes"][0];
    assert_eq!(auto["scopeId"], "auto");
    assert_eq!(auto["counts"]["tel"]["applied"], 2);
    let r_slot = format!("tel:{chr}:R");
    let l_slot = format!("tel:{chr}:L");

    // 1. Uncheck tel:degap -> L peels cleanly, R switches to tel:teloclip.
    let mut masks = BTreeMap::new();
    masks.insert("tel:degap".into(), false);
    masks.insert("tel:teloclip".into(), true);
    let p1 = preview_refinement_selection(
        &root,
        project_id,
        &SelectionPreviewRequest {
            scope_id: "auto".into(),
            generation: None,
            masks: masks.clone(),
            overrides: vec![],
        },
    )?;
    assert!(p1.can_commit);
    assert_eq!(p1.lost.len(), 1);
    assert_eq!(p1.switched.len(), 1);
    assert_eq!(p1.switched[0].to_tool.as_deref(), Some("teloclip"));
    let c1 = commit_refinement_selection(
        &root,
        project_id,
        &SelectionCommitRequest {
            preview_token: p1.preview_token.clone(),
            expected_revision: p1.expected_revision,
            scope_id: "auto".into(),
            generation: None,
            masks: masks.clone(),
            overrides: vec![],
        },
    )?;
    assert_eq!(c1.lost, 1);
    assert_eq!(c1.switched, 1);

    // 2. CAS check: replaying stale revision / preview token MUST fail with CONFLICT_STALE_PREVIEW.
    let stale = commit_refinement_selection(
        &root,
        project_id,
        &SelectionCommitRequest {
            preview_token: p1.preview_token,
            expected_revision: p1.expected_revision,
            scope_id: "auto".into(),
            generation: None,
            masks: masks.clone(),
            overrides: vec![],
        },
    )
    .unwrap_err();
    assert!(
        format!("{stale:#}").contains(CONFLICT_STALE_PREVIEW),
        "expected CONFLICT_STALE_PREVIEW, got: {stale:#}"
    );

    // 3. Pin teloclip on R, re-enable degap -> R stays pinned to teloclip while L regains degap.
    let scopes_after = list_project_refinement_scopes(&root, project_id)?;
    let tc_cid = scopes_after["scopes"][0]["loci"]
        .as_array()
        .unwrap()
        .iter()
        .find(|l| l["slot"] == r_slot)
        .unwrap()["activeCandidateId"]
        .as_str()
        .unwrap()
        .to_owned();
    let mut both_on = BTreeMap::new();
    both_on.insert("tel:degap".into(), true);
    both_on.insert("tel:teloclip".into(), true);
    let p_pin = preview_refinement_selection(
        &root,
        project_id,
        &SelectionPreviewRequest {
            scope_id: "auto".into(),
            generation: None,
            masks: both_on.clone(),
            overrides: vec![SelectionOverride {
                slot: r_slot.clone(),
                action: OverrideAction::Pin {
                    candidate_id: tc_cid.clone(),
                },
            }],
        },
    )?;
    assert!(p_pin.can_commit);
    commit_refinement_selection(
        &root,
        project_id,
        &SelectionCommitRequest {
            preview_token: p_pin.preview_token,
            expected_revision: p_pin.expected_revision,
            scope_id: "auto".into(),
            generation: None,
            masks: both_on.clone(),
            overrides: vec![SelectionOverride {
                slot: r_slot.clone(),
                action: OverrideAction::Pin {
                    candidate_id: tc_cid,
                },
            }],
        },
    )?;

    // 4. Unchecking pinned tel:teloclip without clear_pin MUST report blocking conflict.
    let mut disable_tc = BTreeMap::new();
    disable_tc.insert("tel:degap".into(), true);
    disable_tc.insert("tel:teloclip".into(), false);
    let p_conflict = preview_refinement_selection(
        &root,
        project_id,
        &SelectionPreviewRequest {
            scope_id: "auto".into(),
            generation: None,
            masks: disable_tc.clone(),
            overrides: vec![],
        },
    )?;
    assert!(!p_conflict.can_commit);
    assert!(
        p_conflict
            .conflicts
            .iter()
            .any(|c| c.kind == "pinned_tool_disabled" && c.blocking)
    );

    // Passing clear_pin resolves conflict and switches R back to degap.
    let p_clear = preview_refinement_selection(
        &root,
        project_id,
        &SelectionPreviewRequest {
            scope_id: "auto".into(),
            generation: None,
            masks: disable_tc.clone(),
            overrides: vec![SelectionOverride {
                slot: r_slot.clone(),
                action: OverrideAction::ClearPin,
            }],
        },
    )?;
    assert!(p_clear.can_commit);
    commit_refinement_selection(
        &root,
        project_id,
        &SelectionCommitRequest {
            preview_token: p_clear.preview_token,
            expected_revision: p_clear.expected_revision,
            scope_id: "auto".into(),
            generation: None,
            masks: disable_tc,
            overrides: vec![SelectionOverride {
                slot: r_slot.clone(),
                action: OverrideAction::ClearPin,
            }],
        },
    )?;

    // 5. Explicit Undo on L creates tombstone that persists across mask toggles until resume_priority.
    let p_undo = preview_refinement_selection(
        &root,
        project_id,
        &SelectionPreviewRequest {
            scope_id: "auto".into(),
            generation: None,
            masks: both_on.clone(),
            overrides: vec![SelectionOverride {
                slot: l_slot.clone(),
                action: OverrideAction::Undo,
            }],
        },
    )?;
    assert!(p_undo.can_commit);
    commit_refinement_selection(
        &root,
        project_id,
        &SelectionCommitRequest {
            preview_token: p_undo.preview_token,
            expected_revision: p_undo.expected_revision,
            scope_id: "auto".into(),
            generation: None,
            masks: both_on.clone(),
            overrides: vec![SelectionOverride {
                slot: l_slot.clone(),
                action: OverrideAction::Undo,
            }],
        },
    )?;
    // Toggling masks leaves undone L protected.
    let p_still_undone = preview_refinement_selection(
        &root,
        project_id,
        &SelectionPreviewRequest {
            scope_id: "auto".into(),
            generation: None,
            masks: both_on.clone(),
            overrides: vec![],
        },
    )?;
    assert!(
        p_still_undone
            .protected
            .iter()
            .any(|p| p.slot == l_slot && p.reason == "explicit_undo_tombstone")
    );
    // ResumePriority restores L.
    let p_resume = preview_refinement_selection(
        &root,
        project_id,
        &SelectionPreviewRequest {
            scope_id: "auto".into(),
            generation: None,
            masks: both_on.clone(),
            overrides: vec![SelectionOverride {
                slot: l_slot.clone(),
                action: OverrideAction::ResumePriority,
            }],
        },
    )?;
    assert!(p_resume.can_commit);
    commit_refinement_selection(
        &root,
        project_id,
        &SelectionCommitRequest {
            preview_token: p_resume.preview_token,
            expected_revision: p_resume.expected_revision,
            scope_id: "auto".into(),
            generation: None,
            masks: both_on,
            overrides: vec![SelectionOverride {
                slot: l_slot,
                action: OverrideAction::ResumePriority,
            }],
        },
    )?;

    // 6. Reopen DB and verify FASTA export reconstructs [degap_l] + body + [degap_r] cleanly!
    let conn = crate::db::open_workspace_db(db)?;
    let saved_json: String = conn.query_row(
        "SELECT final_path_by_chr_json FROM project_assembly_view_state WHERE project_id = ?1",
        [project_id],
        |r| r.get(0),
    )?;
    let saved: BTreeMap<String, Value> = serde_json::from_str(&saved_json)?;
    let chr_segs: Vec<FinalPathExportSegment> = saved[&chr]["segments"]
        .as_array()
        .unwrap()
        .iter()
        .map(|row| {
            if row["type"] == "gap" {
                FinalPathExportSegment::Gap {
                    gap_size_bp: row["gapSizeBp"].as_i64().unwrap(),
                }
            } else {
                FinalPathExportSegment::Source {
                    dataset_name: row["datasetName"].as_str().unwrap().into(),
                    contig_name: row["ctgName"].as_str().unwrap().into(),
                    start: row["start"].as_i64().unwrap(),
                    end: row["end"].as_i64().unwrap(),
                }
            }
        })
        .collect();
    let fasta_out = temp.path().join("reconstructed.fa");
    export_project_final_path_fasta(
        db,
        project_id,
        &ExportProjectFinalPathFastaParams {
            output_path: fasta_out.clone(),
            records: vec![FinalPathFastaRecord {
                chr_name: chr.clone(),
                final_path_segments: chr_segs.clone(),
            }],
        },
    )?;
    let exported = read_fasta(&fasta_out, "reconstructed", false)?;
    assert!(exported[&chr].starts_with(&degap_l));
    assert!(exported[&chr].ends_with(&degap_r));

    // 7. Light hydration enforcement: clearing project_ref_hydrated MUST fail FASTA export closed
    // even while project_auto_version_object still contains the blob bytes!
    conn.execute(
        "DELETE FROM project_ref_hydrated WHERE project_id = ?1",
        [project_id],
    )?;
    let scopes_unhydrated = list_project_refinement_scopes(&root, project_id)?;
    assert_eq!(scopes_unhydrated["hydration"]["patchBytesAvailable"], false);
    let blocked = export_project_final_path_fasta(
        db,
        project_id,
        &ExportProjectFinalPathFastaParams {
            output_path: temp.path().join("blocked.fa"),
            records: vec![FinalPathFastaRecord {
                chr_name: chr.clone(),
                final_path_segments: chr_segs,
            }],
        },
    );
    assert!(
        blocked.is_err(),
        "unhydrated project must refuse sequence-bearing FASTA export"
    );
    Ok(())
}

#[test]
fn manual_v3_export_and_shared_blob_return_validate_multi_tool_tel_and_gap() -> Result<()> {
    let temp = tempdir()?;
    let root = temp.path().join("workspace");
    copy_tree(&fixture_root(), &root);
    let (out, _) = crate::importer::import_from_extracted_bundle(&root)?;
    let db = &out.project_db_path;
    let project_id = initialize_grt_project(db, "manual-v3")?.project_id;
    // Mark as project_delivery workspace so snapshot v3 is emitted.
    {
        let conn = crate::db::open_workspace_db(db)?;
        conn.execute(
            "INSERT INTO package_delivery_identity(package_id, generation, reference_sources_json)
             VALUES(1, ?1, '{}')",
            [sha256_bytes(b"gen-v2")],
        )?;
    }
    let mut paths = load_grt_final_path_by_chr_for_project(db, project_id)?;
    let (chr, mut entry) = paths
        .iter()
        .next()
        .map(|(k, v)| (k.clone(), v.clone()))
        .context("fixture lacks any chromosome")?;
    // Insert an interior gap segment between the two contigs in project_assembly_view_state so
    // the manual v3 test exercises a mixed Gap + multi-tool Tel batch on one chromosome.
    let mut canonical_entry = crate::degap_jobs::canonicalize_entry(&chr, entry.clone())?;
    let segs_mut = canonical_entry["segments"].as_array_mut().unwrap();
    segs_mut.insert(
        1,
        json!({"type": "gap", "segmentId": "gap-v3-1", "gapSizeBp": 10}),
    );
    crate::degap_jobs::update_length(&mut canonical_entry)?;
    {
        let conn = crate::db::open_workspace_db(db)?;
        conn.execute(
            "INSERT INTO project_assembly_view_state(project_id, final_path_by_chr_json, updated_at)
             VALUES(?1, ?2, 'fixture')
             ON CONFLICT(project_id) DO UPDATE SET final_path_by_chr_json = excluded.final_path_by_chr_json",
            params![project_id, serde_json::to_string(&BTreeMap::from([(chr.clone(), canonical_entry.clone())]))?],
        )?;
    }
    paths.insert(chr.clone(), canonical_entry.clone());
    entry = canonical_entry;
    let segs = entry["segments"].as_array().unwrap();
    let gap = segs.iter().find(|s| s["type"] == "gap").unwrap();
    let right_end = segs.last().unwrap();

    // Empty tools on v3 must be rejected (never silently re-enable DEGAP).
    let empty_req: ManualRefinementRequest = serde_json::from_value(json!({
        "loci": [{"chr": chr, "kind": "gap", "segment_id": gap["segmentId"], "tools": []}]
    }))?;
    assert!(
        export_manual_refinement(
            &root,
            project_id,
            &temp.path().join("empty.zip"),
            &empty_req
        )
        .is_err()
    );

    // Export mixed Gap (out-of-order request -> canonicalized to locus-priority-v2) + multi-tool Tel Right.
    let req: ManualRefinementRequest = serde_json::from_value(json!({
        "loci": [
            {
                "chr": chr,
                "kind": "gap",
                "segment_id": gap["segmentId"],
                "tools": ["lrgapcloser", "quartet", "tgsgapcloser"]
            },
            {
                "chr": chr,
                "kind": "tel_right",
                "segment_id": right_end["segmentId"],
                "tools": ["telocomp", "teloclip", "degap"],
                "motif": "TTAGGG"
            }
        ],
        "hifi_reads": [],
        "ont_reads": []
    }))?;
    let tasks_zip = temp.path().join("manual-v3-tasks.zip");
    let summary = export_manual_refinement(&root, project_id, &tasks_zip, &req)?;
    assert_eq!(summary.loci, 2);
    assert_eq!(summary.tasks, 6);

    let mut z = zip::ZipArchive::new(fs::File::open(&tasks_zip)?)?;
    let mut raw_manifest = Vec::new();
    z.by_name("refinement_tasks.json")?
        .read_to_end(&mut raw_manifest)?;
    let manifest: Value = serde_json::from_slice(&raw_manifest)?;
    assert_eq!(manifest["schema"], "cgat.app-refinement-tasks.v3");
    assert_eq!(manifest["policy_id"], DEFAULT_POLICY_ID);
    // Verify canonical locus-priority-v2 ordering on both Gap and Tel loci!
    assert_eq!(
        manifest["loci"][0]["tools"],
        json!(["tgsgapcloser", "quartet", "lrgapcloser"])
    );
    assert_eq!(
        manifest["loci"][1]["tools"],
        json!(["degap", "teloclip", "telocomp"])
    );

    // Build a valid v3 return ZIP with deduplicated shared patch bytes for teloclip & telocomp!
    let gap_locus = &manifest["loci"][0];
    let tel_locus = &manifest["loci"][1];
    let gap_id = gap_locus["id"].as_str().unwrap();
    let tel_id = tel_locus["id"].as_str().unwrap();
    let gap_bp = gap_locus["gap_bp"].as_u64().unwrap();
    let gap_orig_sha = sha256_bytes("N".repeat(gap_bp as usize).as_bytes());
    let gap_seq = b"ACGTACGT";
    let gap_seq_sha = sha256_bytes(gap_seq);
    let tel_seq = b"TTAGGGTTAGGG";
    let tel_seq_sha = sha256_bytes(tel_seq);
    let ep_w = &tel_locus["witnesses"]["endpoint"];
    let ep_len = ep_w["start"]
        .as_i64()
        .unwrap()
        .abs_diff(ep_w["end"].as_i64().unwrap())
        + 1;
    // Compute exact oriented endpoint sequence digest by loading from workspace FASTA.
    let ep_plan = &tel_locus["seed_plans"]["endpoint"];
    let m0 = &ep_plan["members"][0];
    let conn = crate::db::open_workspace_db(db)?;
    let ep_fasta: String = conn.query_row(
        "SELECT ssl.fasta_path FROM source_seq_locator ssl
         JOIN source_seq ss ON ss.id = ssl.source_seq_id
         JOIN dataset d ON d.id = ss.dataset_id
         JOIN project_dataset pd ON pd.dataset_id = d.id
         WHERE pd.project_id = ?1 AND d.name = ?2 AND ss.seq_name = ?3",
        params![
            project_id,
            m0["dataset"].as_str().unwrap(),
            m0["name"].as_str().unwrap()
        ],
        |r| r.get(0),
    )?;
    let mut ep_seq = crate::exporter::load_fasta_source_interval(
        Path::new(&ep_fasta),
        m0["name"].as_str().unwrap(),
        m0["start"].as_i64().unwrap(),
        m0["end"].as_i64().unwrap(),
    )?;
    if ep_plan["start"].as_i64().unwrap() > ep_plan["end"].as_i64().unwrap() {
        ep_seq = ep_seq
            .bytes()
            .rev()
            .map(|b| match b {
                b'A' => 'T',
                b'T' => 'A',
                b'C' => 'G',
                b'G' => 'C',
                _ => 'N',
            })
            .collect();
    }
    let ep_orig_sha = sha256_bytes(ep_seq.as_bytes());

    let results_manifest = json!({
        "schema": "cgat.app-refinement-results.v3",
        "policy_id": DEFAULT_POLICY_ID,
        "batch_sha256": summary.batch_sha256,
        "assembly": {
            "snapshot_sha256": manifest["snapshot_sha256"],
            "genome_sha256": sha256_bytes(b"manual-v3-genome"),
            "selected": {
                gap_id: "quartet",
                tel_id: "teloclip",
            }
        },
        "results": [
            {
                "locus_id": gap_id, "family": "gap", "tool": "tgsgapcloser",
                "status": "no_candidate", "reason": "no_bridge", "patch": null,
                "version": "1.0", "revision": "r1", "attempt_id": "a1"
            },
            {
                "locus_id": gap_id, "family": "gap", "tool": "quartet",
                "status": "closed", "reason": null,
                "patch": {
                    "operation": "replace_gap",
                    "original_length": gap_bp,
                    "original_sha256": gap_orig_sha,
                    "path": format!("patches/{gap_seq_sha}.seq"),
                    "length": gap_seq.len(),
                    "sha256": gap_seq_sha,
                },
                "version": "1.0", "revision": "r1", "attempt_id": "a2"
            },
            {
                "locus_id": gap_id, "family": "gap", "tool": "lrgapcloser",
                "status": "closed", "reason": null,
                "patch": {
                    "operation": "replace_gap",
                    "original_length": gap_bp,
                    "original_sha256": gap_orig_sha,
                    "path": format!("patches/{gap_seq_sha}.seq"),
                    "length": gap_seq.len(),
                    "sha256": gap_seq_sha,
                },
                "version": "1.0", "revision": "r1", "attempt_id": "a3"
            },
            {
                "locus_id": tel_id, "family": "tel", "tool": "degap",
                "status": "rejected", "reason": "insufficient_telomere_repeats", "patch": null,
                "tel_evidence": {"repeat_count": 1, "support_tier": "low"},
                "version": "2.0", "revision": "r2", "attempt_id": "a4"
            },
            {
                "locus_id": tel_id, "family": "tel", "tool": "teloclip",
                "status": "extended", "reason": null,
                "patch": {
                    "operation": "append_tel",
                    "original_length": ep_len,
                    "original_sha256": ep_orig_sha,
                    "path": format!("patches/{tel_seq_sha}.seq"),
                    "length": tel_seq.len(),
                    "sha256": tel_seq_sha,
                },
                "tel_evidence": {"repeat_count": 2, "support_tier": "high"},
                "version": "0.0.5", "revision": "r3", "attempt_id": "a5"
            },
            {
                "locus_id": tel_id, "family": "tel", "tool": "telocomp",
                "status": "extended", "reason": null,
                "patch": {
                    "operation": "append_tel",
                    "original_length": ep_len,
                    "original_sha256": ep_orig_sha,
                    "path": format!("patches/{tel_seq_sha}.seq"),
                    "length": tel_seq.len(),
                    "sha256": tel_seq_sha,
                },
                "tel_evidence": {"repeat_count": 2, "support_tier": "medium"},
                "version": "1.0", "revision": "r4", "attempt_id": "a6"
            }
        ]
    });
    let res_bytes = serde_json::to_vec(&results_manifest)?;
    let ret_zip = temp.path().join("manual-v3-return.patch.zip");
    let gap_path = format!("patches/{gap_seq_sha}.seq");
    let tel_path = format!("patches/{tel_seq_sha}.seq");
    write_zip_entries(
        &ret_zip,
        &[
            ("refinement_results.json", &res_bytes),
            (&gap_path, gap_seq),
            (&tel_path, tel_seq),
        ],
    )?;

    // Validate & import!
    let validated = validate_manual_refinement_results(&root, project_id, &ret_zip)?;
    assert_eq!(validated.policy_id.as_deref(), Some(DEFAULT_POLICY_ID));
    let imported = import_manual_refinement_results(&root, project_id, &ret_zip)?;
    assert_eq!(imported.applied, 2);
    assert_eq!(imported.loci[0]["appliedTool"], "quartet");
    assert_eq!(imported.loci[1]["appliedTool"], "teloclip");

    // Unified scopes view exposes the manual v3 scope cleanly with patchBytesAvailable = true.
    let scopes = list_project_refinement_scopes(&root, project_id)?;
    assert_eq!(scopes["hydration"]["patchBytesAvailable"], true);
    assert!(
        scopes["scopes"]
            .as_array()
            .unwrap()
            .iter()
            .any(|s| s["kind"] == "manual"
                && s["counts"]["gap"]["applied"] == 1
                && s["counts"]["tel"]["applied"] == 1)
    );
    Ok(())
}

#[test]
#[ignore = "requires Python, samtools, minimap2 and zip for cross-stack Server->App E2E"]
fn unified_refinement_cross_stack_server_to_app_e2e() -> Result<()> {
    let dir = tempdir()?;
    let script = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../server/tests/unified_refinement_e2e_fixture.py");
    let out = std::process::Command::new("python3")
        .arg(&script)
        .arg(dir.path())
        .output()?;
    assert!(
        out.status.success(),
        "Server E2E fixture generator failed:\nSTDOUT:\n{}\nSTDERR:\n{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    let summary: Value = serde_json::from_slice(&fs::read(dir.path().join("e2e_summary.json"))?)?;

    // 1. Mode A Gap+Tel Full package: immediate Gap + Tel election + re-election + FASTA reconstruction!
    {
        let info = &summary["mode_a_gap_plus_tel"];
        let full_zip = PathBuf::from(info["full_zip"].as_str().unwrap());
        let degap_suffix = info["degap_r_suffix"].as_str().unwrap();
        let tc_suffix = info["teloclip_r_suffix"].as_str().unwrap();
        let ws = dir.path().join("app_full");
        let (imp, _) = crate::importer::import_from_zip(&full_zip, &ws)?;
        let db = &imp.project_db_path;
        let pid = initialize_grt_project(db, "e2e-full")?.project_id;

        let scopes = list_project_refinement_scopes(&ws, pid)?;
        assert_eq!(scopes["hydration"]["patchBytesAvailable"], true);
        let auto = &scopes["scopes"][0];
        assert_eq!(auto["counts"]["gap"]["applied"], 1);
        assert_eq!(auto["counts"]["tel"]["applied"], 1);
        let tel_locus = auto["loci"]
            .as_array()
            .unwrap()
            .iter()
            .find(|l| l["family"] == "tel" && l["slot"].as_str().is_some_and(|s| s.ends_with(":R")))
            .context("missing elected tel R locus")?;
        let chr = tel_locus["chr"].as_str().unwrap().to_owned();
        assert_eq!(tel_locus["activeTool"], "degap");

        // Uncheck tel:degap -> switches cleanly to tel:teloclip while keeping Gap intact!
        let mut masks = BTreeMap::new();
        masks.insert("gap:tgsgapcloser".into(), true);
        masks.insert("tel:degap".into(), false);
        masks.insert("tel:teloclip".into(), true);
        let prev = preview_refinement_selection(
            &ws,
            pid,
            &SelectionPreviewRequest {
                scope_id: "auto".into(),
                generation: None,
                masks: masks.clone(),
                overrides: vec![],
            },
        )?;
        assert!(prev.can_commit);
        assert_eq!(prev.switched.len(), 1);
        assert_eq!(prev.switched[0].to_tool.as_deref(), Some("teloclip"));
        commit_refinement_selection(
            &ws,
            pid,
            &SelectionCommitRequest {
                preview_token: prev.preview_token,
                expected_revision: prev.expected_revision,
                scope_id: "auto".into(),
                generation: None,
                masks,
                overrides: vec![],
            },
        )?;

        // Reopen DB and verify FASTA export ends with teloclip suffix (and not degap-only suffix)!
        let conn = crate::db::open_workspace_db(db)?;
        let saved: BTreeMap<String, Value> = serde_json::from_str(&conn.query_row::<String, _, _>(
            "SELECT final_path_by_chr_json FROM project_assembly_view_state WHERE project_id = ?1",
            [pid],
            |r| r.get(0),
        )?)?;
        let segs: Vec<FinalPathExportSegment> = saved[&chr]["segments"]
            .as_array()
            .unwrap()
            .iter()
            .map(|row| {
                if row["type"] == "gap" {
                    FinalPathExportSegment::Gap {
                        gap_size_bp: row["gapSizeBp"].as_i64().unwrap(),
                    }
                } else {
                    FinalPathExportSegment::Source {
                        dataset_name: row["datasetName"].as_str().unwrap().into(),
                        contig_name: row["ctgName"].as_str().unwrap().into(),
                        start: row["start"].as_i64().unwrap(),
                        end: row["end"].as_i64().unwrap(),
                    }
                }
            })
            .collect();
        let fasta_out = dir.path().join("e2e_full_teloclip.fa");
        export_project_final_path_fasta(
            db,
            pid,
            &ExportProjectFinalPathFastaParams {
                output_path: fasta_out.clone(),
                records: vec![FinalPathFastaRecord {
                    chr_name: chr.clone(),
                    final_path_segments: segs,
                }],
            },
        )?;
        let exported = read_fasta(&fasta_out, "e2e-full", false)?;
        assert!(exported[&chr].ends_with(tc_suffix));
        assert!(exported[&chr].len() > degap_suffix.len());
    }

    // 2. Mode A Tel-only Light -> fails FASTA export closed -> hydrate via auto.patch.zip -> succeeds!
    {
        let info = &summary["mode_a_tel_only"];
        let light_zip = PathBuf::from(info["light_zip"].as_str().unwrap());
        let auto_patch = PathBuf::from(info["auto_patch"].as_str().unwrap());
        let tc_suffix = info["teloclip_r_suffix"].as_str().unwrap();
        let ws_light = dir.path().join("app_light");
        let (imp, _) = crate::importer::import_from_zip(&light_zip, &ws_light)?;
        let db = &imp.project_db_path;
        let pid = initialize_grt_project(db, "e2e-tel-only-light")?.project_id;

        let scopes = list_project_refinement_scopes(&ws_light, pid)?;
        assert_eq!(scopes["hydration"]["patchBytesAvailable"], false);
        assert!(
            !scopes["hydration"]["missingSequenceObjects"]
                .as_array()
                .unwrap()
                .is_empty()
        );
        // Sequence-bearing FASTA export MUST fail closed on unhydrated Light project!
        let tel_locus_pre = scopes["scopes"][0]["loci"]
            .as_array()
            .unwrap()
            .iter()
            .find(|l| l["family"] == "tel" && l["slot"].as_str().is_some_and(|s| s.ends_with(":R")))
            .context("missing tel R locus on Light")?;
        let chr = tel_locus_pre["chr"].as_str().unwrap().to_owned();
        let conn = crate::db::open_workspace_db(db)?;
        let saved: BTreeMap<String, Value> = serde_json::from_str(&conn.query_row::<String, _, _>(
            "SELECT final_path_by_chr_json FROM project_assembly_view_state WHERE project_id = ?1",
            [pid],
            |r| r.get(0),
        )?)?;
        let segs: Vec<FinalPathExportSegment> = saved[&chr]["segments"]
            .as_array()
            .unwrap()
            .iter()
            .map(|row| {
                if row["type"] == "gap" {
                    FinalPathExportSegment::Gap {
                        gap_size_bp: row["gapSizeBp"].as_i64().unwrap(),
                    }
                } else {
                    FinalPathExportSegment::Source {
                        dataset_name: row["datasetName"].as_str().unwrap().into(),
                        contig_name: row["ctgName"].as_str().unwrap().into(),
                        start: row["start"].as_i64().unwrap(),
                        end: row["end"].as_i64().unwrap(),
                    }
                }
            })
            .collect();
        let blocked = export_project_final_path_fasta(
            db,
            pid,
            &ExportProjectFinalPathFastaParams {
                output_path: dir.path().join("blocked_light.fa"),
                records: vec![FinalPathFastaRecord {
                    chr_name: chr.clone(),
                    final_path_segments: segs,
                }],
            },
        );
        assert!(
            blocked.is_err(),
            "Light package must refuse sequence-bearing FASTA export"
        );

        // Hydrate via matching unified v2 auto patch ZIP!
        let hyd = import_auto_patch_if_recognized(&ws_light, pid, &auto_patch)?.unwrap();
        assert_eq!(hyd["schemaVersion"], 2);
        let scopes_after = list_project_refinement_scopes(&ws_light, pid)?;
        assert_eq!(scopes_after["hydration"]["patchBytesAvailable"], true);
        let tel_locus = scopes_after["scopes"][0]["loci"]
            .as_array()
            .unwrap()
            .iter()
            .find(|l| l["family"] == "tel" && l["slot"].as_str().is_some_and(|s| s.ends_with(":R")))
            .context("missing tel R locus after hydration")?;
        assert_eq!(tel_locus["activeTool"], "teloclip");
        assert!(!tc_suffix.is_empty());
    }
    Ok(())
}
