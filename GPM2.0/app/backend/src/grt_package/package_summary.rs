//! Compact Home projection. Do not load candidate proofs, paths, or sequence blobs.
use super::{GrtLockedRecipe, backbone_entry};
use crate::refinement_election::missing_applied_objects;
use crate::refinement_policy::{DEFAULT_POLICY_ID, policy_order};
use anyhow::Result;
use rusqlite::Connection;
use serde_json::{Value, json};

pub(crate) fn load(
    conn: &Connection,
    mode: &str,
    recipe: Option<&GrtLockedRecipe>,
    project: Option<i64>,
) -> Result<Value> {
    let backbone = if recipe.is_some() {
        backbone_entry::load_with_connection(conn)?
    } else {
        None
    };
    let kind = match (mode, recipe) {
        ("full", _) => "full",
        ("light" | "no_fasta", _) => "light",
        (_, Some(recipe)) => {
            // Older imports may have only source locators: classify what the DB
            // records as delivered, independently of files being moved/offline.
            let available = match backbone
                .as_ref()
                .and_then(|b| b["fasta_available"].as_bool())
            {
                Some(value) => value,
                None => conn.query_row(
                    "SELECT COUNT(*) > 0 AND COUNT(*) = COUNT(NULLIF(l.fasta_path,''))
                    FROM dataset d JOIN source_seq s ON s.dataset_id=d.id
                    LEFT JOIN source_seq_locator l ON l.source_seq_id=s.id WHERE d.name=?1",
                    [&recipe.primary_dataset],
                    |r| r.get(0),
                )?,
            };
            if available { "full" } else { "light" }
        }
        _ => "legacy",
    };
    let entry = backbone.as_ref().map(|b| &b["entry"]);
    let (entry_mode, code, reference, lgz) =
        match entry.filter(|e| e["backbone_mode"] == "user_supplied") {
            Some(e) if e["entry_mode"] == "C" => (
                "backbone_direct",
                Some("C"),
                e["reference_mode"].as_str(),
                false,
            ),
            Some(e) if e["entry_mode"] == "B" => (
                "backbone_lgz",
                Some("B"),
                e["reference_mode"].as_str(),
                true,
            ),
            _ if recipe.is_some() || kind != "legacy" => {
                ("reference_lgz", Some("A"), Some("reference"), true)
            }
            _ => ("manual", None, None, false),
        };
    let donors = match code {
        Some("B") => entry
            .and_then(|e| e["donor_datasets"].as_array())
            .map(Vec::len),
        Some("C") => Some(0),
        _ => None,
    };
    let masks = entry
        .and_then(|e| e["records"].as_array())
        .and_then(|rows| {
            rows.iter().try_fold(0u64, |sum, r| {
                let masks = &r["short_masks"];
                sum.checked_add(
                    masks
                        .as_u64()
                        .or_else(|| masks.as_array().map(|v| v.len() as u64))?,
                )
            })
        });
    let (mut gap, mut tel, mut manual, mut missing) = (false, false, false, 0);
    if let Some(project) = project {
        // Project-specific legacy Gap versions, plus the tools exposed by active
        // unified auto scopes (including disabled masks and zero-candidate versions).
        let mut stmt = conn.prepare("WITH active AS (
            SELECT scope_id,generation FROM project_ref_scope WHERE project_id=?1 AND active=1 AND scope_id='auto'
        ) SELECT m.family,m.tool FROM active a JOIN project_ref_mask m USING(scope_id) WHERE m.project_id=?1
          UNION SELECT c.family,c.tool FROM active a JOIN ref_candidate c USING(generation)
          UNION SELECT 'gap',tool FROM project_auto_version WHERE project_id=?1
          UNION SELECT 'gap',tool FROM grt_auto_refinement_effect WHERE package_id=1")?;
        let mut rows = stmt.query([project])?;
        while let Some(r) = rows.next()? {
            let family: String = r.get(0)?;
            let tool: String = r.get(1)?;
            match family.as_str() {
                "gap" => gap |= policy_order("gap", DEFAULT_POLICY_ID)?.contains(&tool),
                "tel" => tel |= policy_order("tel", DEFAULT_POLICY_ID)?.contains(&tool),
                _ => (),
            }
        }
        manual = conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM project_refinement_import WHERE project_id=?1)
            OR EXISTS(SELECT 1 FROM project_ref_scope s JOIN ref_generation g USING(generation)
                      WHERE s.project_id=?1 AND g.kind='manual')",
            [project],
            |r| r.get(0),
        )?;
        missing = missing_applied_objects(conn, project)?.len();
    }
    Ok(
        json!({"packageKind":kind, "entryMode":entry_mode, "referenceMode":reference, "lgzExecuted":lgz,
        "entryModeCode":code, "q0Constructed":code == Some("A"), "donorDatasetCount":donors,
        "comparisonLabel":entry.and_then(|e|e["comparison"]["label"].as_str()), "shortMaskCount":masks,
        "readsQcEnabled":recipe.is_some_and(|r|r.reads_qc_enabled),
        "refinement":{"hasAuto":gap || tel,"hasGapAuto":gap,"hasTelAuto":tel,"hasManual":manual,
            "needsSequenceHydration":missing != 0,"missingSequenceCount":missing}}),
    )
}

#[cfg(test)]
mod tests {
    use crate::{
        db::open_workspace_db, project_initializer::list_initializer_options,
        refinement_election::list_project_refinement_scopes,
    };
    use anyhow::Result;
    use rusqlite::{Connection, params};
    use serde_json::{Value, json};
    use tempfile::{TempDir, tempdir};

    struct Workspace(TempDir, Connection);
    impl Workspace {
        fn new() -> Result<Self> {
            let dir = tempdir()?;
            let conn = open_workspace_db(&dir.path().join("project.sqlite"))?;
            Ok(Self(dir, conn))
        }
        fn summary(&self) -> Result<Value> {
            Ok(list_initializer_options(&self.0.path().join("project.sqlite"))?.package_summary)
        }
        fn server(&self, mode: &str, version: &str, qc: bool) -> Result<()> {
            self.1.execute(
                "INSERT OR REPLACE INTO workspace_package_metadata(id,package_mode) VALUES(1,?1)",
                [mode],
            )?;
            self.1.execute("INSERT INTO grt_package(id,workflow,schema_version,final_path_schema_version,recipe_id,primary_dataset,support_datasets_json,reads_qc_enabled,donor_set_id,tel_donor_set_id,q0_relpath,final_q_relpath,q0_artifact_sha256,q4_artifact_sha256,final_path_json) VALUES(1,'lgz',?1,'1','recipe','primary','[]',?2,'','','','','','','{}')",params![version,qc])?;
            Ok(())
        }
        fn project(&self) -> Result<()> {
            self.1.execute_batch("INSERT INTO dataset(id,name,assembler,fasta_path,fai_path) VALUES(1,'primary','a','','');
                INSERT INTO reference_genome(id,name,species_name,assembly_label,fasta_path,fai_path) VALUES(1,'r','s','a','','');
                INSERT INTO project(id,name,version,reference_genome_id,primary_dataset_id,created_at) VALUES(1,'p',1,1,1,'today');")?;
            Ok(())
        }
        fn backbone(&self, entry: &str, reference: &str, available: bool) -> Result<Value> {
            self.server("fast", "6", false)?;
            self.1.execute("INSERT INTO grt_backbone_axes(package_id,backbone_json) VALUES(1,?1)",
                [json!({"entry":{"backbone_mode":"user_supplied","entry_mode":entry,"reference_mode":reference, "donor_datasets":if entry=="B" {json!(["d"])} else {json!([])}, "records":[{"short_masks":[[0,4]]},{"short_masks":2}], "comparison":{"label":"axis"}},"fasta_available":available}).to_string()])?;
            self.summary()
        }
    }
    fn none() -> Value {
        json!({"hasAuto":false,"hasGapAuto":false,"hasTelAuto":false,"hasManual":false,"needsSequenceHydration":false,"missingSequenceCount":0})
    }

    #[test]
    fn package_summary_a_full_lgz_only() -> Result<()> {
        let ws = Workspace::new()?;
        ws.server("full", "5", true)?;
        assert_eq!(
            ws.summary()?,
            json!({"packageKind":"full","entryMode":"reference_lgz","entryModeCode":"A","donorDatasetCount":null,"shortMaskCount":null,"comparisonLabel":null,"q0Constructed":true,"referenceMode":"reference","lgzExecuted":true,"readsQcEnabled":true,"refinement":none()})
        );
        Ok(())
    }
    #[test]
    fn package_summary_a_light_gap_tel_and_hydration() -> Result<()> {
        let ws = Workspace::new()?;
        ws.server("no_fasta", "5", false)?;
        ws.project()?;
        let g = "a".repeat(64);
        let sha = "b".repeat(64);
        ws.1.execute("INSERT INTO ref_generation(generation,kind,policy,descriptor_json,origin_json) VALUES(?1,'auto','locus-priority-v2','{}','{}')",[&g])?;
        ws.1.execute("INSERT INTO project_ref_scope(project_id,scope_id,generation,active) VALUES(1,'auto',?1,1)",[&g])?;
        for family in ["gap", "tel"] {
            ws.1.execute("INSERT INTO ref_candidate(generation,candidate_id,family,tool,version_sha,locus_key,chr,op,status,proof_json,source_sha) VALUES(?1,?2,?2,'degap',?2,'locus','chr','append','extended','{}',?3)",params![g,family,sha])?;
            ws.1.execute("INSERT INTO project_ref_slot(project_id,physical_slot,owner_scope,generation,candidate_id,mode,preimage_json,postimage_json,revision) VALUES(1,?1,'auto',?2,?3,'priority','[]','[]',0)",params![format!("{family}:locus"),g,family])?;
        }
        for hydrated in [false, true] {
            if hydrated {
                ws.1.execute(
                    "INSERT INTO project_auto_version_object(sha256,content) VALUES(?1,x'01')",
                    [&sha],
                )?;
                ws.1.execute(
                    "INSERT INTO project_ref_hydrated(project_id,object_sha) VALUES(1,?1)",
                    [&sha],
                )?;
            }
            let s = ws.summary()?;
            let scopes = list_project_refinement_scopes(ws.0.path(), 1)?;
            assert_eq!(s["packageKind"], "light");
            assert_eq!(
                s["refinement"],
                json!({"hasAuto":true,"hasGapAuto":true,"hasTelAuto":true,"hasManual":false,"needsSequenceHydration":!hydrated,"missingSequenceCount":if hydrated {0} else {1}})
            );
            assert_eq!(scopes["hydration"]["patchBytesAvailable"], hydrated);
            assert_eq!(
                s["refinement"]["missingSequenceCount"],
                scopes["hydration"]["missingSequenceObjects"]
                    .as_array()
                    .unwrap()
                    .len()
            );
        }
        Ok(())
    }
    #[test]
    fn package_summary_older_server_package_uses_sqlite_locators_and_effects() -> Result<()> {
        let ws = Workspace::new()?;
        ws.server("fast", "5", false)?;
        ws.project()?;
        ws.1.execute_batch("INSERT INTO source_seq(id,dataset_id,seq_name,seq_order,length) VALUES(1,1,'s',0,1);
            INSERT INTO grt_auto_refinement_effect(package_id,tool,effect_json) VALUES(1,'quartet','{}');")?;
        let light = ws.summary()?;
        assert_eq!(light["packageKind"], "light");
        assert_eq!(light["refinement"]["hasGapAuto"], true);
        assert_eq!(light["refinement"]["hasTelAuto"], false);
        ws.1.execute(
            "INSERT INTO source_seq_locator(source_seq_id,fasta_path) VALUES(1,'archived.fa')",
            [],
        )?;
        assert_eq!(ws.summary()?["packageKind"], "full");
        Ok(())
    }

    #[test]
    fn package_summary_b_backbone_lgz() -> Result<()> {
        let s = Workspace::new()?.backbone("B", "external", true)?;
        assert_eq!(
            s,
            json!({"packageKind":"full","entryMode":"backbone_lgz","entryModeCode":"B","donorDatasetCount":1,"shortMaskCount":3,"comparisonLabel":"axis","q0Constructed":false,"referenceMode":"external","lgzExecuted":true,"readsQcEnabled":false,"refinement":none()})
        );
        Ok(())
    }
    #[test]
    fn package_summary_c_direct() -> Result<()> {
        let s = Workspace::new()?.backbone("C", "self_backbone", false)?;
        assert_eq!(
            s,
            json!({"packageKind":"light","entryMode":"backbone_direct","entryModeCode":"C","donorDatasetCount":0,"shortMaskCount":3,"comparisonLabel":"axis","q0Constructed":false,"referenceMode":"self_backbone","lgzExecuted":false,"readsQcEnabled":false,"refinement":none()})
        );
        Ok(())
    }
    #[test]
    fn package_summary_legacy_manual() -> Result<()> {
        let ws = Workspace::new()?;
        let empty = ws.summary()?;
        assert_eq!(
            empty,
            json!({"packageKind":"legacy","entryMode":"manual","entryModeCode":null,"donorDatasetCount":null,"shortMaskCount":null,"comparisonLabel":null,"q0Constructed":false,"referenceMode":null,"lgzExecuted":false,"readsQcEnabled":false,"refinement":none()})
        );
        ws.project()?;
        ws.1.execute("INSERT INTO project_refinement_import(project_id,result_sha256,batch_sha256,report_json) VALUES(1,'result','batch','{}')",[])?;
        let mut manual = empty;
        manual["refinement"]["hasManual"] = json!(true);
        assert_eq!(ws.summary()?, manual);
        Ok(())
    }
}
