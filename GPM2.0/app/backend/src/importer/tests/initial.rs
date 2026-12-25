use super::test_support::*;

#[test]
fn imports_extracted_bundle_and_prepares_workspace_in_bundle_root() {
    let temp = tempdir().unwrap();
    let bundle_root = temp.path().join("gpm_server");
    create_bundle_root(&bundle_root);

    let (outcome, progress) = import_from_extracted_bundle(&bundle_root).unwrap();

    assert_eq!(outcome.mode, ImportMode::ExtractedBundle);
    assert_eq!(outcome.bundle_root, bundle_root);
    assert_eq!(outcome.workspace_root, outcome.bundle_root);
    assert!(outcome.project_db_path.exists());
    assert!(outcome.workspace_root.join(EXPORTS_DIR).exists());
    assert!(outcome.workspace_root.join(CACHE_DIR).exists());
    assert_eq!(count_rows(&outcome.project_db_path, "reference_genome"), 1);
    assert_eq!(count_rows(&outcome.project_db_path, "dataset"), 1);
    assert_eq!(count_rows(&outcome.project_db_path, "reference_chr"), 1);
    assert_eq!(count_rows(&outcome.project_db_path, "source_seq"), 1);
    assert_eq!(
        dataset_stats(&outcome.project_db_path, "ds_a"),
        Some((1, 2))
    );
    assert_eq!(progress.last().unwrap().stage, "complete");
}

#[test]
fn imports_zip_delivery_and_prepares_named_workspace() {
    let temp = tempdir().unwrap();
    let zip_path = temp.path().join("delivery.zip");
    write_bundle_zip(&zip_path);

    let workspace_root = temp.path().join("workspaces").join("project_alpha");
    let (outcome, progress) = import_from_zip(&zip_path, &workspace_root).unwrap();

    assert_eq!(outcome.mode, ImportMode::ZipDelivery);
    assert_eq!(outcome.bundle_root, workspace_root);
    assert_eq!(outcome.workspace_root, workspace_root);
    assert!(outcome.project_db_path.exists());
    assert!(outcome.workspace_root.join(EXPORTS_DIR).exists());
    assert!(outcome.workspace_root.join(CACHE_DIR).exists());
    assert!(looks_like_bundle_root(&outcome.bundle_root));
    assert!(!outcome.workspace_root.join("gpm_server").exists());
    assert_eq!(count_rows(&outcome.project_db_path, "reference_genome"), 1);
    assert_eq!(count_rows(&outcome.project_db_path, "dataset"), 1);
    assert_eq!(count_rows(&outcome.project_db_path, "reference_chr"), 1);
    assert_eq!(count_rows(&outcome.project_db_path, "source_seq"), 1);
    assert_eq!(
        dataset_stats(&outcome.project_db_path, "ds_a"),
        Some((1, 4))
    );
    assert_eq!(progress.last().unwrap().stage, "complete");
    assert!(progress.iter().all(|item| item.progress_index.is_some()
        && item.progress_total == progress.last().unwrap().progress_total));
    assert!(progress.iter().all(|item| item.phase_total == Some(7)));
    assert_eq!(progress.first().unwrap().phase_index, Some(1));
    assert_eq!(progress.last().unwrap().phase_index, Some(7));
    assert!(progress.windows(2).all(|items| {
        items[0].phase_index.unwrap_or_default() <= items[1].phase_index.unwrap_or_default()
    }));
    let stages = progress.iter().map(|item| item.stage).collect::<Vec<_>>();
    let resolve_start_index = stages
        .iter()
        .position(|stage| *stage == "resolve_bundle_root_start")
        .unwrap();
    let resolve_index = stages
        .iter()
        .position(|stage| *stage == "resolve_bundle_root")
        .unwrap();
    let normalize_start_index = stages
        .iter()
        .position(|stage| *stage == "normalize_workspace_layout_start")
        .unwrap();
    let normalize_entry_index = stages
        .iter()
        .position(|stage| *stage == "normalize_workspace_layout_entry")
        .unwrap();
    assert!(resolve_start_index < resolve_index);
    assert!(resolve_index < normalize_start_index);
    assert!(normalize_start_index < normalize_entry_index);
    let normalize_index = stages
        .iter()
        .position(|stage| *stage == "normalize_workspace_layout")
        .unwrap();
    let validation_start_index = stages
        .iter()
        .position(|stage| *stage == "validate_grt_contract_start")
        .unwrap();
    let validation_complete_index = stages
        .iter()
        .position(|stage| *stage == "validate_grt_contract")
        .unwrap();
    assert!(normalize_entry_index < normalize_index);
    assert!(normalize_index < validation_start_index);
    assert!(validation_start_index < validation_complete_index);
    assert!(stages.contains(&"validate_grt_source_fastas"));
    assert!(stages.contains(&"validate_grt_final_path"));
    assert!(
        progress
            .iter()
            .filter(|item| item.stage == "extract_entry")
            .all(|item| !item.detail.contains(" (") && !item.detail.ends_with(')'))
    );
    assert!(
        progress
            .last()
            .unwrap()
            .progress_total
            .is_some_and(|total| total > 0)
    );
}

#[test]
fn rejects_zip_delivery_without_required_grt_payload_and_cleans_workspace() {
    let temp = tempdir().unwrap();
    let zip_path = temp.path().join("delivery-light.zip");
    write_bundle_zip_without_fasta(&zip_path);

    let workspace_root = temp.path().join("workspaces").join("project_alpha");
    let mut observed_progress = Vec::new();
    let error = import_from_zip_with_hooks(
        &zip_path,
        &workspace_root,
        &mut |step| observed_progress.push(step),
        &mut || false,
    )
    .unwrap_err();
    assert!(
        error
            .to_string()
            .contains("GRT_IMPORT_MISSING_REQUIRED_FILE")
    );
    assert!(!workspace_root.exists());
    assert_eq!(
        observed_progress.last().map(|step| step.stage),
        Some("validate_grt_required_files")
    );
    assert_eq!(
        observed_progress.last().and_then(|step| step.phase_index),
        Some(4)
    );
}

#[test]
fn imports_zip_delivery_with_skipped_self_alignment_capability() {
    let temp = tempdir().unwrap();
    let zip_path = temp.path().join("delivery-no-self.zip");
    write_bundle_zip_with_self_alignment_flag(&zip_path, false);

    let workspace_root = temp.path().join("workspaces").join("project_alpha");
    let (outcome, _progress) = import_from_zip(&zip_path, &workspace_root).unwrap();
    let options =
        crate::project_initializer::list_initializer_options(&outcome.project_db_path).unwrap();

    assert_eq!(
        options
            .datasets
            .first()
            .map(|dataset| dataset.self_alignment_available),
        Some(false)
    );
}

#[test]
fn imports_server_package_metadata_and_chr_assignments() {
    let temp = tempdir().unwrap();
    let bundle_root = temp.path().join("gpm_server");
    create_bundle_root(&bundle_root);
    fs::write(
        bundle_root.join("metadata/chr_assignments.tsv"),
        concat!(
            "dataset_name\tseq_name\tseq_length_bp\tassigned_chr_name\tsource_orientation\torientation_source\tsupport_bp\tsupport_percent\tanchor_start\n",
            "ds_a\td\t2\tr\t-\tref_alignment\t2\t100.000\t9\n",
        ),
    )
    .unwrap();
    install_minimal_grt_contract(&bundle_root);
    fs::write(
        bundle_root.join("metadata/package.tsv"),
        concat!(
            "workflow\tschema_version\tpackage_mode\tsequence_layout\tpreassigned_chr\tself_alignment_scope\tcross_alignment_scope\tchr_assignment_min_coverage_percent\tgrt_precompute_enabled\trecipe_locked\tfinal_path_schema_version\treads_qc_enabled\n",
            "gpm_grt_precomputed_v2\t2\tfast\tpartitioned\ttrue\tchr_partition\tchr_partition\t72\ttrue\ttrue\t1\tfalse\n",
        ),
    )
    .unwrap();

    let (outcome, _progress) = import_from_extracted_bundle(&bundle_root).unwrap();
    let conn = Connection::open(&outcome.project_db_path).unwrap();

    let metadata_row: (String, String, i64, f64, String, String) = conn
        .query_row(
            "SELECT package_mode, sequence_layout, preassigned_chr, chr_assignment_min_coverage_percent, self_alignment_scope, cross_alignment_scope
             FROM workspace_package_metadata
             WHERE id = 1",
            [],
            |row| {
                Ok((
                    row.get(0)?,
                    row.get(1)?,
                    row.get(2)?,
                    row.get(3)?,
                    row.get(4)?,
                    row.get(5)?,
                ))
            },
        )
        .unwrap();
    assert_eq!(
        metadata_row,
        (
            "fast".to_string(),
            "partitioned".to_string(),
            1,
            72.0,
            "chr_partition".to_string(),
            "chr_partition".to_string(),
        )
    );

    let imported_row = conn
        .query_row(
            "SELECT source_orientation, orientation_source, support_bp,
                    support_percent, anchor_start
             FROM imported_chr_assignment",
            [],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, i64>(2)?,
                    row.get::<_, f64>(3)?,
                    row.get::<_, i64>(4)?,
                ))
            },
        )
        .unwrap();
    assert_eq!(
        imported_row,
        ("-".to_string(), "ref_alignment".to_string(), 2, 100.0, 9)
    );
    assert_eq!(
        conn.query_row(
            "SELECT member_order FROM imported_track_member_order",
            [],
            |row| row.get::<_, i64>(0),
        )
        .unwrap(),
        1
    );
}

#[test]
fn imports_optional_telomere_rules_and_marks() {
    let temp = tempdir().unwrap();
    let bundle_root = temp.path().join("gpm_server");
    create_bundle_root(&bundle_root);
    fs::create_dir_all(bundle_root.join("tel/chr_r")).unwrap();
    fs::write(
        bundle_root.join("tel/rules.tsv"),
        "rule_id\tmotif\tmin_repeat\treverse_complement\ntel1\tTTAGGG\t20\ttrue\n",
    )
    .unwrap();
    fs::write(
        bundle_root.join("tel/chr_r/ds_a.tsv"),
        concat!(
            "rule_id\tdataset_name\tseq_name\tassigned_chr_name\tmotif\tmin_repeat\trepeat_count\tstart_bp\tend_bp\tstrand\n",
            "tel1\tds_a\td\tr\tTTAGGG\t20\t21\t3\t128\t+\n",
        ),
    )
    .unwrap();

    let (outcome, _progress) = import_from_extracted_bundle(&bundle_root).unwrap();
    let conn = Connection::open(&outcome.project_db_path).unwrap();

    let rule_row: (String, String, i64, i64) = conn
        .query_row(
            "SELECT rule_id, motif, min_repeat, reverse_complement FROM telomere_rule WHERE rule_id = 'tel1'",
            [],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
        )
        .unwrap();
    assert_eq!(rule_row, ("tel1".to_string(), "TTAGGG".to_string(), 20, 1));

    let mark_row: (String, String, String, i64, i64, i64, i64, String) = conn
        .query_row(
            "SELECT tr.rule_id, tr.motif, tm.assigned_chr_name, tm.min_repeat, tm.repeat_count, tm.start_bp, tm.end_bp, tm.strand
             FROM source_seq_telomere_mark tm
             JOIN telomere_rule tr ON tr.rule_id = tm.rule_id
             JOIN source_seq ss ON ss.id = tm.source_seq_id
             WHERE ss.seq_name = 'd'",
            [],
            |row| {
                Ok((
                    row.get(0)?,
                    row.get(1)?,
                    row.get(2)?,
                    row.get(3)?,
                    row.get(4)?,
                    row.get(5)?,
                    row.get(6)?,
                    row.get(7)?,
                ))
            },
        )
        .unwrap();
    assert_eq!(
        mark_row,
        (
            "tel1".to_string(),
            "TTAGGG".to_string(),
            "r".to_string(),
            20,
            21,
            3,
            128,
            "+".to_string(),
        )
    );
}

#[test]
fn imports_annotation_provenance_from_csv_quoted_tsv_into_both_mark_tables() {
    let temp = tempdir().unwrap();
    let root = temp.path().join("gpm_server");
    create_bundle_root(&root);
    let evidence = json!([
        {"source": "official", "id": "official_repeat", "sha256": "a".repeat(64), "note": "paper: \"evidence\""},
        {"source": "local", "id": "local_repeat", "sha256": "b".repeat(64), "note": ""}
    ]);
    let provenance = serde_json::to_string(&evidence).unwrap();
    fs::create_dir_all(root.join("tel/chr_r")).unwrap();
    fs::create_dir_all(root.join("cen/chr_r")).unwrap();
    fs::write(
        root.join("tel/rules.tsv"),
        "rule_id\tmotif\tmin_repeat\treverse_complement\ntel1\tAC\t1\ttrue\n",
    )
    .unwrap();
    let mut tel = csv::WriterBuilder::new()
        .delimiter(b'\t')
        .from_path(root.join("tel/chr_r/ds_a.tsv"))
        .unwrap();
    tel.write_record([
        "rule_id",
        "dataset_name",
        "seq_name",
        "assigned_chr_name",
        "motif",
        "min_repeat",
        "repeat_count",
        "start_bp",
        "end_bp",
        "strand",
        "provenance",
    ])
    .unwrap();
    tel.write_record([
        "tel1",
        "ds_a",
        "d",
        "r",
        "AC",
        "1",
        "1",
        "1",
        "2",
        "+",
        &provenance,
    ])
    .unwrap();
    tel.flush().unwrap();
    let mut cen = csv::WriterBuilder::new()
        .delimiter(b'\t')
        .from_path(root.join("cen/chr_r/marks.tsv"))
        .unwrap();
    cen.write_record([
        "cen_id",
        "chr_name",
        "query_name",
        "dataset_name",
        "ctg_name",
        "ctg_start",
        "ctg_end",
        "strand",
        "align_length",
        "identity",
        "mapq",
        "provenance",
    ])
    .unwrap();
    cen.write_record([
        "cen1",
        "r",
        "repeat",
        "ds_a",
        "d",
        "1",
        "2",
        "+",
        "2",
        "100",
        "0",
        &provenance,
    ])
    .unwrap();
    cen.flush().unwrap();
    drop(tel);
    drop(cen);
    let (outcome, _) = import_from_extracted_bundle(&root).unwrap();
    let conn = Connection::open(&outcome.project_db_path).unwrap();
    for table in ["source_seq_telomere_mark", "source_seq_centromere_mark"] {
        let encoded: String = conn
            .query_row(&format!("SELECT provenance_json FROM {table}"), [], |row| {
                row.get(0)
            })
            .unwrap();
        assert_eq!(serde_json::from_str::<Value>(&encoded).unwrap(), evidence);
    }
}

#[test]
fn imports_optional_centromere_marks() {
    let temp = tempdir().unwrap();
    let bundle_root = temp.path().join("gpm_server");
    create_bundle_root(&bundle_root);
    fs::create_dir_all(bundle_root.join("cen/chr_r")).unwrap();
    fs::write(
        bundle_root.join("cen/reference.tsv"),
        "cen_id\tchr_name\tsequence_name\tfasta_relpath\tmin_len\tmin_identity\ncen\tr\tr_centromere\tdata/centromere/ref_cen.fa\t10000\t80\n",
    )
    .unwrap();
    fs::write(
        bundle_root.join("cen/chr_r/marks.tsv"),
        concat!(
            "cen_id\tchr_name\tquery_name\tdataset_name\tctg_name\tctg_start\tctg_end\tstrand\talign_length\tidentity\tmapq\n",
            "cen\tr\tr_centromere\tds_a\td\t3\t128\t+\t126\t96.500\t60\n",
        ),
    )
    .unwrap();

    let (outcome, _progress) = import_from_extracted_bundle(&bundle_root).unwrap();
    let conn = Connection::open(&outcome.project_db_path).unwrap();

    let mark_row: (String, String, String, i64, i64, String, i64, f64, i64) = conn
        .query_row(
            "SELECT cm.cen_id, cm.assigned_chr_name, cm.query_name, cm.start_bp, cm.end_bp, cm.strand, cm.align_length, cm.identity, cm.mapq
             FROM source_seq_centromere_mark cm
             JOIN source_seq ss ON ss.id = cm.source_seq_id
             WHERE ss.seq_name = 'd'",
            [],
            |row| {
                Ok((
                    row.get(0)?,
                    row.get(1)?,
                    row.get(2)?,
                    row.get(3)?,
                    row.get(4)?,
                    row.get(5)?,
                    row.get(6)?,
                    row.get(7)?,
                    row.get(8)?,
                ))
            },
        )
        .unwrap();
    assert_eq!(
        mark_row,
        (
            "cen".to_string(),
            "r".to_string(),
            "r_centromere".to_string(),
            3,
            128,
            "+".to_string(),
            126,
            96.5,
            60,
        )
    );
}

#[test]
fn imports_source_seq_n_regions() {
    let temp = tempdir().unwrap();
    let bundle_root = temp.path().join("gpm_server");
    create_bundle_root(&bundle_root);
    fs::write(
        bundle_root.join("metadata/source_seq_n_regions.tsv"),
        "dataset_name\tseq_name\tstart_bp\tend_bp\tlength_bp\nds_a\td\t2\t2\t1\n",
    )
    .unwrap();

    let (outcome, _progress) = import_from_extracted_bundle(&bundle_root).unwrap();
    let conn = Connection::open(&outcome.project_db_path).unwrap();

    let region_row: (String, i64, i64, i64) = conn
        .query_row(
            "SELECT ss.seq_name, nr.start_bp, nr.end_bp, nr.length_bp
             FROM source_seq_n_region nr
             JOIN source_seq ss ON ss.id = nr.source_seq_id",
            [],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
        )
        .unwrap();
    assert_eq!(region_row, ("d".to_string(), 2, 2, 1));
}

fn seed_project_row(conn: &Connection) -> i64 {
    conn.execute(
        "INSERT INTO project (id, name, version, reference_genome_id, primary_dataset_id, created_at)
         VALUES (1, 'test-project', 1,
                 (SELECT id FROM reference_genome ORDER BY id LIMIT 1),
                 (SELECT id FROM dataset ORDER BY id LIMIT 1), '0')",
        [],
    )
    .unwrap();
    1
}

#[test]
fn import_materializes_reference_segments_and_reads_them_without_the_fasta() {
    let temp = tempdir().unwrap();
    let bundle_root = temp.path().join("gpm_server");
    create_bundle_root(&bundle_root);

    let (outcome, _progress) = import_from_extracted_bundle(&bundle_root).unwrap();
    let conn = Connection::open(&outcome.project_db_path).unwrap();
    let stored: i64 = conn
        .query_row("SELECT COUNT(*) FROM reference_chr_segment", [], |row| {
            row.get(0)
        })
        .unwrap();
    assert!(stored > 0, "import must persist reference segments");

    let reference_fasta: String = conn
        .query_row("SELECT fasta_path FROM reference_genome", [], |row| {
            row.get(0)
        })
        .unwrap();
    let project_id = seed_project_row(&conn);
    let chr_name: String = conn
        .query_row(
            "SELECT chr_name FROM reference_chr ORDER BY chr_order LIMIT 1",
            [],
            |row| row.get(0),
        )
        .unwrap();
    drop(conn);
    let before = crate::main_view::list_reference_track_members(
        &outcome.project_db_path,
        project_id,
        &chr_name,
    )
    .unwrap();

    // Simulate a package whose reference FASTA disappears afterwards: the
    // chromosome page must keep working from the persisted geometry.
    fs::remove_file(&reference_fasta).unwrap();
    let after = crate::main_view::list_reference_track_members(
        &outcome.project_db_path,
        project_id,
        &chr_name,
    )
    .unwrap();
    assert_eq!(before, after);
}

#[test]
fn packaged_reference_segments_are_preferred_over_the_fasta_scan() {
    let temp = tempdir().unwrap();
    let bundle_root = temp.path().join("gpm_server");
    create_bundle_root(&bundle_root);
    // The fixture reference is a single 2 bp contig with no long N run, so the
    // FASTA scan yields one whole-chromosome span. A packaged description that
    // splits it must win, and must work for packages without FASTA payloads.
    fs::write(
        bundle_root.join("metadata/reference_segments.tsv"),
        "reference_chr_name\tsegment_order\tsegment_start_bp\tsegment_end_bp\nr\t1\t1\t1\nr\t2\t2\t2\n",
    )
    .unwrap();

    let (outcome, _progress) = import_from_extracted_bundle(&bundle_root).unwrap();
    let conn = Connection::open(&outcome.project_db_path).unwrap();
    let stored = conn
        .prepare("SELECT segment_order, start_bp, end_bp FROM reference_chr_segment ORDER BY segment_order")
        .unwrap()
        .query_map([], |row| {
            Ok((
                row.get::<_, i64>(0)?,
                row.get::<_, i64>(1)?,
                row.get::<_, i64>(2)?,
            ))
        })
        .unwrap()
        .collect::<std::result::Result<Vec<_>, _>>()
        .unwrap();
    assert_eq!(stored, vec![(1, 1, 1), (2, 2, 2)]);

    let project_id = seed_project_row(&conn);
    let chr_name: String = conn
        .query_row(
            "SELECT chr_name FROM reference_chr ORDER BY chr_order LIMIT 1",
            [],
            |row| row.get(0),
        )
        .unwrap();
    drop(conn);
    let members = crate::main_view::list_reference_track_members(
        &outcome.project_db_path,
        project_id,
        &chr_name,
    )
    .unwrap();
    assert_eq!(members.len(), 2);
    assert_eq!(
        members
            .iter()
            .map(|member| (member.segment_start_bp, member.segment_end_bp))
            .collect::<Vec<_>>(),
        vec![(1, 1), (2, 2)]
    );
}

#[test]
fn existing_projects_backfill_reference_segments_on_first_read() {
    let temp = tempdir().unwrap();
    let bundle_root = temp.path().join("gpm_server");
    create_bundle_root(&bundle_root);

    let (outcome, _progress) = import_from_extracted_bundle(&bundle_root).unwrap();
    let conn = Connection::open(&outcome.project_db_path).unwrap();
    conn.execute("DELETE FROM reference_chr_segment", [])
        .unwrap();
    let project_id = seed_project_row(&conn);
    let chr_name: String = conn
        .query_row(
            "SELECT chr_name FROM reference_chr ORDER BY chr_order LIMIT 1",
            [],
            |row| row.get(0),
        )
        .unwrap();
    drop(conn);

    let first = crate::main_view::list_reference_track_members(
        &outcome.project_db_path,
        project_id,
        &chr_name,
    )
    .unwrap();
    let conn = Connection::open(&outcome.project_db_path).unwrap();
    let backfilled: i64 = conn
        .query_row("SELECT COUNT(*) FROM reference_chr_segment", [], |row| {
            row.get(0)
        })
        .unwrap();
    assert!(backfilled > 0, "first read must backfill the geometry");
    drop(conn);

    let second = crate::main_view::list_reference_track_members(
        &outcome.project_db_path,
        project_id,
        &chr_name,
    )
    .unwrap();
    assert_eq!(first, second);
}

#[test]
fn rejects_non_partitioned_package_metadata() {
    let temp = tempdir().unwrap();
    let bundle_root = temp.path().join("gpm_server");
    create_bundle_root(&bundle_root);
    fs::write(
        bundle_root.join("metadata/package.tsv"),
        concat!(
            "workflow\tschema_version\tpackage_mode\tsequence_layout\tpreassigned_chr\tself_alignment_scope\tcross_alignment_scope\tchr_assignment_min_coverage_percent\tgrt_precompute_enabled\trecipe_locked\tfinal_path_schema_version\treads_qc_enabled\n",
            "gpm_grt_precomputed_v2\t2\tfull\tmonolithic\tfalse\tnone\tchr_partition\t60\ttrue\ttrue\t1\tfalse\n",
        ),
    )
    .unwrap();

    let error = import_from_extracted_bundle(&bundle_root).unwrap_err();
    assert!(error.to_string().contains("partitioned"));
}

#[test]
fn imports_partitioned_fast_locators_and_reports_fasta_available_when_payload_exists() {
    let temp = tempdir().unwrap();
    let bundle_root = temp.path().join("gpm_server");
    create_partitioned_fast_bundle_root(&bundle_root, true);

    let (outcome, _progress) = import_from_extracted_bundle(&bundle_root).unwrap();
    let conn = Connection::open(&outcome.project_db_path).unwrap();

    let metadata_row: (String, String, i64) = conn
        .query_row(
            "SELECT package_mode, sequence_layout, preassigned_chr
             FROM workspace_package_metadata
             WHERE id = 1",
            [],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .unwrap();
    assert_eq!(
        metadata_row,
        ("fast".to_string(), "partitioned".to_string(), 1)
    );
    assert_eq!(
        count_rows(&outcome.project_db_path, "reference_chr_locator"),
        1
    );
    assert_eq!(
        count_rows(&outcome.project_db_path, "source_seq_locator"),
        1
    );

    let dataset_locator_path: String = conn
        .query_row(
            "SELECT ssl.fasta_path
             FROM source_seq_locator ssl
             JOIN source_seq ss ON ss.id = ssl.source_seq_id
             JOIN dataset d ON d.id = ss.dataset_id
             WHERE d.name = 'ds_a' AND ss.seq_name = 'd'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert!(dataset_locator_path.ends_with("data/partitions/chr/r/ds_a.fa"));

    let options =
        crate::project_initializer::list_initializer_options(&outcome.project_db_path).unwrap();
    assert_eq!(
        options
            .datasets
            .first()
            .map(|dataset| dataset.fasta_available),
        Some(true)
    );
}

#[test]
fn rejects_initial_package_without_required_grt_payload() {
    let temp = tempdir().unwrap();
    let bundle_root = temp.path().join("gpm_server");
    create_partitioned_fast_bundle_root(&bundle_root, false);

    let error = import_from_extracted_bundle(&bundle_root).unwrap_err();
    assert!(
        error
            .to_string()
            .contains("GRT_IMPORT_MISSING_REQUIRED_FILE")
    );
    assert!(!bundle_root.join(PROJECT_DB_NAME).exists());
}

#[test]
fn imports_partitioned_alignment_pafs_into_global_hit_tables() {
    let temp = tempdir().unwrap();
    let bundle_root = temp.path().join("gpm_server");
    create_partitioned_fast_bundle_root(&bundle_root, true);
    fs::create_dir_all(bundle_root.join("runs/ds_a_vs_ref")).unwrap();
    fs::create_dir_all(bundle_root.join("runs/chr_r/ds_a_vs_self")).unwrap();
    fs::write(
        bundle_root.join("runs/ds_a_vs_ref/result.paf"),
        "d\t4\t0\t4\t+\tr\t4\t0\t4\t4\t4\t60\n",
    )
    .unwrap();
    fs::write(
        bundle_root.join("runs/chr_r/ds_a_vs_self/result.paf"),
        "d\t4\t0\t4\t+\td\t4\t0\t4\t4\t4\t60\n",
    )
    .unwrap();

    let (outcome, progress) = import_from_extracted_bundle(&bundle_root).unwrap();

    assert_eq!(count_rows(&outcome.project_db_path, "ref_alignment_hit"), 1);
    assert_eq!(
        count_rows(&outcome.project_db_path, "pairwise_alignment_run"),
        1
    );
    assert_eq!(
        count_rows(&outcome.project_db_path, "pairwise_alignment_hit"),
        0
    );
    assert_eq!(
        count_rows(&outcome.project_db_path, "pairwise_alignment_scope"),
        0
    );
    assert!(
        progress
            .iter()
            .any(|item| item.stage == "index_ref_paf" && item.detail.contains("ds_a_vs_ref"))
    );
    assert!(progress.iter().any(
        |item| item.stage == "index_pairwise_paf" && item.detail.contains("chr_r/ds_a_vs_self")
    ));
    let log_text = fs::read_to_string(outcome.workspace_root.join("cache/import.log")).unwrap();
    assert!(log_text.contains("index_ref_paf"));
    assert!(log_text.contains("index_pairwise_paf"));
    let times = log_text
        .lines()
        .filter(|line| !line.starts_with('#'))
        .map(|line| {
            line.rsplit_once("\telapsed_ms=")
                .expect("each step has monotonic timing")
                .1
                .parse::<u128>()
                .unwrap()
        })
        .collect::<Vec<_>>();
    assert!(!times.is_empty());
    assert!(times.windows(2).all(|pair| pair[0] <= pair[1]));
}

#[test]
fn rejects_unsupported_archive_input_file() {
    let temp = tempdir().unwrap();
    let bad_path = temp.path().join("delivery.txt");
    fs::write(&bad_path, "not zip").unwrap();
    let workspace_root = temp.path().join("workspaces").join("project_alpha");

    let error = import_from_zip(&bad_path, &workspace_root).unwrap_err();
    assert!(
        error
            .to_string()
            .contains("expected a .zip, .tar.gz or .tgz file")
    );
}

#[test]
fn rejects_delivery_without_track_member_order_metadata() {
    let temp = tempdir().unwrap();
    let bundle_root = temp.path().join("gpm_server");
    create_bundle_root(&bundle_root);
    fs::remove_file(bundle_root.join("metadata/track_member_orders.tsv")).unwrap();

    let error = import_from_extracted_bundle(&bundle_root).unwrap_err();
    assert!(
        error
            .to_string()
            .contains("metadata/track_member_orders.tsv")
    );
}

fn create_two_contig_pairwise_bundle(bundle_root: &Path) {
    create_partitioned_fast_bundle_root(bundle_root, true);
    fs::write(
        bundle_root.join("metadata/chr_assignments.tsv"),
        concat!(
            "dataset_name\tseq_name\tseq_length_bp\tassigned_chr_name\tsource_orientation\torientation_source\tsupport_bp\tsupport_percent\tanchor_start\n",
            "ds_a\td\t4\tr\t+\tref_alignment\t4\t100.000\t1\n",
            "ds_a\te\t4\tr\t+\tref_alignment\t4\t100.000\t5\n",
        ),
    )
    .unwrap();
    fs::write(
        bundle_root.join("metadata/track_member_orders.tsv"),
        concat!(
            "target_track\ttarget_chr\tmember_dataset\tmember_ctg\tmember_order\n",
            "ds_a\tr\tds_a\td\t1\n",
            "ds_a\tr\tds_a\te\t2\n",
        ),
    )
    .unwrap();
    fs::write(
        bundle_root.join("metadata/source_seq_locator.tsv"),
        concat!(
            "dataset_name\tseq_name\tfasta_relpath\n",
            "ds_a\td\tdata/partitions/chr/r/ds_a.fa\n",
            "ds_a\te\tdata/partitions/chr/r/ds_a.fa\n",
        ),
    )
    .unwrap();
    fs::write(
        bundle_root.join("data/datasets/ds.fa.fai"),
        "d\t4\t0\t4\t5\ne\t4\t0\t4\t5\n",
    )
    .unwrap();
    fs::write(
        bundle_root.join("data/datasets/ds.fa"),
        ">d\nACGT\n>e\nTGCA\n",
    )
    .unwrap();
    fs::write(
        bundle_root.join("data/partitions/chr/r/ds_a.fa"),
        ">d\nACGT\n>e\nTGCA\n",
    )
    .unwrap();
    install_minimal_grt_contract(bundle_root);
    fs::create_dir_all(bundle_root.join("runs/chr_r/ds_a_vs_self")).unwrap();
    fs::write(
        bundle_root.join("runs/chr_r/ds_a_vs_self/result.paf"),
        concat!(
            "d\t4\t0\t4\t+\te\t4\t0\t4\t4\t4\t60\tcg:Z:4M\n",
            "d\t4\t0\t4\t+\td\t4\t0\t4\t4\t4\t60\tcg:Z:4M\n",
            "unknown\t4\t0\t4\t+\te\t4\t0\t4\t4\t4\t60\n",
            "d\t4\t0\t4\t+\te\t4\t0\t4\t-1\t4\t60\n",
            "d\t4\t0\t4\t+\te\t4\t0\t4\t4\t4\t-1\n",
            "d\t4\t0\t5\t+\te\t4\t0\t4\t4\t4\t60\n",
            "d\t4\t0\t4\t+\te\t4\t0\t4\t5\t4\t60\n",
        ),
    )
    .unwrap();
}

#[test]
fn initial_pairwise_bulk_load_preserves_hits_queries_indexes_and_progress() {
    let temp = tempdir().unwrap();
    let bundle_root = temp.path().join("gpm_server");
    create_two_contig_pairwise_bundle(&bundle_root);
    let emitted = std::cell::RefCell::new(Vec::new());

    let (outcome, progress) = import_from_extracted_bundle_with_options_and_hooks(
        &bundle_root,
        ImportOptions {
            import_workers: Some(2),
            ..ImportOptions::default()
        },
        &mut |step| emitted.borrow_mut().push(step),
        &mut || false,
    )
    .unwrap();

    assert_eq!(
        count_rows(&outcome.project_db_path, "pairwise_alignment_run"),
        1
    );
    assert_eq!(
        count_rows(&outcome.project_db_path, "pairwise_alignment_hit"),
        1
    );
    let conn = Connection::open(&outcome.project_db_path).unwrap();
    let index_count: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM sqlite_master
             WHERE type='index' AND name IN (
                 'idx_pairwise_hit_query_target',
                 'idx_pairwise_hit_target_query'
             )",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(index_count, 1);
    let (run_id, d_id, e_id): (i64, i64, i64) = conn
        .query_row(
            "SELECT r.id,
                    (SELECT id FROM source_seq WHERE seq_name='d'),
                    (SELECT id FROM source_seq WHERE seq_name='e')
             FROM pairwise_alignment_run r",
            [],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .unwrap();
    let normal = crate::junction_inspection::query_pairwise_cached_hits(
        &conn,
        run_id,
        &[d_id],
        &[e_id],
        1,
        0.0,
        "test",
    )
    .unwrap();
    assert_eq!(normal.len(), 1);
    assert_eq!(normal[0].query_source_seq_name, "d");
    assert_eq!(normal[0].subject_source_seq_name, "e");
    assert_eq!(normal[0].query_start, 1);
    assert_eq!(normal[0].query_end, 4);
    assert_eq!(normal[0].subject_start, 1);
    assert_eq!(normal[0].subject_end, 4);
    assert_eq!(normal[0].mapq, 60);
    assert_eq!(normal[0].cg_tag.as_deref(), Some("4M"));

    let swapped = crate::junction_inspection::query_pairwise_cached_hits(
        &conn,
        run_id,
        &[e_id],
        &[d_id],
        1,
        0.0,
        "test",
    )
    .unwrap();
    assert_eq!(swapped.len(), 1);
    assert_eq!(swapped[0].query_source_seq_name, "e");
    assert_eq!(swapped[0].subject_source_seq_name, "d");
    assert_eq!(swapped[0].cg_tag.as_deref(), Some("4M"));

    assert!(progress.iter().any(|step| {
        step.stage == "index_pairwise_paf_complete"
            && step.detail.contains("indexed_hits=1")
            && step.detail.contains("parsed_rows=7")
    }));
    let emitted = emitted.into_inner();
    let granular = emitted
        .iter()
        .filter_map(|step| step.pairwise.as_ref())
        .next_back()
        .expect("structured pairwise progress");
    assert_eq!(granular.active_run, "ds_a_vs_self");
    assert!(
        granular
            .active_path
            .ends_with("chr_r/ds_a_vs_self/result.paf")
    );
    assert_eq!(granular.current_bytes, granular.total_bytes);
    assert_eq!(granular.parsed_rows, 7);
    assert_eq!(granular.written_hits, 1);
    assert_eq!(granular.file_index, 1);
    assert_eq!(granular.file_total, 1);
    assert_eq!(granular.overall_bytes, granular.overall_total_bytes);
}

#[test]
fn initial_pairwise_bulk_load_cancellation_rolls_back_hits_and_indexes() {
    let temp = tempdir().unwrap();
    let bundle_root = temp.path().join("gpm_server");
    create_two_contig_pairwise_bundle(&bundle_root);
    let paf_path = bundle_root.join("runs/chr_r/ds_a_vs_self/result.paf");
    let mut large_paf = String::new();
    for _ in 0..5_000 {
        large_paf.push_str("d\t4\t0\t4\t+\te\t4\t0\t4\t4\t4\t60\tcg:Z:4M\n");
    }
    fs::write(&paf_path, large_paf).unwrap();
    let cancel = std::cell::Cell::new(false);

    let error = import_from_extracted_bundle_with_options_and_hooks(
        &bundle_root,
        ImportOptions {
            import_workers: Some(1),
            ..ImportOptions::default()
        },
        &mut |step| {
            if step.stage == "index_pairwise_paf_progress" {
                cancel.set(true);
            }
        },
        &mut || cancel.get(),
    )
    .unwrap_err();

    assert!(error.to_string().contains("import cancelled"));
    let project_db_path = bundle_root.join(PROJECT_DB_NAME);
    let conn = Connection::open(project_db_path).unwrap();
    assert_eq!(
        conn.query_row("SELECT COUNT(*) FROM pairwise_alignment_run", [], |row| row
            .get::<_, i64>(0))
            .unwrap(),
        0
    );
    assert_eq!(
        conn.query_row("SELECT COUNT(*) FROM pairwise_alignment_hit", [], |row| row
            .get::<_, i64>(0))
            .unwrap(),
        0
    );
    let index_count: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM sqlite_master
             WHERE type='index' AND name IN (
                 'idx_pairwise_hit_query_target',
                 'idx_pairwise_hit_target_query'
             )",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(index_count, 1);
}

#[test]
fn initial_pairwise_bulk_load_cancellation_before_index_creation_rolls_back() {
    let temp = tempdir().unwrap();
    let bundle_root = temp.path().join("gpm_server");
    create_two_contig_pairwise_bundle(&bundle_root);
    let cancel = std::cell::Cell::new(false);

    let error = import_from_extracted_bundle_with_options_and_hooks(
        &bundle_root,
        ImportOptions {
            import_workers: Some(1),
            ..ImportOptions::default()
        },
        &mut |step| {
            if step.stage == "index_pairwise_paf_indexes" {
                cancel.set(true);
            }
        },
        &mut || cancel.get(),
    )
    .unwrap_err();

    assert_pairwise_bulk_load_cancelled_and_rolled_back(&bundle_root, &error);
}

#[test]
fn initial_pairwise_bulk_load_cancellation_after_index_creation_rolls_back() {
    let temp = tempdir().unwrap();
    let bundle_root = temp.path().join("gpm_server");
    create_two_contig_pairwise_bundle(&bundle_root);
    let index_stage_reached = std::cell::Cell::new(false);
    let checks_after_index_stage = std::cell::Cell::new(0_u8);

    let error = import_from_extracted_bundle_with_options_and_hooks(
        &bundle_root,
        ImportOptions {
            import_workers: Some(1),
            ..ImportOptions::default()
        },
        &mut |step| {
            if step.stage == "index_pairwise_paf_indexes" {
                index_stage_reached.set(true);
            }
        },
        &mut || {
            if !index_stage_reached.get() {
                return false;
            }
            let checks = checks_after_index_stage.get() + 1;
            checks_after_index_stage.set(checks);
            checks >= 2
        },
    )
    .unwrap_err();

    assert_eq!(checks_after_index_stage.get(), 2);
    assert_pairwise_bulk_load_cancelled_and_rolled_back(&bundle_root, &error);
}

fn assert_pairwise_bulk_load_cancelled_and_rolled_back(bundle_root: &Path, error: &anyhow::Error) {
    assert!(error.to_string().contains("import cancelled"));
    let conn = Connection::open(bundle_root.join(PROJECT_DB_NAME)).unwrap();
    assert_eq!(
        conn.query_row("SELECT COUNT(*) FROM pairwise_alignment_run", [], |row| row
            .get::<_, i64>(0))
            .unwrap(),
        0
    );
    assert_eq!(
        conn.query_row("SELECT COUNT(*) FROM pairwise_alignment_hit", [], |row| row
            .get::<_, i64>(0))
            .unwrap(),
        0
    );
    let index_count: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM sqlite_master
             WHERE type='index' AND name IN (
                 'idx_pairwise_hit_query_target',
                 'idx_pairwise_hit_target_query'
             )",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(index_count, 1);
}

#[test]
fn rejects_unsupported_pairwise_parser_worker_count() {
    let error = ImportOptions {
        import_workers: Some(9),
        ..ImportOptions::default()
    }
    .resolved_import_workers()
    .unwrap_err();
    assert!(error.to_string().contains("integer from 1 to 8"));
}

#[test]
fn zip_import_cancels_during_directory_promotion_and_cleans_owned_workspace() {
    let temp = tempdir().unwrap();
    let zip_path = temp.path().join("delivery.zip");
    write_bundle_zip(&zip_path);
    let workspace_root = temp.path().join("workspace");
    let cancel = std::cell::Cell::new(false);
    let error = import_from_zip_with_hooks(
        &zip_path,
        &workspace_root,
        &mut |step| {
            if step.stage == "normalize_workspace_layout_entry" {
                cancel.set(true);
            }
        },
        &mut || cancel.get(),
    )
    .unwrap_err();
    assert!(error.to_string().contains("import cancelled"));
    assert!(!workspace_root.exists());
    assert!(zip_path.exists());
}

#[test]
fn imports_reference_only_marks_and_cascades_without_source_lookups() -> Result<()> {
    let temp = tempdir()?;
    let root = temp.path().join("gpm_server");
    create_bundle_root(&root);
    for kind in ["tel", "cen"] {
        fs::create_dir_all(root.join(kind).join("reference_marks"))?;
    }
    fs::write(
        root.join("tel/rules.tsv"),
        "rule_id\tmotif\tmin_repeat\nt1\tAT\t1\n",
    )?;
    fs::write(
        root.join("tel/reference_marks/chr_r.tsv"),
        concat!(
            "rule_id\treference_chr_name\tmotif\tmin_repeat\trepeat_count\tstart_bp\tend_bp\tstrand\n",
            "t1\tr\tAT\t1\t1\t1\t2\t+\n"
        ),
    )?;
    let provenance =
        json!([{"source":"official","id":"c1","sha256":"a".repeat(64),"note":"fixture"}]);
    let quoted = provenance.to_string().replace('"', "\"\"");
    fs::write(
        root.join("cen/reference_marks/chr_r.tsv"),
        format!(
            "cen_id\treference_chr_name\tquery_name\tstart_bp\tend_bp\tstrand\talign_length\tidentity\tmapq\tregion_length\tprovenance\nc1\tr\tq\t1\t2\t-\t2\t95.5\t0\t2\t\"{quoted}\"\n"
        ),
    )?;
    let (outcome, _) = import_from_extracted_bundle(&root)?;
    let db = &outcome.project_db_path;
    let conn = open_workspace_db(db)?;
    for table in ["source_seq_telomere_mark", "source_seq_centromere_mark"] {
        assert_eq!(count_rows(db, table), 0);
    }
    let data: (String, String, String, String) = conn.query_row(
        "SELECT rc.chr_name,t.provenance_json,c.strand,c.provenance_json FROM reference_chr rc
         JOIN reference_chr_telomere_mark t ON t.reference_chr_id=rc.id
         JOIN reference_chr_centromere_mark c ON c.reference_chr_id=rc.id
         JOIN telomere_rule tr ON tr.rule_id=t.rule_id",
        [],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
    )?;
    assert_eq!(
        data,
        ("r".into(), "[]".into(), "-".into(), provenance.to_string())
    );
    conn.execute("DELETE FROM telomere_rule", [])?;
    assert_eq!(count_rows(db, "reference_chr_telomere_mark"), 0);
    conn.execute("DELETE FROM reference_chr", [])?;
    assert_eq!(count_rows(db, "reference_chr_centromere_mark"), 0);
    Ok(())
}

#[test]
fn rejects_invalid_reference_annotations() -> Result<()> {
    for (name, end, strand, error) in [
        ("r", 2, "?", "strand"),
        ("unknown", 2, "+", "missing or ambiguous"),
        ("r", 3, "+", "exceeds chromosome"),
    ] {
        let temp = tempdir()?;
        let root = temp.path().join("gpm_server");
        create_bundle_root(&root);
        fs::create_dir_all(root.join("cen/reference_marks"))?;
        fs::write(
            root.join("cen/reference_marks/chr_r.tsv"),
            format!(
                "cen_id\treference_chr_name\tquery_name\tstart_bp\tend_bp\tstrand\talign_length\tidentity\tmapq\nc1\t{name}\tq\t1\t{end}\t{strand}\t2\t95.5\t0\n"
            ),
        )?;
        let err = import_from_extracted_bundle(&root).unwrap_err();
        assert!(format!("{err:#}").contains(error), "{err:#}");
    }
    Ok(())
}
