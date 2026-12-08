use std::path::Path;
use std::process::Command;

use anyhow::{Result, anyhow, bail};
use serde::{Deserialize, Serialize};
use serde_json::json;
use uuid::Uuid;

use crate::scheduler::adapters::shell_quote;
use crate::scheduler::jobs::JobManager;
use crate::scheduler::{JobKind, JobRecord, JobSpec, SchedulerKind, SchedulerProfile, find_binary};

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DetectedTool {
    pub name: String,
    pub category: String,
    pub path: String,
    pub version: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct GitRepoStatus {
    pub is_git_repo: bool,
    pub repo_root: Option<String>,
    pub branch: Option<String>,
    pub commit_short: Option<String>,
    pub commit_date: Option<String>,
    pub remote_url: Option<String>,
    pub dirty: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ManagedEnvStatus {
    pub env_name: String,
    pub installed: bool,
    pub env_prefix: Option<String>,
    pub preferred_manager: Option<String>,
    pub activation_command: Option<String>,
    pub install_script: Option<String>,
    pub update_script: Option<String>,
    pub server_root: Option<String>,
    pub server_version: Option<String>,
    pub env_managers: Vec<DetectedTool>,
    pub vcs_tools: Vec<DetectedTool>,
    pub container_tools: Vec<DetectedTool>,
    pub git_status: GitRepoStatus,
    pub checked_at: String,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EnvActionRequest {
    pub action: String, // "check" | "install" | "update" | "git_pull"
    #[serde(default)]
    pub manager: Option<String>, // "auto" | "mamba" | "micromamba" | "conda"
    #[serde(default)]
    pub telomere_tools: Option<String>,
    #[serde(default)]
    pub profile_id: Option<String>,
    #[serde(default)]
    pub run_on_local: Option<bool>,
}

pub fn probe_managed_environment(server_root: Option<&Path>, env_name: &str) -> ManagedEnvStatus {
    let mut env_managers = Vec::new();
    for (name, ver_args) in [
        ("mamba", &["--version"][..]),
        ("micromamba", &["--version"][..]),
        ("conda", &["--version"][..]),
    ] {
        if let Some(path) = find_env_manager_binary(name) {
            env_managers.push(DetectedTool {
                name: name.to_string(),
                category: "env_manager".to_string(),
                version: probe_version_line(&path, ver_args),
                path,
            });
        }
    }
    if let Some(module_cmd) = detect_module_system() {
        env_managers.push(module_cmd);
    }

    let mut vcs_tools = Vec::new();
    for (name, ver_args) in [
        ("git", &["--version"][..]),
        ("gh", &["--version"][..]),
        ("svn", &["--version", "--quiet"][..]),
        ("hg", &["--version"][..]),
        ("python3", &["--version"][..]),
    ] {
        if let Some(path) = find_binary(name) {
            vcs_tools.push(DetectedTool {
                name: name.to_string(),
                category: "vcs".to_string(),
                version: probe_version_line(&path, ver_args),
                path,
            });
        }
    }

    let mut container_tools = Vec::new();
    for (name, ver_args) in [
        ("apptainer", &["--version"][..]),
        ("singularity", &["--version"][..]),
        ("docker", &["--version"][..]),
    ] {
        if let Some(path) = find_binary(name) {
            container_tools.push(DetectedTool {
                name: name.to_string(),
                category: "container".to_string(),
                version: probe_version_line(&path, ver_args),
                path,
            });
        }
    }

    let preferred_manager = env_managers
        .iter()
        .find(|t| matches!(t.name.as_str(), "mamba" | "micromamba" | "conda"))
        .map(|t| t.name.clone());

    let env_prefix = locate_managed_env_prefix(env_name, &env_managers);
    let installed = env_prefix.is_some();
    let activation_command = build_activation_command(
        env_name,
        preferred_manager.as_deref(),
        env_prefix.as_deref(),
        &env_managers,
    );

    let install_script = server_root
        .map(|p| p.join("install.sh"))
        .filter(|p| p.is_file())
        .map(|p| p.to_string_lossy().into_owned());
    let update_script = server_root
        .map(|p| p.join("update.sh"))
        .filter(|p| p.is_file())
        .map(|p| p.to_string_lossy().into_owned());
    let git_status = probe_git_status(server_root);
    let server_version = read_server_version(server_root);

    ManagedEnvStatus {
        env_name: env_name.to_string(),
        installed,
        env_prefix,
        preferred_manager,
        activation_command,
        install_script,
        update_script,
        server_root: server_root.map(|p| p.to_string_lossy().into_owned()),
        server_version,
        env_managers,
        vcs_tools,
        container_tools,
        git_status,
        checked_at: chrono::Utc::now().to_rfc3339(),
    }
}

pub fn build_activation_command(
    env_name: &str,
    preferred_manager: Option<&str>,
    env_prefix: Option<&str>,
    managers: &[DetectedTool],
) -> Option<String> {
    let trimmed = env_name.trim();
    if trimmed.is_empty() {
        return None;
    }
    let mgr_tool = preferred_manager
        .and_then(|m| managers.iter().find(|t| t.name == m))
        .or_else(|| {
            managers
                .iter()
                .find(|t| matches!(t.name.as_str(), "mamba" | "micromamba" | "conda"))
        });

    if let Some(tool) = mgr_tool {
        match tool.name.as_str() {
            "micromamba" => {
                let target = env_prefix.unwrap_or(trimmed);
                return Some(format!(
                    "eval \"$({} shell hook -s bash)\" && micromamba activate {}",
                    shell_quote(&tool.path),
                    shell_quote(target)
                ));
            }
            "mamba" => {
                return Some(format!(
                    "eval \"$({} shell hook --shell bash)\" && mamba activate {}",
                    shell_quote(&tool.path),
                    shell_quote(trimmed)
                ));
            }
            "conda" => {
                return Some(format!(
                    "eval \"$({} shell.bash hook)\" && conda activate {}",
                    shell_quote(&tool.path),
                    shell_quote(trimmed)
                ));
            }
            _ => {}
        }
    }

    // Fallback when prefix exists directly on PATH
    if let Some(prefix) = env_prefix {
        let bin_dir = Path::new(prefix).join("bin");
        return Some(format!(
            "export PATH={}:$PATH",
            shell_quote(&bin_dir.to_string_lossy())
        ));
    }
    None
}

pub fn submit_environment_action(
    jobs: &JobManager,
    server_root: Option<&Path>,
    req: &EnvActionRequest,
) -> Result<JobRecord> {
    let srv = server_root.ok_or_else(|| {
        anyhow!("未配置 CGAT Server 根目录（请启动 gpm-web 时传 --server-root /path/to/GPM2.0/server）")
    })?;

    // Guard against mutating the runtime environment while production compute jobs are active.
    if matches!(req.action.as_str(), "install" | "update" | "git_pull") {
        let active_compute: Vec<_> = jobs
            .list_jobs(100)?
            .into_iter()
            .filter(|j| {
                !j.state.is_terminal()
                    && matches!(
                        j.kind,
                        JobKind::ServerPipeline
                            | JobKind::ServerResume
                            | JobKind::ManualRefinement
                            | JobKind::WorkspaceImport
                    )
            })
            .collect();
        if !active_compute.is_empty() {
            bail!(
                "ENV_UPDATE_BUSY: 当前有 {} 个正在运行/排队的分析或精修作业，禁止在作业执行期间安装或更新环境。请等待完成或先取消相关作业。",
                active_compute.len()
            );
        }
    }

    let manager_arg = req
        .manager
        .as_deref()
        .map(str::trim)
        .filter(|m| !m.is_empty() && *m != "auto")
        .map(|m| match m {
            "mamba" | "micromamba" | "conda" => Ok(format!(" --manager {m}")),
            other => bail!("不支持的包管理器: {other}"),
        })
        .transpose()?
        .unwrap_or_default();

    let (kind, title, body_commands) = match req.action.as_str() {
        "check" => {
            let script = srv.join("install.sh");
            if !script.is_file() {
                bail!("未找到 {}", script.display());
            }
            (
                JobKind::EnvCheck,
                "cgat-server 环境健康检查 (install.sh --check)".to_string(),
                format!(
                    "bash {} --check{}",
                    shell_quote(&script.to_string_lossy()),
                    manager_arg
                ),
            )
        }
        "install" => {
            let script = srv.join("install.sh");
            if !script.is_file() {
                bail!("未找到 {}", script.display());
            }
            let tel_arg = req
                .telomere_tools
                .as_deref()
                .map(str::trim)
                .filter(|t| !t.is_empty())
                .map(|t| format!(" --telomere-tools {}", shell_quote(t)))
                .unwrap_or_default();
            (
                JobKind::EnvInstall,
                "安装 / 修复 cgat-server 运行环境 (install.sh)".to_string(),
                format!(
                    "bash {}{}{}",
                    shell_quote(&script.to_string_lossy()),
                    manager_arg,
                    tel_arg
                ),
            )
        }
        "update" => {
            let script = srv.join("update.sh");
            if !script.is_file() {
                bail!("未找到 {}", script.display());
            }
            (
                JobKind::ServerUpdate,
                "检查并更新 CGAT Server 版本 (update.sh)".to_string(),
                format!("bash {}", shell_quote(&script.to_string_lossy())),
            )
        }
        "git_pull" => {
            let git_status = probe_git_status(Some(srv));
            if !git_status.is_git_repo {
                bail!("当前 Server 目录不在 Git 仓库中，无法执行 git pull（请使用 update.sh）");
            }
            if git_status.dirty {
                bail!("当前 Git 工作区存在未提交改动，已阻止自动 git pull 以防覆盖本地修改。");
            }
            let repo_root = git_status
                .repo_root
                .unwrap_or_else(|| srv.to_string_lossy().into_owned());
            (
                JobKind::ServerUpdate,
                format!(
                    "Git 更新代码版本 ({})",
                    git_status.branch.as_deref().unwrap_or("HEAD")
                ),
                format!(
                    "cd {} && git fetch --tags --prune && git pull --ff-only && git rev-parse --short HEAD",
                    shell_quote(&repo_root)
                ),
            )
        }
        other => bail!("不支持的环境维护动作: {other}"),
    };

    // Environment installation/check/update normally runs on the login/head node (which has
    // network access for conda/git), unless user explicitly chooses a cluster profile.
    let profile = if req.run_on_local.unwrap_or(true) && req.profile_id.as_deref().map(str::trim).unwrap_or("").is_empty() {
        SchedulerProfile {
            id: "env-maintenance-local".into(),
            name: "环境维护执行 (Local)".into(),
            kind: SchedulerKind::Local,
            is_default: false,
            queue: String::new(),
            cpus: 4,
            memory_gb: 8,
            walltime: "02:00:00".into(),
            account: String::new(),
            arch_hint: std::env::consts::ARCH.to_string(),
            conda_env: String::new(),
            setup_commands: vec![],
            extra_directives: vec![],
            custom: None,
            allow_local_on_cluster: true,
        }
    } else if let Some(pid) = req.profile_id.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
        jobs.profiles()
            .get(pid)
            .ok_or_else(|| anyhow!("找不到指定的调度器 Profile: {pid}"))?
    } else {
        jobs.profiles()
            .default_profile()
            .ok_or_else(|| anyhow!("没有可用的调度器 Profile"))?
    };

    let id = format!("env-{}-{}", req.action, &Uuid::new_v4().to_string()[..8]);
    let script_dir = jobs.jobs_root().join(&id);
    std::fs::create_dir_all(&script_dir)?;

    let spec = JobSpec {
        id: id.clone(),
        kind,
        title,
        job_name: format!("gpm_{id}"),
        working_dir: srv.to_path_buf(),
        script_dir,
        body_commands,
        project_workspace_root: None,
        server_workspace_root: None,
        metadata: json!({
            "envAction": req.action,
            "manager": req.manager,
            "serverRoot": srv.to_string_lossy(),
        }),
    };

    jobs.submit_job(spec, &profile, None)
}

fn find_env_manager_binary(name: &str) -> Option<String> {
    if let Some(found) = find_binary(name) {
        return Some(found);
    }
    let home = std::env::var("HOME").ok()?;
    let candidates = match name {
        "micromamba" => vec![
            format!("{home}/.local/bin/micromamba"),
            format!("{home}/bin/micromamba"),
            format!("{home}/micromamba/bin/micromamba"),
        ],
        "mamba" => vec![
            format!("{home}/miniforge3/bin/mamba"),
            format!("{home}/mambaforge/bin/mamba"),
            format!("{home}/miniconda3/bin/mamba"),
            format!("{home}/anaconda3/bin/mamba"),
        ],
        "conda" => vec![
            format!("{home}/miniforge3/bin/conda"),
            format!("{home}/mambaforge/bin/conda"),
            format!("{home}/miniconda3/bin/conda"),
            format!("{home}/anaconda3/bin/conda"),
        ],
        _ => vec![],
    };
    candidates.into_iter().find(|p| Path::new(p).is_file())
}

fn detect_module_system() -> Option<DetectedTool> {
    if let Ok(lmod) = std::env::var("LMOD_CMD")
        && Path::new(&lmod).is_file()
    {
        return Some(DetectedTool {
            name: "module (Lmod)".into(),
            category: "env_manager".into(),
            path: lmod,
            version: std::env::var("LMOD_VERSION").ok(),
        });
    }
    if let Ok(modcmd) = std::env::var("MODULESHOME")
        && Path::new(&modcmd).exists()
    {
        return Some(DetectedTool {
            name: "module (EnvModules)".into(),
            category: "env_manager".into(),
            path: modcmd,
            version: None,
        });
    }
    None
}

fn locate_managed_env_prefix(env_name: &str, managers: &[DetectedTool]) -> Option<String> {
    if let Ok(active_prefix) = std::env::var("CONDA_PREFIX")
        && Path::new(&active_prefix)
            .file_name()
            .and_then(|n| n.to_str())
            == Some(env_name)
        && Path::new(&active_prefix).is_dir()
    {
        return Some(active_prefix);
    }

    if let Ok(home) = std::env::var("HOME") {
        let common = [
            format!("{home}/.local/share/micromamba/envs/{env_name}"),
            format!("{home}/micromamba/envs/{env_name}"),
            format!("{home}/miniforge3/envs/{env_name}"),
            format!("{home}/mambaforge/envs/{env_name}"),
            format!("{home}/miniconda3/envs/{env_name}"),
            format!("{home}/anaconda3/envs/{env_name}"),
            format!("{home}/.conda/envs/{env_name}"),
        ];
        for cand in common {
            if Path::new(&cand).join("bin").is_dir() {
                return Some(cand);
            }
        }
    }

    // Query detected conda/mamba/micromamba env list as fallback
    for mgr in managers {
        let args: &[&str] = match mgr.name.as_str() {
            "conda" | "mamba" | "micromamba" => &["env", "list"],
            _ => continue,
        };
        if let Ok(out) = Command::new(&mgr.path).args(args).output()
            && out.status.success()
        {
            let text = String::from_utf8_lossy(&out.stdout);
            for line in text.lines() {
                let trimmed = line.trim();
                if trimmed.is_empty() || trimmed.starts_with('#') {
                    continue;
                }
                let cols: Vec<&str> = trimmed.split_whitespace().collect();
                if cols.len() >= 2 && cols[0] == env_name {
                    let prefix = cols.last().copied().unwrap_or("");
                    if Path::new(prefix).is_dir() {
                        return Some(prefix.to_string());
                    }
                }
            }
        }
    }
    None
}

fn probe_git_status(server_root: Option<&Path>) -> GitRepoStatus {
    let empty = GitRepoStatus {
        is_git_repo: false,
        repo_root: None,
        branch: None,
        commit_short: None,
        commit_date: None,
        remote_url: None,
        dirty: false,
    };
    let Some(dir) = server_root.filter(|p| p.is_dir()) else {
        return empty;
    };
    let Some(git) = find_binary("git") else {
        return empty;
    };
    let run = |args: &[&str]| -> Option<String> {
        let out = Command::new(&git).current_dir(dir).args(args).output().ok()?;
        if !out.status.success() {
            return None;
        }
        let s = String::from_utf8_lossy(&out.stdout).trim().to_string();
        (!s.is_empty()).then_some(s)
    };
    let Some(repo_root) = run(&["rev-parse", "--show-toplevel"]) else {
        return empty;
    };
    let branch = run(&["rev-parse", "--abbrev-ref", "HEAD"]);
    let commit_short = run(&["rev-parse", "--short", "HEAD"]);
    let commit_date = run(&["log", "-1", "--format=%ci"]);
    let remote_url = run(&["remote", "get-url", "origin"]);
    let dirty = run(&["status", "--porcelain"]).is_some();
    GitRepoStatus {
        is_git_repo: true,
        repo_root: Some(repo_root),
        branch,
        commit_short,
        commit_date,
        remote_url,
        dirty,
    }
}

fn read_server_version(server_root: Option<&Path>) -> Option<String> {
    let srv = server_root?;
    for rel in ["VERSION", "contracts/server-version.txt"] {
        let p = srv.join(rel);
        if let Ok(text) = std::fs::read_to_string(&p) {
            let trimmed = text.trim();
            if !trimmed.is_empty() {
                return Some(trimmed.to_string());
            }
        }
    }
    None
}

fn probe_version_line(bin: &str, args: &[&str]) -> Option<String> {
    let out = Command::new(bin).args(args).output().ok()?;
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    stdout
        .lines()
        .chain(stderr.lines())
        .map(str::trim)
        .find(|line| !line.is_empty())
        .map(ToString::to_string)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    #[test]
    fn builds_activation_command_for_mamba_micromamba_and_conda() {
        let mamba = vec![DetectedTool {
            name: "mamba".into(),
            category: "env_manager".into(),
            path: "/opt/mamba/bin/mamba".into(),
            version: None,
        }];
        let cmd = build_activation_command("cgat-server", Some("mamba"), None, &mamba).unwrap();
        assert!(cmd.contains("mamba activate 'cgat-server'"));

        let micro = vec![DetectedTool {
            name: "micromamba".into(),
            category: "env_manager".into(),
            path: "/usr/local/bin/micromamba".into(),
            version: None,
        }];
        let cmd2 = build_activation_command(
            "cgat-server",
            Some("micromamba"),
            Some("/envs/cgat-server"),
            &micro,
        )
        .unwrap();
        assert!(cmd2.contains("micromamba activate '/envs/cgat-server'"));
    }

    #[test]
    fn probes_current_repo_git_and_vcs_tools() {
        let repo_server = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .join("server");
        let status = probe_managed_environment(Some(&repo_server), "cgat-server");
        assert!(status.install_script.is_some());
        assert!(status.update_script.is_some());
        assert!(status.git_status.is_git_repo);
        assert!(status.vcs_tools.iter().any(|t| t.name == "git"));
    }
}
