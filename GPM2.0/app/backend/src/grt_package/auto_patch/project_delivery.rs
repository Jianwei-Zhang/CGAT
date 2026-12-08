//! Validate all published versions of a project Full/Light before creating its database.
use super::*;
use std::sync::Arc;

const DIR: &str = "project_versions";
const INDEX_PATH: &str = "project_versions/index.json";
const SCHEMA: &str = "cgat.project-delivery";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ManifestV1 {
    schema: String,
    schema_version: u32,
    mode: String,
    baseline: Value,
    generation: String,
    baseline_app_path: String,
    variants: BTreeMap<String, Version>,
    objects: BTreeMap<String, String>,
    omitted_sequences: Vec<String>,
    #[serde(default)]
    reference_sources_sha256: Option<String>,
    backbone_entry: Option<Value>,
    backbone_mode: Option<String>,
    reference_mode: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ManifestV2 {
    schema: String,
    schema_version: u32,
    mode: String,
    generation: String,
    descriptor: Value,
    objects: BTreeMap<String, String>,
    omitted_sequences: Vec<String>,
    #[serde(default)]
    reference_sources_sha256: Option<String>,
    backbone_entry: Option<Value>,
    backbone_mode: Option<String>,
    reference_mode: Option<String>,
}

#[derive(Debug, Clone)]
pub(in crate::grt_package) struct ProjectVersions {
    scratch: Arc<tempfile::TempDir>,
    used: HashSet<String>,
    versions: BTreeMap<String, Version>,
    baseline_record: String,
    generation: String,
    references: BTreeMap<String, String>,
    effects: BTreeMap<String, AutoRefinementEffect>,
    v2_descriptor: Option<Value>,
}

fn regular_under(root: &Path, name: &str) -> Result<PathBuf> {
    check_name(name)?;
    let mut path = root.to_owned();
    for part in name.split('/') {
        path.push(part);
        if fs::symlink_metadata(&path)?.file_type().is_symlink() {
            bail!("linked project delivery member");
        }
    }
    if !path.is_file() {
        bail!("missing project delivery member");
    }
    Ok(path)
}

fn check_files(dir: &Path, expected: &HashSet<String>) -> Result<()> {
    let mut actual = HashSet::new();
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        if entry.file_name() == "objects" && entry.file_type()?.is_dir() {
            for file in fs::read_dir(entry.path())? {
                let file = file?;
                if !file.file_type()?.is_file() {
                    bail!("non-file project version object");
                }
                actual.insert(format!(
                    "objects/{}",
                    file.file_name()
                        .into_string()
                        .map_err(|_| anyhow!("invalid object name"))?
                ));
            }
        } else if entry.file_name() == "index.json" && entry.file_type()?.is_file() {
            actual.insert("index.json".into());
        } else {
            bail!("unexpected file in project version directory");
        }
    }
    if &actual != expected {
        bail!("project version object directory differs from manifest");
    }
    Ok(())
}

fn verify_reference_sources(
    root: &Path,
    app: &Value,
    reference_sources_sha256: Option<&str>,
) -> Result<BTreeMap<String, String>> {
    let ref_name = "metadata/project_reference_sources.json";
    let mut references: BTreeMap<String, String> = BTreeMap::new();
    if let Some(expected) = reference_sources_sha256 {
        let path = regular_under(root, ref_name)?;
        if !is_hash(expected)
            || path.metadata()?.len() > 16 * 1024 * 1024
            || sha256_file(&path)? != expected
        {
            bail!("invalid project reference source map");
        }
        references = serde_json::from_reader(fs::File::open(path)?)?;
        let locators = read_tsv(
            root,
            "metadata/reference_chr_locator.tsv",
            REFERENCE_CHR_LOCATOR_HEADER,
            1,
            None,
        )?;
        if references.len() != locators.rows.len() {
            bail!("reference source inventory mismatch");
        }
        let mut checked = HashMap::new();
        for row in locators.rows {
            let sha = references
                .get(field(&row, "reference_chr_name")?)
                .context("missing reference identity")?;
            if !is_hash(sha) {
                bail!("invalid reference FASTA digest");
            }
            if app["fasta_available"] == true {
                let name = field(&row, "fasta_relpath")?;
                if !checked.contains_key(name) {
                    checked.insert(name.to_owned(), sha256_file(&regular_under(root, name)?)?);
                }
                if checked.get(name) != Some(sha) {
                    bail!("reference FASTA does not match the project lookup map");
                }
            }
        }
    } else if root.join(ref_name).exists() {
        bail!("unbound project reference map");
    }
    Ok(references)
}

fn stage_objects<C: FnMut() -> bool>(
    root: &Path,
    objects: &BTreeMap<String, String>,
    omitted: &HashSet<String>,
    cancel: &mut C,
) -> Result<(Arc<tempfile::TempDir>, HashSet<String>)> {
    let mut expected = HashSet::from(["index.json".to_owned()]);
    let mut supplied = HashSet::new();
    let scratch = Arc::new(tempfile::tempdir()?);
    let mut total = 0u64;
    for (sha, name) in objects {
        if cancel() {
            bail!("import cancelled");
        }
        if !is_hash(sha) || omitted.contains(sha) {
            bail!("invalid project object");
        }
        if name.starts_with("project_versions/") {
            if *name != format!("project_versions/objects/{sha}") {
                bail!("invalid embedded object name");
            }
            expected.insert(format!("objects/{sha}"));
        }
        let path = regular_under(root, name)?;
        let length = fs::metadata(&path)?.len();
        total = total
            .checked_add(length)
            .context("oversize project objects")?;
        if length > MAX_OBJECT || total > MAX_TOTAL {
            bail!("oversize project version objects");
        }
        let mut src = fs::File::open(&path)?.take(length + 1);
        let mut dst = fs::File::create_new(scratch.path().join(sha))?;
        let mut block = [0; 65536];
        let mut hash = Sha256::new();
        let mut copied = 0u64;
        loop {
            if cancel() {
                bail!("import cancelled");
            }
            let n = src.read(&mut block)?;
            if n == 0 {
                break;
            }
            hash.update(&block[..n]);
            dst.write_all(&block[..n])?;
            copied += n as u64;
        }
        if copied != length || format!("{:x}", hash.finalize()) != *sha {
            bail!("project object checksum mismatch");
        }
        supplied.insert(sha.clone());
    }
    check_files(&root.join(DIR), &expected)?;
    Ok((scratch, supplied))
}

pub(in crate::grt_package) fn validate_project_versions<C: FnMut() -> bool>(
    root: &Path,
    app: &Value,
    final_path: &Value,
    refined: bool,
    cancel: &mut C,
) -> Result<Option<ProjectVersions>> {
    let Some(seal) = app.get("project_delivery") else {
        match fs::symlink_metadata(root.join(DIR)) {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(e.into()),
            Ok(_) => bail!("unbound project version directory"),
        }
    };
    if refined || seal["index"] != INDEX_PATH {
        bail!("invalid project delivery root");
    }
    let file = regular_under(root, INDEX_PATH)?;
    if file.metadata()?.len() > 16 * 1024 * 1024 {
        bail!("oversize project version index");
    }
    let bytes = fs::read(file)?;
    if seal["sha256"] != sha256_bytes(&bytes) {
        bail!("project index checksum mismatch");
    }
    let raw: Value = serde_json::from_slice(&bytes)?;
    if raw.get("schema").and_then(Value::as_str) != Some(SCHEMA) {
        bail!("invalid project delivery schema");
    }
    match raw.get("schema_version").and_then(Value::as_u64) {
        Some(1) => validate_project_versions_v1(root, app, seal, final_path, raw, cancel).map(Some),
        Some(2) => validate_project_versions_v2(root, app, seal, final_path, raw, cancel).map(Some),
        other => bail!("unsupported project delivery schema_version: {other:?}"),
    }
}

fn validate_project_versions_v1<C: FnMut() -> bool>(
    root: &Path,
    app: &Value,
    seal: &Value,
    final_path: &Value,
    raw: Value,
    cancel: &mut C,
) -> Result<ProjectVersions> {
    if seal.get("schema_version").is_some_and(|v| v != 1)
        || app["workflow"].as_str() != Some("gpm_grt_app_project_v1")
    {
        bail!("project delivery v1 workflow or seal mismatch");
    }
    let m: ManifestV1 = serde_json::from_value(raw)?;
    if m.backbone_entry.as_ref() != app.get("backbone_entry")
        || m.backbone_mode.as_deref() != app["backbone_mode"].as_str()
        || m.reference_mode.as_deref() != app["reference_mode"].as_str()
    {
        bail!("project index backbone origin differs from App manifest");
    }
    let references = verify_reference_sources(root, app, m.reference_sources_sha256.as_deref())?;
    let full = app["fasta_available"] == true;
    let key = serde_json::json!({"schema":SCHEMA,"schema_version":1,"baseline":m.baseline,"variants":m.variants});
    if m.schema != SCHEMA
        || m.schema_version != 1
        || m.variants.len() > 4
        || m.objects.len() > 50_000
        || m.mode != if full { "full" } else { "light" }
        || m.generation != sha256_bytes(&serde_json::to_vec(&key)?)
        || seal["generation"] != m.generation
        || m.baseline["assembly_sha256"] != app["q4_artifact_sha256"]
        || !m.baseline["final_path_sha256"]
            .as_str()
            .is_some_and(is_hash)
        || sha256_file(&regular_under(root, "metadata/grt_final_path.json")?)?
            != m.baseline_app_path
    {
        bail!("project generation, mode or LGZ identity mismatch");
    }
    let omitted: HashSet<String> = m.omitted_sequences.iter().cloned().collect();
    let declared: HashSet<String> = m
        .variants
        .values()
        .flat_map(|v| v.accepted_sequence_objects.iter().cloned())
        .collect();
    // Full packages must supply all refinement sequence objects inline.
    // Light packages accept both self-contained (omitted == ∅) and legacy (omitted == declared).
    let omitted_valid = if full {
        omitted.is_empty()
    } else {
        omitted.is_empty() || omitted == declared
    };
    if !omitted_valid || omitted.len() != m.omitted_sequences.len() {
        bail!("unexpected omitted project sequences");
    }
    let (scratch, supplied) = stage_objects(root, &m.objects, &omitted, cancel)?;
    let mut used = HashSet::new();
    let mut effects = BTreeMap::new();
    let ix = Index {
        schema: "cgat.project-auto-refinement-patch".into(),
        schema_version: 1,
        baseline: m.baseline,
        baseline_app_path: m.baseline_app_path,
        variants: m.variants,
    };
    if !ix.variants.is_empty() {
        let raw = ix.baseline["final_path_sha256"].as_str().unwrap();
        let base = json_at(&obj(scratch.path(), &ix.baseline_app_path)?)?;
        if &base != final_path {
            bail!("package and tool LGZ paths differ");
        }
        verify_baseline_projection(json_at(&obj(scratch.path(), raw)?)?, &base)?;
        used.extend([ix.baseline_app_path.clone(), raw.to_string()]);
        for (tool, v) in &ix.variants {
            if cancel() {
                bail!("import cancelled");
            }
            let view = tempfile::tempdir_in(scratch.path())?;
            effects.insert(
                tool.clone(),
                validate_version(
                    &ix,
                    tool,
                    v,
                    scratch.path(),
                    view.path(),
                    &mut used,
                    &omitted,
                )?,
            );
        }
    }
    if supplied != used {
        bail!("unexpected or missing project version objects");
    }
    let baseline_record = serde_json::to_string(
        &serde_json::json!({"identity":ix.baseline,"app_path":ix.baseline_app_path}),
    )?;
    Ok(ProjectVersions {
        scratch,
        used,
        versions: ix.variants,
        generation: m.generation,
        references,
        baseline_record,
        effects,
        v2_descriptor: None,
    })
}

fn validate_project_versions_v2<C: FnMut() -> bool>(
    root: &Path,
    app: &Value,
    seal: &Value,
    final_path: &Value,
    raw: Value,
    cancel: &mut C,
) -> Result<ProjectVersions> {
    if seal.get("schema_version").and_then(Value::as_u64) != Some(2)
        || app["workflow"].as_str() != Some("gpm_grt_app_project_v2")
    {
        bail!("project delivery v2 workflow or seal mismatch");
    }
    let m: ManifestV2 = serde_json::from_value(raw)?;
    if m.backbone_entry.as_ref() != app.get("backbone_entry")
        || m.backbone_mode.as_deref() != app["backbone_mode"].as_str()
        || m.reference_mode.as_deref() != app["reference_mode"].as_str()
    {
        bail!("project index v2 backbone origin differs from App manifest");
    }
    let references = verify_reference_sources(root, app, m.reference_sources_sha256.as_deref())?;
    let full = app["fasta_available"] == true;
    let desc = &m.descriptor;
    let computed_gen = crate::refinement_policy::generation_id(desc)?;
    let baseline_app_path = desc["baseline_app_path"]
        .as_str()
        .filter(|s| is_hash(s))
        .context("project delivery v2 missing baseline_app_path")?
        .to_owned();
    let server_sha = desc["baseline"]["final_path_sha256"]
        .as_str()
        .filter(|s| is_hash(s))
        .context("project delivery v2 missing baseline.final_path_sha256")?
        .to_owned();
    if m.schema != SCHEMA
        || m.schema_version != 2
        || m.objects.len() > 50_000
        || m.mode != if full { "full" } else { "light" }
        || m.generation != computed_gen
        || seal["generation"] != m.generation
        || desc["baseline"]["assembly_sha256"] != app["q4_artifact_sha256"]
        || !desc["baseline"]["final_path_file_sha256"]
            .as_str()
            .is_some_and(is_hash)
        || sha256_file(&regular_under(root, "metadata/grt_final_path.json")?)? != baseline_app_path
    {
        bail!("project delivery v2 generation, mode or LGZ identity mismatch");
    }
    // Verify Mode A vs Mode B/C origin binding strictly against the App manifest.
    let origin = &desc["origin"];
    if app["backbone_mode"].as_str() == Some("user_supplied") {
        if origin["backbone_mode"] != "user_supplied"
            || origin["reference_mode"] != app["reference_mode"]
            || origin["backbone_entry"] != app["backbone_entry"]
        {
            bail!("project delivery v2 user-backbone origin differs from App manifest");
        }
    } else if origin["mode"] != "A" || origin["backbone_mode"] != "reference_guided" {
        bail!("project delivery v2 Mode B/C origin cannot bind to a Mode A App manifest");
    }

    let gap_variants: BTreeMap<String, Version> =
        serde_json::from_value(desc["gap_variants"].clone())
            .context("invalid project delivery v2 gap_variants")?;
    if gap_variants.len() > 4 {
        bail!("too many project delivery v2 gap variants");
    }
    let tel_map = desc["tel_versions"]
        .as_object()
        .context("invalid project delivery v2 tel_versions")?;

    let mut declared_seqs = HashSet::new();
    for v in gap_variants.values() {
        for sha in &v.accepted_sequence_objects {
            if !is_hash(sha) {
                bail!("invalid gap sequence digest in project delivery v2");
            }
            declared_seqs.insert(sha.clone());
        }
    }
    for tv in tel_map.values() {
        for s in tv["accepted_sequence_objects"]
            .as_array()
            .context("tel version missing accepted_sequence_objects")?
        {
            let sha = s
                .as_str()
                .filter(|h| is_hash(h))
                .context("invalid tel sequence digest in project delivery v2")?;
            declared_seqs.insert(sha.to_owned());
        }
    }
    let omitted: HashSet<String> = m.omitted_sequences.iter().cloned().collect();
    // Full packages must supply all refinement sequence objects inline.
    // Light packages accept both self-contained (omitted == ∅) and legacy (omitted == declared_seqs).
    let omitted_valid = if full {
        omitted.is_empty()
    } else {
        omitted.is_empty() || omitted == declared_seqs
    };
    if !omitted_valid || omitted.len() != m.omitted_sequences.len() {
        bail!("unexpected omitted project v2 sequences");
    }

    let (scratch, supplied) = stage_objects(root, &m.objects, &omitted, cancel)?;
    let mut used = HashSet::new();
    let mut required_meta = HashSet::new();
    let mut effects = BTreeMap::new();
    let v1_baseline = serde_json::json!({
        "final_path_sha256": desc["baseline"]["final_path_sha256"],
        "assembly_sha256": desc["baseline"]["assembly_sha256"],
    });
    let compat_idx = Index {
        schema: "cgat.project-auto-refinement-patch".into(),
        schema_version: 1,
        baseline: v1_baseline.clone(),
        baseline_app_path: baseline_app_path.clone(),
        variants: gap_variants.clone(),
    };
    if !(gap_variants.is_empty() && tel_map.is_empty() && m.objects.is_empty()) {
        let base = json_at(&obj(scratch.path(), &baseline_app_path)?)?;
        if &base != final_path {
            bail!("package and tool LGZ paths differ");
        }
        verify_baseline_projection(json_at(&obj(scratch.path(), &server_sha)?)?, &base)?;
        used.extend([baseline_app_path.clone(), server_sha.clone()]);
        required_meta.extend([baseline_app_path.clone(), server_sha.clone()]);
        for (tool, v) in &gap_variants {
            if cancel() {
                bail!("import cancelled");
            }
            let view = tempfile::tempdir_in(scratch.path())?;
            let before = used.clone();
            effects.insert(
                tool.clone(),
                validate_version(
                    &compat_idx,
                    tool,
                    v,
                    scratch.path(),
                    view.path(),
                    &mut used,
                    &omitted,
                )?,
            );
            for u in &used {
                if !before.contains(u) && !v.accepted_sequence_objects.contains(u) {
                    required_meta.insert(u.clone());
                }
            }
        }
        for (vsha, tv) in tel_map {
            if cancel() {
                bail!("import cancelled");
            }
            validate_tel_version(
                vsha,
                tv,
                scratch.path(),
                &mut used,
                &mut required_meta,
                &omitted,
            )?;
        }
        if !required_meta.is_disjoint(&declared_seqs) {
            bail!(
                "role collision between sequence object and required metadata in project delivery v2"
            );
        }
    }
    if supplied != used {
        bail!("unexpected or missing project v2 version objects");
    }
    let baseline_record = serde_json::to_string(
        &serde_json::json!({"identity": v1_baseline, "app_path": baseline_app_path}),
    )?;
    Ok(ProjectVersions {
        scratch,
        used,
        versions: gap_variants,
        generation: m.generation,
        references,
        baseline_record,
        effects,
        v2_descriptor: Some(m.descriptor),
    })
}

pub(in crate::grt_package) fn retain_package_versions(
    tx: &Transaction<'_>,
    versions: &ProjectVersions,
) -> Result<()> {
    tx.execute("INSERT INTO package_delivery_identity(package_id,generation,reference_sources_json) VALUES(1,?1,?2)",params![versions.generation,serde_json::to_string(&versions.references)?])?;
    retain_objects(tx, versions.scratch.path(), &versions.used)?;
    for (tool, v) in &versions.versions {
        tx.execute("INSERT INTO package_auto_version(package_id,tool,light_manifest,descriptor_json,baseline_json,effect_json) VALUES(1,?1,?2,?3,?4,?5)",
            params![tool, v.light_manifest,serde_json::to_string(v)?,versions.baseline_record,serde_json::to_string(&versions.effects[tool])?])?;
    }
    if let Some(ref desc) = versions.v2_descriptor {
        crate::refinement_election::persist_auto_generation_v2(
            tx,
            &versions.generation,
            desc,
            versions.scratch.path(),
        )?;
        tx.execute(
            "INSERT INTO package_ref_generation(package_id, generation) VALUES(1, ?1)",
            params![versions.generation],
        )?;
    }
    Ok(())
}
