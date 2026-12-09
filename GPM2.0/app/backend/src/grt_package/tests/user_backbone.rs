use super::refined_v5::records;
use super::test_support::*;
use crate::exporter::{self, ExportProjectFinalPathFastaParams};

fn fixture(mode: &str) -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join(format!(
        "../../tests/fixtures/user_backbone_v6/direct.{mode}.tar.gz"
    ))
}
fn exercise(archive: &Path, controlled: bool) -> Result<()> {
    let temp = tempdir()?;
    let root = temp.path().join("import");
    let (outcome, _) = crate::importer::import_from_zip(archive, &root)?;
    let db = &outcome.project_db_path;
    let project = initialize_grt_project(db, "Backbone review")?.project_id;
    let view = load_grt_project_view_for_project(db, project)?;
    let b = view.backbone.context("missing reopened axes")?;
    assert_eq!(view.recipe.backbone_mode, "user_supplied");
    assert_eq!(view.recipe.reference_mode, b["entry"]["reference_mode"]);
    let refined = view.recipe.schema_version == "7";
    assert!(matches!(view.recipe.schema_version.as_str(), "6" | "7"));
    assert_eq!(
        view.recipe.final_q_relpath,
        if refined {
            "data/refinement/final.fa"
        } else {
            "grt/q/q3.fa"
        }
    );
    for v in view
        .auto_refinement_effects
        .iter()
        .filter(|v| v.version_id.is_some())
    {
        let preview = auto_patch::preview_project_refinement_version(
            db,
            project,
            &v.tool,
            v.version_id.as_ref().unwrap(),
        )?;
        assert_eq!(preview["backbone"]["entry"], b["entry"]);
        assert_eq!(
            preview["backbone"]["comparison"]["views"][0]["version_id"],
            v.tool
        );
    }
    if view
        .auto_refinement_effects
        .iter()
        .any(|v| v.version_id.is_some() && v.closed > 0)
    {
        assert!(
            view.auto_refinement_effects
                .iter()
                .any(|v| v.project_adopted_gaps.unwrap_or(0) > 0)
        );
    }
    let path = load_grt_final_path(db)?;
    let order = b["entry"]["target_order"].as_array().unwrap();
    let full = b["fasta_available"] == true;
    if controlled {
        let summary = crate::project_initializer::list_initializer_options(db)?.package_summary;
        assert_eq!(summary["entryModeCode"], "C");
        assert_eq!(summary["q0Constructed"], false);
        assert_eq!(
            summary["comparisonLabel"],
            b["entry"]["comparison"]["label"]
        );
        assert_eq!(summary["donorDatasetCount"], 0);
        assert_eq!(
            summary.get("shortMaskCount"),
            Some(&serde_json::Value::Null)
        );
        assert_eq!(
            order,
            &serde_json::json!(["z2", "A1"]).as_array().unwrap().clone()
        );
        let conn = open_workspace_db(db)?;
        let id = conn.query_row("SELECT id FROM source_seq WHERE seq_name='A1'", [], |r| {
            r.get(0)
        })?;
        assert!(crate::source_fragments::source_gaps(&conn, id)?.is_empty());
        assert_eq!(path["chromosomes"][0]["segments"][1]["length"], 137);
    }
    let mut p = ExportProjectFinalPathFastaParams {
        output_path: temp.path().join("assembly.fa"),
        records: records(&path),
    };
    let result = exporter::export_project_final_path_fasta(db, project, &p);
    if full {
        result?;
        let data = fs::read_to_string(&p.output_path)?;
        let names: Vec<_> = data.lines().filter_map(|s| s.strip_prefix('>')).collect();
        assert_eq!(serde_json::json!(names), b["entry"]["target_order"]);
        let seq = read_fasta(&p.output_path, "export", false)?;
        for chr in path["chromosomes"].as_array().unwrap() {
            assert_eq!(
                sha256_bytes(seq[chr["chr"].as_str().unwrap()].as_bytes()),
                chr["q4_sha256"]
            );
        }
    } else {
        assert!(result.is_err() && !p.output_path.exists());
    }
    p.output_path = temp.path().join("layout.agp");
    let bundle = exporter::export_final_path_agp_bundle(db, project, &p);
    if full {
        bundle?;
        let components = read_fasta(
            &p.output_path.with_extension("components.fa"),
            "AGP companion",
            false,
        )?;
        let mut built = BTreeMap::<String, String>::new();
        for line in fs::read_to_string(&p.output_path)?
            .lines()
            .filter(|s| !s.starts_with('#'))
        {
            let f: Vec<_> = line.split('\t').collect();
            let out = built.entry(f[0].into()).or_default();
            assert_eq!(f[1].parse::<usize>()?, out.len() + 1);
            if matches!(f[4], "N" | "U") {
                out.push_str(&"N".repeat(f[5].parse()?));
            } else {
                let s = &components[f[5]][f[6].parse::<usize>()? - 1..f[7].parse()?];
                if f[8] == "-" {
                    out.push_str(&reverse_complement(s));
                } else {
                    out.push_str(s);
                }
            }
        }
        assert_eq!(
            built,
            read_fasta(&temp.path().join("assembly.fa"), "assembly", false)?
        );
    } else {
        assert!(bundle.is_err());
        exporter::export_project_final_path_agp(db, project, &p)?;
    }
    println!(
        "verified {} mode={} targets={} versions={}",
        archive.display(),
        b["entry"]["entry_mode"],
        order.len(),
        view.auto_refinement_effects.len()
    );
    Ok(())
}
#[test]
fn controlled_full_light_reopen_and_export() -> Result<()> {
    for mode in ["full", "light"] {
        exercise(&fixture(mode), true)?;
    }
    Ok(())
}
#[test]
#[ignore = "requires a real Server delivery"]
fn real_delivery() -> Result<()> {
    exercise(Path::new(&std::env::var("CGAT_REAL_BUNDLE")?), false)
}
#[test]
fn missing_or_tampered_sidecars_fail_before_persistence() -> Result<()> {
    for (rel, remove) in [
        ("metadata/backbone_entry.json", true),
        ("metadata/backbone_comparison.json", false),
        ("project_versions/index.json", false),
    ] {
        let t = tempdir()?;
        let mut archive = tar::Archive::new(flate2::read::GzDecoder::new(fs::File::open(
            fixture("light"),
        )?));
        archive.unpack(t.path())?;
        let root = t.path().join("job");
        let p = root.join(rel);
        if remove {
            fs::remove_file(p)?;
        } else {
            fs::write(p, "{}")?;
        };
        assert!(
            validate_grt_delivery_package_with_progress_and_cancel(
                &root,
                &mut |_, _| {},
                &mut || false
            )
            .is_err()
        );
        assert!(!root.join("project.sqlite").exists());
    }
    Ok(())
}

#[test]
fn refined_short_mask_keeps_its_component_and_strand() -> Result<()> {
    let source = serde_json::json!({"dataset":"accepted","contig":"patch","start":2,"end":4,"orientation":"-"});
    let mut chr = serde_json::json!({"segments":[{"kind":"gap","length":3,"refinement_source":source},{"kind":"gap","length":100}]});
    backbone_entry::project_short_masks(&mut chr)?;
    assert_eq!(chr["segments"][0]["source"], source);
    assert_eq!(chr["segments"][0]["kind"], "patch");
    assert_eq!(chr["segments"][1]["kind"], "gap");
    Ok(())
}

#[test]
fn resealed_contradictions_are_not_valid_projects() -> Result<()> {
    for fault in ["mode", "order", "coordinate", "downgrade", "sequence"] {
        let t = tempdir()?;
        tar::Archive::new(flate2::read::GzDecoder::new(fs::File::open(fixture(
            "light",
        ))?))
        .unpack(t.path())?;
        let root = t.path().join("job");
        let mut app = read_json(&root, "metadata/grt_app_manifest.json")?;
        match fault {
            "mode" => app["reference_mode"] = serde_json::json!("external"),
            "order" => {
                let fai = root.join("data/reference/Initial_user_backbone.fa.fai");
                let data = fs::read_to_string(&fai)?;
                fs::write(fai, data.lines().rev().collect::<Vec<_>>().join("\n"))?;
            }
            "coordinate" => {
                let rel = "metadata/backbone_comparison.json";
                let mut comp = read_json(&root, rel)?;
                comp["views"][0]["coordinate_system"] = serde_json::json!("1_based_inclusive");
                let bytes = serde_json::to_vec(&comp)?;
                app["backbone_comparison"]["sha256"] = serde_json::json!(sha256_bytes(&bytes));
                fs::write(root.join(rel), bytes)?;
            }
            "downgrade" => {
                app["schema_version"] = serde_json::json!("4");
                let p = root.join("metadata/package.tsv");
                fs::write(&p, fs::read_to_string(&p)?.replace("\t6\t", "\t4\t"))?;
            }
            _ => {
                fs::write(
                    root.join("data/reference/Initial_user_backbone.fa"),
                    ">unbound\nA\n",
                )?;
            }
        }
        fs::write(
            root.join("metadata/grt_app_manifest.json"),
            serde_json::to_vec(&app)?,
        )?;
        assert!(
            crate::importer::import_from_extracted_bundle(&root).is_err(),
            "{fault}"
        );
        assert!(!root.join("project.sqlite").exists());
    }
    Ok(())
}

#[test]
fn hash_only_metadata_differences_do_not_block_full_or_light_delivery_validation() -> Result<()> {
    for mode in ["light", "full"] {
        let t = tempdir()?;
        tar::Archive::new(flate2::read::GzDecoder::new(fs::File::open(fixture(
            mode,
        ))?))
        .unpack(t.path())?;
        let root = t.path().join("job");

        // Mutate every SHA-256 verification field in grt_app_manifest.json and grt_final_path.json,
        // and reformat project_versions/index.json with extra whitespace so its raw bytes change.
        let mut app = read_json(&root, "metadata/grt_app_manifest.json")?;
        app["final_path_sha256"] = serde_json::json!("0".repeat(64));
        app["q4_artifact_sha256"] = serde_json::json!("0".repeat(64));
        app["backbone_entry"]["sha256"] = serde_json::json!("0".repeat(64));
        app["backbone_comparison"]["sha256"] = serde_json::json!("0".repeat(64));
        if let Some(pd) = app
            .get_mut("project_delivery")
            .and_then(serde_json::Value::as_object_mut)
        {
            pd.insert("sha256".into(), serde_json::json!("0".repeat(64)));
        }
        fs::write(
            root.join("metadata/grt_app_manifest.json"),
            serde_json::to_vec_pretty(&app)?,
        )?;

        let mut path = read_json(&root, "metadata/grt_final_path.json")?;
        for chr in path["chromosomes"].as_array_mut().unwrap() {
            chr.as_object_mut().unwrap().remove("q4_sha256");
        }
        fs::write(
            root.join("metadata/grt_final_path.json"),
            serde_json::to_vec_pretty(&path)?,
        )?;

        let index_path = root.join("project_versions/index.json");
        if index_path.is_file() {
            let index = read_json(&root, "project_versions/index.json")?;
            fs::write(&index_path, serde_json::to_vec_pretty(&index)?)?;
        }

        validate_grt_delivery_package_with_progress_and_cancel(
            &root,
            &mut |_, _| {},
            &mut || false,
        )
        .with_context(|| format!("hash-only mutations should pass for {mode} delivery"))?;
    }
    Ok(())
}

#[test]
fn base_matches_v2_accepts_schema_7_backbone_admission_and_rejects_mismatches() -> Result<()> {
    let conn = rusqlite::Connection::open_in_memory()?;
    conn.execute_batch(
        "CREATE TABLE project (id INTEGER PRIMARY KEY);
         CREATE TABLE grt_package (id INTEGER PRIMARY KEY, final_path_json TEXT NOT NULL, schema_version TEXT NOT NULL);
         INSERT INTO project (id) VALUES (1);",
    )?;

    let baseline = serde_json::json!({
        "final_path_sha256": "a".repeat(64),
        "assembly_sha256": "b".repeat(64),
    });
    let admission = serde_json::json!({
        "backbone_mode": "user_supplied",
        "reference_mode": "self_backbone",
        "backbone_entry": {"relpath": "metadata/backbone_entry.json", "sha256": "c".repeat(64)},
        "policy": "user_backbone_structural_n100_v1",
    });
    let saved_v7 = serde_json::json!({
        "schema": "cgat.refined-final-path",
        "baseline": baseline,
        "backbone_admission": admission,
        "chromosomes": [],
    });
    conn.execute(
        "INSERT INTO grt_package (id, final_path_json, schema_version) VALUES (1, ?1, '7')",
        [serde_json::to_string(&saved_v7)?],
    )?;

    let app_base_v7 = serde_json::json!({
        "backbone_mode": "user_supplied",
        "reference_mode": "self_backbone",
        "backbone_entry": {"relpath": "metadata/backbone_entry.json"},
        "chromosomes": [],
    });
    let valid_v7_descriptor = serde_json::json!({
        "baseline": {
            "final_path_sha256": "a".repeat(64),
            "assembly_sha256": "b".repeat(64),
        },
        "origin": {
            "mode": "C",
            "backbone_mode": "user_supplied",
            "reference_mode": "self_backbone",
            "backbone_entry": {"relpath": "metadata/backbone_entry.json"},
        },
    });
    auto_patch::base_matches_v2(&conn, 1, &valid_v7_descriptor, &app_base_v7)
        .context("valid v2 patch on Schema 7 user-backbone project should match")?;

    // Mismatched reference_mode, backbone_entry, or Mode A origin must be rejected.
    for (label, bad_origin) in [
        (
            "wrong_reference_mode",
            serde_json::json!({
                "mode": "B",
                "backbone_mode": "user_supplied",
                "reference_mode": "external",
                "backbone_entry": {"relpath": "metadata/backbone_entry.json"},
            }),
        ),
        (
            "wrong_backbone_entry",
            serde_json::json!({
                "mode": "C",
                "backbone_mode": "user_supplied",
                "reference_mode": "self_backbone",
                "backbone_entry": {"relpath": "metadata/other_entry.json"},
            }),
        ),
        (
            "missing_backbone_entry",
            serde_json::json!({
                "mode": "C",
                "backbone_mode": "user_supplied",
                "reference_mode": "self_backbone",
            }),
        ),
        (
            "mode_a_origin",
            serde_json::json!({
                "mode": "A",
                "backbone_mode": "reference_guided",
                "reference_mode": "reference_guided",
            }),
        ),
    ] {
        let mut desc = valid_v7_descriptor.clone();
        desc["origin"] = bad_origin;
        let err = auto_patch::base_matches_v2(&conn, 1, &desc, &app_base_v7)
            .expect_err(&format!("expected rejection for {label}"));
        assert!(
            format!("{err:#}").contains("user-backbone origin does not match"),
            "{label}: unexpected error: {err:#}"
        );
    }

    // Schema 6 (top-level origin fields, no backbone_admission) still matches and rejects mismatches.
    conn.execute(
        "UPDATE grt_package SET final_path_json = ?1, schema_version = '6' WHERE id = 1",
        [serde_json::to_string(&app_base_v7)?],
    )?;
    auto_patch::base_matches_v2(&conn, 1, &valid_v7_descriptor, &app_base_v7)
        .context("valid v2 patch on Schema 6 user-backbone project should match")?;
    let mut wrong_v6 = valid_v7_descriptor.clone();
    wrong_v6["origin"]["reference_mode"] = serde_json::json!("external");
    assert!(auto_patch::base_matches_v2(&conn, 1, &wrong_v6, &app_base_v7).is_err());

    // Schema 5 Mode A rejects Mode B/C origin and accepts Mode A origin.
    let saved_v5 = serde_json::json!({
        "schema": "cgat.refined-final-path",
        "baseline": baseline,
        "chromosomes": [],
    });
    let app_base_v5 = serde_json::json!({"chromosomes": []});
    conn.execute(
        "UPDATE grt_package SET final_path_json = ?1, schema_version = '5' WHERE id = 1",
        [serde_json::to_string(&saved_v5)?],
    )?;
    assert!(auto_patch::base_matches_v2(&conn, 1, &valid_v7_descriptor, &app_base_v5).is_err());
    let mut mode_a_desc = valid_v7_descriptor.clone();
    mode_a_desc["origin"] = serde_json::json!({
        "mode": "A",
        "backbone_mode": "reference_guided",
        "reference_mode": "reference_guided",
    });
    auto_patch::base_matches_v2(&conn, 1, &mode_a_desc, &app_base_v5)
        .context("valid Mode A v2 patch on Schema 5 project should match")?;
    Ok(())
}
