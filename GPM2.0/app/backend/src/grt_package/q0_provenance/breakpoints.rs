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
    #[serde(default, deserialize_with = "present")]
    reference_sha256: Option<String>,
    junctions: Vec<Value>,
}
#[derive(Deserialize)]
struct Assay {
    libraries: Vec<String>,
    #[serde(default, deserialize_with = "present")]
    evidence_sha256: Option<String>,
    powered: bool,
    credible_spans: usize,
    left_controls: usize,
    right_controls: usize,
    left_alternative: usize,
    right_alternative: usize,
}
const MIN_INTRA_WITNESS_SEPARATION_BP: usize = 500_000;
const MAX_BRACKET_BP: usize = 10_000;
const MAX_INTERNAL_COLLAPSE_BRACKET_BP: usize = 75_000;
const ULTRA_WIDE_BRACKET_BP: usize = 30_000;
const ULTRA_WIDE_MIN_CONTROLS_EACH: usize = 2;
const ULTRA_WIDE_MIN_CONTROLS_TOTAL: usize = 4;
const ULTRA_WIDE_MIN_ALT_EACH: usize = 5;
const MIN_READ_EVIDENCE_ARM_BP: usize = 1_000_000;
const INTERNAL_COLLAPSE_KIND: &str = "internal_collapse_deletion";
const INTRA_REARRANGEMENT_KIND: &str = "intra_rearrangement";
const WIDE_TRANSLOCATION_KIND: &str = "wide_bracket_translocation";
const READ_EVIDENCE_ADMISSION: &str = "cross_chromosome_large_arm_read_evidence_v1";
const READ_FIRST_ADMISSION: &str = "raw_read_first_evidence_v1";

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
    #[serde(default, deserialize_with = "present")]
    paf_sha256: Option<String>,
    kind: Option<String>,
    admission: Option<String>,
    #[serde(default, deserialize_with = "present")]
    arms_bp: Option<BTreeMap<String, usize>>,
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

impl Junction {
    // A malformed attestation is an error even when the review claims protection.
    fn validate_mode(&self, length: usize) -> Result<()> {
        let same_target = self.left.target == self.right.target;
        match self.kind.as_deref() {
            Some(INTERNAL_COLLAPSE_KIND) if !same_target || self.left.strand != self.right.strand => {
                return invalid("internal collapse must stay on the same chromosome and strand");
            }
            Some(INTRA_REARRANGEMENT_KIND) if !same_target => {
                return invalid("intra rearrangement must stay on the same chromosome");
            }
            Some(WIDE_TRANSLOCATION_KIND) if same_target => {
                return invalid("wide translocation requires distinct chromosomes");
            }
            _ => {}
        }
        match self.admission.as_deref() {
            Some(READ_EVIDENCE_ADMISSION) => {
                if same_target || self.kind.as_deref() == Some(WIDE_TRANSLOCATION_KIND) {
                    return invalid("read evidence requires ordinary cross-chromosome arms");
                }
                let arms = self.arms_bp.as_ref().ok_or_else(|| {
                    grt_anyhow("INVALID_Q0_SELECTION", "missing read-evidence arms_bp")
                })?;
                let (Some(&left), Some(&right)) = (arms.get("left"), arms.get("right")) else {
                    return invalid("read evidence requires left and right arms");
                };
                // With both edges inside the contig, the two side bounds also imply
                // left + right <= length + max(0, left_edge - right_edge), without overflow.
                if arms.len() != 2 || left.min(right) < MIN_READ_EVIDENCE_ARM_BP
                    || left > self.left.edge || right > length - self.right.edge
                {
                    return invalid("invalid read-evidence arm lengths");
                }
            }
            Some(READ_FIRST_ADMISSION) | None => {
                if self.arms_bp.is_some() {
                    return invalid("arms_bp only belongs to large-arm read evidence");
                }
            }
            _ => return invalid("unknown admission mode"),
        }
        Ok(())
    }

    // Keep the three evidence policies in sync with q0_breakpoints.is_junction_admitted.
    fn is_junction_admitted(&self, opposing_method_count: usize) -> bool {
        let collapse = self.kind.as_deref() == Some(INTERNAL_COLLAPSE_KIND);
        let wide = matches!(self.kind.as_deref(), Some(INTERNAL_COLLAPSE_KIND | INTRA_REARRANGEMENT_KIND | WIDE_TRANSLOCATION_KIND));
        let max_bracket = if wide { MAX_INTERNAL_COLLAPSE_BRACKET_BP } else { MAX_BRACKET_BP };
        let bracket = self.left.edge.abs_diff(self.right.edge);
        let z = &self.assay;
        let controls = z.left_controls.min(z.right_controls);
        let alternatives = z.left_alternative.min(z.right_alternative);
        if bracket > max_bracket || !z.powered {
            return false;
        }
        let read_evidence = self.admission.as_deref() == Some(READ_EVIDENCE_ADMISSION);
        if self.admission.as_deref() == Some(READ_FIRST_ADMISSION) || read_evidence {
            return !(read_evidence && wide) && controls >= 5 && z.credible_spans == 0 && alternatives >= 3;
        }
        let ultra_wide_controls_ok = wide
            && bracket > ULTRA_WIDE_BRACKET_BP
            && z.credible_spans == 0
            && controls >= ULTRA_WIDE_MIN_CONTROLS_EACH
            && z.left_controls.saturating_add(z.right_controls) >= ULTRA_WIDE_MIN_CONTROLS_TOTAL
            && alternatives >= ULTRA_WIDE_MIN_ALT_EACH;
        let spans_ok = z.credible_spans == 0 || (collapse && z.credible_spans <= 1 && controls >= 10);
        let alt_ok = alternatives >= 3 || (wide && z.left_alternative.max(z.right_alternative) >= 6);
        (controls >= 5 || ultra_wide_controls_ok) && !self.shared_junction && spans_ok && alt_ok && opposing_method_count >= 2
    }
}

pub(super) type Fences = HashMap<(String, String), Vec<[usize; 2]>>;

fn certificate_digest(path: &Path) -> Result<String> {
    let mut digest = Sha256::new();
    std::io::copy(&mut fs::File::open(path)?, &mut digest)?;
    Ok(format!("{:x}", digest.finalize()))
}

pub(super) fn bound_fences(
    fenced: bool,
    root: &Path,
    tables: &HashMap<&'static str, TsvTable>,
    sources: &HashMap<(String, String), String>,
    freeze: &Freeze,
    selection: &Selection,
) -> Result<Fences> {
    // Do not re-run biological discovery. Verify the reviewed evidence, bound input
    // bytes and the status of the entire parent before using its donor fences.
    let mut remaining = HashSet::new();
    // Legacy desktop projections can omit the certificate's digest bindings.
    let mut bound = false;
    if let Some(cert) = &selection.construction.certificate {
        if !fenced || cert.schema != "lgz_q0_reviewed_breakpoints_v1" {
            return invalid("unknown breakpoint certificate");
        }
        let reference = required_bundle_file(
            root,
            field(one_row(tables, "metadata/reference.tsv")?, "fasta_relpath")?,
            "certificate reference",
        )?;
        if let Some(expected) = &cert.reference_sha256 {
            if *expected != certificate_digest(&reference)? {
                return invalid("stale certificate reference");
            }
            bound = true;
        } else if freeze.schema != "lgz_q0_donor_freeze_v3" {
            return invalid("missing certificate reference binding");
        }
        for j in &cert.junctions {
            if !remaining.insert(canonical(j)?) {
                return invalid("duplicate certified junction");
            }
        }
    }
    let mut checked = HashMap::new();
    let mut check_fasta = |ds: &str, expected: &str| -> Result<()> {
        let Some(path) = freeze.source_fastas.get(ds) else {
            return invalid("unknown witness dataset");
        };
        if !checked.contains_key(ds) {
            let file = required_bundle_file(root, path, "certificate source")?;
            checked.insert(ds.to_owned(), if bound { certificate_digest(&file)? } else { String::new() });
        }
        if bound && checked[ds] != expected {
            return invalid("unbound certificate assembly");
        }
        Ok(())
    };
    let mut seen_review_status: HashSet<((String, String), String)> = HashSet::new();
    type ReviewedRow = ([usize; 2], bool, bool, bool);
    let mut parent_rows: HashMap<(String, String), Vec<ReviewedRow>> = HashMap::new();
    for review in &selection.construction.breakpoint_reviews {
        if !fenced {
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
            let j: Junction = serde_json::from_value(value.clone())
                .map_err(|e| grt_anyhow("INVALID_Q0_SELECTION", format!("invalid junction: {e}")))?;
            let (a, b) = (j.left.edge.min(j.right.edge), j.left.edge.max(j.right.edge));
            let same_target = j.left.target == j.right.target;
            let length = sources[&key].len();
            if (&j.dataset, &j.contig) != (&review.dataset, &review.contig)
                || a == 0
                || b >= length
                || [&j.left, &j.right].iter().any(|arm| {
                    !matches!(arm.strand.as_str(), "+" | "-")
                        || !selection.construction.searches.contains_key(&arm.target)
                })
            {
                return invalid("invalid certificate source or axes");
            }
            j.validate_mode(length)?;
            check_fasta(&j.dataset, &j.source_fasta_sha256)?;
            if bound {
                let paf = selection.construction.evidence.get(&j.dataset)
                    .and_then(|e| e["artifact"].as_str())
                    .and_then(|path| selection.artifact_hashes.get(path));
                if paf.is_none() || paf != j.paf_sha256.as_ref() {
                    return invalid("certificate PAF mismatch");
                }
            }
            let mut methods = HashSet::new();
            let mut witness_keys = HashSet::new();
            for w in &j.opposing_assemblies {
                check_fasta(&w.dataset, &w.fasta_sha256)?;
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
                    && !w.left_contig.is_empty() && !w.right_contig.is_empty()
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
            if z.libraries.is_empty() || z.libraries.iter().any(|s| !lowercase_sha256(s))
                || z.evidence_sha256.as_deref().map_or(bound, |s| !lowercase_sha256(s)) {
                return invalid("missing assay provenance");
            }
            let j_admissible = j.is_junction_admitted(methods.len());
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
        let mut j = junction();
        j["kind"] = json!(kind);
        j["right"]["target"] = json!(right_target);
        j["assay"]["credible_spans"] = json!(spans);
        j["assay"]["left_controls"] = json!(lc);
        j["assay"]["right_controls"] = json!(rc);
        j["assay"]["left_alternative"] = json!(la);
        j["assay"]["right_alternative"] = json!(ra);
        evaluate(&j, claimed_status)
    }

    const REFERENCE: &str = ">chr1\nACGT\n>chr2\nACGT\n";
    fn fasta(ds: &str) -> String {
        format!(">{ds}\nACGT\n")
    }

    fn evaluate(j: &Value, claimed_status: &str) -> Result<Fences> {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        std::fs::create_dir_all(root.join("data/reference")).unwrap();
        std::fs::create_dir_all(root.join("data/datasets")).unwrap();
        std::fs::write(root.join("data/reference/ref.fa"), REFERENCE).unwrap();
        for ds in ["DS1", "DS2", "DS3"] {
            std::fs::write(root.join(format!("data/datasets/{ds}.fa")), fasta(ds)).unwrap();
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
        sources.insert(("DS1".into(), "ptg12".into()), "A".repeat(2_010_000));
        sources.insert(("DS2".into(), "vk_l".into()), "C".repeat(10_000));
        sources.insert(("DS2".into(), "vk_r".into()), "C".repeat(10_000));
        sources.insert(("DS3".into(), "fl_l".into()), "G".repeat(10_000));
        sources.insert(("DS3".into(), "fl_r".into()), "T".repeat(10_000));

        let freeze: Freeze = serde_json::from_value(json!({
            "schema": "lgz_q0_donor_freeze_v4",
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
            "artifact_hashes": {"ds1.paf": "b".repeat(64)},
            "construction": {
                "schema": "lgz_q0_dataset_backbone_v3",
                "selector_identity": "cgat-coverage-backbone-v4",
                "certificate": {
                    "schema": "lgz_q0_reviewed_breakpoints_v1",
                    "reference_sha256": sha256_bytes(REFERENCE.as_bytes()),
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
                "evidence": {"DS1": {"artifact": "ds1.paf"}}
            }
        }))
        .unwrap();

        bound_fences(true, root, &tables, &sources, &freeze, &selection)
    }

    fn junction() -> Value {
        json!({
            "dataset": "DS1",
            "contig": "ptg12",
            "source_fasta_sha256": sha256_bytes(fasta("DS1").as_bytes()),
            "paf_sha256": "b".repeat(64),
            "left": {"target": "chr1", "strand": "+", "edge": 40_000},
            "right": {"target": "chr2", "strand": "+", "edge": 42_000},
            "shared_junction": false,
            "opposing_assemblies": [
                {
                    "dataset": "DS2",
                    "method": "verkko",
                    "fasta_sha256": sha256_bytes(fasta("DS2").as_bytes()),
                    "left_contig": "vk_l",
                    "right_contig": "vk_r"
                },
                {
                    "dataset": "DS3",
                    "method": "flye",
                    "fasta_sha256": sha256_bytes(fasta("DS3").as_bytes()),
                    "left_contig": "fl_l",
                    "right_contig": "fl_r"
                }
            ],
            "assay": {
                "libraries": ["a".repeat(64)],
                "evidence_sha256": "c".repeat(64),
                "powered": true,
                "credible_spans": 0,
                "left_controls": 5,
                "right_controls": 5,
                "left_alternative": 3,
                "right_alternative": 3
            }
        })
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

    #[test]
    fn raw_read_first_evidence_admits_single_witness_and_shared_junction_with_strict_read_gates() {
        // Admitted even with 1 opposing method and shared_junction=true (previously rejected).
        let mut j = junction();
        j["admission"] = json!(READ_FIRST_ADMISSION);
        j["shared_junction"] = json!(true);
        j["opposing_assemblies"] = json!([j["opposing_assemblies"][0].clone()]);
        let cuts = evaluate(&j, "certified_misjoin").unwrap();
        assert_eq!(
            cuts.get(&("DS1".into(), "ptg12".into())),
            Some(&vec![[40_000, 42_000]])
        );
        assert!(evaluate(&j, "protected").is_err());

        // Admitted with zero opposing witnesses as well.
        let mut no_witness = j.clone();
        no_witness["opposing_assemblies"] = json!([]);
        assert!(evaluate(&no_witness, "certified_misjoin").is_ok());

        // Wide bracket kind under raw_read_first_evidence_v1 allows up to 75 kb
        // when >=5/5 controls hold, but NEVER relaxes the >=5/5 floor via ultra-wide rules.
        let mut wide_ok = no_witness.clone();
        wide_ok["kind"] = json!(WIDE_TRANSLOCATION_KIND);
        wide_ok["left"]["edge"] = json!(10_000);
        wide_ok["right"]["edge"] = json!(85_000); // 75_000 bp
        assert!(evaluate(&wide_ok, "certified_misjoin").is_ok());

        let mut wide_low_ctrl = wide_ok.clone();
        wide_low_ctrl["assay"]["left_controls"] = json!(4);
        wide_low_ctrl["assay"]["right_controls"] = json!(4);
        wide_low_ctrl["assay"]["left_alternative"] = json!(10);
        wide_low_ctrl["assay"]["right_alternative"] = json!(10);
        assert!(evaluate(&wide_low_ctrl, "protected").unwrap().is_empty());
        assert!(evaluate(&wide_low_ctrl, "certified_misjoin").is_err());

        // Protected when credible_spans > 0, controls < 5, alternatives < 3, !powered, or bracket > 10 kb.
        let mut has_span = j.clone();
        has_span["assay"]["credible_spans"] = json!(1);
        has_span["assay"]["left_controls"] = json!(20);
        has_span["assay"]["right_controls"] = json!(20);
        assert!(evaluate(&has_span, "protected").unwrap().is_empty());
        assert!(evaluate(&has_span, "certified_misjoin").is_err());

        let mut low_ctrl = j.clone();
        low_ctrl["assay"]["left_controls"] = json!(4);
        assert!(evaluate(&low_ctrl, "protected").unwrap().is_empty());
        assert!(evaluate(&low_ctrl, "certified_misjoin").is_err());

        let mut low_alt = j.clone();
        low_alt["assay"]["right_alternative"] = json!(2);
        assert!(evaluate(&low_alt, "protected").unwrap().is_empty());
        assert!(evaluate(&low_alt, "certified_misjoin").is_err());

        let mut unpowered = j.clone();
        unpowered["assay"]["powered"] = json!(false);
        assert!(evaluate(&unpowered, "protected").unwrap().is_empty());

        let mut over_bracket = j.clone();
        over_bracket["left"]["edge"] = json!(40_000);
        over_bracket["right"]["edge"] = json!(50_001);
        assert!(evaluate(&over_bracket, "protected").unwrap().is_empty());

        // arms_bp is forbidden on raw_read_first_evidence_v1 and on default consensus mode (even if null).
        let mut bad_arms = j.clone();
        bad_arms["arms_bp"] = json!({"left": 1_000_000, "right": 1_000_000});
        assert!(evaluate(&bad_arms, "certified_misjoin").is_err());
        assert!(evaluate(&bad_arms, "protected").is_err());

        let mut null_arms = junction();
        null_arms["arms_bp"] = Value::Null;
        assert!(evaluate(&null_arms, "certified_misjoin").is_err());

        // Unknown admission mode is always rejected.
        let mut bad_mode = junction();
        bad_mode["admission"] = json!("mystery_admission_v9");
        assert!(evaluate(&bad_mode, "protected").is_err());
    }

    #[test]
    fn cross_chromosome_large_arm_read_evidence_validates_arms_bp_and_gates() {
        // Contig length is 2_010_000; edges at 1_000_000 and 1_005_000 allow 1_000_000 arms on both sides.
        let mut j = junction();
        j["admission"] = json!(READ_EVIDENCE_ADMISSION);
        j["left"]["edge"] = json!(1_000_000);
        j["right"]["edge"] = json!(1_005_000);
        j["arms_bp"] = json!({"left": 1_000_000, "right": 1_005_000});
        j["shared_junction"] = json!(true);
        j["opposing_assemblies"] = json!([]);
        let cuts = evaluate(&j, "certified_misjoin").unwrap();
        assert_eq!(
            cuts.get(&("DS1".into(), "ptg12".into())),
            Some(&vec![[1_000_000, 1_005_000]])
        );
        assert!(evaluate(&j, "protected").is_err());

        // Reversed edge order (left.edge > right.edge) within contig bounds still works.
        let mut rev = j.clone();
        rev["left"]["edge"] = json!(1_005_000);
        rev["right"]["edge"] = json!(1_000_000);
        rev["arms_bp"] = json!({"left": 1_005_000, "right": 1_010_000});
        assert!(evaluate(&rev, "certified_misjoin").is_ok());

        // Protected if credible_spans > 0, controls < 5, or bracket > 10_000.
        let mut with_span = j.clone();
        with_span["assay"]["credible_spans"] = json!(1);
        assert!(evaluate(&with_span, "protected").unwrap().is_empty());
        assert!(evaluate(&with_span, "certified_misjoin").is_err());

        let mut wide_bracket = j.clone();
        wide_bracket["left"]["edge"] = json!(1_000_000);
        wide_bracket["right"]["edge"] = json!(1_010_001);
        wide_bracket["arms_bp"] = json!({"left": 1_000_000, "right": 999_999});
        assert!(evaluate(&wide_bracket, "protected").is_err()); // right arm < 1_000_000 -> schema error

        let mut wide_bracket_valid_arms = j.clone();
        wide_bracket_valid_arms["left"]["edge"] = json!(1_000_000);
        wide_bracket_valid_arms["right"]["edge"] = json!(1_010_000);
        wide_bracket_valid_arms["arms_bp"] = json!({"left": 1_000_000, "right": 1_000_000});
        assert!(evaluate(&wide_bracket_valid_arms, "certified_misjoin").is_ok()); // exact 10_000 bp allowed

        // Invalid arms_bp variants must be rejected regardless of claimed status.
        let mut missing_arms = j.clone();
        missing_arms.as_object_mut().unwrap().remove("arms_bp");
        assert!(evaluate(&missing_arms, "protected").is_err());

        let mut extra_key = j.clone();
        extra_key["arms_bp"] = json!({"left": 1_000_000, "right": 1_000_000, "mid": 100});
        assert!(evaluate(&extra_key, "protected").is_err());

        let mut too_short = j.clone();
        too_short["arms_bp"] = json!({"left": 999_999, "right": 1_000_000});
        assert!(evaluate(&too_short, "protected").is_err());

        let mut left_oob = j.clone();
        left_oob["arms_bp"] = json!({"left": 1_000_001, "right": 1_000_000});
        assert!(evaluate(&left_oob, "protected").is_err());

        let mut right_oob = j.clone();
        right_oob["arms_bp"] = json!({"left": 1_000_000, "right": 1_005_001});
        assert!(evaluate(&right_oob, "protected").is_err());

        // Cannot combine READ_EVIDENCE_ADMISSION with same_target or wide_bracket_translocation.
        let mut same_chr = j.clone();
        same_chr["right"]["target"] = json!("chr1");
        assert!(evaluate(&same_chr, "protected").is_err());

        let mut wide_kind = j.clone();
        wide_kind["kind"] = json!(WIDE_TRANSLOCATION_KIND);
        assert!(evaluate(&wide_kind, "protected").is_err());
    }

    #[test]
    fn intra_rearrangement_wide_translocation_and_ultra_wide_controls_parity() {
        // 1. intra_rearrangement allows opposite strands on same chromosome, rejects distinct chromosomes.
        let mut intra = junction();
        intra["kind"] = json!(INTRA_REARRANGEMENT_KIND);
        intra["right"]["target"] = json!("chr1");
        intra["right"]["strand"] = json!("-");
        intra["left"]["edge"] = json!(10_000);
        intra["right"]["edge"] = json!(65_000); // 55_000 bp (within 75_000)
        intra["assay"]["left_alternative"] = json!(1);
        intra["assay"]["right_alternative"] = json!(6); // asymmetric alt >= 6 allowed for wide
        assert!(evaluate(&intra, "certified_misjoin").is_ok());

        // intra_rearrangement does NOT permit 1 credible span (only internal_collapse_deletion does).
        let mut intra_span = intra.clone();
        intra_span["assay"]["credible_spans"] = json!(1);
        intra_span["assay"]["left_controls"] = json!(20);
        intra_span["assay"]["right_controls"] = json!(20);
        assert!(evaluate(&intra_span, "protected").unwrap().is_empty());
        assert!(evaluate(&intra_span, "certified_misjoin").is_err());

        // intra_rearrangement on distinct chromosomes is a schema error.
        let mut intra_cross = intra.clone();
        intra_cross["right"]["target"] = json!("chr2");
        assert!(evaluate(&intra_cross, "protected").is_err());

        // 2. wide_bracket_translocation requires distinct chromosomes, supports up to 75 kb and asymmetric alt >= 6.
        let mut wide_tx = junction();
        wide_tx["kind"] = json!(WIDE_TRANSLOCATION_KIND);
        wide_tx["left"]["edge"] = json!(10_000);
        wide_tx["right"]["edge"] = json!(85_000); // exact 75_000 bp
        wide_tx["assay"]["left_alternative"] = json!(6);
        wide_tx["assay"]["right_alternative"] = json!(0);
        assert!(evaluate(&wide_tx, "certified_misjoin").is_ok());

        // wide_bracket_translocation on same chromosome is a schema error.
        let mut wide_same = wide_tx.clone();
        wide_same["right"]["target"] = json!("chr1");
        assert!(evaluate(&wide_same, "protected").is_err());

        // 3. ultra_wide_controls_ok: bracket > 30_000, spans == 0, lc >= 2, rc >= 2, lc+rc >= 4, la >= 5, ra >= 5.
        for (kind, right_target) in [
            (INTERNAL_COLLAPSE_KIND, "chr1"),
            (INTRA_REARRANGEMENT_KIND, "chr1"),
            (WIDE_TRANSLOCATION_KIND, "chr2"),
        ] {
            let mut uw = junction();
            uw["kind"] = json!(kind);
            uw["right"]["target"] = json!(right_target);
            uw["left"]["edge"] = json!(10_000);
            uw["right"]["edge"] = json!(40_001); // 30_001 > 30_000
            uw["assay"]["credible_spans"] = json!(0);
            uw["assay"]["left_controls"] = json!(2);
            uw["assay"]["right_controls"] = json!(2);
            uw["assay"]["left_alternative"] = json!(5);
            uw["assay"]["right_alternative"] = json!(5);
            assert!(
                evaluate(&uw, "certified_misjoin").is_ok(),
                "expected ultra-wide admission for {kind}"
            );
            assert!(evaluate(&uw, "protected").is_err());

            // Boundary: bracket == 30_000 does NOT trigger ultra_wide_controls_ok -> protected.
            let mut exact_30k = uw.clone();
            exact_30k["right"]["edge"] = json!(40_000);
            assert!(evaluate(&exact_30k, "protected").unwrap().is_empty());

            // Boundary: lc=1, rc=4 fails min(lc, rc) >= 2 -> protected.
            let mut low_side = uw.clone();
            low_side["assay"]["left_controls"] = json!(1);
            low_side["assay"]["right_controls"] = json!(4);
            assert!(evaluate(&low_side, "protected").unwrap().is_empty());

            // Boundary: la=4, ra=10 fails min(la, ra) >= 5 -> protected.
            let mut low_alt = uw.clone();
            low_alt["assay"]["left_alternative"] = json!(4);
            low_alt["assay"]["right_alternative"] = json!(10);
            assert!(evaluate(&low_alt, "protected").unwrap().is_empty());

            // Boundary: bracket == 75_001 exceeds MAX_INTERNAL_COLLAPSE_BRACKET_BP -> protected.
            let mut over_75k = uw.clone();
            over_75k["right"]["edge"] = json!(85_001);
            assert!(evaluate(&over_75k, "protected").unwrap().is_empty());
        }

        // Non-wide kind cannot use ultra_wide_controls_ok (bracket > 10_000 fails).
        let mut non_wide = junction();
        non_wide["left"]["edge"] = json!(10_000);
        non_wide["right"]["edge"] = json!(45_000);
        non_wide["assay"]["left_controls"] = json!(3);
        non_wide["assay"]["right_controls"] = json!(3);
        non_wide["assay"]["left_alternative"] = json!(6);
        non_wide["assay"]["right_alternative"] = json!(6);
        assert!(evaluate(&non_wide, "protected").unwrap().is_empty());
    }
}
