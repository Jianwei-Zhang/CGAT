use std::path::Path;
use std::process::Command;

use anyhow::{Result, bail};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use uuid::Uuid;

use crate::scheduler::adapters::shell_quote;
use crate::scheduler::jobs::JobManager;
use crate::scheduler::{JobKind, JobRecord, JobSpec, SchedulerKind, SchedulerProfile};

const MIRROR_MANIFEST_URLS: &[&str] = &[
    "https://riceome.hzau.edu.cn/cgat/downloads/latest-gpm-web.json",
    "https://riceome.hzau.edu.cn/cgat/downloads/latest.json",
];
const GITHUB_LATEST_RELEASE_URL: &str =
    "https://api.github.com/repos/Jianwei-Zhang/CGAT/releases/latest";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SelfUpdateStatus {
    pub current_version: String,
    pub latest_version: Option<String>,
    pub has_update: bool,
    pub source: String, // "139-mirror" | "github" | "custom" | "offline"
    pub release_url: Option<String>,
    pub notes: Option<String>,
    pub arch: String,
    pub checked_at: String,
    pub error: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(rename_all = "camelCase")]
pub struct SelfUpdateApplyRequest {
    /// "auto" (139 mirror -> github) | "mirror" | "github"
    #[serde(default)]
    pub source: Option<String>,
    #[serde(default)]
    pub version: Option<String>,
}

pub fn check_self_update(current_version: &str) -> SelfUpdateStatus {
    let arch = std::env::consts::ARCH.to_string();
    let checked_at = chrono::Utc::now().to_rfc3339();

    if let Ok(custom_url) = std::env::var("CGAT_UPDATE_MANIFEST_URL")
        && !custom_url.trim().is_empty()
    {
        if let Ok(parsed) = fetch_and_parse_manifest(custom_url.trim()) {
            return build_status(current_version, parsed, "custom", arch, checked_at);
        }
    }

    for url in MIRROR_MANIFEST_URLS {
        if let Ok(parsed) = fetch_and_parse_manifest(url) {
            return build_status(current_version, parsed, "139-mirror", arch, checked_at);
        }
    }

    if let Ok(parsed) = fetch_and_parse_manifest(GITHUB_LATEST_RELEASE_URL) {
        return build_status(current_version, parsed, "github", arch, checked_at);
    }

    SelfUpdateStatus {
        current_version: current_version.to_string(),
        latest_version: None,
        has_update: false,
        source: "offline".to_string(),
        release_url: None,
        notes: None,
        arch,
        checked_at,
        error: Some("无法连接 139 镜像源或 GitHub Releases（集群离线或网络受限）".to_string()),
    }
}

pub struct ParsedManifest {
    pub version: String,
    pub release_url: Option<String>,
    pub notes: Option<String>,
}

fn build_status(
    current_version: &str,
    parsed: ParsedManifest,
    source: &str,
    arch: String,
    checked_at: String,
) -> SelfUpdateStatus {
    let has_update = is_version_newer(&parsed.version, current_version);
    SelfUpdateStatus {
        current_version: current_version.to_string(),
        latest_version: Some(parsed.version),
        has_update,
        source: source.to_string(),
        release_url: parsed.release_url,
        notes: parsed.notes,
        arch,
        checked_at,
        error: None,
    }
}

fn fetch_and_parse_manifest(url: &str) -> Result<ParsedManifest> {
    let raw = if let Some(file_path) = url.strip_prefix("file://") {
        std::fs::read_to_string(file_path)?
    } else {
        let out = Command::new("curl")
            .args([
                "-fsSL",
                "--connect-timeout",
                "3",
                "--max-time",
                "6",
                "-H",
                "Accept: application/vnd.github+json, application/json",
                "-H",
                "User-Agent: cgat-gpm-web",
                url,
            ])
            .output()?;
        if !out.status.success() {
            bail!("curl failed for {url}");
        }
        String::from_utf8_lossy(&out.stdout).into_owned()
    };
    parse_manifest_json(&raw)
}

pub fn parse_manifest_json(raw: &str) -> Result<ParsedManifest> {
    let val: Value = serde_json::from_str(raw)?;
    let raw_ver = val
        .get("version")
        .or_else(|| val.get("tag_name"))
        .or_else(|| val.get("latestVersion"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| anyhow::anyhow!("manifest missing version/tag_name"))?;
    let version = raw_ver.trim_start_matches('v').to_string();
    let release_url = val
        .get("html_url")
        .or_else(|| val.get("url"))
        .or_else(|| val.get("releaseUrl"))
        .and_then(Value::as_str)
        .map(ToString::to_string);
    let notes = val
        .get("notes")
        .or_else(|| val.get("body"))
        .or_else(|| val.get("name"))
        .and_then(Value::as_str)
        .map(|s| s.chars().take(600).collect());
    Ok(ParsedManifest {
        version,
        release_url,
        notes,
    })
}

pub fn is_version_newer(candidate: &str, current: &str) -> bool {
    let parse = |s: &str| -> Vec<u64> {
        s.trim()
            .trim_start_matches('v')
            .split(['.', '-', '+'])
            .take(3)
            .map(|part| part.parse::<u64>().unwrap_or(0))
            .collect()
    };
    let a = parse(candidate);
    let b = parse(current);
    for i in 0..3 {
        let av = a.get(i).copied().unwrap_or(0);
        let bv = b.get(i).copied().unwrap_or(0);
        if av != bv {
            return av > bv;
        }
    }
    false
}

pub fn submit_self_update_job(
    jobs: &JobManager,
    cgat_home: &Path,
    req: &SelfUpdateApplyRequest,
) -> Result<JobRecord> {
    let source = match req.source.as_deref().unwrap_or("auto").trim() {
        "" | "auto" => "auto",
        "mirror" => "mirror",
        "github" => "github",
        other => bail!("不支持的更新源: {other}（仅支持 auto / mirror / github）"),
    };
    let ver_flag = req
        .version
        .as_deref()
        .map(str::trim)
        .filter(|v| !v.is_empty())
        .map(|v| format!(" --version {}", shell_quote(v.trim_start_matches('v'))))
        .unwrap_or_default();

    let script_body = format!(
        r#"set -euo pipefail
INSTALL_PREFIX="${{GPM_WEB_PREFIX:-$HOME/bin/GPM_Web}}"
BIN_DIR="${{GPM_WEB_BIN_DIR:-$HOME/bin}}"
TMP_SCRIPT="$(mktemp "${{TMPDIR:-/tmp}}/install-gpm-web.XXXXXX.sh")"
trap 'rm -f "$TMP_SCRIPT"' EXIT

echo "[1/3] 正在获取最新在线安装脚本（优先 139 镜像源 -> GitHub）..."
DOWNLOADED=0
for url in \
  "https://riceome.hzau.edu.cn/cgat/downloads/install-gpm-web.sh" \
  "https://raw.githubusercontent.com/Jianwei-Zhang/CGAT/master/GPM2.0/scripts/install-gpm-web.sh" \
  "https://ghproxy.net/https://raw.githubusercontent.com/Jianwei-Zhang/CGAT/master/GPM2.0/scripts/install-gpm-web.sh"; do
  if curl -fsSL --connect-timeout 8 --max-time 30 "$url" -o "$TMP_SCRIPT" 2>/dev/null; then
    if head -n 1 "$TMP_SCRIPT" | grep -q "^#!"; then
      echo "  -> 获取成功: $url"
      DOWNLOADED=1
      break
    fi
  fi
done
if [[ "$DOWNLOADED" -ne 1 ]]; then
  echo "ERROR: 无法从 139 镜像源或 GitHub 获取 install-gpm-web.sh。" >&2
  exit 1
fi

echo "[2/3] 开始下载校验并原子更新 CGAT / gpm-web（不影响正在集群或后台运行的计算作业）..."
bash "$TMP_SCRIPT" --source {source} --prefix "$INSTALL_PREFIX" --bin-dir "$BIN_DIR"{ver_flag}

echo "[3/3] 在线更新完成！"
echo "      - 浏览器按 F5 / Ctrl+R 即可启用新版前端界面"
echo "      - 下次在终端重跑 cgat 即切换至新版后端服务（已有集群作业与断线后台任务不受影响）"
"#
    );

    let profile = SchedulerProfile {
        id: "self-update-local".into(),
        name: "CGAT 在线更新 (Local)".into(),
        kind: SchedulerKind::Local,
        is_default: false,
        queue: String::new(),
        cpus: 2,
        memory_gb: 0,
        walltime: String::new(),
        account: String::new(),
        arch_hint: std::env::consts::ARCH.to_string(),
        conda_env: String::new(),
        setup_commands: vec![],
        extra_directives: vec![],
        custom: None,
        allow_local_on_cluster: true,
    };

    let id = format!("self-update-{}", &Uuid::new_v4().to_string()[..8]);
    let script_dir = jobs.jobs_root().join(&id);
    std::fs::create_dir_all(&script_dir)?;
    let spec = JobSpec {
        id: id.clone(),
        kind: JobKind::ServerUpdate,
        title: format!(
            "CGAT 在线更新 ({})",
            req.version.as_deref().unwrap_or("latest")
        ),
        job_name: format!("cgat_update_{id}"),
        working_dir: cgat_home.to_path_buf(),
        script_dir,
        body_commands: script_body,
        project_workspace_root: None,
        server_workspace_root: None,
        metadata: json!({
            "selfUpdate": true,
            "source": source,
            "targetVersion": req.version,
        }),
    };
    jobs.submit_job(spec, &profile, None)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn compares_semver_and_parses_release_manifests() {
        assert!(is_version_newer("2.0.25", "2.0.24"));
        assert!(is_version_newer("v2.1.0", "2.0.24"));
        assert!(!is_version_newer("2.0.24", "2.0.24"));
        assert!(!is_version_newer("2.0.23", "2.0.24"));

        let gh = parse_manifest_json(
            r#"{"tag_name":"v2.0.26","html_url":"https://github.com/Jianwei-Zhang/CGAT/releases/tag/v2.0.26","body":"Fixes"}"#,
        )
        .unwrap();
        assert_eq!(gh.version, "2.0.26");
        assert!(is_version_newer(&gh.version, "2.0.24"));

        let mirror = parse_manifest_json(
            r#"{"version":"2.0.27","releaseUrl":"https://riceome.hzau.edu.cn/cgat/downloads/v2.0.27","notes":"Mirror release"}"#,
        )
        .unwrap();
        assert_eq!(mirror.version, "2.0.27");
    }
}
