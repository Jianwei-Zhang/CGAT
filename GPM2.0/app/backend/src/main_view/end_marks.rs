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

// Catalog mode returns only marked instances, including datasets not currently
// displayed. Unlike the Preview reader it never needs all project placement rows.
fn mark_query(conn: &Connection, details: bool, catalog: bool) -> Result<String> {
    let mut tables = conn.prepare_cached("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('source_seq_telomere_mark','source_seq_centromere_mark')")?;
    let present = tables
        .query_map([], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<HashSet<_>>>()?;
    let mut branches = Vec::new();
    for (kind, table, fields) in [
        (
            "tel",
            "source_seq_telomere_mark",
            "m.rule_id,m.motif,m.min_repeat,m.repeat_count,NULL",
        ),
        (
            "cen",
            "source_seq_centromere_mark",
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
        let source_join = if catalog || kind == "tel" {
            "JOIN source_seq ss ON ss.id=s.source_seq_id"
        } else {
            ""
        };
        // Filter original source coordinates before clipping to the placed segment.
        let tel_filter = if kind == "tel" {
            format!(
                "AND m.repeat_count * LENGTH(TRIM(m.motif)) >= {TELOMERE_MIN_BP}
                AND (m.start_bp <= {TELOMERE_TERMINAL_WINDOW_BP}
                     OR ss.length - m.end_bp < {TELOMERE_TERMINAL_WINDOW_BP})"
            )
        } else {
            String::new()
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
    let sql = mark_query(conn, false, true)?;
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
    let sql = mark_query(conn, details, false)?;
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
        let PreviewMark {
            kind,
            start_bp,
            end_bp,
            ctg_start,
            ctg_end,
        } = m;
        if !details {
            ctg.preview_marks.push(m);
        } else if kind == "tel" {
            ctg.telomere_marks.push(ChrViewTelomereMarkItem {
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
            ctg.centromere_marks.push(ChrViewCentromereMarkItem {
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
