use super::*;

// Keep paths as a single argument, never interpolate them into a shell command.
fn directory_open_command(directory: &Path) -> Result<std::process::Command> {
    if !directory.is_absolute() || !directory.is_dir() {
        bail!(
            "directory does not exist or is not an absolute directory: {}",
            directory.display()
        );
    }
    #[cfg(target_os = "windows")]
    let mut command = std::process::Command::new("explorer.exe");
    #[cfg(target_os = "macos")]
    let mut command = std::process::Command::new("open");
    #[cfg(not(any(target_os = "windows", target_os = "macos")))]
    let mut command = std::process::Command::new("xdg-open");
    // Normalize slash-separated workspace history paths for Windows Explorer.
    command.arg(directory.components().collect::<PathBuf>());
    Ok(command)
}

#[tauri::command]
#[allow(non_snake_case)]
pub fn reveal_project_location(workspaceRoot: String) -> CommandResult<()> {
    (|| {
        directory_open_command(Path::new(&workspaceRoot))?
            .spawn()
            .context("failed to open project directory")?;
        Ok(())
    })()
    .map_err(format_error)
}

#[tauri::command]
#[allow(non_snake_case)]
pub fn reveal_catalog_location(
    workspaceRoot: String,
    projectId: i64,
    objectType: String,
    objectId: i64,
    locationIndex: usize,
) -> CommandResult<()> {
    (|| {
        let directory = gpm_next_backend::project_catalog::resolve_catalog_directory(
            &project_db_path(&workspaceRoot),
            projectId,
            &objectType,
            objectId,
            locationIndex,
        )?;
        directory_open_command(&directory)?
            .spawn()
            .context("failed to open dataset directory")?;
        Ok(())
    })()
    .map_err(format_error)
}

#[tauri::command]
#[allow(non_snake_case)]
pub fn list_project_catalog(workspaceRoot: String, projectId: i64) -> CommandResult<Value> {
    (|| {
        Ok(serde_json::to_value(
            gpm_next_backend::project_catalog::list_project_catalog(
                &project_db_path(&workspaceRoot),
                projectId,
            )?,
        )?)
    })()
    .map_err(format_error)
}

#[tauri::command]
#[allow(non_snake_case)]
pub fn update_project_catalog(
    workspaceRoot: String,
    request: gpm_next_backend::project_catalog::CatalogUpdate,
) -> CommandResult<Value> {
    (|| {
        Ok(serde_json::to_value(
            gpm_next_backend::project_catalog::update_project_catalog(
                &project_db_path(&workspaceRoot),
                &request,
            )?,
        )?)
    })()
    .map_err(format_error)
}

#[tauri::command]
#[allow(non_snake_case)]
pub fn list_project_initializer_options(workspaceRoot: String) -> CommandResult<Value> {
    read_initializer_options(&workspaceRoot, false).map_err(format_error)
}

#[tauri::command]
#[allow(non_snake_case)]
pub fn open_workspace(
    workspaceRoot: String,
    historyPaths: Option<Vec<String>>,
) -> CommandResult<Value> {
    (|| {
        let canonical =
            gpm_next_backend::project_entry::canonical_workspace_path(Path::new(&workspaceRoot))?;
        let readable = gpm_next_backend::project_entry::display_path(&canonical);
        let mut result = read_initializer_options(&readable, true)?;
        result["workspaceAliases"] = json!(gpm_next_backend::project_entry::workspace_aliases(
            &canonical,
            &historyPaths.unwrap_or_default()
        ));
        Ok(result)
    })()
    .map_err(format_error)
}

#[tauri::command]
#[allow(non_snake_case)]
pub async fn inspect_project_entry(entryPath: String, timestamp: String) -> CommandResult<Value> {
    tauri::async_runtime::spawn_blocking(move || {
        gpm_next_backend::project_entry::inspect_project_entry(Path::new(&entryPath), &timestamp)
            .and_then(|entry| serde_json::to_value(entry).map_err(Into::into))
    })
    .await
    .map_err(|err| format!("project entry inspection failed: {err}"))?
    .map_err(format_error)
}

#[tauri::command]
#[allow(non_snake_case)]
pub fn validate_workspace_integrity(workspaceRoot: String) -> CommandResult<Value> {
    (|| {
        let workspace_root = Path::new(&workspaceRoot);
        if !workspace_root.exists() {
            bail!(
                "workspace root does not exist: {}",
                workspace_root.display()
            );
        }
        if !workspace_root.is_dir() {
            bail!(
                "workspace root is not a directory: {}",
                workspace_root.display()
            );
        }

        let project_db = workspace_root.join("project.sqlite");
        let metadata_reference = workspace_root.join("metadata/reference.tsv");
        let metadata_datasets = workspace_root.join("metadata/datasets.tsv");
        let data_reference_dir = workspace_root.join("data/reference");
        let data_datasets_dir = workspace_root.join("data/datasets");
        let runs_dir = workspace_root.join("runs");

        let mut missing = Vec::new();
        if !project_db.exists() || !project_db.is_file() {
            missing.push("project.sqlite".to_string());
        }
        if !metadata_reference.exists() || !metadata_reference.is_file() {
            missing.push("metadata/reference.tsv".to_string());
        }
        if !metadata_datasets.exists() || !metadata_datasets.is_file() {
            missing.push("metadata/datasets.tsv".to_string());
        }
        if !data_reference_dir.exists() || !data_reference_dir.is_dir() {
            missing.push("data/reference".to_string());
        } else if !directory_has_entries(&data_reference_dir)? {
            missing.push("data/reference/*".to_string());
        }
        if !data_datasets_dir.exists() || !data_datasets_dir.is_dir() {
            missing.push("data/datasets".to_string());
        } else if !directory_has_entries(&data_datasets_dir)? {
            missing.push("data/datasets/*".to_string());
        }
        if !runs_dir.exists() || !runs_dir.is_dir() {
            missing.push("runs".to_string());
        }

        let result_paf_count = count_named_files_recursive(&runs_dir, "result.paf")?;
        if result_paf_count == 0 {
            missing.push("runs/*/result.paf".to_string());
        }

        Ok(json!({
            "workspaceRoot": workspaceRoot,
            "ok": missing.is_empty(),
            "missing": missing,
            "resultPafCount": result_paf_count
        }))
    })()
    .map_err(format_error)
}

#[tauri::command]
#[allow(non_snake_case)]
pub fn delete_workspace_directory(workspaceRoot: String) -> CommandResult<Value> {
    (|| {
        let workspace_root = Path::new(&workspaceRoot);
        if !workspace_root.exists() {
            return Ok(json!({
                "workspaceRoot": workspaceRoot,
                "deleted": false,
                "reason": "not_found"
            }));
        }
        if !workspace_root.is_dir() {
            bail!(
                "workspace root is not a directory: {}",
                workspace_root.display()
            );
        }
        if !looks_like_deletable_workspace_root(workspace_root) {
            bail!(
                "refuse to delete non-workspace directory (not recognized as workspace/bundle root): {}",
                workspace_root.display()
            );
        }
        fs::remove_dir_all(workspace_root).with_context(|| {
            format!(
                "failed to delete workspace directory {}",
                workspace_root.display()
            )
        })?;
        Ok(json!({
            "workspaceRoot": workspaceRoot,
            "deleted": true
        }))
    })()
    .map_err(format_error)
}

#[tauri::command]
#[allow(non_snake_case)]
pub fn get_project_copy_defaults(workspaceRoot: String) -> CommandResult<Value> {
    (|| {
        let defaults = backend_get_project_copy_defaults(Path::new(&workspaceRoot))?;
        Ok(json!({
            "targetRoot": path_to_string(&defaults.target_root),
            "projectName": defaults.project_name,
            "copyIndex": defaults.copy_index
        }))
    })()
    .map_err(format_error)
}

#[tauri::command]
pub async fn copy_project_workspace(
    app: AppHandle,
    request: CopyProjectWorkspaceCommandRequest,
) -> CommandResult<Value> {
    let CopyProjectWorkspaceCommandRequest {
        workspace_root,
        target_root,
        project_name,
        run_id,
    } = request;
    let run_id = normalize_optional_run_id(run_id);
    tauri::async_runtime::spawn_blocking(move || {
        let progress_run_id = run_id.clone();
        let app_for_progress = app.clone();
        let cancel_run_id = run_id.clone();
        let mut on_progress = move |progress: ProjectCopyProgress| {
            let Some(run_id) = progress_run_id.as_deref() else {
                return;
            };
            let _ = app_for_progress.emit(
                "gpm-next://project-copy-progress",
                json!({
                    "runId": run_id,
                    "stage": progress.stage,
                    "detail": progress.detail,
                    "completedBytes": progress.completed_bytes,
                    "totalBytes": progress.total_bytes,
                    "completedFiles": progress.completed_files,
                    "totalFiles": progress.total_files,
                    "cancellable": progress.cancellable
                }),
            );
        };
        let mut should_cancel = move || {
            cancel_run_id
                .as_deref()
                .is_some_and(project_copy_cancel::is_cancelled)
        };
        let result = backend_copy_project_workspace(
            Path::new(&workspace_root),
            Path::new(&target_root),
            &project_name,
            &mut on_progress,
            &mut should_cancel,
        );
        if let Some(run_id) = run_id.as_deref() {
            let _ = project_copy_cancel::clear_cancel(run_id);
        }
        result
            .map(|copied| {
                json!({
                    "workspaceRoot": path_to_string(&copied.workspace_root),
                    "projectName": copied.project_name,
                    "copyIndex": copied.copy_index,
                    "projectCount": copied.project_count
                })
            })
            .map_err(format_error)
    })
    .await
    .map_err(|error| format!("failed to join copy_project_workspace task: {error}"))?
}

#[tauri::command]
#[allow(non_snake_case)]
pub fn request_project_copy_cancel(runId: String) -> CommandResult<Value> {
    let run_id = runId.trim().to_string();
    let cancel_requested = !run_id.is_empty();
    let newly_registered = project_copy_cancel::request_cancel(&run_id);
    Ok(json!({
        "runId": run_id,
        "cancelRequested": cancel_requested,
        "newlyRegistered": newly_registered
    }))
}

#[tauri::command]
pub fn initialize_project(request: InitializeProjectCommandRequest) -> CommandResult<Value> {
    let InitializeProjectCommandRequest {
        workspace_root,
        project_name,
        phased_assembly_enabled,
    } = request;
    (|| {
        let project_db = project_db_path(&workspace_root);
        let summary = backend_initialize_grt_project_with_options(
            &project_db,
            &project_name,
            phased_assembly_enabled,
        )?;
        let options = backend_list_initializer_options(&project_db)?;
        let existing_projects = map_existing_projects(options.existing_projects);
        let grt_project_view = backend_load_grt_project_view(&project_db, summary.project_id)?;
        Ok(json!({
            "projectId": summary.project_id,
            "projectName": summary.project_name,
            "version": summary.version,
            "referenceGenomeId": summary.reference_genome_id,
            "primaryDatasetId": summary.primary_dataset_id,
            "supportDatasetIds": summary.support_dataset_ids,
            "projectDatasetCount": summary.project_dataset_count,
            "phasedAssemblyEnabled": summary.phased_assembly_enabled,
            "chrAssignmentMinCoveragePercent": summary.chr_assignment_min_coverage_percent,
            "assemblySeqCount": summary.assembly_seq_count,
            "assemblyCtgCount": summary.assembly_ctg_count,
            "materializedSourceCardCount": summary.materialized_source_card_count,
            "grtProjectView": serde_json::to_value(grt_project_view)?,
            "existingProjects": existing_projects
        }))
    })()
    .map_err(format_error)
}

#[tauri::command]
#[allow(non_snake_case)]
pub async fn get_grt_project_view(workspaceRoot: String, projectId: i64) -> CommandResult<Value> {
    run_blocking_command("get_grt_project_view", move || {
        (|| {
            let project_db = project_db_path(&workspaceRoot);
            let options = backend_list_initializer_options(&project_db)?;
            if !options
                .existing_projects
                .iter()
                .any(|project| project.id == projectId)
            {
                bail!("project_id {projectId} does not exist");
            }
            Ok(serde_json::to_value(backend_load_grt_project_view(
                &project_db,
                projectId,
            )?)?)
        })()
        .map_err(format_error)
    })
    .await
}

#[tauri::command]
#[allow(non_snake_case)]
pub async fn preview_project_refinement_version(
    workspaceRoot: String,
    projectId: i64,
    tool: String,
    versionId: String,
) -> CommandResult<Value> {
    run_blocking_command("preview_project_refinement_version", move || {
        gpm_next_backend::grt_package::preview_project_refinement_version(
            &project_db_path(&workspaceRoot),
            projectId,
            &tool,
            &versionId,
        )
        .map_err(format_error)
    })
    .await
}

#[tauri::command]
#[allow(non_snake_case)]
pub async fn list_project_refinement_scopes(
    workspaceRoot: String,
    projectId: i64,
) -> CommandResult<Value> {
    run_blocking_command("list_project_refinement_scopes", move || {
        gpm_next_backend::refinement_election::list_project_refinement_scopes(
            Path::new(&workspaceRoot),
            projectId,
        )
        .map_err(format_error)
    })
    .await
}

#[tauri::command]
#[allow(non_snake_case)]
pub async fn preview_refinement_selection(
    workspaceRoot: String,
    projectId: i64,
    request: Value,
) -> CommandResult<Value> {
    run_blocking_command("preview_refinement_selection", move || {
        let req: gpm_next_backend::refinement_election::SelectionPreviewRequest =
            serde_json::from_value(request)
                .context("invalid refinement selection preview request")
                .map_err(format_error)?;
        let preview = gpm_next_backend::refinement_election::preview_refinement_selection(
            Path::new(&workspaceRoot),
            projectId,
            &req,
        )
        .map_err(format_error)?;
        serde_json::to_value(preview).map_err(|e| format_error(anyhow::Error::from(e)))
    })
    .await
}

#[tauri::command]
#[allow(non_snake_case)]
pub async fn commit_refinement_selection(
    workspaceRoot: String,
    projectId: i64,
    request: Value,
) -> CommandResult<Value> {
    run_blocking_command("commit_refinement_selection", move || {
        let req: gpm_next_backend::refinement_election::SelectionCommitRequest =
            serde_json::from_value(request)
                .context("invalid refinement selection commit request")
                .map_err(format_error)?;
        let committed = gpm_next_backend::refinement_election::commit_refinement_selection(
            Path::new(&workspaceRoot),
            projectId,
            &req,
        )
        .map_err(format_error)?;
        serde_json::to_value(committed).map_err(|e| format_error(anyhow::Error::from(e)))
    })
    .await
}

#[tauri::command]
pub fn update_project(request: UpdateProjectCommandRequest) -> CommandResult<Value> {
    let UpdateProjectCommandRequest {
        workspace_root,
        project_id,
        project_name,
        reference_genome_id,
        primary_dataset_id,
        support_dataset_ids,
        chr_assignment_min_coverage_percent,
        phased_assembly_enabled,
    } = request;
    (|| {
        let project_db = project_db_path(&workspace_root);
        let summary = backend_update_project(
            &project_db,
            &ProjectUpdateRequest {
                project_id,
                project_name,
                reference_genome_id,
                primary_dataset_id,
                support_dataset_ids: support_dataset_ids.unwrap_or_default(),
                phased_assembly_enabled,
                chr_assignment_min_coverage_percent,
            },
        )?;
        let options = backend_list_initializer_options(&project_db)?;
        let existing_projects = map_existing_projects(options.existing_projects);
        Ok(json!({
            "projectId": summary.project_id,
            "projectName": summary.project_name,
            "referenceGenomeId": summary.reference_genome_id,
            "primaryDatasetId": summary.primary_dataset_id,
            "projectDatasetCount": summary.project_dataset_count,
            "phasedAssemblyEnabled": summary.phased_assembly_enabled,
            "chrAssignmentMinCoveragePercent": summary.chr_assignment_min_coverage_percent,
            "isProcessed": summary.is_processed,
            "existingProjects": existing_projects
        }))
    })()
    .map_err(format_error)
}

#[tauri::command]
#[allow(non_snake_case)]
pub async fn delete_project(workspaceRoot: String, projectId: i64) -> CommandResult<Value> {
    tauri::async_runtime::spawn_blocking(move || {
        (|| {
            let project_db = project_db_path(&workspaceRoot);
            backend_delete_project(&project_db, projectId)?;
            Ok(json!({
                "projectId": projectId,
                "deleted": true
            }))
        })()
        .map_err(format_error)
    })
    .await
    .map_err(|error| format!("failed to join delete_project task: {error}"))?
}

#[tauri::command]
#[allow(non_snake_case)]
pub async fn bootstrap_project_assembly(
    workspaceRoot: String,
    projectId: i64,
    runId: Option<String>,
) -> CommandResult<Value> {
    tauri::async_runtime::spawn_blocking(move || {
        (|| {
            let run_id = runId.as_deref();
            let project_db = project_db_path(&workspaceRoot);
            let mut should_cancel =
                || is_auto_pipeline_cancelled(&workspaceRoot, projectId, run_id);
            let summary = backend_bootstrap_project_assembly_cancel(
                &project_db,
                projectId,
                &mut should_cancel,
            );
            if summary
                .as_ref()
                .err()
                .is_some_and(|_| is_auto_pipeline_cancelled(&workspaceRoot, projectId, run_id))
            {
                clear_auto_pipeline_cancel(&workspaceRoot, projectId, run_id);
            }
            let summary = summary?;
            Ok(json!({
                "projectId": summary.project_id,
                "assemblySeqCount": summary.assembly_seq_count,
                "assemblyCtgCount": summary.assembly_ctg_count,
                "assemblyMemberCount": summary.assembly_member_count
            }))
        })()
        .map_err(format_error)
    })
    .await
    .map_err(|error| format!("failed to join bootstrap_project_assembly task: {error}"))?
}

#[tauri::command]
#[allow(non_snake_case)]
pub async fn auto_assign_chr(
    workspaceRoot: String,
    projectId: i64,
    runId: Option<String>,
) -> CommandResult<Value> {
    tauri::async_runtime::spawn_blocking(move || {
        (|| {
            let run_id = runId.as_deref();
            let project_db = project_db_path(&workspaceRoot);
            let mut should_cancel =
                || is_auto_pipeline_cancelled(&workspaceRoot, projectId, run_id);
            let summary = backend_auto_assign_chr_cancel(
                &project_db,
                projectId,
                &AutoAssignChrParams {
                    alignment_block_size: 1000,
                    alignment_coverage_percent: 25.0,
                    assign_unplaced: true,
                    reposition_anchored: false,
                    skip_manual: true,
                },
                &mut should_cancel,
            );
            if summary
                .as_ref()
                .err()
                .is_some_and(|_| is_auto_pipeline_cancelled(&workspaceRoot, projectId, run_id))
            {
                clear_auto_pipeline_cancel(&workspaceRoot, projectId, run_id);
            }
            let summary = summary?;
            Ok(json!({
                "projectId": summary.project_id,
                "processedCtgCount": summary.processed_ctg_count,
                "assignedCount": summary.assigned_count,
                "repositionedCount": summary.repositioned_count,
                "clearedCount": summary.cleared_count,
                "skippedManualCount": summary.skipped_manual_count,
                "noEvidenceCount": summary.no_evidence_count,
                "refreshedChrCount": summary.refreshed_chr_count
            }))
        })()
        .map_err(format_error)
    })
    .await
    .map_err(|error| format!("failed to join auto_assign_chr task: {error}"))?
}

#[tauri::command]
#[allow(non_snake_case)]
pub async fn auto_orient_contigs(
    workspaceRoot: String,
    projectId: i64,
    runId: Option<String>,
) -> CommandResult<Value> {
    tauri::async_runtime::spawn_blocking(move || {
        (|| {
            let run_id = runId.as_deref();
            let mut should_cancel =
                || is_auto_pipeline_cancelled(&workspaceRoot, projectId, run_id);
            let summary = backend_auto_orient_contigs_cancel(
                &project_db_path(&workspaceRoot),
                projectId,
                &AutoOrientContigsParams {
                    alignment_block_size: 1000,
                    alignment_coverage_percent: 25.0,
                    skip_manual: true,
                },
                &mut should_cancel,
            );
            if summary
                .as_ref()
                .err()
                .is_some_and(|_| is_auto_pipeline_cancelled(&workspaceRoot, projectId, run_id))
            {
                clear_auto_pipeline_cancel(&workspaceRoot, projectId, run_id);
            }
            let summary = summary?;
            Ok(json!({
                "projectId": summary.project_id,
                "processedCtgCount": summary.processed_ctg_count,
                "orientedCtgCount": summary.oriented_ctg_count,
                "flippedCtgCount": summary.flipped_ctg_count,
                "noEvidenceCount": summary.no_evidence_count,
                "skippedManualCount": summary.skipped_manual_count
            }))
        })()
        .map_err(format_error)
    })
    .await
    .map_err(|error| format!("failed to join auto_orient_contigs task: {error}"))?
}

#[tauri::command]
#[allow(non_snake_case)]
pub async fn auto_orient_contigs_for_dataset(
    workspaceRoot: String,
    projectId: i64,
    datasetId: i64,
    runId: Option<String>,
) -> CommandResult<Value> {
    tauri::async_runtime::spawn_blocking(move || {
        (|| {
            let run_id = runId.as_deref();
            let mut should_cancel =
                || is_auto_pipeline_cancelled(&workspaceRoot, projectId, run_id);
            let summary = backend_auto_orient_contigs_for_dataset_cancel(
                &project_db_path(&workspaceRoot),
                projectId,
                datasetId,
                &AutoOrientContigsParams {
                    alignment_block_size: 1000,
                    alignment_coverage_percent: 25.0,
                    skip_manual: true,
                },
                &mut should_cancel,
            );
            if summary
                .as_ref()
                .err()
                .is_some_and(|_| is_auto_pipeline_cancelled(&workspaceRoot, projectId, run_id))
            {
                clear_auto_pipeline_cancel(&workspaceRoot, projectId, run_id);
            }
            let summary = summary?;
            Ok(json!({
                "projectId": summary.project_id,
                "datasetId": datasetId,
                "processedCtgCount": summary.processed_ctg_count,
                "orientedCtgCount": summary.oriented_ctg_count,
                "flippedCtgCount": summary.flipped_ctg_count,
                "noEvidenceCount": summary.no_evidence_count,
                "skippedManualCount": summary.skipped_manual_count
            }))
        })()
        .map_err(format_error)
    })
    .await
    .map_err(|error| format!("failed to join auto_orient_contigs_for_dataset task: {error}"))?
}

#[tauri::command]
#[allow(non_snake_case)]
pub fn request_auto_pipeline_cancel(
    workspaceRoot: String,
    projectId: i64,
    runId: String,
) -> CommandResult<Value> {
    let requested = auto_pipeline_cancel::request_cancel(&workspaceRoot, projectId, &runId);
    Ok(json!({
        "workspaceRoot": workspaceRoot,
        "projectId": projectId,
        "runId": runId,
        "requested": requested
    }))
}

#[tauri::command]
#[allow(non_snake_case)]
pub fn set_project_auto_pipeline_done(
    workspaceRoot: String,
    projectId: i64,
    done: Option<bool>,
) -> CommandResult<Value> {
    (|| {
        let project_db = project_db_path(&workspaceRoot);
        let done = done.unwrap_or(true);
        backend_set_project_auto_pipeline_done(&project_db, projectId, done)?;
        let options = backend_list_initializer_options(&project_db)?;
        let existing_projects = map_existing_projects(options.existing_projects);
        Ok(json!({
            "projectId": projectId,
            "autoPipelineDone": done,
            "existingProjects": existing_projects
        }))
    })()
    .map_err(format_error)
}

#[tauri::command]
#[allow(non_snake_case)]
pub async fn list_project_chromosomes(
    workspaceRoot: String,
    projectId: i64,
    includeMarkerSources: Option<bool>,
) -> CommandResult<Value> {
    run_blocking_command("list_project_chromosomes", move || {
        (|| {
            let chromosomes =
                backend_list_project_chromosomes(&project_db_path(&workspaceRoot), projectId)?;
            let items = chromosomes
                .items
                .into_iter()
                .map(|item| {
                    json!({
                        "chrName": item.chr_name,
                        "chrOrder": item.chr_order,
                        "chrLength": item.chr_length,
                        "ctgCount": item.ctg_count,
                        "placedBp": item.placed_bp
                    })
                })
                .collect::<Vec<_>>();
            let mut result = json!({
                "projectId": chromosomes.project_id,
                "referenceGenomeId": chromosomes.reference_genome_id,
                "unplacedCtgCount": chromosomes.unplaced_ctg_count,
                "unplacedBp": chromosomes.unplaced_bp,
                "items": items
            });
            if includeMarkerSources == Some(true) {
                let db_path = project_db_path(&workspaceRoot);
                result["markerSources"] = json!(
                    gpm_next_backend::main_view::project_marker_sources(&db_path, projectId)?
                );
                result["telomereMotifs"] = json!(
                    gpm_next_backend::main_view::project_telomere_motifs(&db_path)?
                );
            }
            Ok(result)
        })()
        .map_err(format_error)
    })
    .await
}

#[tauri::command]
#[allow(non_snake_case)]
pub fn list_new_sequences(
    workspaceRoot: String,
    projectId: i64,
    limit: Option<i64>,
) -> CommandResult<Value> {
    (|| {
        let items = apply_item_limit(
            backend_list_project_new_sequences(&project_db_path(&workspaceRoot), projectId)?,
            limit,
        );
        let mapped = items
            .into_iter()
            .map(|item| {
                json!({
                    "assemblySeqId": item.assembly_seq_id,
                    "datasetName": item.dataset_name,
                    "seqName": item.seq_name,
                    "seqLength": item.seq_length,
                    "hidden": item.hidden
                })
            })
            .collect::<Vec<_>>();
        Ok(json!({ "items": mapped }))
    })()
    .map_err(format_error)
}

#[cfg(test)]
mod location_tests {
    use super::*;

    #[test]
    fn project_location_keeps_directory_as_one_literal_argument() {
        let root = std::env::temp_dir().join(format!("gpm location 中文 & {}", std::process::id()));
        fs::create_dir_all(&root).unwrap();
        let command = directory_open_command(&root).unwrap();
        assert_eq!(
            command.get_args().collect::<Vec<_>>(),
            vec![root.as_os_str()]
        );
        #[cfg(target_os = "windows")]
        assert_eq!(command.get_program(), "explorer.exe");
        #[cfg(target_os = "macos")]
        assert_eq!(command.get_program(), "open");
        #[cfg(not(any(target_os = "windows", target_os = "macos")))]
        assert_eq!(command.get_program(), "xdg-open");
        #[cfg(target_os = "windows")]
        {
            let forward_slashes = root.to_string_lossy().replace('\\', "/");
            let normalized = directory_open_command(Path::new(&forward_slashes)).unwrap();
            assert_eq!(
                normalized.get_args().collect::<Vec<_>>(),
                vec![root.as_os_str()]
            );
        }
        fs::write(root.join("project.sqlite"), b"test").unwrap();
        assert!(directory_open_command(&root.join("project.sqlite")).is_err());
        fs::remove_dir_all(&root).unwrap();
        assert!(directory_open_command(&root).is_err());
    }

    #[test]
    fn project_location_rejects_relative_and_missing_paths_without_launching() {
        assert!(reveal_project_location(String::new()).is_err());
        assert!(reveal_project_location(".".into()).is_err());
        assert!(reveal_project_location("--help".into()).is_err());
    }
}
