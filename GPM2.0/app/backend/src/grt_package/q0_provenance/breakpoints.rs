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
#[derive(Deserialize)]
struct Witness {
    dataset: String,
    method: String,
    #[serde(default)]
    fasta_sha256: String,
    left_contig: String,
    right_contig: String,
}
#[derive(Deserialize)]
struct Junction {
    dataset: String,
    contig: String,
    #[serde(default)]
    source_fasta_sha256: String,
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
    let mut cuts = HashMap::new();
    for review in &selection.construction.breakpoint_reviews {
        if !new {
            return invalid("legacy selection cannot declare forbidden junctions");
        }
        let key = (review.dataset.clone(), review.contig.clone());
        let mut edges = Vec::new();
        let mut admissible = true;
        for value in &review.junctions {
            if !remaining.remove(&canonical(value)?) {
                return invalid("review not bound to certificate");
            }
            let j: Junction = serde_json::from_value(value.clone())?;
            let (a, b) = (j.left.edge.min(j.right.edge), j.left.edge.max(j.right.edge));
            if (&j.dataset, &j.contig) != (&review.dataset, &review.contig)
                || a == 0
                || sources.get(&key).is_none_or(|s| b >= s.len())
                || j.left.target == j.right.target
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
                let distinct_source = if !w.fasta_sha256.is_empty() && !j.source_fasta_sha256.is_empty() {
                    w.fasta_sha256 != j.source_fasta_sha256
                } else {
                    w.dataset != j.dataset
                };
                let witness_id = if !w.fasta_sha256.is_empty() {
                    w.fasta_sha256.as_str()
                } else {
                    w.dataset.as_str()
                };
                if !w.method.is_empty()
                    && w.left_contig != w.right_contig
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
            admissible &= !j.shared_junction
                && z.powered
                && z.credible_spans == 0
                && z.left_controls.min(z.right_controls) >= 5
                && z.left_alternative.min(z.right_alternative) >= 3
                && methods.len() >= 2
                && b - a <= 10_000;
            edges.push([a, b]);
        }
        if edges.is_empty()
            || edges.windows(2).any(|p| p[0][1] >= p[1][0])
            || review.status
                != (if admissible {
                    "certified_misjoin"
                } else {
                    "protected"
                })
        {
            return invalid("invalid reviewed misjoin decision");
        }
        if !admissible {
            edges.clear();
        }
        if !sources.contains_key(&key) || cuts.insert(key, edges).is_some() {
            return invalid("unknown or duplicate breakpoint source");
        }
    }
    if !remaining.is_empty() {
        return invalid("incomplete breakpoint review");
    }
    Ok(cuts)
}
