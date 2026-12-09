use std::path::{Path, PathBuf};
use std::process::Command;

use anyhow::{Result, anyhow, bail};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sha2::{Digest, Sha256};
use uuid::Uuid;

use crate::scheduler::adapters::shell_quote;
use crate::scheduler::jobs::JobManager;
use crate::scheduler::{JobKind, JobRecord, JobSpec, SchedulerKind, SchedulerProfile, find_binary};

const REQUIRED_ENV_COMMANDS: &[&str] = &[
    "python",
    "samtools",
    "minimap2",
    "nucmer",
    "delta-filter",
    "show-coords",
    "meryl",
    "merqury.sh",
    "craq",
    "zip",
    "gzip",
    "pigz",
    "hifiasm",
    "seqkit",
    "parallel",
    "rg",
    "tgsgapcloser",
    "LR_Gapcloser.sh",
    "bwa",
    "racon",
    "perl",
];

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase")]
pub struct EnvDriftReport {
    pub sync_status: String, // "missing" | "up_to_date" | "outdated" | "incomplete" | "unmanaged"
    pub needs_update: bool,
    pub spec_file: Option<String>,
    pub expected_spec_sha256: Option<String>,
    pub installed_spec_sha256: Option<String>,
    pub verified_at_utc: Option<String>,
    pub owner_managed: bool,
    pub missing_commands: Vec<String>,
    pub reasons: Vec<String>,
}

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
    pub sync_status: String,
    pub needs_update: bool,
    pub drift: EnvDriftReport,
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
    pub action: String, // "install_micromamba" | "check" | "install" | "update_env" | "update" | "git_pull"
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
    let drift = inspect_env_drift(server_root, env_prefix.as_deref(), env_name);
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
        sync_status: drift.sync_status.clone(),
        needs_update: drift.needs_update,
        drift,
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

pub fn inspect_env_drift(
    server_root: Option<&Path>,
    env_prefix: Option<&str>,
    env_name: &str,
) -> EnvDriftReport {
    let spec_path = server_root.and_then(resolve_expected_spec_file);
    let expected_spec_sha256 = spec_path.as_deref().and_then(sha256_file_hex);
    let spec_file = spec_path.map(|p| p.to_string_lossy().into_owned());

    let Some(prefix_str) = env_prefix else {
        return EnvDriftReport {
            sync_status: "missing".into(),
            needs_update: false,
            spec_file,
            expected_spec_sha256,
            installed_spec_sha256: None,
            verified_at_utc: None,
            owner_managed: false,
            missing_commands: vec![],
            reasons: vec![format!("尚未检测到 {env_name} 运行环境。")],
        };
    };

    let prefix = Path::new(prefix_str);
    let meta_dir = prefix.join("conda-meta");
    let owner_marker = meta_dir.join("cgat-server-owner.tsv");
    let state_marker = meta_dir.join("cgat-server-state.tsv");

    let owner_env = read_tsv_marker_value(&owner_marker, "environment_name");
    let owner_schema = read_tsv_marker_value(&owner_marker, "schema_version");
    let owner_managed = owner_schema.as_deref() == Some("1")
        && owner_env.as_deref() == Some(env_name);

    let installed_spec_sha256 = read_tsv_marker_value(&state_marker, "spec_sha256");
    let verified_at_utc = read_tsv_marker_value(&state_marker, "verified_at_utc");

    let bin_dir = prefix.join("bin");
    let missing_commands: Vec<String> = REQUIRED_ENV_COMMANDS
        .iter()
        .filter(|cmd| !bin_dir.join(cmd).is_file())
        .map(|s| (*s).to_string())
        .collect();

    if !owner_managed {
        return EnvDriftReport {
            sync_status: "unmanaged".into(),
            needs_update: false,
            spec_file,
            expected_spec_sha256,
            installed_spec_sha256,
            verified_at_utc,
            owner_managed: false,
            missing_commands,
            reasons: vec![format!(
                "检测到同名环境 '{env_name}'（{prefix_str}），但缺少 CGAT 托管标记（cgat-server-owner.tsv）；为避免覆盖个人环境，不会自动改写。"
            )],
        };
    }

    let mut reasons = Vec::new();
    let mut is_outdated = false;
    let mut is_incomplete = false;

    if !state_marker.is_file() || installed_spec_sha256.is_none() {
        is_incomplete = true;
        reasons.push("已有环境缺少完成校验标记（cgat-server-state.tsv），可能上次安装中断或未完成校验。".into());
    } else if let (Some(expected), Some(installed)) =
        (expected_spec_sha256.as_deref(), installed_spec_sha256.as_deref())
        && expected != installed
    {
        is_outdated = true;
        let short_old = &installed[..installed.len().min(8)];
        let short_new = &expected[..expected.len().min(8)];
        reasons.push(format!(
            "已有环境依赖规格已过期（已装指纹 {short_old} ≠ 最新要求 {short_new}），需要增量更新环境。"
        ));
    }

    if !missing_commands.is_empty() {
        is_incomplete = true;
        let preview = missing_commands
            .iter()
            .take(6)
            .cloned()
            .collect::<Vec<_>>()
            .join(", ");
        let suffix = if missing_commands.len() > 6 {
            format!(" 等共 {} 个", missing_commands.len())
        } else {
            String::new()
        };
        reasons.push(format!("环境中缺少必需工具：{preview}{suffix}。"));
    }

    let (sync_status, needs_update) = if is_outdated {
        ("outdated".into(), true)
    } else if is_incomplete {
        ("incomplete".into(), true)
    } else {
        ("up_to_date".into(), false)
    };

    EnvDriftReport {
        sync_status,
        needs_update,
        spec_file,
        expected_spec_sha256,
        installed_spec_sha256,
        verified_at_utc,
        owner_managed: true,
        missing_commands,
        reasons,
    }
}

fn resolve_expected_spec_file(server_root: &Path) -> Option<std::path::PathBuf> {
    let arch_spec = if matches!(std::env::consts::ARCH, "aarch64" | "arm64") {
        server_root.join("cgat-server.linux-aarch64.conda-spec.txt")
    } else {
        server_root.join("cgat-server.conda-spec.txt")
    };
    if arch_spec.is_file() {
        return Some(arch_spec);
    }
    let fallback = server_root.join("cgat-server.conda-spec.txt");
    fallback.is_file().then_some(fallback)
}

fn sha256_file_hex(path: &Path) -> Option<String> {
    let bytes = std::fs::read(path).ok()?;
    let digest = Sha256::digest(&bytes);
    let mut out = String::with_capacity(64);
    for b in digest {
        use std::fmt::Write as _;
        let _ = write!(&mut out, "{b:02x}");
    }
    Some(out)
}

fn read_tsv_marker_value(path: &Path, wanted_key: &str) -> Option<String> {
    let raw = std::fs::read_to_string(path).ok()?;
    for line in raw.lines() {
        if let Some((k, v)) = line.split_once('\t')
            && k.trim() == wanted_key
        {
            let val = v.trim();
            if !val.is_empty() {
                return Some(val.to_string());
            }
        }
    }
    None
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
    curl --fail --location --connect-timeout 10 --max-time 180 --silent "$url" --output "$ARCHIVE" 2>/dev/null
  elif command -v wget >/dev/null 2>&1; then
    wget --timeout=15 --tries=2 -q -O "$ARCHIVE" "$url" 2>/dev/null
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
  "https://ghproxy.net/https://github.com/mamba-org/micromamba-releases/releases/latest/download/micromamba-${{PLATFORM}}.tar.bz2"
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
    let mut effective_root_prefix = cgat_home.join("micromamba");
    if let Some(ref prefix) = status.env_prefix
        && status.drift.owner_managed
    {
        let p = Path::new(prefix);
        if p.parent().and_then(|d| d.file_name()).and_then(|n| n.to_str()) == Some("envs")
            && let Some(root) = p.parent().and_then(|d| d.parent())
        {
            effective_root_prefix = root.to_path_buf();
        }
    }
    if effective_root_prefix.is_dir() || cgat_home.join("bin/micromamba").is_file() {
        lines.push(format!(
            "export MAMBA_ROOT_PREFIX={}",
            shell_quote(&effective_root_prefix.to_string_lossy())
        ));
        lines.push(format!(
            "export CGAT_SERVER_MICROMAMBA_INSTALL_DIR={}",
            shell_quote(&cgat_home.join("bin").to_string_lossy())
        ));
        lines.push(format!(
            "export CGAT_SERVER_MICROMAMBA_ROOT_PREFIX={}",
            shell_quote(&effective_root_prefix.to_string_lossy())
        ));
    }
    lines.join("\n")
}

pub fn build_env_install_script(
    prelude: &str,
    server_root: &Path,
    install_script: &Path,
    manager_arg: &str,
    tel_arg: &str,
) -> String {
    let srv_q = shell_quote(&server_root.to_string_lossy());
    let script_q = shell_quote(&install_script.to_string_lossy());
    format!(
        r#"{prelude}
SERVER_ROOT={srv_q}
INSTALL_SCRIPT={script_q}
ARCH="$(uname -m)"
case "$ARCH" in
  x86_64|amd64)
    PLATFORM="linux-64"
    SPEC_FILE="${{SERVER_ROOT}}/cgat-server.conda-spec.txt"
    ;;
  aarch64|arm64)
    PLATFORM="linux-aarch64"
    SPEC_FILE="${{SERVER_ROOT}}/cgat-server.linux-aarch64.conda-spec.txt"
    ;;
  *)
    PLATFORM=""
    SPEC_FILE="${{SERVER_ROOT}}/cgat-server.conda-spec.txt"
    ;;
esac

try_prepacked_mirror() {{
  [[ "${{CGAT_SKIP_ENV_MIRROR:-0}}" == "1" ]] && return 1
  [[ -n "$PLATFORM" && -f "$SPEC_FILE" ]] || return 1
  [[ -n "${{MAMBA_ROOT_PREFIX:-}}" ]] || return 1
  command -v curl >/dev/null 2>&1 || return 1

  local spec_sha=""
  if command -v sha256sum >/dev/null 2>&1; then
    spec_sha="$(sha256sum "$SPEC_FILE" | awk '{{print $1}}')"
  elif command -v shasum >/dev/null 2>&1; then
    spec_sha="$(shasum -a 256 "$SPEC_FILE" | awk '{{print $1}}')"
  fi
  [[ -n "$spec_sha" ]] || return 1
  local sha8="${{spec_sha:0:8}}"
  local pack_name="cgat-server-${{PLATFORM}}-${{sha8}}.tar.gz"
  local bases=()
  [[ -n "${{CGAT_ENV_MIRROR_BASE:-}}" ]] && bases+=("${{CGAT_ENV_MIRROR_BASE}}")
  bases+=("https://riceome.hzau.edu.cn/cgat/downloads/envs")

  local base="" sha_line="" expected_pack_sha=""
  for b in "${{bases[@]}}"; do
    echo "[镜像加速] 检查预打包环境: ${{b}}/${{pack_name}}"
    if sha_line="$(curl --fail --location --connect-timeout 8 --max-time 20 --silent "${{b}}/${{pack_name}}.sha256" 2>/dev/null)"; then
      expected_pack_sha="$(printf '%s\n' "$sha_line" | awk '{{print $1}}' | head -n 1)"
      if [[ "${{#expected_pack_sha}}" -eq 64 ]]; then
        base="$b"
        break
      fi
    fi
  done
  [[ -n "$base" ]] || {{ echo "[镜像加速] 未找到对应规格 (${{sha8}}) 的预打包环境，自动回退在线解析安装..."; return 1; }}

  mkdir -p "${{MAMBA_ROOT_PREFIX}}/envs"
  local tmp_dir=""
  tmp_dir="$(mktemp -d "${{MAMBA_ROOT_PREFIX}}/.cgat-env-pack.XXXXXX")"
  local archive="${{tmp_dir}}/${{pack_name}}"
  local stage_env="${{MAMBA_ROOT_PREFIX}}/envs/cgat-server.new.$$"
  local target_env="${{MAMBA_ROOT_PREFIX}}/envs/cgat-server"
  local backup_env="${{MAMBA_ROOT_PREFIX}}/envs/cgat-server.bak.$$"

  echo "[1/4] 从校内镜像下载预打包环境 ${{pack_name}} ..."
  if ! curl --fail --location --connect-timeout 15 --max-time 900 --silent "$base/${{pack_name}}" --output "$archive" 2>/dev/null; then
    echo "[镜像加速] 下载失败，回退在线解析安装..."
    rm -rf "$tmp_dir"
    return 1
  fi

  echo "[2/4] 校验 SHA-256 完整性..."
  local actual_sha=""
  if command -v sha256sum >/dev/null 2>&1; then
    actual_sha="$(sha256sum "$archive" | awk '{{print $1}}')"
  else
    actual_sha="$(shasum -a 256 "$archive" | awk '{{print $1}}')"
  fi
  if [[ "$actual_sha" != "$expected_pack_sha" ]]; then
    echo "[镜像加速] SHA-256 校验不一致，回退在线解析安装..."
    rm -rf "$tmp_dir"
    return 1
  fi

  echo "[3/4] 解压并重定位环境路径 (${{target_env}}) ..."
  mkdir -p "$stage_env"
  if ! tar -xzf "$archive" -C "$stage_env"; then
    echo "[镜像加速] 解压失败，回退在线解析安装..."
    rm -rf "$stage_env" "$tmp_dir"
    return 1
  fi
  rm -rf "$tmp_dir"

  if [[ -d "$target_env" ]]; then
    mv "$target_env" "$backup_env"
  fi
  mv "$stage_env" "$target_env"

  # Run conda-unpack AT the final target_env path using the env's own Python 3
  # (never system /usr/bin/python which is Python 2.7 on CentOS 7).
  if [[ -f "${{target_env}}/bin/conda-unpack" && -x "${{target_env}}/bin/python" ]]; then
    "${{target_env}}/bin/python" "${{target_env}}/bin/conda-unpack" || {{
      rm -rf "$target_env"
      [[ -d "$backup_env" ]] && mv "$backup_env" "$target_env"
      return 1
    }}
  fi

  mkdir -p "${{target_env}}/conda-meta"
  printf 'key\tvalue\nschema_version\t1\nenvironment_name\tcgat-server\n' > "${{target_env}}/conda-meta/cgat-server-owner.tsv"
  printf 'key\tvalue\nschema_version\t1\nenvironment_name\tcgat-server\nspec_sha256\t%s\nmanager\tmicromamba\nmanager_path\t%s\nverified_at_utc\t%s\n' \
    "$spec_sha" "$(command -v micromamba || command -v mamba || command -v conda || echo micromamba)" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    > "${{target_env}}/conda-meta/cgat-server-state.tsv"

  # Refresh refinement runtime receipt for the relocated prefix before --check.
  if [[ -x "${{target_env}}/bin/python" && -f "${{SERVER_ROOT}}/tools/refinement_tools.py" ]]; then
    "${{target_env}}/bin/python" -B "${{SERVER_ROOT}}/tools/refinement_tools.py" --install >/dev/null 2>&1 || true
  fi

  echo "[4/4] 校验 cgat-server 全部工具与依赖 (install.sh --check)..."
  if bash "$INSTALL_SCRIPT" --check{manager_arg}; then
    rm -rf "$backup_env"
    echo "CGAT 运行环境已通过 139 校内预打包镜像极速部署并校验通过 (${{sha8}})！"
    return 0
  else
    echo "[镜像加速] 预打包环境校验未通过，恢复并回退在线解析安装..."
    rm -rf "$target_env"
    [[ -d "$backup_env" ]] && mv "$backup_env" "$target_env"
    return 1
  fi
}}

if try_prepacked_mirror; then
  exit 0
fi

echo "正在通过包管理器在线解析并安装 cgat-server..."
bash "$INSTALL_SCRIPT"{manager_arg}{tel_arg}
"#
    )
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
        "install_micromamba" | "install" | "update_env" | "update" | "git_pull"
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
        "install" | "update_env" => {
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
            let title = if req.action == "update_env" {
                "更新 cgat-server 运行环境至最新规格 (install.sh)".to_string()
            } else {
                "第二步：安装 cgat-server 运行环境 (install.sh)".to_string()
            };
            let body = if req.action == "update_env" {
                format!(
                    "{prelude}\necho \"正在执行增量环境更新（仅更新变更依赖，不重下整包）...\"\nbash {}{}{}",
                    shell_quote(&script.to_string_lossy()),
                    manager_arg,
                    tel_arg
                )
            } else {
                build_env_install_script(&prelude, srv, &script, &manager_arg, &tel_arg)
            };
            (
                JobKind::EnvInstall,
                title,
                body,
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

fn has_cgat_owner_marker(prefix: &Path, env_name: &str) -> bool {
    let owner_marker = prefix.join("conda-meta").join("cgat-server-owner.tsv");
    read_tsv_marker_value(&owner_marker, "schema_version").as_deref() == Some("1")
        && read_tsv_marker_value(&owner_marker, "environment_name").as_deref() == Some(env_name)
}

fn score_env_candidate(prefix: &Path, env_name: &str, cgat_home: Option<&Path>) -> Option<i32> {
    if !prefix.join("bin").is_dir() {
        return None;
    }
    let mut score = 1;
    if has_cgat_owner_marker(prefix, env_name) {
        score += 100;
    }
    let state_marker = prefix.join("conda-meta").join("cgat-server-state.tsv");
    if read_tsv_marker_value(&state_marker, "spec_sha256").is_some() {
        score += 50;
    }
    if let Some(cgat) = cgat_home
        && prefix.starts_with(cgat.join("micromamba").join("envs"))
    {
        score += 20;
    }
    let bin_dir = prefix.join("bin");
    if REQUIRED_ENV_COMMANDS
        .iter()
        .all(|cmd| bin_dir.join(cmd).is_file())
    {
        score += 10;
    }
    Some(score)
}

fn parse_env_list_candidates(text: &str, env_name: &str) -> Vec<PathBuf> {
    let mut out = Vec::new();
    for line in text.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty()
            || trimmed.starts_with('#')
            || trimmed.starts_with("Name ")
            || trimmed.starts_with('─')
            || trimmed.starts_with("---")
        {
            continue;
        }
        let cols: Vec<&str> = trimmed.split_whitespace().collect();
        if cols.is_empty() {
            continue;
        }
        let Some(last) = cols.last().copied() else {
            continue;
        };
        if !last.starts_with('/') {
            continue;
        }
        let p = PathBuf::from(last);
        let named_match = cols.len() >= 2 && cols[0] == env_name;
        let basename_match = p.file_name().and_then(|n| n.to_str()) == Some(env_name);
        if named_match || basename_match || has_cgat_owner_marker(&p, env_name) {
            out.push(p);
        }
    }
    out
}

fn collect_environments_txt_candidates(env_txt_path: &Path, env_name: &str) -> Vec<PathBuf> {
    let Ok(text) = std::fs::read_to_string(env_txt_path) else {
        return vec![];
    };
    let mut out = Vec::new();
    for line in text.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        let p = PathBuf::from(trimmed);
        let basename_match = p.file_name().and_then(|n| n.to_str()) == Some(env_name);
        if basename_match || has_cgat_owner_marker(&p, env_name) {
            out.push(p);
        }
    }
    out
}

fn pick_best_env_candidate(
    candidates: Vec<PathBuf>,
    env_name: &str,
    cgat_home: Option<&Path>,
) -> Option<String> {
    let mut seen = Vec::new();
    let mut best: Option<(i32, PathBuf)> = None;
    for cand in candidates {
        let canonical = std::fs::canonicalize(&cand).unwrap_or(cand);
        if seen.iter().any(|s| s == &canonical) {
            continue;
        }
        seen.push(canonical.clone());
        if let Some(score) = score_env_candidate(&canonical, env_name, cgat_home)
            && best.as_ref().is_none_or(|(best_score, _)| score > *best_score)
        {
            best = Some((score, canonical));
        }
    }
    best.map(|(_, p)| p.to_string_lossy().into_owned())
}

fn locate_managed_env_prefix(
    env_name: &str,
    managers: &[DetectedTool],
    cgat_home: Option<&Path>,
) -> Option<String> {
    let mut candidates: Vec<PathBuf> = Vec::new();

    if let Ok(active_prefix) = std::env::var("CONDA_PREFIX") {
        let p = PathBuf::from(&active_prefix);
        if p.file_name().and_then(|n| n.to_str()) == Some(env_name)
            || has_cgat_owner_marker(&p, env_name)
        {
            candidates.push(p);
        }
    }

    if let Some(cgat) = cgat_home {
        candidates.push(cgat.join("micromamba").join("envs").join(env_name));
    }

    if let Ok(mamba_root) = std::env::var("MAMBA_ROOT_PREFIX") {
        candidates.push(Path::new(&mamba_root).join("envs").join(env_name));
    }

    if let Ok(home) = std::env::var("HOME") {
        for cand in [
            format!("{home}/.cgat/micromamba/envs/{env_name}"),
            format!("{home}/.local/share/cgat-server/micromamba/envs/{env_name}"),
            format!("{home}/.local/share/micromamba/envs/{env_name}"),
            format!("{home}/.local/share/mamba/envs/{env_name}"),
            format!("{home}/micromamba/envs/{env_name}"),
            format!("{home}/miniforge3/envs/{env_name}"),
            format!("{home}/mambaforge/envs/{env_name}"),
            format!("{home}/miniconda3/envs/{env_name}"),
            format!("{home}/anaconda3/envs/{env_name}"),
            format!("{home}/.conda/envs/{env_name}"),
        ] {
            candidates.push(PathBuf::from(cand));
        }
        // Standard conda/mamba/micromamba global environment registry (~/.conda/environments.txt)
        candidates.extend(collect_environments_txt_candidates(
            &PathBuf::from(format!("{home}/.conda/environments.txt")),
            env_name,
        ));
    }

    // Query detected conda/mamba/micromamba env list as fallback (including external single-column prefixes)
    for mgr in managers {
        let args: &[&str] = match mgr.name.as_str() {
            "conda" | "mamba" | "micromamba" => &["env", "list"],
            _ => continue,
        };
        if let Ok(out) = Command::new(&mgr.path).args(args).output()
            && out.status.success()
        {
            candidates.extend(parse_env_list_candidates(
                &String::from_utf8_lossy(&out.stdout),
                env_name,
            ));
        }
    }

    pick_best_env_candidate(candidates, env_name, cgat_home)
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
    fn builds_env_install_script_with_139_mirror_fast_path_and_fallback() {
        let script = build_env_install_script(
            "export MAMBA_ROOT_PREFIX='/home/u/.cgat/micromamba'",
            Path::new("/home/u/bin/GPM_Web/server"),
            Path::new("/home/u/bin/GPM_Web/server/install.sh"),
            "",
            "",
        );
        assert!(script.contains("https://riceome.hzau.edu.cn/cgat/downloads/envs"));
        assert!(script.contains("conda-unpack"));
        assert!(script.contains("cgat-server-owner.tsv"));
        assert!(script.contains("--check"));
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

    #[test]
    fn detects_env_spec_drift_and_missing_tools() {
        let dir = tempfile::tempdir().unwrap();
        let srv = dir.path().join("server");
        let env_dir = dir.path().join("envs/cgat-server");
        std::fs::create_dir_all(&srv).unwrap();
        std::fs::create_dir_all(env_dir.join("conda-meta")).unwrap();
        std::fs::create_dir_all(env_dir.join("bin")).unwrap();

        let spec_name = if matches!(std::env::consts::ARCH, "aarch64" | "arm64") {
            "cgat-server.linux-aarch64.conda-spec.txt"
        } else {
            "cgat-server.conda-spec.txt"
        };
        let spec_path = srv.join(spec_name);
        std::fs::write(&spec_path, "python=3.11\nminimap2=2.28\n").unwrap();
        let expected_sha = sha256_file_hex(&spec_path).unwrap();

        // 1) Unmanaged (no owner marker)
        let unmanaged = inspect_env_drift(Some(&srv), Some(env_dir.to_str().unwrap()), "cgat-server");
        assert_eq!(unmanaged.sync_status, "unmanaged");
        assert!(!unmanaged.needs_update);

        // 2) Add owner marker + outdated spec hash + all required binaries
        std::fs::write(
            env_dir.join("conda-meta/cgat-server-owner.tsv"),
            "key\tvalue\nschema_version\t1\nenvironment_name\tcgat-server\n",
        )
        .unwrap();
        for cmd in REQUIRED_ENV_COMMANDS {
            std::fs::write(env_dir.join("bin").join(cmd), "#!/bin/sh\n").unwrap();
        }
        std::fs::write(
            env_dir.join("conda-meta/cgat-server-state.tsv"),
            "key\tvalue\nspec_sha256\tdeadbeef00000000\nverified_at_utc\t2026-01-01T00:00:00Z\n",
        )
        .unwrap();
        let outdated = inspect_env_drift(Some(&srv), Some(env_dir.to_str().unwrap()), "cgat-server");
        assert_eq!(outdated.sync_status, "outdated");
        assert!(outdated.needs_update);
        assert!(outdated.missing_commands.is_empty());

        // 3) Matching spec hash + all binaries -> up_to_date
        std::fs::write(
            env_dir.join("conda-meta/cgat-server-state.tsv"),
            format!("key\tvalue\nspec_sha256\t{expected_sha}\nverified_at_utc\t2026-12-09T00:00:00Z\n"),
        )
        .unwrap();
        let ok = inspect_env_drift(Some(&srv), Some(env_dir.to_str().unwrap()), "cgat-server");
        assert_eq!(ok.sync_status, "up_to_date");
        assert!(!ok.needs_update);

        // 4) Remove a required binary -> incomplete & needs_update
        std::fs::remove_file(env_dir.join("bin/hifiasm")).unwrap();
        let incomplete = inspect_env_drift(Some(&srv), Some(env_dir.to_str().unwrap()), "cgat-server");
        assert_eq!(incomplete.sync_status, "incomplete");
        assert!(incomplete.needs_update);
        assert_eq!(incomplete.missing_commands, vec!["hifiasm".to_string()]);
    }

    #[test]
    fn discovers_env_from_environments_txt_and_single_column_micromamba_list() {
        let dir = tempfile::tempdir().unwrap();
        let unmanaged = dir.path().join("other/envs/cgat-server");
        let managed = dir.path().join("custom/mamba/envs/cgat-server");
        std::fs::create_dir_all(unmanaged.join("bin")).unwrap();
        std::fs::create_dir_all(managed.join("bin")).unwrap();
        std::fs::create_dir_all(managed.join("conda-meta")).unwrap();
        std::fs::write(
            managed.join("conda-meta/cgat-server-owner.tsv"),
            "key\tvalue\nschema_version\t1\nenvironment_name\tcgat-server\n",
        )
        .unwrap();
        std::fs::write(
            managed.join("conda-meta/cgat-server-state.tsv"),
            "key\tvalue\nspec_sha256\tabcdef123456\n",
        )
        .unwrap();

        let env_txt = dir.path().join("environments.txt");
        std::fs::write(
            &env_txt,
            format!("{}\n{}\n", unmanaged.display(), managed.display()),
        )
        .unwrap();

        let from_txt = collect_environments_txt_candidates(&env_txt, "cgat-server");
        assert_eq!(from_txt.len(), 2);
        let best = pick_best_env_candidate(from_txt, "cgat-server", None).unwrap();
        assert_eq!(PathBuf::from(best), std::fs::canonicalize(&managed).unwrap());

        // Single-column micromamba env list output (blank Name column for external prefixes)
        let list_out = format!(
            "  Name  Active  Path\n────────────────────\n  base  *       /tmp/mamba\n                {}\n                {}\n",
            unmanaged.display(),
            managed.display()
        );
        let from_list = parse_env_list_candidates(&list_out, "cgat-server");
        assert_eq!(from_list.len(), 2);
        let best2 = pick_best_env_candidate(from_list, "cgat-server", None).unwrap();
        assert_eq!(PathBuf::from(best2), std::fs::canonicalize(&managed).unwrap());
    }
}
