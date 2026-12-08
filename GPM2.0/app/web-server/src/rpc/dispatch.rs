#![allow(non_snake_case)]

use serde::de::DeserializeOwned;
use serde_json::{Map, Value, json};

use super::commands::{self, CommandError};
use super::shim::AppHandle;

fn extract_arg<T: DeserializeOwned>(map: &Map<String, Value>, key: &str) -> Result<T, CommandError> {
    let val = map.get(key).cloned().unwrap_or(Value::Null);
    serde_json::from_value(val).map_err(|e| {
        CommandError::runtime(format!("invalid parameter '{key}': {e}"))
    })
}

pub fn workspace_key_from_args(args: &Value) -> Option<String> {
    let obj = args.as_object()?;
    for k in ["workspaceRoot", "extractedPath", "entryPath"] {
        if let Some(s) = obj.get(k).and_then(Value::as_str).map(str::trim).filter(|s| !s.is_empty()) {
            return Some(s.to_string());
        }
    }
    if let Some(req) = obj.get("request").and_then(Value::as_object) {
        if let Some(s) = req.get("workspaceRoot").and_then(Value::as_str).map(str::trim).filter(|s| !s.is_empty()) {
            return Some(s.to_string());
        }
    }
    None
}

pub fn is_mutating_command(command: &str) -> bool {
    !matches!(
        command,
        "open_workspace"
            | "inspect_project_entry"
            | "validate_workspace_integrity"
            | "get_project_copy_defaults"
            | "list_project_initializer_options"
            | "list_project_catalog"
            | "get_grt_project_view"
            | "preview_project_refinement_version"
            | "list_project_refinement_scopes"
            | "preview_refinement_selection"
            | "list_project_chromosomes"
            | "list_new_sequences"
            | "list_chr_view_ctgs"
            | "get_project_overview_sources"
            | "list_reference_track_members"
            | "list_phased_chr_tracks"
            | "list_deleted_ctgs"
            | "get_ctg_detail"
            | "list_ctg_edit_candidates"
            | "get_main_view_history_status"
            | "inspect_main_view_delete"
            | "preview_contig_split"
            | "get_contig_chr_alignments"
            | "get_junction_inspection"
            | "get_track_pairwise_evidence"
            | "list_export_records"
            | "get_runtime_settings"
            | "get_project_preview_cache"
            | "get_project_assembly_view_state"
            | "get_project_local_view_tasks"
            | "list_edit_audit_logs"
            | "list_manual_refinement_exports"
            | "list_manual_refinement_results"
            | "request_import_cancel"
            | "request_project_copy_cancel"
            | "request_auto_pipeline_cancel"
    )
}

pub async fn dispatch_command(
    command: &str,
    args: Value,
    app: AppHandle,
) -> Result<Value, CommandError> {
    let empty = Map::new();
    let map = args.as_object().unwrap_or(&empty);
    match command {
        "get_project_overview_sources" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            Ok(commands::get_project_overview_sources(arg_workspaceRoot, arg_projectId).await?)
        }
        "list_chr_view_ctgs" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_chrName: Option<String> = extract_arg(map, "chrName")?;
            let arg_datasetId: Option<i64> = extract_arg(map, "datasetId")?;
            let arg_previewOnly: Option<bool> = extract_arg(map, "previewOnly")?;
            let arg_previewScope: Option<gpm_next_backend::main_view::preview_delta::PreviewSourceScope> = extract_arg(map, "previewScope")?;
            Ok(commands::list_chr_view_ctgs(arg_workspaceRoot, arg_projectId, arg_chrName, arg_datasetId, arg_previewOnly, arg_previewScope).await?)
        }
        "list_deleted_ctgs" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_chrName: Option<String> = extract_arg(map, "chrName")?;
            let arg_datasetId: Option<i64> = extract_arg(map, "datasetId")?;
            Ok(commands::list_deleted_ctgs(arg_workspaceRoot, arg_projectId, arg_chrName, arg_datasetId)?)
        }
        "list_reference_track_members" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_chrName: String = extract_arg(map, "chrName")?;
            let arg_compact: Option<bool> = extract_arg(map, "compact")?;
            let arg_encoding: Option<String> = extract_arg(map, "encoding")?;
            let res = commands::list_reference_track_members(arg_workspaceRoot, arg_projectId, arg_chrName, arg_compact, arg_encoding).await?;
            serde_json::to_value(res).map_err(|e| CommandError::runtime(format!("serialize error: {e}")))
        }
        "list_phased_chr_tracks" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_parentChrName: String = extract_arg(map, "parentChrName")?;
            Ok(commands::list_phased_chr_tracks(arg_workspaceRoot, arg_projectId, arg_parentChrName).await?)
        }
        "create_phased_chr_track" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_parentChrName: String = extract_arg(map, "parentChrName")?;
            Ok(commands::create_phased_chr_track(arg_workspaceRoot, arg_projectId, arg_parentChrName)?)
        }
        "delete_phased_chr_track" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_phasedTrackId: i64 = extract_arg(map, "phasedTrackId")?;
            Ok(commands::delete_phased_chr_track(arg_workspaceRoot, arg_projectId, arg_phasedTrackId)?)
        }
        "add_ctg_to_phased_chr_track" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_phasedTrackId: i64 = extract_arg(map, "phasedTrackId")?;
            let arg_assemblyCtgId: i64 = extract_arg(map, "assemblyCtgId")?;
            Ok(commands::add_ctg_to_phased_chr_track(arg_workspaceRoot, arg_projectId, arg_phasedTrackId, arg_assemblyCtgId)?)
        }
        "remove_phased_chr_track_item" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_phasedTrackItemId: i64 = extract_arg(map, "phasedTrackItemId")?;
            Ok(commands::remove_phased_chr_track_item(arg_workspaceRoot, arg_projectId, arg_phasedTrackItemId)?)
        }
        "reorder_phased_chr_track_items" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_phasedTrackId: i64 = extract_arg(map, "phasedTrackId")?;
            let arg_itemIds: Vec<i64> = extract_arg(map, "itemIds")?;
            Ok(commands::reorder_phased_chr_track_items(arg_workspaceRoot, arg_projectId, arg_phasedTrackId, arg_itemIds)?)
        }
        "get_ctg_detail" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_assemblyCtgId: i64 = extract_arg(map, "assemblyCtgId")?;
            Ok(commands::get_ctg_detail(arg_workspaceRoot, arg_projectId, arg_assemblyCtgId)?)
        }
        "list_ctg_edit_candidates" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_assemblyCtgId: i64 = extract_arg(map, "assemblyCtgId")?;
            Ok(commands::list_ctg_edit_candidates(arg_workspaceRoot, arg_projectId, arg_assemblyCtgId)?)
        }
        "restore_deleted_ctg" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_deletedCtgRecordId: i64 = extract_arg(map, "deletedCtgRecordId")?;
            Ok(commands::restore_deleted_ctg(arg_workspaceRoot, arg_projectId, arg_deletedCtgRecordId)?)
        }
        "run_ctg_editor_action" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_action: String = extract_arg(map, "action")?;
            let arg_args: Value = extract_arg(map, "args")?;
            Ok(commands::run_ctg_editor_action(arg_workspaceRoot, arg_projectId, arg_action, arg_args)?)
        }
        "get_main_view_history_status" => {
            let arg_request: commands::MainViewHistoryTargetCommandRequest = extract_arg(map, "request")?;
            Ok(commands::get_main_view_history_status(arg_request)?)
        }
        "inspect_main_view_delete" => {
            let arg_request: commands::MainViewBatchDeleteCommandRequest = extract_arg(map, "request")?;
            Ok(commands::inspect_main_view_delete(arg_request)?)
        }
        "run_main_view_editor_action" => {
            let arg_request: commands::RunMainViewEditorActionCommandRequest = extract_arg(map, "request")?;
            Ok(commands::run_main_view_editor_action(arg_request)?)
        }
        "run_main_view_layout_action" => {
            let arg_request: commands::RunMainViewLayoutActionCommandRequest = extract_arg(map, "request")?;
            Ok(commands::run_main_view_layout_action(arg_request)?)
        }
        "run_main_view_batch_delete" => {
            let arg_request: commands::MainViewBatchDeleteCommandRequest = extract_arg(map, "request")?;
            Ok(commands::run_main_view_batch_delete(arg_request)?)
        }
        "undo_main_view_history" => {
            let arg_request: commands::MainViewHistoryTargetCommandRequest = extract_arg(map, "request")?;
            Ok(commands::undo_main_view_history(arg_request)?)
        }
        "redo_main_view_history" => {
            let arg_request: commands::MainViewHistoryTargetCommandRequest = extract_arg(map, "request")?;
            Ok(commands::redo_main_view_history(arg_request)?)
        }
        "reset_main_view_history" => {
            let arg_request: commands::MainViewHistoryTargetCommandRequest = extract_arg(map, "request")?;
            Ok(commands::reset_main_view_history(arg_request)?)
        }
        "get_junction_inspection" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_leftAssemblyCtgId: i64 = extract_arg(map, "leftAssemblyCtgId")?;
            let arg_rightAssemblyCtgId: i64 = extract_arg(map, "rightAssemblyCtgId")?;
            let arg_minAlignmentLength: Option<i64> = extract_arg(map, "minAlignmentLength")?;
            let arg_minIdentityPct: Option<f64> = extract_arg(map, "minIdentityPct")?;
            Ok(commands::get_junction_inspection(arg_workspaceRoot, arg_projectId, arg_leftAssemblyCtgId, arg_rightAssemblyCtgId, arg_minAlignmentLength, arg_minIdentityPct).await?)
        }
        "get_track_pairwise_evidence" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_topAssemblyCtgIds: Vec<i64> = extract_arg(map, "topAssemblyCtgIds")?;
            let arg_bottomAssemblyCtgIds: Vec<i64> = extract_arg(map, "bottomAssemblyCtgIds")?;
            let arg_minAlignmentLength: Option<i64> = extract_arg(map, "minAlignmentLength")?;
            let arg_minIdentityPct: Option<f64> = extract_arg(map, "minIdentityPct")?;
            Ok(commands::get_track_pairwise_evidence(arg_workspaceRoot, arg_projectId, arg_topAssemblyCtgIds, arg_bottomAssemblyCtgIds, arg_minAlignmentLength, arg_minIdentityPct).await?)
        }
        "preview_contig_split" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_args: Value = extract_arg(map, "args")?;
            Ok(commands::preview_contig_split(arg_workspaceRoot, arg_projectId, arg_args)?)
        }
        "get_contig_chr_alignments" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_args: Value = extract_arg(map, "args")?;
            Ok(commands::get_contig_chr_alignments(arg_workspaceRoot, arg_projectId, arg_args).await?)
        }
        "write_final_path_export_text_file" => {
            let arg_outputPath: String = extract_arg(map, "outputPath")?;
            let arg_text: String = extract_arg(map, "text")?;
            Ok(commands::write_final_path_export_text_file(arg_outputPath, arg_text)?)
        }
        "write_final_path_export_binary_file" => {
            let arg_outputPath: String = extract_arg(map, "outputPath")?;
            let arg_bytesBase64: String = extract_arg(map, "bytesBase64")?;
            Ok(commands::write_final_path_export_binary_file(arg_outputPath, arg_bytesBase64)?)
        }
        "export_final_path_fasta" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_chrName: String = extract_arg(map, "chrName")?;
            let arg_finalPathEntry: Value = extract_arg(map, "finalPathEntry")?;
            let arg_outputPath: String = extract_arg(map, "outputPath")?;
            Ok(commands::export_final_path_fasta(arg_workspaceRoot, arg_projectId, arg_chrName, arg_finalPathEntry, arg_outputPath)?)
        }
        "export_project_final_path_fasta" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_finalPathByChr: Value = extract_arg(map, "finalPathByChr")?;
            let arg_outputPath: String = extract_arg(map, "outputPath")?;
            Ok(commands::export_project_final_path_fasta(arg_workspaceRoot, arg_projectId, arg_finalPathByChr, arg_outputPath)?)
        }
        "export_final_path_agp" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_chrName: String = extract_arg(map, "chrName")?;
            let arg_finalPathEntry: Value = extract_arg(map, "finalPathEntry")?;
            let arg_outputPath: String = extract_arg(map, "outputPath")?;
            let arg_includeComponents: Option<bool> = extract_arg(map, "includeComponents")?;
            Ok(commands::export_final_path_agp(arg_workspaceRoot, arg_projectId, arg_chrName, arg_finalPathEntry, arg_outputPath, arg_includeComponents).await?)
        }
        "export_project_final_path_agp" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_finalPathByChr: Value = extract_arg(map, "finalPathByChr")?;
            let arg_outputPath: String = extract_arg(map, "outputPath")?;
            let arg_includeComponents: Option<bool> = extract_arg(map, "includeComponents")?;
            Ok(commands::export_project_final_path_agp(arg_workspaceRoot, arg_projectId, arg_finalPathByChr, arg_outputPath, arg_includeComponents).await?)
        }
        "export_manual_refinement" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_outputPath: String = extract_arg(map, "outputPath")?;
            let arg_request: gpm_next_backend::degap_jobs::ManualRefinementRequest = extract_arg(map, "request")?;
            Ok(commands::export_manual_refinement(arg_workspaceRoot, arg_projectId, arg_outputPath, arg_request).await?)
        }
        "import_manual_refinement_results" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_zipPath: String = extract_arg(map, "zipPath")?;
            Ok(commands::import_manual_refinement_results(arg_workspaceRoot, arg_projectId, arg_zipPath).await?)
        }
        "list_manual_refinement_results" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            Ok(commands::list_manual_refinement_results(arg_workspaceRoot, arg_projectId).await?)
        }
        "list_manual_refinement_exports" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            Ok(commands::list_manual_refinement_exports(arg_workspaceRoot, arg_projectId).await?)
        }
        "undo_manual_refinement_locus" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_locusId: String = extract_arg(map, "locusId")?;
            let arg_expectedRevision: u64 = extract_arg(map, "expectedRevision")?;
            Ok(commands::undo_manual_refinement_locus(arg_workspaceRoot, arg_projectId, arg_locusId, arg_expectedRevision).await?)
        }
        "switch_manual_refinement_locus" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_locusId: String = extract_arg(map, "locusId")?;
            let arg_expectedRevision: u64 = extract_arg(map, "expectedRevision")?;
            let arg_resultSha256: String = extract_arg(map, "resultSha256")?;
            let arg_tool: String = extract_arg(map, "tool")?;
            Ok(commands::switch_manual_refinement_locus(arg_workspaceRoot, arg_projectId, arg_locusId, arg_expectedRevision, arg_resultSha256, arg_tool).await?)
        }
        "export_degap_jobs" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_outputDir: String = extract_arg(map, "outputDir")?;
            let arg_settings: Value = extract_arg(map, "settings")?;
            let arg_jobs: Value = extract_arg(map, "jobs")?;
            Ok(commands::export_degap_jobs(arg_workspaceRoot, arg_projectId, arg_outputDir, arg_settings, arg_jobs)?)
        }
        "import_zip" => {
            let arg_zipPath: String = extract_arg(map, "zipPath")?;
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_runId: Option<String> = extract_arg(map, "runId")?;
            let arg_importParallelism: Option<String> = extract_arg(map, "importParallelism")?;
            let arg_requireNewWorkspace: Option<bool> = extract_arg(map, "requireNewWorkspace")?;
            Ok(commands::import_zip(app.clone(), arg_zipPath, arg_workspaceRoot, arg_runId, arg_importParallelism, arg_requireNewWorkspace).await?)
        }
        "import_extracted" => {
            let arg_extractedPath: String = extract_arg(map, "extractedPath")?;
            let arg_runId: Option<String> = extract_arg(map, "runId")?;
            let arg_importParallelism: Option<String> = extract_arg(map, "importParallelism")?;
            Ok(commands::import_extracted(app.clone(), arg_extractedPath, arg_runId, arg_importParallelism).await?)
        }
        "import_add_dataset_package" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_zipPath: String = extract_arg(map, "zipPath")?;
            let arg_runId: Option<String> = extract_arg(map, "runId")?;
            Ok(commands::import_add_dataset_package(app.clone(), arg_workspaceRoot, arg_zipPath, arg_runId).await?)
        }
        "import_add_ctg_package" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_zipPath: String = extract_arg(map, "zipPath")?;
            let arg_expectedTargetChr: Option<String> = extract_arg(map, "expectedTargetChr")?;
            let arg_expectedTargetTrack: Option<String> = extract_arg(map, "expectedTargetTrack")?;
            let arg_degapResultsOnly: Option<bool> = extract_arg(map, "degapResultsOnly")?;
            let arg_runId: Option<String> = extract_arg(map, "runId")?;
            Ok(commands::import_add_ctg_package(app.clone(), arg_workspaceRoot, arg_projectId, arg_zipPath, arg_expectedTargetChr, arg_expectedTargetTrack, arg_degapResultsOnly, arg_runId).await?)
        }
        "request_import_cancel" => {
            let arg_runId: String = extract_arg(map, "runId")?;
            Ok(commands::request_import_cancel(arg_runId)?)
        }
        "list_export_records" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_limit: Option<i64> = extract_arg(map, "limit")?;
            Ok(commands::list_export_records(arg_workspaceRoot, arg_projectId, arg_limit)?)
        }
        "get_runtime_settings" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            Ok(commands::get_runtime_settings(arg_workspaceRoot)?)
        }
        "update_runtime_settings" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_degapWorkspaceSettings: Option<Value> = extract_arg(map, "degapWorkspaceSettings")?;
            Ok(commands::update_runtime_settings(arg_workspaceRoot, arg_degapWorkspaceSettings)?)
        }
        "get_project_assembly_view_state" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            Ok(commands::get_project_assembly_view_state(arg_workspaceRoot, arg_projectId).await?)
        }
        "update_project_assembly_view_state" => {
            let arg_request: commands::UpdateProjectAssemblyViewStateCommandRequest = extract_arg(map, "request")?;
            Ok(commands::update_project_assembly_view_state(arg_request)?)
        }
        "append_edit_audit_log" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_category: String = extract_arg(map, "category")?;
            let arg_action: String = extract_arg(map, "action")?;
            let arg_detail: Option<String> = extract_arg(map, "detail")?;
            Ok(commands::append_edit_audit_log(arg_workspaceRoot, arg_projectId, arg_category, arg_action, arg_detail)?)
        }
        "list_edit_audit_logs" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_limit: Option<i64> = extract_arg(map, "limit")?;
            Ok(commands::list_edit_audit_logs(arg_workspaceRoot, arg_projectId, arg_limit)?)
        }
        "clear_edit_audit_logs" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            Ok(commands::clear_edit_audit_logs(arg_workspaceRoot, arg_projectId)?)
        }
        "get_project_local_view_tasks" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            Ok(commands::get_project_local_view_tasks(arg_workspaceRoot, arg_projectId).await?)
        }
        "set_project_local_view_tasks" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_state: Value = extract_arg(map, "state")?;
            commands::set_project_local_view_tasks(arg_workspaceRoot, arg_projectId, arg_state).await?;
            Ok(Value::Null)
        }
        "get_project_preview_cache" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_modelVersion: i64 = extract_arg(map, "modelVersion")?;
            let arg_expectedIdentity: Option<String> = extract_arg(map, "expectedIdentity")?;
            let arg_sinceRevision: Option<i64> = extract_arg(map, "sinceRevision")?;
            Ok(commands::get_project_preview_cache(arg_workspaceRoot, arg_projectId, arg_modelVersion, arg_expectedIdentity, arg_sinceRevision).await?)
        }
        "put_project_preview_cache" => {
            let arg_request: commands::PutProjectPreviewCacheRequest = extract_arg(map, "request")?;
            Ok(commands::put_project_preview_cache(arg_request).await?)
        }
        "reveal_project_location" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            commands::reveal_project_location(arg_workspaceRoot)?;
            Ok(Value::Null)
        }
        "reveal_catalog_location" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_objectType: String = extract_arg(map, "objectType")?;
            let arg_objectId: i64 = extract_arg(map, "objectId")?;
            let arg_locationIndex: usize = extract_arg(map, "locationIndex")?;
            commands::reveal_catalog_location(arg_workspaceRoot, arg_projectId, arg_objectType, arg_objectId, arg_locationIndex)?;
            Ok(Value::Null)
        }
        "list_project_catalog" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            Ok(commands::list_project_catalog(arg_workspaceRoot, arg_projectId)?)
        }
        "update_project_catalog" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_request: gpm_next_backend::project_catalog::CatalogUpdate = extract_arg(map, "request")?;
            Ok(commands::update_project_catalog(arg_workspaceRoot, arg_request)?)
        }
        "list_project_initializer_options" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            Ok(commands::list_project_initializer_options(arg_workspaceRoot)?)
        }
        "open_workspace" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_historyPaths: Option<Vec<String>> = extract_arg(map, "historyPaths")?;
            Ok(commands::open_workspace(arg_workspaceRoot, arg_historyPaths)?)
        }
        "inspect_project_entry" => {
            let arg_entryPath: String = extract_arg(map, "entryPath")?;
            let arg_timestamp: String = extract_arg(map, "timestamp")?;
            Ok(commands::inspect_project_entry(arg_entryPath, arg_timestamp).await?)
        }
        "validate_workspace_integrity" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            Ok(commands::validate_workspace_integrity(arg_workspaceRoot)?)
        }
        "delete_workspace_directory" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            Ok(commands::delete_workspace_directory(arg_workspaceRoot)?)
        }
        "get_project_copy_defaults" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            Ok(commands::get_project_copy_defaults(arg_workspaceRoot)?)
        }
        "copy_project_workspace" => {
            let arg_request: commands::CopyProjectWorkspaceCommandRequest = extract_arg(map, "request")?;
            Ok(commands::copy_project_workspace(app.clone(), arg_request).await?)
        }
        "request_project_copy_cancel" => {
            let arg_runId: String = extract_arg(map, "runId")?;
            Ok(commands::request_project_copy_cancel(arg_runId)?)
        }
        "initialize_project" => {
            let arg_request: commands::InitializeProjectCommandRequest = extract_arg(map, "request")?;
            Ok(commands::initialize_project(arg_request)?)
        }
        "get_grt_project_view" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            Ok(commands::get_grt_project_view(arg_workspaceRoot, arg_projectId).await?)
        }
        "preview_project_refinement_version" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_tool: String = extract_arg(map, "tool")?;
            let arg_versionId: String = extract_arg(map, "versionId")?;
            Ok(commands::preview_project_refinement_version(arg_workspaceRoot, arg_projectId, arg_tool, arg_versionId).await?)
        }
        "list_project_refinement_scopes" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            Ok(commands::list_project_refinement_scopes(arg_workspaceRoot, arg_projectId).await?)
        }
        "preview_refinement_selection" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_request: Value = extract_arg(map, "request")?;
            Ok(commands::preview_refinement_selection(arg_workspaceRoot, arg_projectId, arg_request).await?)
        }
        "commit_refinement_selection" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_request: Value = extract_arg(map, "request")?;
            Ok(commands::commit_refinement_selection(arg_workspaceRoot, arg_projectId, arg_request).await?)
        }
        "update_project" => {
            let arg_request: commands::UpdateProjectCommandRequest = extract_arg(map, "request")?;
            Ok(commands::update_project(arg_request)?)
        }
        "delete_project" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            Ok(commands::delete_project(arg_workspaceRoot, arg_projectId).await?)
        }
        "bootstrap_project_assembly" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_runId: Option<String> = extract_arg(map, "runId")?;
            Ok(commands::bootstrap_project_assembly(arg_workspaceRoot, arg_projectId, arg_runId).await?)
        }
        "auto_assign_chr" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_runId: Option<String> = extract_arg(map, "runId")?;
            Ok(commands::auto_assign_chr(arg_workspaceRoot, arg_projectId, arg_runId).await?)
        }
        "auto_orient_contigs" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_runId: Option<String> = extract_arg(map, "runId")?;
            Ok(commands::auto_orient_contigs(arg_workspaceRoot, arg_projectId, arg_runId).await?)
        }
        "auto_orient_contigs_for_dataset" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_datasetId: i64 = extract_arg(map, "datasetId")?;
            let arg_runId: Option<String> = extract_arg(map, "runId")?;
            Ok(commands::auto_orient_contigs_for_dataset(arg_workspaceRoot, arg_projectId, arg_datasetId, arg_runId).await?)
        }
        "request_auto_pipeline_cancel" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_runId: String = extract_arg(map, "runId")?;
            Ok(commands::request_auto_pipeline_cancel(arg_workspaceRoot, arg_projectId, arg_runId)?)
        }
        "set_project_auto_pipeline_done" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_done: Option<bool> = extract_arg(map, "done")?;
            Ok(commands::set_project_auto_pipeline_done(arg_workspaceRoot, arg_projectId, arg_done)?)
        }
        "list_project_chromosomes" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_includeMarkerSources: Option<bool> = extract_arg(map, "includeMarkerSources")?;
            Ok(commands::list_project_chromosomes(arg_workspaceRoot, arg_projectId, arg_includeMarkerSources).await?)
        }
        "list_new_sequences" => {
            let arg_workspaceRoot: String = extract_arg(map, "workspaceRoot")?;
            let arg_projectId: i64 = extract_arg(map, "projectId")?;
            let arg_limit: Option<i64> = extract_arg(map, "limit")?;
            Ok(commands::list_new_sequences(arg_workspaceRoot, arg_projectId, arg_limit)?)
        }
        "app_update_status" => Ok(json!({ "enabled": false, "phase": "idle", "currentVersion": env!("CARGO_PKG_VERSION"), "version": null, "ready": false, "source": "hpc-web" })),
        "app_update_check" => Ok(json!({ "enabled": false, "phase": "idle", "currentVersion": env!("CARGO_PKG_VERSION"), "version": null, "ready": false, "source": "hpc-web" })),
        "probe_local_view_drag" | "set_local_view_pinned" => Ok(json!({ "ok": true, "mode": "hpc-web" })),
        _ => Err(CommandError::runtime(format!("unknown RPC command: {command}"))),
    }
}
