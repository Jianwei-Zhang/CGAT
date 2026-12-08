use std::fs;
use std::path::{Path, PathBuf};

use anyhow::{Context, Result, anyhow, bail};
use base64::{Engine as _, engine::general_purpose::STANDARD as BASE64_STANDARD};
use gpm_next_backend::auto_orientation::{
    AutoOrientContigsParams, auto_orient_contigs_cancel as backend_auto_orient_contigs_cancel,
    auto_orient_contigs_for_dataset_cancel as backend_auto_orient_contigs_for_dataset_cancel,
};
use gpm_next_backend::auto_placement::{
    AutoAssignChrParams, auto_assign_chr_cancel as backend_auto_assign_chr_cancel,
};
use gpm_next_backend::ctg_editor::{
    DeleteCtgParams, FlipCtgParams, FlipSeqParams, HideSeqParams, RenameCtgParams,
    RestoreDeletedCtgParams, SetEndTypeParams, ShowSeqParams, delete_ctg, flip_ctg, flip_seq,
    hide_seq, list_deleted_ctgs as backend_list_deleted_ctgs, rename_ctg,
    restore_deleted_ctg as backend_restore_deleted_ctg, set_end_type, show_seq,
};
use gpm_next_backend::degap_jobs::{
    ExportDegapJobsParams, export_degap_jobs as backend_export_degap_jobs, parse_degap_export_jobs,
    parse_degap_export_settings,
};
use gpm_next_backend::exporter::{
    ExportFinalPathFastaParams, ExportProjectFinalPathFastaParams, FinalPathExportSegment,
    FinalPathFastaRecord, ListExportRecordsParams, export_final_path_agp_bundle,
    export_final_path_fasta as backend_export_final_path_fasta,
    export_project_final_path_agp as backend_export_project_final_path_agp,
    export_project_final_path_fasta as backend_export_project_final_path_fasta,
    list_export_records as backend_list_export_records,
};
use gpm_next_backend::grt_package::{
    GrtLockedRecipe,
    initialize_grt_project_with_options as backend_initialize_grt_project_with_options,
    load_grt_project_view_for_project as backend_load_grt_project_view,
};
use gpm_next_backend::importer::{
    AddCtgImportTarget, ImportOptions, ImportProgress, import_add_ctg_package_with_hooks,
    import_from_extracted_bundle_with_options_and_hooks, import_from_zip_with_options_and_hooks,
    import_workspace_add_dataset_package_with_hooks,
};
use gpm_next_backend::junction_inspection::{
    GetJunctionInspectionParams, GetTrackPairwiseEvidenceParams,
    get_junction_inspection as backend_get_junction_inspection,
    get_track_pairwise_evidence as backend_get_track_pairwise_evidence,
};
use gpm_next_backend::main_view::{
    get_ctg_detail as backend_get_ctg_detail, list_chr_view_ctgs as backend_list_chr_view_ctgs,
    list_chr_view_ctgs_for_preview as backend_list_chr_view_ctgs_for_preview,
    list_ctg_edit_candidates as backend_list_ctg_edit_candidates,
    list_project_chromosomes as backend_list_project_chromosomes,
    list_project_new_sequences as backend_list_project_new_sequences,
    list_reference_track_members as backend_list_reference_track_members,
};
use gpm_next_backend::main_view_history::{
    MainViewHistoryMutationSummary, MainViewHistoryStatus, MainViewHistoryTargetParams,
    RunMainViewBatchDeleteParams, RunMainViewEditorActionParams, RunMainViewLayoutActionParams,
    get_main_view_history_status as backend_get_main_view_history_status,
    inspect_main_view_delete as backend_inspect_main_view_delete,
    redo_main_view_history as backend_redo_main_view_history,
    reset_main_view_history as backend_reset_main_view_history,
    run_main_view_batch_delete as backend_run_main_view_batch_delete,
    run_main_view_editor_action as backend_run_main_view_editor_action,
    run_main_view_layout_action as backend_run_main_view_layout_action,
    undo_main_view_history as backend_undo_main_view_history,
};
use gpm_next_backend::phased_assembly::{
    PhasedChrTrack, PhasedChrTrackItem,
    add_ctg_to_phased_chr_track as backend_add_ctg_to_phased_chr_track,
    create_phased_chr_track as backend_create_phased_chr_track,
    delete_phased_chr_track as backend_delete_phased_chr_track,
    flip_phased_chr_track_item as backend_flip_phased_chr_track_item,
    list_phased_chr_tracks as backend_list_phased_chr_tracks,
    remove_phased_chr_track_item as backend_remove_phased_chr_track_item,
    reorder_phased_chr_track_items as backend_reorder_phased_chr_track_items,
};
use gpm_next_backend::project_initializer::{
    ProjectUpdateRequest,
    bootstrap_project_assembly_cancel as backend_bootstrap_project_assembly_cancel,
    delete_project as backend_delete_project,
    list_initializer_options as backend_list_initializer_options,
    set_project_auto_pipeline_done as backend_set_project_auto_pipeline_done,
    update_project as backend_update_project,
};
use gpm_next_backend::runtime_persistence::{
    AppendEditAuditLogParams, ListEditAuditLogsParams, UpdateProjectAssemblyViewStateParams,
    UpdateRuntimeSettingsParams, append_edit_audit_log as backend_append_edit_audit_log,
    clear_edit_audit_logs as backend_clear_edit_audit_logs,
    get_project_assembly_view_state as backend_get_project_assembly_view_state,
    get_runtime_settings as backend_get_runtime_settings,
    list_edit_audit_logs as backend_list_edit_audit_logs,
    update_project_assembly_view_state as backend_update_project_assembly_view_state,
    update_runtime_settings as backend_update_runtime_settings,
};
use gpm_next_backend::workspace::{
    ProjectCopyProgress, copy_project_workspace_to_with_hooks as backend_copy_project_workspace,
    get_project_copy_defaults as backend_get_project_copy_defaults, looks_like_bundle_root,
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use super::shim::AppHandle;

use super::auto_pipeline_cancel;
use super::import_cancel;
use super::project_copy_cancel;

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct InitializeProjectCommandRequest {
    workspace_root: String,
    project_name: String,
    phased_assembly_enabled: bool,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct UpdateProjectCommandRequest {
    workspace_root: String,
    project_id: i64,
    project_name: String,
    reference_genome_id: i64,
    primary_dataset_id: i64,
    support_dataset_ids: Option<Vec<i64>>,
    chr_assignment_min_coverage_percent: Option<f64>,
    phased_assembly_enabled: Option<bool>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CopyProjectWorkspaceCommandRequest {
    workspace_root: String,
    target_root: String,
    project_name: String,
    run_id: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct UpdateProjectAssemblyViewStateCommandRequest {
    workspace_root: String,
    project_id: i64,
    support_dataset_id: Option<i64>,
    track_view: Value,
    support_ds_ctg_len_rules_by_chr: Value,
    track_scroll_state: Value,
    subview_track_scroll_state: Value,
    support_mirrored_ctgs: Value,
    hidden_primary_ctg_ids: Value,
    hidden_primary_ctg_ids_by_chr: Value,
    track_drag_offsets: Value,
    subview_track_drag_offsets: Value,
    subview_anchor_state_by_key: Value,
    #[serde(default)]
    subview_history_by_key: Value,
    final_path_view_mode: String,
    final_path_by_chr: Value,
    degap_project_state: Value,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MainViewHistoryTargetCommandRequest {
    history_capacity: Option<usize>,
    workspace_root: String,
    project_id: i64,
    chr_name: String,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RunMainViewEditorActionCommandRequest {
    history_capacity: Option<usize>,
    workspace_root: String,
    project_id: i64,
    chr_name: String,
    action: String,
    args: Value,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RunMainViewLayoutActionCommandRequest {
    history_capacity: Option<usize>,
    workspace_root: String,
    project_id: i64,
    chr_name: String,
    action: String,
    args: Value,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MainViewBatchDeleteCommandRequest {
    history_capacity: Option<usize>,
    workspace_root: String,
    project_id: i64,
    chr_name: String,
    assembly_ctg_ids: Vec<i64>,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct CommandError {
    pub code: String,
    pub message: String,
    pub operation: String,
    pub data: Value,
}

type CommandResult<T> = std::result::Result<T, CommandError>;

// SQL/JSON work must not occupy the native window's IPC/UI dispatch thread.
// Each closure retains the existing backend transaction and error contract.
async fn run_blocking_command<T, F>(name: &'static str, work: F) -> CommandResult<T>
where
    T: Send + 'static,
    F: FnOnce() -> CommandResult<T> + Send + 'static,
{
    tokio::task::spawn_blocking(work)
        .await
        .map_err(|error| CommandError::runtime(format!("{name} worker failed: {error}")))?
}

impl CommandError {
    pub fn backend(error: anyhow::Error) -> Self {
        let message = format!("{error:#}");
        Self {
            code: classify_command_error_code(&message).to_string(),
            message,
            operation: String::new(),
            data: Value::Null,
        }
    }

    pub fn runtime(message: impl Into<String>) -> Self {
        Self {
            code: "RUNTIME_ERROR".to_string(),
            message: message.into(),
            operation: String::new(),
            data: Value::Null,
        }
    }
}

impl From<String> for CommandError {
    fn from(message: String) -> Self {
        Self::runtime(message)
    }
}

fn classify_command_error_code(message: &str) -> &str {
    if let Some(code) = message.split_whitespace().find_map(|token| {
        let candidate = token.trim_end_matches(':');
        (token.ends_with(':')
            && candidate.contains('_')
            && candidate.chars().all(|character| {
                character.is_ascii_uppercase() || character.is_ascii_digit() || character == '_'
            }))
        .then_some(candidate)
    }) {
        return code;
    }

    let normalized = message.to_ascii_lowercase();
    if normalized.contains("does not exist") || normalized.contains("not found") {
        return "NOT_FOUND";
    }
    if normalized.contains("already")
        || normalized.contains("conflict")
        || normalized.contains("cannot")
        || normalized.contains("only allow")
        || normalized.contains("entered assembly")
    {
        return "STATE_CONFLICT";
    }
    if normalized.contains("invalid")
        || normalized.contains("missing")
        || normalized.contains("must ")
        || normalized.contains("required")
    {
        return "INVALID_REQUEST";
    }
    "BACKEND_ERROR"
}

fn project_db_path(workspace_root: &str) -> PathBuf {
    Path::new(workspace_root).join("project.sqlite")
}

fn map_grt_recipe(recipe: &GrtLockedRecipe) -> Value {
    json!({
        "workflow": recipe.workflow,
        "schemaVersion": recipe.schema_version,
        "backboneMode":recipe.backbone_mode,"referenceMode":recipe.reference_mode,
        "finalPathSchemaVersion": recipe.final_path_schema_version,
        "recipeId": recipe.recipe_id,
        "primaryDataset": recipe.primary_dataset,
        "supportDatasets": recipe.support_datasets,
        "readsQcEnabled": recipe.reads_qc_enabled,
        "donorSetId": recipe.donor_set_id,
        "telDonorSetId": recipe.tel_donor_set_id,
        "q0Relpath": recipe.q0_relpath,
        "finalQRelpath": recipe.final_q_relpath,
        "q0ArtifactSha256": recipe.q0_artifact_sha256,
        "q4ArtifactSha256": recipe.q4_artifact_sha256,
    })
}

fn ensure_existing_workspace_db(workspace_root: &str) -> Result<PathBuf> {
    let root = Path::new(workspace_root);
    if !root.exists() {
        bail!("workspace root does not exist: {}", root.display());
    }
    if !root.is_dir() {
        bail!("workspace root is not a directory: {}", root.display());
    }

    let project_db = project_db_path(workspace_root);
    if !project_db.exists() {
        bail!("workspace missing project.sqlite: {}", project_db.display());
    }
    if !project_db.is_file() {
        bail!(
            "workspace project.sqlite path is not a file: {}",
            project_db.display()
        );
    }
    Ok(project_db)
}

fn directory_has_entries(path: &Path) -> Result<bool> {
    if !path.exists() || !path.is_dir() {
        return Ok(false);
    }
    let mut entries = fs::read_dir(path)
        .with_context(|| format!("failed to read directory {}", path.display()))?;
    Ok(entries.next().is_some())
}

fn count_named_files_recursive(root: &Path, file_name: &str) -> Result<usize> {
    if !root.exists() || !root.is_dir() {
        return Ok(0);
    }
    let mut total = 0usize;
    let entries = fs::read_dir(root)
        .with_context(|| format!("failed to read directory {}", root.display()))?;
    for entry in entries {
        let entry =
            entry.with_context(|| format!("failed to read entry under {}", root.display()))?;
        let path = entry.path();
        let metadata = entry
            .metadata()
            .with_context(|| format!("failed to read metadata for {}", path.display()))?;
        if metadata.is_dir() {
            total += count_named_files_recursive(&path, file_name)?;
            continue;
        }
        if metadata.is_file() && entry.file_name().to_string_lossy() == file_name {
            total += 1;
        }
    }
    Ok(total)
}

fn looks_like_deletable_workspace_root(path: &Path) -> bool {
    if !path.exists() || !path.is_dir() {
        return false;
    }
    if path.join("project.sqlite").is_file() {
        return true;
    }
    if looks_like_bundle_root(path) {
        return true;
    }
    let embedded_workspace = path.join(".gpm_next_workspace");
    embedded_workspace.join("project.sqlite").is_file()
}

fn read_initializer_options(workspace_root: &str, strict_existing: bool) -> Result<Value> {
    let project_db = if strict_existing {
        ensure_existing_workspace_db(workspace_root)?
    } else {
        project_db_path(workspace_root)
    };
    let options = backend_list_initializer_options(&project_db)?;
    let references = options
        .references
        .into_iter()
        .map(|reference| {
            json!({
                "referenceGenomeId": reference.id,
                "name": reference.name,
                "displayName": reference.display_name,
                "speciesName": reference.species_name,
                "assemblyLabel": reference.assembly_label,
                "label": reference.display_name
            })
        })
        .collect::<Vec<_>>();
    let datasets = options
        .datasets
        .into_iter()
        .map(|dataset| {
            json!({
                "datasetId": dataset.id,
                "name": dataset.name,
                "displayName": dataset.display_name,
                "assembler": dataset.assembler,
                "assemblerVersion": dataset.assembler_version,
                "contigCount": dataset.contig_count,
                "totalLengthBp": dataset.total_length_bp,
                "fastaAvailable": dataset.fasta_available,
                "selfAlignmentAvailable": dataset.self_alignment_available,
                "label": dataset.display_name
            })
        })
        .collect::<Vec<_>>();
    let package_metadata = json!({
        "packageMode": options.package_metadata.package_mode,
        "sequenceLayout": options.package_metadata.sequence_layout,
        "preassignedChr": options.package_metadata.preassigned_chr,
        "chrAssignmentMinCoveragePercent": options.package_metadata.chr_assignment_min_coverage_percent,
        "selfAlignmentScope": options.package_metadata.self_alignment_scope,
        "crossAlignmentScope": options.package_metadata.cross_alignment_scope
    });
    let existing_projects = map_existing_projects(options.existing_projects);
    Ok(json!({
        "workspaceRoot": workspace_root,
        "packageMetadata": package_metadata,
        "grtRecipe": options.grt_recipe.as_ref().map(map_grt_recipe),
        "packageSummary": options.package_summary,
        "references": references,
        "datasets": datasets,
        "existingProjects": existing_projects
    }))
}

fn map_existing_projects(
    items: Vec<gpm_next_backend::project_initializer::ExistingProjectOption>,
) -> Vec<Value> {
    items
        .into_iter()
        .map(|project| {
            json!({
                "projectId": project.id,
                "projectName": project.name,
                "version": project.version,
                "referenceGenomeId": project.reference_genome_id,
                "referenceName": project.reference_name,
                "primaryDatasetId": project.primary_dataset_id,
                "primaryDatasetName": project.primary_dataset_name,
                "supportDatasetIds": project.support_dataset_ids,
                "isProcessed": project.is_processed,
                "autoPipelineDone": project.auto_pipeline_done,
                "autoCheckNewSeq": project.auto_check_new_seq,
                "phasedAssemblyEnabled": project.phased_assembly_enabled,
                "chrAssignmentMinCoveragePercent": project.chr_assignment_min_coverage_percent,
                "description": project.description,
                "createdAt": project.created_at
            })
        })
        .collect::<Vec<_>>()
}

fn map_phased_track_item(item: PhasedChrTrackItem) -> Value {
    json!({
        "itemId": item.id,
        "phasedTrackId": item.phased_track_id,
        "assemblyCtgId": item.assembly_ctg_id,
        "displayOrder": item.display_order,
        "gapBeforePx": item.gap_before_px,
        "orient": item.orient
    })
}

fn map_phased_track(track: PhasedChrTrack) -> Value {
    let items = track
        .items
        .into_iter()
        .map(map_phased_track_item)
        .collect::<Vec<_>>();
    json!({
        "phasedTrackId": track.id,
        "projectId": track.project_id,
        "parentChrName": track.parent_chr_name,
        "haplotypeKey": track.haplotype_key,
        "label": track.label,
        "displayOrder": track.display_order,
        "items": items
    })
}

fn format_error(error: anyhow::Error) -> CommandError {
    CommandError::backend(error)
}

fn is_auto_pipeline_cancelled(workspace_root: &str, project_id: i64, run_id: Option<&str>) -> bool {
    let Some(run_id) = run_id else {
        return false;
    };
    auto_pipeline_cancel::is_cancelled(workspace_root, project_id, run_id)
}

fn clear_auto_pipeline_cancel(workspace_root: &str, project_id: i64, run_id: Option<&str>) {
    if let Some(run_id) = run_id {
        let _ = auto_pipeline_cancel::clear_cancel(workspace_root, project_id, run_id);
    }
}

fn normalize_optional_run_id(run_id: Option<String>) -> Option<String> {
    run_id
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
}

fn format_import_stage(step: &ImportProgress) -> String {
    let label = format!("{}：{}", step.stage, step.detail);
    match (step.progress_index, step.progress_total) {
        (Some(index), Some(total)) => format!("{label} ({index}/{total})"),
        _ => label,
    }
}

fn emit_import_progress(app: &AppHandle, run_id: Option<&str>, step: ImportProgress) {
    let Some(run_id) = run_id else {
        return;
    };
    let _ = app.emit(
        "gpm-next://import-progress",
        import_progress_payload(run_id, &step),
    );
}

fn import_progress_payload(run_id: &str, step: &ImportProgress) -> Value {
    json!({
        "runId": run_id,
        "stage": step.stage,
        "detail": step.detail,
        "label": format!("{}：{}", step.stage, step.detail),
        "text": format_import_stage(step),
        "progressIndex": step.progress_index,
        "progressTotal": step.progress_total,
        "phaseIndex": step.phase_index,
        "phaseTotal": step.phase_total,
        "pairwise": step.pairwise.as_ref().map(|progress| json!({
            "activeRun": progress.active_run,
            "activePath": progress.active_path,
            "currentBytes": progress.current_bytes,
            "totalBytes": progress.total_bytes,
            "parsedRows": progress.parsed_rows,
            "writtenHits": progress.written_hits,
            "fileIndex": progress.file_index,
            "fileTotal": progress.file_total,
            "overallBytes": progress.overall_bytes,
            "overallTotalBytes": progress.overall_total_bytes,
        }))
    })
}

fn path_to_string(path: &Path) -> String {
    path.to_string_lossy().to_string()
}

fn get_required_value<'a>(args: &'a Value, key: &str) -> Result<&'a Value> {
    let object = args
        .as_object()
        .ok_or_else(|| anyhow!("args must be a JSON object"))?;
    object
        .get(key)
        .ok_or_else(|| anyhow!("missing required args.{key}"))
}

fn value_to_i64(value: &Value, key: &str) -> Result<i64> {
    if let Some(number) = value.as_i64() {
        return Ok(number);
    }
    if let Some(text) = value.as_str() {
        return text
            .trim()
            .parse::<i64>()
            .with_context(|| format!("args.{key} is not a valid integer"));
    }
    bail!("args.{key} is not a valid integer");
}

fn get_required_i64(args: &Value, key: &str) -> Result<i64> {
    let value = get_required_value(args, key)?;
    value_to_i64(value, key)
}

fn apply_item_limit<T>(items: Vec<T>, limit: Option<i64>) -> Vec<T> {
    let Some(limit) = limit else {
        return items;
    };
    if limit < 0 {
        return items;
    }
    items.into_iter().take(limit as usize).collect()
}

fn get_required_string(args: &Value, key: &str) -> Result<String> {
    let value = get_required_value(args, key)?;
    let text = value
        .as_str()
        .ok_or_else(|| anyhow!("args.{key} must be a string"))?
        .trim()
        .to_string();
    if text.is_empty() {
        bail!("args.{key} must not be blank");
    }
    Ok(text)
}

fn normalize_final_path_export_segments(
    final_path_entry: &Value,
) -> Result<Vec<FinalPathExportSegment>> {
    let segments = final_path_entry
        .get("segments")
        .and_then(Value::as_array)
        .ok_or_else(|| anyhow!("finalPathEntry.segments must be an array"))?;
    segments
        .iter()
        .enumerate()
        .map(|(index, segment)| {
            let segment_type = segment
                .get("type")
                .and_then(Value::as_str)
                .unwrap_or("ctg")
                .trim()
                .to_ascii_lowercase();
            if segment_type == "gap" {
                let gap_size_bp = segment
                    .get("gapSizeBp")
                    .map(|value| {
                        value_to_i64(value, "finalPathEntry.segments[].gapSizeBp").with_context(
                            || format!("finalPathEntry.segments[{index}] invalid gapSizeBp"),
                        )
                    })
                    .transpose()?
                    .unwrap_or(100);
                return Ok(FinalPathExportSegment::Gap { gap_size_bp });
            }
            let source_kind = segment
                .get("sourceKind")
                .and_then(Value::as_str)
                .unwrap_or("assembly_ctg")
                .trim()
                .to_ascii_lowercase();
            let start = segment
                .get("start")
                .ok_or_else(|| anyhow!("finalPathEntry.segments[{index}] missing start"))
                .and_then(|value| value_to_i64(value, "finalPathEntry.segments[].start"))?;
            let end = segment
                .get("end")
                .ok_or_else(|| anyhow!("finalPathEntry.segments[{index}] missing end"))
                .and_then(|value| value_to_i64(value, "finalPathEntry.segments[].end"))?;
            if source_kind == "refinement_patch" {
                let sha256 = get_required_string(segment, "refinementPatchSha256")?;
                if sha256.len() != 64
                    || !sha256
                        .bytes()
                        .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
                {
                    bail!("invalid Final Path refinement patch digest");
                }
                return Ok(FinalPathExportSegment::RefinementPatch { sha256, start, end });
            }
            if source_kind == "ref_segment" {
                let reference_chr_name = segment
                    .get("referenceChrName")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|value| !value.is_empty())
                    .ok_or_else(|| {
                        anyhow!("finalPathEntry.segments[{index}] missing referenceChrName")
                    })?
                    .to_string();
                let member_start_bp = segment
                    .get("memberStartBp")
                    .ok_or_else(|| {
                        anyhow!("finalPathEntry.segments[{index}] missing memberStartBp")
                    })
                    .and_then(|value| {
                        value_to_i64(value, "finalPathEntry.segments[].memberStartBp")
                    })?;
                let member_end_bp = segment
                    .get("memberEndBp")
                    .ok_or_else(|| anyhow!("finalPathEntry.segments[{index}] missing memberEndBp"))
                    .and_then(|value| {
                        value_to_i64(value, "finalPathEntry.segments[].memberEndBp")
                    })?;
                return Ok(FinalPathExportSegment::RefSegment {
                    reference_chr_name,
                    member_start_bp,
                    member_end_bp,
                    start,
                    end,
                });
            }
            // Server baselines use absolute source coordinates and deliberately have no
            // assembly ID. Prefer their stable locator even if an old ID was persisted.
            if segment.get("serverBaseline").and_then(Value::as_bool) == Some(true) {
                let source = segment
                    .get("source")
                    .ok_or_else(|| anyhow!("finalPathEntry.segments[{index}] missing source"))?;
                return Ok(FinalPathExportSegment::Source {
                    dataset_name: get_required_string(source, "dataset")?,
                    contig_name: get_required_string(source, "contig")?,
                    start,
                    end,
                });
            }
            let assembly_ctg_id = segment
                .get("assemblyCtgId")
                .ok_or_else(|| anyhow!("finalPathEntry.segments[{index}] missing assemblyCtgId"))
                .and_then(|value| value_to_i64(value, "finalPathEntry.segments[].assemblyCtgId"))?;
            Ok(FinalPathExportSegment::Ctg {
                assembly_ctg_id,
                start,
                end,
            })
        })
        .collect()
}

fn normalize_project_final_path_fasta_records(
    final_path_by_chr: &Value,
) -> Result<Vec<FinalPathFastaRecord>> {
    let entries = final_path_by_chr
        .as_object()
        .ok_or_else(|| anyhow!("finalPathByChr must be an object"))?;
    let mut records = Vec::<FinalPathFastaRecord>::new();
    for (key, entry) in entries {
        let chr_name = entry
            .get("chrName")
            .and_then(Value::as_str)
            .unwrap_or(key)
            .trim()
            .to_string();
        if chr_name.is_empty() {
            bail!("finalPathByChr entry has a blank chrName");
        }
        let segments = normalize_final_path_export_segments(entry)
            .with_context(|| format!("finalPathByChr.{chr_name} is invalid"))?;
        if segments.is_empty() {
            continue;
        }
        records.push(FinalPathFastaRecord {
            chr_name,
            final_path_segments: segments,
        });
    }
    if records.is_empty() {
        bail!("finalPathByChr must include at least one non-empty final path");
    }
    Ok(records)
}


mod assembly;
mod files;
mod imports;
mod persistence;
mod project_preview;
mod workspace;

pub use assembly::*;
pub use files::*;
pub use imports::*;
pub use persistence::*;
pub use project_preview::*;
pub use workspace::*;
