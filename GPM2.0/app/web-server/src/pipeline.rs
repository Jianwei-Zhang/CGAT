use std::collections::HashSet;
use std::fs;
use std::path::Path;

use anyhow::{Result, anyhow, bail};
use serde::{Deserialize, Serialize};
use serde_json::json;
use uuid::Uuid;

use crate::fs_browse::expand_tilde;
use crate::scheduler::adapters::shell_quote;
use crate::scheduler::jobs::JobManager;
use crate::scheduler::{JobKind, JobRecord, JobSpec, SchedulerProfile};

const ALLOWED_GAP_TOOLS: &[&str] = &["degap", "tgsgapcloser", "quartet", "lrgapcloser", "none"];

#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct RawPipelineRequest {
    #[serde(default)]
    pub project_name: String,
    /// "denovo" (ref + ds) | "backbone" (backbone + optional ds) | "resume" (existing --out)
    #[serde(default = "default_entry_mode")]
    pub entry_mode: String,
    #[serde(default)]
    pub reference_fasta: String,
    #[serde(default)]
    pub backbone_fasta: String,
    #[serde(default)]
    pub assemblies: Vec<String>,
    #[serde(default)]
    pub hifi_reads: Vec<String>,
    #[serde(default)]
    pub ont_reads: Vec<String>,
    #[serde(default)]
    pub cen_fasta: String,
    #[serde(default)]
    pub output_dir: String,
    #[serde(default)]
    pub gap_tools: Vec<String>,
    #[serde(default)]
    pub telomere_tools: String,
    #[serde(default)]
    pub threads: Option<u32>,
    #[serde(default)]
    pub extra_args: String,
    #[serde(default)]
    pub profile_id: String,
    #[serde(default)]
    pub script_override: Option<String>,
}

fn default_entry_mode() -> String {
    "denovo".to_string()
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct PipelinePreviewResponse {
    pub command_line: String,
    pub script_content: String,
    pub output_dir: String,
    pub profile: SchedulerProfile,
    pub kind: JobKind,
    pub warnings: Vec<String>,
}

pub fn build_pipeline_spec(
    req: &RawPipelineRequest,
    server_root: Option<&Path>,
    default_workspace_root: &Path,
    jobs: &JobManager,
    job_id: Option<String>,
) -> Result<(JobSpec, SchedulerProfile, String, Vec<String>)> {
    let srv = server_root.ok_or_else(|| {
        anyhow!("未配置 CGAT Server 根目录（启动 gpm-web 时请传 --server-root /path/to/GPM2.0/server）")
    })?;
    let run_sh = srv.join("run.sh");
    if !run_sh.is_file() {
        bail!("未找到 {}", run_sh.display());
    }

    let profile = if !req.profile_id.trim().is_empty() {
        jobs.profiles()
            .get(req.profile_id.trim())
            .ok_or_else(|| anyhow!("找不到指定的调度器 Profile: {}", req.profile_id))?
    } else {
        jobs.profiles()
            .default_profile()
            .ok_or_else(|| anyhow!("没有可用的调度器 Profile"))?
    };

    let mode = req.entry_mode.trim().to_ascii_lowercase();
    let mut warnings = Vec::new();

    let project_name = req.project_name.trim();
    let out_dir = if !req.output_dir.trim().is_empty() {
        expand_tilde(req.output_dir.trim())
    } else if !project_name.is_empty() {
        default_workspace_root.join(sanitize_dir_name(project_name))
    } else {
        bail!("请填写项目名称或输出工作区目录 (--out)");
    };

    let assemblies = clean_path_list(&req.assemblies);
    let hifi = clean_path_list(&req.hifi_reads);
    let ont = clean_path_list(&req.ont_reads);
    validate_reads_uniqueness(&hifi, &ont)?;

    let mut args = Vec::<String>::new();
    let (kind, entrypoint) = if mode == "resume" {
        let run_all = out_dir.join("run_all.sh");
        if run_all.is_file() {
            (JobKind::ServerResume, run_all)
        } else {
            args.push("--out".into());
            args.push(out_dir.to_string_lossy().into_owned());
            (JobKind::ServerResume, run_sh.clone())
        }
    } else if mode == "backbone" {
        let backbone = req.backbone_fasta.trim();
        if backbone.is_empty() {
            bail!("骨架模式必须提供初始骨架 FASTA (--backbone)");
        }
        if assemblies.is_empty() && hifi.is_empty() && ont.is_empty() {
            bail!("骨架精修模式必须至少提供供体组装 (--ds) 或 HiFi/ONT 原始测序读段");
        }
        args.push("--backbone".into());
        args.push(expand_tilde(backbone).to_string_lossy().into_owned());
        if !assemblies.is_empty() {
            args.push("--ds".into());
            args.extend(assemblies.iter().cloned());
        }
        args.push("--out".into());
        args.push(out_dir.to_string_lossy().into_owned());
        (JobKind::ServerPipeline, run_sh.clone())
    } else {
        // Default: De novo assembly mode (--ref + --ds)
        let ref_fa = req.reference_fasta.trim();
        if ref_fa.is_empty() {
            bail!("De novo 模式必须提供参考基因组 FASTA (--ref)");
        }
        if assemblies.is_empty() {
            bail!("De novo 模式必须至少提供一个组装 FASTA (--ds)");
        }
        args.push("--ref".into());
        args.push(expand_tilde(ref_fa).to_string_lossy().into_owned());
        args.push("--ds".into());
        args.extend(assemblies.iter().cloned());
        args.push("--out".into());
        args.push(out_dir.to_string_lossy().into_owned());
        (JobKind::ServerPipeline, run_sh.clone())
    };

    if !hifi.is_empty() {
        args.push("--hifi".into());
        args.extend(hifi.iter().cloned());
    }
    if !ont.is_empty() {
        args.push("--ont".into());
        args.extend(ont.iter().cloned());
    }

    if !req.cen_fasta.trim().is_empty() {
        args.push("--cen".into());
        args.push(expand_tilde(req.cen_fasta.trim()).to_string_lossy().into_owned());
    }

    let gap_tools: Vec<String> = req
        .gap_tools
        .iter()
        .map(|s| s.trim().to_ascii_lowercase())
        .filter(|s| !s.is_empty())
        .collect();
    if !gap_tools.is_empty() {
        for tool in &gap_tools {
            if !ALLOWED_GAP_TOOLS.contains(&tool.as_str()) {
                bail!("未知的 Gap 填补工具: {tool}");
            }
        }
        if gap_tools.contains(&"none".to_string()) && gap_tools.len() > 1 {
            bail!("gapTools 中的 'none' 不能与其他工具同时选择");
        }
        if !gap_tools.contains(&"none".to_string()) && hifi.is_empty() && ont.is_empty() && mode != "resume" {
            bail!("启用 Gap 填补工具（{}）时必须提供 --hifi 或 --ont 读段", gap_tools.join(","));
        }
        args.push("--gapfill-tools".into());
        args.push(gap_tools.join(","));
    } else if hifi.is_empty() && ont.is_empty() && mode != "resume" {
        warnings.push("未提供 HiFi/ONT 原始读段：将只运行 LGZ 骨架构建（不执行 gap/端粒精修）。".into());
    }

    let tel_tools = req.telomere_tools.trim();
    if !tel_tools.is_empty() {
        args.push("--telomere-tools".into());
        args.push(tel_tools.to_string());
    }

    let threads = req.threads.unwrap_or(profile.cpus).max(1);
    if mode != "resume" || req.threads.is_some() {
        args.push("--threads".into());
        args.push(threads.to_string());
    }

    let mut command_line = format!(
        "bash {} {}",
        shell_quote(&entrypoint.to_string_lossy()),
        args.iter().map(|a| format_cli_arg(a)).collect::<Vec<_>>().join(" ")
    );
    if !req.extra_args.trim().is_empty() {
        command_line.push(' ');
        command_line.push_str(req.extra_args.trim());
    }

    let id = job_id.unwrap_or_else(|| format!("srv-{}", &Uuid::new_v4().to_string()[..8]));
    let script_dir = jobs.jobs_root().join(&id);
    let label_name = if !project_name.is_empty() {
        project_name.to_string()
    } else {
        out_dir
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("cgat_run")
            .to_string()
    };
    let title = if kind == JobKind::ServerResume {
        format!("续跑 Server 项目: {label_name}")
    } else {
        format!("原始数据全流程: {label_name}")
    };

    let body_commands = format!(
        "mkdir -p {}\n{}",
        shell_quote(&out_dir.to_string_lossy()),
        command_line
    );

    let spec = JobSpec {
        id: id.clone(),
        kind,
        title,
        job_name: format!("gpm_{}", sanitize_dir_name(&label_name)),
        working_dir: srv.to_path_buf(),
        script_dir,
        body_commands,
        project_workspace_root: None,
        server_workspace_root: Some(out_dir.to_string_lossy().into_owned()),
        metadata: json!({
            "projectName": label_name,
            "entryMode": mode,
            "outputDir": out_dir.to_string_lossy(),
            "referenceFasta": req.reference_fasta,
            "backboneFasta": req.backbone_fasta,
            "assemblies": assemblies,
            "hifiReads": hifi,
            "ontReads": ont,
            "gapTools": gap_tools,
            "telomereTools": tel_tools,
            "threads": threads,
        }),
    };

    Ok((spec, profile, command_line, warnings))
}

pub fn preview_pipeline(
    req: &RawPipelineRequest,
    server_root: Option<&Path>,
    default_workspace_root: &Path,
    jobs: &JobManager,
) -> Result<PipelinePreviewResponse> {
    let (spec, profile, command_line, warnings) = build_pipeline_spec(
        req,
        server_root,
        default_workspace_root,
        jobs,
        Some("preview".into()),
    )?;
    let script_content = jobs.preview_script(&spec, &profile)?;
    Ok(PipelinePreviewResponse {
        command_line,
        script_content,
        output_dir: spec.server_workspace_root.unwrap_or_default(),
        profile,
        kind: spec.kind,
        warnings,
    })
}

pub fn submit_pipeline(
    req: &RawPipelineRequest,
    server_root: Option<&Path>,
    default_workspace_root: &Path,
    jobs: &JobManager,
) -> Result<JobRecord> {
    let (spec, profile, _command_line, _warnings) =
        build_pipeline_spec(req, server_root, default_workspace_root, jobs, None)?;
    fs::create_dir_all(&spec.script_dir)?;
    jobs.submit_job(spec, &profile, req.script_override.as_deref())
}

fn clean_path_list(items: &[String]) -> Vec<String> {
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    for raw in items {
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            continue;
        }
        let expanded = expand_tilde(trimmed).to_string_lossy().into_owned();
        if seen.insert(expanded.clone()) {
            out.push(expanded);
        }
    }
    out
}

fn validate_reads_uniqueness(hifi: &[String], ont: &[String]) -> Result<()> {
    let hifi_set: HashSet<&str> = hifi.iter().map(String::as_str).collect();
    for path in ont {
        if hifi_set.contains(path.as_str()) {
            bail!("同一测序文件不能同时标记为 HiFi 和 ONT: {path}");
        }
    }
    Ok(())
}

fn format_cli_arg(arg: &str) -> String {
    if arg.starts_with('-')
        && arg
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
    {
        arg.to_string()
    } else {
        shell_quote(arg)
    }
}

fn sanitize_dir_name(raw: &str) -> String {
    let cleaned: String = raw
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '_' || c == '-' || c == '.' {
                c
            } else {
                '_'
            }
        })
        .take(64)
        .collect();
    if cleaned.is_empty() {
        "gpm_project".to_string()
    } else {
        cleaned
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::scheduler::detect_environment;
    use crate::scheduler::profiles::ProfileStore;
    use tokio::sync::broadcast;

    fn make_test_manager(dir: &Path) -> JobManager {
        let env = detect_environment(None);
        let profiles = ProfileStore::load_or_init(dir, &env).unwrap();
        let (tx, _rx) = broadcast::channel(16);
        JobManager::open(dir, profiles, env, tx).unwrap()
    }

    #[test]
    fn builds_and_validates_denovo_pipeline_preview() {
        let dir = tempfile::tempdir().unwrap();
        let srv = dir.path().join("server");
        fs::create_dir_all(&srv).unwrap();
        fs::write(srv.join("run.sh"), "#!/usr/bin/env bash\n").unwrap();

        let jobs = make_test_manager(dir.path());
        let req = RawPipelineRequest {
            project_name: "wheat_test".into(),
            entry_mode: "denovo".into(),
            reference_fasta: "/data/ref.fa".into(),
            backbone_fasta: String::new(),
            assemblies: vec!["/data/hifiasm.fa".into(), "/data/verkko.fa".into()],
            hifi_reads: vec!["/data/hifi.fq.gz".into()],
            ont_reads: vec!["/data/ont.fq.gz".into()],
            cen_fasta: String::new(),
            output_dir: String::new(),
            gap_tools: vec!["degap".into(), "quartet".into()],
            telomere_tools: "all".into(),
            threads: Some(32),
            extra_args: String::new(),
            profile_id: String::new(),
            script_override: None,
        };

        let preview = preview_pipeline(&req, Some(&srv), dir.path(), &jobs).unwrap();
        assert!(preview.command_line.contains("--ref '/data/ref.fa'"));
        assert!(preview.command_line.contains("--ds '/data/hifiasm.fa' '/data/verkko.fa'"));
        assert!(preview.command_line.contains("--hifi '/data/hifi.fq.gz'"));
        assert!(preview.command_line.contains("--ont '/data/ont.fq.gz'"));
        assert!(preview.command_line.contains("--gapfill-tools 'degap,quartet'"));
        assert!(preview.command_line.contains("--telomere-tools 'all'"));
        assert!(preview.command_line.contains("--threads '32'"));
        assert!(preview.script_content.contains("mamba activate 'cgat-server'"));

        // Same file in both HiFi and ONT must be rejected
        let mut dup_req = req.clone();
        dup_req.ont_reads = vec!["/data/hifi.fq.gz".into()];
        assert!(preview_pipeline(&dup_req, Some(&srv), dir.path(), &jobs).is_err());
    }
}
