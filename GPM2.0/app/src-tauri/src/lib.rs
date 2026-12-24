#[cfg(any(target_os = "macos", test))]
mod app_menu;
mod app_update;
mod auto_pipeline_cancel;
mod commands;
mod import_cancel;
mod local_view_pin;
mod local_view_windows;
mod project_copy_cancel;

fn main_window_title(version: &semver::Version) -> String {
    format!("Genome Puzzle Master ({version})")
}

pub fn run() {
    let builder = tauri::Builder::default()
        .plugin(tauri_plugin_updater::Builder::new().build())
        .setup(|app| {
            #[cfg(target_os = "macos")]
            app_menu::install(app)?;
            local_view_windows::create_main_window(app)?;
            Ok(())
        })
        .on_window_event(local_view_windows::on_window_event);
    #[cfg(target_os = "macos")]
    let builder = builder.on_menu_event(|app, event| {
        if event.id().as_ref() == app_menu::OPEN_SETTINGS_MENU_ID {
            use tauri::Emitter;
            let _ = app.emit_to("main", app_menu::OPEN_SETTINGS_EVENT, ());
        }
    });
    builder
        .manage(app_update::UpdateState::default())
        .invoke_handler(tauri::generate_handler![
            local_view_windows::probe_local_view_drag,
            local_view_pin::set_local_view_pinned,
            app_update::app_update_status,
            app_update::app_update_check,
            app_update::app_update_notes,
            app_update::app_update_download,
            app_update::app_update_install,
            commands::import_zip,
            commands::import_extracted,
            commands::import_add_dataset_package,
            commands::import_add_ctg_package,
            commands::request_import_cancel,
            commands::open_workspace,
            commands::inspect_project_entry,
            commands::validate_workspace_integrity,
            commands::delete_workspace_directory,
            commands::copy_project_workspace,
            commands::get_project_copy_defaults,
            commands::request_project_copy_cancel,
            commands::list_project_initializer_options,
            commands::list_project_catalog,
            commands::update_project_catalog,
            commands::reveal_catalog_location,
            commands::reveal_project_location,
            commands::initialize_project,
            commands::get_grt_project_view,
            commands::preview_project_refinement_version,
            commands::list_project_refinement_scopes,
            commands::preview_refinement_selection,
            commands::commit_refinement_selection,
            commands::update_project,
            commands::delete_project,
            commands::bootstrap_project_assembly,
            commands::auto_assign_chr,
            commands::auto_orient_contigs,
            commands::auto_orient_contigs_for_dataset,
            commands::request_auto_pipeline_cancel,
            commands::set_project_auto_pipeline_done,
            commands::list_project_chromosomes,
            commands::list_new_sequences,
            commands::list_chr_view_ctgs,
            commands::get_project_overview_sources,
            commands::list_final_path_reference_hits,
            commands::list_reference_track_members,
            commands::list_phased_chr_tracks,
            commands::create_phased_chr_track,
            commands::delete_phased_chr_track,
            commands::add_ctg_to_phased_chr_track,
            commands::remove_phased_chr_track_item,
            commands::reorder_phased_chr_track_items,
            commands::list_deleted_ctgs,
            commands::get_ctg_detail,
            commands::list_ctg_edit_candidates,
            commands::restore_deleted_ctg,
            commands::run_ctg_editor_action,
            commands::get_main_view_history_status,
            commands::inspect_main_view_delete,
            commands::preview_contig_split,
            commands::get_contig_chr_alignments,
            commands::run_main_view_editor_action,
            commands::run_main_view_layout_action,
            commands::run_main_view_batch_delete,
            commands::undo_main_view_history,
            commands::redo_main_view_history,
            commands::reset_main_view_history,
            commands::get_junction_inspection,
            commands::get_track_pairwise_evidence,
            commands::list_export_records,
            commands::get_runtime_settings,
            commands::update_runtime_settings,
            commands::get_project_preview_cache,
            commands::put_project_preview_cache,
            commands::get_project_assembly_view_state,
            commands::get_project_local_view_tasks,
            commands::set_project_local_view_tasks,
            commands::update_project_assembly_view_state,
            commands::append_edit_audit_log,
            commands::list_edit_audit_logs,
            commands::clear_edit_audit_logs,
            commands::pick_zip_file_path,
            commands::pick_directory_path,
            commands::pick_save_file_path,
            commands::write_final_path_export_text_file,
            commands::write_final_path_export_binary_file,
            commands::export_final_path_fasta,
            commands::export_final_path_agp,
            commands::export_project_final_path_agp,
            commands::export_project_final_path_fasta,
            commands::export_degap_jobs,
            commands::export_manual_refinement,
            commands::import_manual_refinement_results,
            commands::list_manual_refinement_exports,
            commands::list_manual_refinement_results,
            commands::switch_manual_refinement_locus,
            commands::undo_manual_refinement_locus
        ])
        .run(tauri::generate_context!())
        .expect("failed to run tauri application");
}

#[cfg(test)]
mod window_title_tests {
    use super::main_window_title;

    #[test]
    fn title_uses_the_running_package_version() {
        assert_eq!(
            main_window_title(&semver::Version::new(2, 0, 17)),
            "Genome Puzzle Master (2.0.17)"
        );
        let next = semver::Version::parse("2.1.0-beta.1").unwrap();
        assert_eq!(
            main_window_title(&next),
            "Genome Puzzle Master (2.1.0-beta.1)"
        );
    }

    #[test]
    fn versioned_window_title_keeps_the_installed_app_name_clean() {
        let config: serde_json::Value =
            serde_json::from_str(include_str!("../tauri.conf.json")).unwrap();
        assert_eq!(config["productName"], "GPM");
        assert_eq!(config["identifier"], "com.gpm.next");
        assert_eq!(config["app"]["windows"][0]["label"], "main");
        assert_eq!(config["app"]["windows"][0]["title"], "GPM");
    }
}
