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
    pub has_conda_manager: bool,
    pub installed: bool,
    pub env_prefix: Option<String>,
    pub preferred_manager: Option<String>,
    pub activation_command: Option<String>,
    pub micromamba_install_dir: String,
    pub micromamba_root_prefix: String,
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
    pub action: String, // "install_micromamba" | "check" | "install" | "update" | "git_pull"
    #[serde(default)]
    pub manager: Option<String>, // "auto" | "mamba" | "micromamba" | "conda"
    #[serde(default)]
    pub telomere_tools: Option<String>,
    #[serde(default)]
    pub profile_id: Option<String>,
    #[serde(default)]
    pub run_on_local: Option<bool>,
}

pub fn probe_managed_environment(
    server_root: Option<&Path>,
    cgat_home: Option<&Path>,
    env_name: &str,
) -> ManagedEnvStatus {
    let default_cgat_home = cgat_home.map(Path::to_path_buf).unwrap_or_else(|| {
        std::env::var("HOME")
            .map(|h| Path::new(&h).join(".cgat"))
            .unwrap_or_else(|_| Path::new(".cgat").to_path_buf())
    });
    let micromamba_install_dir = default_cgat_home.join("bin");
    let micromamba_root_prefix = default_cgat_home.join("micromamba");

    let mut env_managers = Vec::new();
    for (name, ver_args) in [
        ("micromamba", &["--version"][..]),
        ("mamba", &["--version"][..]),
        ("conda", &["--version"][..]),
    ] {
        if let Some(path) = find_env_manager_binary(name, Some(&default_cgat_home)) {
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

    let preferred_manager = ["mamba", "micromamba", "conda"]
        .iter()
        .find_map(|wanted| {
            env_managers
                .iter()
                .find(|t| t.name == *wanted)
                .map(|t| t.name.clone())
        });
    let has_conda_manager = preferred_manager.is_some();

    let env_prefix = locate_managed_env_prefix(env_name, &env_managers, Some(&default_cgat_home));
    let installed = env_prefix.is_some();
    let activation_command = build_activation_command(
        env_name,
        preferred_manager.as_deref(),
        env_prefix.as_deref(),
        &env_managers,
        Some(&micromamba_root_prefix),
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
        has_conda_manager,
        installed,
        env_prefix,
        preferred_manager,
        activation_command,
        micromamba_install_dir: micromamba_install_dir.to_string_lossy().into_owned(),
        micromamba_root_prefix: micromamba_root_prefix.to_string_lossy().into_owned(),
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
    micromamba_root_prefix: Option<&Path>,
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
                let root_export = micromamba_root_prefix
                    .filter(|p| p.is_dir())
                    .map(|p| format!("export MAMBA_ROOT_PREFIX={} && ", shell_quote(&p.to_string_lossy())))
                    .unwrap_or_default();
                return Some(format!(
                    "{root_export}eval \"$({} shell hook -s bash)\" && micromamba activate {}",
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

pub fn build_micromamba_install_script(cgat_home: &Path) -> String {
    let install_dir = cgat_home.join("bin");
    let root_prefix = cgat_home.join("micromamba");
    let install_dir_q = shell_quote(&install_dir.to_string_lossy());
    let root_prefix_q = shell_quote(&root_prefix.to_string_lossy());
    format!(
        r#"set -euo pipefail
INSTALL_DIR={install_dir_q}
ROOT_PREFIX={root_prefix_q}
BIN_PATH="${{INSTALL_DIR}}/micromamba"
ARCH="$(uname -m)"
case "$ARCH" in
  x86_64|amd64) PLATFORM="linux-64" ;;
  aarch64|arm64) PLATFORM="linux-aarch64" ;;
  ppc64le) PLATFORM="linux-ppc64le" ;;
  *) echo "ERROR: 不支持的 CPU 架构: $ARCH" >&2; exit 1 ;;
esac

echo "[1/4] 检测到架构 ${{ARCH}} (${{PLATFORM}})，准备下载 micromamba..."
mkdir -p "$INSTALL_DIR" "$ROOT_PREFIX"
TMP_DIR="$(mktemp -d "${{ROOT_PREFIX}}/.micromamba-dl.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT
ARCHIVE="${{TMP_DIR}}/micromamba.tar.bz2"

download_one() {{
  local url="$1"
  echo "  -> 尝试下载: $url"
  if command -v curl >/dev/null 2>&1; then
    curl --fail --location --connect-timeout 15 --max-time 180 --silent --show-error "$url" --output "$ARCHIVE"
  elif command -v wget >/dev/null 2>&1; then
    wget --timeout=20 --tries=2 -q -O "$ARCHIVE" "$url"
  else
    echo "ERROR: 系统缺少 curl 或 wget，无法下载 micromamba。" >&2
    return 1
  fi
}}

URLS=()
if [[ -n "${{CGAT_MICROMAMBA_URL:-}}" ]]; then
  URLS+=("${{CGAT_MICROMAMBA_URL}}")
fi
URLS+=(
  "https://riceome.hzau.edu.cn/cgat/downloads/micromamba/micromamba-${{PLATFORM}}.tar.bz2"
  "https://micro.mamba.pm/api/micromamba/${{PLATFORM}}/latest"
  "https://github.com/mamba-org/micromamba-releases/releases/latest/download/micromamba-${{PLATFORM}}.tar.bz2"
)

DOWNLOADED=0
for u in "${{URLS[@]}}"; do
  rm -f "$ARCHIVE"
  if download_one "$u"; then
    if tar -tjf "$ARCHIVE" bin/micromamba >/dev/null 2>&1; then
      DOWNLOADED=1
      echo "[2/4] 下载成功: $u"
      break
    else
      echo "  -> 校验归档失败（非有效 tar.bz2），切换下一个下载源..."
    fi
  else
    echo "  -> 下载失败，自动尝试下一个源..."
  fi
done

if [[ "$DOWNLOADED" -ne 1 ]]; then
  echo "ERROR: 所有 micromamba 下载源均不可达。请检查集群网络或设置 CGAT_MICROMAMBA_URL 环境变量。" >&2
  exit 1
fi

echo "[3/4] 解压安装到 ${{BIN_PATH}} ..."
tar -xjf "$ARCHIVE" -C "$TMP_DIR" bin/micromamba
install -m 0755 "${{TMP_DIR}}/bin/micromamba" "$BIN_PATH"

export PATH="${{INSTALL_DIR}}:$PATH"
export MAMBA_ROOT_PREFIX="$ROOT_PREFIX"
VER="$("$BIN_PATH" --version)"
echo "[4/4] micromamba 安装完成: v${{VER}} (${{BIN_PATH}})"
echo "      默认环境根目录: ${{ROOT_PREFIX}}"
echo "      现在可直接点击第二步「安装 cgat-server 环境」。"
"#
    )
}

fn build_manager_path_prelude(cgat_home: &Path, server_root: Option<&Path>) -> String {
    let status = probe_managed_environment(server_root, Some(cgat_home), "cgat-server");
    let mut dirs: Vec<String> = Vec::new();
    let mut push_unique = |dir: String| {
        if !dir.is_empty() && !dirs.contains(&dir) {
            dirs.push(dir);
        }
    };
    push_unique(cgat_home.join("bin").to_string_lossy().into_owned());
    for tool in &status.env_managers {
        if matches!(tool.name.as_str(), "mamba" | "micromamba" | "conda")
            && let Some(parent) = Path::new(&tool.path).parent()
        {
            push_unique(parent.to_string_lossy().into_owned());
        }
    }
    if let Ok(home) = std::env::var("HOME") {
        push_unique(format!("{home}/.local/bin"));
        push_unique(format!("{home}/bin"));
    }

    let mut lines = Vec::new();
    if !dirs.is_empty() {
        let joined = dirs.join(":");
        lines.push(format!("export PATH={}:$PATH", shell_quote(&joined)));
    }
    let root_prefix = cgat_home.join("micromamba");
    if root_prefix.is_dir() || cgat_home.join("bin/micromamba").is_file() {
        lines.push(format!(
            "export MAMBA_ROOT_PREFIX=\"${{MAMBA_ROOT_PREFIX:-{}}}\"",
            root_prefix.to_string_lossy()
        ));
        lines.push(format!(
            "export CGAT_SERVER_MICROMAMBA_INSTALL_DIR={}",
            shell_quote(&cgat_home.join("bin").to_string_lossy())
        ));
        lines.push(format!(
            "export CGAT_SERVER_MICROMAMBA_ROOT_PREFIX={}",
            shell_quote(&root_prefix.to_string_lossy())
        ));
    }
    lines.join("\n")
}

pub fn submit_environment_action(
    jobs: &JobManager,
    server_root: Option<&Path>,
    cgat_home: &Path,
    req: &EnvActionRequest,
) -> Result<JobRecord> {
    // Guard against mutating the runtime environment while production compute jobs are active.
    if matches!(
        req.action.as_str(),
        "install_micromamba" | "install" | "update" | "git_pull"
    ) {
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

    let require_srv = || -> Result<&Path> {
        server_root.ok_or_else(|| {
            anyhow!("未配置 CGAT Server 根目录（请启动 gpm-web 时传 --server-root /path/to/GPM2.0/server）")
        })
    };

    let (kind, title, body_commands, working_dir) = match req.action.as_str() {
        "install_micromamba" => (
            JobKind::EnvInstall,
            "第一步：安装环境管理工具 (micromamba)".to_string(),
            build_micromamba_install_script(cgat_home),
            cgat_home.to_path_buf(),
        ),
        "check" => {
            let srv = require_srv()?;
            let script = srv.join("install.sh");
            if !script.is_file() {
                bail!("未找到 {}", script.display());
            }
            let prelude = build_manager_path_prelude(cgat_home, Some(srv));
            (
                JobKind::EnvCheck,
                "cgat-server 环境健康检查 (install.sh --check)".to_string(),
                format!(
                    "{prelude}\nbash {} --check{}",
                    shell_quote(&script.to_string_lossy()),
                    manager_arg
                ),
                srv.to_path_buf(),
            )
        }
        "install" => {
            let srv = require_srv()?;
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
            let prelude = build_manager_path_prelude(cgat_home, Some(srv));
            (
                JobKind::EnvInstall,
                "第二步：安装 cgat-server 运行环境 (install.sh)".to_string(),
                format!(
                    "{prelude}\nbash {}{}{}",
                    shell_quote(&script.to_string_lossy()),
                    manager_arg,
                    tel_arg
                ),
                srv.to_path_buf(),
            )
        }
        "update" => {
            let srv = require_srv()?;
            let script = srv.join("update.sh");
            if !script.is_file() {
                bail!("未找到 {}", script.display());
            }
            (
                JobKind::ServerUpdate,
                "检查并更新 CGAT Server 版本 (update.sh)".to_string(),
                format!("bash {}", shell_quote(&script.to_string_lossy())),
                srv.to_path_buf(),
            )
        }
        "git_pull" => {
            let srv = require_srv()?;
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
                srv.to_path_buf(),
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

    std::fs::create_dir_all(&working_dir)?;
    let spec = JobSpec {
        id: id.clone(),
        kind,
        title,
        job_name: format!("gpm_{id}"),
        working_dir,
        script_dir,
        body_commands,
        project_workspace_root: None,
        server_workspace_root: None,
        metadata: json!({
            "envAction": req.action,
            "manager": req.manager,
            "serverRoot": server_root.map(|p| p.to_string_lossy().into_owned()),
        }),
    };

    jobs.submit_job(spec, &profile, None)
}

fn find_env_manager_binary(name: &str, cgat_home: Option<&Path>) -> Option<String> {
    if name == "micromamba"
        && let Some(cgat) = cgat_home
    {
        let managed = cgat.join("bin").join("micromamba");
        if managed.is_file() {
            return Some(managed.to_string_lossy().into_owned());
        }
    }
    if let Some(found) = find_binary(name) {
        return Some(found);
    }
    let home = std::env::var("HOME").ok()?;
    let candidates = match name {
        "micromamba" => vec![
            format!("{home}/.cgat/bin/micromamba"),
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

fn locate_managed_env_prefix(
    env_name: &str,
    managers: &[DetectedTool],
    cgat_home: Option<&Path>,
) -> Option<String> {
    if let Ok(active_prefix) = std::env::var("CONDA_PREFIX")
        && Path::new(&active_prefix)
            .file_name()
            .and_then(|n| n.to_str())
            == Some(env_name)
        && Path::new(&active_prefix).is_dir()
    {
        return Some(active_prefix);
    }

    if let Some(cgat) = cgat_home {
        let managed_env = cgat.join("micromamba").join("envs").join(env_name);
        if managed_env.join("bin").is_dir() {
            return Some(managed_env.to_string_lossy().into_owned());
        }
    }

    if let Ok(mamba_root) = std::env::var("MAMBA_ROOT_PREFIX") {
        let cand = Path::new(&mamba_root).join("envs").join(env_name);
        if cand.join("bin").is_dir() {
            return Some(cand.to_string_lossy().into_owned());
        }
    }

    if let Ok(home) = std::env::var("HOME") {
        let common = [
            format!("{home}/.cgat/micromamba/envs/{env_name}"),
            format!("{home}/.local/share/cgat-server/micromamba/envs/{env_name}"),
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
        let cmd = build_activation_command("cgat-server", Some("mamba"), None, &mamba, None).unwrap();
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
            None,
        )
        .unwrap();
        assert!(cmd2.contains("micromamba activate '/envs/cgat-server'"));
    }

    #[test]
    fn builds_micromamba_bootstrap_script_under_cgat_home() {
        let script = build_micromamba_install_script(Path::new("/home/u/.cgat"));
        assert!(script.contains("/home/u/.cgat/bin"));
        assert!(script.contains("/home/u/.cgat/micromamba"));
        assert!(script.contains("riceome.hzau.edu.cn/cgat/downloads/micromamba"));
        assert!(script.contains("micro.mamba.pm/api/micromamba"));
    }

    #[test]
    fn probes_current_repo_git_and_vcs_tools() {
        let repo_server = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .join("server");
        let status = probe_managed_environment(Some(&repo_server), None, "cgat-server");
        assert!(status.install_script.is_some());
        assert!(status.update_script.is_some());
        assert!(status.git_status.is_git_repo);
        assert!(status.vcs_tools.iter().any(|t| t.name == "git"));
        assert!(status.micromamba_install_dir.ends_with(".cgat/bin"));
        assert!(status.micromamba_root_prefix.ends_with(".cgat/micromamba"));
    }
}
