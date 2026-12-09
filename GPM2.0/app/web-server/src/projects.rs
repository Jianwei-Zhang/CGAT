use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use anyhow::{Context, Result, anyhow, bail};
use serde::{Deserialize, Serialize};
use serde_json::json;
use uuid::Uuid;

use crate::fs_browse::{expand_tilde, inspect_server_workspace};
use crate::pipeline::{PipelinePreviewResponse, RawPipelineRequest, build_pipeline_spec};
use crate::scheduler::adapters::render_job_script;
use crate::scheduler::jobs::JobManager;
use crate::scheduler::{JobRecord, SchedulerKind, SchedulerProfile};

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ProjectGroup {
    pub id: String,
    pub name: String,
    #[serde(default)]
    pub parent_id: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ProjectJobConfig {
    #[serde(default)]
    pub profile_id: String,
    #[serde(default)]
    pub queue: String,
    #[serde(default)]
    pub cpus: Option<u32>,
    #[serde(default)]
    pub memory_gb: Option<u32>,
    #[serde(default)]
    pub walltime: Option<String>,
    #[serde(default = "default_gap_tools")]
    pub gap_tools: Vec<String>,
    #[serde(default = "default_tel_tools")]
    pub telomere_tools: Vec<String>,
    #[serde(default)]
    pub extra_args: String,
    #[serde(default)]
    pub custom_submit_cmd: String,
}

fn default_gap_tools() -> Vec<String> {
    vec!["degap".to_string()]
}

fn default_tel_tools() -> Vec<String> {
    vec!["degap".to_string()]
}

impl Default for ProjectJobConfig {
    fn default() -> Self {
        Self {
            profile_id: String::new(),
            queue: String::new(),
            cpus: None,
            memory_gb: None,
            walltime: None,
            gap_tools: default_gap_tools(),
            telomere_tools: default_tel_tools(),
            extra_args: String::new(),
            custom_submit_cmd: String::new(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HpcProject {
    pub id: String,
    pub name: String,
    #[serde(default)]
    pub group_id: String,
    /// "new" (managed under ~/.cgat/projects/<id>) | "existing" (linked existing cluster workspace)
    #[serde(default = "default_origin")]
    pub origin: String,
    /// "A" (ref + denovo + optional reads) | "B" (backbone + denovo + optional reads) | "C" (backbone + reads)
    #[serde(default = "default_mode")]
    pub mode: String,
    pub project_dir: String,
    pub raw_data_dir: String,
    pub run_dir: String,
    #[serde(default = "default_staging_mode")]
    pub input_staging_mode: String,
    #[serde(default)]
    pub reference_fasta: String,
    #[serde(default)]
    pub backbone_fasta: String,
    #[serde(default)]
    pub denovo_assemblies: Vec<String>,
    #[serde(default)]
    pub hifi_reads: Vec<String>,
    #[serde(default)]
    pub ont_reads: Vec<String>,
    #[serde(default)]
    pub cen_fasta: String,
    #[serde(default)]
    pub job_config: ProjectJobConfig,
    pub created_at: String,
    pub updated_at: String,
}

fn default_origin() -> String {
    "new".to_string()
}

fn default_mode() -> String {
    "A".to_string()
}

fn default_staging_mode() -> String {
    "symlink".to_string()
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase")]
struct CatalogFile {
    #[serde(default = "catalog_version")]
    version: u32,
    #[serde(default)]
    groups: Vec<ProjectGroup>,
    #[serde(default)]
    projects: Vec<HpcProject>,
}

fn catalog_version() -> u32 {
    1
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CreateProjectRequest {
    pub name: String,
    #[serde(default)]
    pub group_id: String,
    #[serde(default = "default_origin")]
    pub origin: String,
    #[serde(default = "default_mode")]
    pub mode: String,
    /// Required when origin == "existing"
    #[serde(default)]
    pub existing_path: String,
    #[serde(default = "default_staging_mode")]
    pub input_staging_mode: String,
}

#[derive(Debug, Deserialize, Default)]
#[serde(rename_all = "camelCase")]
pub struct UpdateProjectRequest {
    pub name: Option<String>,
    pub group_id: Option<String>,
    pub mode: Option<String>,
    pub input_staging_mode: Option<String>,
    pub reference_fasta: Option<String>,
    pub backbone_fasta: Option<String>,
    pub denovo_assemblies: Option<Vec<String>>,
    pub hifi_reads: Option<Vec<String>>,
    pub ont_reads: Option<Vec<String>>,
    pub cen_fasta: Option<String>,
    pub job_config: Option<ProjectJobConfig>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct UpsertGroupRequest {
    #[serde(default)]
    pub id: String,
    pub name: String,
    #[serde(default)]
    pub parent_id: String,
}

#[derive(Debug, Deserialize, Default)]
#[serde(rename_all = "camelCase")]
pub struct ProjectSubmitRequest {
    #[serde(default)]
    pub job_config: Option<ProjectJobConfig>,
    #[serde(default)]
    pub confirm_move: bool,
    #[serde(default)]
    pub cancel_existing_and_resubmit: bool,
    #[serde(default)]
    pub script_override: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ProjectCatalogSnapshot {
    pub groups: Vec<ProjectGroup>,
    pub projects: Vec<HpcProject>,
    pub active_job_by_project_id: HashMap<String, JobRecord>,
    pub latest_job_by_project_id: HashMap<String, JobRecord>,
    pub workspace_ready_by_project_id: HashMap<String, WorkspaceReadyInfo>,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkspaceReadyInfo {
    pub can_open_assembly: bool,
    pub suggested_open_path: Option<String>,
    pub kind: String,
    pub summary: String,
    pub is_cgat_out: bool,
    pub delivery_count: usize,
    pub final_fasta_count: usize,
    pub has_report_html: bool,
}

#[derive(Clone)]
pub struct ProjectStore {
    catalog_path: PathBuf,
    projects_root: PathBuf,
    lock: Arc<Mutex<()>>,
}

impl ProjectStore {
    pub fn open(cgat_home: &Path) -> Result<Self> {
        let projects_root = cgat_home.join("projects");
        fs::create_dir_all(&projects_root)?;
        let catalog_path = cgat_home.join("projects.json");
        let store = Self {
            catalog_path,
            projects_root,
            lock: Arc::new(Mutex::new(())),
        };
        store.ensure_initialized()?;
        Ok(store)
    }

    fn ensure_initialized(&self) -> Result<()> {
        let _guard = self.lock.lock().expect("project store lock poisoned");
        if !self.catalog_path.is_file() {
            let initial = CatalogFile {
                version: 1,
                groups: vec![
                    ProjectGroup {
                        id: "plant".into(),
                        name: "植物组".into(),
                        parent_id: String::new(),
                    },
                    ProjectGroup {
                        id: "animal".into(),
                        name: "动物组".into(),
                        parent_id: String::new(),
                    },
                ],
                projects: vec![],
            };
            write_catalog_atomic(&self.catalog_path, &initial)?;
        }
        Ok(())
    }

    fn read_unlocked(&self) -> Result<CatalogFile> {
        if !self.catalog_path.is_file() {
            return Ok(CatalogFile {
                version: 1,
                groups: vec![],
                projects: vec![],
            });
        }
        let raw = fs::read_to_string(&self.catalog_path)
            .with_context(|| format!("failed to read {}", self.catalog_path.display()))?;
        let parsed: CatalogFile = serde_json::from_str(&raw)
            .with_context(|| format!("invalid JSON in {}", self.catalog_path.display()))?;
        Ok(parsed)
    }

    pub fn snapshot(&self, jobs: &JobManager) -> Result<ProjectCatalogSnapshot> {
        let mut catalog = {
            let _guard = self.lock.lock().expect("project store lock poisoned");
            self.read_unlocked()?
        };
        let mut hydrated_any = false;
        for project in &mut catalog.projects {
            if project.origin == "existing"
                && project.reference_fasta.is_empty()
                && project.backbone_fasta.is_empty()
                && project.denovo_assemblies.is_empty()
                && project.hifi_reads.is_empty()
                && project.ont_reads.is_empty()
            {
                let discovered = discover_cgat_out_inputs(Path::new(&project.run_dir));
                if discovered.has_any() {
                    if let Some(m) = discovered.inferred_mode {
                        project.mode = m;
                    }
                    project.reference_fasta = discovered.reference_fasta;
                    project.backbone_fasta = discovered.backbone_fasta;
                    project.denovo_assemblies = discovered.denovo_assemblies;
                    project.hifi_reads = discovered.hifi_reads;
                    project.ont_reads = discovered.ont_reads;
                    let _ = write_project_manifest(project);
                    hydrated_any = true;
                }
            }
        }
        if hydrated_any {
            let _guard = self.lock.lock().expect("project store lock poisoned");
            let _ = write_catalog_atomic(&self.catalog_path, &catalog);
        }
        let all_jobs = jobs.list_jobs(500).unwrap_or_default();
        let mut active_by_project: HashMap<String, JobRecord> = HashMap::new();
        let mut latest_by_project: HashMap<String, JobRecord> = HashMap::new();
        for job in all_jobs {
            let Some(pid) = job
                .metadata
                .get("projectId")
                .and_then(|v| v.as_str())
                .map(str::trim)
                .filter(|s| !s.is_empty())
            else {
                continue;
            };
            latest_by_project
                .entry(pid.to_string())
                .or_insert_with(|| job.clone());
            if !job.state.is_terminal() {
                active_by_project
                    .entry(pid.to_string())
                    .or_insert(job);
            }
        }

        let mut workspace_ready = HashMap::new();
        for project in &catalog.projects {
            let run_path = Path::new(&project.run_dir);
            if run_path.exists()
                && let Ok(inspected) = inspect_server_workspace(run_path)
            {
                let can_open = inspected.suggested_open_path.is_some()
                    && inspected.kind != "plain_directory";
                let effective_dir = Path::new(&inspected.path);
                let has_report_html = effective_dir.join("06_report").join("report.html").is_file();
                let is_cgat_out = inspected.has_run_all
                    || effective_dir.join(".runtime").join("workspace.json").is_file()
                    || effective_dir.join("01_inputs").is_dir()
                    || effective_dir.join("07_delivery").is_dir();
                workspace_ready.insert(
                    project.id.clone(),
                    WorkspaceReadyInfo {
                        can_open_assembly: can_open,
                        suggested_open_path: inspected.suggested_open_path,
                        kind: inspected.kind,
                        summary: inspected.summary,
                        is_cgat_out,
                        delivery_count: inspected.delivery_archives.len(),
                        final_fasta_count: inspected.final_fastas.len(),
                        has_report_html,
                    },
                );
            }
        }

        Ok(ProjectCatalogSnapshot {
            groups: catalog.groups,
            projects: catalog.projects,
            active_job_by_project_id: active_by_project,
            latest_job_by_project_id: latest_by_project,
            workspace_ready_by_project_id: workspace_ready,
        })
    }

    pub fn get_project(&self, id: &str) -> Result<Option<HpcProject>> {
        let _guard = self.lock.lock().expect("project store lock poisoned");
        let catalog = self.read_unlocked()?;
        Ok(catalog.projects.into_iter().find(|p| p.id == id))
    }

    pub fn upsert_group(&self, req: UpsertGroupRequest) -> Result<ProjectGroup> {
        let name = req.name.trim().to_string();
        if name.is_empty() || name.chars().count() > 80 {
            bail!("分库名称不能为空且不超过 80 个字符");
        }
        let _guard = self.lock.lock().expect("project store lock poisoned");
        let mut catalog = self.read_unlocked()?;
        let parent_id = req.parent_id.trim().to_string();
        if !parent_id.is_empty() && !catalog.groups.iter().any(|g| g.id == parent_id) {
            bail!("指定的上级分库不存在: {parent_id}");
        }
        let id = req.id.trim().to_string();
        if !id.is_empty() {
            if id == parent_id {
                bail!("不能将分库移动到自身下面");
            }
            if let Some(existing) = catalog.groups.iter_mut().find(|g| g.id == id) {
                existing.name = name;
                existing.parent_id = parent_id;
                let updated = existing.clone();
                write_catalog_atomic(&self.catalog_path, &catalog)?;
                return Ok(updated);
            }
        }
        if catalog
            .groups
            .iter()
            .any(|g| g.parent_id == parent_id && g.name == name)
        {
            bail!("同级目录下已存在名为「{name}」的分库");
        }
        let group = ProjectGroup {
            id: format!("grp-{}", &Uuid::new_v4().to_string()[..8]),
            name,
            parent_id,
        };
        catalog.groups.push(group.clone());
        write_catalog_atomic(&self.catalog_path, &catalog)?;
        Ok(group)
    }

    pub fn delete_group(&self, id: &str) -> Result<()> {
        let _guard = self.lock.lock().expect("project store lock poisoned");
        let mut catalog = self.read_unlocked()?;
        let mut to_remove = HashSet::new();
        to_remove.insert(id.to_string());
        loop {
            let before = to_remove.len();
            for g in &catalog.groups {
                if to_remove.contains(&g.parent_id) {
                    to_remove.insert(g.id.clone());
                }
            }
            if to_remove.len() == before {
                break;
            }
        }
        catalog.groups.retain(|g| !to_remove.contains(&g.id));
        for p in &mut catalog.projects {
            if to_remove.contains(&p.group_id) {
                p.group_id.clear();
            }
        }
        write_catalog_atomic(&self.catalog_path, &catalog)?;
        Ok(())
    }

    pub fn create_project(&self, req: CreateProjectRequest) -> Result<HpcProject> {
        let origin = normalize_origin(&req.origin)?;
        let mode = normalize_mode(&req.mode)?;
        let staging_mode = normalize_staging(&req.input_staging_mode)?;

        let existing_expanded = if origin == "existing" {
            let trimmed = req.existing_path.trim();
            if trimmed.is_empty() {
                bail!("添加已有项目时请选择服务器上的已有项目路径");
            }
            let p = expand_tilde(trimmed);
            if !p.exists() {
                bail!("所选已有项目路径不存在: {}", p.display());
            }
            Some(resolve_existing_project_path(&p))
        } else {
            None
        };

        let mut name = req.name.trim().to_string();
        if name.is_empty()
            && let Some(ref p) = existing_expanded
        {
            let raw_name = p
                .file_name()
                .and_then(|n| n.to_str())
                .unwrap_or("existing_project");
            // If user pointed into `.../SomeSpecies/cgat-out`, use parent folder name `SomeSpecies`.
            if raw_name.eq_ignore_ascii_case("cgat-out")
                && let Some(parent_name) = p.parent().and_then(|d| d.file_name()).and_then(|n| n.to_str())
            {
                name = parent_name.to_string();
            } else {
                name = raw_name
                    .trim_end_matches(".tar.gz")
                    .trim_end_matches(".tgz")
                    .trim_end_matches(".zip")
                    .to_string();
            }
        }
        if name.is_empty() {
            bail!("请输入项目名称");
        }

        let _guard = self.lock.lock().expect("project store lock poisoned");
        let mut catalog = self.read_unlocked()?;
        let group_id = req.group_id.trim().to_string();
        if !group_id.is_empty() && !catalog.groups.iter().any(|g| g.id == group_id) {
            bail!("指定的分库不存在: {group_id}");
        }

        let slug = sanitize_slug(&name);
        let id = format!("{slug}-{}", &Uuid::new_v4().to_string()[..6]);
        let project_dir = self.projects_root.join(&id);
        let raw_data_dir = project_dir.join("raw_data");
        let run_dir = existing_expanded
            .clone()
            .unwrap_or_else(|| project_dir.join("run"));

        fs::create_dir_all(&project_dir)?;
        fs::create_dir_all(&raw_data_dir)?;
        if origin == "new" {
            fs::create_dir_all(&run_dir)?;
        }

        let discovered = if origin == "existing" {
            discover_cgat_out_inputs(&run_dir)
        } else {
            DiscoveredCgatOutInputs::default()
        };
        let final_mode = if origin == "existing" {
            discovered.inferred_mode.unwrap_or(mode)
        } else {
            mode
        };

        let now = chrono::Utc::now().to_rfc3339();
        let project = HpcProject {
            id: id.clone(),
            name,
            group_id,
            origin,
            mode: final_mode,
            project_dir: project_dir.to_string_lossy().into_owned(),
            raw_data_dir: raw_data_dir.to_string_lossy().into_owned(),
            run_dir: run_dir.to_string_lossy().into_owned(),
            input_staging_mode: staging_mode,
            reference_fasta: discovered.reference_fasta,
            backbone_fasta: discovered.backbone_fasta,
            denovo_assemblies: discovered.denovo_assemblies,
            hifi_reads: discovered.hifi_reads,
            ont_reads: discovered.ont_reads,
            cen_fasta: String::new(),
            job_config: ProjectJobConfig::default(),
            created_at: now.clone(),
            updated_at: now,
        };

        write_project_manifest(&project)?;
        catalog.projects.insert(0, project.clone());
        write_catalog_atomic(&self.catalog_path, &catalog)?;
        Ok(project)
    }

    pub fn update_project(&self, id: &str, req: UpdateProjectRequest) -> Result<HpcProject> {
        let _guard = self.lock.lock().expect("project store lock poisoned");
        let mut catalog = self.read_unlocked()?;
        if let Some(ref gid) = req.group_id {
            let trimmed = gid.trim();
            if !trimmed.is_empty() && !catalog.groups.iter().any(|g| g.id == trimmed) {
                bail!("目标分库不存在: {trimmed}");
            }
        }
        let Some(project) = catalog.projects.iter_mut().find(|p| p.id == id) else {
            bail!("项目不存在: {id}");
        };
        if let Some(name) = req.name {
            let t = name.trim();
            if t.is_empty() {
                bail!("项目名称不能为空");
            }
            project.name = t.to_string();
        }
        if let Some(gid) = req.group_id {
            project.group_id = gid.trim().to_string();
        }
        if let Some(mode) = req.mode {
            project.mode = normalize_mode(&mode)?;
        }
        if let Some(st) = req.input_staging_mode {
            project.input_staging_mode = normalize_staging(&st)?;
        }
        if let Some(r) = req.reference_fasta {
            project.reference_fasta = r.trim().to_string();
        }
        if let Some(b) = req.backbone_fasta {
            project.backbone_fasta = b.trim().to_string();
        }
        if let Some(d) = req.denovo_assemblies {
            project.denovo_assemblies = dedup_clean(d);
        }
        if let Some(h) = req.hifi_reads {
            project.hifi_reads = dedup_clean(h);
        }
        if let Some(o) = req.ont_reads {
            project.ont_reads = dedup_clean(o);
        }
        if let Some(c) = req.cen_fasta {
            project.cen_fasta = c.trim().to_string();
        }
        if let Some(jc) = req.job_config {
            project.job_config = jc;
        }
        project.updated_at = chrono::Utc::now().to_rfc3339();
        let updated = project.clone();
        write_project_manifest(&updated)?;
        write_catalog_atomic(&self.catalog_path, &catalog)?;
        Ok(updated)
    }

    pub fn delete_project(&self, id: &str, delete_files: bool) -> Result<()> {
        let _guard = self.lock.lock().expect("project store lock poisoned");
        let mut catalog = self.read_unlocked()?;
        let removed = catalog
            .projects
            .iter()
            .find(|p| p.id == id)
            .cloned()
            .ok_or_else(|| anyhow!("项目不存在: {id}"))?;
        catalog.projects.retain(|p| p.id != id);
        write_catalog_atomic(&self.catalog_path, &catalog)?;
        if delete_files && removed.origin == "new" {
            let pdir = PathBuf::from(&removed.project_dir);
            if pdir.starts_with(&self.projects_root) && pdir.is_dir() {
                let _ = fs::remove_dir_all(&pdir);
            }
        }
        Ok(())
    }
}

pub fn validate_project_for_run(project: &HpcProject) -> Result<()> {
    let mode = normalize_mode(&project.mode)?;
    let has_ref = !project.reference_fasta.trim().is_empty();
    let has_bb = !project.backbone_fasta.trim().is_empty();
    let has_ds = !project.denovo_assemblies.is_empty();
    let has_reads = !project.hifi_reads.is_empty() || !project.ont_reads.is_empty();

    if project.origin == "existing" && !has_ref && !has_bb && !has_ds && !has_reads {
        // Existing project without newly configured raw data will run resume mode on run_dir.
        if Path::new(&project.run_dir).is_dir() {
            return Ok(());
        }
        bail!("已有项目路径不存在: {}", project.run_dir);
    }

    match mode.as_str() {
        "A" => {
            if !has_ref {
                bail!("模式 A 必须提供 1 个参考基因组 FASTA（不能为空）");
            }
            if !has_ds {
                bail!("模式 A 必须至少提供 1 个 De novo 组装 FASTA");
            }
        }
        "B" => {
            if !has_bb {
                bail!("模式 B 必须提供 1 个自备染色体骨架 FASTA（不能为空）");
            }
            if !has_ds {
                bail!("模式 B 必须至少提供 1 个 De novo / 供体组装 FASTA");
            }
        }
        "C" => {
            if !has_bb {
                bail!("模式 C 必须提供 1 个自备染色体骨架 FASTA（不能为空）");
            }
            if !has_reads {
                bail!("模式 C（骨架直通读段精修）必须至少提供 HiFi 或 ONT 读段之一");
            }
        }
        _ => bail!("不支持的项目模式: {mode}"),
    }
    Ok(())
}

fn project_to_pipeline_request(
    project: &HpcProject,
    confirm_move: bool,
    script_override: Option<String>,
) -> Result<(RawPipelineRequest, bool)> {
    validate_project_for_run(project)?;
    let has_reads = !project.hifi_reads.is_empty() || !project.ont_reads.is_empty();
    let is_existing_resume = project.origin == "existing"
        && project.reference_fasta.trim().is_empty()
        && project.backbone_fasta.trim().is_empty()
        && project.denovo_assemblies.is_empty()
        && !has_reads;

    let entry_mode = if is_existing_resume {
        "resume".to_string()
    } else {
        match project.mode.as_str() {
            "B" => "mode_b".to_string(),
            "C" => "mode_c".to_string(),
            _ => "mode_a".to_string(),
        }
    };

    // Only pass refinement tools when reads are present (Mode C always has reads; Mode A/B only when reads supplied).
    let (gap_tools, telomere_tools) = if has_reads {
        let gt = if project.job_config.gap_tools.is_empty() {
            vec!["degap".to_string()]
        } else {
            project.job_config.gap_tools.clone()
        };
        let tt = if project.job_config.telomere_tools.is_empty() {
            "degap".to_string()
        } else {
            project.job_config.telomere_tools.join(",")
        };
        (gt, tt)
    } else {
        (vec![], String::new())
    };

    let req = RawPipelineRequest {
        project_name: project.name.clone(),
        entry_mode,
        reference_fasta: project.reference_fasta.clone(),
        backbone_fasta: project.backbone_fasta.clone(),
        assemblies: if project.mode == "C" {
            vec![]
        } else {
            project.denovo_assemblies.clone()
        },
        hifi_reads: project.hifi_reads.clone(),
        ont_reads: project.ont_reads.clone(),
        cen_fasta: project.cen_fasta.clone(),
        output_dir: project.run_dir.clone(),
        gap_tools,
        telomere_tools,
        threads: project.job_config.cpus,
        extra_args: project.job_config.extra_args.clone(),
        profile_id: project.job_config.profile_id.clone(),
        input_staging_mode: project.input_staging_mode.clone(),
        raw_data_dir: project.raw_data_dir.clone(),
        confirm_move,
        script_override,
    };
    Ok((req, is_existing_resume))
}

fn apply_project_profile_overrides(
    mut profile: SchedulerProfile,
    cfg: &ProjectJobConfig,
) -> SchedulerProfile {
    if !cfg.queue.trim().is_empty() {
        profile.queue = cfg.queue.trim().to_string();
    }
    if let Some(cpus) = cfg.cpus
        && cpus >= 1
    {
        profile.cpus = cpus;
    }
    if let Some(mem) = cfg.memory_gb {
        profile.memory_gb = mem;
    }
    if let Some(ref wt) = cfg.walltime {
        profile.walltime = wt.trim().to_string();
    }
    let manual_cmd = cfg.custom_submit_cmd.trim();
    if profile.kind == SchedulerKind::Manual && !manual_cmd.is_empty() {
        profile.kind = SchedulerKind::Custom;
        let mut custom = profile.custom.unwrap_or_default();
        custom.submit_cmd = manual_cmd.to_string();
        profile.custom = Some(custom);
    }
    profile
}

pub fn preview_project_job(
    store: &ProjectStore,
    project_id: &str,
    job_config_override: Option<ProjectJobConfig>,
    confirm_move: bool,
    server_root: Option<&Path>,
    default_workspace_root: &Path,
    default_raw_data_root: &Path,
    jobs: &JobManager,
) -> Result<PipelinePreviewResponse> {
    let mut project = store
        .get_project(project_id)?
        .ok_or_else(|| anyhow!("项目不存在: {project_id}"))?;
    if let Some(cfg) = job_config_override {
        project.job_config = cfg;
    }
    let (pipe_req, _) = project_to_pipeline_request(&project, confirm_move, None)?;
    let (spec, base_profile, command_line, warnings) = build_pipeline_spec(
        &pipe_req,
        server_root,
        default_workspace_root,
        default_raw_data_root,
        jobs,
        Some(format!("preview-{}", project.id)),
    )?;
    let effective_profile = apply_project_profile_overrides(base_profile, &project.job_config);
    let rendered = render_job_script(&spec, &effective_profile);
    Ok(PipelinePreviewResponse {
        command_line,
        script_content: rendered.script_content,
        output_dir: project.run_dir,
        profile: effective_profile,
        kind: spec.kind,
        warnings,
    })
}

pub fn submit_project_job(
    store: &ProjectStore,
    project_id: &str,
    req: &ProjectSubmitRequest,
    server_root: Option<&Path>,
    default_workspace_root: &Path,
    default_raw_data_root: &Path,
    jobs: &JobManager,
) -> Result<(HpcProject, JobRecord)> {
    // Persist any updated job_config onto the project first so project & job stay in sync.
    let project = if let Some(ref cfg) = req.job_config {
        store.update_project(
            project_id,
            UpdateProjectRequest {
                job_config: Some(cfg.clone()),
                ..UpdateProjectRequest::default()
            },
        )?
    } else {
        store
            .get_project(project_id)?
            .ok_or_else(|| anyhow!("项目不存在: {project_id}"))?
    };

    // Enforce single active job per project!
    let active_jobs: Vec<JobRecord> = jobs
        .list_jobs(500)?
        .into_iter()
        .filter(|j| {
            !j.state.is_terminal()
                && j.metadata.get("projectId").and_then(|v| v.as_str()) == Some(project.id.as_str())
        })
        .collect();
    if !active_jobs.is_empty() {
        if req.cancel_existing_and_resubmit {
            for active in &active_jobs {
                let _ = jobs.cancel_job(&active.id);
            }
        } else {
            bail!(
                "PROJECT_JOB_BUSY: 项目「{}」已有运行/排队中的作业（{}）。每个项目同时仅允许运行 1 个作业，请先终止当前作业或使用「终止并重新提交」。",
                project.name,
                active_jobs[0].id
            );
        }
    }

    let (pipe_req, _) =
        project_to_pipeline_request(&project, req.confirm_move, req.script_override.clone())?;
    let (mut spec, base_profile, _command_line, _warnings) = build_pipeline_spec(
        &pipe_req,
        server_root,
        default_workspace_root,
        default_raw_data_root,
        jobs,
        None,
    )?;
    let effective_profile = apply_project_profile_overrides(base_profile, &project.job_config);

    // Tag job metadata with authoritative project ownership
    if let Some(obj) = spec.metadata.as_object_mut() {
        obj.insert("projectId".into(), json!(project.id));
        obj.insert("projectName".into(), json!(project.name));
        obj.insert("projectMode".into(), json!(project.mode));
        obj.insert("projectGroupId".into(), json!(project.group_id));
        obj.insert("jobConfig".into(), json!(project.job_config));
    }
    spec.title = format!("[模式 {}] {}", project.mode, project.name);

    fs::create_dir_all(&spec.script_dir)?;
    let record = jobs.submit_job(spec, &effective_profile, req.script_override.as_deref())?;
    Ok((project, record))
}

fn resolve_existing_project_path(raw: &Path) -> PathBuf {
    let canonical = fs::canonicalize(raw).unwrap_or_else(|_| raw.to_path_buf());
    if canonical.is_dir() {
        let is_direct_workspace = canonical.join("run_all.sh").is_file()
            || canonical.join(".runtime").join("workspace.json").is_file()
            || canonical.join("07_delivery").is_dir()
            || canonical.join("01_inputs").is_dir()
            || canonical.join("gpm.db").is_file()
            || canonical.join(".gpm").join("gpm.db").is_file();
        if !is_direct_workspace && canonical.join("cgat-out").is_dir() {
            return canonical.join("cgat-out");
        }
    }
    canonical
}

#[derive(Debug, Default)]
struct DiscoveredCgatOutInputs {
    inferred_mode: Option<String>,
    reference_fasta: String,
    backbone_fasta: String,
    denovo_assemblies: Vec<String>,
    hifi_reads: Vec<String>,
    ont_reads: Vec<String>,
}

impl DiscoveredCgatOutInputs {
    fn has_any(&self) -> bool {
        !self.reference_fasta.is_empty()
            || !self.backbone_fasta.is_empty()
            || !self.denovo_assemblies.is_empty()
            || !self.hifi_reads.is_empty()
            || !self.ont_reads.is_empty()
    }
}

fn is_fasta_file(path: &Path) -> bool {
    if !path.is_file() {
        return false;
    }
    let lower = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    [".fa", ".fasta", ".fna", ".fa.gz", ".fasta.gz", ".fna.gz"]
        .iter()
        .any(|ext| lower.ends_with(ext))
}

fn list_sorted_fastas(dir: &Path) -> Vec<String> {
    let Ok(rd) = fs::read_dir(dir) else {
        return vec![];
    };
    let mut files: Vec<String> = rd
        .flatten()
        .map(|e| e.path())
        .filter(|p| is_fasta_file(p))
        .map(|p| p.to_string_lossy().into_owned())
        .collect();
    files.sort();
    files
}

fn discover_cgat_out_inputs(run_dir: &Path) -> DiscoveredCgatOutInputs {
    let mut out = DiscoveredCgatOutInputs::default();
    if !run_dir.is_dir() {
        return out;
    }
    let inputs_dir = run_dir.join("01_inputs");
    let ref_fastas = list_sorted_fastas(&inputs_dir.join("01_reference"));
    if let Some(first_ref) = ref_fastas.first() {
        out.reference_fasta = first_ref.clone();
    }
    for bb_dir in [
        inputs_dir.join("01_backbone"),
        inputs_dir.join("backbone"),
    ] {
        let bb_fastas = list_sorted_fastas(&bb_dir);
        if let Some(first_bb) = bb_fastas.first() {
            out.backbone_fasta = first_bb.clone();
            break;
        }
    }
    out.denovo_assemblies = list_sorted_fastas(&inputs_dir.join("02_assemblies"));

    // Read HiFi / ONT paths from `.runtime/refinement/config.json` (authoritative CGAT v2 layout)
    let refine_cfg = run_dir.join(".runtime").join("refinement").join("config.json");
    if let Ok(raw) = fs::read_to_string(&refine_cfg)
        && let Ok(val) = serde_json::from_str::<serde_json::Value>(&raw)
        && let Some(groups) = val.get("groups").and_then(|g| g.as_object())
    {
        if let Some(arr) = groups.get("hifi").and_then(|v| v.as_array()) {
            out.hifi_reads = dedup_clean(
                arr.iter()
                    .filter_map(|v| v.as_str().map(ToString::to_string))
                    .collect(),
            );
        }
        if let Some(arr) = groups.get("ont").and_then(|v| v.as_array()) {
            out.ont_reads = dedup_clean(
                arr.iter()
                    .filter_map(|v| v.as_str().map(ToString::to_string))
                    .collect(),
            );
        }
    }

    if !out.backbone_fasta.is_empty() && out.denovo_assemblies.is_empty() {
        out.inferred_mode = Some("C".into());
    } else if !out.backbone_fasta.is_empty() {
        out.inferred_mode = Some("B".into());
    } else if !out.reference_fasta.is_empty() || !out.denovo_assemblies.is_empty() {
        out.inferred_mode = Some("A".into());
    }
    out
}

fn normalize_origin(s: &str) -> Result<String> {
    match s.trim().to_ascii_lowercase().as_str() {
        "" | "new" => Ok("new".into()),
        "existing" => Ok("existing".into()),
        other => bail!("不支持的项目来源: {other}"),
    }
}

fn normalize_mode(s: &str) -> Result<String> {
    match s.trim().to_ascii_uppercase().as_str() {
        "" | "A" | "MODE_A" | "DENOVO" => Ok("A".into()),
        "B" | "MODE_B" => Ok("B".into()),
        "C" | "MODE_C" | "BACKBONE" => Ok("C".into()),
        other => bail!("不支持的项目模式: {other}（仅支持 A / B / C）"),
    }
}

fn normalize_staging(s: &str) -> Result<String> {
    match s.trim().to_ascii_lowercase().as_str() {
        "" | "symlink" => Ok("symlink".into()),
        "copy" => Ok("copy".into()),
        "move" => Ok("move".into()),
        other => bail!("不支持的数据入库方式: {other}（仅支持 symlink / copy / move）"),
    }
}

fn dedup_clean(items: Vec<String>) -> Vec<String> {
    let mut out = Vec::new();
    for item in items {
        let t = item.trim();
        if !t.is_empty() && !out.iter().any(|x| x == t) {
            out.push(t.to_string());
        }
    }
    out
}

fn sanitize_slug(name: &str) -> String {
    let mut out = String::new();
    for ch in name.chars() {
        if ch.is_ascii_alphanumeric() || ch == '_' || ch == '-' {
            out.push(ch);
        } else if ch.is_whitespace() {
            out.push('_');
        }
    }
    let trimmed = out.trim_matches('_');
    if trimmed.is_empty() {
        "project".to_string()
    } else {
        trimmed.chars().take(36).collect()
    }
}

fn write_project_manifest(project: &HpcProject) -> Result<()> {
    let pdir = Path::new(&project.project_dir);
    fs::create_dir_all(pdir)?;
    let path = pdir.join("project.json");
    let tmp = pdir.join("project.json.tmp");
    fs::write(&tmp, serde_json::to_string_pretty(project)?)?;
    fs::rename(&tmp, &path)?;
    Ok(())
}

fn write_catalog_atomic(path: &Path, catalog: &CatalogFile) -> Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let tmp = path.with_extension("json.tmp");
    fs::write(&tmp, serde_json::to_string_pretty(catalog)?)?;
    fs::rename(&tmp, path)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::scheduler::profiles::ProfileStore;
    use crate::scheduler::{SchedulerKind, detect_environment};
    use tokio::sync::broadcast;

    #[test]
    fn creates_projects_in_groups_validates_modes_abc_and_enforces_single_active_job() {
        let dir = tempfile::tempdir().unwrap();
        let store = ProjectStore::open(dir.path()).unwrap();

        let mut env = detect_environment(None);
        env.is_cluster_environment = false;
        env.default_scheduler = SchedulerKind::Local;
        let profiles = ProfileStore::load_or_init(dir.path(), &env).unwrap();
        let (tx, _rx) = broadcast::channel(32);
        let jobs = JobManager::open(dir.path(), profiles, env, tx).unwrap();

        let snap = store.snapshot(&jobs).unwrap();
        assert!(snap.groups.iter().any(|g| g.name == "植物组"));
        assert!(snap.groups.iter().any(|g| g.name == "动物组"));

        // Create Mode A project under plant group
        let proj_a = store
            .create_project(CreateProjectRequest {
                name: "Rice_ZS97".into(),
                group_id: "plant".into(),
                origin: "new".into(),
                mode: "A".into(),
                existing_path: String::new(),
                input_staging_mode: "symlink".into(),
            })
            .unwrap();
        assert!(Path::new(&proj_a.project_dir).is_dir());
        assert!(Path::new(&proj_a.raw_data_dir).is_dir());
        assert!(Path::new(&proj_a.run_dir).is_dir());
        assert_eq!(proj_a.job_config.gap_tools, vec!["degap".to_string()]);
        assert_eq!(proj_a.job_config.telomere_tools, vec!["degap".to_string()]);
        // Mode A without ref/denovo fails validation
        assert!(validate_project_for_run(&proj_a).is_err());

        // Populate Mode A inputs
        let proj_a = store
            .update_project(
                &proj_a.id,
                UpdateProjectRequest {
                    reference_fasta: Some("/data/ref.fa".into()),
                    denovo_assemblies: Some(vec!["/data/asm1.fa".into()]),
                    hifi_reads: Some(vec!["/data/hifi.fq.gz".into()]),
                    ..UpdateProjectRequest::default()
                },
            )
            .unwrap();
        assert!(validate_project_for_run(&proj_a).is_ok());

        // Mode B requires backbone + denovo
        let mut proj_b = proj_a.clone();
        proj_b.mode = "B".into();
        proj_b.backbone_fasta.clear();
        assert!(validate_project_for_run(&proj_b).is_err());
        proj_b.backbone_fasta = "/data/chr.fa".into();
        assert!(validate_project_for_run(&proj_b).is_ok());

        // Mode C requires backbone + reads (no denovo needed)
        let mut proj_c = proj_b.clone();
        proj_c.mode = "C".into();
        proj_c.denovo_assemblies.clear();
        assert!(validate_project_for_run(&proj_c).is_ok());
        proj_c.hifi_reads.clear();
        assert!(validate_project_for_run(&proj_c).is_err());

        // Fake server run.sh that sleeps briefly so job stays active
        let fake_srv = dir.path().join("server");
        fs::create_dir_all(&fake_srv).unwrap();
        fs::write(fake_srv.join("run.sh"), "#!/usr/bin/env bash\nsleep 2\n").unwrap();

        let (_p, job1) = submit_project_job(
            &store,
            &proj_a.id,
            &ProjectSubmitRequest::default(),
            Some(&fake_srv),
            &dir.path().join("workspaces"),
            &dir.path().join("raw_data"),
            &jobs,
        )
        .unwrap();
        assert_eq!(
            job1.metadata.get("projectId").and_then(|v| v.as_str()),
            Some(proj_a.id.as_str())
        );

        // Second submission while job1 is active MUST be blocked
        let dup_err = submit_project_job(
            &store,
            &proj_a.id,
            &ProjectSubmitRequest::default(),
            Some(&fake_srv),
            &dir.path().join("workspaces"),
            &dir.path().join("raw_data"),
            &jobs,
        )
        .unwrap_err();
        assert!(dup_err.to_string().contains("PROJECT_JOB_BUSY"));

        // Cancel & resubmit succeeds and cancels job1
        let (_p2, job2) = submit_project_job(
            &store,
            &proj_a.id,
            &ProjectSubmitRequest {
                cancel_existing_and_resubmit: true,
                ..ProjectSubmitRequest::default()
            },
            Some(&fake_srv),
            &dir.path().join("workspaces"),
            &dir.path().join("raw_data"),
            &jobs,
        )
        .unwrap();
        assert_ne!(job1.id, job2.id);
        let j1_after = jobs.get_job(&job1.id).unwrap().unwrap();
        assert_eq!(j1_after.state, crate::scheduler::JobState::Cancelled);
        let _ = jobs.cancel_job(&job2.id);
    }

    #[test]
    fn imports_completed_cgat_out_and_hydrates_inputs_and_delivery() {
        let dir = tempfile::tempdir().unwrap();
        let store = ProjectStore::open(dir.path()).unwrap();
        let mut env = detect_environment(None);
        env.is_cluster_environment = false;
        env.default_scheduler = SchedulerKind::Local;
        let profiles = ProfileStore::load_or_init(dir.path(), &env).unwrap();
        let (tx, _rx) = broadcast::channel(32);
        let jobs = JobManager::open(dir.path(), profiles, env, tx).unwrap();

        // Simulate a parent folder containing a finished `cgat-out/` workspace
        let wrapper = dir.path().join("Rice_MH63");
        let cgat_out = wrapper.join("cgat-out");
        fs::create_dir_all(cgat_out.join("01_inputs/01_reference")).unwrap();
        fs::create_dir_all(cgat_out.join("01_inputs/02_assemblies")).unwrap();
        fs::create_dir_all(cgat_out.join(".runtime/refinement")).unwrap();
        fs::create_dir_all(cgat_out.join("06_report")).unwrap();
        fs::create_dir_all(cgat_out.join("07_delivery")).unwrap();
        fs::write(cgat_out.join(".runtime/workspace.json"), r#"{"state":"ready"}"#).unwrap();
        fs::write(cgat_out.join("01_inputs/01_reference/MH63.fa"), ">c1\nACGT\n").unwrap();
        fs::write(cgat_out.join("01_inputs/02_assemblies/asm1.fa"), ">a1\nACGT\n").unwrap();
        fs::write(cgat_out.join("01_inputs/02_assemblies/asm2.fa"), ">a2\nACGT\n").unwrap();
        fs::write(
            cgat_out.join(".runtime/refinement/config.json"),
            r#"{"groups":{"hifi":["/data/hifi.fq.gz"],"ont":[]}}"#,
        )
        .unwrap();
        fs::write(cgat_out.join("06_report/report.html"), "<html>ok</html>").unwrap();
        fs::write(cgat_out.join("07_delivery/MH63.full.tar.gz"), "fake").unwrap();

        let proj = store
            .create_project(CreateProjectRequest {
                name: String::new(),
                group_id: "plant".into(),
                origin: "existing".into(),
                mode: "A".into(),
                existing_path: wrapper.to_string_lossy().into_owned(),
                input_staging_mode: "symlink".into(),
            })
            .unwrap();
        assert_eq!(proj.name, "Rice_MH63");
        assert_eq!(proj.mode, "A");
        assert!(proj.run_dir.ends_with("cgat-out"));
        assert!(proj.reference_fasta.ends_with("MH63.fa"));
        assert_eq!(proj.denovo_assemblies.len(), 2);
        assert_eq!(proj.hifi_reads, vec!["/data/hifi.fq.gz".to_string()]);

        let snap = store.snapshot(&jobs).unwrap();
        let ready = snap.workspace_ready_by_project_id.get(&proj.id).unwrap();
        assert!(ready.can_open_assembly);
        assert!(ready.is_cgat_out);
        assert!(ready.has_report_html);
        assert_eq!(ready.delivery_count, 1);
    }
}
