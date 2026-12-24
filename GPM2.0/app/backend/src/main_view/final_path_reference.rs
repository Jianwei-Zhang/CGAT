//! Read-only, source-scoped reference evidence for a single Final Path.
use std::collections::BTreeMap;
use std::path::Path;

use anyhow::{Context, Result, ensure};
use rusqlite::{Connection, OpenFlags, ToSql, params, params_from_iter};
use serde::{Deserialize, Serialize};

use super::{
    ChrViewHitSegment, ReferenceGapInterval, ReferenceTrackHitRow, clip_aligned_blocks,
    decode_reference_track_hit, derive_reference_gaps_from_segments,
    read_reference_segments_metadata, split_paf_hit_by_reference_gaps,
};
use crate::reference_geometry::persisted_reference_segments;

const MAX_SAFE: i64 = (1 << 53) - 1;
const BATCH: usize = 900 - 1; // Reserve one bind for the project or reference.

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct FinalPathReferenceParams {
    pub project_id: i64,
    pub chr_name: String,
    pub sources: Vec<FinalPathSource>,
}

#[derive(Debug, Deserialize)]
#[serde(untagged, rename_all_fields = "camelCase", deny_unknown_fields)]
pub enum FinalPathSource {
    Named {
        dataset_name: String,
        contig_name: String,
        low: i64,
        high: i64,
    },
    Local {
        assembly_ctg_id: i64,
        low: i64,
        high: i64,
    },
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct FinalPathReferenceHits {
    project_id: i64,
    chr_name: String,
    reference_chr_id: i64,
    chr_length: i64,
    items: Vec<Item>,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
struct Item {
    source_index: usize,
    status: &'static str,
    hits: Vec<Hit>,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
struct Hit {
    hit_id: i64,
    source_seq_id: i64,
    query_start: i64,
    query_end: i64,
    query_offset: i64,
    ref_start: i64,
    ref_end: i64,
    strand: String,
    identity_pct: f64,
    align_length: i64,
    approximate: bool,
}

#[derive(Debug, Clone, Copy)]
struct Window {
    index: usize,
    low: i64,
    high: i64,
    offset: i64,
}

fn positive(n: i64) -> bool {
    (1..=MAX_SAFE).contains(&n)
}

pub fn list_final_path_reference_hits(
    project_db_path: &Path,
    workspace_root: &Path,
    params: &FinalPathReferenceParams,
) -> Result<FinalPathReferenceHits> {
    ensure!(
        !workspace_root
            .as_os_str()
            .to_string_lossy()
            .trim()
            .is_empty(),
        "invalid workspaceRoot"
    );
    ensure!(
        positive(params.project_id) && !params.chr_name.trim().is_empty(),
        "invalid projectId or chrName"
    );
    let mut conn = Connection::open_with_flags(project_db_path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    let tx = conn.transaction()?;
    let (reference_chr_id, chr_length): (i64, i64) = tx
        .query_row(
            "SELECT rc.id, rc.length FROM project p
         JOIN reference_chr rc ON rc.reference_genome_id = p.reference_genome_id
         WHERE p.id = ? AND p.reference_genome_id > 0 AND rc.chr_name = ?",
            params![params.project_id, params.chr_name],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .context("unknown project or reference chromosome")?;
    ensure!(
        positive(reference_chr_id) && positive(chr_length),
        "invalid reference chromosome"
    );
    let mut items: Vec<_> = (0..params.sources.len())
        .map(|source_index| Item {
            source_index,
            status: "unresolved",
            hits: Vec::new(),
        })
        .collect();
    let windows = resolve_sources(&tx, params, &mut items)?;
    if !windows.is_empty() {
        let gaps = reference_gaps(
            &tx,
            workspace_root,
            &params.chr_name,
            reference_chr_id,
            chr_length,
        )?;
        let ids: Vec<_> = windows.keys().copied().collect();
        for batch in ids.chunks(BATCH) {
            let regions = source_gaps(&tx, batch)?;
            let mut stmt = prepare_batch(&tx, &hit_sql(batch.len()))?;
            let binds = batch.iter().chain([&reference_chr_id]);
            for row in stmt.query_map(params_from_iter(binds), decode_reference_track_hit)? {
                let row = row?;
                let source_gaps = regions
                    .get(&row.source_seq_id)
                    .map(Vec::as_slice)
                    .unwrap_or_default();
                project_hit(
                    &row,
                    &windows[&row.source_seq_id],
                    source_gaps,
                    &gaps,
                    chr_length,
                    &mut items,
                )?;
            }
        }
    }
    tx.commit()?;
    for item in &mut items {
        item.hits
            .sort_by_key(|h| (h.source_seq_id, h.hit_id, h.query_start, h.ref_start));
    }
    Ok(FinalPathReferenceHits {
        project_id: params.project_id,
        chr_name: params.chr_name.clone(),
        reference_chr_id,
        chr_length,
        items,
    })
}

fn prepare_batch<'c>(conn: &'c Connection, sql: &str) -> Result<rusqlite::Statement<'c>> {
    let statement = conn.prepare(sql)?;
    ensure!(
        statement.parameter_count() <= 900,
        "oversized Final Path query"
    );
    #[cfg(test)]
    tests::BATCH_BINDS.with(|counts| counts.borrow_mut().push(statement.parameter_count()));
    Ok(statement)
}

fn reference_gaps(
    conn: &Connection,
    workspace_root: &Path,
    chr_name: &str,
    reference_chr_id: i64,
    chr_length: i64,
) -> Result<Vec<ReferenceGapInterval>> {
    // Some([]) means the entire chromosome is a gap, not missing geometry.
    let segments = match persisted_reference_segments(conn, reference_chr_id)? {
        Some(stored) => Some(stored),
        None => read_reference_segments_metadata(workspace_root, chr_name)?,
    };
    let Some(segments) = segments else {
        return Ok(Vec::new());
    };
    let mut previous = 0;
    for s in &segments {
        ensure!(
            previous < s.start_bp && s.start_bp <= s.end_bp && s.end_bp <= chr_length,
            "invalid reference geometry"
        );
        previous = s.end_bp;
    }
    Ok(derive_reference_gaps_from_segments(&segments, chr_length))
}

fn source_gaps(
    conn: &Connection,
    batch: &[i64],
) -> Result<BTreeMap<i64, Vec<ReferenceGapInterval>>> {
    let mut regions = BTreeMap::<i64, Vec<ReferenceGapInterval>>::new();
    let mut stmt = prepare_batch(conn, &n_region_sql(batch.len()))?;
    let mut rows = stmt.query(params_from_iter(batch))?;
    while let Some(row) = rows.next()? {
        let gap = ReferenceGapInterval {
            start_bp: row.get(1)?,
            end_bp: row.get(2)?,
        };
        ensure!(
            positive(gap.start_bp) && gap.start_bp <= gap.end_bp && positive(gap.end_bp),
            "invalid source N region"
        );
        regions.entry(row.get(0)?).or_default().push(gap);
    }
    Ok(regions)
}

#[derive(PartialOrd, Ord, PartialEq, Eq)]
enum Locator<'a> {
    Name(&'a str, &'a str),
    Id(i64),
}

fn resolve_sources(
    conn: &Connection,
    params: &FinalPathReferenceParams,
    items: &mut [Item],
) -> Result<BTreeMap<i64, Vec<Window>>> {
    let mut names = BTreeMap::<Locator, Vec<Window>>::new();
    let mut ids = BTreeMap::<Locator, Vec<Window>>::new();
    for (index, source) in params.sources.iter().enumerate() {
        let (group, low, high) = match *source {
            FinalPathSource::Named {
                ref dataset_name,
                ref contig_name,
                low,
                high,
            } => {
                ensure!(
                    !dataset_name.trim().is_empty() && !contig_name.trim().is_empty(),
                    "invalid source names at index {index}"
                );
                (
                    names.entry(Locator::Name(dataset_name, contig_name)),
                    low,
                    high,
                )
            }
            FinalPathSource::Local {
                assembly_ctg_id,
                low,
                high,
            } => {
                ensure!(
                    positive(assembly_ctg_id),
                    "invalid assemblyCtgId at index {index}"
                );
                (ids.entry(Locator::Id(assembly_ctg_id)), low, high)
            }
        };
        ensure!(
            positive(low) && low <= high && positive(high),
            "invalid bounds at index {index}"
        );
        group.or_default().push(Window {
            index,
            low,
            high,
            offset: 0,
        });
    }
    let mut resolved = BTreeMap::<i64, Vec<Window>>::new();
    for (named, groups, size) in [(true, names, BATCH / 2), (false, ids, BATCH)] {
        let groups: Vec<_> = groups.into_iter().collect();
        for chunk in groups.chunks(size) {
            let mut binds: Vec<&dyn ToSql> = Vec::new();
            for (key, _) in chunk {
                match key {
                    Locator::Name(dataset, contig) => {
                        binds.push(dataset);
                        binds.push(contig);
                    }
                    Locator::Id(id) => binds.push(id),
                }
            }
            binds.push(&params.project_id);
            let mut stmt = prepare_batch(conn, &locator_sql(named, chunk.len()))?;
            let mut rows = stmt.query(params_from_iter(binds))?;
            let mut seen = vec![false; chunk.len()];
            while let Some(row) = rows.next()? {
                let index: usize = row.get(0)?;
                ensure!(!seen[index], "ambiguous Final Path source");
                seen[index] = true;
                let id = row.get(1)?;
                let length: i64 = row.get(2)?;
                let start: i64 = row.get(3)?;
                let end: i64 = row.get(4)?;
                ensure!(
                    positive(id) && (0..=MAX_SAFE).contains(&length),
                    "invalid source sequence"
                );
                // One visible member per CTG; orientation is display-only.
                if start < 1 || end < start || end > length {
                    continue;
                }
                for &w in &chunk[index].1 {
                    if w.high > end - start + 1 {
                        continue;
                    }
                    items[w.index].status = "resolved";
                    let offset = start - 1;
                    resolved.entry(id).or_default().push(Window {
                        low: w.low + offset,
                        high: w.high + offset,
                        offset,
                        ..w
                    });
                }
            }
        }
    }
    Ok(resolved)
}

// Only local ordinals and placeholder counts enter the SQL text. Keep the small
// VALUES table outermost so names probe the two unique indexes in sequence.
fn locator_sql(named: bool, count: usize) -> String {
    let placeholders = if named { "?,?" } else { "?" };
    let values = (0..count)
        .map(|i| format!("({i},{placeholders})"))
        .collect::<Vec<_>>()
        .join(",");
    if named {
        format!(
            "WITH wanted(i, dataset, contig) AS (VALUES {values})
            SELECT w.i, ss.id, ss.length, 1, ss.length FROM wanted w
            CROSS JOIN dataset d ON d.name = w.dataset
            CROSS JOIN source_seq ss ON ss.dataset_id = d.id AND ss.seq_name = w.contig
            JOIN project_dataset pd ON pd.dataset_id = ss.dataset_id AND pd.project_id = ?"
        )
    } else {
        format!("WITH wanted(i, id) AS (VALUES {values})
            SELECT w.i, ss.id, ss.length, s.source_start, s.source_end FROM wanted w
            CROSS JOIN assembly_ctg c ON c.id = w.id
            JOIN assembly_seq s ON s.id = c.assembly_seq_id AND s.project_id = c.project_id AND s.hidden = 0
            JOIN source_seq ss ON ss.id = s.source_seq_id
            JOIN project_dataset pd ON pd.dataset_id = ss.dataset_id AND pd.project_id = c.project_id
            WHERE c.project_id = ?")
    }
}

fn n_region_sql(count: usize) -> String {
    format!("SELECT source_seq_id, start_bp, end_bp FROM source_seq_n_region
        WHERE source_seq_id IN ({}) AND (length_bp >= 100 OR NOT EXISTS (SELECT 1 FROM grt_backbone_axes))
        ORDER BY source_seq_id, start_bp, end_bp", vec!["?";count].join(","))
}

fn hit_sql(count: usize) -> String {
    format!(
        "SELECT h.id, h.dataset_id, h.source_seq_id, h.strand, h.query_start, h.query_end,
            h.ref_start, h.ref_end, h.match_length, h.block_length, h.mapq, h.cg_tag
        FROM ref_alignment_hit h INDEXED BY idx_ref_alignment_hit_source_seq
        JOIN source_seq ss ON ss.id = h.source_seq_id AND ss.dataset_id = h.dataset_id
        WHERE h.source_seq_id IN ({}) AND h.reference_chr_id = ?",
        vec!["?"; count].join(",")
    )
}

fn project_hit(
    row: &ReferenceTrackHitRow,
    windows: &[Window],
    source_gaps: &[ReferenceGapInterval],
    ref_gaps: &[ReferenceGapInterval],
    chr_length: i64,
    items: &mut [Item],
) -> Result<()> {
    ensure!(
        positive(row.hit_id)
            && positive(row.block_length)
            && positive(row.query_start)
            && row.query_start <= row.query_end
            && positive(row.query_end)
            && row.ref_start > 0
            && row.ref_start <= row.ref_end
            && row.ref_end <= chr_length
            && matches!(row.strand.as_str(), "+" | "-"),
        "invalid reference hit {}",
        row.hit_id
    );
    let gaps = &ref_gaps[ref_gaps.partition_point(|g| g.end_bp < row.ref_start)..];
    let gaps = &gaps[..gaps.partition_point(|g| g.start_bp <= row.ref_end)];
    let cigar = row.cg_tag.as_deref().unwrap_or_default();
    let blocks = if cigar.is_empty() {
        None
    } else {
        // Guard the shared walker's i64 span sums against corrupt run lengths.
        let raw = cigar.strip_prefix("cg:Z:").unwrap_or(cigar);
        let mut remaining = row.query_end - row.query_start + 1 + row.ref_end - row.ref_start + 1;
        for run in raw.split_terminator(|c: char| !c.is_ascii_digit()) {
            let len = run.parse::<i64>().context("invalid CIGAR length")?;
            ensure!(
                len <= remaining,
                "invalid CIGAR length for hit {}",
                row.hit_id
            );
            remaining -= len;
        }
        ensure!(
            !raw.ends_with(|c: char| c.is_ascii_digit()),
            "invalid CIGAR for hit {}",
            row.hit_id
        );
        Some(
            split_paf_hit_by_reference_gaps(
                row.query_start,
                row.query_end,
                row.ref_start,
                row.ref_end,
                &row.strand,
                cigar,
                gaps,
            )
            .with_context(|| format!("invalid CIGAR for hit {}", row.hit_id))?,
        )
    };
    for w in windows {
        let low = row.query_start.max(w.low);
        let high = row.query_end.min(w.high);
        if low > high {
            continue;
        }
        let mut emit = |piece: ChrViewHitSegment, approximate| {
            items[w.index].hits.push(Hit {
                hit_id: row.hit_id,
                source_seq_id: row.source_seq_id,
                query_start: piece.query_start,
                query_end: piece.query_end,
                query_offset: w.offset,
                ref_start: piece.ref_start,
                ref_end: piece.ref_end,
                strand: row.strand.clone(),
                identity_pct: (100.0 * row.match_length as f64 / row.block_length as f64)
                    .clamp(0., 100.),
                align_length: row.block_length,
                approximate,
            });
        };
        for (a, b) in subtract_gaps(low, high, source_gaps) {
            if let Some(blocks) = &blocks {
                for piece in clip_aligned_blocks(blocks, &row.strand, a, b, gaps) {
                    emit(piece, false);
                }
            } else {
                let query = (row.query_start, row.query_end);
                let reference = (row.ref_start, row.ref_end);
                let reverse = row.strand == "-";
                let clip = project_interval(query, reference, (a, b), reverse);
                for (ref_start, ref_end) in subtract_gaps(clip.0, clip.1, gaps) {
                    let split = (ref_start, ref_end) != clip;
                    let (query_start, query_end) = if split {
                        let (x, y) =
                            project_interval(reference, query, (ref_start, ref_end), reverse);
                        (a.max(x), b.min(y))
                    } else {
                        (a, b)
                    };
                    if query_start <= query_end {
                        emit(
                            ChrViewHitSegment {
                                query_start,
                                query_end,
                                ref_start,
                                ref_end,
                            },
                            split || (a, b) != query,
                        );
                    }
                }
            }
        }
    }
    Ok(())
}

// Inclusive coordinates, computed with half-open offsets to retain one-base slices.
fn project_interval(
    (lo, hi): (i64, i64),
    (start, end): (i64, i64),
    (a, b): (i64, i64),
    reverse: bool,
) -> (i64, i64) {
    let (u, v) = if reverse {
        (hi - b, hi - a + 1)
    } else {
        (a - lo, b - lo + 1)
    };
    let q = i128::from(hi - lo + 1);
    let r = i128::from(end - start + 1);
    (
        start + (i128::from(u) * r / q) as i64,
        start + ((i128::from(v) * r - 1) / q) as i64,
    )
}

fn subtract_gaps(mut low: i64, high: i64, gaps: &[ReferenceGapInterval]) -> Vec<(i64, i64)> {
    let mut pieces = Vec::new();
    for gap in gaps {
        if gap.start_bp > high {
            break;
        }
        if low < gap.start_bp {
            pieces.push((low, gap.start_bp - 1));
        }
        low = low.max(gap.end_bp + 1);
        if low > high {
            break;
        }
    }
    if low <= high {
        pieces.push((low, high));
    }
    pieces
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{Value, json};
    use std::fs;
    use tempfile::{TempDir, tempdir};

    thread_local! {
        pub(super) static BATCH_BINDS: std::cell::RefCell<Vec<usize>> = const { std::cell::RefCell::new(Vec::new()) };
    }

    fn fixture() -> (TempDir, Connection) {
        let root = tempdir().unwrap();
        let conn = Connection::open(root.path().join("project.sqlite")).unwrap();
        crate::db::init_workspace_schema(&conn).unwrap();
        conn.execute_batch("
            INSERT INTO reference_genome(id,name,species_name,assembly_label,fasta_path,fai_path)
                VALUES(1,'ref','test','r','','');
            INSERT INTO reference_chr(id,reference_genome_id,chr_name,chr_order,length)
                VALUES(1,1,'chr1',1,1000),(2,1,'chr2',2,2000);
            INSERT INTO dataset(id,name,assembler,fasta_path,fai_path) VALUES
                (1,'DS1','a','',''),(2,'DS2','b','',''),(3,'DS3','c','',''),(4,'DS4','d','',''),(5,'outside','e','','');
            INSERT INTO source_seq(id,dataset_id,seq_name,seq_order,length) SELECT id,id,'shared',1,200 FROM dataset;
            INSERT INTO project(id,name,version,reference_genome_id,primary_dataset_id,created_at)
                VALUES(1,'p',1,1,1,'1'),(2,'other',1,1,5,'1');
            INSERT INTO project_dataset(project_id,dataset_id,dataset_role,display_order) VALUES
                (1,1,'primary',1),(1,2,'support',2),(1,3,'support',3),(1,4,'support',4),(2,5,'primary',1);
            INSERT INTO assembly_seq(id,project_id,source_seq_id,instance_key,orient,source_start,source_end,hidden,created_at) VALUES
                (1,1,1,'split','-',10,40,0,'1'),(2,1,1,'hidden','+',1,200,1,'1'),
                (3,2,1,'foreign','+',1,200,0,'1'),(4,1,5,'outside','+',1,200,0,'1'),
                (5,2,1,'other','+',1,200,0,'1');
            INSERT INTO assembly_ctg(id,project_id,assembly_seq_id,name,created_at) VALUES
                (1,1,1,'alias','1'),(2,1,2,'hidden','1'),(3,2,3,'foreign','1'),(4,1,4,'outside','1'),(5,1,5,'other','1');
            INSERT INTO ref_alignment_hit(id,dataset_id,source_seq_id,reference_chr_id,strand,query_start,query_end,
                ref_start,ref_end,match_length,block_length,mapq,run_name,cg_tag) VALUES
                (1,1,1,1,'+',10,40,100,129,28,33,60,'a','10M3I5M2D13M'),
                (2,2,2,1,'-',10,40,100,129,28,33,60,'b','10M3I5M2D13M'),
                (3,3,3,1,'+',1,10,201,215,16,15,60,'c',NULL),
                (4,3,3,2,'+',1,10,1,10,10,10,60,'other chr','bad'),
                (5,5,5,1,'+',1,10,1,10,10,10,60,'foreign','bad'),
                (6,2,3,1,'+',1,10,1,10,10,10,60,'wrong dataset','bad');
        ").unwrap();
        (root, conn)
    }

    fn named(ds: &str, low: i64, high: i64) -> Value {
        json!({"datasetName":ds,"contigName":"shared","low":low,"high":high})
    }
    fn local(id: i64, low: i64, high: i64) -> Value {
        json!({"assemblyCtgId":id,"low":low,"high":high})
    }
    fn read(root: &TempDir, sources: Vec<Value>) -> Result<FinalPathReferenceHits> {
        let params =
            serde_json::from_value(json!({"projectId":1,"chrName":"chr1","sources":sources}))?;
        list_final_path_reference_hits(&root.path().join("project.sqlite"), root.path(), &params)
    }
    fn ranges(item: &Item) -> Vec<(i64, i64, i64, i64)> {
        item.hits
            .iter()
            .map(|h| (h.query_start, h.query_end, h.ref_start, h.ref_end))
            .collect()
    }

    #[test]
    fn light_and_full_are_identical_scoped_and_read_only() {
        let (root, conn) = fixture();
        let sources = vec![
            named("DS3", 1, 10),
            named("DS1", 1, 200),
            named("DS2", 1, 200),
            named("DS4", 1, 200),
            named("outside", 1, 10),
            named("ds3", 1, 10),
            named("DS3 ", 1, 10),
            named("DS1", 1, 201),
            local(1, 1, 32),
            local(2, 1, 1),
            local(3, 1, 1),
            local(4, 1, 1),
            local(5, 1, 1),
            local(77, 1, 1),
            json!({"datasetName":"DS1","contigName":"alias","low":1,"high":2}),
        ];
        let mut results = Vec::new();
        for full in [false, true] {
            if full {
                // An all-gap FASTA would hide every band if this operation scanned it.
                let fasta = root.path().join("ref.fa");
                fs::write(&fasta, format!(">chr1\n{}\n", "N".repeat(1000))).unwrap();
                conn.execute(
                    "UPDATE reference_genome SET fasta_path=?",
                    [fasta.to_str().unwrap()],
                )
                .unwrap();
                fs::write(
                    root.path().join("ds.fa"),
                    format!(">shared\n{}\n", "A".repeat(200)),
                )
                .unwrap();
                conn.execute(
                    "UPDATE dataset SET fasta_path=?",
                    [root.path().join("ds.fa").to_str().unwrap()],
                )
                .unwrap();
            }
            let db = root.path().join("project.sqlite");
            let before = fs::read(&db).unwrap();
            let result = read(&root, sources.clone()).unwrap();
            assert_eq!(before, fs::read(db).unwrap());
            for (i, item) in result.items.iter().enumerate() {
                assert_eq!(item.source_index, i);
                assert_eq!(item.status, if i < 4 { "resolved" } else { "unresolved" });
                if i >= 3 {
                    assert!(item.hits.is_empty());
                }
            }
            assert_eq!(result.items.len(), sources.len());
            assert_eq!(result.items[1].hits[0].source_seq_id, 1);
            assert_eq!(result.items[2].hits[0].source_seq_id, 2);
            results.push(serde_json::to_value(result).unwrap());
        }
        assert_eq!(results[0], results[1]);
        assert_eq!(
            results[0]["items"][0],
            json!({"sourceIndex":0,"status":"resolved","hits":[{
                "sourceSeqId":3,"hitId":3,"queryStart":1,"queryEnd":10,"queryOffset":0,"strand":"+",
                "refStart":201,"refEnd":215,"identityPct":100.0,"alignLength":15,"approximate":false
            }]})
        );
        assert_eq!(
            serde_json::to_value(read(&root, vec![]).unwrap()).unwrap(),
            json!({"projectId":1,"chrName":"chr1","referenceChrId":1,"chrLength":1000,"items":[]})
        );
    }

    #[test]
    fn exact_indels_one_base_repeated_adoption_and_display_orientation() {
        let (root, conn) = fixture();
        for (ds, strand, insertion, expected) in [("DS1", "+", 20, 110), ("DS2", "-", 28, 114)] {
            for orient in ["+", "-"] {
                conn.execute(
                    "UPDATE assembly_seq SET orient=?,source_seq_id=? WHERE id=1",
                    params![orient, if ds == "DS1" { 1 } else { 2 }],
                )
                .unwrap();
                let r = read(
                    &root,
                    vec![
                        named(ds, 23, 23),
                        local(1, 14, 14),
                        named(ds, insertion, insertion + 2),
                        named(ds, 23, 23),
                        local(1, 1, 31),
                    ],
                )
                .unwrap();
                for i in [0, 1, 3] {
                    assert_eq!(ranges(&r.items[i]), vec![(23, 23, expected, expected)]);
                    let hit = &r.items[i].hits[0];
                    assert_eq!(hit.query_offset, if i == 1 { 9 } else { 0 });
                    assert_eq!(hit.strand, strand);
                    assert!(!hit.approximate);
                    assert_eq!(hit.align_length, 33);
                    assert_eq!(hit.identity_pct, 2800. / 33.);
                }
                assert_eq!(r.items[2].status, "resolved");
                assert!(r.items[2].hits.is_empty());
                assert_eq!(ranges(&r.items[4]), vec![(10, 40, 100, 129)]);
            }
        }
    }

    #[test]
    fn metadata_source_ns_and_persisted_reference_sentinel() {
        let (root, conn) = fixture();
        fs::create_dir(root.path().join("metadata")).unwrap();
        fs::write(root.path().join("metadata/reference_segments.tsv"),
            "reference_chr_name\tsegment_order\tsegment_start_bp\tsegment_end_bp\nchr1\t1\t1\t111\nchr1\t2\t118\t1000\n").unwrap();
        conn.execute_batch("INSERT INTO source_seq_n_region(source_seq_id,start_bp,end_bp,length_bp) VALUES(1,25,30,6),(2,25,30,6)").unwrap();
        let both = || {
            read(&root, vec![named("DS1", 10, 40), named("DS2", 10, 40)])
                .unwrap()
                .items
        };
        let split = both();
        assert_eq!(
            ranges(&split[0]),
            vec![(10, 24, 100, 111), (31, 40, 120, 129)]
        );
        assert_eq!(
            ranges(&split[1]),
            vec![(10, 21, 118, 129), (31, 40, 100, 109)]
        );
        assert!(split.iter().flat_map(|i| &i.hits).all(|h| !h.approximate));
        conn.execute_batch("INSERT INTO reference_chr_segment(reference_chr_id,segment_order,start_bp,end_bp) VALUES(1,1,1,1000)").unwrap();
        assert_eq!(
            ranges(&both()[0]),
            vec![(10, 24, 100, 111), (31, 40, 120, 129)]
        );
        conn.execute_batch("INSERT INTO grt_package VALUES(1,'test','1','1','r','DS1','[]',0,'','','','','','','{}');
            INSERT INTO grt_backbone_axes VALUES(1,'{}')").unwrap();
        assert_eq!(ranges(&both()[0]), vec![(10, 40, 100, 129)]);
        conn.execute_batch("UPDATE reference_chr_segment SET segment_order=0,start_bp=0,end_bp=0")
            .unwrap();
        assert!(both().iter().all(|item| item.hits.is_empty()));
    }

    #[test]
    fn deletion_inside_a_reference_gap_cannot_join_two_exact_pieces() {
        let (root, conn) = fixture();
        conn.execute_batch("INSERT INTO reference_chr_segment(reference_chr_id,segment_order,start_bp,end_bp) VALUES(1,1,1,114),(1,2,117,1000)").unwrap();
        let r = read(&root, vec![named("DS1", 19, 29), named("DS2", 21, 31)]).unwrap();
        assert_eq!(
            ranges(&r.items[0]),
            vec![(19, 27, 109, 114), (28, 29, 117, 118)]
        );
        assert_eq!(
            ranges(&r.items[1]),
            vec![(21, 22, 117, 118), (23, 31, 109, 114)]
        );
        assert!(r.items.iter().flat_map(|i| &i.hits).all(|h| !h.approximate));
    }

    #[test]
    fn endpoint_projection_is_wide_strand_aware_and_never_bridges_gaps() {
        let (root, conn) = fixture();
        assert_eq!(
            project_interval((1, MAX_SAFE), (1, MAX_SAFE), (MAX_SAFE, MAX_SAFE), false),
            (MAX_SAFE, MAX_SAFE)
        );
        conn.execute_batch("INSERT INTO ref_alignment_hit(id,dataset_id,source_seq_id,reference_chr_id,strand,query_start,query_end,
            ref_start,ref_end,match_length,block_length,mapq,run_name) VALUES
            (7,3,3,1,'-',1,10,201,215,-1,15,60,'reverse'),(8,3,3,1,'+',1,10,301,310,10,10,60,'equal');").unwrap();
        let one = read(&root, vec![named("DS3", 2, 2)]).unwrap();
        assert_eq!(
            ranges(&one.items[0]),
            vec![(2, 2, 202, 203), (2, 2, 213, 214), (2, 2, 302, 302)]
        );
        assert!(one.items[0].hits.iter().all(|h| h.approximate));
        assert_eq!(one.items[0].hits[1].identity_pct, 0.);
        conn.execute_batch("INSERT INTO reference_chr_segment(reference_chr_id,segment_order,start_bp,end_bp) VALUES(1,1,1,204),(1,2,210,1000)").unwrap();
        let split = read(&root, vec![named("DS3", 2, 9)]).unwrap();
        assert_eq!(
            ranges(&split.items[0]),
            vec![
                (2, 3, 202, 204),
                (7, 9, 210, 214),
                (2, 4, 210, 214),
                (8, 9, 202, 204),
                (2, 9, 302, 309)
            ]
        );
        assert!(split.items[0].hits.iter().all(|h| h.approximate));
    }

    #[test]
    fn malformed_locators_missing_scope_database_failure_and_corruption_reject() {
        let (root, conn) = fixture();
        for invalid in [
            json!({"datasetName":"DS1","low":1,"high":1}),
            json!([1, 1, 1]),
            json!({"datasetName":"DS1","contigName":"shared","assemblyCtgId":1,"low":1,"high":1}),
            json!({"assemblyCtgId":1,"low":1,"high":1,"source":null}),
            json!({"assemblyCtgId":1,"low":1.5,"high":2}),
            named(" ", 1, 1),
            local(0, 1, 1),
            local(MAX_SAFE + 1, 1, 1),
            local(1, 0, 1),
            local(1, 3, 2),
            local(1, 1, MAX_SAFE + 1),
        ] {
            assert!(read(&root, vec![invalid.clone()]).is_err(), "{invalid}");
        }
        for (project_id, chr) in [
            (1, ""),
            (1, "Chr1"),
            (1, "chr1 "),
            (0, "chr1"),
            (9, "chr1"),
            (MAX_SAFE + 1, "chr1"),
        ] {
            let params = FinalPathReferenceParams {
                project_id,
                chr_name: chr.into(),
                sources: vec![],
            };
            assert!(
                list_final_path_reference_hits(
                    &root.path().join("project.sqlite"),
                    root.path(),
                    &params
                )
                .is_err()
            );
        }
        let absent = tempdir().unwrap();
        assert!(read(&absent, vec![]).is_err());
        assert!(!absent.path().join("project.sqlite").exists());
        for cigar in [
            "31M",
            "10M0",
            "30M1I0",
            "31S",
            "9223372036854775807M1M",
            " ",
        ] {
            conn.execute("UPDATE ref_alignment_hit SET cg_tag=? WHERE id=1", [cigar])
                .unwrap();
            let error = read(&root, vec![named("DS1", 10, 40)]).unwrap_err();
            assert!(error.to_string().contains("CIGAR"), "{error}");
        }
        conn.execute_batch("DROP TABLE ref_alignment_hit").unwrap();
        assert!(read(&root, vec![local(1, 1, 1)]).is_err());
    }

    #[test]
    fn indexed_bounded_batches_for_both_locator_types_and_evidence() {
        let (root, conn) = fixture();
        for (sql, expected) in [
            (
                locator_sql(true, BATCH / 2),
                "SEARCH ss USING INDEX sqlite_autoindex_source_seq",
            ),
            (
                locator_sql(false, BATCH),
                "SEARCH c USING INTEGER PRIMARY KEY",
            ),
            (
                n_region_sql(BATCH),
                "SEARCH source_seq_n_region USING INDEX idx_source_seq_n_region_source_seq",
            ),
            (
                hit_sql(BATCH),
                "SEARCH h USING INDEX idx_ref_alignment_hit_source_seq",
            ),
        ] {
            let mut stmt = conn.prepare(&format!("EXPLAIN QUERY PLAN {sql}")).unwrap();
            let count = stmt.parameter_count();
            assert!(count <= 900);
            let plan = stmt
                .query_map(params_from_iter(vec![1; count]), |r| r.get::<_, String>(3))
                .unwrap()
                .collect::<rusqlite::Result<Vec<_>>>()
                .unwrap();
            assert!(plan.iter().any(|line| line.contains(expected)), "{plan:?}");
        }
        conn.execute_batch("WITH RECURSIVE n(i) AS (SELECT 100 UNION ALL SELECT i+1 FROM n WHERE i<1000)
            INSERT INTO source_seq(id,dataset_id,seq_name,seq_order,length) SELECT i,1,'s'||i,i,10 FROM n;
            INSERT INTO assembly_seq(id,project_id,source_seq_id,source_end,created_at) SELECT id,1,id,10,'1' FROM source_seq WHERE id>=100;
            INSERT INTO assembly_ctg(id,project_id,assembly_seq_id,name,created_at) SELECT id,1,id,seq_name,'1' FROM source_seq WHERE id>=100;
            INSERT INTO ref_alignment_hit(dataset_id,source_seq_id,reference_chr_id,strand,query_start,query_end,
                ref_start,ref_end,match_length,block_length,mapq,run_name)
                SELECT 1,id,1,'+',1,10,1,10,10,10,60,'run' FROM source_seq WHERE id>=100;").unwrap();
        let mut sources = Vec::new();
        for id in 100..=1000 {
            sources.push(local(id, 1, 10));
            sources
                .push(json!({"datasetName":"DS1","contigName":format!("s{id}"),"low":1,"high":10}));
        }
        BATCH_BINDS.with(|counts| counts.borrow_mut().clear());
        let result = read(&root, sources).unwrap();
        // 3 name batches, 2 ID batches, then 2 paired N/hit batches for 901 unique sources.
        assert_eq!(
            BATCH_BINDS.with(|counts| counts.take()),
            [899, 899, 7, 900, 3, 899, 900, 2, 3]
        );
        assert_eq!(result.items.len(), 1802);
        for (i, item) in result.items.iter().enumerate() {
            assert_eq!(item.hits.len(), 1);
            assert_eq!(item.hits[0].source_seq_id, 100 + (i / 2) as i64);
        }
    }
}
