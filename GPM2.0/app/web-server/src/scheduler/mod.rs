pub mod adapters;
pub mod jobs;
pub mod profiles;

use std::path::{Path, PathBuf};
use std::process::Command;

use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum SchedulerKind {
    Donau,
    Slurm,
    Lsf,
    Pbs,
    Sge,
    Local,
    Manual,
    Custom,
}

impl SchedulerKind {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Donau => "donau",
            Self::Slurm => "slurm",
            Self::Lsf => "lsf",
            Self::Pbs => "pbs",
            Self::Sge => "sge",
            Self::Local => "local",
            Self::Manual => "manual",
            Self::Custom => "custom",
        }
    }

    pub fn display_name(&self) -> &'static str {
        match self {
            Self::Donau => "Huawei Donau (dsub/djob)",
            Self::Slurm => "Slurm (sbatch/squeue)",
            Self::Lsf => "IBM LSF (bsub/bjobs)",
            Self::Pbs => "PBS Pro / Torque (qsub/qstat)",
            Self::Sge => "Sun/Univa Grid Engine (qsub/qstat)",
            Self::Local => "本机排队执行 (Local)",
            Self::Manual => "仅生成脚本 · 外部提交追踪 (Manual)",
            Self::Custom => "自定义调度器 (Custom)",
        }
    }

    pub fn is_cluster(&self) -> bool {
        !matches!(self, Self::Local | Self::Manual)
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DetectedScheduler {
    pub kind: SchedulerKind,
    pub label: String,
    pub submit_bin: Option<String>,
    pub status_bin: Option<String>,
    pub cancel_bin: Option<String>,
    pub version: Option<String>,
    pub queues: Vec<String>,
    pub notes: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EnvironmentCapabilities {
    pub hostname: String,
    pub arch: String,
    pub os: String,
    pub cpu_count: usize,
    pub is_cluster_environment: bool,
    #[serde(default)]
    pub suspected_login_node: bool,
    pub default_scheduler: SchedulerKind,
    pub detected_schedulers: Vec<DetectedScheduler>,
    pub server_root: Option<String>,
    pub server_run_script: Option<String>,
    pub detected_at: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct CustomSchedulerConfig {
    pub submit_cmd: String,
    #[serde(default)]
    pub status_cmd: String,
    #[serde(default)]
    pub cancel_cmd: String,
    #[serde(default = "default_job_id_regex")]
    pub job_id_regex: String,
    #[serde(default = "default_queued_pattern")]
    pub queued_pattern: String,
    #[serde(default = "default_running_pattern")]
    pub running_pattern: String,
    #[serde(default = "default_succeeded_pattern")]
    pub succeeded_pattern: String,
    #[serde(default = "default_failed_pattern")]
    pub failed_pattern: String,
    #[serde(default = "default_cancelled_pattern")]
    pub cancelled_pattern: String,
}

fn default_job_id_regex() -> String {
    r"([A-Za-z0-9_.-]+)".to_string()
}
fn default_queued_pattern() -> String {
    r"(?i)\b(PEND|PENDING|QUEUED|PD|QW|Q|WAIT)\b".to_string()
}
fn default_running_pattern() -> String {
    r"(?i)\b(RUN|RUNNING|R|STARTED|EXECUTING)\b".to_string()
}
fn default_succeeded_pattern() -> String {
    r"(?i)\b(DONE|COMPLETED|SUCCEEDED|CD|FINISHED|EXIT_0)\b".to_string()
}
fn default_failed_pattern() -> String {
    r"(?i)\b(FAIL|FAILED|EXIT|ERR|ERROR|TIMEOUT|OOM|NODE_FAIL)\b".to_string()
}
fn default_cancelled_pattern() -> String {
    r"(?i)\b(CANCEL|CANCELLED|CANCELED|CA|KILLED)\b".to_string()
}

impl Default for CustomSchedulerConfig {
    fn default() -> Self {
        Self {
            submit_cmd: "my_submit {{script}}".into(),
            status_cmd: String::new(),
            cancel_cmd: String::new(),
            job_id_regex: default_job_id_regex(),
            queued_pattern: default_queued_pattern(),
            running_pattern: default_running_pattern(),
            succeeded_pattern: default_succeeded_pattern(),
            failed_pattern: default_failed_pattern(),
            cancelled_pattern: default_cancelled_pattern(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SchedulerProfile {
    pub id: String,
    pub name: String,
    pub kind: SchedulerKind,
    #[serde(default)]
    pub is_default: bool,
    #[serde(default)]
    pub queue: String,
    #[serde(default = "default_cpus")]
    pub cpus: u32,
    #[serde(default = "default_memory_gb")]
    pub memory_gb: u32,
    #[serde(default = "default_walltime")]
    pub walltime: String,
    #[serde(default)]
    pub account: String,
    #[serde(default)]
    pub arch_hint: String,
    #[serde(default)]
    pub conda_env: String,
    #[serde(default)]
    pub setup_commands: Vec<String>,
    #[serde(default)]
    pub extra_directives: Vec<String>,
    #[serde(default)]
    pub custom: Option<CustomSchedulerConfig>,
    #[serde(default)]
    pub allow_local_on_cluster: bool,
}

fn default_cpus() -> u32 {
    8
}
fn default_memory_gb() -> u32 {
    32
}
fn default_walltime() -> String {
    "24:00:00".to_string()
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum JobKind {
    DryRunProbe,
    EnvCheck,
    EnvInstall,
    ServerUpdate,
    ServerPipeline,
    ServerResume,
    ManualRefinement,
    WorkspaceImport,
}

impl JobKind {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::DryRunProbe => "dry_run_probe",
            Self::EnvCheck => "env_check",
            Self::EnvInstall => "env_install",
            Self::ServerUpdate => "server_update",
            Self::ServerPipeline => "server_pipeline",
            Self::ServerResume => "server_resume",
            Self::ManualRefinement => "manual_refinement",
            Self::WorkspaceImport => "workspace_import",
        }
    }

    pub fn from_str(s: &str) -> Self {
        match s {
            "dry_run_probe" => Self::DryRunProbe,
            "env_check" => Self::EnvCheck,
            "env_install" => Self::EnvInstall,
            "server_update" => Self::ServerUpdate,
            "server_pipeline" => Self::ServerPipeline,
            "server_resume" => Self::ServerResume,
            "manual_refinement" => Self::ManualRefinement,
            "workspace_import" => Self::WorkspaceImport,
            _ => Self::DryRunProbe,
        }
    }

    pub fn is_heavy_compute(&self) -> bool {
        !matches!(
            self,
            Self::DryRunProbe | Self::EnvCheck | Self::EnvInstall | Self::ServerUpdate
        )
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum JobState {
    Queued,
    Running,
    Succeeded,
    Failed,
    Cancelled,
    Unknown,
}

impl JobState {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Queued => "queued",
            Self::Running => "running",
            Self::Succeeded => "succeeded",
            Self::Failed => "failed",
            Self::Cancelled => "cancelled",
            Self::Unknown => "unknown",
        }
    }

    pub fn from_str(s: &str) -> Self {
        match s {
            "queued" => Self::Queued,
            "running" => Self::Running,
            "succeeded" => Self::Succeeded,
            "failed" => Self::Failed,
            "cancelled" => Self::Cancelled,
            _ => Self::Unknown,
        }
    }

    pub fn is_terminal(&self) -> bool {
        matches!(self, Self::Succeeded | Self::Failed | Self::Cancelled)
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct JobSpec {
    pub id: String,
    pub kind: JobKind,
    pub title: String,
    pub job_name: String,
    pub working_dir: PathBuf,
    pub script_dir: PathBuf,
    pub body_commands: String,
    pub project_workspace_root: Option<String>,
    pub server_workspace_root: Option<String>,
    pub metadata: Value,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct JobRecord {
    pub id: String,
    pub kind: JobKind,
    pub title: String,
    pub state: JobState,
    pub scheduler_kind: SchedulerKind,
    pub profile_id: String,
    pub profile_name: String,
    pub external_job_id: Option<String>,
    pub script_path: String,
    pub stdout_path: String,
    pub stderr_path: String,
    pub sentinel_path: String,
    pub working_dir: String,
    pub project_workspace_root: Option<String>,
    pub server_workspace_root: Option<String>,
    pub stage_summary: Option<String>,
    pub exit_code: Option<i32>,
    pub raw_status: Option<String>,
    pub error_message: Option<String>,
    pub metadata: Value,
    pub created_at: String,
    pub updated_at: String,
    pub finished_at: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct JobStatusSample {
    pub state: JobState,
    pub raw_status: Option<String>,
    pub exit_code: Option<i32>,
}

pub fn detect_environment(server_root: Option<&Path>) -> EnvironmentCapabilities {
    let hostname = read_hostname();
    let arch = std::env::consts::ARCH.to_string();
    let os = std::env::consts::OS.to_string();
    let cpu_count = std::thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(1);

    let mut detected = Vec::new();
    if let Some(d) = detect_donau() {
        detected.push(d);
    }
    if let Some(s) = detect_slurm() {
        detected.push(s);
    }
    if let Some(l) = detect_lsf() {
        detected.push(l);
    }
    if let Some(p) = detect_pbs_or_sge() {
        detected.push(p);
    }

    let is_cluster_environment = !detected.is_empty();
    let suspected_login_node = is_suspected_login_node(&hostname, is_cluster_environment);
    let default_scheduler = detected
        .first()
        .map(|d| d.kind)
        .unwrap_or(SchedulerKind::Local);

    detected.push(DetectedScheduler {
        kind: SchedulerKind::Local,
        label: SchedulerKind::Local.display_name().to_string(),
        submit_bin: find_binary("bash"),
        status_bin: None,
        cancel_bin: None,
        version: Some(format!("{cpu_count} CPUs ({arch})")),
        queues: vec![],
        notes: if is_cluster_environment {
            vec!["检测到集群调度器：默认禁止在登录节点以 Local 模式运行重计算作业，仅允许探针测试或显式开启。".into()]
        } else if suspected_login_node {
            vec![
                "未检测到常见集群调度器（Slurm/LSF/Donau/PBS/SGE），但当前节点疑似共享登录节点。".into(),
                "若是个人/实验室独立服务器，可直接本机排队执行（支持断线后台续跑与自动串行排队）；若是未知调度器集群，请选「仅生成脚本 · 外部提交追踪」或填 1 行自定义提交命令。".into(),
            ]
        } else {
            vec!["独立 Linux 服务器 / 工作站模式：默认启用本机独立进程组（断线不中断）与内置重计算串行排队。".into()]
        },
    });

    let server_run_script = server_root
        .map(|p| p.join("run.sh"))
        .filter(|p| p.is_file())
        .map(|p| p.to_string_lossy().into_owned());

    EnvironmentCapabilities {
        hostname,
        arch,
        os,
        cpu_count,
        is_cluster_environment,
        suspected_login_node,
        default_scheduler,
        detected_schedulers: detected,
        server_root: server_root.map(|p| p.to_string_lossy().into_owned()),
        server_run_script,
        detected_at: chrono::Utc::now().to_rfc3339(),
    }
}

pub fn is_suspected_login_node(hostname: &str, is_cluster_environment: bool) -> bool {
    if is_cluster_environment {
        return true;
    }
    let lower = hostname.trim().to_ascii_lowercase();
    let looks_like_login = [
        "login", "ln0", "ln1", "ln2", "mn0", "mn1", "mn2", "cli-", "head", "master", "mu0",
    ]
    .iter()
    .any(|prefix| lower.starts_with(prefix) || lower.contains(&format!("-{prefix}")));
    let has_hpc_modules = std::env::var("LMOD_CMD").is_ok() || std::env::var("MODULESHOME").is_ok();
    looks_like_login || has_hpc_modules
}

pub fn find_binary(name: &str) -> Option<String> {
    if let Ok(path_var) = std::env::var("PATH") {
        for dir in std::env::split_paths(&path_var) {
            let candidate = dir.join(name);
            if candidate.is_file() {
                return Some(candidate.to_string_lossy().into_owned());
            }
        }
    }
    None
}

pub fn find_donau_binary(name: &str) -> Option<String> {
    if let Some(found) = find_binary(name) {
        return Some(found);
    }
    let cli_home = std::env::var("CCS_CLI_HOME")
        .or_else(|_| std::env::var("CCSCHEDULER_CLI_HOME"))
        .ok();
    let mut fallbacks = Vec::new();
    if let Some(home) = cli_home
        && !home.trim().is_empty()
    {
        fallbacks.push(PathBuf::from(home).join("bin").join(name));
    }
    fallbacks.push(PathBuf::from("/opt/batch/cli/bin").join(name));
    fallbacks.push(PathBuf::from("/opt/donau/cli/bin").join(name));
    fallbacks.push(PathBuf::from("/usr/local/bin").join(name));
    fallbacks
        .into_iter()
        .find(|p| p.is_file())
        .map(|p| p.to_string_lossy().into_owned())
}

fn detect_donau() -> Option<DetectedScheduler> {
    let submit = find_donau_binary("dsub")?;
    let status = find_donau_binary("djob");
    let cancel = find_donau_binary("dkill").or_else(|| find_donau_binary("dctrl"));
    let version = find_donau_binary("dversion")
        .and_then(|bin| run_probe_line(&bin, &[]))
        .or_else(|| run_probe_line(&submit, &["-V"]));
    let queues = find_donau_binary("dqueue")
        .and_then(|bin| run_probe_lines(&bin, &[]))
        .unwrap_or_default()
        .into_iter()
        .skip(1)
        .filter_map(|line| line.split_whitespace().next().map(ToString::to_string))
        .filter(|q| !q.is_empty() && q != "NAME")
        .collect();
    let mut notes = vec!["兼容 CCS_CLI_HOME 与 /opt/batch/cli/bin 路径；已启用 #DSUB -q <queue> -aa 与 dkill。".to_string()];
    if std::env::consts::ARCH == "aarch64" {
        notes.push("当前登录节点为 ARM64，提交 ARM/x86 作业时请在 Profile 中选择对应队列（如 arm / x86）。".into());
    }
    Some(DetectedScheduler {
        kind: SchedulerKind::Donau,
        label: SchedulerKind::Donau.display_name().to_string(),
        submit_bin: Some(submit),
        status_bin: status,
        cancel_bin: cancel,
        version,
        queues,
        notes,
    })
}

fn detect_slurm() -> Option<DetectedScheduler> {
    let submit = find_binary("sbatch")?;
    let status = find_binary("squeue");
    let cancel = find_binary("scancel");
    let version = run_probe_line(&submit, &["--version"]);
    let queues = find_binary("sinfo")
        .and_then(|bin| run_probe_lines(&bin, &["-h", "-o", "%P"]))
        .unwrap_or_default()
        .into_iter()
        .map(|q| q.trim_end_matches('*').trim().to_string())
        .filter(|q| !q.is_empty())
        .collect();
    Some(DetectedScheduler {
        kind: SchedulerKind::Slurm,
        label: SchedulerKind::Slurm.display_name().to_string(),
        submit_bin: Some(submit),
        status_bin: status,
        cancel_bin: cancel,
        version,
        queues,
        notes: vec!["支持 squeue 在线状态与 sacct 终态退出码回退查询。".into()],
    })
}

fn detect_lsf() -> Option<DetectedScheduler> {
    let submit = find_binary("bsub")?;
    let status = find_binary("bjobs");
    let cancel = find_binary("bkill");
    let version = find_binary("lsid").and_then(|bin| run_probe_line(&bin, &[]));
    let queues = find_binary("bqueues")
        .and_then(|bin| run_probe_lines(&bin, &["-o", "queue_name", "-noheader"]))
        .unwrap_or_default()
        .into_iter()
        .map(|q| q.trim().to_string())
        .filter(|q| !q.is_empty())
        .collect();
    Some(DetectedScheduler {
        kind: SchedulerKind::Lsf,
        label: SchedulerKind::Lsf.display_name().to_string(),
        submit_bin: Some(submit),
        status_bin: status,
        cancel_bin: cancel,
        version,
        queues,
        notes: vec!["支持 LSF 队列、-n 核数及 rusage[mem=...] 内存申请。".into()],
    })
}

fn detect_pbs_or_sge() -> Option<DetectedScheduler> {
    let submit = find_binary("qsub")?;
    let status = find_binary("qstat");
    let cancel = find_binary("qdel");
    let version = status
        .as_deref()
        .and_then(|bin| run_probe_line(bin, &["--version"]).or_else(|| run_probe_line(bin, &["-help"])));
    let is_sge = version
        .as_deref()
        .is_some_and(|v| v.contains("GE ") || v.contains("Grid Engine") || v.contains("SGE"))
        || std::env::var("SGE_ROOT").is_ok();
    let kind = if is_sge {
        SchedulerKind::Sge
    } else {
        SchedulerKind::Pbs
    };
    Some(DetectedScheduler {
        kind,
        label: kind.display_name().to_string(),
        submit_bin: Some(submit),
        status_bin: status,
        cancel_bin: cancel,
        version,
        queues: vec![],
        notes: vec![],
    })
}

fn run_probe_line(bin: &str, args: &[&str]) -> Option<String> {
    run_probe_lines(bin, args)?
        .into_iter()
        .find(|line| {
            let t = line.trim();
            !t.is_empty() && !t.chars().all(|c| matches!(c, '*' | '-' | '=' | ' '))
        })
}

fn run_probe_lines(bin: &str, args: &[&str]) -> Option<Vec<String>> {
    let out = Command::new(bin).args(args).output().ok()?;
    if !out.status.success() {
        return None;
    }
    let text = String::from_utf8_lossy(&out.stdout);
    Some(text.lines().map(|l| l.trim().to_string()).collect())
}

fn read_hostname() -> String {
    if let Ok(h) = std::env::var("HOSTNAME")
        && !h.trim().is_empty()
    {
        return h.trim().to_string();
    }
    if let Ok(text) = std::fs::read_to_string("/etc/hostname")
        && !text.trim().is_empty()
    {
        return text.trim().to_string();
    }
    "unknown-host".to_string()
}
