use std::fs;
use std::path::{Path, PathBuf};

use anyhow::{Result, bail};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::scheduler::{JobKind, JobRecord, JobState};

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct JobProgressStep {
    pub id: String,
    pub name: String,
    pub status: String, // "pending" | "running" | "succeeded" | "failed" | "cached" | "skipped"
    pub execution: Option<String>,
    pub detail: Option<String>,
    pub duration_seconds: Option<f64>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct JobReportLink {
    pub id: String,
    pub title: String,
    pub kind: String,
    pub path: Option<String>,
    pub url: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct JobProgressSnapshot {
    pub job_id: String,
    pub state: JobState,
    pub percent: u8,
    pub indeterminate: bool,
    pub current_stage: String,
    pub completed_steps: usize,
    pub total_steps: usize,
    pub elapsed_seconds: Option<i64>,
    pub steps: Vec<JobProgressStep>,
    pub recent_lines: Vec<String>,
    pub reports: Vec<JobReportLink>,
    pub primary_report_url: String,
}

pub fn inspect_job_progress(job: &JobRecord) -> JobProgressSnapshot {
    let elapsed_seconds = compute_elapsed_seconds(&job.created_at, job.finished_at.as_deref());
    let reports = discover_job_reports(job);
    let primary_report_url = reports
        .first()
        .map(|r| r.url.clone())
        .unwrap_or_else(|| format!("/api/jobs/{}/report?id=builtin", job.id));

    let mut steps = Vec::new();
    let mut recent_lines = Vec::new();

    if let Some(ref srv_ws) = job.server_workspace_root {
        let ws = Path::new(srv_ws);
        if matches!(job.kind, JobKind::ServerPipeline | JobKind::ServerResume) {
            steps = read_server_manifest_steps(ws);
            recent_lines = read_tail_lines(&ws.join(".runtime/logs/progress.log"), 40);
        } else if job.kind == JobKind::ManualRefinement {
            steps = read_manual_refinement_steps(job, ws);
        }
    }

    if recent_lines.is_empty() {
        recent_lines = read_tail_lines(Path::new(&job.stdout_path), 40);
    }

    if steps.is_empty() {
        steps = synthesize_lifecycle_steps(job);
    }

    let total_steps = steps.len().max(1);
    let completed_steps = steps
        .iter()
        .filter(|s| matches!(s.status.as_str(), "succeeded" | "cached" | "skipped"))
        .count();

    let (percent, indeterminate) = match job.state {
        JobState::Succeeded => (100, false),
        JobState::Failed | JobState::Cancelled => {
            let pct = ((completed_steps * 100) / total_steps).clamp(10, 100) as u8;
            (pct, false)
        }
        JobState::Queued => (8, true),
        JobState::Running => {
            if steps.len() > 2 && completed_steps > 0 {
                let pct = ((completed_steps * 95) / total_steps).clamp(15, 95) as u8;
                (pct, false)
            } else {
                (45, true)
            }
        }
        JobState::Unknown => (20, true),
    };

    let current_stage = steps
        .iter()
        .find(|s| s.status == "running")
        .or_else(|| steps.iter().rev().find(|s| s.status == "failed"))
        .or_else(|| steps.iter().rev().find(|s| s.status == "succeeded" || s.status == "cached"))
        .map(|s| s.name.clone())
        .or_else(|| job.stage_summary.clone())
        .unwrap_or_else(|| job.state.as_str().to_string());

    JobProgressSnapshot {
        job_id: job.id.clone(),
        state: job.state,
        percent,
        indeterminate,
        current_stage,
        completed_steps,
        total_steps,
        elapsed_seconds,
        steps,
        recent_lines,
        reports,
        primary_report_url,
    }
}

pub fn discover_job_reports(job: &JobRecord) -> Vec<JobReportLink> {
    let mut links = Vec::new();
    let job_id = &job.id;

    if let Some(ref srv_ws) = job.server_workspace_root {
        let ws = Path::new(srv_ws);

        // Manual refinement batch report first for manual jobs
        if job.kind == JobKind::ManualRefinement
            && let Some(batch) = job.metadata.get("batchSha256").and_then(Value::as_str)
        {
            for rel in [
                format!("08_refinement_jobs/02_manual/{batch}/03_report/report.html"),
                format!(".run_all/manual_refinement/{batch}/03_report/report.html"),
            ] {
                let p = ws.join(&rel);
                if p.is_file() {
                    links.push(JobReportLink {
                        id: "manual_report".into(),
                        title: "手动精修批次全过程报告 (HTML)".into(),
                        kind: "manual_refinement".into(),
                        path: Some(p.to_string_lossy().into_owned()),
                        url: format!("/api/jobs/{job_id}/report?id=manual_report"),
                    });
                    break;
                }
            }
        }

        // Top-level Server unified report
        let main_report = ws.join("06_report/report.html");
        if main_report.is_file() {
            links.push(JobReportLink {
                id: "server_main".into(),
                title: "CGAT 全过程综合报告 (06_report/report.html)".into(),
                kind: "server_main".into(),
                path: Some(main_report.to_string_lossy().into_owned()),
                url: format!("/api/jobs/{job_id}/report?id=server_main"),
            });
        }

        // LGZ stage process report
        let lgz_report = ws.join("06_report/01_lgz/report.html");
        if lgz_report.is_file() {
            links.push(JobReportLink {
                id: "server_lgz".into(),
                title: "LGZ 骨架构建过程报告 (01_lgz/report.html)".into(),
                kind: "server_lgz".into(),
                path: Some(lgz_report.to_string_lossy().into_owned()),
                url: format!("/api/jobs/{job_id}/report?id=server_lgz"),
            });
        }

        // Per-tool refinement reports
        let ref_dir = ws.join("06_report/02_refinement");
        if ref_dir.is_dir()
            && let Ok(rd) = fs::read_dir(&ref_dir)
        {
            let mut tools: Vec<String> = rd
                .flatten()
                .filter_map(|e| {
                    let p = e.path().join("report.html");
                    p.is_file()
                        .then(|| e.file_name().to_string_lossy().into_owned())
                })
                .collect();
            tools.sort();
            for tool in tools {
                let p = ref_dir.join(&tool).join("report.html");
                let id = format!("ref_{tool}");
                links.push(JobReportLink {
                    id: id.clone(),
                    title: format!("精修工具报告: {tool}"),
                    kind: "refinement_tool".into(),
                    path: Some(p.to_string_lossy().into_owned()),
                    url: format!("/api/jobs/{job_id}/report?id={id}"),
                });
            }
        }

        // Legacy report fallback
        let legacy = ws.join("report/report.html");
        if links.is_empty() && legacy.is_file() {
            links.push(JobReportLink {
                id: "legacy_report".into(),
                title: "工作区报告 (report/report.html)".into(),
                kind: "legacy".into(),
                path: Some(legacy.to_string_lossy().into_owned()),
                url: format!("/api/jobs/{job_id}/report?id=legacy_report"),
            });
        }
    }

    // Always offer a built-in full-process execution summary report (script, timeline, stdout/stderr).
    links.push(JobReportLink {
        id: "builtin".into(),
        title: "作业执行摘要与完整日志报告 (HTML)".into(),
        kind: "builtin".into(),
        path: None,
        url: format!("/api/jobs/{job_id}/report?id=builtin"),
    });

    links
}

pub fn render_job_report_html(job: &JobRecord, requested_id: Option<&str>) -> Result<String> {
    let reports = discover_job_reports(job);
    let chosen = match requested_id.map(str::trim).filter(|s| !s.is_empty()) {
        Some(id) => reports.iter().find(|r| r.id == id),
        None => reports.first(),
    };

    if let Some(link) = chosen
        && let Some(ref file_path) = link.path
    {
        let path = PathBuf::from(file_path);
        if path.is_file() {
            return Ok(fs::read_to_string(&path)?);
        }
        bail!("报告文件不存在: {}", path.display());
    }

    Ok(render_builtin_report_html(job))
}

fn render_builtin_report_html(job: &JobRecord) -> String {
    let progress = inspect_job_progress(job);
    let script = read_bounded_text(Path::new(&job.script_path), 128 * 1024);
    let stdout = read_bounded_text(Path::new(&job.stdout_path), 256 * 1024);
    let stderr = read_bounded_text(Path::new(&job.stderr_path), 128 * 1024);

    let step_rows = progress
        .steps
        .iter()
        .map(|s| {
            format!(
                "<tr><td>{}</td><td><span class='pill {}'>{}</span></td><td>{}</td><td>{}</td></tr>",
                escape_html(&s.name),
                escape_html(&s.status),
                escape_html(&s.status),
                escape_html(s.execution.as_deref().unwrap_or("-")),
                escape_html(s.detail.as_deref().unwrap_or("-")),
            )
        })
        .collect::<Vec<_>>()
        .join("\n");

    format!(
        r#"<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>GPM 2.0 作业全过程报告 — {title}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; margin: 0; padding: 24px; background: #f8fafc; color: #0f172a; line-height: 1.5; }}
    .wrap {{ max-width: 1080px; margin: 0 auto; display: flex; flex-direction: column; gap: 16px; }}
    .card {{ background: #fff; border: 1px solid #cbd5e1; border-radius: 10px; padding: 16px 20px; }}
    h1 {{ margin: 0 0 8px; font-size: 20px; }}
    h2 {{ margin: 0 0 10px; font-size: 15px; }}
    .meta {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 8px; font-size: 13px; color: #334155; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid #e2e8f0; }}
    .pill {{ padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; background: #e2e8f0; }}
    .pill.succeeded, .pill.cached {{ background: #dcfce7; color: #166534; }}
    .pill.running {{ background: #dbeafe; color: #1e40af; }}
    .pill.failed {{ background: #fee2e2; color: #991b1b; }}
    pre {{ background: #0f172a; color: #e2e8f0; padding: 12px; border-radius: 8px; overflow: auto; font-size: 12px; max-height: 420px; white-space: pre-wrap; word-break: break-word; }}
  </style>
</head>
<body>
  <div class="wrap">
    <section class="card">
      <h1>{title}</h1>
      <div class="meta">
        <div><strong>作业 ID：</strong>{id}</div>
        <div><strong>状态：</strong><span class="pill {state}">{state}</span>（{percent}%）</div>
        <div><strong>调度器：</strong>{sched} {ext_id}</div>
        <div><strong>Profile：</strong>{profile}</div>
        <div><strong>创建时间：</strong>{created}</div>
        <div><strong>完成时间：</strong>{finished}</div>
        <div><strong>退出码：</strong>{exit_code}</div>
        <div><strong>工作区：</strong>{ws}</div>
      </div>
    </section>
    <section class="card">
      <h2>阶段执行明细（{done}/{total}）</h2>
      <table>
        <thead><tr><th>阶段</th><th>状态</th><th>执行方式</th><th>说明</th></tr></thead>
        <tbody>{step_rows}</tbody>
      </table>
    </section>
    <section class="card">
      <h2>提交脚本</h2>
      <pre>{script}</pre>
    </section>
    <section class="card">
      <h2>标准输出 (Stdout)</h2>
      <pre>{stdout}</pre>
    </section>
    <section class="card">
      <h2>标准错误 (Stderr)</h2>
      <pre>{stderr}</pre>
    </section>
  </div>
</body>
</html>"#,
        title = escape_html(&job.title),
        id = escape_html(&job.id),
        state = escape_html(job.state.as_str()),
        percent = progress.percent,
        sched = escape_html(job.scheduler_kind.as_str()),
        ext_id = escape_html(job.external_job_id.as_deref().unwrap_or("")),
        profile = escape_html(&job.profile_name),
        created = escape_html(&job.created_at),
        finished = escape_html(job.finished_at.as_deref().unwrap_or("-")),
        exit_code = job
            .exit_code
            .map(|c| c.to_string())
            .unwrap_or_else(|| "-".to_string()),
        ws = escape_html(job.server_workspace_root.as_deref().unwrap_or(&job.working_dir)),
        done = progress.completed_steps,
        total = progress.total_steps,
        step_rows = step_rows,
        script = escape_html(&script),
        stdout = escape_html(&stdout),
        stderr = escape_html(&stderr),
    )
}

fn read_server_manifest_steps(ws: &Path) -> Vec<JobProgressStep> {
    let manifest_path = ws.join("06_report/01_lgz/manifest.json");
    let Ok(raw) = fs::read_to_string(&manifest_path) else {
        return Vec::new();
    };
    let Ok(val) = serde_json::from_str::<Value>(&raw) else {
        return Vec::new();
    };
    let Some(units) = val
        .get("units")
        .or_else(|| val.get("steps"))
        .and_then(Value::as_array)
    else {
        return Vec::new();
    };

    units
        .iter()
        .enumerate()
        .map(|(idx, u)| {
            let id = u
                .get("unit_id")
                .or_else(|| u.get("stage_id"))
                .or_else(|| u.get("id"))
                .and_then(Value::as_str)
                .map(ToString::to_string)
                .unwrap_or_else(|| format!("step-{}", idx + 1));
            let name = u
                .get("label")
                .or_else(|| u.get("title"))
                .or_else(|| u.get("stage_id"))
                .or_else(|| u.get("unit_id"))
                .and_then(Value::as_str)
                .unwrap_or(&id)
                .to_string();
            let raw_status = u
                .get("status")
                .and_then(Value::as_str)
                .unwrap_or("pending")
                .to_ascii_lowercase();
            let execution = u
                .get("execution")
                .and_then(Value::as_str)
                .map(ToString::to_string);
            let status = match raw_status.as_str() {
                "success" | "succeeded" | "done" | "completed" => {
                    if execution.as_deref() == Some("cache_reused") {
                        "cached"
                    } else {
                        "succeeded"
                    }
                }
                "running" | "in_progress" => "running",
                "failed" | "error" => "failed",
                "skipped" => "skipped",
                _ => "pending",
            }
            .to_string();
            let duration_seconds = u
                .get("duration_seconds")
                .or_else(|| u.get("elapsed_seconds"))
                .and_then(Value::as_f64);
            let detail = u
                .get("summary")
                .or_else(|| u.get("not_executed_reason"))
                .and_then(Value::as_str)
                .map(ToString::to_string);
            JobProgressStep {
                id,
                name,
                status,
                execution,
                detail,
                duration_seconds,
            }
        })
        .collect()
}

fn read_manual_refinement_steps(job: &JobRecord, ws: &Path) -> Vec<JobProgressStep> {
    if let Some(stdout_str) = job.metadata.get("refineStdoutPath").and_then(Value::as_str)
        && let Ok(raw) = fs::read_to_string(stdout_str)
    {
        for line in raw.lines().rev() {
            let t = line.trim();
            if t.starts_with('{')
                && let Ok(val) = serde_json::from_str::<Value>(t)
                && let Some(results) = val.get("results").and_then(Value::as_array)
            {
                return results
                    .iter()
                    .enumerate()
                    .map(|(idx, row)| {
                        let lid = row
                            .get("locus_id")
                            .and_then(Value::as_str)
                            .unwrap_or("locus");
                        let tool = row.get("tool").and_then(Value::as_str).unwrap_or("tool");
                        let st = row.get("status").and_then(Value::as_str).unwrap_or("unknown");
                        let norm = match st {
                            "closed" | "extended" | "succeeded" => "succeeded",
                            "failed" | "input_unavailable" | "missing_reads" | "incomplete" => "failed",
                            _ => "succeeded",
                        };
                        JobProgressStep {
                            id: format!("mref-{idx}"),
                            name: format!("{lid} · {tool}"),
                            status: norm.into(),
                            execution: Some(st.into()),
                            detail: row.get("reason").and_then(Value::as_str).map(ToString::to_string),
                            duration_seconds: None,
                        }
                    })
                    .collect();
            }
        }
    }

    if let Some(batch) = job.metadata.get("batchSha256").and_then(Value::as_str) {
        let prep = ws.join(format!("08_refinement_jobs/02_manual/{batch}/prepared.json"));
        if let Ok(raw) = fs::read_to_string(&prep)
            && let Ok(val) = serde_json::from_str::<Value>(&raw)
            && let Some(loci) = val.get("loci").and_then(Value::as_array)
        {
            return loci
                .iter()
                .enumerate()
                .map(|(idx, l)| {
                    let lid = l.get("id").and_then(Value::as_str).unwrap_or("locus");
                    let st = l.get("status").and_then(Value::as_str).unwrap_or("prepared");
                    JobProgressStep {
                        id: format!("prep-{idx}"),
                        name: format!("位点准备: {lid}"),
                        status: if st == "prepared" { "running" } else { "failed" }.into(),
                        execution: Some(st.into()),
                        detail: l.get("reason").and_then(Value::as_str).map(ToString::to_string),
                        duration_seconds: None,
                    }
                })
                .collect();
        }
    }
    Vec::new()
}

fn synthesize_lifecycle_steps(job: &JobRecord) -> Vec<JobProgressStep> {
    let s1 = "succeeded";
    let (s2, s3, s4) = match job.state {
        JobState::Queued => ("running", "pending", "pending"),
        JobState::Running => ("succeeded", "running", "pending"),
        JobState::Succeeded => ("succeeded", "succeeded", "succeeded"),
        JobState::Failed => ("succeeded", "failed", "pending"),
        JobState::Cancelled => ("succeeded", "skipped", "skipped"),
        JobState::Unknown => ("succeeded", "running", "pending"),
    };
    vec![
        JobProgressStep {
            id: "submit".into(),
            name: "生成脚本并提交调度器".into(),
            status: s1.into(),
            execution: Some(job.scheduler_kind.as_str().into()),
            detail: job.external_job_id.clone().map(|id| format!("作业号 #{id}")),
            duration_seconds: None,
        },
        JobProgressStep {
            id: "queue".into(),
            name: "集群队列调度与环境前置激活".into(),
            status: s2.into(),
            execution: Some(job.profile_name.clone()),
            detail: None,
            duration_seconds: None,
        },
        JobProgressStep {
            id: "execute".into(),
            name: "核心任务执行".into(),
            status: s3.into(),
            execution: None,
            detail: job.stage_summary.clone(),
            duration_seconds: None,
        },
        JobProgressStep {
            id: "finalize".into(),
            name: "结果校验与全过程报告生成".into(),
            status: s4.into(),
            execution: None,
            detail: job.exit_code.map(|c| format!("exit code {c}")),
            duration_seconds: None,
        },
    ]
}

fn compute_elapsed_seconds(created_at: &str, finished_at: Option<&str>) -> Option<i64> {
    let start = DateTime::parse_from_rfc3339(created_at).ok()?.with_timezone(&Utc);
    let end = match finished_at {
        Some(f) => DateTime::parse_from_rfc3339(f).ok()?.with_timezone(&Utc),
        None => Utc::now(),
    };
    Some((end - start).num_seconds().max(0))
}

fn read_tail_lines(path: &Path, max_lines: usize) -> Vec<String> {
    let text = read_bounded_text(path, 64 * 1024);
    let lines: Vec<String> = text
        .lines()
        .map(str::trim_end)
        .filter(|l| !l.is_empty())
        .map(ToString::to_string)
        .collect();
    if lines.len() <= max_lines {
        lines
    } else {
        lines[lines.len() - max_lines..].to_vec()
    }
}

fn read_bounded_text(path: &Path, max_bytes: usize) -> String {
    let Ok(bytes) = fs::read(path) else {
        return String::new();
    };
    if bytes.len() <= max_bytes {
        String::from_utf8_lossy(&bytes).into_owned()
    } else {
        String::from_utf8_lossy(&bytes[bytes.len() - max_bytes..]).into_owned()
    }
}

fn escape_html(raw: &str) -> String {
    raw.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::scheduler::SchedulerKind;
    use serde_json::json;

    #[test]
    fn parses_server_manifest_progress_and_discovers_html_reports() {
        let dir = tempfile::tempdir().unwrap();
        let ws = dir.path();
        fs::create_dir_all(ws.join("06_report/01_lgz")).unwrap();
        fs::create_dir_all(ws.join("06_report/02_refinement/degap")).unwrap();
        fs::create_dir_all(ws.join(".runtime/logs")).unwrap();
        fs::write(ws.join("06_report/report.html"), "<html><body>MAIN REPORT</body></html>").unwrap();
        fs::write(ws.join("06_report/01_lgz/report.html"), "<html><body>LGZ</body></html>").unwrap();
        fs::write(ws.join("06_report/02_refinement/degap/report.html"), "<html><body>DEGAP</body></html>").unwrap();
        fs::write(ws.join(".runtime/logs/progress.log"), "stage1 ok\nstage2 running\n").unwrap();
        fs::write(
            ws.join("06_report/01_lgz/manifest.json"),
            json!({
                "units": [
                    { "unit_id": "prepare", "label": "准备输入", "status": "success", "execution": "computed" },
                    { "unit_id": "align", "label": "参考比对", "status": "success", "execution": "cache_reused" },
                    { "unit_id": "lgz", "label": "LGZ 拼装", "status": "running" },
                    { "unit_id": "refine", "label": "补洞精修", "status": "pending" }
                ]
            })
            .to_string(),
        )
        .unwrap();

        let job = JobRecord {
            id: "srv-abc123".into(),
            kind: JobKind::ServerPipeline,
            title: "Test Run".into(),
            state: JobState::Running,
            scheduler_kind: SchedulerKind::Donau,
            profile_id: "p1".into(),
            profile_name: "180-donau".into(),
            external_job_id: Some("888".into()),
            script_path: ws.join("run.sh").to_string_lossy().into_owned(),
            stdout_path: ws.join("stdout.log").to_string_lossy().into_owned(),
            stderr_path: ws.join("stderr.log").to_string_lossy().into_owned(),
            sentinel_path: ws.join("sentinel.json").to_string_lossy().into_owned(),
            working_dir: ws.to_string_lossy().into_owned(),
            project_workspace_root: None,
            server_workspace_root: Some(ws.to_string_lossy().into_owned()),
            stage_summary: None,
            exit_code: None,
            raw_status: None,
            error_message: None,
            metadata: json!({}),
            created_at: Utc::now().to_rfc3339(),
            updated_at: Utc::now().to_rfc3339(),
            finished_at: None,
        };

        let progress = inspect_job_progress(&job);
        assert_eq!(progress.completed_steps, 2);
        assert_eq!(progress.total_steps, 4);
        assert_eq!(progress.current_stage, "LGZ 拼装");
        assert!(!progress.indeterminate);
        assert_eq!(progress.recent_lines.len(), 2);
        assert!(progress.reports.iter().any(|r| r.id == "server_main"));
        assert!(progress.reports.iter().any(|r| r.id == "ref_degap"));

        let html = render_job_report_html(&job, Some("server_main")).unwrap();
        assert!(html.contains("MAIN REPORT"));
        let builtin = render_job_report_html(&job, Some("builtin")).unwrap();
        assert!(builtin.contains("GPM 2.0 作业全过程报告"));
    }
}
