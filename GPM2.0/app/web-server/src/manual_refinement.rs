use std::fs;
use std::path::{Path, PathBuf};

use anyhow::{Context, Result, anyhow, bail};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use uuid::Uuid;

use crate::fs_browse::expand_tilde;
use crate::rpc::WorkspaceWriteLocks;
use crate::scheduler::adapters::shell_quote;
use crate::scheduler::jobs::JobManager;
use crate::scheduler::{JobKind, JobRecord, JobSpec, JobState};

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SubmitManualRefinementRequest {
    pub workspace_root: String,
    pub project_id: i64,
    pub request: Value,
    #[serde(default)]
    pub server_workspace_root: Option<String>,
    #[serde(default)]
    pub profile_id: Option<String>,
    #[serde(default)]
    pub hifi_override: Vec<String>,
    #[serde(default)]
    pub ont_override: Vec<String>,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SubmitManualRefinementResponse {
    pub job: JobRecord,
    pub batch_sha256: String,
    pub loci: usize,
    pub tasks: usize,
    pub tasks_zip_path: String,
    pub server_workspace_root: String,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ManualRefinementAutoImportOutcome {
    pub job_id: String,
    pub workspace_root: String,
    pub project_id: i64,
    pub delivery_zip_path: String,
    pub imported: Value,
}

pub async fn submit_manual_refinement_job(
    req: SubmitManualRefinementRequest,
    server_root: Option<&Path>,
    jobs: &JobManager,
    write_locks: &WorkspaceWriteLocks,
) -> Result<SubmitManualRefinementResponse> {
    let workspace_root = req.workspace_root.trim().to_string();
    if workspace_root.is_empty() {
        bail!("workspaceRoot 不能为空");
    }

    // Resolve linked Server workspace (explicit param overrides stored link).
    let server_ws_str = if let Some(explicit) = req
        .server_workspace_root
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        let expanded = expand_tilde(explicit).to_string_lossy().into_owned();
        let _ = jobs.link_server_workspace(
            &workspace_root,
            &expanded,
            server_root.map(|p| p.to_string_lossy()).as_deref(),
            "manual_linked",
        );
        expanded
    } else if let Some(link) = jobs.get_linked_server_workspace(&workspace_root)? {
        link.server_workspace_root
    } else {
        bail!(
            "SERVER_WORKSPACE_NOT_LINKED: 当前项目尚未关联服务器上的 CGAT Server 工作区目录，请先选择对应的 Server 工作区。"
        );
    };

    let server_ws = PathBuf::from(&server_ws_str);
    if !server_ws.is_dir() {
        bail!("关联的 Server 工作区不存在或不是目录: {}", server_ws.display());
    }

    let refine_py = locate_refine_script(&server_ws, server_root).ok_or_else(|| {
        anyhow!(
            "无法在 Server 工作区 ({}) 或 Server 安装目录中找到 refine.py",
            server_ws.display()
        )
    })?;

    let profile = match req
        .profile_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        Some(id) => jobs
            .profiles()
            .get(id)
            .ok_or_else(|| anyhow!("找不到指定的调度器 Profile: {id}"))?,
        None => jobs
            .profiles()
            .default_profile()
            .ok_or_else(|| anyhow!("没有可用的调度器 Profile"))?,
    };

    let job_id = format!("mref-{}", &Uuid::new_v4().to_string()[..8]);
    let job_dir = server_ws.join(".gpm_jobs").join("manual").join(&job_id);
    fs::create_dir_all(&job_dir)
        .with_context(|| format!("failed to create {}", job_dir.display()))?;
    let tasks_zip_path = job_dir.join("refine-tasks.zip");
    let refine_stdout_path = job_dir.join("refine_stdout.json");

    // Step 1: Export refine-tasks.zip directly via existing backend contract under workspace write lock.
    let parsed_request: gpm_next_backend::degap_jobs::ManualRefinementRequest =
        serde_json::from_value(req.request.clone())
            .context("manual refinement request payload is invalid")?;
    let ws_lock = write_locks.lock_for(&workspace_root);
    let summary = {
        let _guard = ws_lock.lock().await;
        let ws_clone = workspace_root.clone();
        let pid = req.project_id;
        let out_clone = tasks_zip_path.clone();
        tokio::task::spawn_blocking(move || {
            gpm_next_backend::degap_jobs::export_manual_refinement(
                Path::new(&ws_clone),
                pid,
                &out_clone,
                &parsed_request,
            )
        })
        .await
        .map_err(|e| anyhow!("export_manual_refinement worker failed: {e}"))??
    };

    // Step 2: Render compute-node refine.py invocation capturing structured JSON stdout.
    let mut cmd_parts = vec![
        "python3".to_string(),
        "-I".to_string(),
        "-B".to_string(),
        shell_quote(&refine_py.to_string_lossy()),
        shell_quote(&tasks_zip_path.to_string_lossy()),
    ];
    for h in &req.hifi_override {
        let t = h.trim();
        if !t.is_empty() {
            cmd_parts.push("--hifi".into());
            cmd_parts.push(shell_quote(&expand_tilde(t).to_string_lossy()));
        }
    }
    for o in &req.ont_override {
        let t = o.trim();
        if !t.is_empty() {
            cmd_parts.push("--ont".into());
            cmd_parts.push(shell_quote(&expand_tilde(t).to_string_lossy()));
        }
    }
    let refine_cmd = cmd_parts.join(" ");
    let stdout_json_q = shell_quote(&refine_stdout_path.to_string_lossy());
    let body_commands = [
        format!("set +e"),
        format!("{refine_cmd} > {stdout_json_q}"),
        "REFINE_RC=$?".to_string(),
        format!("if [ -s {stdout_json_q} ]; then cat {stdout_json_q}; fi"),
        "exit $REFINE_RC".to_string(),
    ]
    .join("\n");

    let short_batch = summary
        .batch_sha256
        .chars()
        .take(12)
        .collect::<String>();
    let spec = JobSpec {
        id: job_id.clone(),
        kind: JobKind::ManualRefinement,
        title: format!(
            "手动精修批次 {short_batch}（{} 位点 / {} 任务）",
            summary.loci, summary.tasks
        ),
        job_name: format!("gpm_mref_{short_batch}"),
        working_dir: server_ws.clone(),
        script_dir: job_dir.clone(),
        body_commands,
        project_workspace_root: Some(workspace_root.clone()),
        server_workspace_root: Some(server_ws_str.clone()),
        metadata: json!({
            "workspaceRoot": workspace_root,
            "projectId": req.project_id,
            "serverWorkspaceRoot": server_ws_str,
            "tasksZipPath": tasks_zip_path.to_string_lossy(),
            "refineStdoutPath": refine_stdout_path.to_string_lossy(),
            "batchSha256": summary.batch_sha256,
            "lociCount": summary.loci,
            "tasksCount": summary.tasks,
            "autoImportStatus": "pending",
        }),
    };

    let job = jobs.submit_job(spec, &profile, None)?;
    Ok(SubmitManualRefinementResponse {
        job,
        batch_sha256: summary.batch_sha256,
        loci: summary.loci,
        tasks: summary.tasks,
        tasks_zip_path: tasks_zip_path.to_string_lossy().into_owned(),
        server_workspace_root: server_ws_str,
    })
}

pub fn locate_refine_script(server_ws: &Path, server_root: Option<&Path>) -> Option<PathBuf> {
    for rel in [".lib/tools/refine.py", ".runtime/prepared/tools/refine.py", ".prepare_lib/tools/refine.py"] {
        let p = server_ws.join(rel);
        if p.is_file() {
            return Some(p);
        }
    }
    if let Some(srv) = server_root {
        let p = srv.join("tools").join("refine.py");
        if p.is_file() {
            return Some(p);
        }
    }
    None
}

pub fn extract_delivery_zip_from_stdout(stdout_path: &Path) -> Result<PathBuf> {
    let raw = fs::read_to_string(stdout_path)
        .with_context(|| format!("failed to read {}", stdout_path.display()))?;
    // Scan from last non-empty JSON line upward (in case setup scripts echoed anything before JSON).
    for line in raw.lines().rev() {
        let trimmed = line.trim();
        if !trimmed.starts_with('{') {
            continue;
        }
        if let Ok(val) = serde_json::from_str::<Value>(trimmed)
            && let Some(delivery) = val.get("delivery").and_then(Value::as_str)
            && !delivery.trim().is_empty()
        {
            return Ok(PathBuf::from(delivery.trim()));
        }
    }
    bail!(
        "refine.py 输出 ({}) 中未找到有效的 delivery 结果包路径",
        stdout_path.display()
    )
}

/// Imports a completed manual refinement job's delivery archive back into its GPM project
/// using the exact existing SHA-256 & policy-verified backend importer.
pub fn try_import_manual_refinement_job(
    job: &JobRecord,
) -> Result<ManualRefinementAutoImportOutcome> {
    if job.kind != JobKind::ManualRefinement {
        bail!("作业 {} 不是手动精修作业", job.id);
    }
    // Exit code 0 = all loci succeeded; exit code 1 = refine.py still published partial results.
    let eligible_state = matches!(job.state, JobState::Succeeded)
        || (matches!(job.state, JobState::Failed) && job.exit_code == Some(1));
    if !eligible_state {
        bail!("作业 {} 当前状态 ({:?}) 尚不可回流导入", job.id, job.state);
    }

    let workspace_root = job
        .metadata
        .get("workspaceRoot")
        .and_then(Value::as_str)
        .or(job.project_workspace_root.as_deref())
        .ok_or_else(|| anyhow!("作业 {} 缺少 workspaceRoot 元数据", job.id))?
        .to_string();
    let project_id = job
        .metadata
        .get("projectId")
        .and_then(Value::as_i64)
        .ok_or_else(|| anyhow!("作业 {} 缺少 projectId 元数据", job.id))?;
    let stdout_path_str = job
        .metadata
        .get("refineStdoutPath")
        .and_then(Value::as_str)
        .unwrap_or(&job.stdout_path);

    let delivery_zip = extract_delivery_zip_from_stdout(Path::new(stdout_path_str))?;
    if !delivery_zip.is_file() {
        bail!("精修结果包不存在: {}", delivery_zip.display());
    }

    let imported = if let Some(automatic) =
        gpm_next_backend::grt_package::import_auto_patch_if_recognized(
            Path::new(&workspace_root),
            project_id,
            &delivery_zip,
        )? {
        automatic
    } else {
        let res = gpm_next_backend::degap_jobs::import_manual_refinement_results(
            Path::new(&workspace_root),
            project_id,
            &delivery_zip,
        )?;
        serde_json::to_value(res)?
    };

    Ok(ManualRefinementAutoImportOutcome {
        job_id: job.id.clone(),
        workspace_root,
        project_id,
        delivery_zip_path: delivery_zip.to_string_lossy().into_owned(),
        imported,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts_delivery_zip_path_from_refine_stdout_json() {
        let dir = tempfile::tempdir().unwrap();
        let stdout_file = dir.path().join("refine_stdout.json");
        fs::write(
            &stdout_file,
            "some setup banner\n{\"delivery\":\"/work/run1/07_delivery/sample.manual-abc.zip\",\"results\":[]}\n",
        )
        .unwrap();
        let found = extract_delivery_zip_from_stdout(&stdout_file).unwrap();
        assert_eq!(
            found,
            PathBuf::from("/work/run1/07_delivery/sample.manual-abc.zip")
        );
    }

    #[test]
    fn locates_workspace_matched_refine_script_first() {
        let dir = tempfile::tempdir().unwrap();
        let ws = dir.path().join("ws");
        let srv = dir.path().join("srv");
        fs::create_dir_all(ws.join(".lib/tools")).unwrap();
        fs::create_dir_all(srv.join("tools")).unwrap();
        fs::write(ws.join(".lib/tools/refine.py"), "# ws").unwrap();
        fs::write(srv.join("tools/refine.py"), "# srv").unwrap();

        let resolved = locate_refine_script(&ws, Some(&srv)).unwrap();
        assert_eq!(resolved, ws.join(".lib/tools/refine.py"));
    }
}
