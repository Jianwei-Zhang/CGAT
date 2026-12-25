use std::path::Path;

use anyhow::{Context, Result};
use rusqlite::Connection;

#[path = "db_migrations.rs"]
mod migrations;

pub const CURRENT_SCHEMA_VERSION: i64 = 18;

pub fn open_workspace_db(project_db_path: &Path) -> Result<Connection> {
    let mut conn = Connection::open(project_db_path).with_context(|| {
        format!(
            "failed to open workspace db at {}",
            project_db_path.display()
        )
    })?;
    conn.execute_batch("PRAGMA foreign_keys = ON;")
        .context("failed to enable sqlite foreign keys")?;
    migrate_workspace_schema(&mut conn).with_context(|| {
        format!(
            "failed to prepare workspace db at {}",
            project_db_path.display()
        )
    })?;
    Ok(conn)
}

pub fn migrate_workspace_schema(conn: &mut Connection) -> Result<()> {
    migrations::migrate_workspace_schema(conn)
}

/// Compatibility entry point for tests and adapters that hold a shared connection.
/// Production workspace opens should use [`open_workspace_db`].
pub fn init_workspace_schema(conn: &Connection) -> Result<()> {
    migrations::migrate_workspace_schema(conn)
}

pub(super) fn create_backbone_axes(conn: &Connection) -> Result<()> {
    conn.execute_batch("CREATE TABLE IF NOT EXISTS grt_backbone_axes (package_id INTEGER PRIMARY KEY REFERENCES grt_package(id) ON DELETE CASCADE, backbone_json TEXT NOT NULL)")?;
    Ok(())
}

pub(super) fn create_current_schema(conn: &Connection) -> Result<()> {
    create_backbone_axes(conn)?;
    conn.execute_batch(
        "
        CREATE TABLE IF NOT EXISTS reference_genome (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            display_name TEXT,
            note TEXT NOT NULL DEFAULT '',
            species_name TEXT NOT NULL,
            assembly_label TEXT NOT NULL,
            fasta_path TEXT NOT NULL,
            fai_path TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS reference_chr (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reference_genome_id INTEGER NOT NULL,
            chr_name TEXT NOT NULL,
            chr_order INTEGER NOT NULL,
            length INTEGER NOT NULL,
            UNIQUE(reference_genome_id, chr_name),
            FOREIGN KEY(reference_genome_id) REFERENCES reference_genome(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS reference_chr_segment (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reference_chr_id INTEGER NOT NULL,
            segment_order INTEGER NOT NULL,
            start_bp INTEGER NOT NULL,
            end_bp INTEGER NOT NULL,
            UNIQUE(reference_chr_id, segment_order),
            FOREIGN KEY(reference_chr_id) REFERENCES reference_chr(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_reference_chr_segment_chr
            ON reference_chr_segment(reference_chr_id);

        CREATE TABLE IF NOT EXISTS dataset (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            display_name TEXT,
            note TEXT NOT NULL DEFAULT '',
            assembler TEXT NOT NULL,
            assembler_version TEXT,
            fasta_path TEXT NOT NULL,
            fai_path TEXT NOT NULL,
            self_alignment_available INTEGER NOT NULL DEFAULT 1,
            contig_count INTEGER NOT NULL DEFAULT 0,
            total_length_bp INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS workspace_package_metadata (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            package_mode TEXT NOT NULL DEFAULT 'fast',
            sequence_layout TEXT NOT NULL DEFAULT 'partitioned',
            preassigned_chr INTEGER NOT NULL DEFAULT 1,
            chr_assignment_min_coverage_percent REAL NOT NULL DEFAULT 60.0,
            self_alignment_scope TEXT NOT NULL DEFAULT 'chr_partition',
            cross_alignment_scope TEXT NOT NULL DEFAULT 'chr_partition'
        );

        CREATE TABLE IF NOT EXISTS grt_package (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            workflow TEXT NOT NULL,
            schema_version TEXT NOT NULL,
            final_path_schema_version TEXT NOT NULL,
            recipe_id TEXT NOT NULL UNIQUE,
            primary_dataset TEXT NOT NULL,
            support_datasets_json TEXT NOT NULL,
            reads_qc_enabled INTEGER NOT NULL CHECK(reads_qc_enabled IN (0, 1)),
            donor_set_id TEXT NOT NULL,
            tel_donor_set_id TEXT NOT NULL,
            q0_relpath TEXT NOT NULL,
            final_q_relpath TEXT NOT NULL,
            q0_artifact_sha256 TEXT NOT NULL,
            q4_artifact_sha256 TEXT NOT NULL,
            final_path_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS grt_refinement_inputs (
            package_id INTEGER PRIMARY KEY CHECK (package_id = 1)
                REFERENCES grt_package(id) ON DELETE CASCADE,
            reads_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS grt_contig_role (
            dataset_name TEXT NOT NULL,
            contig_name TEXT NOT NULL,
            row_json TEXT NOT NULL,
            PRIMARY KEY(dataset_name, contig_name)
        );

        CREATE TABLE IF NOT EXISTS grt_donor_set (
            donor_set_id TEXT PRIMARY KEY,
            row_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS grt_donor_member (
            donor_set_id TEXT NOT NULL,
            member_id TEXT NOT NULL,
            row_json TEXT NOT NULL,
            PRIMARY KEY(donor_set_id, member_id)
        );

        CREATE TABLE IF NOT EXISTS grt_q_segment (
            segment_id TEXT PRIMARY KEY,
            row_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS grt_evidence (
            evidence_id TEXT PRIMARY KEY,
            row_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS grt_donor_usage (
            usage_id TEXT PRIMARY KEY,
            row_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS grt_source_card (
            source_card_key TEXT PRIMARY KEY,
            row_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS grt_object_attempt (
            attempt_id TEXT PRIMARY KEY,
            chr TEXT NOT NULL,
            object_id TEXT NOT NULL,
            object_kind TEXT NOT NULL CHECK(object_kind IN ('gap', 'terminal')),
            stage TEXT NOT NULL,
            status TEXT NOT NULL,
            accepted_event_id TEXT NOT NULL,
            row_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS grt_stage_status (
            stage TEXT PRIMARY KEY,
            row_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS grt_tool_version (
            tool TEXT PRIMARY KEY,
            row_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS grt_event (
            event_id TEXT PRIMARY KEY,
            stage TEXT NOT NULL,
            chr TEXT NOT NULL,
            object_id TEXT NOT NULL,
            action TEXT NOT NULL,
            status TEXT NOT NULL,
            source_card_key TEXT NOT NULL,
            final_path_segment_id TEXT NOT NULL,
            event_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS grt_final_path_chr (
            chr TEXT PRIMARY KEY,
            q4_length INTEGER NOT NULL CHECK(q4_length >= 1),
            q4_sha256 TEXT NOT NULL,
            chromosome_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS grt_final_path_segment (
            segment_id TEXT PRIMARY KEY,
            chr TEXT NOT NULL,
            segment_order INTEGER NOT NULL CHECK(segment_order >= 1),
            kind TEXT NOT NULL,
            event_id TEXT,
            segment_json TEXT NOT NULL,
            UNIQUE(chr, segment_order),
            FOREIGN KEY(chr) REFERENCES grt_final_path_chr(chr) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS source_seq (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dataset_id INTEGER NOT NULL,
            seq_name TEXT NOT NULL,
            seq_order INTEGER NOT NULL,
            length INTEGER NOT NULL,
            UNIQUE(dataset_id, seq_name),
            FOREIGN KEY(dataset_id) REFERENCES dataset(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS project (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            version INTEGER NOT NULL,
            reference_genome_id INTEGER NOT NULL,
            primary_dataset_id INTEGER NOT NULL,
            auto_pipeline_done INTEGER NOT NULL DEFAULT 0,
            auto_check_new_seq INTEGER NOT NULL DEFAULT 0,
            phased_assembly_enabled INTEGER NOT NULL DEFAULT 0,
            chr_assignment_min_coverage_percent REAL NOT NULL DEFAULT 60.0,
            description TEXT,
            created_at TEXT NOT NULL,
            note TEXT,
            FOREIGN KEY(reference_genome_id) REFERENCES reference_genome(id),
            FOREIGN KEY(primary_dataset_id) REFERENCES dataset(id)
        );

        CREATE INDEX IF NOT EXISTS idx_project_primary_dataset_id
            ON project(primary_dataset_id);

        CREATE TABLE IF NOT EXISTS assembly_seq (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            source_seq_id INTEGER NOT NULL,
            instance_key TEXT NOT NULL DEFAULT '',
            orient TEXT NOT NULL DEFAULT '+',
            source_start INTEGER NOT NULL DEFAULT 1,
            source_end INTEGER NOT NULL,
            left_end_type TEXT NOT NULL DEFAULT 'normal',
            right_end_type TEXT NOT NULL DEFAULT 'normal',
            hidden INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            note TEXT,
            UNIQUE(project_id, source_seq_id, instance_key),
            FOREIGN KEY(project_id) REFERENCES project(id) ON DELETE CASCADE,
            FOREIGN KEY(source_seq_id) REFERENCES source_seq(id)
        );

        CREATE TABLE IF NOT EXISTS assembly_ctg (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            assembly_seq_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            assigned_chr_name TEXT,
            chr_order INTEGER,
            anchor_start INTEGER,
            ref_orient TEXT,
            placement_mode TEXT NOT NULL DEFAULT 'none',
            created_at TEXT NOT NULL,
            note TEXT,
            UNIQUE(project_id, name),
            UNIQUE(project_id, assembly_seq_id),
            FOREIGN KEY(project_id) REFERENCES project(id) ON DELETE CASCADE,
            FOREIGN KEY(assembly_seq_id) REFERENCES assembly_seq(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS deleted_assembly_ctg (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            assembly_ctg_id INTEGER NOT NULL,
            assembly_seq_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            assigned_chr_name TEXT,
            chr_order INTEGER,
            anchor_start INTEGER,
            ref_orient TEXT,
            placement_mode TEXT NOT NULL DEFAULT 'none',
            created_at TEXT NOT NULL,
            note TEXT,
            deleted_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS project_dataset (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            dataset_id INTEGER NOT NULL,
            dataset_role TEXT NOT NULL CHECK(dataset_role IN ('primary', 'support')),
            display_order INTEGER NOT NULL,
            FOREIGN KEY(project_id) REFERENCES project(id) ON DELETE CASCADE,
            FOREIGN KEY(dataset_id) REFERENCES dataset(id),
            UNIQUE(project_id, dataset_id)
        );

        CREATE TABLE IF NOT EXISTS ref_alignment_hit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dataset_id INTEGER NOT NULL,
            source_seq_id INTEGER NOT NULL,
            reference_chr_id INTEGER NOT NULL,
            strand TEXT NOT NULL CHECK(strand IN ('+', '-')),
            query_start INTEGER NOT NULL,
            query_end INTEGER NOT NULL,
            ref_start INTEGER NOT NULL,
            ref_end INTEGER NOT NULL,
            match_length INTEGER NOT NULL,
            block_length INTEGER NOT NULL,
            mapq INTEGER NOT NULL,
            cg_tag TEXT,
            run_name TEXT NOT NULL,
            note TEXT,
            FOREIGN KEY(dataset_id) REFERENCES dataset(id) ON DELETE CASCADE,
            FOREIGN KEY(source_seq_id) REFERENCES source_seq(id) ON DELETE CASCADE,
            FOREIGN KEY(reference_chr_id) REFERENCES reference_chr(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS imported_chr_assignment (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_seq_id INTEGER NOT NULL,
            reference_chr_id INTEGER NOT NULL,
            source_orientation TEXT NOT NULL DEFAULT '+' CHECK(source_orientation IN ('+', '-')),
            orientation_source TEXT NOT NULL DEFAULT 'ref_alignment' CHECK(orientation_source = 'ref_alignment'),
            support_bp INTEGER NOT NULL,
            support_percent REAL NOT NULL,
            anchor_start INTEGER NOT NULL,
            UNIQUE(source_seq_id, reference_chr_id),
            FOREIGN KEY(source_seq_id) REFERENCES source_seq(id) ON DELETE CASCADE,
            FOREIGN KEY(reference_chr_id) REFERENCES reference_chr(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS imported_track_member_order (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_dataset_id INTEGER NOT NULL,
            reference_chr_id INTEGER NOT NULL,
            source_seq_id INTEGER NOT NULL,
            member_order INTEGER NOT NULL CHECK(member_order >= 1),
            UNIQUE(target_dataset_id, reference_chr_id, source_seq_id),
            UNIQUE(target_dataset_id, reference_chr_id, member_order),
            FOREIGN KEY(target_dataset_id) REFERENCES dataset(id) ON DELETE CASCADE,
            FOREIGN KEY(reference_chr_id) REFERENCES reference_chr(id) ON DELETE CASCADE,
            FOREIGN KEY(source_seq_id) REFERENCES source_seq(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS reference_chr_locator (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reference_chr_id INTEGER NOT NULL UNIQUE,
            fasta_path TEXT NOT NULL,
            FOREIGN KEY(reference_chr_id) REFERENCES reference_chr(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS source_seq_locator (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_seq_id INTEGER NOT NULL UNIQUE,
            fasta_path TEXT NOT NULL,
            FOREIGN KEY(source_seq_id) REFERENCES source_seq(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS derived_ctg (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_seq_id INTEGER NOT NULL UNIQUE,
            source TEXT,
            source_fasta_name TEXT,
            source_fasta_sha256 TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(source_seq_id) REFERENCES source_seq(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS derived_ctg_track_member (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            source_seq_id INTEGER NOT NULL,
            target_dataset_id INTEGER NOT NULL,
            target_chr_name TEXT NOT NULL,
            member_role TEXT NOT NULL DEFAULT 'derived',
            created_at TEXT NOT NULL,
            UNIQUE(project_id, source_seq_id),
            FOREIGN KEY(project_id) REFERENCES project(id) ON DELETE CASCADE,
            FOREIGN KEY(source_seq_id) REFERENCES source_seq(id) ON DELETE CASCADE,
            FOREIGN KEY(target_dataset_id) REFERENCES dataset(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS telomere_rule (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_id TEXT NOT NULL UNIQUE,
            motif TEXT NOT NULL,
            min_repeat INTEGER NOT NULL,
            reverse_complement INTEGER NOT NULL DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS source_seq_telomere_mark (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_seq_id INTEGER NOT NULL,
            rule_id TEXT NOT NULL,
            assigned_chr_name TEXT NOT NULL,
            motif TEXT NOT NULL,
            min_repeat INTEGER NOT NULL,
            repeat_count INTEGER NOT NULL,
            start_bp INTEGER NOT NULL,
            end_bp INTEGER NOT NULL,
            strand TEXT NOT NULL CHECK(strand IN ('+', '-')),
            provenance_json TEXT NOT NULL DEFAULT '[]',
            FOREIGN KEY(source_seq_id) REFERENCES source_seq(id) ON DELETE CASCADE,
            FOREIGN KEY(rule_id) REFERENCES telomere_rule(rule_id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS source_seq_centromere_mark (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_seq_id INTEGER NOT NULL,
            cen_id TEXT NOT NULL,
            assigned_chr_name TEXT NOT NULL,
            query_name TEXT NOT NULL,
            start_bp INTEGER NOT NULL,
            end_bp INTEGER NOT NULL,
            strand TEXT NOT NULL CHECK(strand IN ('+', '-')),
            align_length INTEGER NOT NULL,
            identity REAL NOT NULL,
            mapq INTEGER NOT NULL,
            provenance_json TEXT NOT NULL DEFAULT '[]',
            FOREIGN KEY(source_seq_id) REFERENCES source_seq(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS source_seq_n_region (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_seq_id INTEGER NOT NULL,
            start_bp INTEGER NOT NULL,
            end_bp INTEGER NOT NULL,
            length_bp INTEGER NOT NULL,
            FOREIGN KEY(source_seq_id) REFERENCES source_seq(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS export_record (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            export_type TEXT NOT NULL CHECK(export_type IN ('chr_fasta', 'ctg_fasta', 'chr_agp', 'ctg_agp')),
            reference_chr_id INTEGER,
            assembly_ctg_id INTEGER,
            output_path TEXT NOT NULL,
            created_at TEXT NOT NULL,
            note TEXT,
            FOREIGN KEY(project_id) REFERENCES project(id) ON DELETE CASCADE,
            FOREIGN KEY(reference_chr_id) REFERENCES reference_chr(id) ON DELETE SET NULL,
            FOREIGN KEY(assembly_ctg_id) REFERENCES assembly_ctg(id) ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS pairwise_alignment_run (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_name TEXT NOT NULL,
            paf_path TEXT NOT NULL UNIQUE,
            query_dataset_id INTEGER NOT NULL,
            target_dataset_id INTEGER NOT NULL,
            paf_mtime_ms INTEGER NOT NULL,
            paf_size_bytes INTEGER NOT NULL,
            indexed_at TEXT NOT NULL,
            FOREIGN KEY(query_dataset_id) REFERENCES dataset(id) ON DELETE CASCADE,
            FOREIGN KEY(target_dataset_id) REFERENCES dataset(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS pairwise_alignment_hit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            query_source_seq_id INTEGER NOT NULL,
            target_source_seq_id INTEGER NOT NULL,
            strand TEXT NOT NULL CHECK(strand IN ('+', '-')),
            query_start INTEGER NOT NULL,
            query_end INTEGER NOT NULL,
            target_start INTEGER NOT NULL,
            target_end INTEGER NOT NULL,
            match_length INTEGER NOT NULL,
            align_length INTEGER NOT NULL,
            mapq INTEGER NOT NULL,
            identity_pct REAL NOT NULL,
            cg_tag TEXT,
            FOREIGN KEY(run_id) REFERENCES pairwise_alignment_run(id) ON DELETE CASCADE,
            FOREIGN KEY(query_source_seq_id) REFERENCES source_seq(id) ON DELETE CASCADE,
            FOREIGN KEY(target_source_seq_id) REFERENCES source_seq(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS pairwise_alignment_scope (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            assigned_chr_name TEXT NOT NULL,
            run_id INTEGER NOT NULL,
            query_dataset_id INTEGER NOT NULL,
            target_dataset_id INTEGER NOT NULL,
            scope_kind TEXT NOT NULL,
            source_set_hash TEXT NOT NULL,
            paf_mtime_ms INTEGER NOT NULL,
            paf_size_bytes INTEGER NOT NULL,
            built_at TEXT NOT NULL,
            UNIQUE(project_id, assigned_chr_name, run_id, source_set_hash),
            FOREIGN KEY(project_id) REFERENCES project(id) ON DELETE CASCADE,
            FOREIGN KEY(run_id) REFERENCES pairwise_alignment_run(id) ON DELETE CASCADE,
            FOREIGN KEY(query_dataset_id) REFERENCES dataset(id) ON DELETE CASCADE,
            FOREIGN KEY(target_dataset_id) REFERENCES dataset(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS pairwise_alignment_scoped_hit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scope_id INTEGER NOT NULL,
            query_source_seq_id INTEGER NOT NULL,
            target_source_seq_id INTEGER NOT NULL,
            strand TEXT NOT NULL CHECK(strand IN ('+', '-')),
            query_start INTEGER NOT NULL,
            query_end INTEGER NOT NULL,
            target_start INTEGER NOT NULL,
            target_end INTEGER NOT NULL,
            match_length INTEGER NOT NULL,
            align_length INTEGER NOT NULL,
            mapq INTEGER NOT NULL,
            identity_pct REAL NOT NULL,
            FOREIGN KEY(scope_id) REFERENCES pairwise_alignment_scope(id) ON DELETE CASCADE,
            FOREIGN KEY(query_source_seq_id) REFERENCES source_seq(id) ON DELETE CASCADE,
            FOREIGN KEY(target_source_seq_id) REFERENCES source_seq(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS runtime_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            degap_workspace_settings_json TEXT NOT NULL DEFAULT '{}',
            updated_at TEXT NOT NULL,
            note TEXT
        );

        CREATE TABLE IF NOT EXISTS project_refinement_inputs (
            project_id INTEGER PRIMARY KEY REFERENCES project(id) ON DELETE CASCADE,
            reads_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS project_assembly_view_state (
            project_id INTEGER PRIMARY KEY,
            support_dataset_id INTEGER,
            track_view_json TEXT NOT NULL DEFAULT '{}',
            support_ds_ctg_len_rules_by_chr_json TEXT NOT NULL DEFAULT '{}',
            track_scroll_state_json TEXT NOT NULL DEFAULT '{}',
            subview_track_scroll_state_json TEXT NOT NULL DEFAULT '{}',
            support_mirrored_ctgs_json TEXT NOT NULL DEFAULT '[]',
            hidden_primary_ctg_ids_json TEXT NOT NULL DEFAULT '[]',
            hidden_primary_ctg_ids_by_chr_json TEXT NOT NULL DEFAULT '{}',
            track_drag_offsets_json TEXT NOT NULL DEFAULT '[]',
            subview_track_drag_offsets_json TEXT NOT NULL DEFAULT '[]',
            subview_anchor_state_by_key_json TEXT NOT NULL DEFAULT '{}',
            final_path_view_mode TEXT NOT NULL DEFAULT 'graph',
            final_path_by_chr_json TEXT NOT NULL DEFAULT '{}',
            degap_project_state_json TEXT NOT NULL DEFAULT '{}',
            updated_at TEXT NOT NULL,
            note TEXT,
            FOREIGN KEY(project_id) REFERENCES project(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS project_local_view_tasks (
            project_id INTEGER PRIMARY KEY REFERENCES project(id) ON DELETE CASCADE,
            state_json TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS project_subview_history (
            project_id INTEGER NOT NULL,
            pair_key TEXT NOT NULL,
            state_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(project_id, pair_key),
            FOREIGN KEY(project_id) REFERENCES project(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_project_subview_history_updated
            ON project_subview_history(project_id, updated_at);

        CREATE TABLE IF NOT EXISTS project_main_view_history (
            project_id INTEGER NOT NULL,
            reference_chr_id INTEGER NOT NULL,
            state_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(project_id, reference_chr_id),
            FOREIGN KEY(project_id) REFERENCES project(id) ON DELETE CASCADE,
            FOREIGN KEY(reference_chr_id) REFERENCES reference_chr(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_project_main_view_history_updated
            ON project_main_view_history(project_id, updated_at);

        CREATE TABLE IF NOT EXISTS phased_chr_track (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            parent_chr_name TEXT NOT NULL,
            haplotype_key TEXT NOT NULL,
            label TEXT NOT NULL,
            display_order INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            note TEXT,
            UNIQUE(project_id, parent_chr_name, haplotype_key),
            FOREIGN KEY(project_id) REFERENCES project(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS phased_chr_track_item (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phased_track_id INTEGER NOT NULL,
            assembly_ctg_id INTEGER NOT NULL,
            display_order INTEGER NOT NULL,
            gap_before_px INTEGER NOT NULL DEFAULT 20,
            orient TEXT NOT NULL DEFAULT '+' CHECK(orient IN ('+', '-')),
            created_at TEXT NOT NULL,
            note TEXT,
            FOREIGN KEY(phased_track_id) REFERENCES phased_chr_track(id) ON DELETE CASCADE,
            FOREIGN KEY(assembly_ctg_id) REFERENCES assembly_ctg(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS edit_audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            category TEXT NOT NULL CHECK(category IN ('editor', 'junction', 'settings', 'session')),
            action TEXT NOT NULL,
            detail TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(project_id) REFERENCES project(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_reference_chr_ref
            ON reference_chr(reference_genome_id, chr_order);
        CREATE INDEX IF NOT EXISTS idx_source_seq_dataset
            ON source_seq(dataset_id, seq_order);
        CREATE INDEX IF NOT EXISTS idx_assembly_seq_project
            ON assembly_seq(project_id);
        CREATE INDEX IF NOT EXISTS idx_assembly_ctg_project_chr
            ON assembly_ctg(project_id, assigned_chr_name, chr_order);
        CREATE INDEX IF NOT EXISTS idx_phased_chr_track_project_chr
            ON phased_chr_track(project_id, parent_chr_name, display_order);
        CREATE INDEX IF NOT EXISTS idx_phased_chr_track_item_track
            ON phased_chr_track_item(phased_track_id, display_order);
        CREATE INDEX IF NOT EXISTS idx_phased_chr_track_item_ctg
            ON phased_chr_track_item(assembly_ctg_id);
        CREATE INDEX IF NOT EXISTS idx_deleted_assembly_ctg_project_deleted
            ON deleted_assembly_ctg(project_id, deleted_at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS idx_ref_alignment_hit_source_seq
            ON ref_alignment_hit(source_seq_id);
        CREATE INDEX IF NOT EXISTS idx_ref_alignment_hit_dataset
            ON ref_alignment_hit(dataset_id);
        CREATE INDEX IF NOT EXISTS idx_ref_alignment_hit_chr
            ON ref_alignment_hit(reference_chr_id);
        CREATE INDEX IF NOT EXISTS idx_imported_chr_assignment_source_seq
            ON imported_chr_assignment(source_seq_id);
        CREATE INDEX IF NOT EXISTS idx_imported_chr_assignment_chr
            ON imported_chr_assignment(reference_chr_id);
        CREATE INDEX IF NOT EXISTS idx_imported_track_member_order_member
            ON imported_track_member_order(source_seq_id);
        CREATE INDEX IF NOT EXISTS idx_imported_track_member_order_group
            ON imported_track_member_order(target_dataset_id, reference_chr_id, member_order);
        CREATE INDEX IF NOT EXISTS idx_reference_chr_locator_chr
            ON reference_chr_locator(reference_chr_id);
        CREATE INDEX IF NOT EXISTS idx_source_seq_locator_source_seq
            ON source_seq_locator(source_seq_id);
        CREATE INDEX IF NOT EXISTS idx_telomere_rule_rule_id
            ON telomere_rule(rule_id);
        CREATE INDEX IF NOT EXISTS idx_source_seq_telomere_mark_source_seq
            ON source_seq_telomere_mark(source_seq_id);
        CREATE INDEX IF NOT EXISTS idx_source_seq_telomere_mark_rule
            ON source_seq_telomere_mark(rule_id);
        CREATE INDEX IF NOT EXISTS idx_source_seq_centromere_mark_source_seq
            ON source_seq_centromere_mark(source_seq_id);
        CREATE INDEX IF NOT EXISTS idx_source_seq_centromere_mark_chr
            ON source_seq_centromere_mark(assigned_chr_name);
        CREATE INDEX IF NOT EXISTS idx_source_seq_n_region_source_seq
            ON source_seq_n_region(source_seq_id);
        CREATE INDEX IF NOT EXISTS idx_export_record_project_created
            ON export_record(project_id, created_at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS idx_edit_audit_log_project_created
            ON edit_audit_log(project_id, created_at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS idx_pairwise_hit_query_target
            ON pairwise_alignment_hit(run_id, query_source_seq_id, target_source_seq_id, align_length);
        CREATE INDEX IF NOT EXISTS idx_pairwise_scope_project_chr_pair
            ON pairwise_alignment_scope(project_id, assigned_chr_name, query_dataset_id, target_dataset_id);
        CREATE INDEX IF NOT EXISTS idx_pairwise_scoped_hit_query_target
            ON pairwise_alignment_scoped_hit(scope_id, query_source_seq_id, target_source_seq_id, align_length, mapq);
        CREATE INDEX IF NOT EXISTS idx_pairwise_scoped_hit_target_query
            ON pairwise_alignment_scoped_hit(scope_id, target_source_seq_id, query_source_seq_id, align_length, mapq);
        ",
    )
    .context("failed to create current workspace sqlite schema")?;
    create_refinement_result_tables(conn)?;
    create_auto_refinement_effects(conn)?;
    create_project_auto_versions(conn)?;
    create_package_auto_versions(conn)?;
    create_project_delivery_identity(conn)?;
    create_auto_adoptions(conn)?;
    create_unified_refinement_tables(conn)?;
    create_reference_mark_tables(conn)
}

pub(super) fn create_reference_mark_tables(conn: &Connection) -> Result<()> {
    conn.execute_batch(
        "
        CREATE TABLE IF NOT EXISTS reference_chr_telomere_mark (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reference_chr_id INTEGER NOT NULL,
            rule_id TEXT NOT NULL,
            motif TEXT NOT NULL,
            min_repeat INTEGER NOT NULL,
            repeat_count INTEGER NOT NULL,
            start_bp INTEGER NOT NULL,
            end_bp INTEGER NOT NULL,
            strand TEXT NOT NULL CHECK(strand IN ('+', '-')),
            provenance_json TEXT NOT NULL DEFAULT '[]',
            FOREIGN KEY(reference_chr_id) REFERENCES reference_chr(id) ON DELETE CASCADE,
            FOREIGN KEY(rule_id) REFERENCES telomere_rule(rule_id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS reference_chr_centromere_mark (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reference_chr_id INTEGER NOT NULL,
            cen_id TEXT NOT NULL,
            query_name TEXT NOT NULL,
            start_bp INTEGER NOT NULL,
            end_bp INTEGER NOT NULL,
            strand TEXT NOT NULL CHECK(strand IN ('+', '-')),
            align_length INTEGER NOT NULL,
            identity REAL NOT NULL,
            mapq INTEGER NOT NULL,
            provenance_json TEXT NOT NULL DEFAULT '[]',
            FOREIGN KEY(reference_chr_id) REFERENCES reference_chr(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_reference_chr_telomere_mark_chr
            ON reference_chr_telomere_mark(reference_chr_id);
        CREATE INDEX IF NOT EXISTS idx_reference_chr_centromere_mark_chr
            ON reference_chr_centromere_mark(reference_chr_id);
        ",
    )
    .context("failed to create reference chromosome annotation storage")
}

pub(super) fn create_unified_refinement_tables(conn: &Connection) -> Result<()> {
    conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS ref_generation (
            generation TEXT PRIMARY KEY CHECK(length(generation) = 64),
            kind TEXT NOT NULL CHECK(kind IN ('auto', 'manual')),
            policy TEXT NOT NULL,
            descriptor_json TEXT NOT NULL,
            origin_json TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS package_ref_generation (
            package_id INTEGER PRIMARY KEY REFERENCES grt_package(id) ON DELETE CASCADE,
            generation TEXT NOT NULL REFERENCES ref_generation(generation)
        );
        CREATE TABLE IF NOT EXISTS project_ref_scope (
            project_id INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
            scope_id TEXT NOT NULL,
            generation TEXT NOT NULL REFERENCES ref_generation(generation),
            active INTEGER NOT NULL CHECK(active IN (0, 1)),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(project_id, scope_id, generation)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_project_ref_scope_active
            ON project_ref_scope(project_id, scope_id) WHERE active = 1;
        CREATE TABLE IF NOT EXISTS ref_candidate (
            generation TEXT NOT NULL REFERENCES ref_generation(generation) ON DELETE CASCADE,
            candidate_id TEXT NOT NULL,
            family TEXT NOT NULL CHECK(family IN ('gap', 'tel')),
            tool TEXT NOT NULL,
            version_sha TEXT NOT NULL,
            locus_key TEXT NOT NULL,
            chr TEXT NOT NULL,
            op TEXT NOT NULL,
            status TEXT NOT NULL,
            proof_json TEXT NOT NULL,
            source_sha TEXT,
            PRIMARY KEY(generation, candidate_id),
            UNIQUE(generation, version_sha, locus_key)
        );
        CREATE INDEX IF NOT EXISTS idx_ref_candidate_lookup
            ON ref_candidate(generation, locus_key, family, tool);
        CREATE TABLE IF NOT EXISTS project_ref_mask (
            project_id INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
            scope_id TEXT NOT NULL,
            family TEXT NOT NULL CHECK(family IN ('gap', 'tel')),
            tool TEXT NOT NULL,
            enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),
            PRIMARY KEY(project_id, scope_id, family, tool)
        );
        CREATE TABLE IF NOT EXISTS project_ref_slot (
            project_id INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
            physical_slot TEXT NOT NULL,
            owner_scope TEXT NOT NULL,
            generation TEXT REFERENCES ref_generation(generation),
            candidate_id TEXT,
            mode TEXT NOT NULL CHECK(mode IN ('priority', 'pin', 'none', 'legacy_locked')),
            preimage_json TEXT NOT NULL,
            postimage_json TEXT NOT NULL,
            dependencies_json TEXT NOT NULL DEFAULT '[]',
            revision INTEGER NOT NULL CHECK(revision >= 0),
            PRIMARY KEY(project_id, physical_slot),
            FOREIGN KEY(generation, candidate_id) REFERENCES ref_candidate(generation, candidate_id)
        );
        CREATE TABLE IF NOT EXISTS project_ref_revision (
            project_id INTEGER PRIMARY KEY REFERENCES project(id) ON DELETE CASCADE,
            revision INTEGER NOT NULL DEFAULT 0 CHECK(revision >= 0)
        );
        CREATE TABLE IF NOT EXISTS project_ref_event (
            project_id INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
            revision INTEGER NOT NULL CHECK(revision >= 0),
            physical_slot TEXT NOT NULL,
            action TEXT NOT NULL,
            scope_id TEXT NOT NULL,
            prior_json TEXT NOT NULL,
            next_json TEXT NOT NULL,
            reason TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(project_id, revision, physical_slot)
        );
        CREATE TABLE IF NOT EXISTS project_ref_hydrated (
            project_id INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
            object_sha TEXT NOT NULL CHECK(length(object_sha) = 64)
                REFERENCES project_auto_version_object(sha256),
            PRIMARY KEY(project_id, object_sha)
        );
        INSERT OR IGNORE INTO project_ref_revision(project_id, revision)
            SELECT id, 0 FROM project;",
    )
    .context("failed to create unified refinement tables (schema 17)")
}

fn create_auto_adoptions(conn: &Connection) -> Result<()> {
    conn.execute_batch("CREATE TABLE IF NOT EXISTS project_auto_gap_adoption (
        project_id INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
        gap_id TEXT NOT NULL, tool TEXT NOT NULL, light_manifest TEXT NOT NULL, edit_id TEXT NOT NULL,
        evidence_json TEXT NOT NULL, PRIMARY KEY(project_id,gap_id),
        FOREIGN KEY(project_id,tool,light_manifest) REFERENCES project_auto_version(project_id,tool,light_manifest)
    ); CREATE TABLE IF NOT EXISTS project_auto_gap_review (
        project_id INTEGER NOT NULL,tool TEXT NOT NULL,light_manifest TEXT NOT NULL,gap_id TEXT NOT NULL,chr TEXT NOT NULL,
        disposition TEXT NOT NULL,PRIMARY KEY(project_id,tool,light_manifest,gap_id),
        FOREIGN KEY(project_id,tool,light_manifest) REFERENCES project_auto_version(project_id,tool,light_manifest) ON DELETE CASCADE
    ); CREATE TABLE IF NOT EXISTS project_auto_gap_plan (
        project_id INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE, plan_sha256 TEXT NOT NULL,
        PRIMARY KEY(project_id,plan_sha256)
    ); CREATE TABLE IF NOT EXISTS project_auto_source (
        project_id INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
        alias TEXT NOT NULL, contig TEXT NOT NULL, dataset TEXT NOT NULL, length INTEGER NOT NULL CHECK(length>0),
        fasta_sha256 TEXT NOT NULL, PRIMARY KEY(project_id,alias,contig)
    );")?;
    Ok(())
}

fn create_project_delivery_identity(conn: &Connection) -> Result<()> {
    conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS package_delivery_identity (
        package_id INTEGER PRIMARY KEY REFERENCES grt_package(id) ON DELETE CASCADE,
        generation TEXT NOT NULL, reference_sources_json TEXT NOT NULL
    );",
    )?;
    Ok(())
}

fn create_package_auto_versions(conn: &Connection) -> Result<()> {
    conn.execute_batch("CREATE TABLE IF NOT EXISTS package_auto_version (
        package_id INTEGER NOT NULL REFERENCES grt_package(id) ON DELETE CASCADE,
        tool TEXT NOT NULL, light_manifest TEXT NOT NULL REFERENCES project_auto_version_object(sha256),
        descriptor_json TEXT NOT NULL, baseline_json TEXT NOT NULL, effect_json TEXT NOT NULL,
        PRIMARY KEY(package_id,tool)
    );")?;
    Ok(())
}

fn create_project_auto_versions(conn: &Connection) -> Result<()> {
    conn.execute_batch("CREATE TABLE IF NOT EXISTS project_auto_version_object (
        sha256 TEXT PRIMARY KEY CHECK(length(sha256)=64), content BLOB NOT NULL
    ); CREATE TABLE IF NOT EXISTS project_auto_version (
        project_id INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
        tool TEXT NOT NULL, light_manifest TEXT NOT NULL REFERENCES project_auto_version_object(sha256),
        descriptor_json TEXT NOT NULL, baseline_json TEXT NOT NULL, effect_json TEXT NOT NULL,
        PRIMARY KEY(project_id,tool,light_manifest)
    );")?;
    Ok(())
}

fn create_auto_refinement_effects(conn: &Connection) -> Result<()> {
    conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS grt_auto_refinement_effect (
        package_id INTEGER NOT NULL REFERENCES grt_package(id) ON DELETE CASCADE,
        tool TEXT NOT NULL, effect_json TEXT NOT NULL, PRIMARY KEY(package_id, tool)
    );",
    )?;
    Ok(())
}

fn create_refinement_result_tables(conn: &Connection) -> Result<()> {
    conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS project_refinement_patch (
             project_id INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
             sha256 TEXT NOT NULL CHECK(length(sha256) = 64),
             sequence BLOB NOT NULL CHECK(length(sequence) > 0),
             PRIMARY KEY(project_id, sha256)
         );
         CREATE TABLE IF NOT EXISTS project_refinement_import (
             project_id INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
             result_sha256 TEXT NOT NULL,
             batch_sha256 TEXT NOT NULL,
             report_json TEXT NOT NULL,
             created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
             PRIMARY KEY(project_id, result_sha256)
         );
         CREATE TABLE IF NOT EXISTS project_refinement_adoption (
             project_id INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
             locus_id TEXT NOT NULL,
             state_json TEXT NOT NULL,
             PRIMARY KEY(project_id, locus_id)
         );
         CREATE TABLE IF NOT EXISTS project_refinement_action (
             project_id INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
             locus_id TEXT NOT NULL,
             revision INTEGER NOT NULL,
             action TEXT NOT NULL CHECK(action IN ('undo', 'switch')),
             previous_json TEXT NOT NULL,
             current_json TEXT NOT NULL,
             created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
             PRIMARY KEY(project_id, locus_id, revision)
         );",
    )
    .context("failed to create project refinement result storage")
}
