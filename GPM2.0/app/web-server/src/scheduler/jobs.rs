use std::fs;
use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use anyhow::{Context, Result, anyhow};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use tokio::sync::broadcast;
use uuid::Uuid;

use super::adapters::{
    cancel_job as adapter_cancel_job, enforce_login_node_policy, query_job_status,
    render_job_script, spawn_local_script, submit_rendered_job, write_rendered_script,
};
use super::profiles::ProfileStore;
use super::{
    EnvironmentCapabilities, JobKind, JobRecord, JobSpec, JobState, SchedulerKind, SchedulerProfile,
};

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct LinkedServerWorkspace {
    pub workspace_root: String,
    pub server_workspace_root: String,
    pub server_root: Option<String>,
    pub source_kind: String,
    pub linked_at: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct JobLogChunk {
    pub job_id: String,
    pub stream: String,
    pub path: String,
    pub content: String,
    pub truncated: bool,
    pub total_bytes: u64,
}

#[derive(Clone)]
pub struct JobManager {
    db_path: PathBuf,
    jobs_root: PathBuf,
    db_lock: Arc<Mutex<()>>,
    profiles: ProfileStore,
    env: Arc<Mutex<EnvironmentCapabilities>>,
    event_tx: broadcast::Sender<(String, Value)>,
}

impl JobManager {
    pub fn open(
        config_dir: &Path,
        profiles: ProfileStore,
        env: EnvironmentCapabilities,
        event_tx: broadcast::Sender<(String, Value)>,
    ) -> Result<Self> {
        fs::create_dir_all(config_dir)?;
        let db_path = config_dir.join("gpm_hpc_jobs.db");
        let jobs_root = config_dir.join("jobs");
        fs::create_dir_all(&jobs_root)?;

        let conn = open_jobs_db(&db_path)?;
        init_schema(&conn)?;

        Ok(Self {
            db_path,
            jobs_root,
            db_lock: Arc::new(Mutex::new(())),
            profiles,
            env: Arc::new(Mutex::new(env)),
            event_tx,
        })
    }

    pub fn environment(&self) -> EnvironmentCapabilities {
        self.env.lock().expect("env mutex poisoned").clone()
    }

    pub fn redetect_environment(&self, server_root: Option<&Path>) -> EnvironmentCapabilities {
        let next = super::detect_environment(server_root);
        *self.env.lock().expect("env mutex poisoned") = next.clone();
        next
    }

    pub fn profiles(&self) -> &ProfileStore {
        &self.profiles
    }

    pub fn jobs_root(&self) -> &Path {
        &self.jobs_root
    }

    pub fn preview_script(
        &self,
        spec: &JobSpec,
        profile: &SchedulerProfile,
    ) -> Result<String> {
        let is_cluster = self.environment().is_cluster_environment;
        enforce_login_node_policy(spec, profile, is_cluster)?;
        Ok(render_job_script(spec, profile).script_content)
    }

    pub fn submit_dry_run_probe(&self, profile_id: Option<&str>) -> Result<JobRecord> {
        let profile = match profile_id.map(str::trim).filter(|s| !s.is_empty()) {
            Some(id) => self
                .profiles
                .get(id)
                .ok_or_else(|| anyhow!("找不到指定的调度器 Profile: {id}"))?,
            None => self
                .profiles
                .default_profile()
                .ok_or_else(|| anyhow!("没有可用的调度器 Profile"))?,
        };

        let id = format!("probe-{}", &Uuid::new_v4().to_string()[..8]);
        let script_dir = self.jobs_root.join(&id);
        let working_dir = script_dir.clone();
        fs::create_dir_all(&script_dir)?;

        let spec = JobSpec {
            id: id.clone(),
            kind: JobKind::DryRunProbe,
            title: format!("调度器连通性探针 ({})", profile.name),
            job_name: format!("gpm_{id}"),
            working_dir,
            script_dir,
            body_commands: [
                "echo \"[GPM-PROBE] hostname=$(hostname) arch=$(uname -m) date=$(date -Is)\"",
                "echo \"[GPM-PROBE] scheduler_profile_ok=true\"",
            ]
            .join("\n"),
            project_workspace_root: None,
            server_workspace_root: None,
            metadata: json!({ "probe": true }),
        };

        self.submit_job(spec, &profile, None)
    }

    pub fn submit_job(
        &self,
        spec: JobSpec,
        profile: &SchedulerProfile,
        script_override: Option<&str>,
    ) -> Result<JobRecord> {
        let is_cluster = self.environment().is_cluster_environment;
        enforce_login_node_policy(&spec, profile, is_cluster)?;

        let mut rendered = render_job_script(&spec, profile);
        if let Some(custom_script) = script_override
            && !custom_script.trim().is_empty()
        {
            rendered.script_content = custom_script.to_string();
        }

        let now = chrono::Utc::now().to_rfc3339();
        let should_queue_locally = profile.kind == SchedulerKind::Local
            && spec.kind.is_heavy_compute()
            && self.count_running_local_heavy_jobs()? >= local_max_concurrent();

        let (state, external_job_id, error_message, finished_at, stage_summary) =
            if should_queue_locally {
                match write_rendered_script(&rendered) {
                    Ok(()) => (
                        JobState::Queued,
                        Some("local-queued".to_string()),
                        None,
                        None,
                        Some("本机排队中（等待前序重计算任务完成）".to_string()),
                    ),
                    Err(err) => (
                        JobState::Failed,
                        None,
                        Some(format!("{err:#}")),
                        Some(now.clone()),
                        Some("写入脚本失败".to_string()),
                    ),
                }
            } else {
                let submit_result = submit_rendered_job(&rendered, profile, &spec.working_dir);
                match submit_result {
                    Ok(ext_id) => {
                        let st = if profile.kind == SchedulerKind::Local {
                            JobState::Running
                        } else {
                            JobState::Queued
                        };
                        let summary = match profile.kind {
                            SchedulerKind::Local => "本机运行中（独立后台进程组，断线不中断）".into(),
                            SchedulerKind::Manual => format!(
                                "脚本已生成，请手动提交：{}（运行后自动追踪进度与报告）",
                                rendered.script_path
                            ),
                            _ => "已提交，等待调度器分配节点".into(),
                        };
                        (st, Some(ext_id), None, None, Some(summary))
                    }
                    Err(err) => (
                        JobState::Failed,
                        None,
                        Some(format!("{err:#}")),
                        Some(now.clone()),
                        Some("提交失败".into()),
                    ),
                }
            };

        let record = JobRecord {
            id: spec.id,
            kind: spec.kind,
            title: spec.title,
            state,
            scheduler_kind: profile.kind,
            profile_id: profile.id.clone(),
            profile_name: profile.name.clone(),
            external_job_id,
            script_path: rendered.script_path,
            stdout_path: rendered.stdout_path,
            stderr_path: rendered.stderr_path,
            sentinel_path: rendered.sentinel_path,
            working_dir: spec.working_dir.to_string_lossy().into_owned(),
            project_workspace_root: spec.project_workspace_root,
            server_workspace_root: spec.server_workspace_root,
            stage_summary,
            exit_code: None,
            raw_status: None,
            error_message,
            metadata: spec.metadata,
            created_at: now.clone(),
            updated_at: now,
            finished_at,
        };

        self.insert_job(&record)?;
        self.emit_job_update(&record);
        Ok(record)
    }

    fn count_running_local_heavy_jobs(&self) -> Result<usize> {
        let count = self
            .list_jobs(200)?
            .into_iter()
            .filter(|j| {
                j.scheduler_kind == SchedulerKind::Local
                    && j.kind.is_heavy_compute()
                    && j.state == JobState::Running
            })
            .count();
        Ok(count)
    }

    pub fn dispatch_queued_local_jobs(&self) -> Result<usize> {
        let limit = local_max_concurrent();
        let mut running = self.count_running_local_heavy_jobs()?;
        if running >= limit {
            return Ok(0);
        }
        let mut queued: Vec<JobRecord> = self
            .list_jobs(200)?
            .into_iter()
            .filter(|j| {
                j.scheduler_kind == SchedulerKind::Local
                    && j.state == JobState::Queued
                    && j.external_job_id.as_deref() == Some("local-queued")
            })
            .collect();
        // FIFO order: oldest created_at first
        queued.sort_by(|a, b| a.created_at.cmp(&b.created_at));

        let mut started = 0usize;
        for mut job in queued {
            if running >= limit {
                break;
            }
            let now = chrono::Utc::now().to_rfc3339();
            match spawn_local_script(
                Path::new(&job.script_path),
                Path::new(&job.stdout_path),
                Path::new(&job.stderr_path),
                Path::new(&job.working_dir),
            ) {
                Ok(pid_id) => {
                    job.state = JobState::Running;
                    job.external_job_id = Some(pid_id);
                    job.stage_summary = Some("本机运行中（队列已自动拉起）".into());
                    job.updated_at = now;
                    self.update_job_status(&job)?;
                    self.emit_job_update(&job);
                    running += 1;
                    started += 1;
                }
                Err(err) => {
                    job.state = JobState::Failed;
                    job.error_message = Some(format!("{err:#}"));
                    job.stage_summary = Some("本机队列拉起失败".into());
                    job.updated_at = now.clone();
                    job.finished_at = Some(now);
                    self.update_job_status(&job)?;
                    self.emit_job_update(&job);
                }
            }
        }
        Ok(started)
    }

    pub fn list_jobs(&self, limit: usize) -> Result<Vec<JobRecord>> {
        let _guard = self.db_lock.lock().expect("jobs db mutex poisoned");
        let conn = open_jobs_db(&self.db_path)?;
        let mut stmt = conn.prepare(
            "SELECT id, kind, title, state, scheduler_kind, profile_id, profile_name,
                    external_job_id, script_path, stdout_path, stderr_path, sentinel_path,
                    working_dir, project_workspace_root, server_workspace_root,
                    stage_summary, exit_code, raw_status, error_message, metadata_json,
                    created_at, updated_at, finished_at
             FROM hpc_jobs
             ORDER BY created_at DESC
             LIMIT ?1",
        )?;
        let rows = stmt.query_map(params![limit as i64], row_to_job)?;
        let mut out = Vec::new();
        for row in rows {
            out.push(row?);
        }
        Ok(out)
    }

    pub fn get_job(&self, id: &str) -> Result<Option<JobRecord>> {
        let _guard = self.db_lock.lock().expect("jobs db mutex poisoned");
        let conn = open_jobs_db(&self.db_path)?;
        conn.query_row(
            "SELECT id, kind, title, state, scheduler_kind, profile_id, profile_name,
                    external_job_id, script_path, stdout_path, stderr_path, sentinel_path,
                    working_dir, project_workspace_root, server_workspace_root,
                    stage_summary, exit_code, raw_status, error_message, metadata_json,
                    created_at, updated_at, finished_at
             FROM hpc_jobs
             WHERE id = ?1",
            params![id],
            row_to_job,
        )
        .optional()
        .map_err(Into::into)
    }

    pub fn cancel_job(&self, id: &str) -> Result<JobRecord> {
        let mut job = self
            .get_job(id)?
            .ok_or_else(|| anyhow!("作业不存在: {id}"))?;
        if job.state.is_terminal() {
            return Ok(job);
        }
        if let Some(ext_id) = job.external_job_id.as_deref() {
            let profile = self.profiles.get(&job.profile_id);
            adapter_cancel_job(job.scheduler_kind, ext_id, profile.as_ref())?;
        }
        let now = chrono::Utc::now().to_rfc3339();
        job.state = JobState::Cancelled;
        job.stage_summary = Some("用户已取消".into());
        job.updated_at = now.clone();
        job.finished_at = Some(now);
        self.update_job_status(&job)?;
        self.emit_job_update(&job);
        if job.scheduler_kind == SchedulerKind::Local {
            let _ = self.dispatch_queued_local_jobs();
        }
        Ok(job)
    }

    pub fn read_job_log(&self, id: &str, stream: &str, max_bytes: usize) -> Result<JobLogChunk> {
        let job = self
            .get_job(id)?
            .ok_or_else(|| anyhow!("作业不存在: {id}"))?;
        let path_str = match stream {
            "stderr" => job.stderr_path.clone(),
            "script" => job.script_path.clone(),
            _ => job.stdout_path.clone(),
        };
        let path = Path::new(&path_str);
        if !path.is_file() {
            return Ok(JobLogChunk {
                job_id: job.id,
                stream: stream.to_string(),
                path: path_str,
                content: String::new(),
                truncated: false,
                total_bytes: 0,
            });
        }
        let meta = fs::metadata(path)?;
        let total_bytes = meta.len();
        let cap = max_bytes.clamp(1024, 512 * 1024) as u64;
        let mut file = fs::File::open(path)?;
        let truncated = total_bytes > cap;
        if truncated {
            file.seek(SeekFrom::End(-(cap as i64)))?;
        }
        let mut buf = Vec::new();
        file.read_to_end(&mut buf)?;
        Ok(JobLogChunk {
            job_id: job.id,
            stream: stream.to_string(),
            path: path_str,
            content: String::from_utf8_lossy(&buf).into_owned(),
            truncated,
            total_bytes,
        })
    }

    pub fn poll_active_jobs_once(&self) -> Result<usize> {
        let active: Vec<JobRecord> = self
            .list_jobs(200)?
            .into_iter()
            .filter(|j| !j.state.is_terminal())
            .collect();
        let mut changed = 0usize;
        for mut job in active {
            let Some(ext_id) = job.external_job_id.clone() else {
                continue;
            };
            let profile = self.profiles.get(&job.profile_id);
            let sample = query_job_status(
                job.scheduler_kind,
                &ext_id,
                Path::new(&job.sentinel_path),
                profile.as_ref(),
            );
            let next_state = if matches!(sample.state, JobState::Unknown) {
                job.state
            } else {
                sample.state
            };
            if next_state != job.state
                || sample.exit_code != job.exit_code
                || sample.raw_status != job.raw_status
            {
                let now = chrono::Utc::now().to_rfc3339();
                job.state = next_state;
                job.exit_code = sample.exit_code.or(job.exit_code);
                job.raw_status = sample.raw_status;
                job.stage_summary = Some(match next_state {
                    JobState::Queued => "排队等待节点".into(),
                    JobState::Running => "计算节点运行中".into(),
                    JobState::Succeeded => "执行完成".into(),
                    JobState::Failed => format!(
                        "执行失败{}",
                        job.exit_code
                            .map(|c| format!(" (exit {c})"))
                            .unwrap_or_default()
                    ),
                    JobState::Cancelled => "已取消".into(),
                    JobState::Unknown => "状态未知".into(),
                });
                job.updated_at = now.clone();
                if next_state.is_terminal() && job.finished_at.is_none() {
                    job.finished_at = Some(now);
                }
                self.update_job_status(&job)?;
                if job.kind == JobKind::ManualRefinement
                    && job
                        .metadata
                        .get("autoImportStatus")
                        .and_then(Value::as_str)
                        == Some("pending")
                    && (matches!(next_state, JobState::Succeeded)
                        || (matches!(next_state, JobState::Failed) && job.exit_code == Some(1)))
                {
                    self.finalize_manual_refinement_import(&mut job);
                }
                self.emit_job_update(&job);
                changed += 1;
            }
        }
        changed += self.dispatch_queued_local_jobs()?;
        Ok(changed)
    }

    pub fn import_manual_refinement_from_job(
        &self,
        job_id: &str,
    ) -> Result<(JobRecord, crate::manual_refinement::ManualRefinementAutoImportOutcome)> {
        let mut job = self
            .get_job(job_id)?
            .ok_or_else(|| anyhow!("作业不存在: {job_id}"))?;
        let outcome = crate::manual_refinement::try_import_manual_refinement_job(&job)?;
        let now = chrono::Utc::now().to_rfc3339();
        if let Some(obj) = job.metadata.as_object_mut() {
            obj.insert("autoImportStatus".into(), json!("imported"));
            obj.insert("deliveryZipPath".into(), json!(outcome.delivery_zip_path));
            obj.insert("importSummary".into(), outcome.imported.clone());
            obj.insert("importedAt".into(), json!(now));
        }
        job.stage_summary = Some("精修完成并已自动校验回流至项目（可直接切换候选）".into());
        job.updated_at = now;
        self.update_job_status(&job)?;
        self.emit_job_update(&job);
        if let Ok(payload) = serde_json::to_value(&outcome) {
            let _ = self
                .event_tx
                .send(("gpm-hpc://manual-refinement-imported".to_string(), payload));
        }
        Ok((job, outcome))
    }

    fn finalize_manual_refinement_import(&self, job: &mut JobRecord) {
        match crate::manual_refinement::try_import_manual_refinement_job(job) {
            Ok(outcome) => {
                let now = chrono::Utc::now().to_rfc3339();
                if let Some(obj) = job.metadata.as_object_mut() {
                    obj.insert("autoImportStatus".into(), json!("imported"));
                    obj.insert("deliveryZipPath".into(), json!(outcome.delivery_zip_path));
                    obj.insert("importSummary".into(), outcome.imported.clone());
                    obj.insert("importedAt".into(), json!(now));
                }
                job.stage_summary = Some("精修完成并已自动校验回流至项目（可直接切换候选）".into());
                job.updated_at = now;
                let _ = self.update_job_status(job);
                if let Ok(payload) = serde_json::to_value(&outcome) {
                    let _ = self
                        .event_tx
                        .send(("gpm-hpc://manual-refinement-imported".to_string(), payload));
                }
            }
            Err(err) => {
                let msg = format!("{err:#}");
                if let Some(obj) = job.metadata.as_object_mut() {
                    obj.insert("autoImportStatus".into(), json!("import_failed"));
                    obj.insert("autoImportError".into(), json!(msg));
                }
                job.stage_summary = Some(format!("精修完成，自动回流失败（可点重试）：{msg}"));
                let _ = self.update_job_status(job);
            }
        }
    }

    pub fn spawn_background_poller(self: Arc<Self>) {
        tokio::spawn(async move {
            loop {
                let manager = Arc::clone(&self);
                let has_active = tokio::task::spawn_blocking(move || {
                    let _ = manager.poll_active_jobs_once();
                    manager
                        .list_jobs(50)
                        .map(|jobs| jobs.iter().any(|j| !j.state.is_terminal()))
                        .unwrap_or(false)
                })
                .await
                .unwrap_or(false);
                // Active jobs: poll every 3s for Local / quick feedback, or 15s for clusters.
                let delay = if has_active {
                    if self.environment().is_cluster_environment {
                        Duration::from_secs(15)
                    } else {
                        Duration::from_secs(2)
                    }
                } else {
                    Duration::from_secs(20)
                };
                tokio::time::sleep(delay).await;
            }
        });
    }

    pub fn link_server_workspace(
        &self,
        workspace_root: &str,
        server_workspace_root: &str,
        server_root: Option<&str>,
        source_kind: &str,
    ) -> Result<LinkedServerWorkspace> {
        let _guard = self.db_lock.lock().expect("jobs db mutex poisoned");
        let conn = open_jobs_db(&self.db_path)?;
        let now = chrono::Utc::now().to_rfc3339();
        conn.execute(
            "INSERT INTO linked_workspaces (workspace_root, server_workspace_root, server_root, source_kind, linked_at)
             VALUES (?1, ?2, ?3, ?4, ?5)
             ON CONFLICT(workspace_root) DO UPDATE SET
               server_workspace_root = excluded.server_workspace_root,
               server_root = excluded.server_root,
               source_kind = excluded.source_kind,
               linked_at = excluded.linked_at",
            params![workspace_root, server_workspace_root, server_root, source_kind, now],
        )?;
        Ok(LinkedServerWorkspace {
            workspace_root: workspace_root.to_string(),
            server_workspace_root: server_workspace_root.to_string(),
            server_root: server_root.map(ToString::to_string),
            source_kind: source_kind.to_string(),
            linked_at: now,
        })
    }

    pub fn get_linked_server_workspace(
        &self,
        workspace_root: &str,
    ) -> Result<Option<LinkedServerWorkspace>> {
        let _guard = self.db_lock.lock().expect("jobs db mutex poisoned");
        let conn = open_jobs_db(&self.db_path)?;
        conn.query_row(
            "SELECT workspace_root, server_workspace_root, server_root, source_kind, linked_at
             FROM linked_workspaces WHERE workspace_root = ?1",
            params![workspace_root],
            |row| {
                Ok(LinkedServerWorkspace {
                    workspace_root: row.get(0)?,
                    server_workspace_root: row.get(1)?,
                    server_root: row.get(2)?,
                    source_kind: row.get(3)?,
                    linked_at: row.get(4)?,
                })
            },
        )
        .optional()
        .map_err(Into::into)
    }

    pub fn list_linked_server_workspaces(&self) -> Result<Vec<LinkedServerWorkspace>> {
        let _guard = self.db_lock.lock().expect("jobs db mutex poisoned");
        let conn = open_jobs_db(&self.db_path)?;
        let mut stmt = conn.prepare(
            "SELECT workspace_root, server_workspace_root, server_root, source_kind, linked_at
             FROM linked_workspaces ORDER BY linked_at DESC",
        )?;
        let rows = stmt.query_map([], |row| {
            Ok(LinkedServerWorkspace {
                workspace_root: row.get(0)?,
                server_workspace_root: row.get(1)?,
                server_root: row.get(2)?,
                source_kind: row.get(3)?,
                linked_at: row.get(4)?,
            })
        })?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r?);
        }
        Ok(out)
    }

    fn insert_job(&self, record: &JobRecord) -> Result<()> {
        let _guard = self.db_lock.lock().expect("jobs db mutex poisoned");
        let conn = open_jobs_db(&self.db_path)?;
        conn.execute(
            "INSERT INTO hpc_jobs (
                id, kind, title, state, scheduler_kind, profile_id, profile_name,
                external_job_id, script_path, stdout_path, stderr_path, sentinel_path,
                working_dir, project_workspace_root, server_workspace_root,
                stage_summary, exit_code, raw_status, error_message, metadata_json,
                created_at, updated_at, finished_at
             ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, ?18, ?19, ?20, ?21, ?22, ?23)",
            params![
                record.id,
                record.kind.as_str(),
                record.title,
                record.state.as_str(),
                record.scheduler_kind.as_str(),
                record.profile_id,
                record.profile_name,
                record.external_job_id,
                record.script_path,
                record.stdout_path,
                record.stderr_path,
                record.sentinel_path,
                record.working_dir,
                record.project_workspace_root,
                record.server_workspace_root,
                record.stage_summary,
                record.exit_code,
                record.raw_status,
                record.error_message,
                serde_json::to_string(&record.metadata)?,
                record.created_at,
                record.updated_at,
                record.finished_at,
            ],
        )?;
        Ok(())
    }

    fn update_job_status(&self, record: &JobRecord) -> Result<()> {
        let _guard = self.db_lock.lock().expect("jobs db mutex poisoned");
        let conn = open_jobs_db(&self.db_path)?;
        conn.execute(
            "UPDATE hpc_jobs
             SET state = ?1, external_job_id = ?2, stage_summary = ?3, exit_code = ?4, raw_status = ?5,
                 error_message = ?6, metadata_json = ?7, updated_at = ?8, finished_at = ?9
             WHERE id = ?10",
            params![
                record.state.as_str(),
                record.external_job_id,
                record.stage_summary,
                record.exit_code,
                record.raw_status,
                record.error_message,
                serde_json::to_string(&record.metadata)?,
                record.updated_at,
                record.finished_at,
                record.id,
            ],
        )?;
        Ok(())
    }

    fn emit_job_update(&self, record: &JobRecord) {
        if let Ok(payload) = serde_json::to_value(record) {
            let _ = self
                .event_tx
                .send(("gpm-hpc://job-update".to_string(), payload));
        }
    }
}

fn open_jobs_db(path: &Path) -> Result<Connection> {
    let conn = Connection::open(path)
        .with_context(|| format!("failed to open HPC jobs DB {}", path.display()))?;
    conn.busy_timeout(Duration::from_secs(10))?;
    // Use DELETE journal mode by default so the metadata DB stays safe on GPFS/Lustre/NFS.
    let _ = conn.pragma_update(None, "journal_mode", "DELETE");
    Ok(conn)
}

fn init_schema(conn: &Connection) -> Result<()> {
    conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS hpc_jobs (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            state TEXT NOT NULL,
            scheduler_kind TEXT NOT NULL,
            profile_id TEXT NOT NULL,
            profile_name TEXT NOT NULL,
            external_job_id TEXT,
            script_path TEXT NOT NULL,
            stdout_path TEXT NOT NULL,
            stderr_path TEXT NOT NULL,
            sentinel_path TEXT NOT NULL,
            working_dir TEXT NOT NULL,
            project_workspace_root TEXT,
            server_workspace_root TEXT,
            stage_summary TEXT,
            exit_code INTEGER,
            raw_status TEXT,
            error_message TEXT,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            finished_at TEXT
         );
         CREATE INDEX IF NOT EXISTS idx_hpc_jobs_created_at ON hpc_jobs(created_at DESC);
         CREATE TABLE IF NOT EXISTS linked_workspaces (
            workspace_root TEXT PRIMARY KEY,
            server_workspace_root TEXT NOT NULL,
            server_root TEXT,
            source_kind TEXT NOT NULL,
            linked_at TEXT NOT NULL
         );",
    )?;
    Ok(())
}

fn row_to_job(row: &rusqlite::Row<'_>) -> rusqlite::Result<JobRecord> {
    let kind_str: String = row.get(1)?;
    let state_str: String = row.get(3)?;
    let sched_str: String = row.get(4)?;
    let metadata_str: String = row.get(19)?;
    let scheduler_kind = match sched_str.as_str() {
        "donau" => SchedulerKind::Donau,
        "slurm" => SchedulerKind::Slurm,
        "lsf" => SchedulerKind::Lsf,
        "pbs" => SchedulerKind::Pbs,
        "sge" => SchedulerKind::Sge,
        "manual" => SchedulerKind::Manual,
        "custom" => SchedulerKind::Custom,
        _ => SchedulerKind::Local,
    };
    Ok(JobRecord {
        id: row.get(0)?,
        kind: JobKind::from_str(&kind_str),
        title: row.get(2)?,
        state: JobState::from_str(&state_str),
        scheduler_kind,
        profile_id: row.get(5)?,
        profile_name: row.get(6)?,
        external_job_id: row.get(7)?,
        script_path: row.get(8)?,
        stdout_path: row.get(9)?,
        stderr_path: row.get(10)?,
        sentinel_path: row.get(11)?,
        working_dir: row.get(12)?,
        project_workspace_root: row.get(13)?,
        server_workspace_root: row.get(14)?,
        stage_summary: row.get(15)?,
        exit_code: row.get(16)?,
        raw_status: row.get(17)?,
        error_message: row.get(18)?,
        metadata: serde_json::from_str(&metadata_str).unwrap_or_else(|_| json!({})),
        created_at: row.get(20)?,
        updated_at: row.get(21)?,
        finished_at: row.get(22)?,
    })
}

fn local_max_concurrent() -> usize {
    std::env::var("CGAT_LOCAL_MAX_CONCURRENT")
        .ok()
        .and_then(|v| v.trim().parse::<usize>().ok())
        .filter(|&n| n >= 1)
        .unwrap_or(1)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::scheduler::{CustomSchedulerConfig, detect_environment};

    #[test]
    fn local_heavy_jobs_queue_serially_and_promote_automatically() {
        let dir = tempfile::tempdir().unwrap();
        let mut env = detect_environment(None);
        env.is_cluster_environment = false;
        env.default_scheduler = SchedulerKind::Local;
        let profiles = ProfileStore::load_or_init(dir.path(), &env).unwrap();
        let (tx, _rx) = broadcast::channel(32);
        let manager = JobManager::open(dir.path(), profiles, env, tx).unwrap();
        let local = manager.profiles().default_profile().unwrap();

        let make_spec = |id: &str, body: &str| {
            let sdir = manager.jobs_root().join(id);
            fs::create_dir_all(&sdir).unwrap();
            JobSpec {
                id: id.into(),
                kind: JobKind::ServerPipeline,
                title: id.into(),
                job_name: id.into(),
                working_dir: sdir.clone(),
                script_dir: sdir,
                body_commands: body.into(),
                project_workspace_root: None,
                server_workspace_root: None,
                metadata: json!({}),
            }
        };

        let j1 = manager
            .submit_job(make_spec("local-q1", "sleep 0.4 && echo job1-ok"), &local, None)
            .unwrap();
        let j2 = manager
            .submit_job(make_spec("local-q2", "echo job2-ok"), &local, None)
            .unwrap();
        assert_eq!(j1.state, JobState::Running);
        assert_eq!(j2.state, JobState::Queued);
        assert_eq!(j2.external_job_id.as_deref(), Some("local-queued"));

        for _ in 0..50 {
            let _ = manager.poll_active_jobs_once();
            let s1 = manager.get_job(&j1.id).unwrap().unwrap();
            let s2 = manager.get_job(&j2.id).unwrap().unwrap();
            if s1.state == JobState::Succeeded && s2.state == JobState::Succeeded {
                let log2 = manager.read_job_log(&j2.id, "stdout", 4096).unwrap();
                assert!(log2.content.contains("job2-ok"));
                return;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        panic!("queued local jobs did not both finish in time");
    }

    #[test]
    fn manual_external_script_tracks_sentinel_and_logs() {
        let dir = tempfile::tempdir().unwrap();
        let env = detect_environment(None);
        let profiles = ProfileStore::load_or_init(dir.path(), &env).unwrap();
        let (tx, _rx) = broadcast::channel(32);
        let manager = JobManager::open(dir.path(), profiles, env, tx).unwrap();
        let manual = SchedulerProfile {
            id: "manual-1".into(),
            name: "Manual External".into(),
            kind: SchedulerKind::Manual,
            is_default: false,
            queue: String::new(),
            cpus: 4,
            memory_gb: 0,
            walltime: String::new(),
            account: String::new(),
            arch_hint: String::new(),
            conda_env: String::new(),
            setup_commands: vec![],
            extra_directives: vec![],
            custom: None,
            allow_local_on_cluster: false,
        };
        let sdir = manager.jobs_root().join("manual-job-1");
        fs::create_dir_all(&sdir).unwrap();
        let job = manager
            .submit_job(
                JobSpec {
                    id: "manual-job-1".into(),
                    kind: JobKind::ServerPipeline,
                    title: "Manual Test".into(),
                    job_name: "manual_test".into(),
                    working_dir: sdir.clone(),
                    script_dir: sdir,
                    body_commands: "echo external-scheduler-ran".into(),
                    project_workspace_root: None,
                    server_workspace_root: None,
                    metadata: json!({}),
                },
                &manual,
                None,
            )
            .unwrap();
        assert_eq!(job.state, JobState::Queued);
        assert_eq!(job.external_job_id.as_deref(), Some("manual-external"));

        // Simulate user running the generated script via any unknown external scheduler
        let status = std::process::Command::new("bash")
            .arg(&job.script_path)
            .status()
            .unwrap();
        assert!(status.success());

        manager.poll_active_jobs_once().unwrap();
        let latest = manager.get_job(&job.id).unwrap().unwrap();
        assert_eq!(latest.state, JobState::Succeeded);
        let log = manager.read_job_log(&job.id, "stdout", 4096).unwrap();
        assert!(log.content.contains("external-scheduler-ran"));
    }

    #[test]
    fn one_line_custom_scheduler_works_without_status_or_cancel_cmd() {
        let dir = tempfile::tempdir().unwrap();
        let env = detect_environment(None);
        let profiles = ProfileStore::load_or_init(dir.path(), &env).unwrap();
        let (tx, _rx) = broadcast::channel(32);
        let manager = JobManager::open(dir.path(), profiles, env, tx).unwrap();
        let custom = manager
            .profiles()
            .upsert(SchedulerProfile {
                id: "custom-1line".into(),
                name: "One-line Custom".into(),
                kind: SchedulerKind::Custom,
                is_default: false,
                queue: String::new(),
                cpus: 2,
                memory_gb: 0,
                walltime: String::new(),
                account: String::new(),
                arch_hint: String::new(),
                conda_env: String::new(),
                setup_commands: vec![],
                extra_directives: vec![],
                custom: Some(CustomSchedulerConfig {
                    submit_cmd: "bash {{script}} > {{stdout}} 2> {{stderr}}".into(),
                    status_cmd: String::new(),
                    cancel_cmd: String::new(),
                    job_id_regex: String::new(),
                    ..CustomSchedulerConfig::default()
                }),
                allow_local_on_cluster: false,
            })
            .unwrap();

        let job = manager.submit_dry_run_probe(Some(&custom.id)).unwrap();
        manager.poll_active_jobs_once().unwrap();
        let latest = manager.get_job(&job.id).unwrap().unwrap();
        assert_eq!(latest.state, JobState::Succeeded);
    }

    #[test]
    fn runs_local_dry_run_probe_and_links_workspaces() {
        let dir = tempfile::tempdir().unwrap();
        let env = detect_environment(None);
        let profiles = ProfileStore::load_or_init(dir.path(), &env).unwrap();
        let (tx, _rx) = broadcast::channel(32);
        let manager = JobManager::open(dir.path(), profiles, env, tx).unwrap();

        let local = manager
            .profiles()
            .upsert(SchedulerProfile {
                id: "local-test".into(),
                name: "Local Test".into(),
                kind: SchedulerKind::Local,
                is_default: false,
                queue: String::new(),
                cpus: 1,
                memory_gb: 1,
                walltime: "00:05:00".into(),
                account: String::new(),
                arch_hint: String::new(),
                conda_env: String::new(),
                setup_commands: vec![],
                extra_directives: vec![],
                custom: None,
                allow_local_on_cluster: false,
            })
            .unwrap();

        let job = manager.submit_dry_run_probe(Some(&local.id)).unwrap();
        assert_eq!(job.kind, JobKind::DryRunProbe);

        // Wait briefly for the 1-line bash echo probe to write exit sentinel
        for _ in 0..30 {
            let _ = manager.poll_active_jobs_once();
            if let Some(latest) = manager.get_job(&job.id).unwrap()
                && latest.state.is_terminal()
            {
                assert_eq!(latest.state, JobState::Succeeded);
                assert_eq!(latest.exit_code, Some(0));
                let log = manager.read_job_log(&job.id, "stdout", 8192).unwrap();
                assert!(log.content.contains("scheduler_profile_ok=true"));
                break;
            }
            std::thread::sleep(Duration::from_millis(100));
        }

        let linked = manager
            .link_server_workspace("/gpm/ws1", "/server/ws1", Some("/opt/server"), "extracted")
            .unwrap();
        assert_eq!(linked.server_workspace_root, "/server/ws1");
        assert_eq!(
            manager
                .get_linked_server_workspace("/gpm/ws1")
                .unwrap()
                .unwrap()
                .server_root
                .as_deref(),
            Some("/opt/server")
        );
    }
}
