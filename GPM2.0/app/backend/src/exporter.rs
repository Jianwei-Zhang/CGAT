use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::fs::{self, File};
use std::io::{BufRead, BufReader, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use anyhow::{Context, Result, bail};
use rusqlite::{Connection, OptionalExtension, params};
use sha2::{Digest, Sha256};

use crate::db::open_workspace_db;

mod agp_bundle;
pub use agp_bundle::export_final_path_agp_bundle;
use agp_bundle::{Component, contig_id};

const DEFAULT_CHR_GAP_BP: i64 = 100;
const DEFAULT_END_GAP_BP: i64 = 100;
const FASTA_WRAP_WIDTH: usize = 80;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExportCtgFastaParams {
    pub chr_name: Option<String>,
    pub assembly_ctg_id: Option<i64>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExportChrFastaParams {
    pub chr_name: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExportCtgAgpParams {
    pub chr_name: Option<String>,
    pub assembly_ctg_id: Option<i64>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExportChrAgpParams {
    pub chr_name: Option<String>,
    pub element: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ListExportRecordsParams {
    pub limit: i64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FinalPathExportSegment {
    RefinementPatch {
        sha256: String,
        start: i64,
        end: i64,
    },
    Source {
        dataset_name: String,
        contig_name: String,
        start: i64,
        end: i64,
    },
    Ctg {
        assembly_ctg_id: i64,
        start: i64,
        end: i64,
    },
    RefSegment {
        reference_chr_name: String,
        member_start_bp: i64,
        member_end_bp: i64,
        start: i64,
        end: i64,
    },
    Gap {
        gap_size_bp: i64,
    },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExportFinalPathFastaParams {
    pub chr_name: String,
    pub output_path: PathBuf,
    pub final_path_segments: Vec<FinalPathExportSegment>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FinalPathFastaRecord {
    pub chr_name: String,
    pub final_path_segments: Vec<FinalPathExportSegment>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExportProjectFinalPathFastaParams {
    pub output_path: PathBuf,
    pub records: Vec<FinalPathFastaRecord>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FinalPathExportSummary {
    pub output_path: PathBuf,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExportSummary {
    pub project_id: i64,
    pub export_type: String,
    pub output_path: PathBuf,
    pub record_id: i64,
    pub record_count: i64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExportRecordItem {
    pub id: i64,
    pub project_id: i64,
    pub export_type: String,
    pub reference_chr_id: Option<i64>,
    pub assembly_ctg_id: Option<i64>,
    pub output_path: String,
    pub created_at: String,
    pub note: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct CtgExportModel {
    id: i64,
    name: String,
    assigned_chr_name: Option<String>,
    chr_order: Option<i64>,
    anchor_start: Option<i64>,
    ref_orient: Option<String>,
    members: Vec<CtgMemberModel>,
}

impl CtgExportModel {
    // CLI chr-ctg AGP refers to assembled FASTA records, not raw source records.
    // Bootstrap may already have qualified the source base of an assembly alias.
    fn export_id(&self) -> Result<String> {
        let member = self
            .members
            .first()
            .context("missing assembly contig source")?;
        let dataset = &member.dataset_name;
        let name = self
            .name
            .strip_prefix(dataset)
            .and_then(|s| s.strip_prefix(':'))
            .filter(|base| {
                base.strip_prefix(&member.source_seq_name)
                    .is_some_and(|suffix| suffix.is_empty() || suffix.starts_with(['@', '[']))
            })
            .unwrap_or(&self.name);
        Ok(contig_id(dataset, name))
    }
}

// A user alias and a bootstrap-qualified alias can normalize to the same ID.
// Never publish two distinct assembled records under that one FASTA key.
fn validate_assembly_ids(ctgs: &[CtgExportModel]) -> Result<()> {
    let mut seen = HashSet::new();
    for ctg in ctgs {
        if ctg.members.iter().any(|m| !m.hidden) && !seen.insert(ctg.export_id()?) {
            bail!(
                "ambiguous assembled contig ID {}; rename the contig before export",
                ctg.export_id()?
            );
        }
    }
    Ok(())
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct FaiEntry {
    length: u64,
    offset: u64,
    line_bases: u64,
    line_width: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct CtgMemberModel {
    member_order: i64,
    source_seq_id: i64,
    source_seq_name: String,
    dataset_name: String,
    source_length: i64,
    instance_key: String,
    orient: String,
    source_start: i64,
    source_end: i64,
    hidden: bool,
    left_end_type: String,
    right_end_type: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum CtgChunk {
    Gap {
        length: i64,
        gap_type: &'static str,
    },
    Sequence {
        component_id: String,
        component_start: i64,
        component_end: i64,
        orient: String,
        sequence: String,
    },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ChrAgpElement {
    Seq,
    Ctg,
}

impl ChrAgpElement {
    fn parse(input: &str) -> Result<Self> {
        match input.trim().to_ascii_lowercase().as_str() {
            "seq" => Ok(Self::Seq),
            "ctg" => Ok(Self::Ctg),
            other => bail!("unsupported chr agp element: {}", other),
        }
    }

    fn as_str(self) -> &'static str {
        match self {
            Self::Seq => "seq",
            Self::Ctg => "ctg",
        }
    }
}

pub fn export_ctg_fasta(
    project_db_path: &Path,
    project_id: i64,
    params: &ExportCtgFastaParams,
) -> Result<ExportSummary> {
    let mut conn = open_workspace_db(project_db_path)?;
    export_ctg_fasta_with_connection(&mut conn, project_db_path, project_id, params)
}

pub fn export_chr_fasta(
    project_db_path: &Path,
    project_id: i64,
    params: &ExportChrFastaParams,
) -> Result<ExportSummary> {
    let mut conn = open_workspace_db(project_db_path)?;
    export_chr_fasta_with_connection(&mut conn, project_db_path, project_id, params)
}

pub fn export_ctg_agp(
    project_db_path: &Path,
    project_id: i64,
    params: &ExportCtgAgpParams,
) -> Result<ExportSummary> {
    let mut conn = open_workspace_db(project_db_path)?;
    export_ctg_agp_with_connection(&mut conn, project_db_path, project_id, params)
}

pub fn export_chr_agp(
    project_db_path: &Path,
    project_id: i64,
    params: &ExportChrAgpParams,
) -> Result<ExportSummary> {
    let mut conn = open_workspace_db(project_db_path)?;
    export_chr_agp_with_connection(&mut conn, project_db_path, project_id, params)
}

pub fn list_export_records(
    project_db_path: &Path,
    project_id: i64,
    params: &ListExportRecordsParams,
) -> Result<Vec<ExportRecordItem>> {
    let conn = open_workspace_db(project_db_path)?;
    list_export_records_with_connection(&conn, project_id, params)
}

pub fn export_final_path_fasta(
    project_db_path: &Path,
    project_id: i64,
    params: &ExportFinalPathFastaParams,
) -> Result<FinalPathExportSummary> {
    let mut conn = open_workspace_db(project_db_path)?;
    export_final_path_fasta_with_connection(&mut conn, project_db_path, project_id, params)
}

pub fn export_project_final_path_fasta(
    project_db_path: &Path,
    project_id: i64,
    params: &ExportProjectFinalPathFastaParams,
) -> Result<FinalPathExportSummary> {
    let mut conn = open_workspace_db(project_db_path)?;
    export_project_final_path_fasta_with_connection(&mut conn, project_db_path, project_id, params)
}

// AGP uses the same current-path payload as FASTA, but only reads metadata.
// In particular, light workspaces do not need local FASTA/locator payloads.
pub fn export_final_path_agp(
    project_db_path: &Path,
    project_id: i64,
    params: &ExportFinalPathFastaParams,
) -> Result<FinalPathExportSummary> {
    export_project_final_path_agp(
        project_db_path,
        project_id,
        &ExportProjectFinalPathFastaParams {
            output_path: params.output_path.clone(),
            records: vec![FinalPathFastaRecord {
                chr_name: params.chr_name.clone(),
                final_path_segments: params.final_path_segments.clone(),
            }],
        },
    )
}

pub fn export_project_final_path_agp(
    project_db_path: &Path,
    project_id: i64,
    params: &ExportProjectFinalPathFastaParams,
) -> Result<FinalPathExportSummary> {
    agp_bundle::export_agp_files(project_db_path, project_id, params, false)?;
    Ok(FinalPathExportSummary {
        output_path: params.output_path.clone(),
    })
}

fn validate_agp_id(value: &str) -> Result<()> {
    if value.is_empty()
        || value.starts_with('#')
        || value
            .chars()
            .any(|ch| ch.is_whitespace() || ch.is_control())
    {
        bail!(
            "invalid AGP identifier {value:?}: identifiers must be nonempty and contain no whitespace"
        );
    }
    Ok(())
}

fn validate_agp_range(start: i64, end: i64, length: i64) -> Result<()> {
    if start <= 0 || end <= 0 || start.max(end) > length {
        bail!("AGP component range {start}..{end} exceeds length {length}");
    }
    Ok(())
}

#[cfg(test)]
fn build_final_path_agp(
    conn: &Connection,
    project_id: i64,
    records: &[FinalPathFastaRecord],
) -> Result<String> {
    Ok(plan_final_path_agp(conn, project_id, records)?.0)
}

type AgpComponentInventory = BTreeMap<String, (Component, i64)>;

fn plan_final_path_agp(
    conn: &Connection,
    project_id: i64,
    records: &[FinalPathFastaRecord],
) -> Result<(String, AgpComponentInventory)> {
    validate_project_exists(conn, project_id)?;
    if records.is_empty() {
        bail!("at least one final-path AGP record is required");
    }
    let mut objects = HashSet::new();
    let mut identities = BTreeMap::new();
    let mut lines = vec!["##agp-version 2.1".to_string()];
    for record in records {
        let object = record.chr_name.trim();
        validate_agp_id(object)?;
        if !objects.insert(object.to_string()) {
            bail!("duplicate AGP object {object}");
        }
        let mut begin = 1_i64;
        let mut part = 1_i64;
        for segment in &record.final_path_segments {
            // Each placement retains the full component identity/length and source coordinates.
            // Expand assembly contigs to their original source coordinates, matching
            // build_final_path_ctg_source_sequence (not the displayed ctg orientation).
            let mut components = Vec::new();
            match segment {
                FinalPathExportSegment::Gap { gap_size_bp } => {
                    if *gap_size_bp <= 0 {
                        bail!("AGP gap length must be positive");
                    }
                    let next = begin
                        .checked_add(*gap_size_bp)
                        .context("AGP object coordinate overflow")?;
                    // The path stores an explicit N count, not linkage evidence.
                    lines.push(format!(
                        "{object}\t{begin}\t{}\t{part}\tN\t{gap_size_bp}\tcontig\tno\tna",
                        next - 1
                    ));
                    begin = next;
                    part += 1;
                }
                FinalPathExportSegment::RefinementPatch { sha256, start, end } => {
                    if sha256.len() != 64 || !sha256.bytes().all(|b| b.is_ascii_hexdigit()) {
                        bail!("invalid AGP refinement patch SHA-256");
                    }
                    let length: i64 = conn.query_row(
                        "SELECT length(sequence) FROM project_refinement_patch WHERE project_id=?1 AND sha256=?2",
                        params![project_id, sha256], |row| row.get(0),
                    ).context("AGP refinement patch is unavailable in this project")?;
                    validate_agp_range(*start, *end, length)?;
                    components.push((Component::Patch(sha256.clone()), length, *start, *end));
                }
                FinalPathExportSegment::Source {
                    dataset_name,
                    contig_name,
                    start,
                    end,
                } => {
                    if let Some((dataset, sha, length)) = crate::grt_package::lookup_auto_source(
                        conn,
                        project_id,
                        dataset_name,
                        contig_name,
                    )? {
                        validate_agp_range(*start, *end, length)?;
                        components.push((
                            Component::Auto {
                                dataset,
                                sha,
                                name: contig_name.clone(),
                            },
                            length,
                            *start,
                            *end,
                        ));
                    } else {
                        let (id, length): (i64, i64) = conn.query_row(
                        "SELECT ss.id, ss.length FROM source_seq ss
                         JOIN dataset d ON d.id = ss.dataset_id
                         JOIN project_dataset pd ON pd.dataset_id = d.id
                         WHERE pd.project_id = ?1 AND d.name = ?2 AND ss.seq_name = ?3",
                        params![project_id, dataset_name, contig_name],
                        |row| Ok((row.get(0)?, row.get(1)?)),
                    ).with_context(|| format!("AGP source {dataset_name}:{contig_name} not found in project {project_id}"))?;
                        validate_agp_range(*start, *end, length)?;
                        components.push((
                            Component::Source {
                                id,
                                name: contig_name.clone(),
                                dataset: dataset_name.clone(),
                            },
                            length,
                            *start,
                            *end,
                        ));
                    }
                }
                FinalPathExportSegment::RefSegment {
                    reference_chr_name,
                    member_start_bp,
                    member_end_bp,
                    start,
                    end,
                } => {
                    let (id, length, genome): (i64, i64, String) = conn
                        .query_row(
                            "SELECT rc.id, rc.length, rg.name FROM reference_chr rc
                         JOIN reference_genome rg ON rg.id = rc.reference_genome_id
                         JOIN project p ON p.reference_genome_id = rc.reference_genome_id
                         WHERE p.id = ?1 AND rc.chr_name = ?2",
                            params![project_id, reference_chr_name.trim()],
                            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
                        )
                        .with_context(|| format!("AGP reference {reference_chr_name} not found"))?;
                    if member_end_bp < member_start_bp {
                        bail!("invalid AGP reference member range");
                    }
                    validate_agp_range(*member_start_bp, *member_end_bp, length)?;
                    validate_agp_range(*start, *end, member_end_bp - member_start_bp + 1)?;
                    components.push((
                        Component::Reference {
                            id,
                            genome,
                            name: reference_chr_name.trim().into(),
                        },
                        length,
                        member_start_bp + (start - 1),
                        member_start_bp + (end - 1),
                    ));
                }
                FinalPathExportSegment::Ctg {
                    assembly_ctg_id,
                    start,
                    end,
                } => {
                    let ctg = load_ctg_models(conn, project_id, None, Some(*assembly_ctg_id), false)?
                        .pop().with_context(|| format!("AGP assembly_ctg_id {assembly_ctg_id} not found in project {project_id}"))?;
                    let mut offset = 0_i64;
                    for member in ctg.members.iter().filter(|member| !member.hidden) {
                        let length = member.source_length;
                        if member.source_end < member.source_start {
                            bail!("invalid AGP source member range");
                        }
                        validate_agp_range(member.source_start, member.source_end, length)?;
                        let member_len = member.source_end - member.source_start + 1;
                        let next = offset
                            .checked_add(member_len)
                            .context("AGP contig length overflow")?;
                        let low = (*start).min(*end).max(offset + 1);
                        let high = (*start).max(*end).min(next);
                        if low <= high {
                            let first = member.source_start + (low - offset - 1);
                            let last = member.source_start + (high - offset - 1);
                            components.push((
                                Component::Source {
                                    id: member.source_seq_id,
                                    name: member.source_seq_name.clone(),
                                    dataset: member.dataset_name.clone(),
                                },
                                length,
                                if start <= end { first } else { last },
                                if start <= end { last } else { first },
                            ));
                        }
                        offset = next;
                    }
                    validate_agp_range(*start, *end, offset)?;
                    if start > end {
                        components.reverse();
                    }
                }
            }
            for (component, length, start, end) in components {
                let name = component.id();
                validate_agp_id(&name)?;
                let prior = identities
                    .entry(name.clone())
                    .or_insert((component.clone(), length));
                if prior.1 != length || !prior.0.same_record(&component) {
                    bail!(
                        "ambiguous AGP component ID {name}: different source sequences share this name; use unique source FASTA identifiers"
                    );
                }
                let low = start.min(end);
                let high = start.max(end);
                let next = begin
                    .checked_add(high - low + 1)
                    .context("AGP object coordinate overflow")?;
                // A reversed multi-member slice may retain only one base of a member.
                let reverse = start > end
                    || matches!(segment, FinalPathExportSegment::Ctg { start, end, .. } if start > end);
                let orient = if reverse { "-" } else { "+" };
                lines.push(format!(
                    "{object}\t{begin}\t{}\t{part}\tW\t{name}\t{low}\t{high}\t{orient}",
                    next - 1
                ));
                begin = next;
                part += 1;
            }
        }
        if part == 1 {
            bail!("AGP object {object} has no segments");
        }
    }
    Ok((format!("{}\n", lines.join("\n")), identities))
}

fn export_ctg_fasta_with_connection(
    conn: &mut Connection,
    project_db_path: &Path,
    project_id: i64,
    params: &ExportCtgFastaParams,
) -> Result<ExportSummary> {
    validate_project_exists(conn, project_id)?;
    let ctgs = load_ctg_models(
        conn,
        project_id,
        params.chr_name.as_deref(),
        params.assembly_ctg_id,
        false,
    )?;
    if ctgs.is_empty() {
        bail!("no contigs matched export scope");
    }

    validate_assembly_ids(&ctgs)?;
    let source_sequences = load_required_source_sequences(conn, &ctgs)?;
    let mut records = Vec::<(String, String)>::new();
    for ctg in &ctgs {
        let chunks = build_ctg_chunks(ctg, &source_sequences)?;
        if chunks.is_empty() {
            continue;
        }
        let sequence = chunks_to_sequence(&chunks);
        if sequence.is_empty() {
            continue;
        }
        records.push((ctg.export_id()?, sequence));
    }
    if records.is_empty() {
        bail!("no non-empty contig sequence found in export scope");
    }

    let project_name = load_project_name(conn, project_id)?;
    let preferred_file_name =
        if params.assembly_ctg_id.is_some() && records.len() == 1 && ctgs.len() == 1 {
            format!("assemblyCtg{}.{}.seq", ctgs[0].id, ctgs[0].name)
        } else {
            format!(
                "assembly{}.{}.{}.ctg.seq",
                project_id,
                project_name,
                params.chr_name.as_deref().unwrap_or("all")
            )
        };
    let output_path =
        build_export_output_path_named(project_db_path, project_id, &preferred_file_name)?;
    write_fasta_records(&output_path, &records)?;
    let record_id = insert_export_record(
        conn,
        project_id,
        "ctg_fasta",
        resolve_reference_chr_id(conn, project_id, params.chr_name.as_deref())?,
        params.assembly_ctg_id,
        &output_path,
        None,
    )?;

    Ok(ExportSummary {
        project_id,
        export_type: "ctg_fasta".to_string(),
        output_path,
        record_id,
        record_count: records.len() as i64,
    })
}

fn export_chr_fasta_with_connection(
    conn: &mut Connection,
    project_db_path: &Path,
    project_id: i64,
    params: &ExportChrFastaParams,
) -> Result<ExportSummary> {
    validate_project_exists(conn, project_id)?;
    let ctgs = load_ctg_models(conn, project_id, params.chr_name.as_deref(), None, false)?;
    if ctgs.is_empty() {
        bail!("no contigs matched export scope");
    }

    let source_sequences = load_required_source_sequences(conn, &ctgs)?;
    let (chr_groups, unplaced_ctgs) = split_ctgs_by_placement(ctgs);
    let chr_groups = ordered_groups(conn, chr_groups)?;
    let mut records = Vec::<(String, String)>::new();
    for (chr_name, chr_ctgs) in chr_groups {
        let merged_chunks =
            merge_ctg_chunks_for_chr(&chr_ctgs, &source_sequences, ChrAgpElement::Seq)?;
        let chr_sequence = chunks_to_sequence(&merged_chunks);
        if !chr_sequence.is_empty() {
            records.push((chr_name, chr_sequence));
        }
    }
    if params.chr_name.is_none() {
        for ctg in unplaced_ctgs {
            let chunks = build_ctg_chunks(&ctg, &source_sequences)?;
            let seq = chunks_to_sequence(&chunks);
            if seq.is_empty() {
                continue;
            }
            records.push((chr_un_object_name(&ctg), seq));
        }
    }
    if records.is_empty() {
        bail!("no chromosome sequence generated");
    }

    let project_name = load_project_name(conn, project_id)?;
    let preferred_file_name = format!(
        "assembly{}.{}.{}.chr.seq",
        project_id,
        project_name,
        params.chr_name.as_deref().unwrap_or("all")
    );
    let output_path =
        build_export_output_path_named(project_db_path, project_id, &preferred_file_name)?;
    write_fasta_records(&output_path, &records)?;
    let record_id = insert_export_record(
        conn,
        project_id,
        "chr_fasta",
        resolve_reference_chr_id(conn, project_id, params.chr_name.as_deref())?,
        None,
        &output_path,
        None,
    )?;

    Ok(ExportSummary {
        project_id,
        export_type: "chr_fasta".to_string(),
        output_path,
        record_id,
        record_count: records.len() as i64,
    })
}

fn export_final_path_fasta_with_connection(
    conn: &mut Connection,
    _project_db_path: &Path,
    project_id: i64,
    params: &ExportFinalPathFastaParams,
) -> Result<FinalPathExportSummary> {
    validate_project_exists(conn, project_id)?;
    let chr_name = params.chr_name.trim();
    if chr_name.is_empty() {
        bail!("chr_name is required for final-path fasta export");
    }
    let output_path = params.output_path.clone();
    if let Some(parent) = output_path.parent() {
        fs::create_dir_all(parent)
            .with_context(|| format!("failed to create {}", parent.display()))?;
    }

    let records = build_final_path_fasta_records(
        conn,
        project_id,
        &[FinalPathFastaRecord {
            chr_name: chr_name.to_string(),
            final_path_segments: params.final_path_segments.clone(),
        }],
    )?;

    write_fasta_records(&output_path, &records)?;
    Ok(FinalPathExportSummary { output_path })
}

fn export_project_final_path_fasta_with_connection(
    conn: &mut Connection,
    _project_db_path: &Path,
    project_id: i64,
    params: &ExportProjectFinalPathFastaParams,
) -> Result<FinalPathExportSummary> {
    validate_project_exists(conn, project_id)?;
    if params.records.is_empty() {
        bail!("at least one final-path fasta record is required");
    }
    let mut seen_chr_names = BTreeSet::<String>::new();
    for record in &params.records {
        let chr_name = record.chr_name.trim();
        if chr_name.is_empty() {
            bail!("chr_name is required for project final-path fasta export");
        }
        if !seen_chr_names.insert(chr_name.to_string()) {
            bail!(
                "duplicate chr_name {} in project final-path fasta export",
                chr_name
            );
        }
    }
    let output_path = params.output_path.clone();
    if let Some(parent) = output_path.parent() {
        fs::create_dir_all(parent)
            .with_context(|| format!("failed to create {}", parent.display()))?;
    }

    let records = build_final_path_fasta_records(conn, project_id, &params.records)?;
    write_fasta_records(&output_path, &records)?;
    Ok(FinalPathExportSummary { output_path })
}

fn build_final_path_fasta_records(
    conn: &Connection,
    project_id: i64,
    records: &[FinalPathFastaRecord],
) -> Result<Vec<(String, String)>> {
    // Negative ids exist only in this export, never in SQLite. Retain the original contig
    // coordinate system while resolving admitted FASTAs directly from the project object store.
    let mut auto_inputs = HashMap::<String, Vec<(i64, String, i64)>>::new();
    let mut auto_id = 0i64;
    let mut required_ctg_ids = BTreeSet::<i64>::new();
    let mut required_reference_chr_names = BTreeSet::<String>::new();
    let mut patches = HashMap::<String, String>::new();
    let mut source_id_by_name = HashMap::<(String, String), i64>::new();
    for record in records {
        for segment in &record.final_path_segments {
            match segment {
                FinalPathExportSegment::RefinementPatch { sha256, .. } => {
                    if let std::collections::hash_map::Entry::Vacant(entry) =
                        patches.entry(sha256.clone())
                    {
                        let sequence: Vec<u8> = conn.query_row(
                            "SELECT sequence FROM project_refinement_patch WHERE project_id=?1 AND sha256=?2",
                            params![project_id, sha256], |row| row.get(0),
                        ).context("Final Path refinement patch is unavailable in this project")?;
                        if !sequence
                            .iter()
                            .all(|base| b"ACGTRYSWKMBDHVN".contains(base))
                            || format!("{:x}", Sha256::digest(&sequence)) != *sha256
                        {
                            bail!("Final Path refinement patch content changed");
                        }
                        entry.insert(String::from_utf8(sequence)?);
                    }
                }
                FinalPathExportSegment::Source {
                    dataset_name,
                    contig_name,
                    ..
                } => {
                    let key = (dataset_name.clone(), contig_name.clone());
                    if let std::collections::hash_map::Entry::Vacant(entry) =
                        source_id_by_name.entry(key)
                    {
                        if let Some((_, sha, len)) = crate::grt_package::lookup_auto_source(
                            conn,
                            project_id,
                            dataset_name,
                            contig_name,
                        )? {
                            auto_id -= 1;
                            auto_inputs.entry(sha).or_default().push((
                                auto_id,
                                contig_name.clone(),
                                len,
                            ));
                            entry.insert(auto_id);
                            continue;
                        }
                        let source_id: i64 = conn.query_row(
                            "SELECT ss.id FROM source_seq ss
                             JOIN dataset d ON d.id = ss.dataset_id
                             JOIN project_dataset pd ON pd.dataset_id = d.id
                             WHERE pd.project_id = ?1 AND d.name = ?2 AND ss.seq_name = ?3",
                            params![project_id, dataset_name, contig_name],
                            |row| row.get(0),
                        ).with_context(|| format!(
                            "final-path source {dataset_name}:{contig_name} not found in project {project_id}"
                        ))?;
                        entry.insert(source_id);
                    }
                }
                FinalPathExportSegment::Ctg {
                    assembly_ctg_id, ..
                } if *assembly_ctg_id > 0 => {
                    required_ctg_ids.insert(*assembly_ctg_id);
                }
                FinalPathExportSegment::RefSegment {
                    reference_chr_name, ..
                } if !reference_chr_name.trim().is_empty() => {
                    required_reference_chr_names.insert(reference_chr_name.trim().to_string());
                }
                _ => {}
            }
        }
    }
    let ctg_models = load_ctg_models(conn, project_id, None, None, false)?;
    let required_ctgs = ctg_models
        .iter()
        .filter(|ctg| required_ctg_ids.contains(&ctg.id))
        .cloned()
        .collect::<Vec<_>>();
    let ctg_by_id = required_ctgs
        .iter()
        .map(|ctg| (ctg.id, ctg.clone()))
        .collect::<HashMap<_, _>>();
    let mut required_source_ids = source_id_by_name
        .values()
        .copied()
        .filter(|id| *id > 0)
        .collect::<BTreeSet<_>>();
    required_source_ids.extend(
        required_ctgs
            .iter()
            .flat_map(|ctg| &ctg.members)
            .filter(|member| !member.hidden)
            .map(|member| member.source_seq_id),
    );
    let mut source_sequences = load_source_sequences_by_ids(conn, &required_source_ids)?;
    for (sha, requested) in auto_inputs {
        let seqs = crate::grt_package::load_auto_records_for_project(conn, project_id, &sha)?;
        for (id, name, len) in requested {
            let seq = seqs
                .get(&name)
                .filter(|s| s.len() as i64 == len)
                .context("adopted source record differs from project locator")?;
            source_sequences.insert(id, seq.clone());
        }
    }
    let reference_sequences =
        load_required_reference_sequences(conn, project_id, &required_reference_chr_names)?;

    records
        .iter()
        .map(|record| {
            Ok((
                record.chr_name.trim().to_string(),
                build_final_path_sequence(
                    &record.final_path_segments,
                    &ctg_by_id,
                    &source_sequences,
                    &reference_sequences,
                    &source_id_by_name,
                    &patches,
                )?,
            ))
        })
        .collect()
}

fn build_final_path_sequence(
    segments: &[FinalPathExportSegment],
    ctg_by_id: &HashMap<i64, CtgExportModel>,
    source_sequences: &HashMap<i64, String>,
    reference_sequences: &HashMap<String, String>,
    source_id_by_name: &HashMap<(String, String), i64>,
    patches: &HashMap<String, String>,
) -> Result<String> {
    let mut final_sequence = String::new();
    for segment in segments {
        match segment {
            FinalPathExportSegment::RefinementPatch { sha256, start, end } => {
                let sequence = patches
                    .get(sha256)
                    .context("missing verified refinement patch")?;
                validate_agp_range(*start, *end, sequence.len() as i64)?;
                let slice = &sequence[(start.min(end) - 1) as usize..*start.max(end) as usize];
                if start <= end {
                    final_sequence.push_str(slice);
                } else {
                    final_sequence.push_str(&reverse_complement_iupac(slice));
                }
            }
            FinalPathExportSegment::Source {
                dataset_name,
                contig_name,
                start,
                end,
            } => {
                let sequence = source_id_by_name
                    .get(&(dataset_name.clone(), contig_name.clone()))
                    .and_then(|id| source_sequences.get(id))
                    .ok_or_else(|| {
                        anyhow::anyhow!(
                            "final-path source sequence {dataset_name}:{contig_name} not found"
                        )
                    })?;
                let first = (*start).min(*end);
                let last = (*start).max(*end);
                if first <= 0 || last as usize > sequence.len() {
                    bail!(
                        "final-path source range {start}..{end} exceeds source {dataset_name}:{contig_name} length {}",
                        sequence.len()
                    );
                }
                let slice = &sequence[(first as usize - 1)..last as usize];
                // LGZ constructs its path from uppercase source bases; the original
                // FASTA may retain soft masking. Do not alter manual contig exports.
                if start <= end {
                    let offset = final_sequence.len();
                    final_sequence.push_str(slice);
                    final_sequence[offset..].make_ascii_uppercase();
                } else {
                    final_sequence.push_str(&reverse_complement_iupac(slice));
                }
            }
            FinalPathExportSegment::Gap { gap_size_bp } => {
                if *gap_size_bp > 0 {
                    final_sequence.push_str(&"N".repeat(*gap_size_bp as usize));
                }
            }
            FinalPathExportSegment::Ctg {
                assembly_ctg_id,
                start,
                end,
            } => {
                let ctg = ctg_by_id.get(assembly_ctg_id).ok_or_else(|| {
                    anyhow::anyhow!("assembly_ctg_id {} not found", assembly_ctg_id)
                })?;
                let source_aligned = build_final_path_ctg_source_sequence(ctg, source_sequences)?;
                if source_aligned.is_empty() {
                    continue;
                }
                let normalized_start = (*start).min(*end);
                let normalized_end = (*start).max(*end);
                if normalized_start <= 0 || normalized_end <= 0 {
                    bail!(
                        "final-path contig range must be positive for assembly_ctg_id {}",
                        assembly_ctg_id
                    );
                }
                if normalized_end as usize > source_aligned.len() {
                    bail!(
                        "final-path contig range {}..{} exceeds ctg {} length {}",
                        start,
                        end,
                        assembly_ctg_id,
                        source_aligned.len()
                    );
                }
                let slice =
                    &source_aligned[(normalized_start as usize - 1)..(normalized_end as usize)];
                if start <= end {
                    final_sequence.push_str(slice);
                } else {
                    final_sequence.push_str(&reverse_complement_iupac(slice));
                }
            }
            FinalPathExportSegment::RefSegment {
                reference_chr_name,
                member_start_bp,
                member_end_bp,
                start,
                end,
            } => {
                let reference_sequence = reference_sequences
                    .get(reference_chr_name.trim())
                    .ok_or_else(|| {
                        anyhow::anyhow!("reference chr {} not found", reference_chr_name)
                    })?;
                if *member_start_bp <= 0 || *member_end_bp <= 0 || member_end_bp < member_start_bp {
                    bail!(
                        "final-path ref segment member range must be positive: {}..{}",
                        member_start_bp,
                        member_end_bp
                    );
                }
                if *member_end_bp as usize > reference_sequence.len() {
                    bail!(
                        "final-path ref segment member range {}..{} exceeds reference chr {} length {}",
                        member_start_bp,
                        member_end_bp,
                        reference_chr_name,
                        reference_sequence.len()
                    );
                }
                let member_len = member_end_bp - member_start_bp + 1;
                let normalized_start = (*start).min(*end);
                let normalized_end = (*start).max(*end);
                if normalized_start <= 0 || normalized_end <= 0 {
                    bail!(
                        "final-path ref segment range must be positive for {}",
                        reference_chr_name
                    );
                }
                if normalized_end > member_len {
                    bail!(
                        "final-path ref segment range {}..{} exceeds member length {} for {}",
                        start,
                        end,
                        member_len,
                        reference_chr_name
                    );
                }
                let absolute_start = member_start_bp + normalized_start - 1;
                let absolute_end = member_start_bp + normalized_end - 1;
                let slice =
                    &reference_sequence[(absolute_start as usize - 1)..(absolute_end as usize)];
                if start <= end {
                    final_sequence.push_str(slice);
                } else {
                    final_sequence.push_str(&reverse_complement_iupac(slice));
                }
            }
        }
    }
    Ok(final_sequence)
}

fn build_final_path_ctg_source_sequence(
    ctg: &CtgExportModel,
    source_sequences: &HashMap<i64, String>,
) -> Result<String> {
    let mut sequence = String::new();
    for member in ctg.members.iter().filter(|member| !member.hidden) {
        let source = source_sequences
            .get(&member.source_seq_id)
            .ok_or_else(|| anyhow::anyhow!("missing source sequence {}", member.source_seq_id))?;
        // Final path row orientation is relative to the original source sequence.
        sequence.push_str(&slice_and_orient(
            source,
            member.source_start,
            member.source_end,
            "+",
        )?);
    }
    Ok(sequence)
}

fn export_ctg_agp_with_connection(
    conn: &mut Connection,
    project_db_path: &Path,
    project_id: i64,
    params: &ExportCtgAgpParams,
) -> Result<ExportSummary> {
    validate_project_exists(conn, project_id)?;
    let ctgs = load_ctg_models(
        conn,
        project_id,
        params.chr_name.as_deref(),
        params.assembly_ctg_id,
        false,
    )?;
    if ctgs.is_empty() {
        bail!("no contigs matched export scope");
    }
    validate_assembly_ids(&ctgs)?;
    let source_sequences = load_required_source_sequences(conn, &ctgs)?;

    let mut lines = vec!["##agp-version 2.0".to_string()];
    let mut object_count = 0_i64;
    for ctg in &ctgs {
        let chunks = build_ctg_chunks(ctg, &source_sequences)?;
        let rows = chunks_to_agp_rows(&ctg.export_id()?, &chunks);
        if rows.is_empty() {
            continue;
        }
        lines.extend(rows);
        object_count += 1;
    }
    if object_count == 0 {
        bail!("no contig agp rows generated");
    }

    let project_name = load_project_name(conn, project_id)?;
    let preferred_file_name =
        if params.assembly_ctg_id.is_some() && object_count == 1 && ctgs.len() == 1 {
            format!("{}.agp", ctgs[0].name)
        } else {
            format!(
                "assembly{}.{}.{}.ctg-seq.agp",
                project_id,
                project_name,
                params.chr_name.as_deref().unwrap_or("all")
            )
        };
    let output_path =
        build_export_output_path_named(project_db_path, project_id, &preferred_file_name)?;
    fs::write(&output_path, format!("{}\n", lines.join("\n")))
        .with_context(|| format!("failed to write {}", output_path.display()))?;
    let record_id = insert_export_record(
        conn,
        project_id,
        "ctg_agp",
        resolve_reference_chr_id(conn, project_id, params.chr_name.as_deref())?,
        params.assembly_ctg_id,
        &output_path,
        None,
    )?;

    Ok(ExportSummary {
        project_id,
        export_type: "ctg_agp".to_string(),
        output_path,
        record_id,
        record_count: object_count,
    })
}

fn export_chr_agp_with_connection(
    conn: &mut Connection,
    project_db_path: &Path,
    project_id: i64,
    params: &ExportChrAgpParams,
) -> Result<ExportSummary> {
    validate_project_exists(conn, project_id)?;
    let element = ChrAgpElement::parse(&params.element)?;
    let ctgs = load_ctg_models(conn, project_id, params.chr_name.as_deref(), None, false)?;
    if ctgs.is_empty() {
        bail!("no contigs matched export scope");
    }
    if element == ChrAgpElement::Ctg {
        validate_assembly_ids(&ctgs)?;
    }
    let source_sequences = load_required_source_sequences(conn, &ctgs)?;
    let (chr_groups, unplaced_ctgs) = split_ctgs_by_placement(ctgs);
    let chr_groups = ordered_groups(conn, chr_groups)?;

    let mut lines = vec!["##agp-version 2.0".to_string()];
    let mut object_count = 0_i64;
    match element {
        ChrAgpElement::Ctg => {
            for (chr_name, chr_ctgs) in chr_groups {
                if chr_ctgs.iter().any(|ctg| fragment_member(ctg).is_some()) {
                    let chunks = merge_ctg_chunks_for_chr(&chr_ctgs, &source_sequences, element)?;
                    lines.extend(chunks_to_agp_rows(&chr_name, &chunks));
                    object_count += 1;
                    continue;
                }
                let mut begin = 1_i64;
                let mut part = 1_i64;
                let mut has_component = false;
                for (index, ctg) in chr_ctgs.iter().enumerate() {
                    let chunks = build_ctg_chunks(ctg, &source_sequences)?;
                    let ctg_len = chunks_total_length(&chunks);
                    if ctg_len <= 0 {
                        continue;
                    }
                    if index > 0 && has_component {
                        lines.push(format!(
                            "{}\t{}\t{}\t{}\tU\t{}\tcontig\tno\tna",
                            chr_name,
                            begin,
                            begin + DEFAULT_CHR_GAP_BP - 1,
                            part,
                            DEFAULT_CHR_GAP_BP
                        ));
                        begin += DEFAULT_CHR_GAP_BP;
                        part += 1;
                    }
                    let orient = ctg
                        .ref_orient
                        .as_deref()
                        .filter(|value| *value == "+" || *value == "-")
                        .unwrap_or("+");
                    lines.push(format!(
                        "{}\t{}\t{}\t{}\tW\t{}\t1\t{}\t{}",
                        chr_name,
                        begin,
                        begin + ctg_len - 1,
                        part,
                        ctg.export_id()?,
                        ctg_len,
                        orient
                    ));
                    begin += ctg_len;
                    part += 1;
                    has_component = true;
                }
                if has_component {
                    object_count += 1;
                }
            }
            if params.chr_name.is_none() {
                for ctg in unplaced_ctgs {
                    let chunks = build_ctg_chunks(&ctg, &source_sequences)?;
                    let ctg_len = chunks_total_length(&chunks);
                    if ctg_len <= 0 {
                        continue;
                    }
                    let orient = ctg
                        .ref_orient
                        .as_deref()
                        .filter(|value| *value == "+" || *value == "-")
                        .unwrap_or("+");
                    lines.push(format!(
                        "{}\t1\t{}\t1\tW\t{}\t1\t{}\t{}",
                        chr_un_object_name(&ctg),
                        ctg_len,
                        ctg.export_id()?,
                        ctg_len,
                        orient
                    ));
                    object_count += 1;
                }
            }
        }
        ChrAgpElement::Seq => {
            for (chr_name, chr_ctgs) in chr_groups {
                let merged_chunks =
                    merge_ctg_chunks_for_chr(&chr_ctgs, &source_sequences, element)?;
                let rows = chunks_to_agp_rows(&chr_name, &merged_chunks);
                if rows.is_empty() {
                    continue;
                }
                lines.extend(rows);
                object_count += 1;
            }
            if params.chr_name.is_none() {
                for ctg in unplaced_ctgs {
                    let chunks = build_ctg_chunks(&ctg, &source_sequences)?;
                    let rows = chunks_to_agp_rows(&chr_un_object_name(&ctg), &chunks);
                    if rows.is_empty() {
                        continue;
                    }
                    lines.extend(rows);
                    object_count += 1;
                }
            }
        }
    }
    if object_count == 0 {
        bail!("no chromosome agp rows generated");
    }

    let project_name = load_project_name(conn, project_id)?;
    let preferred_file_name = format!(
        "assembly{}.{}.{}.chr-{}.agp",
        project_id,
        project_name,
        params.chr_name.as_deref().unwrap_or("all"),
        element.as_str()
    );
    let output_path =
        build_export_output_path_named(project_db_path, project_id, &preferred_file_name)?;
    fs::write(&output_path, format!("{}\n", lines.join("\n")))
        .with_context(|| format!("failed to write {}", output_path.display()))?;
    let record_id = insert_export_record(
        conn,
        project_id,
        "chr_agp",
        resolve_reference_chr_id(conn, project_id, params.chr_name.as_deref())?,
        None,
        &output_path,
        None,
    )?;

    Ok(ExportSummary {
        project_id,
        export_type: "chr_agp".to_string(),
        output_path,
        record_id,
        record_count: object_count,
    })
}

fn list_export_records_with_connection(
    conn: &Connection,
    project_id: i64,
    params: &ListExportRecordsParams,
) -> Result<Vec<ExportRecordItem>> {
    if params.limit <= 0 {
        bail!("limit must be > 0");
    }
    let mut stmt = conn.prepare(
        "SELECT
            id,
            project_id,
            export_type,
            reference_chr_id,
            assembly_ctg_id,
            output_path,
            created_at,
            note
         FROM export_record
         WHERE project_id = ?1
         ORDER BY id DESC
         LIMIT ?2",
    )?;
    let rows = stmt
        .query_map(params![project_id, params.limit], |row| {
            Ok(ExportRecordItem {
                id: row.get(0)?,
                project_id: row.get(1)?,
                export_type: row.get(2)?,
                reference_chr_id: row.get(3)?,
                assembly_ctg_id: row.get(4)?,
                output_path: row.get(5)?,
                created_at: row.get(6)?,
                note: row.get(7)?,
            })
        })?
        .collect::<std::result::Result<Vec<_>, _>>()?;
    Ok(rows)
}

fn validate_project_exists(conn: &Connection, project_id: i64) -> Result<()> {
    if project_id <= 0 {
        bail!("project_id must be > 0");
    }
    conn.query_row(
        "SELECT id FROM project WHERE id = ?1",
        params![project_id],
        |_| Ok(()),
    )
    .optional()?
    .ok_or_else(|| anyhow::anyhow!("project_id {} does not exist", project_id))?;
    Ok(())
}

fn load_ctg_models(
    conn: &Connection,
    project_id: i64,
    chr_name: Option<&str>,
    assembly_ctg_id: Option<i64>,
    only_placed: bool,
) -> Result<Vec<CtgExportModel>> {
    if let Some(value) = assembly_ctg_id
        && value <= 0
    {
        bail!("assembly_ctg_id must be > 0");
    }
    let mut sql = String::from(
        "SELECT id, name, assigned_chr_name, chr_order, anchor_start, ref_orient
         FROM assembly_ctg
         WHERE project_id = ?1",
    );
    if only_placed {
        sql.push_str(" AND assigned_chr_name IS NOT NULL AND assigned_chr_name != ''");
    }
    if chr_name.is_some() {
        sql.push_str(" AND assigned_chr_name = ?2");
    }
    match (chr_name, assembly_ctg_id) {
        (Some(_), Some(_)) => sql.push_str(" AND id = ?3"),
        (None, Some(_)) => sql.push_str(" AND id = ?2"),
        _ => {}
    }
    sql.push_str(
        " ORDER BY
            CASE WHEN assigned_chr_name IS NULL OR assigned_chr_name = '' THEN 1 ELSE 0 END,
            assigned_chr_name,
            chr_order,
            anchor_start,
            id",
    );
    let mut stmt = conn.prepare(&sql)?;
    let heads = match (chr_name, assembly_ctg_id) {
        (Some(chr), Some(ctg_id)) => {
            stmt.query_map(params![project_id, chr, ctg_id], decode_ctg_head_row)
        }
        (Some(chr), None) => stmt.query_map(params![project_id, chr], decode_ctg_head_row),
        (None, Some(ctg_id)) => stmt.query_map(params![project_id, ctg_id], decode_ctg_head_row),
        (None, None) => stmt.query_map(params![project_id], decode_ctg_head_row),
    }?
    .collect::<std::result::Result<Vec<_>, _>>()?;

    let mut ctgs = heads;
    let mut member_stmt = conn.prepare(
        "SELECT
            1 AS member_order,
            s.source_seq_id,
            ss.seq_name,
            s.orient,
            s.source_start,
            s.source_end,
            s.hidden,
            s.left_end_type,
            s.right_end_type,
            s.instance_key,
            d.name,
            ss.length
         FROM assembly_ctg c
         JOIN assembly_seq s ON s.id = c.assembly_seq_id
         JOIN source_seq ss ON ss.id = s.source_seq_id
         JOIN dataset d ON d.id = ss.dataset_id
         WHERE c.id = ?1
         ORDER BY c.id",
    )?;
    for ctg in &mut ctgs {
        let members = member_stmt
            .query_map(params![ctg.id], |row| {
                Ok(CtgMemberModel {
                    member_order: row.get(0)?,
                    source_seq_id: row.get(1)?,
                    source_seq_name: row.get(2)?,
                    orient: row.get(3)?,
                    source_start: row.get(4)?,
                    source_end: row.get(5)?,
                    hidden: row.get::<_, i64>(6)? > 0,
                    left_end_type: row.get(7)?,
                    right_end_type: row.get(8)?,
                    instance_key: row.get(9)?,
                    dataset_name: row.get(10)?,
                    source_length: row.get(11)?,
                })
            })?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        ctg.members = members;
    }

    Ok(ctgs)
}

fn decode_ctg_head_row(row: &rusqlite::Row<'_>) -> rusqlite::Result<CtgExportModel> {
    Ok(CtgExportModel {
        id: row.get(0)?,
        name: row.get(1)?,
        assigned_chr_name: row.get(2)?,
        chr_order: row.get(3)?,
        anchor_start: row.get(4)?,
        ref_orient: row.get(5)?,
        members: Vec::new(),
    })
}

fn load_required_source_sequences(
    conn: &Connection,
    ctgs: &[CtgExportModel],
) -> Result<HashMap<i64, String>> {
    let needed_source_ids = ctgs
        .iter()
        .flat_map(|ctg| ctg.members.iter())
        .filter(|member| !member.hidden)
        .map(|member| member.source_seq_id)
        .collect::<BTreeSet<_>>();
    load_source_sequences_by_ids(conn, &needed_source_ids)
}

fn load_source_sequences_by_ids(
    conn: &Connection,
    needed_source_ids: &BTreeSet<i64>,
) -> Result<HashMap<i64, String>> {
    if needed_source_ids.is_empty() {
        return Ok(HashMap::new());
    }
    let mut meta_stmt = conn.prepare(
        "SELECT ss.id, ss.seq_name, ssl.fasta_path
         FROM source_seq ss
         LEFT JOIN source_seq_locator ssl ON ssl.source_seq_id = ss.id
         WHERE ss.id = ?1",
    )?;
    let mut path_to_name_to_id = BTreeMap::<String, HashMap<String, i64>>::new();
    for source_seq_id in needed_source_ids {
        let (source_id, seq_name, locator_fasta_path): (i64, String, Option<String>) = meta_stmt
            .query_row(params![source_seq_id], |row| {
                Ok((row.get(0)?, row.get(1)?, row.get(2)?))
            })
            .with_context(|| format!("source_seq_id {} does not exist", source_seq_id))?;
        let fasta_path = locator_fasta_path.ok_or_else(|| {
            anyhow::anyhow!("missing source sequence locator for {}", source_seq_id)
        })?;
        path_to_name_to_id
            .entry(fasta_path)
            .or_default()
            .insert(seq_name, source_id);
    }

    let mut source_sequences = HashMap::<i64, String>::new();
    for (fasta_path, name_to_id) in path_to_name_to_id {
        let names = name_to_id.keys().cloned().collect::<HashSet<_>>();
        let loaded = load_named_sequences_from_fasta(Path::new(&fasta_path), &names)?;
        for (name, sequence) in loaded {
            if let Some(source_id) = name_to_id.get(&name).copied() {
                source_sequences.insert(source_id, sequence);
            }
        }
    }
    Ok(source_sequences)
}

fn load_required_reference_sequences(
    conn: &Connection,
    project_id: i64,
    chr_names: &BTreeSet<String>,
) -> Result<HashMap<String, String>> {
    if chr_names.is_empty() {
        return Ok(HashMap::new());
    }
    let mut stmt = conn.prepare(
        "SELECT rc.chr_name, rcl.fasta_path
         FROM project p
         JOIN reference_chr rc ON rc.reference_genome_id = p.reference_genome_id
         LEFT JOIN reference_chr_locator rcl ON rcl.reference_chr_id = rc.id
         WHERE p.id = ?1
           AND rc.chr_name = ?2",
    )?;
    let mut path_to_names = BTreeMap::<String, HashSet<String>>::new();
    for chr_name in chr_names {
        let (resolved_chr_name, locator_fasta_path): (String, Option<String>) = stmt
            .query_row(params![project_id, chr_name], |row| {
                Ok((row.get(0)?, row.get(1)?))
            })
            .with_context(|| {
                format!(
                    "project_id {} is missing reference chr {}",
                    project_id, chr_name
                )
            })?;
        let fasta_path = locator_fasta_path.ok_or_else(|| {
            anyhow::anyhow!("missing reference chr locator for {}", resolved_chr_name)
        })?;
        path_to_names
            .entry(fasta_path)
            .or_default()
            .insert(resolved_chr_name);
    }

    let mut reference_sequences = HashMap::<String, String>::new();
    for (fasta_path, names) in path_to_names {
        let loaded = load_named_sequences_from_fasta(Path::new(&fasta_path), &names)?;
        for (name, sequence) in loaded {
            reference_sequences.insert(name, sequence);
        }
    }
    Ok(reference_sequences)
}

fn build_ctg_chunks(
    ctg: &CtgExportModel,
    source_sequences: &HashMap<i64, String>,
) -> Result<Vec<CtgChunk>> {
    let visible = ctg
        .members
        .iter()
        .filter(|member| !member.hidden)
        .collect::<Vec<_>>();
    if visible.is_empty() {
        return Ok(Vec::new());
    }

    let mut chunks = Vec::<CtgChunk>::new();
    if let Some(gap_type) = end_type_to_gap_type(&visible[0].left_end_type) {
        chunks.push(CtgChunk::Gap {
            length: DEFAULT_END_GAP_BP,
            gap_type,
        });
    }
    for member in visible.iter() {
        let source = source_sequences
            .get(&member.source_seq_id)
            .ok_or_else(|| anyhow::anyhow!("missing source sequence {}", member.source_seq_id))?;
        let seq = slice_and_orient(
            source,
            member.source_start,
            member.source_end,
            &member.orient,
        )?;
        chunks.push(CtgChunk::Sequence {
            component_id: contig_id(&member.dataset_name, &member.source_seq_name),
            component_start: member.source_start,
            component_end: member.source_end,
            orient: member.orient.clone(),
            sequence: seq,
        });
    }
    if let Some(last) = visible.last()
        && let Some(gap_type) = end_type_to_gap_type(&last.right_end_type)
    {
        chunks.push(CtgChunk::Gap {
            length: DEFAULT_END_GAP_BP,
            gap_type,
        });
    }
    Ok(chunks)
}

fn end_type_to_gap_type(end_type: &str) -> Option<&'static str> {
    match end_type.trim().to_ascii_lowercase().as_str() {
        "gap" => Some("contig"),
        "telomere" => Some("telomere"),
        _ => None,
    }
}

fn slice_and_orient(source: &str, start: i64, end: i64, orient: &str) -> Result<String> {
    if start <= 0 || end <= 0 {
        bail!("source range must be positive: {}..{}", start, end);
    }
    if end < start {
        bail!("source range is invalid: {}..{}", start, end);
    }
    let bytes = source.as_bytes();
    if end as usize > bytes.len() {
        bail!(
            "source range {}..{} exceeds source length {}",
            start,
            end,
            bytes.len()
        );
    }
    let sub = &source[(start as usize - 1)..(end as usize)];
    match orient {
        "+" => Ok(sub.to_string()),
        "-" => Ok(reverse_complement(sub)),
        _ => bail!("unsupported orient {}", orient),
    }
}

pub(crate) fn reverse_complement_iupac(input: &str) -> String {
    input
        .bytes()
        .rev()
        .map(|base| match base.to_ascii_uppercase() {
            b'A' => 'T',
            b'T' => 'A',
            b'C' => 'G',
            b'G' => 'C',
            b'R' => 'Y',
            b'Y' => 'R',
            b'K' => 'M',
            b'M' => 'K',
            b'B' => 'V',
            b'V' => 'B',
            b'D' => 'H',
            b'H' => 'D',
            other => char::from(other),
        })
        .collect()
}

fn reverse_complement(input: &str) -> String {
    input
        .chars()
        .rev()
        .map(|ch| match ch.to_ascii_uppercase() {
            'A' => 'T',
            'T' => 'A',
            'C' => 'G',
            'G' => 'C',
            'N' => 'N',
            other => other,
        })
        .collect::<String>()
}

fn chunks_to_sequence(chunks: &[CtgChunk]) -> String {
    let mut seq = String::new();
    for chunk in chunks {
        match chunk {
            CtgChunk::Gap { length, .. } => {
                if *length > 0 {
                    seq.push_str(&"N".repeat(*length as usize));
                }
            }
            CtgChunk::Sequence { sequence, .. } => seq.push_str(sequence),
        }
    }
    seq
}

fn chunks_total_length(chunks: &[CtgChunk]) -> i64 {
    chunks
        .iter()
        .map(|chunk| match chunk {
            CtgChunk::Gap { length, .. } => (*length).max(0),
            CtgChunk::Sequence { sequence, .. } => sequence.len() as i64,
        })
        .sum::<i64>()
}

fn chunks_to_agp_rows(object_name: &str, chunks: &[CtgChunk]) -> Vec<String> {
    let mut rows = Vec::<String>::new();
    let mut begin = 1_i64;
    let mut part = 1_i64;
    for chunk in chunks {
        match chunk {
            CtgChunk::Gap { length, gap_type } => {
                if *length <= 0 {
                    continue;
                }
                rows.push(format!(
                    "{}\t{}\t{}\t{}\tU\t{}\t{}\tno\tna",
                    object_name,
                    begin,
                    begin + *length - 1,
                    part,
                    length,
                    gap_type
                ));
                begin += *length;
            }
            CtgChunk::Sequence {
                component_id,
                component_start,
                component_end,
                orient,
                sequence,
            } => {
                let length = sequence.len() as i64;
                if length <= 0 {
                    continue;
                }
                rows.push(format!(
                    "{}\t{}\t{}\t{}\tW\t{}\t{}\t{}\t{}",
                    object_name,
                    begin,
                    begin + length - 1,
                    part,
                    component_id,
                    component_start,
                    component_end,
                    orient
                ));
                begin += length;
            }
        }
        part += 1;
    }
    rows
}

fn ordered_groups(
    conn: &Connection,
    groups: BTreeMap<String, Vec<CtgExportModel>>,
) -> Result<Vec<(String, Vec<CtgExportModel>)>> {
    let mut groups: Vec<_> = groups.into_iter().collect();
    let raw:Option<String>=conn.query_row("SELECT json_extract(backbone_json, '$.entry.target_order') FROM grt_backbone_axes WHERE package_id=1",[],|r|r.get(0)).optional()?;
    if let Some(raw) = raw {
        let order: Vec<String> = serde_json::from_str(&raw)?;
        let positions: HashMap<_, _> = order.into_iter().enumerate().map(|(i, n)| (n, i)).collect();
        groups.sort_by_key(|(n, _)| positions.get(n).copied().unwrap_or(usize::MAX));
    }
    Ok(groups)
}
fn split_ctgs_by_placement(
    ctgs: Vec<CtgExportModel>,
) -> (BTreeMap<String, Vec<CtgExportModel>>, Vec<CtgExportModel>) {
    let mut groups = BTreeMap::<String, Vec<CtgExportModel>>::new();
    let mut unplaced = Vec::<CtgExportModel>::new();
    for ctg in ctgs {
        match ctg.assigned_chr_name.as_deref() {
            Some(chr_name) if !chr_name.trim().is_empty() => {
                groups.entry(chr_name.to_string()).or_default().push(ctg);
            }
            _ => unplaced.push(ctg),
        }
    }
    for items in groups.values_mut() {
        sort_ctg_models(items);
    }
    sort_ctg_models(&mut unplaced);
    (groups, unplaced)
}

fn sort_ctg_models(ctgs: &mut [CtgExportModel]) {
    ctgs.sort_by(|a, b| {
        a.chr_order
            .unwrap_or(i64::MAX)
            .cmp(&b.chr_order.unwrap_or(i64::MAX))
            .then_with(|| {
                a.anchor_start
                    .unwrap_or(i64::MAX)
                    .cmp(&b.anchor_start.unwrap_or(i64::MAX))
            })
            .then_with(|| a.id.cmp(&b.id))
    });
}

fn fragment_member(ctg: &CtgExportModel) -> Option<&CtgMemberModel> {
    let member = ctg.members.first()?;
    (ctg.members.len() == 1
        && !member.hidden
        && (member.instance_key.starts_with("n-fragment:")
            || member.instance_key.starts_with("manual-fragment:")))
    .then_some(member)
}

fn original_gap_between(
    left: &CtgExportModel,
    right: &CtgExportModel,
    sources: &HashMap<i64, String>,
) -> Option<i64> {
    let a = fragment_member(left)?;
    let b = fragment_member(right)?;
    if a.source_seq_id != b.source_seq_id
        || a.orient != b.orient
        || a.instance_key.rsplit_once(':')?.0 != b.instance_key.rsplit_once(':')?.0
    {
        return None;
    }
    let (start, end) = if a.orient == "-" {
        (b.source_end + 1, a.source_start - 1)
    } else {
        (a.source_end + 1, b.source_start - 1)
    };
    if end + 1 == start && a.instance_key.starts_with("manual-fragment:") {
        return Some(0); // Adjacent manual fragments do not introduce artificial Ns.
    }
    if end < start {
        return None;
    }
    let source = sources.get(&a.source_seq_id)?;
    let gap = source.as_bytes().get((start - 1) as usize..end as usize)?;
    gap.iter()
        .all(|b| matches!(b, b'N' | b'n'))
        .then_some(end - start + 1)
}

fn original_terminal_gap(
    ctg: &CtgExportModel,
    sources: &HashMap<i64, String>,
    before: bool,
) -> i64 {
    let Some(m) = fragment_member(ctg) else {
        return 0;
    };
    let Some(source) = sources.get(&m.source_seq_id) else {
        return 0;
    };
    let gap = if before != (m.orient == "-") {
        source.as_bytes().get(..(m.source_start - 1) as usize)
    } else {
        source.as_bytes().get(m.source_end as usize..)
    };
    gap.filter(|g| g.iter().all(|b| matches!(b, b'N' | b'n')))
        .map(|g| g.len() as i64)
        .unwrap_or(0)
}

fn merge_ctg_chunks_for_chr(
    chr_ctgs: &[CtgExportModel],
    source_sequences: &HashMap<i64, String>,
    element: ChrAgpElement,
) -> Result<Vec<CtgChunk>> {
    let mut merged = Vec::<CtgChunk>::new();
    let mut has_output = false;
    let mut last_component_is_gap = false;
    for (index, ctg) in chr_ctgs.iter().enumerate() {
        let chunks = build_ctg_chunks(ctg, source_sequences)?;
        if chunks.is_empty() {
            continue;
        }
        let original_gap = index
            .checked_sub(1)
            .and_then(|previous| original_gap_between(&chr_ctgs[previous], ctg, source_sequences));
        if has_output && !last_component_is_gap && original_gap != Some(0) {
            merged.push(CtgChunk::Gap {
                length: original_gap.unwrap_or(DEFAULT_CHR_GAP_BP),
                gap_type: "contig",
            });
            last_component_is_gap = true;
        }
        let start_index = if last_component_is_gap {
            chunks
                .iter()
                .take_while(|chunk| matches!(chunk, CtgChunk::Gap { .. }))
                .count()
        } else {
            0
        };
        if original_gap.is_none() {
            let length = original_terminal_gap(ctg, source_sequences, true);
            if length > 0 {
                merged.push(CtgChunk::Gap {
                    length,
                    gap_type: "scaffold",
                });
            }
        }
        for mut chunk in chunks.into_iter().skip(start_index) {
            // Keep the owning contig instead of matching potentially identical
            // source slices by name and coordinates after merging.
            if element == ChrAgpElement::Ctg
                && let CtgChunk::Sequence {
                    component_id,
                    component_start,
                    component_end,
                    orient,
                    sequence,
                } = &mut chunk
            {
                *component_id = ctg.export_id()?;
                *component_start = 1;
                *component_end = sequence.len() as i64;
                *orient = "+".into();
            }
            last_component_is_gap = matches!(chunk, CtgChunk::Gap { .. });
            merged.push(chunk);
        }
        if chr_ctgs
            .get(index + 1)
            .and_then(|next| original_gap_between(ctg, next, source_sequences))
            .is_none()
        {
            let length = original_terminal_gap(ctg, source_sequences, false);
            if length > 0 {
                merged.push(CtgChunk::Gap {
                    length,
                    gap_type: "scaffold",
                });
                last_component_is_gap = true;
            }
        }
        has_output = !merged.is_empty();
    }
    Ok(merged)
}

fn chr_un_object_name(ctg: &CtgExportModel) -> String {
    format!("ChrUN-{}", ctg.name)
}

fn write_fasta_records(output_path: &Path, records: &[(String, String)]) -> Result<()> {
    let mut file = File::create(output_path)
        .with_context(|| format!("failed to create {}", output_path.display()))?;
    for (header, sequence) in records {
        writeln!(file, ">{}", header)?;
        write_wrapped_sequence(&mut file, sequence, FASTA_WRAP_WIDTH)?;
    }
    Ok(())
}

fn write_wrapped_sequence(file: &mut File, sequence: &str, width: usize) -> Result<()> {
    if sequence.is_empty() {
        writeln!(file)?;
        return Ok(());
    }
    let mut offset = 0_usize;
    while offset < sequence.len() {
        let end = (offset + width).min(sequence.len());
        writeln!(file, "{}", &sequence[offset..end])?;
        offset = end;
    }
    Ok(())
}

fn build_export_output_path_named(
    project_db_path: &Path,
    project_id: i64,
    preferred_file_name: &str,
) -> Result<PathBuf> {
    let workspace_root = project_db_path.parent().ok_or_else(|| {
        anyhow::anyhow!(
            "failed to resolve workspace root from {}",
            project_db_path.display()
        )
    })?;
    let export_root = workspace_root
        .join("exports")
        .join(format!("project_{}", project_id));
    fs::create_dir_all(&export_root)
        .with_context(|| format!("failed to create {}", export_root.display()))?;
    let sanitized = sanitize_file_name(preferred_file_name);
    let mut candidate = export_root.join(&sanitized);
    if candidate.exists() {
        let timestamp = now_timestamp_string();
        let path = Path::new(&sanitized);
        let stem = path
            .file_stem()
            .and_then(|v| v.to_str())
            .unwrap_or("export");
        let ext = path
            .extension()
            .and_then(|v| v.to_str())
            .unwrap_or_default();
        let fallback_name = if ext.is_empty() {
            format!("{}_{}", stem, timestamp)
        } else {
            format!("{}_{}.{}", stem, timestamp, ext)
        };
        candidate = export_root.join(fallback_name);
    }
    Ok(candidate)
}

fn sanitize_file_name(value: &str) -> String {
    value
        .chars()
        .map(|ch| {
            if ch.is_ascii_alphanumeric() || ch == '_' || ch == '-' || ch == '.' {
                ch
            } else {
                '_'
            }
        })
        .collect::<String>()
}

fn load_project_name(conn: &Connection, project_id: i64) -> Result<String> {
    let project_name = conn.query_row(
        "SELECT name FROM project WHERE id = ?1",
        params![project_id],
        |row| row.get::<_, String>(0),
    )?;
    Ok(sanitize_file_name(&project_name))
}

fn insert_export_record(
    conn: &Connection,
    project_id: i64,
    export_type: &str,
    reference_chr_id: Option<i64>,
    assembly_ctg_id: Option<i64>,
    output_path: &Path,
    note: Option<&str>,
) -> Result<i64> {
    conn.execute(
        "INSERT INTO export_record (
            project_id,
            export_type,
            reference_chr_id,
            assembly_ctg_id,
            output_path,
            created_at,
            note
         ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
        params![
            project_id,
            export_type,
            reference_chr_id,
            assembly_ctg_id,
            output_path.to_string_lossy().to_string(),
            now_timestamp_string(),
            note.map(|value| value.to_string()),
        ],
    )?;
    Ok(conn.last_insert_rowid())
}

fn resolve_reference_chr_id(
    conn: &Connection,
    project_id: i64,
    chr_name: Option<&str>,
) -> Result<Option<i64>> {
    let Some(chr_name) = chr_name else {
        return Ok(None);
    };
    let value = conn
        .query_row(
            "SELECT rc.id
             FROM project p
             JOIN reference_chr rc ON rc.reference_genome_id = p.reference_genome_id
             WHERE p.id = ?1
               AND rc.chr_name = ?2",
            params![project_id, chr_name],
            |row| row.get::<_, i64>(0),
        )
        .optional()?;
    Ok(value)
}

fn now_timestamp_string() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_secs())
        .unwrap_or(0);
    secs.to_string()
}

fn fai_entry_matches_record(file: &mut File, offset: u64, expected_name: &str) -> Result<bool> {
    if offset == 0 || offset > file.metadata()?.len() {
        return Ok(false);
    }
    // The offset points to sequence bases, immediately after the header line.
    // Search only the preceding header, allowing descriptions and CRLF input.
    const MAX_HEADER_BYTES: u64 = 64 * 1024;
    let lower_bound = offset.saturating_sub(MAX_HEADER_BYTES);
    let mut cursor = offset - 1;
    let mut header_start = None;
    while cursor > lower_bound {
        let start = cursor.saturating_sub(4096).max(lower_bound);
        let mut chunk = vec![0; (cursor - start) as usize];
        file.seek(SeekFrom::Start(start))?;
        file.read_exact(&mut chunk)?;
        if let Some(index) = chunk.iter().rposition(|byte| *byte == b'\n') {
            header_start = Some(start + index as u64 + 1);
            break;
        }
        cursor = start;
    }
    let Some(header_start) = header_start.or((cursor == 0).then_some(0)) else {
        return Ok(false);
    };
    let mut header = vec![0; (offset - header_start) as usize];
    file.seek(SeekFrom::Start(header_start))?;
    file.read_exact(&mut header)?;
    if !header.starts_with(b">") || !header.ends_with(b"\n") {
        return Ok(false);
    }
    let name = header[1..]
        .split(|byte| byte.is_ascii_whitespace())
        .next()
        .unwrap_or_default();
    Ok(name == expected_name.as_bytes())
}

/// Random-access FASTA read through a samtools-style index. Returns `None` when
/// the index is absent, unparsable, stale, or does not cover every requested
/// name so the caller can fall back to the streaming scan.
fn load_named_sequences_via_fai(
    fasta_path: &Path,
    needed_names: &HashSet<String>,
) -> Result<Option<HashMap<String, String>>> {
    if needed_names.is_empty() {
        return Ok(Some(HashMap::new()));
    }
    let mut index_path = fasta_path.as_os_str().to_owned();
    index_path.push(".fai");
    let index_path = PathBuf::from(index_path);
    if !index_path.is_file() {
        return Ok(None);
    }
    let index = match std::fs::read_to_string(&index_path)
        .ok()
        .map(|text| parse_fai_index(&text))
    {
        Some(index) if !index.is_empty() => index,
        _ => return Ok(None),
    };
    let mut file = File::open(fasta_path)
        .with_context(|| format!("failed to open fasta {}", fasta_path.display()))?;
    let mut found = HashMap::with_capacity(needed_names.len());
    for name in needed_names {
        let Some(entry) = index.get(name) else {
            // Keep the historical full-scan behavior for unindexed names.
            return Ok(None);
        };
        let Some(sequence) = read_indexed_record(&mut file, fasta_path, name, entry)? else {
            return Ok(None);
        };
        found.insert(name.clone(), sequence);
    }
    Ok(Some(found))
}

fn read_indexed_record(
    file: &mut File,
    fasta_path: &Path,
    name: &str,
    entry: &FaiEntry,
) -> Result<Option<String>> {
    if entry.offset == 0 || entry.line_width < entry.line_bases {
        return Ok(None);
    }
    if !fai_entry_matches_record(file, entry.offset, name)? {
        return Ok(None);
    }
    // A record must start right after a line break, otherwise the entry does
    // not describe this file and the scan below is authoritative.
    let mut previous = [0_u8; 1];
    file.seek(SeekFrom::Start(entry.offset - 1))?;
    if file.read(&mut previous)? != 1 || !matches!(previous[0], b'\n' | b'\r') {
        return Ok(None);
    }
    let terminator = entry.line_width - entry.line_bases;
    let full_lines = entry.length / entry.line_bases;
    let remainder = entry.length % entry.line_bases;
    let bytes = if remainder == 0 {
        full_lines * entry.line_width
    } else {
        full_lines * entry.line_width + remainder + terminator
    };
    file.seek(SeekFrom::Start(entry.offset))?;
    let mut buffer = Vec::new();
    Read::take(&mut *file, bytes)
        .read_to_end(&mut buffer)
        .with_context(|| format!("failed to read {}", fasta_path.display()))?;
    let mut next = [0_u8; 1];
    let boundary = match file.read(&mut next) {
        Ok(1) => Some(next[0]),
        _ => None,
    };
    if !matches!(boundary, None | Some(b'>') | Some(b'\n') | Some(b'\r')) {
        return Ok(None);
    }
    let Ok(text) = String::from_utf8(buffer) else {
        return Ok(None);
    };
    let sequence: String = text.chars().filter(|ch| !ch.is_whitespace()).collect();
    if sequence.len() as u64 != entry.length {
        // The index does not describe this file; scan it instead.
        return Ok(None);
    }
    Ok(Some(sequence))
}

fn parse_fai_index(text: &str) -> HashMap<String, FaiEntry> {
    let mut index = HashMap::new();
    for line in text.lines() {
        let mut fields = line.trim_end().split('\t');
        let Some(name) = fields.next().filter(|name| !name.is_empty()) else {
            continue;
        };
        let (Some(length), Some(offset), Some(line_bases), Some(line_width)) =
            (fields.next(), fields.next(), fields.next(), fields.next())
        else {
            continue;
        };
        let (Ok(length), Ok(offset), Ok(line_bases), Ok(line_width)) = (
            length.parse::<u64>(),
            offset.parse::<u64>(),
            line_bases.parse::<u64>(),
            line_width.parse::<u64>(),
        ) else {
            continue;
        };
        if line_bases == 0 || line_width < line_bases {
            continue;
        }
        index.insert(
            name.to_string(),
            FaiEntry {
                length,
                offset,
                line_bases,
                line_width,
            },
        );
    }
    index
}

/// Read one source slice without loading an entire chromosome. Invalid/missing
/// indexes retain the authoritative streaming reader used by ordinary exports.
pub(crate) fn load_fasta_source_interval(
    path: &Path,
    name: &str,
    start: i64,
    end: i64,
) -> Result<String> {
    if start <= 0 || end < start {
        bail!("invalid FASTA source interval {start}..{end}");
    }
    let indexed = || -> Result<Option<String>> {
        let text = match fs::read_to_string(format!("{}.fai", path.display())) {
            Ok(text) => text,
            Err(_) => return Ok(None),
        };
        let index = parse_fai_index(&text);
        let Some(entry) = index.get(name) else {
            return Ok(None);
        };
        if end as u64 > entry.length || entry.offset == 0 {
            return Ok(None);
        }
        let mut file = File::open(path)?;
        if !fai_entry_matches_record(&mut file, entry.offset, name)? {
            return Ok(None);
        }
        let first = entry.offset
            + (start as u64 - 1) / entry.line_bases * entry.line_width
            + (start as u64 - 1) % entry.line_bases;
        let last = entry.offset
            + (end as u64 - 1) / entry.line_bases * entry.line_width
            + (end as u64 - 1) % entry.line_bases
            + 1;
        file.seek(SeekFrom::Start(first))?;
        let mut bytes = Vec::new();
        Read::take(&mut file, last - first).read_to_end(&mut bytes)?;
        bytes.retain(|byte| !matches!(*byte, b'\r' | b'\n'));
        if bytes.len() != (end - start + 1) as usize
            || !bytes
                .iter()
                .all(|byte| b"ACGTRYSWKMBDHVN".contains(&byte.to_ascii_uppercase()))
        {
            return Ok(None);
        }
        Ok(Some(String::from_utf8(bytes)?.to_ascii_uppercase()))
    };
    if let Some(sequence) = indexed()? {
        return Ok(sequence);
    }
    let records = load_named_sequences_from_fasta(path, &HashSet::from([name.to_string()]))?;
    let sequence = &records[name];
    if end as usize > sequence.len() {
        bail!("FASTA source slice exceeds {name}");
    }
    Ok(sequence[(start - 1) as usize..end as usize].to_ascii_uppercase())
}

pub(crate) fn load_named_sequences_from_fasta(
    fasta_path: &Path,
    needed_names: &HashSet<String>,
) -> Result<HashMap<String, String>> {
    if let Some(loaded) = load_named_sequences_via_fai(fasta_path, needed_names)? {
        return Ok(loaded);
    }
    let file = File::open(fasta_path)
        .with_context(|| format!("failed to open fasta {}", fasta_path.display()))?;
    let reader = BufReader::new(file);

    let mut found = HashMap::<String, String>::new();
    let mut current_name: Option<String> = None;
    let mut current_seq = String::new();

    for line in reader.lines() {
        let line = line.with_context(|| format!("failed to read {}", fasta_path.display()))?;
        if let Some(rest) = line.strip_prefix('>') {
            if let Some(name) = current_name.take() {
                if needed_names.contains(&name) {
                    found.insert(name, std::mem::take(&mut current_seq));
                } else {
                    current_seq.clear();
                }
            }
            let seq_name = rest
                .split_whitespace()
                .next()
                .unwrap_or_default()
                .to_string();
            if needed_names.contains(&seq_name) {
                current_name = Some(seq_name);
            } else {
                current_name = None;
            }
            continue;
        }
        if current_name.is_some() {
            current_seq.push_str(line.trim());
        }
    }
    if let Some(name) = current_name.take()
        && needed_names.contains(&name)
    {
        found.insert(name, current_seq);
    }

    let missing = needed_names
        .iter()
        .filter(|name| !found.contains_key(*name))
        .cloned()
        .collect::<Vec<_>>();
    if !missing.is_empty() {
        bail!(
            "failed to find {} sequence(s) in fasta {}: {}",
            missing.len(),
            fasta_path.display(),
            missing.join(", ")
        );
    }
    Ok(found)
}

#[cfg(test)]
mod tests {
    use super::{
        CtgExportModel, CtgMemberModel, ExportChrAgpParams, ExportChrFastaParams,
        ExportCtgAgpParams, ExportCtgFastaParams, ExportFinalPathFastaParams,
        ExportProjectFinalPathFastaParams, FinalPathExportSegment, FinalPathFastaRecord,
        ListExportRecordsParams, build_final_path_sequence, export_chr_agp_with_connection,
        export_chr_fasta_with_connection, export_ctg_agp_with_connection,
        export_ctg_fasta_with_connection, export_final_path_fasta_with_connection,
        export_project_final_path_fasta_with_connection, list_export_records_with_connection,
        load_named_sequences_from_fasta,
    };
    use crate::db::init_workspace_schema;
    use rusqlite::{Connection, params};
    use std::{
        collections::{HashMap, HashSet},
        fs,
        path::{Path, PathBuf},
    };
    use tempfile::tempdir;

    fn write_indexed_fasta(
        path: &Path,
        records: &[(&str, String)],
        line_bases: usize,
        crlf: bool,
    ) -> HashMap<String, String> {
        let newline = if crlf { "\r\n" } else { "\n" };
        let mut fasta = String::new();
        let mut index = String::new();
        for (name, sequence) in records {
            fasta.push('>');
            fasta.push_str(name);
            fasta.push_str(newline);
            index.push_str(&format!(
                "{name}\t{}\t{}\t{line_bases}\t{}\n",
                sequence.len(),
                fasta.len(),
                line_bases + newline.len()
            ));
            for chunk in sequence.as_bytes().chunks(line_bases) {
                fasta.push_str(std::str::from_utf8(chunk).unwrap());
                fasta.push_str(newline);
            }
        }
        fs::write(path, fasta).unwrap();
        fs::write(format!("{}.fai", path.display()), index).unwrap();
        records
            .iter()
            .map(|(name, sequence)| (name.to_string(), sequence.clone()))
            .collect()
    }

    fn agp_fixture() -> (tempfile::TempDir, std::path::PathBuf, Connection) {
        let temp = tempdir().unwrap();
        let db = temp.path().join("project.sqlite");
        let conn = super::open_workspace_db(&db).unwrap();
        conn.execute_batch("
            INSERT INTO reference_genome(id,name,species_name,assembly_label,fasta_path,fai_path)
                VALUES(1,'ref','test','v1','missing-reference.fa','missing.fai');
            INSERT INTO reference_chr(id,reference_genome_id,chr_name,chr_order,length)
                VALUES(1,1,'refChr',1,100);
            INSERT INTO dataset(id,name,assembler,fasta_path,fai_path)
                VALUES(1,'primary','asm','missing-primary.fa','missing.fai'),
                      (2,'support','asm','missing-support.fa','missing.fai');
            INSERT INTO source_seq(id,dataset_id,seq_name,seq_order,length)
                VALUES(1,1,'tigA',1,10),(2,2,'tigB',1,20);
            INSERT INTO project(id,name,version,reference_genome_id,primary_dataset_id,created_at)
                VALUES(1,'test',1,1,1,'0'),(2,'other',1,1,1,'0');
            INSERT INTO project_dataset(project_id,dataset_id,dataset_role,display_order)
                VALUES(1,1,'primary',1),(1,2,'support',2),(2,1,'primary',1);
            INSERT INTO assembly_seq(id,project_id,source_seq_id,orient,source_start,source_end,created_at)
                VALUES(1,1,1,'-',3,8,'0');
            INSERT INTO assembly_ctg(id,project_id,assembly_seq_id,name,created_at)
                VALUES(1,1,1,'renamed-ctg','0');
        ").unwrap();
        (temp, db, conn)
    }

    #[test]
    fn server_source_export_matches_lgz_soft_mask_and_iupac_on_both_strands() {
        let segment = |start, end| FinalPathExportSegment::Source {
            dataset_name: "ds".into(),
            contig_name: "contig".into(),
            start,
            end,
        };
        let sources = HashMap::from([(1, "xaCGtryswkmbdhvnx".into())]);
        let ids = HashMap::from([(("ds".into(), "contig".into()), 1)]);
        let sequence = build_final_path_sequence(
            &[segment(2, 16), segment(16, 2)],
            &HashMap::new(),
            &sources,
            &HashMap::new(),
            &ids,
            &HashMap::new(),
        )
        .unwrap();
        assert_eq!(sequence, "ACGTRYSWKMBDHVNNBDHVKMWSRYACGT");
    }

    #[test]
    fn final_path_agp_preserves_current_ranges_orientation_gaps_and_reference_without_fasta() {
        let (_temp, db, conn) = agp_fixture();
        let records = vec![
            super::FinalPathFastaRecord {
                chr_name: "Chr01A".into(),
                final_path_segments: vec![
                    super::FinalPathExportSegment::Source {
                        dataset_name: "support".into(),
                        contig_name: "tigB".into(),
                        start: 12,
                        end: 9,
                    },
                    super::FinalPathExportSegment::Gap { gap_size_bp: 7 },
                    super::FinalPathExportSegment::Ctg {
                        assembly_ctg_id: 1,
                        start: 5,
                        end: 2,
                    },
                    super::FinalPathExportSegment::RefSegment {
                        reference_chr_name: "refChr".into(),
                        member_start_bp: 21,
                        member_end_bp: 40,
                        start: 8,
                        end: 5,
                    },
                ],
            },
            super::FinalPathFastaRecord {
                chr_name: "Chr01B".into(),
                final_path_segments: vec![super::FinalPathExportSegment::Source {
                    dataset_name: "primary".into(),
                    contig_name: "tigA".into(),
                    start: 2,
                    end: 4,
                }],
            },
        ];
        let text = super::build_final_path_agp(&conn, 1, &records).unwrap();
        assert_eq!(
            text,
            "##agp-version 2.1\n\
Chr01A\t1\t4\t1\tW\tsupport:tigB\t9\t12\t-\n\
Chr01A\t5\t11\t2\tN\t7\tcontig\tno\tna\n\
Chr01A\t12\t15\t3\tW\tprimary:tigA\t4\t7\t-\n\
Chr01A\t16\t19\t4\tW\tref:ref:refChr\t25\t28\t-\n\
Chr01B\t1\t3\t1\tW\tprimary:tigA\t2\t4\t+\n"
        );
        // Reconstruct each object from AGP and compare to the existing FASTA
        // assembler using the same path (non-palindromic sources expose flips).
        let sources = HashMap::from([
            (1, "ACGTTAGCGA".to_string()),
            (2, "TACCGAGTTACGGTACCGTA".to_string()),
        ]);
        let references = HashMap::from([("refChr".to_string(), "ACGTG".repeat(20))]);
        let ids = HashMap::from([
            (("primary".to_string(), "tigA".to_string()), 1),
            (("support".to_string(), "tigB".to_string()), 2),
        ]);
        let ctgs = super::load_ctg_models(&conn, 1, None, None, false)
            .unwrap()
            .into_iter()
            .map(|ctg| (ctg.id, ctg))
            .collect();
        for record in &records {
            let mut reconstructed = String::new();
            for line in text.lines().skip(1) {
                let fields = line.split('\t').collect::<Vec<_>>();
                if fields[0] != record.chr_name {
                    continue;
                }
                if fields[4] == "N" {
                    reconstructed.push_str(&"N".repeat(fields[5].parse().unwrap()));
                } else {
                    let source = match fields[5] {
                        "primary:tigA" => &sources[&1],
                        "support:tigB" => &sources[&2],
                        "ref:ref:refChr" => &references["refChr"],
                        _ => panic!("unexpected component"),
                    };
                    reconstructed.push_str(
                        &super::slice_and_orient(
                            source,
                            fields[6].parse().unwrap(),
                            fields[7].parse().unwrap(),
                            fields[8],
                        )
                        .unwrap(),
                    );
                }
            }
            assert_eq!(
                reconstructed,
                super::build_final_path_sequence(
                    &record.final_path_segments,
                    &ctgs,
                    &sources,
                    &references,
                    &ids,
                    &HashMap::new(),
                )
                .unwrap()
            );
        }
        let output_path = db.parent().unwrap().join("exports/nested/project.agp");
        super::export_project_final_path_agp(
            &db,
            1,
            &super::ExportProjectFinalPathFastaParams {
                output_path: output_path.clone(),
                records: records.clone(),
            },
        )
        .unwrap();
        assert_eq!(fs::read_to_string(output_path).unwrap(), text);
        let single = db.parent().unwrap().join("single.agp");
        super::export_final_path_agp(
            &db,
            1,
            &super::ExportFinalPathFastaParams {
                chr_name: records[0].chr_name.clone(),
                output_path: single.clone(),
                final_path_segments: records[0].final_path_segments.clone(),
            },
        )
        .unwrap();
        assert!(!fs::read_to_string(single).unwrap().contains("Chr01B"));
        // Same source interval is independent of the display/member orientation.
        let positive = super::build_final_path_agp(
            &conn,
            1,
            &[super::FinalPathFastaRecord {
                chr_name: "Chr02".into(),
                final_path_segments: vec![super::FinalPathExportSegment::Ctg {
                    assembly_ctg_id: 1,
                    start: 2,
                    end: 5,
                }],
            }],
        )
        .unwrap();
        assert!(positive.contains("\tW\tprimary:tigA\t4\t7\t+"));
    }

    #[test]
    fn final_path_agp_rejects_invalid_ranges_and_foreign_ctgs_before_writing() {
        let (_temp, db, conn) = agp_fixture();
        let valid = super::FinalPathExportSegment::Source {
            dataset_name: "primary".into(),
            contig_name: "tigA".into(),
            start: 1,
            end: 4,
        };
        for segment in [
            super::FinalPathExportSegment::Source {
                dataset_name: "primary".into(),
                contig_name: "tigA".into(),
                start: 0,
                end: 4,
            },
            super::FinalPathExportSegment::Source {
                dataset_name: "primary".into(),
                contig_name: "tigA".into(),
                start: 1,
                end: 11,
            },
            super::FinalPathExportSegment::Source {
                dataset_name: "missing".into(),
                contig_name: "tigA".into(),
                start: 1,
                end: 4,
            },
            super::FinalPathExportSegment::Ctg {
                assembly_ctg_id: 1,
                start: 1,
                end: 7,
            },
            super::FinalPathExportSegment::Gap { gap_size_bp: 0 },
            super::FinalPathExportSegment::Gap { gap_size_bp: -1 },
            super::FinalPathExportSegment::RefSegment {
                reference_chr_name: "refChr".into(),
                member_start_bp: 21,
                member_end_bp: 40,
                start: 1,
                end: 21,
            },
        ] {
            let output_path = db.parent().unwrap().join("keep.agp");
            fs::write(&output_path, "keep").unwrap();
            assert!(
                super::export_final_path_agp(
                    &db,
                    1,
                    &super::ExportFinalPathFastaParams {
                        chr_name: "Chr01".into(),
                        output_path: output_path.clone(),
                        final_path_segments: vec![valid.clone(), segment],
                    }
                )
                .is_err()
            );
            assert_eq!(fs::read_to_string(output_path).unwrap(), "keep");
        }
        let record = super::FinalPathFastaRecord {
            chr_name: "Chr01".into(),
            final_path_segments: vec![valid.clone()],
        };
        assert!(super::build_final_path_agp(&conn, 1, &[]).is_err());
        assert!(super::build_final_path_agp(&conn, 1, &[record.clone(), record.clone()]).is_err());
        for chr in ["", "bad\tname", "#comment"] {
            assert!(
                super::build_final_path_agp(
                    &conn,
                    1,
                    &[super::FinalPathFastaRecord {
                        chr_name: chr.into(),
                        ..record.clone()
                    }]
                )
                .is_err()
            );
        }
        assert!(
            super::build_final_path_agp(
                &conn,
                1,
                &[super::FinalPathFastaRecord {
                    final_path_segments: vec![],
                    ..record.clone()
                }]
            )
            .is_err()
        );
        assert!(
            super::build_final_path_agp(
                &conn,
                2,
                &[super::FinalPathFastaRecord {
                    final_path_segments: vec![super::FinalPathExportSegment::Ctg {
                        assembly_ctg_id: 1,
                        start: 1,
                        end: 4
                    }],
                    ..record.clone()
                }]
            )
            .is_err()
        );
        conn.execute("UPDATE source_seq SET seq_name = 'tigA' WHERE id = 2", [])
            .unwrap();
        let shared_name = super::FinalPathFastaRecord {
            final_path_segments: vec![
                valid,
                super::FinalPathExportSegment::Source {
                    dataset_name: "support".into(),
                    contig_name: "tigA".into(),
                    start: 1,
                    end: 4,
                },
            ],
            ..record
        };
        let layout = super::build_final_path_agp(&conn, 1, &[shared_name]).unwrap();
        assert!(layout.contains("\tW\tprimary:tigA\t1\t4\t+"));
        assert!(layout.contains("\tW\tsupport:tigA\t1\t4\t+"));
    }

    #[test]
    fn paired_agp_rebuilds_each_haplotype_from_unique_full_forward_components() {
        use super::{
            FinalPathExportSegment as Seg, FinalPathFastaRecord as Record,
            export_final_path_agp_bundle,
        };
        use sha2::{Digest, Sha256};
        let (temp, db, conn) = agp_fixture();
        let root = temp.path();
        let patch = b"ACRY";
        let sha = format!("{:x}", Sha256::digest(patch));
        let object = b">tigA\nTGCAR\n";
        let version = format!("{:x}", Sha256::digest(object));
        let alias = format!("@cgat.auto:{version}:Tool A");
        conn.execute(
            "INSERT INTO project_refinement_patch VALUES (1,?1,?2)",
            params![sha, patch.as_slice()],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO project_auto_version_object VALUES (?1,?2)",
            params![version, object.as_slice()],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO project_auto_source VALUES (1,?1,'tigA','Tool A',5,?2)",
            params![alias, version],
        )
        .unwrap();
        conn.execute_batch("UPDATE source_seq SET seq_name='tigA' WHERE id=2; UPDATE dataset SET name='asm A__1',display_name='wrong alias' WHERE id=2;").unwrap();
        for (id, name, seq) in [
            (1, "main.fa", "ACGTryswkN"),
            (2, "other.fa", "TCGACGTACGTACGTACGTA"),
        ] {
            let path = root.join(name);
            if id == 1 {
                write_indexed_fasta(&path, &[("tigA", seq.into())], 5, true);
            } else {
                fs::write(&path, format!(">unused\nACGT\n>tigA\n{seq}\n")).unwrap();
            }
            conn.execute(
                "INSERT INTO source_seq_locator(source_seq_id,fasta_path) VALUES(?1,?2)",
                params![id, path.to_str()],
            )
            .unwrap();
        }
        let r = root.join("ref.fa");
        fs::write(&r, format!(">refChr\n{}\n", "TACRY".repeat(20))).unwrap();
        conn.execute(
            "INSERT INTO reference_chr_locator(reference_chr_id,fasta_path) VALUES(1,?1)",
            [r.to_str()],
        )
        .unwrap();
        let source = |ds: &str, start, end| Seg::Source {
            dataset_name: ds.into(),
            contig_name: "tigA".into(),
            start,
            end,
        };
        let a = Record {
            chr_name: "Chr01A".into(),
            final_path_segments: vec![
                source("primary", 7, 2),
                Seg::Gap { gap_size_bp: 3 },
                source("asm A__1", 2, 6),
                Seg::Ctg {
                    assembly_ctg_id: 1,
                    start: 6,
                    end: 1,
                },
                Seg::RefSegment {
                    reference_chr_name: "refChr".into(),
                    member_start_bp: 2,
                    member_end_bp: 9,
                    start: 8,
                    end: 3,
                },
                Seg::RefinementPatch {
                    sha256: sha.clone(),
                    start: 4,
                    end: 1,
                },
                source(&alias, 5, 2),
            ],
        };
        let b = Record {
            chr_name: "Chr01B".into(),
            final_path_segments: vec![source("primary", 1, 4)],
        };
        let dest = root.join("all.agp");
        let params = ExportProjectFinalPathFastaParams {
            output_path: dest.clone(),
            records: vec![a, b.clone()],
        };
        let paths = export_final_path_agp_bundle(&db, 1, &params).unwrap();
        assert_eq!(paths, vec![dest.clone(), root.join("all.components.fa")]);
        let fasta = fs::read_to_string(&paths[1]).unwrap();
        assert!(fasta.contains(r#"origin={"id":"tigA","source":"asm A__1"}"#));
        let mut components = HashMap::new();
        for record in fasta.split('>').skip(1) {
            let (header, seq) = record.split_once('\n').unwrap();
            let id = header.split_ascii_whitespace().next().unwrap();
            assert!(
                components
                    .insert(id, seq.lines().collect::<String>())
                    .is_none()
            );
        }
        assert_eq!(components.len(), 5);
        assert_eq!(components["primary:tigA"], "ACGTryswkN");
        assert_eq!(components["asm%20A__1:tigA"].len(), 20);
        assert_eq!(components["ref:ref:refChr"].len(), 100);
        assert_eq!(
            components[format!("auto:Tool%20A:tigA:{version}").as_str()],
            "TGCAR"
        );
        assert_eq!(components[format!("refine-{sha}").as_str()], "ACRY");
        let layout = fs::read_to_string(dest).unwrap();
        assert_eq!(
            layout,
            super::build_final_path_agp(&conn, 1, &params.records).unwrap()
        );
        let mut rebuilt = HashMap::<String, String>::new();
        for row in layout.lines().filter(|l| !l.starts_with('#')) {
            let f: Vec<_> = row.split('\t').collect();
            let seq = rebuilt.entry(f[0].into()).or_default();
            assert_eq!(f[1].parse::<usize>().unwrap(), seq.len() + 1);
            if f[4] == "N" {
                seq.push_str(&"N".repeat(f[5].parse().unwrap()));
            } else {
                let part =
                    &components[f[5]][f[6].parse::<usize>().unwrap() - 1..f[7].parse().unwrap()];
                if f[8] == "-" {
                    seq.push_str(&super::reverse_complement_iupac(part));
                } else {
                    seq.push_str(part);
                }
            }
            assert_eq!(f[2].parse::<usize>().unwrap(), seq.len());
        }
        for (chr, seq) in super::build_final_path_fasta_records(&conn, 1, &params.records).unwrap()
        {
            assert_eq!(seq, rebuilt[&chr]);
        }
        let single = ExportProjectFinalPathFastaParams {
            output_path: root.join("single.agp"),
            records: vec![b],
        };
        let paths = export_final_path_agp_bundle(&db, 1, &single).unwrap();
        assert_eq!(
            fs::read_to_string(&paths[1]).unwrap(),
            ">primary:tigA\nACGTryswkN\n"
        );
    }

    #[test]
    fn paired_agp_does_not_publish_incomplete_files_or_replace_existing_outputs() {
        let (temp, db, _conn) = agp_fixture();
        let agp = temp.path().join("path.agp");
        let fa = temp.path().join("path.components.fa");
        let params = ExportProjectFinalPathFastaParams {
            output_path: agp.clone(),
            records: vec![super::FinalPathFastaRecord {
                chr_name: "chr1".into(),
                final_path_segments: vec![FinalPathExportSegment::Source {
                    dataset_name: "primary".into(),
                    contig_name: "tigA".into(),
                    start: 1,
                    end: 2,
                }],
            }],
        };
        assert!(super::export_final_path_agp_bundle(&db, 1, &params).is_err());
        assert!(!agp.exists() && !fa.exists());
        fs::write(&fa, "existing").unwrap();
        assert!(super::export_final_path_agp_bundle(&db, 1, &params).is_err());
        assert!(super::export_project_final_path_agp(&db, 1, &params).is_err());
        assert_eq!(fs::read_to_string(&fa).unwrap(), "existing");
        assert!(!agp.exists());
    }

    #[test]
    fn indexed_fasta_read_matches_streaming_scan_for_wrapped_and_crlf_inputs() {
        let temp = tempdir().unwrap();
        for (line_bases, crlf) in [(60_usize, false), (60, true), (7, false), (11, true)] {
            let path = temp.path().join(format!("ref-{line_bases}-{crlf}.fa"));
            let records = vec![
                ("chr01", "ACGTN".repeat(31)),
                ("chr02", "NNNNACGTTT".repeat(9)),
                ("chr03", "G".repeat(5)),
            ];
            let expected = write_indexed_fasta(&path, &records, line_bases, crlf);
            for name in ["chr01", "chr02", "chr03"] {
                let names = HashSet::from([name.to_string()]);
                let loaded = load_named_sequences_from_fasta(&path, &names).unwrap();
                assert_eq!(
                    loaded[name], expected[name],
                    "{name} line_bases={line_bases}"
                );
            }
            let all = HashSet::from(["chr01".to_string(), "chr03".to_string()]);
            assert_eq!(
                load_named_sequences_from_fasta(&path, &all).unwrap(),
                HashMap::from([
                    ("chr01".to_string(), expected["chr01"].clone()),
                    ("chr03".to_string(), expected["chr03"].clone()),
                ])
            );
        }
    }

    #[test]
    fn indexed_fasta_read_never_scans_unrequested_records() {
        let temp = tempdir().unwrap();
        let path = temp.path().join("ref.fa");
        let sequence = "ACGT".repeat(40);
        let mut fasta = format!(">chr01\n{sequence}\n").into_bytes();
        let mut index = format!("chr01\t{}\t7\t160\t161\n", sequence.len());
        // A later record that is not valid UTF-8 can only be reached by a scan.
        fasta.extend_from_slice(b">chr02\n");
        index.push_str(&format!("chr02\t{}\t{}\t80\t81\n", 80, fasta.len()));
        fasta.extend_from_slice(&[b'A'; 40]);
        fasta.push(0x80);
        fasta.extend_from_slice(&[b'A'; 39]);
        fasta.push(b'\n');
        fs::write(&path, fasta).unwrap();
        fs::write(format!("{}.fai", path.display()), index).unwrap();
        let names = HashSet::from(["chr01".to_string()]);
        let loaded = load_named_sequences_from_fasta(&path, &names).unwrap();
        assert_eq!(loaded["chr01"], sequence);
    }

    #[test]
    fn incomplete_or_stale_fasta_index_falls_back_to_the_scan() {
        let temp = tempdir().unwrap();
        let path = temp.path().join("ref.fa");
        let sequence = "ACGTN".repeat(20);
        let records = vec![("chr01", sequence.clone())];
        write_indexed_fasta(&path, &records, 60, false);

        // Entry missing from the index.
        fs::write(format!("{}.fai", path.display()), "").unwrap();
        let names = HashSet::from(["chr01".to_string()]);
        assert_eq!(
            load_named_sequences_from_fasta(&path, &names).unwrap()["chr01"],
            sequence
        );

        // Stale offset/length must not produce a truncated or shifted sequence.
        fs::write(format!("{}.fai", path.display()), "chr01\t10\t0\t60\t61\n").unwrap();
        assert_eq!(
            load_named_sequences_from_fasta(&path, &names).unwrap()["chr01"],
            sequence
        );

        // Names absent from the file still report the historical error.
        fs::write(format!("{}.fai", path.display()), "").unwrap();
        let missing = HashSet::from(["chr99".to_string()]);
        assert!(load_named_sequences_from_fasta(&path, &missing).is_err());
    }

    #[test]
    fn reordered_same_length_records_do_not_trust_stale_fai_offsets() {
        let temp = tempdir().unwrap();
        let path = temp.path().join("ref.fa");
        write_indexed_fasta(
            &path,
            &[("chr01", "AAAA".into()), ("chr02", "CCCC".into())],
            4,
            false,
        );
        fs::write(&path, ">chr02\nCCCC\n>chr01\nAAAA\n").unwrap();
        let names = HashSet::from(["chr01".to_string()]);
        assert_eq!(
            load_named_sequences_from_fasta(&path, &names).unwrap()["chr01"],
            "AAAA"
        );
    }

    #[test]
    fn cli_assembly_ids_detect_alias_collisions_without_stripping_raw_source_prefixes() {
        let (_temp, _db, conn) = agp_fixture();
        let mut ctgs = super::load_ctg_models(&conn, 1, None, None, false).unwrap();
        ctgs[0].name = "tigA".into();
        let mut alias = ctgs[0].clone();
        alias.id = 2;
        alias.name = "primary:tigA".into();
        ctgs.push(alias);
        assert!(super::validate_assembly_ids(&ctgs).is_err());
        ctgs[1].members[0].source_seq_name = "primary:tigA".into();
        assert_eq!(ctgs[1].export_id().unwrap(), "primary:primary%3AtigA");
        super::validate_assembly_ids(&ctgs).unwrap();
    }

    #[test]
    fn split_source_chromosome_export_restores_original_gaps_on_both_strands() {
        for orient in ["+", "-"] {
            let conn = Connection::open_in_memory().unwrap();
            let sequence = "NACNTNNGGN";
            crate::source_fragments::tests::seed(&conn, sequence, orient);
            conn.execute("UPDATE assembly_ctg SET name='primary:' || name", [])
                .unwrap();
            crate::source_fragments::split_new_source_instances(&conn, 1, 0).unwrap();
            let ctgs = super::load_ctg_models(&conn, 1, Some("Chr01"), None, false).unwrap();
            let sources = HashMap::from([(1, sequence.to_string())]);
            let chunks =
                super::merge_ctg_chunks_for_chr(&ctgs, &sources, super::ChrAgpElement::Seq)
                    .unwrap();
            let expected = if orient == "+" {
                sequence.into()
            } else {
                super::reverse_complement(sequence)
            };
            assert_eq!(super::chunks_to_sequence(&chunks), expected);
            assert_eq!(super::chunks_total_length(&chunks), 10);
            let rows = super::chunks_to_agp_rows("Chr01", &chunks);
            assert!(
                rows.iter()
                    .any(|row| row.contains("\tW\tprimary:scaffold\t2\t3\t"))
            );
            let assembled =
                super::merge_ctg_chunks_for_chr(&ctgs, &sources, super::ChrAgpElement::Ctg)
                    .unwrap();
            let assembled_rows = super::chunks_to_agp_rows("Chr01", &assembled);
            assert!(
                assembled_rows
                    .iter()
                    .any(|row| row.contains("\tW\tprimary:scaffold%5B2-3%5D%40Chr01\t1\t2\t+"))
            );
            assert_eq!(rows.last().unwrap().split('\t').nth(2), Some("10"));
            assert!(
                rows.iter()
                    .any(|row| row.contains("\tN\t2\t") || row.contains("\tU\t2\t"))
            );
        }
    }

    #[test]
    fn exports_fasta_agp_and_records_history() {
        let temp = tempdir().unwrap();
        let workspace_root = temp.path().join("workspace");
        fs::create_dir_all(workspace_root.join("data/datasets")).unwrap();
        fs::create_dir_all(workspace_root.join("data/reference")).unwrap();

        let ds_fa = workspace_root.join("data/datasets/ds.fa");
        fs::write(
            &ds_fa,
            ">tigA\nAAAAAA\n>tigB\nCCCCCC\n>tigC\nGGGGGG\n>tigD\nTTTTTT\n",
        )
        .unwrap();
        fs::write(workspace_root.join("data/datasets/ds.fa.fai"), "").unwrap();
        fs::write(
            workspace_root.join("data/reference/ref.fa"),
            ">Chr01\nACGT\n",
        )
        .unwrap();
        fs::write(workspace_root.join("data/reference/ref.fa.fai"), "").unwrap();

        let db_path = workspace_root.join("project.sqlite");
        let mut conn = Connection::open(&db_path).unwrap();
        init_workspace_schema(&conn).unwrap();

        conn.execute(
            "INSERT INTO reference_genome (id, name, species_name, assembly_label, fasta_path, fai_path)
             VALUES (1, 'ref', 'sp', 'v1', ?1, ?2)",
            params![
                workspace_root.join("data/reference/ref.fa").to_string_lossy(),
                workspace_root
                    .join("data/reference/ref.fa.fai")
                    .to_string_lossy()
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO reference_chr (id, reference_genome_id, chr_name, chr_order, length)
             VALUES (1, 1, 'Chr01', 1, 100000)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO dataset (id, name, assembler, assembler_version, fasta_path, fai_path)
             VALUES (1, 'ds', 'asm', NULL, ?1, ?2)",
            params![
                ds_fa.to_string_lossy(),
                workspace_root
                    .join("data/datasets/ds.fa.fai")
                    .to_string_lossy()
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO source_seq (id, dataset_id, seq_name, seq_order, length) VALUES (101, 1, 'tigA', 1, 6)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO source_seq (id, dataset_id, seq_name, seq_order, length) VALUES (102, 1, 'tigB', 2, 6)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO source_seq (id, dataset_id, seq_name, seq_order, length) VALUES (103, 1, 'tigC', 3, 6)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO source_seq (id, dataset_id, seq_name, seq_order, length) VALUES (104, 1, 'tigD', 4, 6)",
            [],
        )
        .unwrap();
        seed_source_seq_locators(&conn, &[101, 102, 103, 104], &ds_fa);
        conn.execute(
            "INSERT INTO project (id, name, version, reference_genome_id, primary_dataset_id, auto_check_new_seq, description, created_at, note)
             VALUES (1, 'p1', 1, 1, 1, 0, NULL, '1', NULL)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO project_dataset (project_id, dataset_id, dataset_role, display_order)
             VALUES (1, 1, 'primary', 1)",
            [],
        )
        .unwrap();

        conn.execute(
            "INSERT INTO assembly_seq (id, project_id, source_seq_id, orient, source_start, source_end, left_end_type, right_end_type, hidden, created_at, note)
             VALUES (201, 1, 101, '+', 1, 4, 'normal', 'normal', 0, '1', NULL)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO assembly_seq (id, project_id, source_seq_id, orient, source_start, source_end, left_end_type, right_end_type, hidden, created_at, note)
             VALUES (202, 1, 102, '+', 1, 4, 'normal', 'normal', 0, '1', NULL)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO assembly_seq (id, project_id, source_seq_id, orient, source_start, source_end, left_end_type, right_end_type, hidden, created_at, note)
             VALUES (203, 1, 103, '+', 1, 4, 'normal', 'normal', 0, '1', NULL)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO assembly_seq (id, project_id, source_seq_id, orient, source_start, source_end, left_end_type, right_end_type, hidden, created_at, note)
             VALUES (204, 1, 104, '-', 1, 4, 'normal', 'normal', 0, '1', NULL)",
            [],
        )
        .unwrap();

        conn.execute(
            "INSERT INTO assembly_ctg (id, project_id, assembly_seq_id, name, assigned_chr_name, chr_order, anchor_start, ref_orient, placement_mode, created_at, note)
             VALUES (301, 1, 201, 'Ctg1', 'Chr01', 1, 100, '+', 'manual', '1', NULL)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO assembly_ctg (id, project_id, assembly_seq_id, name, assigned_chr_name, chr_order, anchor_start, ref_orient, placement_mode, created_at, note)
             VALUES (302, 1, 202, 'Ctg2', 'Chr01', 2, 200, '+', 'manual', '1', NULL)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO assembly_ctg (id, project_id, assembly_seq_id, name, assigned_chr_name, chr_order, anchor_start, ref_orient, placement_mode, created_at, note)
             VALUES (303, 1, 204, 'CtgUN1', NULL, NULL, NULL, '+', 'manual', '1', NULL)",
            [],
        )
        .unwrap();

        let ctg_fa = export_ctg_fasta_with_connection(
            &mut conn,
            &db_path,
            1,
            &ExportCtgFastaParams {
                chr_name: Some("Chr01".to_string()),
                assembly_ctg_id: None,
            },
        )
        .unwrap();
        let ctg_fa_text = fs::read_to_string(&ctg_fa.output_path).unwrap();
        assert!(ctg_fa_text.contains(">ds:Ctg1"));
        assert!(ctg_fa_text.contains("AAAA"));
        assert!(ctg_fa_text.contains("CCCC"));
        assert!(ctg_fa.output_path.to_string_lossy().ends_with(".ctg.seq"));

        let chr_fa = export_chr_fasta_with_connection(
            &mut conn,
            &db_path,
            1,
            &ExportChrFastaParams {
                chr_name: Some("Chr01".to_string()),
            },
        )
        .unwrap();
        let chr_fa_text = fs::read_to_string(&chr_fa.output_path).unwrap();
        assert!(chr_fa_text.contains(">Chr01"));
        let chr_fa_sequence = chr_fa_text
            .lines()
            .filter(|line| !line.starts_with('>'))
            .collect::<String>();
        assert!(chr_fa_sequence.contains(&"N".repeat(100)));
        assert!(chr_fa.output_path.to_string_lossy().ends_with(".chr.seq"));

        let chr_fa_all = export_chr_fasta_with_connection(
            &mut conn,
            &db_path,
            1,
            &ExportChrFastaParams { chr_name: None },
        )
        .unwrap();
        let chr_fa_all_text = fs::read_to_string(&chr_fa_all.output_path).unwrap();
        assert!(chr_fa_all_text.contains(">ChrUN-CtgUN1"));

        let ctg_agp = export_ctg_agp_with_connection(
            &mut conn,
            &db_path,
            1,
            &ExportCtgAgpParams {
                chr_name: Some("Chr01".to_string()),
                assembly_ctg_id: None,
            },
        )
        .unwrap();
        let ctg_agp_text = fs::read_to_string(&ctg_agp.output_path).unwrap();
        assert!(ctg_agp_text.contains("##agp-version 2.0"));
        assert!(ctg_agp_text.contains("ds:Ctg1\t1\t4\t1\tW\tds:tigA\t1\t4\t+"));
        assert!(!ctg_agp_text.contains("\tU\t2\tcontig\tno\tna"));
        assert!(
            ctg_agp
                .output_path
                .to_string_lossy()
                .ends_with(".ctg-seq.agp")
        );

        let chr_agp_ctg = export_chr_agp_with_connection(
            &mut conn,
            &db_path,
            1,
            &ExportChrAgpParams {
                chr_name: None,
                element: "ctg".to_string(),
            },
        )
        .unwrap();
        let chr_agp_ctg_text = fs::read_to_string(&chr_agp_ctg.output_path).unwrap();
        assert!(chr_agp_ctg_text.contains("##agp-version 2.0"));
        assert!(chr_agp_ctg_text.contains("\tW\tds:Ctg1\t1\t4\t+"));
        assert!(chr_agp_ctg_text.contains("\tU\t100\tcontig\tno\tna"));
        assert!(chr_agp_ctg_text.contains("\tW\tds:Ctg2\t1\t4\t+"));
        assert!(chr_agp_ctg_text.contains("ChrUN-CtgUN1\t1\t4\t1\tW\tds:CtgUN1\t1\t4\t+"));
        assert!(
            chr_agp_ctg
                .output_path
                .to_string_lossy()
                .ends_with(".chr-ctg.agp")
        );

        let chr_agp_seq = export_chr_agp_with_connection(
            &mut conn,
            &db_path,
            1,
            &ExportChrAgpParams {
                chr_name: None,
                element: "seq".to_string(),
            },
        )
        .unwrap();
        let chr_agp_seq_text = fs::read_to_string(&chr_agp_seq.output_path).unwrap();
        assert!(chr_agp_seq_text.contains("##agp-version 2.0"));
        assert!(chr_agp_seq_text.contains("\tW\tds:tigA\t1\t4\t+"));
        assert!(chr_agp_seq_text.contains("\tW\tds:tigB\t1\t4\t+"));
        assert!(chr_agp_seq_text.contains("\tU\t100\tcontig\tno\tna"));
        assert!(chr_agp_seq_text.contains("ChrUN-CtgUN1\t1\t4\t1\tW\tds:tigD\t1\t4\t-"));
        assert!(
            chr_agp_seq
                .output_path
                .to_string_lossy()
                .ends_with(".chr-seq.agp")
        );

        let records =
            list_export_records_with_connection(&conn, 1, &ListExportRecordsParams { limit: 20 })
                .unwrap();
        assert_eq!(records.len(), 6);
        assert!(records.iter().any(|row| row.export_type == "ctg_fasta"));
        assert!(records.iter().any(|row| row.export_type == "chr_fasta"));
        assert!(records.iter().any(|row| row.export_type == "ctg_agp"));
        assert!(records.iter().any(|row| row.export_type == "chr_agp"));
    }

    #[test]
    fn export_final_path_fasta_uses_current_segment_order_orientation_and_gap_ns() {
        let temp = tempdir().unwrap();
        let workspace_root = temp.path().join("workspace");
        fs::create_dir_all(workspace_root.join("data/datasets")).unwrap();
        fs::create_dir_all(workspace_root.join("data/reference")).unwrap();

        let ds_fa = workspace_root.join("data/datasets/ds.fa");
        fs::write(
            &ds_fa,
            ">tigA\nAAAAAA\n>tigB\nACGAAC\n>tigC\nGGGGGG\n>tigD\nTTTTTT\n",
        )
        .unwrap();
        fs::write(workspace_root.join("data/datasets/ds.fa.fai"), "").unwrap();
        fs::write(
            workspace_root.join("data/reference/ref.fa"),
            ">Chr01\nACGT\n",
        )
        .unwrap();
        fs::write(workspace_root.join("data/reference/ref.fa.fai"), "").unwrap();

        let db_path = workspace_root.join("project.sqlite");
        let mut conn = Connection::open(&db_path).unwrap();
        init_workspace_schema(&conn).unwrap();

        conn.execute(
            "INSERT INTO reference_genome (id, name, species_name, assembly_label, fasta_path, fai_path)
             VALUES (1, 'ref', 'sp', 'v1', ?1, ?2)",
            params![
                workspace_root.join("data/reference/ref.fa").to_string_lossy(),
                workspace_root
                    .join("data/reference/ref.fa.fai")
                    .to_string_lossy()
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO reference_chr (id, reference_genome_id, chr_name, chr_order, length)
             VALUES (1, 1, 'Chr01', 1, 100000)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO dataset (id, name, assembler, assembler_version, fasta_path, fai_path)
             VALUES (1, 'ds', 'asm', NULL, ?1, ?2)",
            params![
                ds_fa.to_string_lossy(),
                workspace_root
                    .join("data/datasets/ds.fa.fai")
                    .to_string_lossy()
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO source_seq (id, dataset_id, seq_name, seq_order, length) VALUES (101, 1, 'tigA', 1, 6)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO source_seq (id, dataset_id, seq_name, seq_order, length) VALUES (102, 1, 'tigB', 2, 6)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO source_seq (id, dataset_id, seq_name, seq_order, length) VALUES (103, 1, 'tigC', 3, 6)",
            [],
        )
        .unwrap();
        seed_source_seq_locators(&conn, &[101, 102, 103], &ds_fa);
        conn.execute(
            "INSERT INTO project (id, name, version, reference_genome_id, primary_dataset_id, auto_check_new_seq, description, created_at, note)
             VALUES (1, 'p1', 1, 1, 1, 0, NULL, '1', NULL)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO project_dataset (project_id, dataset_id, dataset_role, display_order)
             VALUES (1, 1, 'primary', 1)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO assembly_seq (id, project_id, source_seq_id, orient, source_start, source_end, left_end_type, right_end_type, hidden, created_at, note)
             VALUES (201, 1, 101, '+', 1, 4, 'normal', 'normal', 0, '1', NULL)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO assembly_seq (id, project_id, source_seq_id, orient, source_start, source_end, left_end_type, right_end_type, hidden, created_at, note)
             VALUES (202, 1, 102, '-', 1, 4, 'normal', 'normal', 0, '1', NULL)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO assembly_seq (id, project_id, source_seq_id, orient, source_start, source_end, left_end_type, right_end_type, hidden, created_at, note)
             VALUES (203, 1, 103, '+', 1, 4, 'normal', 'normal', 0, '1', NULL)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO assembly_ctg (id, project_id, assembly_seq_id, name, assigned_chr_name, chr_order, anchor_start, ref_orient, placement_mode, created_at, note)
             VALUES (301, 1, 201, 'Ctg1', 'Chr01', 1, 100, '+', 'manual', '1', NULL)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO assembly_ctg (id, project_id, assembly_seq_id, name, assigned_chr_name, chr_order, anchor_start, ref_orient, placement_mode, created_at, note)
             VALUES (302, 1, 202, 'Ctg2', 'Chr01', 2, 200, '-', 'manual', '1', NULL)",
            [],
        )
        .unwrap();

        let output_path = workspace_root.join("exports/final-path.fasta");
        fs::create_dir_all(output_path.parent().unwrap()).unwrap();
        let summary = export_final_path_fasta_with_connection(
            &mut conn,
            &db_path,
            1,
            &ExportFinalPathFastaParams {
                chr_name: "Chr01".to_string(),
                output_path: output_path.clone(),
                final_path_segments: vec![
                    FinalPathExportSegment::Ctg {
                        assembly_ctg_id: 301,
                        start: 1,
                        end: 4,
                    },
                    FinalPathExportSegment::Gap { gap_size_bp: 3 },
                    FinalPathExportSegment::Ctg {
                        assembly_ctg_id: 302,
                        start: 1,
                        end: 4,
                    },
                    FinalPathExportSegment::Ctg {
                        assembly_ctg_id: 302,
                        start: 4,
                        end: 1,
                    },
                ],
            },
        )
        .unwrap();

        let text = fs::read_to_string(&summary.output_path).unwrap();
        let sequence = text
            .lines()
            .filter(|line| !line.starts_with('>'))
            .collect::<String>();
        assert!(text.contains(">Chr01"));
        assert_eq!(sequence, "AAAANNNACGATCGT");
        assert_eq!(summary.output_path, output_path);

        let project_output_path = workspace_root.join("exports/project-final-path.fasta");
        let project_summary = export_project_final_path_fasta_with_connection(
            &mut conn,
            &db_path,
            1,
            &ExportProjectFinalPathFastaParams {
                output_path: project_output_path.clone(),
                records: vec![
                    FinalPathFastaRecord {
                        chr_name: "Chr01".to_string(),
                        final_path_segments: vec![
                            FinalPathExportSegment::Ctg {
                                assembly_ctg_id: 301,
                                start: 1,
                                end: 4,
                            },
                            FinalPathExportSegment::Gap { gap_size_bp: 3 },
                            FinalPathExportSegment::Ctg {
                                assembly_ctg_id: 302,
                                start: 1,
                                end: 4,
                            },
                            FinalPathExportSegment::Ctg {
                                assembly_ctg_id: 302,
                                start: 4,
                                end: 1,
                            },
                        ],
                    },
                    FinalPathFastaRecord {
                        chr_name: "Chr02".to_string(),
                        final_path_segments: vec![FinalPathExportSegment::Ctg {
                            assembly_ctg_id: 301,
                            start: 2,
                            end: 3,
                        }],
                    },
                ],
            },
        )
        .unwrap();

        let project_text = fs::read_to_string(&project_summary.output_path).unwrap();
        assert!(project_text.contains(">Chr01\nAAAANNNACGATCGT\n"));
        assert!(project_text.contains(">Chr02\nAA\n"));
        assert_eq!(project_summary.output_path, project_output_path);
    }

    #[test]
    fn final_path_export_equates_grt_and_canonicalized_anchor_boundary_splits() {
        let build_ctg = |id, source_seq_id, source_seq_name: &str, source_end| CtgExportModel {
            id,
            name: source_seq_name.to_string(),
            assigned_chr_name: Some("Chr01".to_string()),
            chr_order: Some(id),
            anchor_start: None,
            ref_orient: None,
            members: vec![CtgMemberModel {
                member_order: 1,
                source_seq_id,
                source_seq_name: source_seq_name.to_string(),
                dataset_name: "ds".into(),
                source_length: source_end,
                instance_key: String::new(),
                orient: "+".to_string(),
                source_start: 1,
                source_end,
                hidden: false,
                left_end_type: "normal".to_string(),
                right_end_type: "normal".to_string(),
            }],
        };
        let ctg_by_id = HashMap::from([
            (1, build_ctg(1, 101, "left", 6)),
            (2, build_ctg(2, 102, "donor", 12)),
            (3, build_ctg(3, 103, "right", 6)),
        ]);
        let source_sequences = HashMap::from([
            (101, "AAAAGC".to_string()),
            (102, "GGGTAACGCAAA".to_string()),
            (103, "TACCCC".to_string()),
        ]);
        let reference_sequences = HashMap::new();

        let grt_split = build_final_path_sequence(
            &[
                FinalPathExportSegment::Ctg {
                    assembly_ctg_id: 1,
                    start: 1,
                    end: 6,
                },
                FinalPathExportSegment::Ctg {
                    assembly_ctg_id: 2,
                    start: 7,
                    end: 6,
                },
                FinalPathExportSegment::Ctg {
                    assembly_ctg_id: 3,
                    start: 1,
                    end: 6,
                },
            ],
            &ctg_by_id,
            &source_sequences,
            &reference_sequences,
            &HashMap::new(),
            &HashMap::new(),
        )
        .unwrap();
        let canonicalized_anchor_split = build_final_path_sequence(
            &[
                FinalPathExportSegment::Ctg {
                    assembly_ctg_id: 1,
                    start: 1,
                    end: 4,
                },
                FinalPathExportSegment::Ctg {
                    assembly_ctg_id: 2,
                    start: 9,
                    end: 4,
                },
                FinalPathExportSegment::Ctg {
                    assembly_ctg_id: 3,
                    start: 3,
                    end: 6,
                },
            ],
            &ctg_by_id,
            &source_sequences,
            &reference_sequences,
            &HashMap::new(),
            &HashMap::new(),
        )
        .unwrap();

        assert_eq!(grt_split, "AAAAGCGTTACCCC");
        assert_eq!(canonicalized_anchor_split, grt_split);
    }

    #[test]
    fn export_final_path_fasta_supports_reference_segments() {
        let temp = tempdir().unwrap();
        let workspace_root = temp.path().join("workspace");
        fs::create_dir_all(workspace_root.join("data/datasets")).unwrap();
        fs::create_dir_all(workspace_root.join("data/reference")).unwrap();

        let ds_fa = workspace_root.join("data/datasets/ds.fa");
        fs::write(&ds_fa, ">tigA\nAAAAAA\n").unwrap();
        fs::write(workspace_root.join("data/datasets/ds.fa.fai"), "").unwrap();
        fs::write(
            workspace_root.join("data/reference/ref.fa"),
            ">Chr01\nAAAACCCCGGGGTTTT\n",
        )
        .unwrap();
        fs::write(workspace_root.join("data/reference/ref.fa.fai"), "").unwrap();

        let db_path = workspace_root.join("project.sqlite");
        let mut conn = Connection::open(&db_path).unwrap();
        init_workspace_schema(&conn).unwrap();

        conn.execute(
            "INSERT INTO reference_genome (id, name, species_name, assembly_label, fasta_path, fai_path)
             VALUES (1, 'ref', 'sp', 'v1', ?1, ?2)",
            params![
                workspace_root.join("data/reference/ref.fa").to_string_lossy(),
                workspace_root
                    .join("data/reference/ref.fa.fai")
                    .to_string_lossy()
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO reference_chr (id, reference_genome_id, chr_name, chr_order, length)
             VALUES (1, 1, 'Chr01', 1, 16)",
            [],
        )
        .unwrap();
        seed_reference_chr_locator(&conn, 1, workspace_root.join("data/reference/ref.fa"));
        conn.execute(
            "INSERT INTO dataset (id, name, assembler, assembler_version, fasta_path, fai_path)
             VALUES (1, 'ds', 'asm', NULL, ?1, ?2)",
            params![
                ds_fa.to_string_lossy(),
                workspace_root
                    .join("data/datasets/ds.fa.fai")
                    .to_string_lossy()
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO project (id, name, version, reference_genome_id, primary_dataset_id, auto_check_new_seq, description, created_at, note)
             VALUES (1, 'p1', 1, 1, 1, 0, NULL, '1', NULL)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO project_dataset (project_id, dataset_id, dataset_role, display_order)
             VALUES (1, 1, 'primary', 1)",
            [],
        )
        .unwrap();

        let output_path = workspace_root.join("exports/final-path-ref.fasta");
        fs::create_dir_all(output_path.parent().unwrap()).unwrap();
        let summary = export_final_path_fasta_with_connection(
            &mut conn,
            &db_path,
            1,
            &ExportFinalPathFastaParams {
                chr_name: "Chr01".to_string(),
                output_path: output_path.clone(),
                final_path_segments: vec![
                    FinalPathExportSegment::RefSegment {
                        reference_chr_name: "Chr01".to_string(),
                        member_start_bp: 5,
                        member_end_bp: 12,
                        start: 2,
                        end: 5,
                    },
                    FinalPathExportSegment::Gap { gap_size_bp: 2 },
                    FinalPathExportSegment::RefSegment {
                        reference_chr_name: "Chr01".to_string(),
                        member_start_bp: 5,
                        member_end_bp: 12,
                        start: 8,
                        end: 6,
                    },
                ],
            },
        )
        .unwrap();

        let text = fs::read_to_string(&summary.output_path).unwrap();
        let sequence = text
            .lines()
            .filter(|line| !line.starts_with('>'))
            .collect::<String>();
        assert!(text.contains(">Chr01"));
        assert_eq!(sequence, "CCCGNNCCC");
        assert_eq!(summary.output_path, output_path);
    }

    #[test]
    fn export_final_path_fasta_resolves_partitioned_dataset_and_reference_locators() {
        let temp = tempdir().unwrap();
        let workspace_root = temp.path().join("workspace");
        fs::create_dir_all(workspace_root.join("data/reference")).unwrap();
        fs::create_dir_all(workspace_root.join("data/datasets")).unwrap();
        fs::create_dir_all(workspace_root.join("data/reference/chrs")).unwrap();
        fs::create_dir_all(workspace_root.join("data/partitions/chr/Chr01")).unwrap();

        fs::write(
            workspace_root.join("data/reference/chrs/Chr01.fa"),
            ">Chr01\nAAAACCCCGGGGTTTT\n",
        )
        .unwrap();
        fs::write(
            workspace_root.join("data/partitions/chr/Chr01/ds.fa"),
            ">tigA\nTTGGAACC\n",
        )
        .unwrap();
        fs::write(workspace_root.join("data/reference/ref.fa.fai"), "").unwrap();
        fs::write(workspace_root.join("data/datasets/ds.fa.fai"), "").unwrap();

        let db_path = workspace_root.join("project.sqlite");
        let mut conn = Connection::open(&db_path).unwrap();
        init_workspace_schema(&conn).unwrap();

        conn.execute(
            "INSERT INTO workspace_package_metadata (
                id, package_mode, sequence_layout, preassigned_chr,
                chr_assignment_min_coverage_percent, self_alignment_scope, cross_alignment_scope
             ) VALUES (1, 'fast', 'partitioned', 1, 60.0, 'chr_partition', 'chr_partition')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO reference_genome (id, name, species_name, assembly_label, fasta_path, fai_path)
             VALUES (1, 'ref', 'sp', 'v1', ?1, ?2)",
            params![
                workspace_root.join("data/reference/ref.fa").to_string_lossy(),
                workspace_root
                    .join("data/reference/ref.fa.fai")
                    .to_string_lossy()
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO reference_chr (id, reference_genome_id, chr_name, chr_order, length)
             VALUES (1, 1, 'Chr01', 1, 16)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO reference_chr_locator (reference_chr_id, fasta_path)
             VALUES (1, ?1)",
            params![
                workspace_root
                    .join("data/reference/chrs/Chr01.fa")
                    .to_string_lossy()
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO dataset (id, name, assembler, assembler_version, fasta_path, fai_path)
             VALUES (1, 'ds', 'asm', NULL, ?1, ?2)",
            params![
                workspace_root.join("data/datasets/ds.fa").to_string_lossy(),
                workspace_root
                    .join("data/datasets/ds.fa.fai")
                    .to_string_lossy()
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO source_seq (id, dataset_id, seq_name, seq_order, length)
             VALUES (101, 1, 'tigA', 1, 8)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO source_seq_locator (source_seq_id, fasta_path)
             VALUES (101, ?1)",
            params![
                workspace_root
                    .join("data/partitions/chr/Chr01/ds.fa")
                    .to_string_lossy()
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO project (id, name, version, reference_genome_id, primary_dataset_id, auto_check_new_seq, description, created_at, note)
             VALUES (1, 'p1', 1, 1, 1, 0, NULL, '1', NULL)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO project_dataset (project_id, dataset_id, dataset_role, display_order)
             VALUES (1, 1, 'primary', 1)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO assembly_seq (id, project_id, source_seq_id, orient, source_start, source_end, left_end_type, right_end_type, hidden, created_at, note)
             VALUES (201, 1, 101, '+', 2, 6, 'normal', 'normal', 0, '1', NULL)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO assembly_ctg (id, project_id, assembly_seq_id, name, assigned_chr_name, chr_order, anchor_start, ref_orient, placement_mode, created_at, note)
             VALUES (301, 1, 201, 'Ctg1', 'Chr01', 1, 100, '+', 'manual', '1', NULL)",
            [],
        )
        .unwrap();

        let output_path = workspace_root.join("exports/final-path-partitioned.fasta");
        fs::create_dir_all(output_path.parent().unwrap()).unwrap();
        let summary = export_final_path_fasta_with_connection(
            &mut conn,
            &db_path,
            1,
            &ExportFinalPathFastaParams {
                chr_name: "Chr01".to_string(),
                output_path: output_path.clone(),
                final_path_segments: vec![
                    FinalPathExportSegment::Ctg {
                        assembly_ctg_id: 301,
                        start: 1,
                        end: 5,
                    },
                    FinalPathExportSegment::Gap { gap_size_bp: 2 },
                    FinalPathExportSegment::RefSegment {
                        reference_chr_name: "Chr01".to_string(),
                        member_start_bp: 5,
                        member_end_bp: 12,
                        start: 2,
                        end: 5,
                    },
                ],
            },
        )
        .unwrap();

        let text = fs::read_to_string(&summary.output_path).unwrap();
        let sequence = text
            .lines()
            .filter(|line| !line.starts_with('>'))
            .collect::<String>();
        assert_eq!(sequence, "TGGAANNCCCG");

        // Server source coordinates remain absolute even when the main-view
        // assembly member is clipped, reversed, renamed, or hidden.
        conn.execute(
            "UPDATE assembly_seq SET orient = '-', hidden = 1 WHERE id = 201",
            [],
        )
        .unwrap();
        conn.execute(
            "UPDATE assembly_ctg SET name = 'renamed' WHERE id = 301",
            [],
        )
        .unwrap();
        let source_segments = vec![
            FinalPathExportSegment::Source {
                dataset_name: "ds".into(),
                contig_name: "tigA".into(),
                start: 1,
                end: 4,
            },
            FinalPathExportSegment::Gap { gap_size_bp: 2 },
            FinalPathExportSegment::Source {
                dataset_name: "ds".into(),
                contig_name: "tigA".into(),
                start: 8,
                end: 5,
            },
        ];
        let source_params = ExportFinalPathFastaParams {
            chr_name: "Chr01".into(),
            output_path: output_path.clone(),
            final_path_segments: source_segments.clone(),
        };
        export_final_path_fasta_with_connection(&mut conn, &db_path, 1, &source_params).unwrap();
        assert_eq!(
            fs::read_to_string(&output_path).unwrap(),
            ">Chr01\nTTGGNNGGTT\n"
        );
        export_project_final_path_fasta_with_connection(
            &mut conn,
            &db_path,
            1,
            &ExportProjectFinalPathFastaParams {
                output_path: output_path.clone(),
                records: vec![FinalPathFastaRecord {
                    chr_name: "Chr01".into(),
                    final_path_segments: source_segments,
                }],
            },
        )
        .unwrap();
        assert_eq!(
            fs::read_to_string(&output_path).unwrap(),
            ">Chr01\nTTGGNNGGTT\n"
        );
        for (dataset, contig, start, end) in [
            ("ds", "tigA", 0, 4),
            ("ds", "tigA", 1, 9),
            ("ds", "missing", 1, 4),
            ("other", "tigA", 1, 4),
        ] {
            let invalid = ExportFinalPathFastaParams {
                final_path_segments: vec![FinalPathExportSegment::Source {
                    dataset_name: dataset.into(),
                    contig_name: contig.into(),
                    start,
                    end,
                }],
                ..source_params.clone()
            };
            assert!(
                export_final_path_fasta_with_connection(&mut conn, &db_path, 1, &invalid).is_err()
            );
            assert_eq!(
                fs::read_to_string(&output_path).unwrap(),
                ">Chr01\nTTGGNNGGTT\n"
            );
        }
        conn.execute("DELETE FROM project_dataset WHERE project_id = 1", [])
            .unwrap();
        assert!(
            export_final_path_fasta_with_connection(&mut conn, &db_path, 1, &source_params)
                .is_err()
        );
    }

    #[test]
    fn export_final_path_fasta_partitioned_light_reports_missing_locator_payload() {
        let temp = tempdir().unwrap();
        let workspace_root = temp.path().join("workspace");
        fs::create_dir_all(workspace_root.join("data/reference")).unwrap();
        fs::create_dir_all(workspace_root.join("data/datasets")).unwrap();
        fs::write(workspace_root.join("data/reference/ref.fa.fai"), "").unwrap();
        fs::write(workspace_root.join("data/datasets/ds.fa.fai"), "").unwrap();

        let db_path = workspace_root.join("project.sqlite");
        let mut conn = Connection::open(&db_path).unwrap();
        init_workspace_schema(&conn).unwrap();

        conn.execute(
            "INSERT INTO workspace_package_metadata (
                id, package_mode, sequence_layout, preassigned_chr,
                chr_assignment_min_coverage_percent, self_alignment_scope, cross_alignment_scope
             ) VALUES (1, 'fast', 'partitioned', 1, 60.0, 'chr_partition', 'chr_partition')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO reference_genome (id, name, species_name, assembly_label, fasta_path, fai_path)
             VALUES (1, 'ref', 'sp', 'v1', ?1, ?2)",
            params![
                workspace_root.join("data/reference/ref.fa").to_string_lossy(),
                workspace_root
                    .join("data/reference/ref.fa.fai")
                    .to_string_lossy()
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO reference_chr (id, reference_genome_id, chr_name, chr_order, length)
             VALUES (1, 1, 'Chr01', 1, 16)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO dataset (id, name, assembler, assembler_version, fasta_path, fai_path)
             VALUES (1, 'ds', 'asm', NULL, ?1, ?2)",
            params![
                workspace_root.join("data/datasets/ds.fa").to_string_lossy(),
                workspace_root
                    .join("data/datasets/ds.fa.fai")
                    .to_string_lossy()
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO source_seq (id, dataset_id, seq_name, seq_order, length)
             VALUES (101, 1, 'tigA', 1, 8)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO source_seq_locator (source_seq_id, fasta_path)
             VALUES (101, ?1)",
            params![
                workspace_root
                    .join("data/partitions/chr/Chr01/ds.fa")
                    .to_string_lossy()
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO project (id, name, version, reference_genome_id, primary_dataset_id, auto_check_new_seq, description, created_at, note)
             VALUES (1, 'p1', 1, 1, 1, 0, NULL, '1', NULL)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO project_dataset (project_id, dataset_id, dataset_role, display_order)
             VALUES (1, 1, 'primary', 1)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO assembly_seq (id, project_id, source_seq_id, orient, source_start, source_end, left_end_type, right_end_type, hidden, created_at, note)
             VALUES (201, 1, 101, '+', 1, 4, 'normal', 'normal', 0, '1', NULL)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO assembly_ctg (id, project_id, assembly_seq_id, name, assigned_chr_name, chr_order, anchor_start, ref_orient, placement_mode, created_at, note)
             VALUES (301, 1, 201, 'Ctg1', 'Chr01', 1, 100, '+', 'manual', '1', NULL)",
            [],
        )
        .unwrap();

        let output_path = workspace_root.join("exports/final-path-partitioned-light.fasta");
        fs::create_dir_all(output_path.parent().unwrap()).unwrap();
        let error = export_final_path_fasta_with_connection(
            &mut conn,
            &db_path,
            1,
            &ExportFinalPathFastaParams {
                chr_name: "Chr01".to_string(),
                output_path,
                final_path_segments: vec![FinalPathExportSegment::Ctg {
                    assembly_ctg_id: 301,
                    start: 1,
                    end: 4,
                }],
            },
        )
        .unwrap_err();
        assert!(error.to_string().contains("failed to open fasta"));
    }

    fn seed_source_seq_locators(conn: &Connection, source_seq_ids: &[i64], fasta_path: &Path) {
        for source_seq_id in source_seq_ids {
            conn.execute(
                "INSERT INTO source_seq_locator (source_seq_id, fasta_path)
                 VALUES (?1, ?2)",
                params![source_seq_id, fasta_path.to_string_lossy()],
            )
            .unwrap();
        }
    }

    fn seed_reference_chr_locator(conn: &Connection, reference_chr_id: i64, fasta_path: PathBuf) {
        conn.execute(
            "INSERT INTO reference_chr_locator (reference_chr_id, fasta_path)
             VALUES (?1, ?2)",
            params![reference_chr_id, fasta_path.to_string_lossy()],
        )
        .unwrap();
    }
}
