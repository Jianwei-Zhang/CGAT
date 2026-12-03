//! Add validated, immutable tool versions to one existing project. Never update the edit overlay.
use super::*;
use rusqlite::{DatabaseName, TransactionBehavior};
use std::io::{Read, Write};
use zip::ZipArchive;

const INDEX: &str = "auto_refinement.json";
const LIGHT_MANIFEST: &str = "metadata/refinement/manifest.json";
const MAX_OBJECT: u64 = 512 * 1024 * 1024;
const MAX_TOTAL: u64 = 8 * 1024 * 1024 * 1024;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Index {
    schema: String,
    schema_version: u32,
    baseline: Value,
    baseline_app_path: String,
    variants: BTreeMap<String, Version>,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Version {
    run_id: String,
    light_manifest: String,
    accepted_sequence_objects: Vec<String>,
}

fn is_hash(s: &str) -> bool {
    s.len() == 64
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}
fn obj(root: &Path, sha: &str) -> Result<PathBuf> {
    if !is_hash(sha) {
        bail!("invalid automatic patch object digest");
    }
    let p = root.join(sha);
    if !p.is_file() {
        bail!("missing automatic patch object {sha}");
    }
    Ok(p)
}
fn json_at(p: &Path) -> Result<Value> {
    Ok(serde_json::from_reader(std::io::BufReader::new(
        fs::File::open(p)?,
    ))?)
}
fn check_name(name: &str) -> Result<()> {
    validate_relpath(name, "automatic version member")?;
    for p in name.split('/') {
        let device = p.split('.').next().unwrap_or("").to_ascii_uppercase();
        if p.is_empty()
            || matches!(p, "." | "..")
            || p.ends_with(['.', ' '])
            || p.chars().any(|c| c.is_control() || "<>:\"|?*".contains(c))
            || matches!(
                device.as_str(),
                "CON" | "AUX" | "NUL" | "PRN" | "CONIN$" | "CONOUT$"
            )
            || device
                .strip_prefix("COM")
                .or_else(|| device.strip_prefix("LPT"))
                .is_some_and(|s| s.chars().count() == 1 && "123456789¹²³".contains(s))
        {
            bail!("invalid automatic version file name");
        }
    }
    Ok(())
}
// Only the display fields listed in lgz_app_package.project_final_path differ.
// Comparing the two paths ties the App project identity to the very Server
// baseline hash referenced by each tool's independently validated manifest.
fn verify_baseline_projection(mut server: Value, app: &Value) -> Result<()> {
    let mut projected = app.clone();
    for key in ["workflow", "schema_version", "q4_relpath"] {
        if server.get(key).is_none() || projected.get(key).is_none() {
            bail!("missing baseline path metadata");
        }
        server[key] = projected[key].clone();
    }
    for chr in server["chromosomes"]
        .as_array_mut()
        .context("missing baseline chromosomes")?
    {
        chr.as_object_mut()
            .context("invalid original chromosome")?
            .remove("display_evidence");
        for segment in chr["segments"]
            .as_array_mut()
            .context("missing baseline segments")?
        {
            let fields = segment
                .as_object_mut()
                .context("invalid baseline segment")?;
            for key in [
                "eventId",
                "evidence_ids",
                "evidenceIds",
                "source_card_key",
                "sourceCardKey",
            ] {
                fields.remove(key);
            }
        }
    }
    for chr in projected["chromosomes"]
        .as_array_mut()
        .context("missing projected chromosomes")?
    {
        chr.as_object_mut()
            .context("invalid projected chromosome")?
            .remove("display_evidence");
    }
    if server != projected {
        bail!("automatic patch Server and App baseline paths differ");
    }
    Ok(())
}
fn base_matches(conn: &Connection, project: i64, index: &Index, app_base: &Value) -> Result<()> {
    let (sha, raw): (String,String) = conn.query_row("SELECT q4_artifact_sha256,final_path_json FROM grt_package WHERE id=1 AND EXISTS(SELECT 1 FROM project WHERE id=?1)", [project], |r| Ok((r.get(0)?,r.get(1)?)))?;
    let saved: Value = serde_json::from_str(&raw)?;
    if saved["schema"] == "cgat.refined-final-path"
        || saved.get("baseline").is_some_and(|v| v.is_object()) && saved.get("tool").is_some()
    {
        if saved["baseline"] != index.baseline
            || backbone_entry::ORIGIN
                .iter()
                .any(|k| saved["backbone_admission"].get(*k) != app_base.get(*k))
        {
            bail!("automatic patch belongs to a different LGZ baseline");
        }
    } else if &saved != app_base || index.baseline["assembly_sha256"].as_str() != Some(&sha) {
        bail!("automatic patch does not match the imported LGZ Final Path and FASTA");
    }
    Ok(())
}
fn read_objects(zip: &mut ZipArchive<fs::File>, objects: &Path) -> Result<HashSet<String>> {
    let mut seen = HashSet::new();
    let mut total = 0u64;
    let mut count_index = 0;
    for n in 0..zip.len() {
        let mut f = zip.by_index(n)?;
        let mode = f.unix_mode().unwrap_or(0) & 0o170000;
        if !matches!(mode, 0 | 0o100000) || f.is_dir() {
            bail!("unexpected non-file in automatic patch");
        }
        if f.name() == INDEX {
            count_index += 1;
            continue;
        }
        let sha = f
            .name()
            .strip_prefix("objects/")
            .filter(|s| is_hash(s))
            .context("unexpected automatic patch member")?
            .to_owned();
        if !seen.insert(sha.clone()) {
            bail!("duplicate automatic patch member");
        }
        let size = f.size();
        total = total
            .checked_add(size)
            .context("oversize automatic patch")?;
        if size > MAX_OBJECT || total > MAX_TOTAL {
            bail!("automatic patch exceeds import limits");
        }
        let mut out = fs::File::create_new(objects.join(&sha))?;
        let mut hash = Sha256::new();
        let mut reader = (&mut f).take(size + 1);
        let mut block = [0u8; 65536];
        let mut len = 0;
        loop {
            let n = reader.read(&mut block)?;
            if n == 0 {
                break;
            }
            hash.update(&block[..n]);
            out.write_all(&block[..n])?;
            len += n as u64;
        }
        if len != size || format!("{:x}", hash.finalize()) != sha {
            bail!("automatic patch member length or digest mismatch");
        }
    }
    if count_index != 1 {
        bail!("duplicate automatic patch manifest");
    }
    Ok(seen)
}
fn validate_version(
    index: &Index,
    tool: &str,
    v: &Version,
    objects: &Path,
    view: &Path,
    used: &mut HashSet<String>,
    omitted: &HashSet<String>,
) -> Result<AutoRefinementEffect> {
    if !matches!(tool, "degap" | "tgsgapcloser" | "quartet" | "lrgapcloser") {
        bail!("unknown automatic tool");
    }
    let mp = obj(objects, &v.light_manifest)?;
    let m = json_at(&mp)?;
    if m["package_mode"] != "light"
        || m["tool"] != tool
        || m["run_id"] != v.run_id
        || m["baseline"] != index.baseline
    {
        bail!("automatic patch tool identity or baseline mismatch");
    }
    let mut names = HashSet::from([LIGHT_MANIFEST.to_owned()]);
    let files = m["files"]
        .as_object()
        .context("missing Light file inventory")?;
    for (name, hash) in files {
        check_name(name)?;
        let low = name.to_ascii_lowercase();
        if low.starts_with("project_versions/")
            || !names.insert(low.clone())
            || [
                ".fa",
                ".fasta",
                ".fna",
                ".fq",
                ".fastq",
                ".fa.gz",
                ".fasta.gz",
                ".fna.gz",
                ".fq.gz",
                ".fastq.gz",
            ]
            .iter()
            .any(|s| low.ends_with(s))
        {
            bail!("non-Light or repeated member in automatic version");
        }
        let sha = hash
            .as_str()
            .context("invalid automatic version file digest")?;
        let src = obj(objects, sha)?;
        let dst = view.join(name);
        fs::create_dir_all(dst.parent().unwrap())?;
        fs::hard_link(src, &dst)?;
        used.insert(sha.to_owned());
    }
    fs::hard_link(mp, view.join(LIGHT_MANIFEST))?;
    used.insert(v.light_manifest.clone());
    let allowed = format!("refinement:{tool}");
    let mut sources: BTreeMap<String, BTreeMap<String, usize>> = BTreeMap::new();
    for row in m["sources"]
        .as_array()
        .context("invalid automatic source catalog")?
    {
        if row["origin"] == "lgz" {
            continue;
        }
        if row["origin"] != allowed {
            bail!("unexpected automatic source origin");
        }
        let sha = row["fasta_sha256"]
            .as_str()
            .context("missing accepted FASTA digest")?;
        let name = row["contig"]
            .as_str()
            .context("missing accepted contig identity")?;
        let length = usize::try_from(
            row["length"]
                .as_u64()
                .context("invalid accepted contig length")?,
        )?;
        if sources
            .entry(sha.into())
            .or_default()
            .insert(name.into(), length)
            .is_some()
        {
            bail!("duplicate accepted contig");
        }
    }
    if sources.keys().ne(v.accepted_sequence_objects.iter()) {
        bail!("automatic patch sequence set differs from accepted sources");
    }
    let gap_runs = gap_sources::GapRuns::load(view, &m)?;
    for (sha, expected) in sources {
        if !is_hash(&sha) {
            bail!("invalid accepted sequence digest");
        }
        if omitted.contains(&sha) {
            continue;
        }
        let records = read_fasta(&obj(objects, &sha)?, "automatic patch sources", false)?;
        if records.len() != expected.len()
            || records
                .iter()
                .any(|(n, s)| expected.get(n) != Some(&s.len()))
        {
            bail!("automatic patch source sequences do not match the tool catalog");
        }
        for (name, seq) in &records {
            gap_runs.verify(&sha, name, seq)?;
        }
        used.insert(sha);
    }
    let validated =
        validate_grt_delivery_package_with_progress_and_cancel(view, &mut |_, _| {}, &mut || {
            false
        })?;
    let base = json_at(&obj(objects, &index.baseline_app_path)?)?;
    for key in backbone_entry::ORIGIN {
        if validated.final_path["backbone_admission"].get(key) != base.get(key) {
            bail!("automatic variant and baseline have different backbone origins");
        }
    }
    validated
        .auto_effect
        .context("automatic version lacks verified per-tool outcome evidence")
}

fn retain_objects(
    tx: &Transaction<'_>,
    objects: &Path,
    used: &HashSet<String>,
) -> Result<HashSet<String>> {
    let mut fresh = HashSet::new();
    for sha in used {
        let path = obj(objects, sha)?;
        let size = i64::try_from(fs::metadata(&path)?.len())?;
        let inserted = tx.execute("INSERT INTO project_auto_version_object(sha256,content) VALUES(?1,zeroblob(?2)) ON CONFLICT(sha256) DO NOTHING",params![sha,size])?;
        let id = tx.query_row(
            "SELECT rowid FROM project_auto_version_object WHERE sha256=?1",
            [sha],
            |r| r.get(0),
        )?;
        let mut blob = tx.blob_open(
            DatabaseName::Main,
            "project_auto_version_object",
            "content",
            id,
            inserted == 0,
        )?;
        if inserted != 0 {
            fresh.insert(sha.clone());
            if std::io::copy(&mut fs::File::open(path)?, &mut blob)? != size as u64 {
                bail!("incomplete version object");
            }
        } else {
            let mut h = Sha256::new();
            std::io::copy(&mut blob, &mut h)?;
            if format!("{:x}", h.finalize()) != *sha {
                bail!("stored automatic object has changed");
            }
        }
    }
    Ok(fresh)
}

fn verify_tel_patch_fasta(path: &Path, expected: &BTreeMap<String, (usize, String)>) -> Result<()> {
    use std::io::{BufRead, BufReader};
    let mut reader = BufReader::new(fs::File::open(path)?);
    let mut seen: BTreeMap<String, (usize, String)> = BTreeMap::new();
    let mut name: Option<String> = None;
    let mut len = 0usize;
    let mut hash = Sha256::new();
    let mut line = Vec::new();
    loop {
        line.clear();
        let n = reader.read_until(b'\n', &mut line)?;
        if n == 0 {
            break;
        }
        while matches!(line.last(), Some(b'\n' | b'\r')) {
            line.pop();
        }
        if let Some(rest) = line.strip_prefix(b">") {
            if let Some(prev) = name.take() {
                seen.insert(prev, (len, format!("{:x}", hash.finalize_reset())));
            }
            let header = std::str::from_utf8(rest)?.trim().to_owned();
            if header.is_empty() || seen.contains_key(&header) {
                bail!("empty or duplicate telomere patch FASTA record");
            }
            name = Some(header);
            len = 0;
        } else {
            if name.is_none() {
                bail!("sequence before header in telomere patch FASTA");
            }
            if !line
                .iter()
                .all(|b| b"ACGTRYSWKMBDHVNacgtryswkmbdhvn".contains(b))
            {
                bail!("invalid DNA base in telomere patch FASTA");
            }
            len = len
                .checked_add(line.len())
                .context("telomere patch length overflow")?;
            hash.update(&line);
        }
    }
    if let Some(prev) = name.take() {
        seen.insert(prev, (len, format!("{:x}", hash.finalize())));
    }
    if &seen != expected {
        bail!("telomere patch FASTA records disagree with declared additions");
    }
    Ok(())
}

pub(super) fn validate_tel_version(
    vsha: &str,
    tv: &Value,
    objects: &Path,
    used: &mut HashSet<String>,
    required_meta: &mut HashSet<String>,
    omitted: &HashSet<String>,
) -> Result<()> {
    if !is_hash(vsha) {
        bail!("invalid telomere version digest");
    }
    let tool = tv["tool"]
        .as_str()
        .context("telomere version missing tool")?;
    if !matches!(tool, "degap" | "teloclip" | "telocomp") {
        bail!("unknown canonical telomere tool: {tool}");
    }
    let ver_sha = tv["version_object"]
        .as_str()
        .filter(|s| is_hash(s))
        .context("invalid telomere version_object digest")?;
    let cert_sha = tv["anchor_certificate"]
        .as_str()
        .filter(|s| is_hash(s))
        .context("invalid telomere anchor_certificate digest")?;
    let rows_sha = tv["candidate_rows"]
        .as_str()
        .filter(|s| is_hash(s))
        .context("invalid telomere candidate_rows digest")?;
    if omitted.contains(ver_sha) || omitted.contains(cert_sha) || omitted.contains(rows_sha) {
        bail!("role collision between omitted sequence and required telomere metadata");
    }
    let vobj = json_at(&obj(objects, ver_sha)?)?;
    let cert = json_at(&obj(objects, cert_sha)?)?;
    let rows = json_at(&obj(objects, rows_sha)?)?;
    if vobj["schema"] != "cgat.telomere-auto-version.v1"
        || cert["schema"] != "cgat.telomere-anchor-certificate.v1"
        || rows["schema"] != "cgat.telomere-candidate-rows.v1"
        || vobj["tool"] != tool
        || rows["tool"] != tool
        || vobj["original_key"] != tv["original_key"]
        || rows["original_key"] != tv["original_key"]
        || vobj["batch"] != tv["batch"]
        || rows["batch"] != tv["batch"]
        || vobj["attempt"] != tv["attempt"]
        || rows["attempt"] != tv["attempt"]
        || vobj["rule_set_sha256"] != tv["rule_set_sha256"]
        || rows["rule_set_sha256"] != tv["rule_set_sha256"]
    {
        bail!("inconsistent portable telomere version objects");
    }
    used.extend([ver_sha.to_owned(), cert_sha.to_owned(), rows_sha.to_owned()]);
    required_meta.extend([ver_sha.to_owned(), cert_sha.to_owned(), rows_sha.to_owned()]);

    let mut by_fasta: BTreeMap<String, BTreeMap<String, (usize, String)>> = BTreeMap::new();
    for add in vobj["additions"]
        .as_array()
        .context("telomere version_object missing additions list")?
    {
        let rec_id = add["record_id"]
            .as_str()
            .filter(|s| !s.is_empty())
            .context("telomere addition missing record_id")?;
        let length = usize::try_from(
            add["length"]
                .as_u64()
                .filter(|&n| n > 0)
                .context("telomere addition requires positive length")?,
        )?;
        let dna_sha = add["dna_sha256"]
            .as_str()
            .filter(|s| is_hash(s))
            .context("invalid telomere dna_sha256")?;
        let fa_sha = add["fasta_object_sha256"]
            .as_str()
            .filter(|s| is_hash(s))
            .context("invalid telomere fasta_object_sha256")?;
        if !matches!(
            add["operation"].as_str(),
            Some("prepend_tel" | "append_tel")
        ) || !matches!(add["side"].as_str(), Some("L" | "R"))
        {
            bail!("invalid telomere addition operation or side");
        }
        if by_fasta
            .entry(fa_sha.to_owned())
            .or_default()
            .insert(rec_id.to_owned(), (length, dna_sha.to_owned()))
            .is_some()
        {
            bail!("duplicate telomere addition record_id");
        }
    }
    let declared: Vec<String> = tv["accepted_sequence_objects"]
        .as_array()
        .context("telomere version missing accepted_sequence_objects")?
        .iter()
        .map(|v| {
            v.as_str()
                .filter(|s| is_hash(s))
                .map(str::to_owned)
                .context("invalid telomere sequence object digest")
        })
        .collect::<Result<_>>()?;
    if by_fasta.keys().ne(declared.iter()) {
        bail!("telomere accepted_sequence_objects disagree with additions");
    }
    for (fa_sha, expected_recs) in by_fasta {
        if omitted.contains(&fa_sha) {
            continue;
        }
        verify_tel_patch_fasta(&obj(objects, &fa_sha)?, &expected_recs)?;
        used.insert(fa_sha);
    }
    Ok(())
}

fn base_matches_v2(
    conn: &Connection,
    project: i64,
    descriptor: &Value,
    app_base: &Value,
) -> Result<()> {
    let (sha, raw, schema_ver): (String, String, String) = conn.query_row(
        "SELECT q4_artifact_sha256, final_path_json, schema_version
         FROM grt_package
         WHERE id=1 AND EXISTS(SELECT 1 FROM project WHERE id=?1)",
        [project],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )?;
    let saved: Value = serde_json::from_str(&raw)?;
    let v1_baseline = serde_json::json!({
        "final_path_sha256": descriptor["baseline"]["final_path_sha256"],
        "assembly_sha256": descriptor["baseline"]["assembly_sha256"],
    });
    if saved["schema"] == "cgat.refined-final-path"
        || saved.get("baseline").is_some_and(|v| v.is_object()) && saved.get("tool").is_some()
    {
        if saved["baseline"] != v1_baseline
            || backbone_entry::ORIGIN
                .iter()
                .any(|k| saved["backbone_admission"].get(*k) != app_base.get(*k))
        {
            bail!("automatic patch v2 belongs to a different LGZ baseline");
        }
    } else if &saved != app_base || descriptor["baseline"]["assembly_sha256"].as_str() != Some(&sha)
    {
        bail!("automatic patch v2 does not match the imported LGZ Final Path and FASTA");
    }
    // Check Mode A vs Mode B/C origin binding strictly.
    let origin = &descriptor["origin"];
    let is_backbone = matches!(schema_ver.as_str(), "6" | "7");
    if is_backbone {
        if origin["backbone_mode"] != "user_supplied"
            || origin["reference_mode"] != saved["reference_mode"]
            || origin["backbone_entry"] != saved["backbone_entry"]
        {
            bail!("automatic patch v2 user-backbone origin does not match this project");
        }
    } else if origin["mode"] != "A" || origin["backbone_mode"] != "reference_guided" {
        bail!("automatic patch v2 Mode B/C origin cannot be imported into a Mode A project");
    }
    Ok(())
}

/// None means this is not the automatic protocol; let the manual/legacy reader validate it.
pub fn import_auto_patch_if_recognized(
    workspace: &Path,
    project: i64,
    file: &Path,
) -> Result<Option<Value>> {
    let mut zip = ZipArchive::new(fs::File::open(file)?)?;
    // Recognize historical Server v1 telomere collections cleanly so they are never misrouted.
    if zip.file_names().any(|n| n == "manifest.json")
        && !zip.file_names().any(|n| n == INDEX)
        && let Ok(entry) = zip.by_name("manifest.json")
        && entry.size() <= 1024 * 1024
        && let Ok(doc) = serde_json::from_reader::<_, Value>(entry.take(1024 * 1024 + 1))
        && doc.get("schema").and_then(Value::as_str) == Some("cgat.telomere-server-delivery.v1")
    {
        bail!(
            "Historical Server telomere collection (cgat.telomere-server-delivery.v1) cannot be applied directly to an App project; convert it on the matching Server workspace into a unified v2 automatic patch (<prefix>.auto.patch.zip) first."
        );
    }
    if !zip.file_names().any(|n| n == INDEX) {
        return Ok(None);
    }
    if zip.len() > 50_000 {
        bail!("too many automatic patch members");
    }
    let raw_index: Value = {
        let entry = zip.by_name(INDEX)?;
        if entry.size() > 16 * 1024 * 1024 {
            bail!("oversize automatic patch manifest");
        }
        serde_json::from_reader(entry.take(16 * 1024 * 1024 + 1))?
    };
    if raw_index.get("schema").and_then(Value::as_str) != Some("cgat.project-auto-refinement-patch")
    {
        bail!("invalid automatic refinement patch schema");
    }
    match raw_index.get("schema_version").and_then(Value::as_u64) {
        Some(1) => import_auto_patch_v1(workspace, project, &mut zip, raw_index),
        Some(2) => import_auto_patch_v2(workspace, project, &mut zip, raw_index),
        other => bail!("unsupported automatic refinement patch schema_version: {other:?}"),
    }
}

fn import_auto_patch_v1(
    workspace: &Path,
    project: i64,
    zip: &mut ZipArchive<fs::File>,
    raw_index: Value,
) -> Result<Option<Value>> {
    let index: Index = serde_json::from_value(raw_index)?;
    if index.schema != "cgat.project-auto-refinement-patch"
        || index.schema_version != 1
        || index.variants.is_empty()
        || index.variants.len() > 4
        || !["assembly_sha256", "final_path_sha256"]
            .iter()
            .all(|k| index.baseline[*k].as_str().is_some_and(is_hash))
    {
        bail!("invalid automatic refinement patch");
    }
    let db = workspace.join("project.sqlite");
    if !db.is_file() {
        bail!("automatic patch needs an existing project");
    }
    let tmp = tempfile::tempdir()?;
    let objects = tmp.path().join("objects");
    fs::create_dir(&objects)?;
    let supplied = read_objects(zip, &objects)?;
    let base = json_at(&obj(&objects, &index.baseline_app_path)?)?;
    let server_sha = index.baseline["final_path_sha256"]
        .as_str()
        .context("missing baseline identity")?;
    verify_baseline_projection(json_at(&obj(&objects, server_sha)?)?, &base)?;
    {
        let reader = Connection::open_with_flags(&db, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)?;
        base_matches(&reader, project, &index, &base)?;
    }
    let mut used = HashSet::from([index.baseline_app_path.clone(), server_sha.to_owned()]);
    let mut effects = BTreeMap::new();
    for (tool, v) in &index.variants {
        let view = tempfile::tempdir_in(tmp.path())?;
        effects.insert(
            tool,
            validate_version(
                &index,
                tool,
                v,
                &objects,
                view.path(),
                &mut used,
                &HashSet::new(),
            )?,
        );
    }
    if supplied != used {
        bail!("automatic patch contains unreferenced or missing data");
    }
    let mut conn = open_workspace_db(&db)?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    base_matches(&tx, project, &index, &base)?;
    let fresh = retain_objects(&tx, &objects, &used)?;
    let new_sequence_objects = index
        .variants
        .values()
        .flat_map(|v| &v.accepted_sequence_objects)
        .filter(|h| fresh.contains(*h))
        .collect::<HashSet<_>>()
        .len();
    let mut added = Vec::new();
    for (tool, v) in &index.variants {
        let descriptor = serde_json::to_string(v)?;
        let base_record = serde_json::to_string(
            &serde_json::json!({"identity":index.baseline,"app_path":index.baseline_app_path}),
        )?;
        let effect = serde_json::to_string(&effects[tool])?;
        let n=tx.execute("INSERT INTO project_auto_version(project_id,tool,light_manifest,descriptor_json,baseline_json,effect_json) VALUES(?1,?2,?3,?4,?5,?6) ON CONFLICT(project_id,tool,light_manifest) DO NOTHING",params![project,tool,v.light_manifest,descriptor,base_record,effect])?;
        if n!=0 { added.push(tool); }
        else if !tx.query_row("SELECT descriptor_json=?4 AND baseline_json=?5 AND effect_json=?6 FROM project_auto_version WHERE project_id=?1 AND tool=?2 AND light_manifest=?3",params![project,tool,v.light_manifest,descriptor,base_record,effect],|r|r.get::<_,bool>(0))? { bail!("existing automatic version has a different identity"); }
    }
    let applied = gap_adoption::adopt(&tx, project, &index.variants)?;
    tx.commit()?;
    Ok(Some(
        serde_json::json!({"kind":"automatic", "schemaVersion":1, "addedTools":added,"versions":index.variants.len(),"applied":applied,"sequenceObjectsAdded":new_sequence_objects,"duplicate":added.is_empty() && applied==0 && new_sequence_objects==0}),
    ))
}

fn import_auto_patch_v2(
    workspace: &Path,
    project: i64,
    zip: &mut ZipArchive<fs::File>,
    raw_index: Value,
) -> Result<Option<Value>> {
    let gen_sha = raw_index["generation"]
        .as_str()
        .filter(|s| is_hash(s))
        .context("invalid automatic patch v2 generation")?
        .to_owned();
    let descriptor = raw_index
        .get("descriptor")
        .filter(|v| v.is_object())
        .context("missing automatic patch v2 descriptor")?;
    if crate::refinement_policy::generation_id(descriptor)? != gen_sha {
        bail!("automatic patch v2 generation digest disagrees with canonical descriptor");
    }
    let baseline_app_path = descriptor["baseline_app_path"]
        .as_str()
        .filter(|s| is_hash(s))
        .context("invalid baseline_app_path in v2 descriptor")?
        .to_owned();
    let server_sha = descriptor["baseline"]["final_path_sha256"]
        .as_str()
        .filter(|s| is_hash(s))
        .context("invalid baseline.final_path_sha256 in v2 descriptor")?
        .to_owned();
    if !descriptor["baseline"]["assembly_sha256"]
        .as_str()
        .is_some_and(is_hash)
    {
        bail!("invalid baseline.assembly_sha256 in v2 descriptor");
    }
    let db = workspace.join("project.sqlite");
    if !db.is_file() {
        bail!("automatic patch needs an existing project");
    }
    let tmp = tempfile::tempdir()?;
    let objects = tmp.path().join("objects");
    fs::create_dir(&objects)?;
    let supplied = read_objects(zip, &objects)?;
    let base = json_at(&obj(&objects, &baseline_app_path)?)?;
    verify_baseline_projection(json_at(&obj(&objects, &server_sha)?)?, &base)?;
    {
        let reader = Connection::open_with_flags(&db, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)?;
        base_matches_v2(&reader, project, descriptor, &base)?;
    }

    let gap_variants: BTreeMap<String, Version> =
        serde_json::from_value(descriptor["gap_variants"].clone())
            .context("invalid v2 gap_variants")?;
    let v1_baseline = serde_json::json!({
        "final_path_sha256": descriptor["baseline"]["final_path_sha256"],
        "assembly_sha256": descriptor["baseline"]["assembly_sha256"],
    });
    let compat_idx = Index {
        schema: "cgat.project-auto-refinement-patch".into(),
        schema_version: 1,
        baseline: v1_baseline.clone(),
        baseline_app_path: baseline_app_path.clone(),
        variants: gap_variants.clone(),
    };
    let mut used = HashSet::from([baseline_app_path.clone(), server_sha.clone()]);
    let mut required_meta = used.clone();
    let mut declared_seqs = HashSet::new();
    let mut effects = BTreeMap::new();
    for (tool, v) in &gap_variants {
        let view = tempfile::tempdir_in(tmp.path())?;
        let mut before = used.clone();
        effects.insert(
            tool.clone(),
            validate_version(
                &compat_idx,
                tool,
                v,
                &objects,
                view.path(),
                &mut used,
                &HashSet::new(),
            )?,
        );
        for s in &v.accepted_sequence_objects {
            declared_seqs.insert(s.clone());
        }
        // Any newly used object that is not an accepted sequence object is required metadata.
        for u in &used {
            if !before.contains(u) && !v.accepted_sequence_objects.contains(u) {
                required_meta.insert(u.clone());
            }
        }
        before.clear();
    }
    let tel_map = descriptor["tel_versions"]
        .as_object()
        .context("invalid v2 tel_versions")?;
    let mut tel_tools = Vec::new();
    for (vsha, tv) in tel_map {
        validate_tel_version(
            vsha,
            tv,
            &objects,
            &mut used,
            &mut required_meta,
            &HashSet::new(),
        )?;
        if let Some(t) = tv["tool"].as_str() {
            tel_tools.push(t.to_owned());
        }
        for s in tv["accepted_sequence_objects"]
            .as_array()
            .into_iter()
            .flatten()
        {
            if let Some(h) = s.as_str() {
                declared_seqs.insert(h.to_owned());
            }
        }
    }
    if !required_meta.is_disjoint(&declared_seqs) {
        bail!("role collision between sequence object and required metadata in automatic patch v2");
    }
    if supplied != used {
        bail!("automatic patch v2 contains unreferenced or missing objects");
    }

    let mut conn = open_workspace_db(&db)?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    base_matches_v2(&tx, project, descriptor, &base)?;
    let fresh = retain_objects(&tx, &objects, &used)?;
    let new_sequence_objects = declared_seqs.iter().filter(|h| fresh.contains(*h)).count();

    // Mirror Gap variants into project_auto_version for read-only tool preview compatibility.
    let mut added_gap = Vec::new();
    for (tool, v) in &gap_variants {
        let v_json = serde_json::to_string(v)?;
        let base_record = serde_json::to_string(
            &serde_json::json!({"identity": v1_baseline, "app_path": baseline_app_path}),
        )?;
        let effect = serde_json::to_string(&effects[tool])?;
        let n = tx.execute(
            "INSERT INTO project_auto_version(project_id,tool,light_manifest,descriptor_json,baseline_json,effect_json)
             VALUES(?1,?2,?3,?4,?5,?6) ON CONFLICT(project_id,tool,light_manifest) DO NOTHING",
            params![project, tool, v.light_manifest, v_json, base_record, effect],
        )?;
        if n != 0 {
            added_gap.push(tool.clone());
        }
    }

    let seq_list = crate::refinement_election::persist_auto_generation_v2(
        &tx, &gen_sha, descriptor, &objects,
    )?;
    let (duplicate_gen, applied) = crate::refinement_election::bind_and_elect_project_auto_v2(
        &tx, project, &gen_sha, descriptor, &seq_list, true,
    )?;
    tx.commit()?;

    Ok(Some(serde_json::json!({
        "kind": "automatic",
        "schemaVersion": 2,
        "generation": gen_sha,
        "addedTools": added_gap,
        "addedTelTools": tel_tools,
        "versions": gap_variants.len() + tel_map.len(),
        "applied": applied,
        "sequenceObjectsAdded": new_sequence_objects,
        "duplicate": duplicate_gen && new_sequence_objects == 0
    })))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn automatic_members_have_portable_non_aliasing_names() {
        for name in [
            "../x",
            "tmp/COM¹.A",
            "LPT²",
            "p/NUL.tsv",
            "name. ",
            "a:b",
            "a\\b",
        ] {
            assert!(check_name(name).is_err(), "{name}");
        }
        assert!(check_name("metadata/refinement/measurements.tsv").is_ok());
    }
}

mod project_delivery;
pub(super) use project_delivery::{
    ProjectVersions, retain_package_versions, validate_project_versions,
};

mod working_version;
pub use working_version::preview_project_refinement_version;

mod gap_sources;
pub(crate) use gap_sources::{load_auto_records_for_project, lookup_auto_source};

mod gap_adoption;
mod gap_candidates;
pub(super) fn apply_package_gaps(tx: &Transaction<'_>, project: i64) -> Result<()> {
    let mut stmt =
        tx.prepare("SELECT tool,descriptor_json FROM project_auto_version WHERE project_id=?1")?;
    let mut versions = BTreeMap::new();
    for row in stmt.query_map([project], |r| {
        Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
    })? {
        let (tool, raw) = row?;
        if versions.insert(tool, serde_json::from_str(&raw)?).is_some() {
            bail!("ambiguous tool generation during initialization");
        }
    }
    gap_adoption::adopt(tx, project, &versions)?;
    Ok(())
}
