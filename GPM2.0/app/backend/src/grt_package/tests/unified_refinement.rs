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

    let view = load_grt_project_view_for_project(db, project_id)?;
    let projected = view.auto_final_path_by_chr[&chr]
        .as_ref()
        .expect("verified telomeres");
    let segs = projected["segments"].as_array().unwrap();
    assert_eq!(
        segs.first().unwrap()["refinement"]["operation"],
        "prepend_tel"
    );
    assert_eq!(
        segs.last().unwrap()["refinement"]["operation"],
        "append_tel"
    );
    assert_eq!(
        segs.len(),
        view.final_path_by_chr[&chr]["segments"]
            .as_array()
            .unwrap()
            .len()
            + 2
    );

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

    assert!(
        load_grt_project_view_for_project(db, project_id)?.auto_final_path_by_chr[&chr].is_none(),
        "a pinned alternative is not CGAT Auto"
    );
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

    // 2. Mode A Tel-only Light -> pre-hydrated refinement bytes, still fails FASTA export closed
    //    (raw de novo FASTAs absent), and importing auto.patch.zip on top is cleanly idempotent!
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
        assert_eq!(scopes["hydration"]["patchBytesAvailable"], true);
        assert_eq!(
            scopes["hydration"]["missingSequenceObjects"]
                .as_array()
                .unwrap()
                .len(),
            0
        );
        // Sequence-bearing FASTA export MUST still fail closed on Light because raw de novo FASTAs are absent!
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

        // Importing the matching unified v2 auto patch ZIP on an already-hydrated Light package is idempotent.
        let hyd = import_auto_patch_if_recognized(&ws_light, pid, &auto_patch)?.unwrap();
        assert_eq!(hyd["schemaVersion"], 2);
        assert_eq!(hyd["duplicate"], true);
        assert_eq!(hyd["sequenceObjectsAdded"], 0);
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

struct ProjectDeliveryV2Fixture {
    chr: String,
    degap_fa_sha: String,
    tc_fa_sha: String,
    degap_l_seq: String,
    degap_r_seq: String,
    teloclip_r_seq: String,
    auto_patch_zip: PathBuf,
}

fn materialize_frozen_app_bundle(fixture_name: &str, target: &Path) -> Result<()> {
    let fixture = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/fixtures/grt_contract_v3")
        .join(fixture_name);
    let data: Value = serde_json::from_slice(&fs::read(fixture)?)?;
    for (name, content) in data["files"].as_object().unwrap() {
        let path = target.join(name);
        fs::create_dir_all(path.parent().unwrap())?;
        fs::write(path, content.as_str().unwrap())?;
    }
    Ok(())
}

/// Attach a v2 `project_versions/` payload (and matching `.auto.patch.zip`) onto an extracted
/// `frozen_app_no_fasta` or `frozen_app_full` bundle, with caller-controlled `omitted_sequences`.
fn attach_v2_project_delivery_payload(
    bundle_root: &Path,
    full: bool,
    omitted_override: Option<Vec<String>>,
    omit_sequence_files_from_objects: bool,
    auto_patch_zip: &Path,
) -> Result<ProjectDeliveryV2Fixture> {
    let app_path = bundle_root.join("metadata/grt_app_manifest.json");
    let mut app: Value = serde_json::from_slice(&fs::read(&app_path)?)?;
    let fp_path = bundle_root.join("metadata/grt_final_path.json");
    let app_fp_bytes = fs::read(&fp_path)?;
    let app_fp_sha = sha256_bytes(&app_fp_bytes);
    let app_fp: Value = serde_json::from_slice(&app_fp_bytes)?;
    let q4_sha = app["q4_artifact_sha256"].as_str().unwrap().to_owned();

    let mut server_fp = app_fp.clone();
    server_fp["workflow"] = json!("gpm_grt_precomputed_v2");
    server_fp["schema_version"] = json!("1");
    server_fp["q4_relpath"] = json!("grt/q/q4.fa");
    let server_fp_bytes = canonical_utf8_json(&server_fp, false)?;
    let server_fp_sha = sha256_bytes(&server_fp_bytes);

    let chr_entry = &app_fp["chromosomes"][0];
    let chr = chr_entry["chr"].as_str().unwrap().to_owned();
    let chr_len = chr_entry["q4_length"].as_i64().unwrap();
    let seg = &chr_entry["segments"][0];
    let src = &seg["source"];
    let ori = src["orientation"].as_str().unwrap().to_owned();
    let start1 = src["start"].as_i64().unwrap();
    let end1 = src["end"].as_i64().unwrap();
    let (l_cut, r_cut) = if ori == "-" {
        (end1, start1 - 1)
    } else {
        (start1 - 1, end1)
    };
    let ds = src["dataset"].as_str().unwrap().to_owned();
    let ctg = src["contig"].as_str().unwrap().to_owned();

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
                            "segment_id": seg["segment_id"],
                            "source": {
                                "dataset": ds,
                                "contig": ctg,
                                "orientation": ori,
                                "source_cut": l_cut,
                            }
                        }
                    },
                    "R": {
                        "parent_cut": chr_len,
                        "attachable": true,
                        "boundary_segment": {
                            "segment_id": seg["segment_id"],
                            "source": {
                                "dataset": ds,
                                "contig": ctg,
                                "orientation": ori,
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

    let degap_l_seq = "CCCTAACCCTAACCCTAA".to_owned();
    let degap_r_seq = "TTAGGGTTAGGGTTAGGG".to_owned();
    let teloclip_r_seq = "TTAGGGTTAGGGTTAGGGTTAGGG".to_owned();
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

    let degap_ver_sha = sha256_bytes(b"tel-ver-degap-light-test");
    let tc_ver_sha = sha256_bytes(b"tel-ver-teloclip-light-test");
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
            "reference_mode": "reference",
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
            "gap": {"batch_id": null, "status": null, "tools": {}},
            "tel": {"batch_id": "b1", "parent_id": "lgz", "parent_tx": server_fp_sha, "status": "published", "tools": {}}
        }
    });
    let gen_sha = generation_id(&descriptor)?;

    // Build matching standalone .auto.patch.zip (always contains all metadata + sequences).
    let patch_outer = json!({
        "schema": "cgat.project-auto-refinement-patch",
        "schema_version": 2,
        "generation": gen_sha,
        "descriptor": descriptor,
    });
    let patch_outer_bytes = canonical_utf8_json(&patch_outer, false)?;
    let mut patch_entries: Vec<(String, Vec<u8>)> = vec![
        ("auto_refinement.json".into(), patch_outer_bytes),
        (format!("objects/{app_fp_sha}"), app_fp_bytes.clone()),
        (format!("objects/{server_fp_sha}"), server_fp_bytes.clone()),
        (format!("objects/{cert_sha}"), cert_bytes.clone()),
        (
            format!("objects/{degap_vobj_sha}"),
            degap_vobj_bytes.clone(),
        ),
        (
            format!("objects/{degap_rows_sha}"),
            degap_rows_bytes.clone(),
        ),
        (
            format!("objects/{degap_fa_sha}"),
            degap_fa.as_bytes().to_vec(),
        ),
        (format!("objects/{tc_vobj_sha}"), tc_vobj_bytes.clone()),
        (format!("objects/{tc_rows_sha}"), tc_rows_bytes.clone()),
        (format!("objects/{tc_fa_sha}"), tc_fa.as_bytes().to_vec()),
    ];
    patch_entries.sort_by(|a, b| a.0.cmp(&b.0));
    let patch_refs: Vec<(&str, &[u8])> = patch_entries
        .iter()
        .map(|(k, v)| (k.as_str(), v.as_slice()))
        .collect();
    write_zip_entries(auto_patch_zip, &patch_refs)?;

    // Populate project_versions/objects and project_versions/index.json.
    let pv_objects = bundle_root.join("project_versions/objects");
    fs::create_dir_all(&pv_objects)?;
    let mut objects_map = BTreeMap::<String, String>::new();
    objects_map.insert(app_fp_sha.clone(), "metadata/grt_final_path.json".into());
    let mut embedded_blobs: Vec<(&str, &[u8])> = vec![
        (&server_fp_sha, &server_fp_bytes),
        (&cert_sha, &cert_bytes),
        (&degap_vobj_sha, &degap_vobj_bytes),
        (&degap_rows_sha, &degap_rows_bytes),
        (&tc_vobj_sha, &tc_vobj_bytes),
        (&tc_rows_sha, &tc_rows_bytes),
    ];
    if !omit_sequence_files_from_objects {
        embedded_blobs.push((&degap_fa_sha, degap_fa.as_bytes()));
        embedded_blobs.push((&tc_fa_sha, tc_fa.as_bytes()));
    }
    for (sha, bytes) in embedded_blobs {
        fs::write(pv_objects.join(sha), bytes)?;
        objects_map.insert(sha.to_owned(), format!("project_versions/objects/{sha}"));
    }

    let omitted_sequences = omitted_override.unwrap_or_default();
    let mut index_doc = json!({
        "schema": "cgat.project-delivery",
        "schema_version": 2,
        "mode": if full { "full" } else { "light" },
        "generation": gen_sha,
        "descriptor": descriptor,
        "objects": objects_map,
        "omitted_sequences": omitted_sequences,
    });
    // Ensure canonical ordering
    let mut index_bytes = canonical_utf8_json(&index_doc, false)?;
    index_bytes.push(b'\n');
    let index_sha = sha256_bytes(&index_bytes);
    fs::write(
        bundle_root.join("project_versions/index.json"),
        &index_bytes,
    )?;
    let _ = &mut index_doc;

    app["workflow"] = json!("gpm_grt_app_project_v2");
    app["project_delivery"] = json!({
        "index": "project_versions/index.json",
        "sha256": index_sha,
        "generation": gen_sha,
        "schema_version": 2,
    });
    fs::write(&app_path, serde_json::to_vec_pretty(&app)?)?;

    Ok(ProjectDeliveryV2Fixture {
        chr,
        degap_fa_sha,
        tc_fa_sha,
        degap_l_seq,
        degap_r_seq,
        teloclip_r_seq,
        auto_patch_zip: auto_patch_zip.to_owned(),
    })
}

#[test]
fn light_v2_embedded_refinement_sequences_hydrate_on_import_and_keep_fasta_export_gated()
-> Result<()> {
    let temp = tempdir()?;
    let bundle = temp.path().join("light_embedded");
    materialize_frozen_app_bundle("frozen_app_no_fasta.json", &bundle)?;
    let patch_zip = temp.path().join("job.auto.patch.zip");
    let fx = attach_v2_project_delivery_payload(&bundle, false, Some(vec![]), false, &patch_zip)?;

    let (imp, _) = crate::importer::import_from_extracted_bundle(&bundle)?;
    let db = &imp.project_db_path;
    let project_id = initialize_grt_project(db, "light-embedded")?.project_id;

    // 1. Refinement scopes report 0 missing bytes and all candidates hydrated without .auto.patch.zip.
    let scopes = list_project_refinement_scopes(&bundle, project_id)?;
    assert_eq!(scopes["hydration"]["patchBytesAvailable"], true);
    assert_eq!(
        scopes["hydration"]["missingSequenceObjects"]
            .as_array()
            .unwrap()
            .len(),
        0
    );
    let auto = &scopes["scopes"][0];
    assert_eq!(auto["counts"]["tel"]["applied"], 2);
    for locus in auto["loci"].as_array().unwrap() {
        for cand in locus["candidates"].as_array().unwrap() {
            assert_eq!(cand["hydrated"], true);
        }
    }

    // 2. Package summary reports light package with needsSequenceHydration == false.
    let init_opts = crate::project_initializer::list_initializer_options(db)?;
    assert_eq!(init_opts.package_summary["packageKind"], "light");
    assert_eq!(
        init_opts.package_summary["refinement"]["needsSequenceHydration"],
        false
    );
    assert_eq!(
        init_opts.package_summary["refinement"]["missingSequenceCount"],
        0
    );

    // 3. Embedded refinement sequence bytes are readable directly for the project.
    let conn = crate::db::open_workspace_db(db)?;
    let degap_recs = load_auto_records_for_project(&conn, project_id, &fx.degap_fa_sha)?;
    assert_eq!(
        degap_recs
            .get(&format!("{}__L__degap", fx.chr))
            .map(String::as_str),
        Some(fx.degap_l_seq.as_str())
    );
    assert_eq!(
        degap_recs
            .get(&format!("{}__R__degap", fx.chr))
            .map(String::as_str),
        Some(fx.degap_r_seq.as_str())
    );
    let tc_recs = load_auto_records_for_project(&conn, project_id, &fx.tc_fa_sha)?;
    assert_eq!(
        tc_recs
            .get(&format!("{}__R__teloclip", fx.chr))
            .map(String::as_str),
        Some(fx.teloclip_r_seq.as_str())
    );

    // 4. Switching tools works seamlessly without importing .auto.patch.zip.
    let mut masks = BTreeMap::new();
    masks.insert("tel:degap".into(), false);
    masks.insert("tel:teloclip".into(), true);
    let prev = preview_refinement_selection(
        &bundle,
        project_id,
        &SelectionPreviewRequest {
            scope_id: "auto".into(),
            generation: None,
            masks: masks.clone(),
            overrides: vec![],
        },
    )?;
    assert!(prev.can_commit);
    assert!(prev.missing_bytes.is_empty());
    assert_eq!(prev.switched.len(), 1);
    assert_eq!(prev.switched[0].to_tool.as_deref(), Some("teloclip"));
    commit_refinement_selection(
        &bundle,
        project_id,
        &SelectionCommitRequest {
            preview_token: prev.preview_token,
            expected_revision: prev.expected_revision,
            scope_id: "auto".into(),
            generation: None,
            masks,
            overrides: vec![],
        },
    )?;

    // 5. FASTA export MUST still fail closed because raw de novo contigs are absent in Light.
    let saved: BTreeMap<String, Value> = serde_json::from_str(&conn.query_row::<String, _, _>(
        "SELECT final_path_by_chr_json FROM project_assembly_view_state WHERE project_id = ?1",
        [project_id],
        |r| r.get(0),
    )?)?;
    let segs: Vec<FinalPathExportSegment> = saved[&fx.chr]["segments"]
        .as_array()
        .unwrap()
        .iter()
        .map(|row| FinalPathExportSegment::Source {
            dataset_name: row["datasetName"].as_str().unwrap().into(),
            contig_name: row["ctgName"].as_str().unwrap().into(),
            start: row["start"].as_i64().unwrap(),
            end: row["end"].as_i64().unwrap(),
        })
        .collect();
    let blocked = export_project_final_path_fasta(
        db,
        project_id,
        &ExportProjectFinalPathFastaParams {
            output_path: temp.path().join("blocked_light_embedded.fa"),
            records: vec![FinalPathFastaRecord {
                chr_name: fx.chr.clone(),
                final_path_segments: segs,
            }],
        },
    );
    assert!(
        blocked.is_err(),
        "Light package must still refuse FASTA export when raw source FASTAs are absent"
    );

    // 6. Importing matching .auto.patch.zip on top of an already-hydrated Light package is cleanly idempotent.
    let hyd = import_auto_patch_if_recognized(&bundle, project_id, &fx.auto_patch_zip)?
        .context("expected v2 auto patch to be recognized")?;
    assert_eq!(hyd["schemaVersion"], 2);
    assert_eq!(hyd["duplicate"], true);
    assert_eq!(hyd["applied"], 0);
    assert_eq!(hyd["sequenceObjectsAdded"], 0);
    Ok(())
}

#[test]
fn light_v2_legacy_omitted_sequences_remain_backward_compatible_and_hydrate_via_auto_patch()
-> Result<()> {
    let temp = tempdir()?;
    let bundle = temp.path().join("light_legacy");
    materialize_frozen_app_bundle("frozen_app_no_fasta.json", &bundle)?;
    let patch_zip = temp.path().join("job.auto.patch.zip");

    // Precompute the two declared sequence hashes via a dry run first, or construct them cleanly.
    let probe = temp.path().join("probe");
    materialize_frozen_app_bundle("frozen_app_no_fasta.json", &probe)?;
    let probe_fx = attach_v2_project_delivery_payload(
        &probe,
        false,
        Some(vec![]),
        false,
        &temp.path().join("probe.patch.zip"),
    )?;
    let mut legacy_omitted = vec![probe_fx.degap_fa_sha.clone(), probe_fx.tc_fa_sha.clone()];
    legacy_omitted.sort();

    let fx =
        attach_v2_project_delivery_payload(&bundle, false, Some(legacy_omitted), true, &patch_zip)?;

    let (imp, _) = crate::importer::import_from_extracted_bundle(&bundle)?;
    let db = &imp.project_db_path;
    let project_id = initialize_grt_project(db, "light-legacy")?.project_id;

    assert!(
        load_grt_project_view_for_project(db, project_id)?
            .auto_final_path_by_chr
            .values()
            .any(Option::is_some),
        "Light can display an adopted path without sequence hydration"
    );
    // 1. Before .auto.patch.zip, legacy Light reports missing sequence objects and fails sequence reads closed.
    let scopes_before = list_project_refinement_scopes(&bundle, project_id)?;
    assert_eq!(scopes_before["hydration"]["patchBytesAvailable"], false);
    assert_eq!(
        scopes_before["hydration"]["missingSequenceObjects"],
        json!([fx.degap_fa_sha])
    );
    let init_before = crate::project_initializer::list_initializer_options(db)?;
    assert_eq!(
        init_before.package_summary["refinement"]["needsSequenceHydration"],
        true
    );
    assert_eq!(
        init_before.package_summary["refinement"]["missingSequenceCount"],
        1
    );
    {
        let conn = crate::db::open_workspace_db(db)?;
        assert!(load_auto_records_for_project(&conn, project_id, &fx.degap_fa_sha).is_err());
    }

    // 2. Hydrating via .auto.patch.zip populates both sequence objects cleanly.
    let hyd = import_auto_patch_if_recognized(&bundle, project_id, &fx.auto_patch_zip)?
        .context("expected v2 auto patch to be recognized")?;
    assert_eq!(hyd["schemaVersion"], 2);
    assert_eq!(hyd["duplicate"], false);
    assert_eq!(hyd["sequenceObjectsAdded"], 2);
    assert_eq!(hyd["applied"], 0);

    let scopes_after = list_project_refinement_scopes(&bundle, project_id)?;
    assert_eq!(scopes_after["hydration"]["patchBytesAvailable"], true);
    assert_eq!(
        scopes_after["hydration"]["missingSequenceObjects"]
            .as_array()
            .unwrap()
            .len(),
        0
    );
    let init_after = crate::project_initializer::list_initializer_options(db)?;
    assert_eq!(
        init_after.package_summary["refinement"]["needsSequenceHydration"],
        false
    );
    {
        let conn = crate::db::open_workspace_db(db)?;
        let degap_recs = load_auto_records_for_project(&conn, project_id, &fx.degap_fa_sha)?;
        assert_eq!(
            degap_recs
                .get(&format!("{}__R__degap", fx.chr))
                .map(String::as_str),
            Some(fx.degap_r_seq.as_str())
        );
    }
    Ok(())
}

#[test]
fn project_delivery_omitted_sequences_validation_rejects_partial_duplicate_and_full_omissions()
-> Result<()> {
    let temp = tempdir()?;
    let probe = temp.path().join("probe");
    materialize_frozen_app_bundle("frozen_app_no_fasta.json", &probe)?;
    let probe_fx = attach_v2_project_delivery_payload(
        &probe,
        false,
        Some(vec![]),
        false,
        &temp.path().join("probe.patch.zip"),
    )?;
    let mut all_seqs = vec![probe_fx.degap_fa_sha.clone(), probe_fx.tc_fa_sha.clone()];
    all_seqs.sort();

    // 1. v2 Light with partial omitted_sequences (1 of 2) MUST be rejected.
    {
        let bundle = temp.path().join("v2_light_partial");
        materialize_frozen_app_bundle("frozen_app_no_fasta.json", &bundle)?;
        attach_v2_project_delivery_payload(
            &bundle,
            false,
            Some(vec![probe_fx.degap_fa_sha.clone()]),
            true,
            &temp.path().join("p1.zip"),
        )?;
        let err = validate_grt_delivery_package_with_progress_and_cancel(
            &bundle,
            &mut |_, _| {},
            &mut || false,
        )
        .unwrap_err();
        assert!(
            format!("{err:#}").contains("unexpected omitted project v2 sequences"),
            "{err:#}"
        );
    }

    // 2. v2 Light with duplicate omitted_sequences MUST be rejected.
    {
        let bundle = temp.path().join("v2_light_dup");
        materialize_frozen_app_bundle("frozen_app_no_fasta.json", &bundle)?;
        attach_v2_project_delivery_payload(
            &bundle,
            false,
            Some(vec![
                probe_fx.degap_fa_sha.clone(),
                probe_fx.tc_fa_sha.clone(),
                probe_fx.tc_fa_sha.clone(),
            ]),
            true,
            &temp.path().join("p2.zip"),
        )?;
        let err = validate_grt_delivery_package_with_progress_and_cancel(
            &bundle,
            &mut |_, _| {},
            &mut || false,
        )
        .unwrap_err();
        assert!(
            format!("{err:#}").contains("unexpected omitted project v2 sequences"),
            "{err:#}"
        );
    }

    // 3. v2 Light with unknown hash in omitted_sequences MUST be rejected.
    {
        let bundle = temp.path().join("v2_light_unknown");
        materialize_frozen_app_bundle("frozen_app_no_fasta.json", &bundle)?;
        attach_v2_project_delivery_payload(
            &bundle,
            false,
            Some(vec![sha256_bytes(b"unknown-seq")]),
            true,
            &temp.path().join("p3.zip"),
        )?;
        let err = validate_grt_delivery_package_with_progress_and_cancel(
            &bundle,
            &mut |_, _| {},
            &mut || false,
        )
        .unwrap_err();
        assert!(
            format!("{err:#}").contains("unexpected omitted project v2 sequences"),
            "{err:#}"
        );
    }

    // 4. v2 Light declaring omitted_sequences: [] while missing sequence files MUST be rejected.
    {
        let bundle = temp.path().join("v2_light_missing_embedded");
        materialize_frozen_app_bundle("frozen_app_no_fasta.json", &bundle)?;
        attach_v2_project_delivery_payload(
            &bundle,
            false,
            Some(vec![]),
            true,
            &temp.path().join("p4.zip"),
        )?;
        let err = validate_grt_delivery_package_with_progress_and_cancel(
            &bundle,
            &mut |_, _| {},
            &mut || false,
        )
        .unwrap_err();
        assert!(
            format!("{err:#}").contains("missing automatic patch object"),
            "{err:#}"
        );
    }

    // 5. v2 Full with non-empty omitted_sequences MUST still be rejected.
    {
        let bundle = temp.path().join("v2_full_omitted");
        materialize_frozen_app_bundle("frozen_app_full.json", &bundle)?;
        attach_v2_project_delivery_payload(
            &bundle,
            true,
            Some(all_seqs.clone()),
            true,
            &temp.path().join("p5.zip"),
        )?;
        let err = validate_grt_delivery_package_with_progress_and_cancel(
            &bundle,
            &mut |_, _| {},
            &mut || false,
        )
        .unwrap_err();
        assert!(
            format!("{err:#}").contains("unexpected omitted project v2 sequences"),
            "{err:#}"
        );
    }

    // 6. v1 Light partial omission and v1 Full non-empty omission MUST also be rejected.
    for (label, full, omitted) in [
        ("v1_light_partial", false, vec![all_seqs[0].clone()]),
        (
            "v1_light_dup",
            false,
            vec![
                all_seqs[0].clone(),
                all_seqs[1].clone(),
                all_seqs[1].clone(),
            ],
        ),
        ("v1_full_omitted", true, all_seqs.clone()),
    ] {
        let bundle = temp.path().join(label);
        materialize_frozen_app_bundle(
            if full {
                "frozen_app_full.json"
            } else {
                "frozen_app_no_fasta.json"
            },
            &bundle,
        )?;
        let app_path = bundle.join("metadata/grt_app_manifest.json");
        let mut app: Value = serde_json::from_slice(&fs::read(&app_path)?)?;
        let app_fp_sha = sha256_file(&bundle.join("metadata/grt_final_path.json"))?;
        let q4_sha = app["q4_artifact_sha256"].as_str().unwrap().to_owned();
        let baseline = json!({
            "final_path_sha256": app_fp_sha,
            "assembly_sha256": q4_sha,
        });
        let variants = json!({
            "degap": {
                "run_id": "r1",
                "light_manifest": sha256_bytes(b"lm1"),
                "accepted_sequence_objects": all_seqs,
            }
        });
        let key = json!({
            "schema": "cgat.project-delivery",
            "schema_version": 1,
            "baseline": baseline,
            "variants": variants,
        });
        let gen_sha = sha256_bytes(&serde_json::to_vec(&key)?);
        let index = json!({
            "schema": "cgat.project-delivery",
            "schema_version": 1,
            "mode": if full { "full" } else { "light" },
            "baseline": baseline,
            "generation": gen_sha,
            "baseline_app_path": app_fp_sha,
            "variants": variants,
            "objects": {},
            "omitted_sequences": omitted,
        });
        let index_bytes = serde_json::to_vec(&index)?;
        fs::create_dir_all(bundle.join("project_versions/objects"))?;
        fs::write(bundle.join("project_versions/index.json"), &index_bytes)?;
        app["workflow"] = json!("gpm_grt_app_project_v1");
        app["project_delivery"] = json!({
            "index": "project_versions/index.json",
            "sha256": sha256_bytes(&index_bytes),
            "generation": gen_sha,
        });
        fs::write(&app_path, serde_json::to_vec_pretty(&app)?)?;
        let err = validate_grt_delivery_package_with_progress_and_cancel(
            &bundle,
            &mut |_, _| {},
            &mut || false,
        )
        .unwrap_err();
        assert!(
            format!("{err:#}").contains("unexpected omitted project sequences"),
            "{label}: {err:#}"
        );
    }
    Ok(())
}

#[test]
fn auto_projection_replays_adopted_gap_but_not_current_edits_or_broken_evidence() -> Result<()> {
    let temp = tempdir()?;
    let root = temp.path().join("workspace");
    copy_tree(&fixture_root(), &root);
    let (out, _) = crate::importer::import_from_extracted_bundle(&root)?;
    let db = &out.project_db_path;
    let project = initialize_grt_project_with_options(db, "auto-gap", true)?.project_id;
    let load = || load_grt_project_view_for_project(db, project);
    assert!(load()?.auto_final_path_by_chr.is_empty());
    let mut conn = crate::db::open_workspace_db(db)?;
    let tx = conn.transaction()?;
    // Two four-base sources, separated by a two-base gap in this test project.
    let mut chr = load_grt_final_path_by_chr_for_project(db, project)?
        .remove("Chr01")
        .unwrap();
    chr["segments"]
        .as_array_mut()
        .unwrap()
        .insert(1, json!({"segment_id":"g","kind":"gap","length":2}));
    chr["q4_length"] = json!(10);
    tx.execute(
        "UPDATE grt_final_path_chr SET chromosome_json=?1 WHERE chr='Chr01'",
        [chr.to_string()],
    )?;
    let descriptor = json!({"active_versions":{"gap:degap":{"family":"gap","tool":"degap"}}});
    let generation = "a".repeat(64);
    let source = "b".repeat(64);
    let proof = json!({"gap_id":"g","chr":"Chr01","start":4,"end":6,"gap_start":4,"gap_end":6,
        "eligible":true,"edit_id":"bridge","replacement":{"dataset":"d","contig":"bridge","start":1,"end":3,"orientation":"+","length":3}});
    tx.execute("INSERT INTO ref_generation(generation,kind,policy,descriptor_json,origin_json) VALUES(?1,'auto',?2,?3,'{}')",
        rusqlite::params![generation,DEFAULT_POLICY_ID,descriptor.to_string()])?;
    tx.execute("INSERT INTO ref_candidate VALUES(?1,?2,'gap','degap','v','g','Chr01','replace','closed',?3,?4)",
        rusqlite::params![generation,"c".repeat(64),proof.to_string(),source])?;
    let (_, applied) = crate::refinement_election::bind_and_elect_project_auto_v2(
        &tx,
        project,
        &generation,
        &descriptor,
        &[],
        true,
    )?;
    assert_eq!(applied, 1);
    tx.commit()?;
    let scopes = list_project_refinement_scopes(&root, project)?;
    let gap = &scopes["scopes"][0]["loci"][0];
    assert_eq!(gap["chr"], "Chr01");
    assert_eq!(gap["candidates"][0]["appliedVersionSha"], "v");
    let view = load()?;
    assert_eq!(
        view.final_path_by_chr["Chr01"]["segments"][1]["kind"],
        "gap"
    );
    let auto = view.auto_final_path_by_chr["Chr01"].as_ref().unwrap();
    let mut saved = crate::degap_jobs::load_project_paths(&conn, project)?;
    assert_eq!(auto["segments"], saved["Chr01"]["segments"]);
    assert_eq!(auto["segments"][1]["refinement"]["family"], "gap");
    saved.get_mut("Chr01").unwrap()["segments"][0]["start"] = json!(2);
    crate::degap_jobs::write_project_paths(&conn, project, &saved)?;
    assert_eq!(load()?.auto_final_path_by_chr, view.auto_final_path_by_chr);
    assert_eq!(
        crate::degap_jobs::load_project_paths(&conn, project)?,
        saved
    );
    crate::phased_assembly::create_phased_chr_track(db, project, "Chr01")?;
    assert_eq!(load()?.auto_final_path_by_chr, view.auto_final_path_by_chr);
    conn.execute(
        "DELETE FROM project_auto_source WHERE project_id=?1",
        [project],
    )?;
    assert!(load()?.auto_final_path_by_chr["Chr01"].is_none());
    conn.execute(
        "DELETE FROM project_ref_slot WHERE project_id=?1",
        [project],
    )?;
    let scopes = list_project_refinement_scopes(&root, project)?;
    assert!(
        scopes["scopes"][0]["loci"][0]["candidates"][0]
            .get("appliedVersionSha")
            .is_none()
    );
    assert!(load()?.auto_final_path_by_chr["Chr01"].is_none());
    Ok(())
}
