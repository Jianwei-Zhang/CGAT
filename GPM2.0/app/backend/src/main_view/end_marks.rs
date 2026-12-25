//! Both full Overview and scoped Preview deltas pass through this reader.
use super::*;

const TELOMERE_MIN_BP: i64 = 100;
const TELOMERE_TERMINAL_WINDOW_BP: i64 = 50_000;

#[derive(Debug, Clone, PartialEq, serde::Serialize)]
#[serde(rename_all = "camelCase")]
pub struct PreviewMark {
    kind: &'static str,
    start_bp: i64,
    end_bp: i64,
    ctg_start: i64,
    ctg_end: i64,
}

enum MarkScope {
    Source { details: bool, catalog: bool },
    ReferenceTrack,
    ReferencePreview,
}

fn mark_query(conn: &Connection, scope: MarkScope) -> Result<String> {
    let (prefix, details, catalog) = match scope {
        MarkScope::Source { details, catalog } => ("source_seq", details, catalog),
        MarkScope::ReferenceTrack => ("reference_chr", true, false),
        MarkScope::ReferencePreview => ("reference_chr", false, false),
    };
    let tel_table = format!("{prefix}_telomere_mark");
    let cen_table = format!("{prefix}_centromere_mark");
    let mut tables = conn
        .prepare_cached("SELECT name FROM sqlite_master WHERE type='table' AND name IN (?1, ?2)")?;
    let present = tables
        .query_map([&tel_table, &cen_table], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<HashSet<_>>>()?;
    let mut branches = Vec::new();
    for (kind, table, fields) in [
        (
            "tel",
            &tel_table,
            "m.rule_id,m.motif,m.min_repeat,m.repeat_count,NULL",
        ),
        (
            "cen",
            &cen_table,
            "m.cen_id,m.query_name,m.align_length,m.identity,m.mapq",
        ),
    ] {
        if !present.contains(table) {
            continue;
        }
        let extra = if details {
            format!(",{fields},m.strand,m.provenance_json")
        } else {
            String::new()
        };
        let sequence = if matches!(scope, MarkScope::Source { .. }) {
            "ss"
        } else {
            "rc"
        };
        // Filter original source coordinates before clipping to the placed segment.
        let tel_filter = if kind == "tel" {
            format!(
                "AND m.repeat_count * LENGTH(TRIM(m.motif)) >= {TELOMERE_MIN_BP}
                AND (m.start_bp <= {TELOMERE_TERMINAL_WINDOW_BP}
                     OR {sequence}.length - m.end_bp < {TELOMERE_TERMINAL_WINDOW_BP})"
            )
        } else {
            String::new()
        };
        if !matches!(scope, MarkScope::Source { .. }) {
            let key = if details {
                "rc.id"
            } else {
                "rc.reference_genome_id"
            };
            // Use the same row layout as source marks, on a forward whole-chromosome axis.
            branches.push(format!(
                "SELECT rc.chr_name, '{kind}', m.start_bp, m.end_bp, 1, rc.length, '+' {extra}
                FROM {table} m JOIN reference_chr rc ON rc.id=m.reference_chr_id
                WHERE {key}=?1 {tel_filter}"
            ));
            continue;
        }
        let source_join = if catalog || kind == "tel" {
            "JOIN source_seq ss ON ss.id=s.source_seq_id"
        } else {
            ""
        };
        let (names, dataset_join, scope) = if catalog {
            (
                ",ss.seq_name,ds.name,c.name",
                "JOIN dataset ds ON ds.id=ss.dataset_id",
                "",
            )
        } else {
            ("", "", "AND c.id IN (SELECT value FROM json_each(?2))")
        };
        branches.push(format!("SELECT c.id AS id,'{kind}' AS kind,MAX(m.start_bp,s.source_start) AS lo,MIN(m.end_bp,s.source_end) AS hi,s.source_start,s.source_end,s.orient {extra}{names}
            FROM assembly_ctg c JOIN assembly_seq s ON s.id=c.assembly_seq_id JOIN {table} m ON m.source_seq_id=s.source_seq_id {source_join} {dataset_join}
            WHERE c.project_id=?1 AND s.project_id=c.project_id AND s.hidden=0 AND m.assigned_chr_name=c.assigned_chr_name
              {scope} {tel_filter} AND m.end_bp>=s.source_start AND m.start_bp<=s.source_end"));
    }
    Ok(branches.join(" UNION ALL "))
}

fn mark(row: &rusqlite::Row<'_>) -> rusqlite::Result<PreviewMark> {
    let kind = if row.get::<_, String>(1)? == "tel" {
        "tel"
    } else {
        "cen"
    };
    let (start_bp, end_bp) = (row.get::<_, i64>(2)?, row.get::<_, i64>(3)?);
    let (ctg_start, ctg_end) = if row.get::<_, String>(6)? == "-" {
        let end = row.get::<_, i64>(5)?;
        (end - end_bp + 1, end - start_bp + 1)
    } else {
        let start = row.get::<_, i64>(4)?;
        (start_bp - start + 1, end_bp - start + 1)
    };
    Ok(PreviewMark {
        kind,
        start_bp,
        end_bp,
        ctg_start,
        ctg_end,
    })
}

#[derive(serde::Serialize)]
#[serde(rename_all = "camelCase")]
pub struct MarkerSource {
    assembly_ctg_id: i64,
    origin_id: String,
    dataset_name: String,
    name: String,
    preview_marks: Vec<PreviewMark>,
}

pub fn project_marker_sources(path: &Path, project: i64) -> Result<Vec<MarkerSource>> {
    marker_sources(&open_workspace_db(path)?, project)
}

pub fn project_telomere_motifs(path: &Path) -> Result<Vec<String>> {
    telomere_motifs(&open_workspace_db(path)?)
}

pub(super) fn telomere_motifs(conn: &Connection) -> Result<Vec<String>> {
    let has_table: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='telomere_rule')",
        [],
        |r| r.get(0),
    )?;
    if !has_table {
        return Ok(Vec::new());
    }
    let mut stmt = conn.prepare("SELECT DISTINCT motif FROM telomere_rule ORDER BY motif")?;
    let rows = stmt
        .query_map([], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut motifs: Vec<String> = rows
        .into_iter()
        .map(|motif| motif.trim().to_ascii_uppercase())
        .filter(|motif| !motif.is_empty())
        .collect();
    motifs.sort();
    motifs.dedup();
    Ok(motifs)
}

pub(super) fn marker_sources(conn: &Connection, project: i64) -> Result<Vec<MarkerSource>> {
    let sql = mark_query(
        conn,
        MarkScope::Source {
            details: false,
            catalog: true,
        },
    )?;
    if sql.is_empty() {
        return Ok(Vec::new());
    }
    let mut stmt = conn.prepare(&sql)?;
    let mut rows = stmt.query([project])?;
    let mut ctgs = std::collections::BTreeMap::new();
    while let Some(row) = rows.next()? {
        let id = row.get::<_, i64>(0)?;
        let entry = match ctgs.entry(id) {
            std::collections::btree_map::Entry::Vacant(entry) => entry.insert(MarkerSource {
                assembly_ctg_id: id,
                origin_id: row.get(7)?,
                dataset_name: row.get(8)?,
                name: row.get(9)?,
                preview_marks: Vec::new(),
            }),
            std::collections::btree_map::Entry::Occupied(entry) => entry.into_mut(),
        };
        entry.preview_marks.push(mark(row)?);
    }
    Ok(ctgs.into_values().collect())
}

pub(super) fn populate(
    conn: &Connection,
    project: i64,
    ctgs: &mut [ChrViewCtgItem],
    details: bool,
) -> Result<()> {
    let sql = mark_query(
        conn,
        MarkScope::Source {
            details,
            catalog: false,
        },
    )?;
    if sql.is_empty() {
        return Ok(());
    }
    let ids: Vec<_> = ctgs.iter().map(|c| c.assembly_ctg_id).collect();
    let index: HashMap<_, _> = ids.iter().copied().zip(0..).collect();
    let mut stmt = conn.prepare_cached(&sql)?;
    let mut rows = stmt.query(params![project, serde_json::to_string(&ids)?])?;
    while let Some(row) = rows.next()? {
        let ctg = &mut ctgs[index[&row.get::<_, i64>(0)?]];
        let m = mark(row)?;
        if details {
            push_detail(row, m, &mut ctg.telomere_marks, &mut ctg.centromere_marks)?;
        } else {
            ctg.preview_marks.push(m);
        }
    }
    for ctg in ctgs {
        ctg.preview_marks
            .sort_by_key(|m| (m.ctg_start, m.ctg_end, m.kind));
        ctg.telomere_marks.sort_by(|a, b| {
            (a.ctg_start, a.ctg_end, &a.rule_id).cmp(&(b.ctg_start, b.ctg_end, &b.rule_id))
        });
        ctg.centromere_marks.sort_by(|a, b| {
            (a.ctg_start, a.ctg_end, &a.cen_id).cmp(&(b.ctg_start, b.ctg_end, &b.cen_id))
        });
    }
    Ok(())
}

fn push_detail(
    row: &rusqlite::Row<'_>,
    m: PreviewMark,
    tel: &mut Vec<ChrViewTelomereMarkItem>,
    cen: &mut Vec<ChrViewCentromereMarkItem>,
) -> rusqlite::Result<()> {
    let PreviewMark {
        kind,
        start_bp,
        end_bp,
        ctg_start,
        ctg_end,
    } = m;
    if kind == "tel" {
        tel.push(ChrViewTelomereMarkItem {
            rule_id: row.get(7)?,
            motif: row.get(8)?,
            min_repeat: row.get(9)?,
            repeat_count: row.get(10)?,
            strand: row.get(12)?,
            provenance_json: row.get(13)?,
            start_bp,
            end_bp,
            ctg_start,
            ctg_end,
        });
    } else {
        cen.push(ChrViewCentromereMarkItem {
            cen_id: row.get(7)?,
            query_name: row.get(8)?,
            align_length: row.get(9)?,
            identity: row.get(10)?,
            mapq: row.get(11)?,
            strand: row.get(12)?,
            provenance_json: row.get(13)?,
            start_bp,
            end_bp,
            ctg_start,
            ctg_end,
        });
    }
    Ok(())
}

pub(super) fn reference_preview(
    conn: &Connection,
    genome_id: i64,
) -> Result<HashMap<String, Vec<PreviewMark>>> {
    let mut marks = HashMap::<String, Vec<PreviewMark>>::new();
    let sql = mark_query(conn, MarkScope::ReferencePreview)?;
    if sql.is_empty() {
        return Ok(marks);
    }
    let mut stmt = conn.prepare(&sql)?;
    let mut rows = stmt.query([genome_id])?;
    while let Some(row) = rows.next()? {
        marks.entry(row.get(0)?).or_default().push(mark(row)?);
    }
    for group in marks.values_mut() {
        group.sort_by_key(|m| (m.start_bp, m.end_bp, m.kind));
    }
    Ok(marks)
}

pub(super) fn populate_reference(
    conn: &Connection,
    chr_id: i64,
    items: &mut [ReferenceTrackMemberItem],
) -> Result<()> {
    let sql = mark_query(conn, MarkScope::ReferenceTrack)?;
    if sql.is_empty() || items.is_empty() {
        return Ok(());
    }
    let mut stmt = conn.prepare_cached(&sql)?;
    let mut rows = stmt.query([chr_id])?;
    while let Some(row) = rows.next()? {
        let original = mark(row)?;
        // N-free segments are ordered and disjoint. A single mark may cross several gaps.
        let first = items.partition_point(|item| item.segment_end_bp < original.start_bp);
        for item in &mut items[first..] {
            if item.segment_start_bp > original.end_bp {
                break;
            }
            let start_bp = original.start_bp.max(item.segment_start_bp);
            let end_bp = original.end_bp.min(item.segment_end_bp);
            let clipped = PreviewMark {
                kind: original.kind,
                start_bp,
                end_bp,
                ctg_start: start_bp - item.segment_start_bp + 1,
                ctg_end: end_bp - item.segment_start_bp + 1,
            };
            push_detail(
                row,
                clipped,
                &mut item.telomere_marks,
                &mut item.centromere_marks,
            )?;
        }
    }
    for item in items {
        item.telomere_marks
            .sort_by_key(|m| (m.ctg_start, m.ctg_end));
        item.centromere_marks
            .sort_by_key(|m| (m.ctg_start, m.ctg_end));
    }
    Ok(())
}
