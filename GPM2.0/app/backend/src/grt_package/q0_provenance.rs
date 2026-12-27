//! Package-3 q0 proof verification. Never rerun today's selector or compare its
//! installed code hash: a historical package is checked against its own frozen
//! input bytes, selected original intervals and exact source/evidence rows.
use super::*;
use serde_json::json;
mod breakpoints;

const SELECTION: &str = "metadata/grt_q0_selection.json";
const FREEZE: &str = "metadata/grt_q0_freeze.json";

#[derive(Clone, Debug, Deserialize, Eq, Hash, Ord, PartialEq, PartialOrd)]
struct Source {
    dataset: String,
    contig: String,
}
impl Source {
    fn key(&self) -> (String, String) {
        (self.dataset.clone(), self.contig.clone())
    }
}
#[derive(Clone, Copy, Debug, Deserialize, Eq, Hash, Ord, PartialEq, PartialOrd)]
struct Span {
    start: usize,
    end: usize,
}
impl Span {
    fn check(self, length: usize) -> Result<Self> {
        if self.start >= self.end || self.end > length {
            return invalid("source interval is out of bounds");
        }
        Ok(self)
    }
    fn contains(self, other: Self) -> bool {
        self.start <= other.start && other.end <= self.end
    }
    // Only whole arms between consecutive certified fences are parent domains.
    // With no fences this reduces to the entire uncut source.
    fn is_arm(self, length: usize, edges: &[[usize; 2]]) -> bool {
        let i = edges.partition_point(|edge| edge[1] <= self.start);
        self.start == if i == 0 { 0 } else { edges[i - 1][1] }
            && self.end == edges.get(i).map_or(length, |edge| edge[0])
    }
}
#[derive(Deserialize)]
struct FrozenSource {
    source: Source,
    length: usize,
    occupied: Vec<Span>,
    available: Vec<Span>,
    informative_intervals: Vec<Span>,
    forbidden_edges: Option<Vec<[usize; 2]>>,
    #[serde(default)]
    donor_exclusions: Option<Vec<Span>>,
}
#[derive(Deserialize)]
struct FrozenMember {
    donor_set_id: String,
    member_id: String,
    source: Source,
    available_member_intervals: Vec<Span>,
}
#[derive(Deserialize)]
struct Freeze {
    schema: String,
    package_schema_version: String,
    selection: String,
    artifacts: BTreeMap<String, String>,
    primary_fallback_dataset: Option<String>,
    source_fastas: BTreeMap<String, String>,
    sources: Vec<FrozenSource>,
    members: Vec<FrozenMember>,
}
#[derive(Deserialize)]
struct Slice {
    source: Source,
    interval: Span,
    orientation: String,
    placement_id: Value,
}
#[derive(Deserialize)]
struct Join {
    kind: String,
    join_id: Value,
    n_bp: usize,
    gap_source: Option<Source>,
    gap_interval: Option<Span>,
}
#[derive(Deserialize)]
struct SelectedPath {
    slices: Vec<Slice>,
    joins: Vec<Join>,
}
#[derive(Deserialize)]
struct Search {
    // Null is an explicit unselected chromosome; a missing decision is corrupt.
    #[serde(deserialize_with = "required_selected_path")]
    path: Option<SelectedPath>,
}
fn required_selected_path<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> std::result::Result<Option<SelectedPath>, D::Error> {
    Option::<SelectedPath>::deserialize(deserializer)
}
#[derive(Deserialize)]
struct OriginalScaffold {
    record: String,
    source: Source,
    length: usize,
    path: Option<SelectedPath>,
}
#[derive(Deserialize)]
struct PrimaryFallback {
    dataset: String,
    records: Vec<OriginalScaffold>,
}
#[derive(Deserialize)]
struct Occupancy {
    source: Source,
    intervals: Vec<Span>,
}
// Optional fields with a required type when present must not accept explicit null.
fn present<'de, D: serde::Deserializer<'de>, T: Deserialize<'de>>(
    deserializer: D,
) -> std::result::Result<Option<T>, D::Error> {
    T::deserialize(deserializer).map(Some)
}
#[derive(Deserialize)]
struct PlacementTrim {
    chromosome: String,
    #[serde(flatten)]
    source: Source,
    strand: String,
    parent_domain: Span,
    trimmed_domain: Span,
    reason: String,
    #[serde(default)]
    seam_proof_sha256: Option<String>,
}
#[derive(Deserialize)]
struct Construction {
    schema: String,
    certificate: Option<breakpoints::Certificate>,
    occupied_intervals: Option<Vec<Occupancy>>,
    #[serde(default)]
    breakpoint_reviews: Vec<breakpoints::Review>,
    #[serde(default)]
    placement_trims: Vec<PlacementTrim>,
    primary_fallback: Option<PrimaryFallback>,
    selector_identity: String,
    searches: BTreeMap<String, Search>,
    evidence: BTreeMap<String, Value>,
}
#[derive(Deserialize)]
struct Selection {
    schema: String,
    artifact_hashes: BTreeMap<String, String>,
    construction: Construction,
}

fn invalid<T>(message: impl std::fmt::Display) -> Result<T> {
    grt_err("INVALID_Q0_SELECTION", message)
}
fn lowercase_sha256(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}
fn decode<T: serde::de::DeserializeOwned>(root: &Path, relative: &str) -> Result<T> {
    serde_json::from_value(read_json(root, relative)?)
        .map_err(|error| grt_anyhow("INVALID_Q0_SELECTION", format!("{relative}: {error}")))
}
// Python's row identities use ensure_ascii=True, sorted keys, and compact JSON.
// These hashes contain strings/integers, not floating-point algorithm scores.
pub(super) fn canonical(value: &impl Serialize) -> Result<String> {
    let encoded = serde_json::to_string(value)?;
    let mut output = String::new();
    for ch in encoded.chars() {
        if ch <= '\u{7e}' {
            output.push(ch);
        } else {
            for unit in ch.encode_utf16(&mut [0; 2]) {
                output.push_str(&format!("\\u{unit:04x}"));
            }
        }
    }
    Ok(output)
}
pub(super) fn stable_id(prefix: &str, value: &impl Serialize) -> Result<String> {
    Ok(format!(
        "{prefix}-{}",
        &sha256_bytes(canonical(value)?.as_bytes())[..24]
    ))
}
fn merge(mut spans: Vec<Span>) -> Vec<Span> {
    spans.sort();
    let mut result: Vec<Span> = Vec::new();
    for span in spans {
        if let Some(last) = result.last_mut()
            && last.end >= span.start
        {
            last.end = last.end.max(span.end);
            continue;
        }
        result.push(span);
    }
    result
}
fn subtract(domain: &[Span], removed: &[Span]) -> Vec<Span> {
    let mut result = Vec::new();
    for span in domain {
        let mut cursor = span.start;
        for cut in removed {
            if cut.end <= cursor || cut.start >= span.end {
                continue;
            }
            if cut.start > cursor {
                result.push(Span {
                    start: cursor,
                    end: cut.start.min(span.end),
                });
            }
            cursor = cursor.max(cut.end).min(span.end);
        }
        if cursor < span.end {
            result.push(Span {
                start: cursor,
                end: span.end,
            });
        }
    }
    result
}
fn informative(sequence: &str) -> Vec<Span> {
    let bytes = sequence.as_bytes();
    let mut gaps = Vec::new();
    let mut cursor = 0;
    while cursor < bytes.len() {
        if bytes[cursor] != b'N' {
            cursor += 1;
            continue;
        }
        let start = cursor;
        while cursor < bytes.len() && bytes[cursor] == b'N' {
            cursor += 1;
        }
        if cursor - start >= 100 {
            gaps.push(Span { start, end: cursor });
        }
    }
    subtract(
        &[Span {
            start: 0,
            end: bytes.len(),
        }],
        &gaps,
    )
}
fn unique_spans(spans: &mut [Span]) -> Result<()> {
    spans.sort();
    if spans.windows(2).any(|pair| pair[0].end > pair[1].start) {
        return invalid("path repeats an original source interval");
    }
    Ok(())
}
fn source_span(row: &TsvRow) -> Result<Span> {
    let (start, end) = interval(row, "source_start", "source_end", "q source")?;
    Ok(Span {
        start: (start - 1) as usize,
        end: end as usize,
    })
}
pub(super) fn card_key(
    dataset: &str,
    contig: &str,
    chromosome: &str,
    assignments: &HashMap<(String, String), HashSet<String>>,
) -> String {
    let targets = assignments.get(&(dataset.to_string(), contig.to_string()));
    let mode = if targets.is_some_and(|targets| targets.contains(chromosome)) {
        "normal"
    } else if targets.is_some_and(|targets| !targets.is_empty()) {
        "cross_chr_grt_usage"
    } else {
        "grt_promoted"
    };
    format!("{dataset}:{contig}:{chromosome}:{mode}")
}

type RootKey = (String, String, String, String);
type TrimIndex<'a> = HashSet<(&'a str, &'a Source, Span, &'a str)>;

fn index_trims<'a>(
    construction: &'a Construction,
    sources: &HashMap<(String, String), String>,
    cuts: &breakpoints::Fences,
    initial_datasets: &HashSet<String>,
) -> Result<TrimIndex<'a>> {
    let mut trims = TrimIndex::new();
    for trim in &construction.placement_trims {
        let key = trim.source.key();
        let length = sources.get(&key).ok_or_else(|| grt_anyhow("INVALID_Q0_SELECTION", "unknown trim source"))?.len();
        let edges = cuts.get(&key).map_or(&[][..], Vec::as_slice);
        let parent = trim.parent_domain.check(length)?;
        let domain = trim.trimmed_domain.check(length)?;
        if !initial_datasets.contains(&trim.source.dataset)
            || !construction.searches.contains_key(&trim.chromosome)
            || !matches!(trim.strand.as_str(), "+" | "-")
            || !parent.is_arm(length, edges)
            || !parent.contains(domain) || domain == parent
            || trim.reason.trim().is_empty()
            || trim.seam_proof_sha256.as_deref().is_some_and(|s| !lowercase_sha256(s))
            || !trims.insert((&trim.chromosome, &trim.source, domain, &trim.strand))
        {
            return invalid("invalid or duplicate placement trim");
        }
    }
    Ok(trims)
}

fn validate_placement(
    chromosome: &str,
    slice: &Slice,
    length: usize,
    edges: &[[usize; 2]],
    trims: &TrimIndex<'_>,
) -> Result<()> {
    let (chr, ds, q, start, end, strand): (&str, &str, &str, usize, usize, &str) =
        Deserialize::deserialize(&slice.placement_id)
            .map_err(|e| grt_anyhow("INVALID_Q0_SELECTION", format!("invalid placement identity: {e}")))?;
    let domain = Span { start, end }.check(length)?;
    if chr != chromosome || ds != slice.source.dataset || q != slice.source.contig
        || strand != slice.orientation || !domain.contains(slice.interval)
        || !(domain.is_arm(length, edges) || trims.contains(&(chr, &slice.source, domain, strand)))
    {
        return invalid("slice outside placement or unattested placement domain");
    }
    Ok(())
}

#[derive(Default)]
pub(super) struct Q0Proof {
    roots: HashMap<RootKey, Vec<(Span, HashSet<String>)>>,
}

pub(super) fn validate_q0(
    root: &Path,
    tables: &HashMap<&'static str, TsvTable>,
    sources: &HashMap<(String, String), String>,
    assignments: &HashMap<(String, String), HashSet<String>>,
    q_versions: &[&str],
) -> Result<Q0Proof> {
    let freeze: Freeze = decode(root, FREEZE)?;
    let selection: Selection = decode(root, SELECTION)?;
    let construction = &selection.construction;
    let (backbone, fenced, supports_trims) = match (
        freeze.schema.as_str(), construction.schema.as_str(), construction.selector_identity.as_str(),
    ) {
        ("lgz_q0_donor_freeze_v4", "lgz_q0_dataset_backbone_v3", "cgat-coverage-backbone-v4") => (true, true, true),
        ("lgz_q0_donor_freeze_v3", "lgz_q0_dataset_backbone_v2", "cgat-coverage-backbone-v3") => (true, true, false),
        ("lgz_q0_donor_freeze_v2", "lgz_q0_dataset_backbone_v1", _) => (true, false, false),
        ("lgz_q0_donor_freeze_v2", "lgz_q0_construction_v1", _) => (false, false, false),
        _ => return invalid("unknown or mismatched q0 construction"),
    };
    if (!supports_trims && !construction.placement_trims.is_empty())
        || freeze.package_schema_version
            != field(one_row(tables, "metadata/package.tsv")?, "schema_version")?
        || selection.schema != "lgz_q0_selection_artifact_v1"
        || freeze.selection != SELECTION
    {
        return invalid("unsupported q0 freeze/selection schema");
    }
    required_bundle_file(root, SELECTION, "q0 selection")?;
    let mut required = [
        SELECTION,
        "grt/q/q0.fa",
        "metadata/grt_recipe.tsv",
        "metadata/grt_contig_roles.tsv",
        "metadata/grt_donor_sets.tsv",
        "metadata/grt_donor_members.tsv",
        "metadata/grt_donor_fragments.tsv",
        "metadata/grt_contig_quality.tsv",
        "metadata/grt_telomere_rules.tsv",
    ]
    .into_iter()
    .map(str::to_string)
    .collect::<HashSet<_>>();
    for row in &table(tables, "metadata/grt_donor_sets.tsv")?.rows {
        for key in ["fasta_relpath", "manifest_relpath"] {
            required.insert(field(row, key)?.to_string());
        }
    }
    if freeze.artifacts.keys().cloned().collect::<HashSet<_>>() != required {
        return invalid("incomplete frozen artifact inventory");
    }
    for path in freeze.artifacts.keys() {
        required_bundle_file(root, path, "q0 frozen artifact")?;
    }
    let expected_raw = selection
        .construction
        .evidence
        .values()
        .filter_map(|row| {
            row.get("artifact")
                .and_then(Value::as_str)
                .or_else(|| row.get("catalog").and_then(Value::as_str))
        })
        .map(str::to_string)
        .collect::<HashSet<_>>();
    if selection
        .artifact_hashes
        .keys()
        .cloned()
        .collect::<HashSet<_>>()
        != expected_raw
    {
        return invalid("incomplete q0 raw evidence inventory");
    }
    for path in selection.artifact_hashes.keys() {
        required_bundle_file(root, path, "q0 raw evidence")?;
    }
    // Later add-dataset operations extend the project, not this locked q0
    // input set. The recipe itself is a hash-bound frozen artifact above.
    let recipe = one_row(tables, "metadata/grt_recipe.tsv")?;
    let mut initial_datasets = json_string_list(
        field(recipe, "support_datasets_json")?,
        "recipe.support_datasets_json",
    )?
    .into_iter()
    .collect::<HashSet<_>>();
    initial_datasets.insert(field(recipe, "primary_dataset")?.to_string());
    let expected_fastas = table(tables, "metadata/datasets.tsv")?
        .rows
        .iter()
        .filter(|row| {
            row.get("dataset_name")
                .is_some_and(|name| initial_datasets.contains(name))
        })
        .map(|row| {
            Ok((
                field(row, "dataset_name")?.to_string(),
                field(row, "fasta_relpath")?.to_string(),
            ))
        })
        .collect::<Result<BTreeMap<_, _>>>()?;
    if expected_fastas.keys().cloned().collect::<HashSet<_>>() != initial_datasets
        || freeze.source_fastas != expected_fastas
    {
        return invalid("q0 source FASTA inventory differs from locked recipe datasets");
    }
    let cuts = breakpoints::bound_fences(fenced, root, tables, sources, &freeze, &selection)?;
    let trims = index_trims(construction, sources, &cuts, &initial_datasets)?;

    let q_rows = &table(tables, "metadata/grt_q_segments.tsv")?.rows;
    let actual_q0 = q_rows
        .iter()
        .filter(|row| row.get("q_version").map(String::as_str) == Some("q0"))
        .collect::<Vec<_>>();
    let mut expected_rows = Vec::new();
    let mut occupied: HashMap<(String, String), Vec<Span>> = HashMap::new();
    let mut paths: BTreeMap<_, _> = selection
        .construction
        .searches
        .iter()
        .filter_map(|(name, search)| search.path.as_ref().map(|path| (name, path)))
        .collect();
    if let Some(fallback) = &selection.construction.primary_fallback {
        if !paths.is_empty() {
            return invalid("mixed reference and primary paths");
        }
        for record in &fallback.records {
            if let Some(path) = &record.path
                && (!backbone || paths.insert(&record.record, path).is_some())
            {
                return invalid("invalid primary scaffold path");
            }
        }
    }
    for (chr, path) in paths {
        if path.slices.is_empty() || path.joins.len() != path.slices.len() - 1 {
            return invalid("invalid selected q0 path shape");
        }
        let mut cursor: usize = 1;
        for (index, slice) in path.slices.iter().enumerate() {
            let sequence = sources
                .get(&slice.source.key())
                .ok_or_else(|| grt_anyhow("INVALID_Q0_SELECTION", "unknown selected q0 source"))?;
            let span = slice.interval.check(sequence.len())?;
            orientation(&slice.orientation, "q0 selected orientation")?;
            if fenced {
                let edges = cuts.get(&slice.source.key()).map_or(&[][..], Vec::as_slice);
                validate_placement(chr, slice, sequence.len(), edges, &trims)?;
            } else if (backbone && !slice.placement_id.is_array())
                || (!backbone && !slice.placement_id.is_string())
            {
                return invalid("invalid versioned q0 placement identity");
            }
            occupied.entry(slice.source.key()).or_default().push(span);
            let segment_id = stable_id(
                "q0-source",
                &json!([
                    chr,
                    index,
                    slice.placement_id,
                    span.start,
                    span.end,
                    slice.orientation
                ]),
            )?;
            let evidence_id = stable_id(
                "ev-q0-selection",
                &json!([segment_id, selection.construction.selector_identity]),
            )?;
            let next = cursor
                .checked_add(span.end - span.start)
                .ok_or_else(|| grt_anyhow("INVALID_Q0_SELECTION", "q0 coordinate overflow"))?;
            let mut row = types::Q_SEGMENTS_HEADER
                .iter()
                .map(|key| (key.to_string(), String::new()))
                .collect::<TsvRow>();
            for (key, value) in [
                ("q_version", "q0".to_string()),
                ("chr", chr.clone()),
                ("segment_id", segment_id),
                ("segment_kind", "source".to_string()),
                ("q_start", cursor.to_string()),
                ("q_end", (next - 1).to_string()),
                ("dataset_name", slice.source.dataset.clone()),
                ("contig_name", slice.source.contig.clone()),
                ("source_start", (span.start + 1).to_string()),
                ("source_end", span.end.to_string()),
                ("orientation", slice.orientation.clone()),
                (
                    "source_card_key",
                    card_key(
                        &slice.source.dataset,
                        &slice.source.contig,
                        chr,
                        assignments,
                    ),
                ),
                ("evidence_ids_json", canonical(&vec![evidence_id])?),
            ] {
                row.insert(key.to_string(), value);
            }
            expected_rows.push(row);
            cursor = next;
            if let Some(join) = path.joins.get(index) {
                if (backbone && !join.join_id.is_array())
                    || (!backbone && !join.join_id.is_string())
                {
                    return invalid("invalid versioned q0 join identity");
                }
                if join.kind == "input_assembly_gap" {
                    let source = join
                        .gap_source
                        .as_ref()
                        .ok_or_else(|| grt_anyhow("INVALID_Q0_SELECTION", "N gap lacks source"))?;
                    let sequence = sources.get(&source.key()).ok_or_else(|| {
                        grt_anyhow("INVALID_Q0_SELECTION", "unknown N-gap source")
                    })?;
                    let gap = join
                        .gap_interval
                        .ok_or_else(|| grt_anyhow("INVALID_Q0_SELECTION", "N gap lacks interval"))?
                        .check(sequence.len())?;
                    if gap.end - gap.start != join.n_bp
                        || !sequence.as_bytes()[gap.start..gap.end]
                            .iter()
                            .all(|byte| *byte == b'N')
                    {
                        return invalid("q0 N gap differs from original source");
                    }
                    occupied.entry(source.key()).or_default().push(gap);
                }
                if join.n_bp != 0 {
                    let next = cursor
                        .checked_add(join.n_bp)
                        .ok_or_else(|| grt_anyhow("INVALID_Q0_SELECTION", "q0 gap overflow"))?;
                    let mut row = types::Q_SEGMENTS_HEADER
                        .iter()
                        .map(|key| (key.to_string(), String::new()))
                        .collect::<TsvRow>();
                    for (key, value) in [
                        ("q_version", "q0".to_string()),
                        ("chr", chr.clone()),
                        ("segment_id", stable_id("q0-gap", &join.join_id)?),
                        ("segment_kind", "gap".to_string()),
                        ("q_start", cursor.to_string()),
                        ("q_end", (next - 1).to_string()),
                        ("evidence_ids_json", "[]".to_string()),
                    ] {
                        row.insert(key.to_string(), value);
                    }
                    expected_rows.push(row);
                    cursor = next;
                }
            }
        }
    }
    let fallback = selection.construction.primary_fallback.as_ref();
    if fallback.map(|f| &f.dataset) != freeze.primary_fallback_dataset.as_ref() {
        return invalid("primary Q0 inventory differs from freeze");
    }
    if let Some(f) = fallback {
        if f.records.is_empty() || f.dataset != field(recipe, "primary_dataset")? {
            return invalid(
                "original scaffolds require the locked primary dataset and no chromosome path",
            );
        }
        for scaffold in &f.records {
            let Source { dataset, contig } = &scaffold.source;
            let n = scaffold.length;
            if dataset != &f.dataset
                || n == 0
                || sources.get(&scaffold.source.key()).map(String::len) != Some(n)
                || scaffold.record != stable_id("q0-primary", &json!([dataset, contig]))?
            {
                return invalid("Q0 original scaffold differs from its complete primary source");
            }
            if scaffold.path.is_some() {
                let spans = occupied
                    .get(&scaffold.source.key())
                    .cloned()
                    .unwrap_or_default();
                if merge(spans) != vec![Span { start: 0, end: n }] {
                    return invalid("incomplete primary scaffold");
                }
                continue;
            }
            let segment = stable_id(
                "q0-original-source",
                &json!([{"dataset": dataset, "contig": contig}, n]),
            )?;
            let evidence = stable_id("ev-q0-original", &json!([scaffold.record, segment]))?;
            let row = [
                ("q_version", "q0".into()),
                ("chr", scaffold.record.clone()),
                ("segment_id", segment),
                ("segment_kind", "source".into()),
                ("q_start", "1".into()),
                ("q_end", n.to_string()),
                ("dataset_name", dataset.clone()),
                ("contig_name", contig.clone()),
                ("source_start", "1".into()),
                ("source_end", n.to_string()),
                ("orientation", "+".into()),
                (
                    "source_card_key",
                    card_key(dataset, contig, &scaffold.record, assignments),
                ),
                ("evidence_ids_json", canonical(&[evidence])?),
            ]
            .into_iter()
            .map(|(k, v)| (k.to_owned(), v))
            .collect::<TsvRow>();
            expected_rows.push(row);
            occupied
                .entry(scaffold.source.key())
                .or_default()
                .push(Span { start: 0, end: n });
        }
    }
    if expected_rows.iter().collect::<Vec<_>>() != actual_q0 {
        return invalid("q0 rows differ from selected paths");
    }
    for spans in occupied.values_mut() {
        unique_spans(spans)?;
    }
    let mut declared = HashMap::new();
    if fenced {
        let rows = selection
            .construction
            .occupied_intervals
            .as_deref()
            .ok_or_else(|| grt_anyhow("INVALID_Q0_SELECTION", "absent source occupancy"))?;
        for row in rows {
            let mut intervals = row.intervals.clone();
            unique_spans(&mut intervals)?;
            if intervals.is_empty()
                || declared
                    .insert(row.source.key(), merge(intervals))
                    .is_some()
            {
                return invalid("duplicate or empty source occupancy");
            }
        }
    }
    let mut frozen_sources = HashMap::new();
    for frozen in &freeze.sources {
        let key = frozen.source.key();
        let sequence = sources
            .get(&key)
            .ok_or_else(|| grt_anyhow("INVALID_Q0_SELECTION", "unknown frozen source"))?;
        if frozen_sources.insert(key.clone(), frozen).is_some() {
            return invalid("duplicate frozen source");
        }
        let domain = informative(sequence);
        let atomic = occupied.remove(&key).unwrap_or_default();
        let edges = cuts.get(&key).map(Vec::as_slice).unwrap_or(&[]);
        if frozen.forbidden_edges.as_deref() != fenced.then_some(edges)
            || edges.windows(2).any(|x| x[0][1] >= x[1][0])
            || edges.iter().any(|&[a, b]| {
                a == 0
                    || b >= sequence.len()
                    || a > b
                    || atomic.iter().any(|s| s.start < b && a < s.end)
            })
        {
            return invalid("invalid frozen forbidden junction");
        }
        let used = merge(atomic);
        if fenced && declared.remove(&key).unwrap_or_default() != used {
            return invalid("selection occupancy differs from selected slices");
        }

        let mut available = subtract(&domain, &used);
        if let Some(exclusions) = &frozen.donor_exclusions {
            if !supports_trims || exclusions.windows(2).any(|w| w[0].end > w[1].start) {
                return invalid("unsupported, unsorted or overlapping donor exclusions");
            }
            for span in exclusions {
                span.check(sequence.len())?;
            }
            available = subtract(&available, exclusions);
        }
        for &[a, b] in edges {
            available = available
                .into_iter()
                .flat_map(|s| {
                    if s.start >= b || s.end <= a {
                        return vec![s];
                    }
                    [
                        Span {
                            start: s.start,
                            end: a,
                        },
                        Span {
                            start: b,
                            end: s.end,
                        },
                    ]
                    .into_iter()
                    .filter(|v| v.start < v.end)
                    .collect()
                })
                .collect();
        }
        if frozen.length != sequence.len()
            || frozen.informative_intervals != domain
            || frozen.occupied != used
            || frozen.available != available
        {
            return invalid(
                "frozen source identity/availability disagrees with original sequence and q0",
            );
        }
    }
    let initial_sources = sources
        .keys()
        .filter(|(dataset, _)| initial_datasets.contains(dataset))
        .collect::<HashSet<_>>();
    if frozen_sources.keys().collect::<HashSet<_>>() != initial_sources
        || !occupied.is_empty()
        || !declared.is_empty()
    {
        return invalid("q0 freeze does not cover original sources");
    }
    let members = &table(tables, "metadata/grt_donor_members.tsv")?.rows;
    let member_index = members
        .iter()
        .map(|row| Ok(((field(row, "donor_set_id")?, field(row, "member_id")?), row)))
        .collect::<Result<HashMap<_, _>>>()?;
    let mut seen_members = HashSet::new();
    for member in &freeze.members {
        let key = (member.donor_set_id.as_str(), member.member_id.as_str());
        let row = member_index
            .get(&key)
            .ok_or_else(|| grt_anyhow("INVALID_Q0_SELECTION", "unknown frozen donor member"))?;
        let source = frozen_sources
            .get(&member.source.key())
            .ok_or_else(|| grt_anyhow("INVALID_Q0_SELECTION", "unknown member source"))?;
        if !seen_members.insert(key)
            || field(row, "dataset_name")? != member.source.dataset
            || field(row, "contig_name")? != member.source.contig
            || field(row, "source_start")? != "1"
            || field(row, "source_end")? != source.length.to_string()
            || field(row, "orientation")? != "+"
            || member.available_member_intervals != source.available
        {
            return invalid("donor context/authorization differs from complete original source");
        }
    }
    if seen_members.len() != members.len() {
        return invalid("incomplete frozen donor member inventory");
    }
    let evidence = &table(tables, "metadata/grt_evidence_registry.tsv")?.rows;
    let evidence_index = evidence
        .iter()
        .map(|row| (row["evidence_id"].as_str(), row))
        .collect::<HashMap<_, _>>();
    let mut proof = Q0Proof::default();
    for row in &actual_q0 {
        if field(row, "segment_kind")? == "gap" {
            continue;
        }
        let ids = json_string_list(field(row, "evidence_ids_json")?, "q0 source evidence")?;
        for id in &ids {
            let ev = evidence_index
                .get(id.as_str())
                .ok_or_else(|| grt_anyhow("INVALID_Q0_SELECTION", "unknown q0 source evidence"))?;
            let (kind, projection, target) = if fallback.is_some() {
                if field(ev, "preset")? != "unlocalized_primary_scaffold" {
                    return invalid("invalid original scaffold evidence preset");
                }
                ("primary_source_sequence", "native", "")
            } else {
                ("q0_path_selection", "projected", field(row, "chr")?)
            };
            if field(ev, "stage")? != "q0_construction"
                || field(ev, "evidence_type")? != kind
                || field(ev, "status")? != "accepted"
                || field(ev, "coordinate_system")? != "source_0_based_half_open"
                || field(ev, "projection_status")? != projection
                || field(ev, "q_version")? != "q0"
                || field(ev, "query_artifact_relpath")?
                    != freeze.source_fastas[&row["dataset_name"]]
                || field(ev, "raw_artifact_relpath")? != SELECTION
                || field(ev, "source_dataset")? != field(row, "dataset_name")?
                || field(ev, "source_contig")? != field(row, "contig_name")?
                || field(ev, "target_chr")? != target
                || field(ev, "orientation")? != field(row, "orientation")?
                || field(ev, "source_start")? != field(row, "source_start")?
                || field(ev, "source_end")? != field(row, "source_end")?
            {
                return invalid("q0 source evidence does not prove its selected interval");
            }
        }
        let key = (
            row["chr"].clone(),
            row["dataset_name"].clone(),
            row["contig_name"].clone(),
            row["orientation"].clone(),
        );
        proof
            .roots
            .entry(key)
            .or_default()
            .push((source_span(row)?, ids.into_iter().collect()));
    }
    for roots in proof.roots.values_mut() {
        roots.sort_by_key(|row| row.0);
    }
    let expected_chrs = actual_q0
        .iter()
        .map(|row| row["chr"].clone())
        .collect::<HashSet<_>>();
    for &version in q_versions {
        let mut by_source: HashMap<(String, String), Vec<Span>> = HashMap::new();
        let mut placed = BTreeMap::<String, Vec<(i64, i64, (String, String), Span)>>::new();
        let mut chrs = HashSet::new();
        for row in q_rows.iter().filter(|row| row["q_version"] == version) {
            chrs.insert(row["chr"].clone());
            if row["segment_kind"] == "gap" {
                continue;
            }
            if row["source_card_key"]
                != card_key(
                    &row["dataset_name"],
                    &row["contig_name"],
                    &row["chr"],
                    assignments,
                )
            {
                return invalid("non-canonical q source card key");
            }
            let src = (row["dataset_name"].clone(), row["contig_name"].clone());
            let span = source_span(row)?;
            if cuts
                .get(&src)
                .is_some_and(|edges| edges.iter().any(|&[a, b]| span.start < b && a < span.end))
            {
                return invalid("q path crosses forbidden junction");
            }
            let (start, end) = interval(row, "q_start", "q_end", "q segment")?;
            if cuts.contains_key(&src) {
                placed
                    .entry(row["chr"].clone())
                    .or_default()
                    .push((start, end, src.clone(), span));
            }
            by_source.entry(src).or_default().push(span);
        }
        for entries in placed.values_mut() {
            entries.sort();
            for pair in entries.windows(2) {
                let (_, end, key, l) = &pair[0];
                let (start, _, other, r) = &pair[1];
                if end.checked_add(1) == Some(*start)
                    && key == other
                    && cuts[key]
                        .iter()
                        .any(|&[a, b]| (l.end <= a && r.start >= b) || (r.end <= a && l.start >= b))
                {
                    return invalid("q path rejoins forbidden junction");
                }
            }
        }
        if chrs != expected_chrs {
            return invalid("q stage chromosome set differs from selected q0");
        }
        for spans in by_source.values_mut() {
            unique_spans(spans)?;
        }
    }
    Ok(proof)
}

impl Q0Proof {
    pub(super) fn final_roots(
        &self,
        tables: &HashMap<&'static str, TsvTable>,
        final_path: &Value,
        assignments: &HashMap<(String, String), HashSet<String>>,
    ) -> Result<HashMap<String, HashSet<String>>> {
        let mut output: HashMap<String, HashSet<String>> = HashMap::new();
        let chromosomes = final_path["chromosomes"]
            .as_array()
            .ok_or_else(|| grt_anyhow("INVALID_JSON", "Final Path chromosomes"))?;
        let rows = &table(tables, "metadata/grt_q_segments.tsv")?.rows;
        for chromosome in chromosomes {
            let chr = chromosome["chr"]
                .as_str()
                .ok_or_else(|| grt_anyhow("INVALID_JSON", "Final Path chr"))?;
            let segments = chromosome["segments"]
                .as_array()
                .ok_or_else(|| grt_anyhow("INVALID_JSON", "Final Path segments"))?;
            let final_version = final_q_version(field(
                one_row(tables, "metadata/package.tsv")?,
                "schema_version",
            )?);
            let mut q4 = rows
                .iter()
                .filter(|row| row["q_version"] == final_version && row["chr"] == chr)
                .collect::<Vec<_>>();
            q4.sort_by_key(|row| row["q_start"].parse::<i64>().unwrap_or(0));
            if segments.len() != q4.len() {
                return invalid("Final Path differs from q4 source mapping");
            }
            for (segment, row) in segments.iter().zip(q4) {
                let gap = row["segment_kind"] == "gap";
                let ids = json_string_list(&row["evidence_ids_json"], "q4 evidence")?;
                let source = if gap {
                    Value::Null
                } else {
                    json!({"dataset": row["dataset_name"], "contig": row["contig_name"],
                    "start": parse_positive_i64(&row["source_start"], "q4 source start")?,
                    "end": parse_positive_i64(&row["source_end"], "q4 source end")?, "orientation": row["orientation"]})
                };
                let length = parse_positive_i64(&row["q_end"], "q4 end")?
                    - parse_positive_i64(&row["q_start"], "q4 start")?
                    + 1;
                if segment["source"] != source
                    || (segment["kind"] == "gap") != gap
                    || segment["length"].as_i64() != Some(length)
                    || segment["evidence_ids"] != json!(ids)
                {
                    return invalid("Final Path differs from q4 source mapping");
                }
                if gap
                    || segment["event_id"]
                        .as_str()
                        .is_some_and(|id| !id.is_empty())
                {
                    continue;
                }
                let key = (
                    chr.to_string(),
                    row["dataset_name"].clone(),
                    row["contig_name"].clone(),
                    row["orientation"].clone(),
                );
                let span = source_span(row)?;
                let mut cursor = span.start;
                if let Some(roots) = self.roots.get(&key) {
                    for (root, links) in roots {
                        if links.is_empty()
                            || !links.iter().all(|id| ids.contains(id))
                            || root.end <= cursor
                        {
                            continue;
                        }
                        if root.start > cursor {
                            break;
                        }
                        cursor = cursor.max(root.end);
                        if cursor >= span.end {
                            break;
                        }
                    }
                }
                if cursor < span.end {
                    return invalid("Final Path source lacks frozen q0 provenance");
                }
                let card = card_key(&row["dataset_name"], &row["contig_name"], chr, assignments);
                let id = segment["segment_id"]
                    .as_str()
                    .ok_or_else(|| grt_anyhow("INVALID_JSON", "Final Path segment id"))?;
                output.entry(card).or_default().insert(id.to_string());
            }
        }
        Ok(output)
    }
}

/// App projections omit Server proofs, but retain exact original-source bounds.
/// Apply the package-3 no-duplicate rule across every chromosome and strand.
pub(super) fn validate_final_source_uniqueness(final_path: &Value) -> Result<()> {
    let mut spans: HashMap<(String, String), Vec<Span>> = HashMap::new();
    let chromosomes = final_path["chromosomes"]
        .as_array()
        .ok_or_else(|| grt_anyhow("INVALID_JSON", "Final Path chromosomes"))?;
    for chr in chromosomes {
        let segments = chr["segments"]
            .as_array()
            .ok_or_else(|| grt_anyhow("INVALID_JSON", "Final Path segments"))?;
        for segment in segments {
            if segment["kind"] == "gap" {
                continue;
            }
            let source = segment["source"]
                .as_object()
                .ok_or_else(|| grt_anyhow("INVALID_JSON", "Final Path source"))?;
            let key = (
                json_str(source, "dataset", "Final Path source")?.to_string(),
                json_str(source, "contig", "Final Path source")?.to_string(),
            );
            let start = json_positive_i64(source, "start", "Final Path source")? as usize;
            let end = json_positive_i64(source, "end", "Final Path source")? as usize;
            if start > end {
                return grt_err(
                    "INVALID_COORDINATE",
                    "Final Path source interval is reversed",
                );
            }
            spans.entry(key).or_default().push(Span {
                start: start - 1,
                end,
            });
        }
    }
    for intervals in spans.values_mut() {
        unique_spans(intervals).map_err(|error| grt_anyhow("INVALID_SOURCE_PATH", error))?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn unselected_chromosome_requires_explicit_null_not_a_missing_decision() {
        assert!(serde_json::from_str::<Search>(r#"{}"#).is_err());
        assert!(
            serde_json::from_str::<Search>(r#"{"path":null}"#)
                .unwrap()
                .path
                .is_none()
        );
        // Additive hybrid_slots metadata must be accepted cleanly without breaking Search deserialization.
        let with_hybrid: Search = serde_json::from_str(
            r#"{"dataset":"DS1","path":null,"hybrid_slots":[{"slot_kind":"interior","ref_start":18400000,"ref_end":23370000,"donor_dataset":"DS3"}]}"#,
        )
        .unwrap();
        assert!(with_hybrid.path.is_none());
    }

    #[test]
    fn bound_fences_accepts_internal_collapse_deletion_and_mixed_parent_reviews() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        std::fs::create_dir_all(root.join("data/reference")).unwrap();
        std::fs::create_dir_all(root.join("data/datasets")).unwrap();
        std::fs::write(root.join("data/reference/ref.fa"), ">chr1\nACGT\n").unwrap();
        for ds in ["DS1", "DS2", "DS3"] {
            std::fs::write(root.join(format!("data/datasets/{ds}.fa")), ">c\nACGT\n").unwrap();
        }
        let mut tables: HashMap<&'static str, TsvTable> = HashMap::new();
        let mut ref_row = TsvRow::new();
        ref_row.insert("fasta_relpath".into(), "data/reference/ref.fa".into());
        tables.insert(
            "metadata/reference.tsv",
            TsvTable {
                rows: vec![ref_row],
            },
        );
        let mut sources = HashMap::new();
        sources.insert(("DS1".into(), "ptg12".into()), "A".repeat(100_000));
        sources.insert(("DS2".into(), "vk_t2t".into()), "C".repeat(100_000));
        sources.insert(("DS3".into(), "fl_l".into()), "G".repeat(10_000));
        sources.insert(("DS3".into(), "fl_r".into()), "T".repeat(10_000));

        let collapse_j = json!({
            "dataset": "DS1",
            "contig": "ptg12",
            "source_fasta_sha256": "1".repeat(64),
            "kind": "internal_collapse_deletion",
            "left": {"target": "chr1", "strand": "+", "edge": 20_000},
            "right": {"target": "chr1", "strand": "+", "edge": 45_000},
            "shared_junction": false,
            "opposing_assemblies": [
                {
                    "dataset": "DS2",
                    "method": "verkko",
                    "fasta_sha256": "2".repeat(64),
                    "left_contig": "vk_t2t",
                    "right_contig": "vk_t2t",
                    "collinear_separation_bp": 4_970_000
                },
                {
                    "dataset": "DS3",
                    "method": "flye",
                    "fasta_sha256": "3".repeat(64),
                    "left_contig": "fl_l",
                    "right_contig": "fl_r"
                }
            ],
            "assay": {
                "libraries": ["a".repeat(64)],
                "powered": true,
                "credible_spans": 0,
                "left_controls": 8,
                "right_controls": 8,
                "left_alternative": 5,
                "right_alternative": 5
            }
        });
        let protected_sv_j = json!({
            "dataset": "DS1",
            "contig": "ptg12",
            "source_fasta_sha256": "1".repeat(64),
            "kind": "internal_collapse_deletion",
            "left": {"target": "chr1", "strand": "+", "edge": 70_000},
            "right": {"target": "chr1", "strand": "+", "edge": 72_000},
            "shared_junction": false,
            "opposing_assemblies": [
                {
                    "dataset": "DS2",
                    "method": "verkko",
                    "fasta_sha256": "2".repeat(64),
                    "left_contig": "vk_t2t",
                    "right_contig": "vk_t2t",
                    "collinear_separation_bp": 1_500_000
                },
                {
                    "dataset": "DS3",
                    "method": "flye",
                    "fasta_sha256": "3".repeat(64),
                    "left_contig": "fl_l",
                    "right_contig": "fl_r"
                }
            ],
            "assay": {
                "libraries": ["a".repeat(64)],
                "powered": true,
                "credible_spans": 4,
                "left_controls": 8,
                "right_controls": 8,
                "left_alternative": 0,
                "right_alternative": 0
            }
        });
        let freeze: Freeze = serde_json::from_value(json!({
            "schema": "lgz_q0_donor_freeze_v3",
            "package_schema_version": "4",
            "selection": SELECTION,
            "artifacts": {},
            "primary_fallback_dataset": null,
            "source_fastas": {
                "DS1": "data/datasets/DS1.fa",
                "DS2": "data/datasets/DS2.fa",
                "DS3": "data/datasets/DS3.fa"
            },
            "sources": [],
            "members": []
        }))
        .unwrap();
        let selection: Selection = serde_json::from_value(json!({
            "schema": "lgz_q0_selection_artifact_v1",
            "artifact_hashes": {},
            "construction": {
                "schema": "lgz_q0_dataset_backbone_v2",
                "selector_identity": "cgat-coverage-backbone-v3",
                "certificate": {
                    "schema": "lgz_q0_reviewed_breakpoints_v1",
                    "junctions": [collapse_j, protected_sv_j]
                },
                "breakpoint_reviews": [
                    {
                        "dataset": "DS1",
                        "contig": "ptg12",
                        "status": "certified_misjoin",
                        "junctions": [collapse_j]
                    },
                    {
                        "dataset": "DS1",
                        "contig": "ptg12",
                        "status": "protected",
                        "junctions": [protected_sv_j]
                    }
                ],
                "searches": {"chr1": {"path": null}},
                "evidence": {}
            }
        }))
        .unwrap();

        let cuts =
            breakpoints::bound_fences(true, root, &tables, &sources, &freeze, &selection).unwrap();
        assert_eq!(
            cuts.get(&("DS1".into(), "ptg12".into())),
            Some(&vec![[20_000, 45_000]])
        );
    }
    #[test]
    fn canonical_hashes_escape_unicode_like_python() {
        assert_eq!(
            canonical(&vec!["chr一🧬\u{7f}"]).unwrap(),
            r#"["chr\u4e00\ud83e\uddec\u007f"]"#
        );
    }
    #[test]
    fn informative_intervals_keep_short_ns_but_exclude_long_n_runs() {
        let sequence = format!("ACNNGT{}TGC", "N".repeat(100));
        assert_eq!(
            informative(&sequence),
            vec![
                Span { start: 0, end: 6 },
                Span {
                    start: 106,
                    end: 109
                }
            ]
        );
        assert_eq!(
            subtract(&informative(&sequence), &[Span { start: 2, end: 108 }]),
            vec![
                Span { start: 0, end: 2 },
                Span {
                    start: 108,
                    end: 109
                }
            ]
        );
        assert!(unique_spans(&mut [Span { start: 0, end: 5 }, Span { start: 4, end: 8 }]).is_err());
        assert!(unique_spans(&mut [Span { start: 0, end: 5 }, Span { start: 5, end: 8 }]).is_ok());
    }

    struct V4Fixture {
        dir: tempfile::TempDir,
        tables: HashMap<&'static str, TsvTable>,
        sources: HashMap<(String, String), String>,
        assignments: HashMap<(String, String), HashSet<String>>,
    }

    fn tsv_row(pairs: &[(&str, &str)]) -> TsvRow {
        pairs
            .iter()
            .map(|(k, v)| ((*k).to_string(), (*v).to_string()))
            .collect()
    }

    fn build_v4_fixture(
        freeze_schema: &str,
        construction_schema: &str,
        selector_identity: &str,
        placement_id: Value,
        slice_span: Span,
        placement_trims: Value,
        donor_exclusions: Option<Value>,
        available: Value,
        certificate: Value,
        breakpoint_reviews: Value,
        forbidden_edges: Value,
    ) -> V4Fixture {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        let ref_fa = ">chr1\nACGT\n>chr2\nACGT\n";
        let ds1_seq = "A".repeat(100_000);
        let ds2_seq = "C".repeat(10_000);
        let ds3_seq = "G".repeat(10_000);
        let ds1_fa = format!(">ptg12\n{ds1_seq}\n");
        let ds2_fa = format!(">vk_l\n{ds2_seq}\n>vk_r\n{ds2_seq}\n");
        let ds3_fa = format!(">fl_l\n{ds3_seq}\n>fl_r\n{ds3_seq}\n");
        let paf_bytes = b"ptg12\t100000\t0\t100000\t+\tchr1\t100000\t0\t100000\t100000\t100000\t60\n";
        let paf_sha = sha256_bytes(paf_bytes);

        let files: Vec<(&str, Vec<u8>)> = vec![
            ("data/reference/ref.fa", ref_fa.as_bytes().to_vec()),
            ("data/datasets/DS1.fa", ds1_fa.into_bytes()),
            ("data/datasets/DS2.fa", ds2_fa.into_bytes()),
            ("data/datasets/DS3.fa", ds3_fa.into_bytes()),
            ("runs/ds1.paf", paf_bytes.to_vec()),
            ("grt/q/q0.fa", b">chr1\nACGT\n".to_vec()),
            ("grt/donors/d0.fa", b">m1\nACGT\n".to_vec()),
            ("grt/donors/d0.manifest.tsv", b"hdr\n".to_vec()),
            ("metadata/grt_recipe.tsv", b"hdr\n".to_vec()),
            ("metadata/grt_contig_roles.tsv", b"hdr\n".to_vec()),
            ("metadata/grt_donor_sets.tsv", b"hdr\n".to_vec()),
            ("metadata/grt_donor_members.tsv", b"hdr\n".to_vec()),
            ("metadata/grt_donor_fragments.tsv", b"hdr\n".to_vec()),
            ("metadata/grt_contig_quality.tsv", b"hdr\n".to_vec()),
            ("metadata/grt_telomere_rules.tsv", b"hdr\n".to_vec()),
        ];
        for (rel, bytes) in files {
            let path = root.join(rel);
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(path, bytes).unwrap();
        }

        let seg_id = stable_id(
            "q0-source",
            &json!(["chr1", 0, placement_id, slice_span.start, slice_span.end, "+"]),
        )
        .unwrap();
        let ev_id = stable_id("ev-q0-selection", &json!([seg_id, selector_identity])).unwrap();
        let ev_json = canonical(&vec![ev_id.clone()]).unwrap();

        let selection = json!({
            "schema": "lgz_q0_selection_artifact_v1",
            "artifact_hashes": { "runs/ds1.paf": paf_sha },
            "construction": {
                "schema": construction_schema,
                "selector_identity": selector_identity,
                "certificate": certificate,
                "breakpoint_reviews": breakpoint_reviews,
                "placement_trims": placement_trims,
                "occupied_intervals": [
                    {
                        "source": {"dataset": "DS1", "contig": "ptg12"},
                        "intervals": [{"start": slice_span.start, "end": slice_span.end}]
                    }
                ],
                "searches": {
                    "chr1": {
                        "path": {
                            "slices": [
                                {
                                    "source": {"dataset": "DS1", "contig": "ptg12"},
                                    "interval": {"start": slice_span.start, "end": slice_span.end},
                                    "orientation": "+",
                                    "placement_id": placement_id
                                }
                            ],
                            "joins": []
                        }
                    },
                    "chr2": {"path": null}
                },
                "evidence": {
                    "DS1": {"artifact": "runs/ds1.paf"}
                }
            }
        });
        std::fs::write(
            root.join(SELECTION),
            serde_json::to_vec_pretty(&selection).unwrap(),
        )
        .unwrap();

        let mut ds1_frozen = json!({
            "source": {"dataset": "DS1", "contig": "ptg12"},
            "length": 100_000,
            "occupied": [{"start": slice_span.start, "end": slice_span.end}],
            "available": available,
            "informative_intervals": [{"start": 0, "end": 100_000}],
            "forbidden_edges": forbidden_edges
        });
        if let Some(exclusions) = donor_exclusions {
            ds1_frozen["donor_exclusions"] = exclusions;
        }
        let empty_avail = json!([{"start": 0, "end": 10_000}]);
        let freeze = json!({
            "schema": freeze_schema,
            "package_schema_version": "4",
            "selection": SELECTION,
            "artifacts": {
                SELECTION: "0".repeat(64),
                "grt/q/q0.fa": "0".repeat(64),
                "metadata/grt_recipe.tsv": "0".repeat(64),
                "metadata/grt_contig_roles.tsv": "0".repeat(64),
                "metadata/grt_donor_sets.tsv": "0".repeat(64),
                "metadata/grt_donor_members.tsv": "0".repeat(64),
                "metadata/grt_donor_fragments.tsv": "0".repeat(64),
                "metadata/grt_contig_quality.tsv": "0".repeat(64),
                "metadata/grt_telomere_rules.tsv": "0".repeat(64),
                "grt/donors/d0.fa": "0".repeat(64),
                "grt/donors/d0.manifest.tsv": "0".repeat(64)
            },
            "primary_fallback_dataset": null,
            "source_fastas": {
                "DS1": "data/datasets/DS1.fa",
                "DS2": "data/datasets/DS2.fa",
                "DS3": "data/datasets/DS3.fa"
            },
            "sources": [
                ds1_frozen,
                {
                    "source": {"dataset": "DS2", "contig": "vk_l"},
                    "length": 10_000,
                    "occupied": [],
                    "available": empty_avail,
                    "informative_intervals": [{"start": 0, "end": 10_000}],
                    "forbidden_edges": []
                },
                {
                    "source": {"dataset": "DS2", "contig": "vk_r"},
                    "length": 10_000,
                    "occupied": [],
                    "available": empty_avail,
                    "informative_intervals": [{"start": 0, "end": 10_000}],
                    "forbidden_edges": []
                },
                {
                    "source": {"dataset": "DS3", "contig": "fl_l"},
                    "length": 10_000,
                    "occupied": [],
                    "available": empty_avail,
                    "informative_intervals": [{"start": 0, "end": 10_000}],
                    "forbidden_edges": []
                },
                {
                    "source": {"dataset": "DS3", "contig": "fl_r"},
                    "length": 10_000,
                    "occupied": [],
                    "available": empty_avail,
                    "informative_intervals": [{"start": 0, "end": 10_000}],
                    "forbidden_edges": []
                }
            ],
            "members": [
                {
                    "donor_set_id": "d0",
                    "member_id": "m1",
                    "source": {"dataset": "DS1", "contig": "ptg12"},
                    "available_member_intervals": available
                }
            ]
        });
        std::fs::write(
            root.join(FREEZE),
            serde_json::to_vec_pretty(&freeze).unwrap(),
        )
        .unwrap();

        let mut tables: HashMap<&'static str, TsvTable> = HashMap::new();
        tables.insert(
            "metadata/package.tsv",
            TsvTable {
                rows: vec![tsv_row(&[("schema_version", "4")])],
            },
        );
        tables.insert(
            "metadata/reference.tsv",
            TsvTable {
                rows: vec![tsv_row(&[("fasta_relpath", "data/reference/ref.fa")])],
            },
        );
        tables.insert(
            "metadata/grt_recipe.tsv",
            TsvTable {
                rows: vec![tsv_row(&[
                    ("primary_dataset", "DS1"),
                    ("support_datasets_json", r#"["DS2","DS3"]"#),
                ])],
            },
        );
        tables.insert(
            "metadata/datasets.tsv",
            TsvTable {
                rows: vec![
                    tsv_row(&[
                        ("dataset_name", "DS1"),
                        ("fasta_relpath", "data/datasets/DS1.fa"),
                    ]),
                    tsv_row(&[
                        ("dataset_name", "DS2"),
                        ("fasta_relpath", "data/datasets/DS2.fa"),
                    ]),
                    tsv_row(&[
                        ("dataset_name", "DS3"),
                        ("fasta_relpath", "data/datasets/DS3.fa"),
                    ]),
                ],
            },
        );
        tables.insert(
            "metadata/grt_donor_sets.tsv",
            TsvTable {
                rows: vec![tsv_row(&[
                    ("fasta_relpath", "grt/donors/d0.fa"),
                    ("manifest_relpath", "grt/donors/d0.manifest.tsv"),
                ])],
            },
        );
        tables.insert(
            "metadata/grt_donor_members.tsv",
            TsvTable {
                rows: vec![tsv_row(&[
                    ("donor_set_id", "d0"),
                    ("member_id", "m1"),
                    ("dataset_name", "DS1"),
                    ("contig_name", "ptg12"),
                    ("source_start", "1"),
                    ("source_end", "100000"),
                    ("orientation", "+"),
                ])],
            },
        );
        let q_len = (slice_span.end - slice_span.start).to_string();
        let src_start = (slice_span.start + 1).to_string();
        let src_end = slice_span.end.to_string();
        tables.insert(
            "metadata/grt_q_segments.tsv",
            TsvTable {
                rows: vec![tsv_row(&[
                    ("q_version", "q0"),
                    ("chr", "chr1"),
                    ("segment_id", &seg_id),
                    ("segment_kind", "source"),
                    ("q_start", "1"),
                    ("q_end", &q_len),
                    ("dataset_name", "DS1"),
                    ("contig_name", "ptg12"),
                    ("source_start", &src_start),
                    ("source_end", &src_end),
                    ("orientation", "+"),
                    ("source_card_key", "DS1:ptg12:chr1:normal"),
                    ("evidence_ids_json", &ev_json),
                ])],
            },
        );
        tables.insert(
            "metadata/grt_evidence_registry.tsv",
            TsvTable {
                rows: vec![tsv_row(&[
                    ("evidence_id", &ev_id),
                    ("stage", "q0_construction"),
                    ("evidence_type", "q0_path_selection"),
                    ("status", "accepted"),
                    ("coordinate_system", "source_0_based_half_open"),
                    ("projection_status", "projected"),
                    ("q_version", "q0"),
                    ("query_artifact_relpath", "data/datasets/DS1.fa"),
                    ("raw_artifact_relpath", SELECTION),
                    ("source_dataset", "DS1"),
                    ("source_contig", "ptg12"),
                    ("target_chr", "chr1"),
                    ("orientation", "+"),
                    ("source_start", &src_start),
                    ("source_end", &src_end),
                ])],
            },
        );

        let mut sources = HashMap::new();
        sources.insert(("DS1".into(), "ptg12".into()), ds1_seq);
        sources.insert(("DS2".into(), "vk_l".into()), ds2_seq.clone());
        sources.insert(("DS2".into(), "vk_r".into()), ds2_seq);
        sources.insert(("DS3".into(), "fl_l".into()), ds3_seq.clone());
        sources.insert(("DS3".into(), "fl_r".into()), ds3_seq);

        let mut assignments = HashMap::new();
        assignments.insert(
            ("DS1".into(), "ptg12".into()),
            HashSet::from(["chr1".to_string()]),
        );

        V4Fixture {
            dir,
            tables,
            sources,
            assignments,
        }
    }

    #[test]
    fn v3_v4_schema_accepts_attested_placement_trims_and_donor_exclusions() {
        // Uncut source 0..100_000 trimmed to 0..40_000 (occupied), plus donor_exclusions [40_000..60_000, 80_000..90_000]
        // leaves available [60_000..80_000, 90_000..100_000].
        let fx = build_v4_fixture(
            "lgz_q0_donor_freeze_v4",
            "lgz_q0_dataset_backbone_v3",
            "cgat-coverage-backbone-v4",
            json!(["chr1", "DS1", "ptg12", 0, 40_000, "+"]),
            Span {
                start: 0,
                end: 40_000,
            },
            json!([
                {
                    "chromosome": "chr1",
                    "dataset": "DS1",
                    "contig": "ptg12",
                    "strand": "+",
                    "parent_domain": {"start": 0, "end": 100_000},
                    "trimmed_domain": {"start": 0, "end": 40_000},
                    "reason": "hybrid_span_replacement_prefix",
                    "seam_proof_sha256": "a".repeat(64)
                }
            ]),
            Some(json!([
                {"start": 40_000, "end": 60_000},
                {"start": 80_000, "end": 90_000}
            ])),
            json!([
                {"start": 60_000, "end": 80_000},
                {"start": 90_000, "end": 100_000}
            ]),
            Value::Null,
            json!([]),
            json!([]),
        );
        validate_q0(
            fx.dir.path(),
            &fx.tables,
            &fx.sources,
            &fx.assignments,
            &["q0"],
        )
        .unwrap();

        // Optional seam_proof_sha256 may also be omitted or explicit null.
        for seam in [None, Some(Value::Null)] {
            let mut trim = json!({
                "chromosome": "chr1",
                "dataset": "DS1",
                "contig": "ptg12",
                "strand": "+",
                "parent_domain": {"start": 0, "end": 100_000},
                "trimmed_domain": {"start": 0, "end": 40_000},
                "reason": "hybrid_span_replacement_prefix"
            });
            if let Some(val) = seam {
                trim["seam_proof_sha256"] = val;
            }
            let fx2 = build_v4_fixture(
                "lgz_q0_donor_freeze_v4",
                "lgz_q0_dataset_backbone_v3",
                "cgat-coverage-backbone-v4",
                json!(["chr1", "DS1", "ptg12", 0, 40_000, "+"]),
                Span {
                    start: 0,
                    end: 40_000,
                },
                json!([trim]),
                Some(json!([{"start": 50_000, "end": 70_000}])),
                json!([
                    {"start": 40_000, "end": 50_000},
                    {"start": 70_000, "end": 100_000}
                ]),
                Value::Null,
                json!([]),
                json!([]),
            );
            validate_q0(
                fx2.dir.path(),
                &fx2.tables,
                &fx2.sources,
                &fx2.assignments,
                &["q0"],
            )
            .unwrap();
        }
    }

    #[test]
    fn v3_v4_schema_rejects_unattested_domains_bad_trims_and_tampered_exclusions() {
        // 1. Unattested partial placement domain (placement_trims empty) -> rejected!
        let unattested = build_v4_fixture(
            "lgz_q0_donor_freeze_v4",
            "lgz_q0_dataset_backbone_v3",
            "cgat-coverage-backbone-v4",
            json!(["chr1", "DS1", "ptg12", 0, 40_000, "+"]),
            Span {
                start: 0,
                end: 40_000,
            },
            json!([]),
            None,
            json!([{"start": 40_000, "end": 100_000}]),
            Value::Null,
            json!([]),
            json!([]),
        );
        let err = validate_q0(
            unattested.dir.path(),
            &unattested.tables,
            &unattested.sources,
            &unattested.assignments,
            &["q0"],
        )
        .err()
        .unwrap()
        .to_string();
        assert!(err.contains("unattested placement domain"), "{err}");

        // 2. Out-of-bounds / non-strict / bad-seam / empty-reason / wrong-parent PlacementTrim -> rejected!
        let bad_trims = [
            // trimmed_domain == parent_domain (not strictly contained)
            json!({
                "chromosome": "chr1", "dataset": "DS1", "contig": "ptg12", "strand": "+",
                "parent_domain": {"start": 0, "end": 100_000},
                "trimmed_domain": {"start": 0, "end": 100_000},
                "reason": "equal"
            }),
            // trimmed_domain exceeds length
            json!({
                "chromosome": "chr1", "dataset": "DS1", "contig": "ptg12", "strand": "+",
                "parent_domain": {"start": 0, "end": 100_000},
                "trimmed_domain": {"start": 0, "end": 120_000},
                "reason": "oob"
            }),
            // parent_domain is not an uncut/certified arm
            json!({
                "chromosome": "chr1", "dataset": "DS1", "contig": "ptg12", "strand": "+",
                "parent_domain": {"start": 0, "end": 80_000},
                "trimmed_domain": {"start": 0, "end": 40_000},
                "reason": "partial_parent"
            }),
            // uppercase hex in seam_proof_sha256
            json!({
                "chromosome": "chr1", "dataset": "DS1", "contig": "ptg12", "strand": "+",
                "parent_domain": {"start": 0, "end": 100_000},
                "trimmed_domain": {"start": 0, "end": 40_000},
                "reason": "bad_hex",
                "seam_proof_sha256": "A".repeat(64)
            }),
            // blank reason
            json!({
                "chromosome": "chr1", "dataset": "DS1", "contig": "ptg12", "strand": "+",
                "parent_domain": {"start": 0, "end": 100_000},
                "trimmed_domain": {"start": 0, "end": 40_000},
                "reason": "   "
            }),
            // invalid strand
            json!({
                "chromosome": "chr1", "dataset": "DS1", "contig": "ptg12", "strand": "?",
                "parent_domain": {"start": 0, "end": 100_000},
                "trimmed_domain": {"start": 0, "end": 40_000},
                "reason": "bad_strand"
            }),
            // trim attested on "-" strand while slice uses "+" strand
            json!({
                "chromosome": "chr1", "dataset": "DS1", "contig": "ptg12", "strand": "-",
                "parent_domain": {"start": 0, "end": 100_000},
                "trimmed_domain": {"start": 0, "end": 40_000},
                "reason": "wrong_strand"
            }),
        ];
        for bad in bad_trims {
            let fx = build_v4_fixture(
                "lgz_q0_donor_freeze_v4",
                "lgz_q0_dataset_backbone_v3",
                "cgat-coverage-backbone-v4",
                json!(["chr1", "DS1", "ptg12", 0, 40_000, "+"]),
                Span {
                    start: 0,
                    end: 40_000,
                },
                json!([bad]),
                None,
                json!([{"start": 40_000, "end": 100_000}]),
                Value::Null,
                json!([]),
                json!([]),
            );
            assert!(
                validate_q0(
                    fx.dir.path(),
                    &fx.tables,
                    &fx.sources,
                    &fx.assignments,
                    &["q0"],
                )
                .is_err()
            );
        }

        // 3. Tampered available intervals ignoring donor_exclusions -> rejected!
        let tampered_avail = build_v4_fixture(
            "lgz_q0_donor_freeze_v4",
            "lgz_q0_dataset_backbone_v3",
            "cgat-coverage-backbone-v4",
            json!(["chr1", "DS1", "ptg12", 0, 40_000, "+"]),
            Span {
                start: 0,
                end: 40_000,
            },
            json!([{
                "chromosome": "chr1", "dataset": "DS1", "contig": "ptg12", "strand": "+",
                "parent_domain": {"start": 0, "end": 100_000},
                "trimmed_domain": {"start": 0, "end": 40_000},
                "reason": "hybrid_span_replacement_prefix"
            }]),
            Some(json!([{"start": 50_000, "end": 70_000}])),
            json!([{"start": 40_000, "end": 100_000}]), // forgot to subtract 50k..70k
            Value::Null,
            json!([]),
            json!([]),
        );
        let err = validate_q0(
            tampered_avail.dir.path(),
            &tampered_avail.tables,
            &tampered_avail.sources,
            &tampered_avail.assignments,
            &["q0"],
        )
        .err()
        .unwrap()
        .to_string();
        assert!(err.contains("availability"), "{err}");

        // 4. Unsorted, overlapping, and out-of-bounds donor_exclusions -> rejected!
        for bad_exclusions in [
            json!([{"start": 60_000, "end": 70_000}, {"start": 40_000, "end": 50_000}]),
            json!([{"start": 45_000, "end": 60_000}, {"start": 55_000, "end": 70_000}]),
            json!([{"start": 90_000, "end": 100_001}]),
            json!([{"start": 50_000, "end": 50_000}]),
        ] {
            let fx = build_v4_fixture(
                "lgz_q0_donor_freeze_v4",
                "lgz_q0_dataset_backbone_v3",
                "cgat-coverage-backbone-v4",
                json!(["chr1", "DS1", "ptg12", 0, 100_000, "+"]),
                Span {
                    start: 0,
                    end: 40_000,
                },
                json!([]),
                Some(bad_exclusions),
                json!([{"start": 40_000, "end": 100_000}]),
                Value::Null,
                json!([]),
                json!([]),
            );
            assert!(
                validate_q0(
                    fx.dir.path(),
                    &fx.tables,
                    &fx.sources,
                    &fx.assignments,
                    &["q0"],
                )
                .is_err()
            );
        }

        // 5. Legacy v3 freeze/v2 backbone rejects placement_trims and donor_exclusions, and rejects mismatched schema pair!
        let legacy_with_trim = build_v4_fixture(
            "lgz_q0_donor_freeze_v3",
            "lgz_q0_dataset_backbone_v2",
            "cgat-coverage-backbone-v3",
            json!(["chr1", "DS1", "ptg12", 0, 40_000, "+"]),
            Span {
                start: 0,
                end: 40_000,
            },
            json!([{
                "chromosome": "chr1", "dataset": "DS1", "contig": "ptg12", "strand": "+",
                "parent_domain": {"start": 0, "end": 100_000},
                "trimmed_domain": {"start": 0, "end": 40_000},
                "reason": "not_allowed_in_v3"
            }]),
            None,
            json!([{"start": 40_000, "end": 100_000}]),
            Value::Null,
            json!([]),
            json!([]),
        );
        assert!(
            validate_q0(
                legacy_with_trim.dir.path(),
                &legacy_with_trim.tables,
                &legacy_with_trim.sources,
                &legacy_with_trim.assignments,
                &["q0"],
            )
            .is_err()
        );

        let legacy_with_excl = build_v4_fixture(
            "lgz_q0_donor_freeze_v3",
            "lgz_q0_dataset_backbone_v2",
            "cgat-coverage-backbone-v3",
            json!(["chr1", "DS1", "ptg12", 0, 100_000, "+"]),
            Span {
                start: 0,
                end: 40_000,
            },
            json!([]),
            Some(json!([{"start": 50_000, "end": 60_000}])),
            json!([
                {"start": 40_000, "end": 50_000},
                {"start": 60_000, "end": 100_000}
            ]),
            Value::Null,
            json!([]),
            json!([]),
        );
        assert!(
            validate_q0(
                legacy_with_excl.dir.path(),
                &legacy_with_excl.tables,
                &legacy_with_excl.sources,
                &legacy_with_excl.assignments,
                &["q0"],
            )
            .is_err()
        );

        let mismatched_schema = build_v4_fixture(
            "lgz_q0_donor_freeze_v4",
            "lgz_q0_dataset_backbone_v2",
            "cgat-coverage-backbone-v3",
            json!(["chr1", "DS1", "ptg12", 0, 100_000, "+"]),
            Span {
                start: 0,
                end: 100_000,
            },
            json!([]),
            None,
            json!([]),
            Value::Null,
            json!([]),
            json!([]),
        );
        assert!(
            validate_q0(
                mismatched_schema.dir.path(),
                &mismatched_schema.tables,
                &mismatched_schema.sources,
                &mismatched_schema.assignments,
                &["q0"],
            )
            .is_err()
        );
    }

    #[test]
    fn v4_combines_certified_fences_arm_trim_and_donor_exclusions() {
        // Certify a raw_read_first_evidence_v1 fence [50_000, 52_000] on ptg12 (len 100_000).
        // Certified arms are [0, 50_000] and [52_000, 100_000].
        // Trim left arm [0, 50_000] -> [0, 30_000] (occupied), exclude [35_000, 45_000] and [70_000, 80_000].
        // Expected available = [30_000..35_000, 45_000..50_000, 52_000..70_000, 80_000..100_000].
        let ref_fa = ">chr1\nACGT\n>chr2\nACGT\n";
        let ds1_fa = format!(">ptg12\n{}\n", "A".repeat(100_000));
        let paf_bytes = b"ptg12\t100000\t0\t100000\t+\tchr1\t100000\t0\t100000\t100000\t100000\t60\n";
        let cut_j = json!({
            "dataset": "DS1",
            "contig": "ptg12",
            "source_fasta_sha256": sha256_bytes(ds1_fa.as_bytes()),
            "paf_sha256": sha256_bytes(paf_bytes),
            "admission": "raw_read_first_evidence_v1",
            "left": {"target": "chr1", "strand": "+", "edge": 50_000},
            "right": {"target": "chr2", "strand": "+", "edge": 52_000},
            "shared_junction": true,
            "opposing_assemblies": [],
            "assay": {
                "libraries": ["a".repeat(64)],
                "evidence_sha256": "c".repeat(64),
                "powered": true,
                "credible_spans": 0,
                "left_controls": 6,
                "right_controls": 7,
                "left_alternative": 4,
                "right_alternative": 3
            }
        });
        let cert = json!({
            "schema": "lgz_q0_reviewed_breakpoints_v1",
            "reference_sha256": sha256_bytes(ref_fa.as_bytes()),
            "junctions": [cut_j]
        });
        let reviews = json!([
            {
                "dataset": "DS1",
                "contig": "ptg12",
                "status": "certified_misjoin",
                "junctions": [cut_j]
            }
        ]);
        let fx = build_v4_fixture(
            "lgz_q0_donor_freeze_v4",
            "lgz_q0_dataset_backbone_v3",
            "cgat-coverage-backbone-v4",
            json!(["chr1", "DS1", "ptg12", 0, 30_000, "+"]),
            Span {
                start: 0,
                end: 30_000,
            },
            json!([
                {
                    "chromosome": "chr1",
                    "dataset": "DS1",
                    "contig": "ptg12",
                    "strand": "+",
                    "parent_domain": {"start": 0, "end": 50_000},
                    "trimmed_domain": {"start": 0, "end": 30_000},
                    "reason": "certified_arm_prefix_trim",
                    "seam_proof_sha256": "b".repeat(64)
                }
            ]),
            Some(json!([
                {"start": 35_000, "end": 45_000},
                {"start": 70_000, "end": 80_000}
            ])),
            json!([
                {"start": 30_000, "end": 35_000},
                {"start": 45_000, "end": 50_000},
                {"start": 52_000, "end": 70_000},
                {"start": 80_000, "end": 100_000}
            ]),
            cert.clone(),
            reviews.clone(),
            json!([[50_000, 52_000]]),
        );
        validate_q0(
            fx.dir.path(),
            &fx.tables,
            &fx.sources,
            &fx.assignments,
            &["q0"],
        )
        .unwrap();

        // Using the uncut [0, 100_000] as parent_domain on a fenced contig must be rejected!
        let bad_parent = build_v4_fixture(
            "lgz_q0_donor_freeze_v4",
            "lgz_q0_dataset_backbone_v3",
            "cgat-coverage-backbone-v4",
            json!(["chr1", "DS1", "ptg12", 0, 30_000, "+"]),
            Span {
                start: 0,
                end: 30_000,
            },
            json!([
                {
                    "chromosome": "chr1",
                    "dataset": "DS1",
                    "contig": "ptg12",
                    "strand": "+",
                    "parent_domain": {"start": 0, "end": 100_000},
                    "trimmed_domain": {"start": 0, "end": 30_000},
                    "reason": "fenced_contig_cannot_claim_uncut_parent"
                }
            ]),
            None,
            json!([
                {"start": 30_000, "end": 50_000},
                {"start": 52_000, "end": 100_000}
            ]),
            cert,
            reviews,
            json!([[50_000, 52_000]]),
        );
        assert!(
            validate_q0(
                bad_parent.dir.path(),
                &bad_parent.tables,
                &bad_parent.sources,
                &bad_parent.assignments,
                &["q0"],
            )
            .is_err()
        );
    }
}
