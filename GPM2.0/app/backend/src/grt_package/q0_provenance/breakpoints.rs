//! Verify a frozen review; absence of a certificate is never evidence of a misjoin.
use super::*;
#[derive(Deserialize)]
pub(super) struct Review {
    dataset: String,
    contig: String,
    status: String,
    junctions: Vec<Value>,
}
#[derive(Deserialize)]
pub(super) struct Certificate {
    schema: String,
    junctions: Vec<Value>,
}
#[derive(Deserialize)]
struct Assay {
    libraries: Vec<String>,
    powered: bool,
    credible_spans: usize,
    left_controls: usize,
    right_controls: usize,
    left_alternative: usize,
    right_alternative: usize,
}
const MIN_INTRA_WITNESS_SEPARATION_BP: usize = 500_000;
const MAX_BRACKET_BP: usize = 10_000;
const MAX_INTERNAL_COLLAPSE_BRACKET_BP: usize = 50_000;
const INTERNAL_COLLAPSE_KIND: &str = "internal_collapse_deletion";

#[derive(Deserialize)]
struct Witness {
    dataset: String,
    method: String,
    #[serde(default)]
    fasta_sha256: String,
    left_contig: String,
    right_contig: String,
    collinear_separation_bp: Option<usize>,
}
#[derive(Deserialize)]
struct Junction {
    dataset: String,
    contig: String,
    #[serde(default)]
    source_fasta_sha256: String,
    kind: Option<String>,
    shared_junction: bool,
    assay: Assay,
    opposing_assemblies: Vec<Witness>,
    left: Edge,
    right: Edge,
}
#[derive(Deserialize)]
struct Edge {
    target: String,
    strand: String,
    edge: usize,
}

type Fences = HashMap<(String, String), Vec<[usize; 2]>>;
pub(super) fn bound_fences(
    new: bool,
    root: &Path,
    tables: &HashMap<&'static str, TsvTable>,
    sources: &HashMap<(String, String), String>,
    freeze: &Freeze,
    selection: &Selection,
) -> Result<Fences> {
    // Do not re-run biological discovery. Verify the reviewed evidence, bound input
    // bytes and the status of the entire parent before using its donor fences.
    let mut remaining = HashSet::new();
    if let Some(cert) = &selection.construction.certificate {
        if !new || cert.schema != "lgz_q0_reviewed_breakpoints_v1" {
            return invalid("unknown breakpoint certificate");
        }
        required_bundle_file(
            root,
            field(one_row(tables, "metadata/reference.tsv")?, "fasta_relpath")?,
            "certificate reference",
        )?;
        for j in &cert.junctions {
            if !remaining.insert(canonical(j)?) {
                return invalid("duplicate certified junction");
            }
        }
    }
    let mut checked = HashSet::new();
    let mut check_fasta = |ds: &str| -> Result<()> {
        let Some(path) = freeze.source_fastas.get(ds) else {
            return invalid("unknown witness dataset");
        };
        if checked.insert(ds.to_owned()) {
            required_bundle_file(root, path, "certificate source")?;
        }
        Ok(())
    };
    let mut seen_review_status: HashSet<((String, String), String)> = HashSet::new();
    type ReviewedRow = ([usize; 2], bool, bool, bool);
    let mut parent_rows: HashMap<(String, String), Vec<ReviewedRow>> = HashMap::new();
    for review in &selection.construction.breakpoint_reviews {
        if !new {
            return invalid("legacy selection cannot declare forbidden junctions");
        }
        if !matches!(review.status.as_str(), "certified_misjoin" | "protected") {
            return invalid("invalid reviewed misjoin decision");
        }
        let key = (review.dataset.clone(), review.contig.clone());
        if !sources.contains_key(&key)
            || !seen_review_status.insert((key.clone(), review.status.clone()))
        {
            return invalid("unknown or duplicate breakpoint source");
        }
        let claimed_admitted = review.status == "certified_misjoin";
        let mut review_edges = Vec::new();
        for value in &review.junctions {
            if !remaining.remove(&canonical(value)?) {
                return invalid("review not bound to certificate");
            }
            let j: Junction = serde_json::from_value(value.clone())?;
            let (a, b) = (j.left.edge.min(j.right.edge), j.left.edge.max(j.right.edge));
            let same_target = j.left.target == j.right.target;
            let is_internal_collapse = j.kind.as_deref() == Some(INTERNAL_COLLAPSE_KIND);
            if (&j.dataset, &j.contig) != (&review.dataset, &review.contig)
                || a == 0
                || sources.get(&key).is_none_or(|s| b >= s.len())
                || (is_internal_collapse && (!same_target || j.left.strand != j.right.strand))
                || [&j.left, &j.right].iter().any(|arm| {
                    !matches!(arm.strand.as_str(), "+" | "-")
                        || !selection.construction.searches.contains_key(&arm.target)
                })
            {
                return invalid("invalid certificate source or axes");
            }
            check_fasta(&j.dataset)?;
            let mut methods = HashSet::new();
            let mut witness_keys = HashSet::new();
            for w in &j.opposing_assemblies {
                check_fasta(&w.dataset)?;
                if [&w.left_contig, &w.right_contig]
                    .iter()
                    .any(|q| !sources.contains_key(&(w.dataset.clone(), (*q).clone())))
                {
                    return invalid("unknown witness contig");
                }
                let distinct_source =
                    if !w.fasta_sha256.is_empty() && !j.source_fasta_sha256.is_empty() {
                        w.fasta_sha256 != j.source_fasta_sha256
                    } else {
                        w.dataset != j.dataset
                    };
                let witness_id = if !w.fasta_sha256.is_empty() {
                    w.fasta_sha256.as_str()
                } else {
                    w.dataset.as_str()
                };
                let distinct_or_separated = w.left_contig != w.right_contig
                    || (same_target
                        && w.collinear_separation_bp
                            .is_some_and(|sep| sep >= MIN_INTRA_WITNESS_SEPARATION_BP));
                if !w.method.is_empty()
                    && distinct_or_separated
                    && distinct_source
                    && !methods.contains(&w.method)
                    && !witness_keys.contains(witness_id)
                {
                    methods.insert(&w.method);
                    witness_keys.insert(witness_id);
                }
            }
            let z = &j.assay;
            if z.libraries.is_empty() {
                return invalid("missing assay libraries");
            }
            let max_bracket = if is_internal_collapse {
                MAX_INTERNAL_COLLAPSE_BRACKET_BP
            } else {
                MAX_BRACKET_BP
            };
            let spans_ok = z.credible_spans == 0
                || (is_internal_collapse
                    && z.credible_spans <= 1
                    && z.left_controls.min(z.right_controls) >= 10);
            let alt_ok = z.left_alternative.min(z.right_alternative) >= 3
                || (is_internal_collapse && z.left_alternative.max(z.right_alternative) >= 6);
            let j_admissible = !j.shared_junction
                && z.powered
                && spans_ok
                && z.left_controls.min(z.right_controls) >= 5
                && alt_ok
                && methods.len() >= 2
                && b - a <= max_bracket;
            review_edges.push([a, b]);
            parent_rows.entry(key.clone()).or_default().push((
                [a, b],
                same_target,
                j_admissible,
                claimed_admitted,
            ));
        }
        if review_edges.is_empty() || review_edges.windows(2).any(|p| p[0][1] >= p[1][0]) {
            return invalid("invalid reviewed misjoin decision");
        }
    }
    if !remaining.is_empty() {
        return invalid("incomplete breakpoint review");
    }
    let mut cuts = HashMap::new();
    for (key, mut rows) in parent_rows {
        rows.sort_by_key(|row| row.0);
        if rows.windows(2).any(|p| p[0].0[1] >= p[1].0[0]) {
            return invalid("invalid reviewed misjoin decision");
        }
        let cross_ok = rows.iter().filter(|row| !row.1).all(|row| row.2);
        let mut admitted = Vec::new();
        for (edge, same_target, j_admissible, claimed_admitted) in rows {
            let expected_admitted = j_admissible && (same_target || cross_ok);
            if claimed_admitted != expected_admitted {
                return invalid("invalid reviewed misjoin decision");
            }
            if expected_admitted {
                admitted.push(edge);
            }
        }
        if !admitted.is_empty() {
            cuts.insert(key, admitted);
        }
    }
    Ok(cuts)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[allow(clippy::too_many_arguments)]
    fn eval_case(
        kind: Option<&str>,
        right_target: &str,
        spans: usize,
        lc: usize,
        rc: usize,
        la: usize,
        ra: usize,
        claimed_status: &str,
    ) -> Result<Fences> {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        std::fs::create_dir_all(root.join("data/reference")).unwrap();
        std::fs::create_dir_all(root.join("data/datasets")).unwrap();
        std::fs::write(
            root.join("data/reference/ref.fa"),
            ">chr1\nACGT\n>chr2\nACGT\n",
        )
        .unwrap();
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
        sources.insert(("DS2".into(), "vk_l".into()), "C".repeat(10_000));
        sources.insert(("DS2".into(), "vk_r".into()), "C".repeat(10_000));
        sources.insert(("DS3".into(), "fl_l".into()), "G".repeat(10_000));
        sources.insert(("DS3".into(), "fl_r".into()), "T".repeat(10_000));

        let mut j = json!({
            "dataset": "DS1",
            "contig": "ptg12",
            "source_fasta_sha256": "1".repeat(64),
            "left": {"target": "chr1", "strand": "+", "edge": 40_000},
            "right": {"target": right_target, "strand": "+", "edge": 42_000},
            "shared_junction": false,
            "opposing_assemblies": [
                {
                    "dataset": "DS2",
                    "method": "verkko",
                    "fasta_sha256": "2".repeat(64),
                    "left_contig": "vk_l",
                    "right_contig": "vk_r"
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
                "credible_spans": spans,
                "left_controls": lc,
                "right_controls": rc,
                "left_alternative": la,
                "right_alternative": ra
            }
        });
        if let Some(k) = kind {
            j.as_object_mut()
                .unwrap()
                .insert("kind".into(), Value::String(k.into()));
        }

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
                    "junctions": [j]
                },
                "breakpoint_reviews": [
                    {
                        "dataset": "DS1",
                        "contig": "ptg12",
                        "status": claimed_status,
                        "junctions": [j]
                    }
                ],
                "searches": {"chr1": {"path": null}, "chr2": {"path": null}},
                "evidence": {}
            }
        }))
        .unwrap();

        bound_fences(true, root, &tables, &sources, &freeze, &selection)
    }

    #[test]
    fn centromeric_internal_collapse_depletion_and_asymmetric_alt_parity() {
        // 1. Centromeric internal_collapse_deletion: 1 span vs 12 controls, la=1, ra=10 -> admitted!
        let cuts = eval_case(
            Some(INTERNAL_COLLAPSE_KIND),
            "chr1",
            1,
            12,
            12,
            1,
            10,
            "certified_misjoin",
        )
        .unwrap();
        assert_eq!(
            cuts.get(&("DS1".into(), "ptg12".into())),
            Some(&vec![[40_000, 42_000]])
        );
        assert!(
            eval_case(
                Some(INTERNAL_COLLAPSE_KIND),
                "chr1",
                1,
                12,
                12,
                1,
                10,
                "protected",
            )
            .is_err()
        );

        // 2. Heterozygous deletion (5 spans vs 10 controls) -> protected!
        let het_cuts = eval_case(
            Some(INTERNAL_COLLAPSE_KIND),
            "chr1",
            5,
            10,
            10,
            5,
            5,
            "protected",
        )
        .unwrap();
        assert!(het_cuts.is_empty());
        assert!(
            eval_case(
                Some(INTERNAL_COLLAPSE_KIND),
                "chr1",
                5,
                10,
                10,
                5,
                5,
                "certified_misjoin",
            )
            .is_err()
        );

        // 3. Weak controls with 1 span (lc=6, rc=12 -> min < 10) -> protected!
        let weak_cuts = eval_case(
            Some(INTERNAL_COLLAPSE_KIND),
            "chr1",
            1,
            6,
            12,
            6,
            6,
            "protected",
        )
        .unwrap();
        assert!(weak_cuts.is_empty());
        assert!(
            eval_case(
                Some(INTERNAL_COLLAPSE_KIND),
                "chr1",
                1,
                6,
                12,
                6,
                6,
                "certified_misjoin",
            )
            .is_err()
        );

        // 4. Cross-chromosome translocation with 1 span and 20 controls -> still protected!
        let trans_cuts = eval_case(None, "chr2", 1, 20, 20, 10, 10, "protected").unwrap();
        assert!(trans_cuts.is_empty());
        assert!(eval_case(None, "chr2", 1, 20, 20, 10, 10, "certified_misjoin").is_err());

        // 5. Cross-chromosome translocation with 0 spans and one-sided alt (la=1, ra=10) -> still protected!
        let trans_alt = eval_case(None, "chr2", 0, 20, 20, 1, 10, "protected").unwrap();
        assert!(trans_alt.is_empty());
        assert!(eval_case(None, "chr2", 0, 20, 20, 1, 10, "certified_misjoin").is_err());
    }
}
