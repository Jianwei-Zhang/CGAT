use super::*;

mod canonical_json;

/// Validate the delivery contract selected by metadata/package.tsv. Server
/// workdirs keep using the exhaustive LGZ closure validator; App delivery
/// archives use the projected contract and therefore do not need Server-only
/// q-stage, donor, evidence, cache, or checkpoint artifacts.
pub(crate) fn validate_grt_delivery_package_with_progress_and_cancel<P, C>(
    bundle_root: &Path,
    on_progress: &mut P,
    should_cancel: &mut C,
) -> Result<ValidatedGrtPackage>
where
    P: FnMut(&'static str, &'static str),
    C: FnMut() -> bool,
{
    check_grt_validation_cancel(should_cancel)?;
    let workflow = fs::read_to_string(bundle_root.join("metadata/package.tsv"))
        .ok()
        .and_then(|text| {
            let mut lines = text.lines();
            let header = lines.next()?.split('\t').collect::<Vec<_>>();
            let workflow_index = header.iter().position(|column| *column == "workflow")?;
            let row = lines
                .find(|line| !line.trim().is_empty())?
                .split('\t')
                .collect::<Vec<_>>();
            row.get(workflow_index).map(|value| value.to_string())
        });
    if workflow
        .as_deref()
        .is_some_and(|value| value.starts_with("gpm_grt_app_"))
    {
        validate_grt_app_package_with_progress_and_cancel(bundle_root, on_progress, should_cancel)
    } else {
        check_grt_validation_cancel(should_cancel)?;
        let package = validate_grt_package_with_progress(bundle_root, on_progress)?;
        check_grt_validation_cancel(should_cancel)?;
        Ok(package)
    }
}

fn check_grt_validation_cancel<C>(should_cancel: &mut C) -> Result<()>
where
    C: FnMut() -> bool,
{
    if should_cancel() {
        bail!("import cancelled");
    }
    Ok(())
}

fn validate_grt_app_package_with_progress_and_cancel<P, C>(
    bundle_root: &Path,
    on_progress: &mut P,
    should_cancel: &mut C,
) -> Result<ValidatedGrtPackage>
where
    P: FnMut(&'static str, &'static str),
    C: FnMut() -> bool,
{
    check_grt_validation_cancel(should_cancel)?;
    if !bundle_root.is_dir() {
        return grt_err(
            "MISSING_BUNDLE",
            format!("bundle directory does not exist: {}", bundle_root.display()),
        );
    }
    on_progress(
        "validate_grt_app_required_files",
        "checking minimal App delivery files",
    );
    let package_table = read_tsv(
        bundle_root,
        "metadata/package.tsv",
        PACKAGE_HEADER,
        1,
        Some(1),
    )?;
    let schema = field(&package_table.rows[0], "schema_version")?;
    let q0_v3 = is_q0_package_schema(schema) || schema == "6";
    let refined = matches!(schema, GRT_REFINEMENT_SCHEMA_VERSION | "7");
    let core_specs: &[(&str, &[&str], usize, Option<usize>)] = &[
        ("metadata/package.tsv", PACKAGE_HEADER, 1, Some(1)),
        ("metadata/reference.tsv", REFERENCE_HEADER, 1, Some(1)),
        ("metadata/datasets.tsv", DATASETS_HEADER, 1, None),
        (
            "metadata/source_seq_locator.tsv",
            SOURCE_LOCATOR_HEADER,
            1,
            None,
        ),
        (
            "metadata/chr_assignments.tsv",
            CHR_ASSIGNMENTS_HEADER,
            1,
            None,
        ),
        (
            "metadata/track_member_orders.tsv",
            TRACK_MEMBER_ORDERS_HEADER,
            1,
            None,
        ),
        (
            "metadata/reference_chr_locator.tsv",
            REFERENCE_CHR_LOCATOR_HEADER,
            1,
            None,
        ),
        (
            "metadata/source_seq_n_regions.tsv",
            SOURCE_N_REGIONS_HEADER,
            0,
            None,
        ),
        ("metadata/grt_recipe.tsv", RECIPE_HEADER, 1, Some(1)),
        (
            "metadata/grt_used_contigs.tsv",
            USED_CONTIGS_HEADER,
            0,
            None,
        ),
    ];
    let mut tables = HashMap::new();
    for (relpath, header, minimum, maximum) in core_specs {
        check_grt_validation_cancel(should_cancel)?;
        let minimum = if (q0_v3 || refined)
            && matches!(
                *relpath,
                "metadata/chr_assignments.tsv" | "metadata/track_member_orders.tsv"
            ) {
            0
        } else {
            *minimum
        };
        tables.insert(
            *relpath,
            read_tsv(bundle_root, relpath, header, minimum, *maximum)?,
        );
    }
    let package = one_row(&tables, "metadata/package.tsv")?;
    let final_path_schema_version = field(package, "final_path_schema_version")?;
    if field(package, "workflow")? != GRT_APP_WORKFLOW
        || (!q0_v3 && !refined && field(package, "schema_version")? != GRT_SCHEMA_VERSION)
        || !is_supported_app_final_path_schema(final_path_schema_version)
        || (q0_v3 && final_path_schema_version != GRT_APP_LOCAL_EVIDENCE_FINAL_PATH_SCHEMA_VERSION)
        || (refined && final_path_schema_version != GRT_REFINED_FINAL_PATH_SCHEMA_VERSION)
        || (!refined && final_path_schema_version == GRT_REFINED_FINAL_PATH_SCHEMA_VERSION)
    {
        return grt_err(
            "UNSUPPORTED_SCHEMA",
            "expected App schema 2/3/4/6 or refined schema 5/7 (Final Path 4); upgrade the App for new delivery formats",
        );
    }
    if q0_v3
        && !table(&tables, "metadata/chr_assignments.tsv")?
            .rows
            .is_empty()
        && table(&tables, "metadata/track_member_orders.tsv")?
            .rows
            .is_empty()
    {
        return grt_err(
            "INVALID_TSV",
            "assigned App sources require track member ordering",
        );
    }
    if !parse_bool(
        field(package, "grt_precompute_enabled")?,
        "package.grt_precompute_enabled",
    )? || !parse_bool(field(package, "recipe_locked")?, "package.recipe_locked")?
    {
        return grt_err(
            "INVALID_VALUE",
            "App package must retain a precomputed and locked LGZ result",
        );
    }
    if field(package, "sequence_layout")? != "partitioned"
        || !parse_bool(
            field(package, "preassigned_chr")?,
            "package.preassigned_chr",
        )?
    {
        return grt_err(
            "INVALID_VALUE",
            "App package requires partitioned, preassigned chromosome data",
        );
    }
    let package_mode = field(package, "package_mode")?;
    if !matches!(package_mode, "full" | "no_fasta") {
        return grt_err(
            "INVALID_VALUE",
            format!("unsupported App package_mode={package_mode}"),
        );
    }
    let threshold = parse_f64(
        field(package, "chr_assignment_min_coverage_percent")?,
        "package threshold",
    )?;
    if !(0.0..=100.0).contains(&threshold) {
        return grt_err(
            "INVALID_VALUE",
            "package threshold must be between 0 and 100",
        );
    }
    let reads_qc = parse_bool(
        field(package, "reads_qc_enabled")?,
        "package.reads_qc_enabled",
    )?;

    let manifest = read_json(bundle_root, "metadata/grt_app_manifest.json")?;
    let manifest_object = manifest.as_object().ok_or_else(|| {
        grt_anyhow(
            "INVALID_JSON",
            "metadata/grt_app_manifest.json must be an object",
        )
    })?;
    // The outer manifest (not the baseline path/recipe) selects the project protocol.
    // Older Apps reject v2 workflow rather than silently importing only Gap.
    let expected_workflow = if let Some(pd) = manifest_object.get("project_delivery") {
        if pd.get("schema_version").and_then(Value::as_u64) == Some(2) {
            "gpm_grt_app_project_v2"
        } else {
            "gpm_grt_app_project_v1"
        }
    } else {
        GRT_APP_WORKFLOW
    };
    if json_str(manifest_object, "workflow", "App manifest")? != expected_workflow
        || json_str(manifest_object, "schema_version", "App manifest")?
            != field(package, "schema_version")?
        || json_str(manifest_object, "package_kind", "App manifest")? != package_mode
    {
        return grt_err(
            "UNSUPPORTED_SCHEMA",
            "App manifest and package metadata disagree",
        );
    }
    let fasta_available = manifest_object
        .get("fasta_available")
        .and_then(Value::as_bool)
        .ok_or_else(|| {
            grt_anyhow(
                "INVALID_JSON",
                "App manifest.fasta_available must be boolean",
            )
        })?;
    if fasta_available != (package_mode == "full") {
        return grt_err(
            "INVALID_VALUE",
            "App manifest FASTA mode disagrees with package mode",
        );
    }
    let q4_relpath = json_str(manifest_object, "q4_relpath", "App manifest")?;
    if (refined && q4_relpath != "data/refinement/final.fa")
        || (!refined
            && q4_relpath
                != format!(
                    "grt/q/{}.fa",
                    final_q_version(field(package, "schema_version")?)
                ))
    {
        return grt_err(
            "INVALID_PATH",
            "App manifest final path must match the package schema",
        );
    }
    let q4_artifact_sha256 =
        json_nonempty_str(manifest_object, "q4_artifact_sha256", "App manifest")?;
    validate_sha256(q4_artifact_sha256, "App manifest.q4_artifact_sha256")?;
    validate_sha256(
        json_nonempty_str(manifest_object, "final_path_sha256", "App manifest")?,
        "App manifest.final_path_sha256",
    )?;

    check_grt_validation_cancel(should_cancel)?;
    on_progress(
        "validate_grt_app_fai",
        "validating source and reference FAI lengths",
    );
    let datasets = table(&tables, "metadata/datasets.tsv")?;
    let mut dataset_names = HashSet::new();
    let mut dataset_fai = HashMap::<String, BTreeMap<String, usize>>::new();
    for row in &datasets.rows {
        check_grt_validation_cancel(should_cancel)?;
        let dataset = nonempty(row, "dataset_name", "dataset")?;
        if !dataset_names.insert(dataset.to_string()) {
            return grt_err("DUPLICATE_ID", format!("duplicate dataset_name={dataset}"));
        }
        let fai_path = required_bundle_file(
            bundle_root,
            field(row, "fai_relpath")?,
            &format!("dataset {dataset} FAI"),
        )?;
        dataset_fai.insert(
            dataset.to_string(),
            read_fai_lengths(&fai_path, &format!("dataset {dataset}"))?,
        );
        parse_bool(
            field(row, "self_alignment_available")?,
            &format!("dataset {dataset}.self_alignment_available"),
        )?;
    }
    let reference = one_row(&tables, "metadata/reference.tsv")?;
    let reference_fai = required_bundle_file(
        bundle_root,
        field(reference, "fai_relpath")?,
        "reference FAI",
    )?;
    let reference_records = read_fai_lengths(&reference_fai, "reference")?;
    let sources = source_length_catalog(
        bundle_root,
        table(&tables, "metadata/source_seq_locator.tsv")?,
        &dataset_fai,
    )?;
    check_grt_validation_cancel(should_cancel)?;

    let mut assignment_baselines = HashMap::<(String, String, String), (String, i64)>::new();
    let mut assignment_ids = HashSet::new();
    for row in &table(&tables, "metadata/chr_assignments.tsv")?.rows {
        check_grt_validation_cancel(should_cancel)?;
        let dataset = field(row, "dataset_name")?.to_string();
        let seq = field(row, "seq_name")?.to_string();
        let key = (dataset.clone(), seq.clone());
        let source_length = sources.get(&key).ok_or_else(|| {
            grt_anyhow(
                "BROKEN_REFERENCE",
                format!("chr assignment references unknown source {dataset}:{seq}"),
            )
        })?;
        let chr = nonempty(row, "assigned_chr_name", "chr assignment chromosome")?;
        if !reference_records.contains_key(chr) {
            return grt_err(
                "BROKEN_REFERENCE",
                format!("chr assignment references unknown chromosome {chr}"),
            );
        }
        if !assignment_ids.insert((key.clone(), chr.to_string())) {
            return grt_err(
                "DUPLICATE_ID",
                format!("duplicate chr assignment {dataset}:{seq}:{chr}"),
            );
        }
        let orient = orientation(
            field(row, "source_orientation")?,
            "chr assignment source_orientation",
        )?;
        if field(row, "orientation_source")? != "ref_alignment" {
            return grt_err(
                "INVALID_VALUE",
                "chr assignment orientation_source must be ref_alignment",
            );
        }
        if parse_positive_i64(field(row, "seq_length_bp")?, "chr assignment seq_length_bp")?
            as usize
            != *source_length
        {
            return grt_err(
                "COUNT_MISMATCH",
                format!("chr assignment source length differs for {dataset}:{seq}"),
            );
        }
        let support =
            parse_positive_i64(field(row, "support_bp")?, "chr assignment support_bp")? as usize;
        if support > *source_length {
            return grt_err(
                "INVALID_COORDINATE",
                "chr assignment support exceeds source length",
            );
        }
        let support_percent = parse_f64(
            field(row, "support_percent")?,
            "chr assignment support_percent",
        )?;
        if !(0.0..=100.0).contains(&support_percent) {
            return grt_err(
                "INVALID_VALUE",
                "chr assignment support_percent must be between 0 and 100",
            );
        }
        assignment_baselines.insert(
            (dataset, seq, chr.to_string()),
            (
                orient.to_string(),
                parse_i64(field(row, "anchor_start")?, "chr assignment anchor_start")?,
            ),
        );
    }

    let recipe = one_row(&tables, "metadata/grt_recipe.tsv")?;
    let primary_dataset = nonempty(recipe, "primary_dataset", "recipe primary dataset")?;
    if !dataset_names.contains(primary_dataset) {
        return grt_err(
            "BROKEN_REFERENCE",
            "recipe primary_dataset is absent from datasets.tsv",
        );
    }
    let support_datasets = json_string_list(
        field(recipe, "support_datasets_json")?,
        "recipe.support_datasets_json",
    )?;
    let mut support_seen = HashSet::new();
    if support_datasets.iter().any(|name| {
        name == primary_dataset
            || !dataset_names.contains(name)
            || !support_seen.insert(name.clone())
    }) {
        return grt_err(
            "BROKEN_REFERENCE",
            "recipe support datasets must be unique, known, and exclude primary",
        );
    }
    if parse_bool(
        field(recipe, "reads_qc_enabled")?,
        "recipe.reads_qc_enabled",
    )? != reads_qc
    {
        return grt_err(
            "INVALID_VALUE",
            "recipe and package reads_qc_enabled disagree",
        );
    }
    if field(recipe, "final_q_relpath")? != q4_relpath {
        return grt_err(
            "BROKEN_REFERENCE",
            "recipe final_q_relpath differs from App manifest",
        );
    }

    check_grt_validation_cancel(should_cancel)?;
    let (final_path, final_path_raw) =
        read_json_with_raw(bundle_root, "metadata/grt_final_path.json")?;
    validate_app_final_path_manifest_hash_from_raw(&final_path_raw, manifest_object)?;
    let backbone =
        backbone_entry::validate(bundle_root, &manifest, &final_path, &tables, should_cancel)?;
    let mut work_records = reference_records.clone();
    if q0_v3 || refined {
        add_q0_work_records(
            &mut work_records,
            &reference_records,
            primary_dataset,
            &sources,
            &final_path,
        )?;
    }
    validate_app_source_cards_for_mode(
        table(&tables, "metadata/grt_used_contigs.tsv")?,
        &sources,
        &assignment_baselines,
        &work_records,
        refined,
    )?;
    if q0_v3 {
        for card in &table(&tables, "metadata/grt_used_contigs.tsv")?.rows {
            validate_q0_card_assignment(card, &assignment_baselines)?;
        }
    }
    let mut display_source_cards = assignment_baselines.keys().cloned().collect::<HashSet<_>>();
    for row in &table(&tables, "metadata/grt_used_contigs.tsv")?.rows {
        check_grt_validation_cancel(should_cancel)?;
        display_source_cards.insert((
            field(row, "dataset_name")?.to_string(),
            field(row, "contig_name")?.to_string(),
            field(row, "target_chr")?.to_string(),
        ));
    }
    if fasta_available {
        check_grt_validation_cancel(should_cancel)?;
        on_progress("validate_grt_app_fastas", "checking App source FASTA paths");
        validate_app_source_fasta_paths(
            bundle_root,
            table(&tables, "metadata/source_seq_locator.tsv")?,
            should_cancel,
        )?;
    }

    check_grt_validation_cancel(should_cancel)?;
    on_progress(
        "validate_grt_app_final_path",
        "validating App Final Path and q4 payload",
    );
    let (q4_lengths, _q4_records) = validate_app_final_path_with_cancel(
        bundle_root,
        &final_path,
        AppFinalPathValidationContext {
            reference_records: &work_records,
            sources: &sources,
            manifest: manifest_object,
            fasta_available,
            // Official App packages are already closed over q4 and Final Path hashes.
            // Source FASTA content is validated lazily when a source record is used.
            source_sequences: None,
            expected_schema_version: final_path_schema_version,
            display_source_cards: &display_source_cards,
        },
        should_cancel,
    )?;
    if q0_v3 {
        q0_provenance::validate_final_source_uniqueness(&final_path)?;
    }
    let (refinement_reads, auto_effect) = if refined {
        on_progress(
            "validate_refined_sources",
            "reconstructing accepted refined Final Path from bound sources",
        );
        super::refined_delivery::validate_refined_delivery(
            bundle_root,
            &tables,
            &final_path,
            fasta_available,
            should_cancel,
        )?
    } else {
        Default::default()
    };
    if let Some(expected_lengths) = manifest_object
        .get("q4_chromosome_lengths")
        .and_then(Value::as_object)
    {
        for (chr, expected) in expected_lengths {
            let value = expected.as_u64().ok_or_else(|| {
                grt_anyhow("INVALID_JSON", "App manifest chromosome length is invalid")
            })?;
            if q4_lengths.get(chr).copied() != Some(value as usize) {
                return grt_err(
                    "FINAL_PATH_MISMATCH",
                    format!("App manifest q4 length differs for {chr}"),
                );
            }
        }
    }
    let expected_total =
        json_positive_i64(manifest_object, "q4_length_bp", "App manifest")? as usize;
    if expected_total != q4_lengths.values().sum::<usize>() {
        return grt_err(
            "FINAL_PATH_MISMATCH",
            "App manifest q4_length_bp differs from chromosome lengths",
        );
    }

    // The catalog persistence layer intentionally keeps the Server-shaped
    // tables, but App packages do not carry those trace tables.  Empty tables
    // make the absence explicit without retaining any Server audit payload.
    check_grt_validation_cancel(should_cancel)?;
    for (relpath, header, _, _) in TABLE_SPECS {
        tables
            .entry(*relpath)
            .or_insert_with(|| TsvTable { rows: Vec::new() });
        let _ = header;
    }
    let project_versions = auto_patch::validate_project_versions(
        bundle_root,
        &manifest,
        &final_path,
        refined,
        should_cancel,
    )?;
    Ok(ValidatedGrtPackage {
        backbone,
        tables,
        events: Vec::new(),
        final_path,
        q0_artifact_sha256: String::new(),
        q4_artifact_sha256: q4_artifact_sha256.to_string(),
        refinement_reads,
        auto_effect,
        project_versions,
    })
}

pub(super) fn validate_app_source_fasta_paths<C>(
    bundle_root: &Path,
    source_locators: &TsvTable,
    should_cancel: &mut C,
) -> Result<()>
where
    C: FnMut() -> bool,
{
    let mut checked_paths = HashSet::new();
    for row in &source_locators.rows {
        check_grt_validation_cancel(should_cancel)?;
        let relpath = field(row, "fasta_relpath")?;
        if checked_paths.insert(relpath.to_string()) {
            required_bundle_file(bundle_root, relpath, "App source FASTA")?;
        }
    }
    Ok(())
}

#[cfg(test)]
pub(super) fn validate_app_final_path_manifest_hash(
    final_path: &Value,
    manifest_object: &Map<String, Value>,
) -> Result<()> {
    let canonical_final_path = canonical_json::canonical_python_json_from_value(final_path)
        .context("failed to canonicalize App Final Path for integrity validation")?;
    compare_app_final_path_manifest_hash(&canonical_final_path, manifest_object)
}

#[cfg(test)]
pub(super) fn canonicalize_app_final_path_raw(final_path_raw: &str) -> Result<Vec<u8>> {
    canonical_json::canonical_python_json_from_raw(final_path_raw)
}

pub(super) fn validate_app_final_path_manifest_hash_from_raw(
    final_path_raw: &str,
    manifest_object: &Map<String, Value>,
) -> Result<()> {
    let canonical_final_path = canonical_json::canonical_python_json_from_raw(final_path_raw)
        .context("failed to canonicalize App Final Path for integrity validation")?;
    compare_app_final_path_manifest_hash(&canonical_final_path, manifest_object)
}

fn compare_app_final_path_manifest_hash(
    canonical_final_path: &[u8],
    manifest_object: &Map<String, Value>,
) -> Result<()> {
    let final_path_sha256 = format!("{:x}", Sha256::digest(canonical_final_path));
    if final_path_sha256 != json_nonempty_str(manifest_object, "final_path_sha256", "App manifest")?
    {
        return grt_err(
            "HASH_MISMATCH",
            "App manifest Final Path hash does not match metadata/grt_final_path.json",
        );
    }
    Ok(())
}

// Only the Final Path and its usage cards may address these additional records.
// Alignment assignments above are still checked against the reference FAI alone.
pub(super) fn add_q0_work_records(
    work: &mut BTreeMap<String, usize>,
    refs: &BTreeMap<String, usize>,
    primary: &str,
    sources: &HashMap<(String, String), usize>,
    path: &Value,
) -> Result<()> {
    for chr in path["chromosomes"].as_array().into_iter().flatten() {
        let Some(origin) = chr.get("q0_origin") else {
            continue;
        };
        let expected = if let Some(contig) = origin["primary_contig"].as_str() {
            if !sources.contains_key(&(primary.to_string(), contig.to_string())) {
                return grt_err("BROKEN_REFERENCE", "unknown primary Q0 scaffold");
            }
            q0_provenance::stable_id("q0-primary", &serde_json::json!([primary, contig]))?
        } else {
            let group = origin["reference_group"].as_str().unwrap_or_default();
            let index = origin["piece_index"].as_u64();
            let path_id = origin["path_id"].as_str().unwrap_or_default();
            if !refs.contains_key(group) || index.is_none() || !path_id.starts_with("q0-path-") {
                return grt_err("BROKEN_REFERENCE", "invalid split Q0 origin");
            }
            q0_provenance::stable_id("q0-piece", &serde_json::json!([group, index, path_id]))?
        };
        if chr["chr"].as_str() != Some(&expected) || work.insert(expected, 0).is_some() {
            return grt_err("BROKEN_REFERENCE", "Q0 work record differs from its origin");
        }
    }
    Ok(())
}
