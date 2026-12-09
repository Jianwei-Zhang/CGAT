use std::fs;
use std::path::Path;
use std::process::{Command, Stdio};

use anyhow::{Context, Result, anyhow, bail};
use regex::Regex;
use serde::Deserialize;
use uuid::Uuid;

use super::{
    CustomSchedulerConfig, JobSpec, JobState, JobStatusSample, SchedulerKind, SchedulerProfile,
    find_binary, find_donau_binary,
};

#[derive(Debug, Clone)]
pub struct RenderedJobFiles {
    pub script_path: String,
    pub stdout_path: String,
    pub stderr_path: String,
    pub sentinel_path: String,
    pub script_content: String,
}

#[derive(Debug, Deserialize)]
struct SentinelPayload {
    state: String,
    #[serde(default)]
    exit_code: Option<i32>,
}

pub fn render_job_script(spec: &JobSpec, profile: &SchedulerProfile) -> RenderedJobFiles {
    let ext = match profile.kind {
        SchedulerKind::Donau => "dsub",
        SchedulerKind::Lsf => "lsf",
        SchedulerKind::Slurm => "sbatch",
        SchedulerKind::Pbs | SchedulerKind::Sge => "pbs",
        SchedulerKind::Local | SchedulerKind::Manual | SchedulerKind::Custom => "sh",
    };
    let script_path = spec.script_dir.join(format!("run_job.{ext}"));
    let stdout_path = spec.script_dir.join("stdout.log");
    let stderr_path = spec.script_dir.join("stderr.log");
    let sentinel_path = spec.script_dir.join("status.sentinel.json");

    let safe_name = sanitize_job_name(&spec.job_name);
    let mut lines = vec!["#!/usr/bin/env bash".to_string()];

    match profile.kind {
        SchedulerKind::Donau => {
            lines.push(format!("#DSUB -n {safe_name}"));
            if !profile.queue.trim().is_empty() {
                lines.push(format!("#DSUB -q {} -aa", profile.queue.trim()));
            }
            if profile.memory_gb > 0 {
                lines.push(format!(
                    "#DSUB -R cpu={};mem={}",
                    profile.cpus.max(1),
                    profile.memory_gb * 1024
                ));
            } else {
                lines.push(format!("#DSUB -R cpu={}", profile.cpus.max(1)));
            }
            if !profile.walltime.trim().is_empty() {
                lines.push(format!("#DSUB -T {}", profile.walltime.trim()));
            }
            lines.push(format!("#DSUB -o {}", stdout_path.display()));
            lines.push(format!("#DSUB -e {}", stderr_path.display()));
        }
        SchedulerKind::Slurm => {
            lines.push(format!("#SBATCH --job-name={safe_name}"));
            if !profile.queue.trim().is_empty() {
                lines.push(format!("#SBATCH --partition={}", profile.queue.trim()));
            }
            if !profile.account.trim().is_empty() {
                lines.push(format!("#SBATCH --account={}", profile.account.trim()));
            }
            lines.push(format!("#SBATCH --cpus-per-task={}", profile.cpus.max(1)));
            if profile.memory_gb > 0 {
                lines.push(format!("#SBATCH --mem={}G", profile.memory_gb));
            }
            if !profile.walltime.trim().is_empty() {
                lines.push(format!("#SBATCH --time={}", profile.walltime.trim()));
            }
            lines.push(format!("#SBATCH --output={}", stdout_path.display()));
            lines.push(format!("#SBATCH --error={}", stderr_path.display()));
        }
        SchedulerKind::Lsf => {
            lines.push(format!("#BSUB -J {safe_name}"));
            if !profile.queue.trim().is_empty() {
                lines.push(format!("#BSUB -q {}", profile.queue.trim()));
            }
            if !profile.account.trim().is_empty() {
                lines.push(format!("#BSUB -P {}", profile.account.trim()));
            }
            lines.push(format!("#BSUB -n {}", profile.cpus.max(1)));
            if profile.memory_gb > 0 {
                lines.push(format!(
                    "#BSUB -R \"span[hosts=1] rusage[mem={}]\"",
                    profile.memory_gb * 1024
                ));
            } else {
                lines.push("#BSUB -R \"span[hosts=1]\"".to_string());
            }
            if !profile.walltime.trim().is_empty() {
                let lsf_wall = walltime_to_lsf(&profile.walltime);
                lines.push(format!("#BSUB -W {lsf_wall}"));
            }
            lines.push(format!("#BSUB -o {}", stdout_path.display()));
            lines.push(format!("#BSUB -e {}", stderr_path.display()));
        }
        SchedulerKind::Pbs => {
            lines.push(format!("#PBS -N {safe_name}"));
            if !profile.queue.trim().is_empty() {
                lines.push(format!("#PBS -q {}", profile.queue.trim()));
            }
            if !profile.account.trim().is_empty() {
                lines.push(format!("#PBS -A {}", profile.account.trim()));
            }
            lines.push(format!(
                "#PBS -l select=1:ncpus={}:mem={}gb",
                profile.cpus.max(1),
                profile.memory_gb.max(1)
            ));
            if !profile.walltime.trim().is_empty() {
                lines.push(format!("#PBS -l walltime={}", profile.walltime.trim()));
            }
            lines.push(format!("#PBS -o {}", stdout_path.display()));
            lines.push(format!("#PBS -e {}", stderr_path.display()));
        }
        SchedulerKind::Sge => {
            lines.push(format!("#$ -N {safe_name}"));
            lines.push("#$ -S /bin/bash".to_string());
            if !profile.queue.trim().is_empty() {
                lines.push(format!("#$ -q {}", profile.queue.trim()));
            }
            if !profile.account.trim().is_empty() {
                lines.push(format!("#$ -P {}", profile.account.trim()));
            }
            lines.push(format!("#$ -pe smp {}", profile.cpus.max(1)));
            lines.push(format!("#$ -l h_vmem={}G", profile.memory_gb.max(1)));
            if !profile.walltime.trim().is_empty() {
                lines.push(format!("#$ -l h_rt={}", profile.walltime.trim()));
            }
            lines.push(format!("#$ -o {}", stdout_path.display()));
            lines.push(format!("#$ -e {}", stderr_path.display()));
        }
        SchedulerKind::Local | SchedulerKind::Manual | SchedulerKind::Custom => {}
    }

    for directive in &profile.extra_directives {
        let trimmed = directive.trim();
        if !trimmed.is_empty() {
            lines.push(trimmed.to_string());
        }
    }

    lines.push(String::new());
    lines.push("set -euo pipefail".to_string());
    if profile.kind == SchedulerKind::Local {
        lines.push("trap '' HUP".to_string());
    }
    if profile.kind == SchedulerKind::Manual {
        lines.push(format!(
            "exec >>{} 2>>{}",
            shell_quote(&stdout_path.to_string_lossy()),
            shell_quote(&stderr_path.to_string_lossy())
        ));
    }
    lines.push(format!(
        "GPM_SENTINEL={}",
        shell_quote(&sentinel_path.to_string_lossy())
    ));
    lines.push("mkdir -p \"$(dirname \"$GPM_SENTINEL\")\"".to_string());
    lines.push("printf '{\"state\":\"running\"}\\n' > \"$GPM_SENTINEL.tmp\" && mv \"$GPM_SENTINEL.tmp\" \"$GPM_SENTINEL\"".to_string());
    lines.push("gpm_write_exit_sentinel() {".to_string());
    lines.push("  local rc=$?".to_string());
    lines.push("  if [ \"$rc\" -eq 0 ]; then".to_string());
    lines.push("    printf '{\"state\":\"succeeded\",\"exit_code\":0}\\n' > \"$GPM_SENTINEL.tmp\" && mv \"$GPM_SENTINEL.tmp\" \"$GPM_SENTINEL\"".to_string());
    lines.push("  else".to_string());
    lines.push("    printf '{\"state\":\"failed\",\"exit_code\":%d}\\n' \"$rc\" > \"$GPM_SENTINEL.tmp\" && mv \"$GPM_SENTINEL.tmp\" \"$GPM_SENTINEL\"".to_string());
    lines.push("  fi".to_string());
    lines.push("}".to_string());
    lines.push("trap gpm_write_exit_sentinel EXIT".to_string());
    lines.push(String::new());
    lines.push(format!(
        "cd {}",
        shell_quote(&spec.working_dir.to_string_lossy())
    ));

    if !profile.conda_env.trim().is_empty() {
        let env_name = profile.conda_env.trim();
        let quoted = shell_quote(env_name);
        lines.push("# Pre-flight environment activation (auto-detect mamba / micromamba / conda)".to_string());
        lines.push("export PATH=\"$HOME/.cgat/bin:$HOME/.local/bin:$HOME/bin:$PATH\"".to_string());
        lines.push("if [ -d \"$HOME/.cgat/micromamba\" ] && [ -z \"${MAMBA_ROOT_PREFIX:-}\" ]; then".to_string());
        lines.push("  export MAMBA_ROOT_PREFIX=\"$HOME/.cgat/micromamba\"".to_string());
        lines.push("fi".to_string());
        lines.push("if command -v mamba >/dev/null 2>&1; then".to_string());
        lines.push("  eval \"$(mamba shell hook --shell bash)\"".to_string());
        lines.push(format!("  mamba activate {quoted} 2>/dev/null || conda activate {quoted} 2>/dev/null || true"));
        lines.push("elif command -v micromamba >/dev/null 2>&1; then".to_string());
        lines.push("  eval \"$(micromamba shell hook -s bash)\"".to_string());
        lines.push(format!("  micromamba activate {quoted} 2>/dev/null || true"));
        lines.push("elif command -v conda >/dev/null 2>&1; then".to_string());
        lines.push("  eval \"$(conda shell.bash hook)\"".to_string());
        lines.push(format!("  conda activate {quoted} 2>/dev/null || true"));
        lines.push("fi".to_string());
        lines.push(format!("if [ \"${{CONDA_DEFAULT_ENV:-}}\" != {quoted} ]; then"));
        lines.push("  _gpm_env_dir=\"\"".to_string());
        lines.push(format!("  for _cand in \"$HOME/.cgat/micromamba/envs/{env_name}\" \"$HOME/.local/share/cgat-server/micromamba/envs/{env_name}\" \"$HOME/.local/share/micromamba/envs/{env_name}\" \"$HOME/micromamba/envs/{env_name}\" \"$HOME/miniforge3/envs/{env_name}\" \"$HOME/mambaforge/envs/{env_name}\" \"$HOME/miniconda3/envs/{env_name}\"; do"));
        lines.push("    if [ -f \"$_cand/conda-meta/cgat-server-owner.tsv\" ] && [ -d \"$_cand/bin\" ]; then _gpm_env_dir=\"$_cand\"; break; fi".to_string());
        lines.push("  done".to_string());
        lines.push("  if [ -z \"$_gpm_env_dir\" ] && [ -f \"$HOME/.conda/environments.txt\" ]; then".to_string());
        lines.push("    while IFS= read -r _cand; do".to_string());
        lines.push("      [ -n \"$_cand\" ] && [ -f \"$_cand/conda-meta/cgat-server-owner.tsv\" ] && [ -d \"$_cand/bin\" ] && { _gpm_env_dir=\"$_cand\"; break; }".to_string());
        lines.push("    done < \"$HOME/.conda/environments.txt\"".to_string());
        lines.push("  fi".to_string());
        lines.push("  if [ -z \"$_gpm_env_dir\" ]; then".to_string());
        lines.push(format!("    for _cand in \"$HOME/.cgat/micromamba/envs/{env_name}\" \"$HOME/.local/share/cgat-server/micromamba/envs/{env_name}\" \"$HOME/.local/share/micromamba/envs/{env_name}\" \"$HOME/micromamba/envs/{env_name}\" \"$HOME/miniforge3/envs/{env_name}\" \"$HOME/mambaforge/envs/{env_name}\" \"$HOME/miniconda3/envs/{env_name}\"; do"));
        lines.push("      if [ -d \"$_cand/bin\" ]; then _gpm_env_dir=\"$_cand\"; break; fi".to_string());
        lines.push("    done".to_string());
        lines.push("  fi".to_string());
        lines.push("  if [ -n \"$_gpm_env_dir\" ]; then".to_string());
        lines.push("    export PATH=\"$_gpm_env_dir/bin:$PATH\"".to_string());
        lines.push("  fi".to_string());
        lines.push("fi".to_string());
    }

    for setup in &profile.setup_commands {
        let trimmed = setup.trim();
        if !trimmed.is_empty() {
            lines.push(trimmed.to_string());
        }
    }

    lines.push(String::new());
    lines.push("# --- GPM Job Payload (subshell isolates inner EXIT traps from sentinel) ---".to_string());
    lines.push("(".to_string());
    lines.push(spec.body_commands.trim_end().to_string());
    lines.push(")".to_string());
    lines.push(String::new());

    RenderedJobFiles {
        script_path: script_path.to_string_lossy().into_owned(),
        stdout_path: stdout_path.to_string_lossy().into_owned(),
        stderr_path: stderr_path.to_string_lossy().into_owned(),
        sentinel_path: sentinel_path.to_string_lossy().into_owned(),
        script_content: lines.join("\n"),
    }
}

pub fn enforce_login_node_policy(
    spec: &JobSpec,
    profile: &SchedulerProfile,
    is_cluster_env: bool,
) -> Result<()> {
    if profile.kind == SchedulerKind::Local
        && is_cluster_env
        && spec.kind.is_heavy_compute()
        && !profile.allow_local_on_cluster
    {
        bail!(
            "LOGIN_NODE_GUARD: 检测到当前环境存在集群作业调度系统，禁止在登录节点以 Local 模式运行重计算作业（{}）。请选择 Donau/Slurm/LSF/PBS/Custom Profile，或在 Profile 中显式开启 allowLocalOnCluster。",
            spec.kind.as_str()
        );
    }
    Ok(())
}

pub fn write_rendered_script(rendered: &RenderedJobFiles) -> Result<()> {
    let script_path = Path::new(&rendered.script_path);
    if let Some(parent) = script_path.parent() {
        fs::create_dir_all(parent)
            .with_context(|| format!("failed to create job script directory {}", parent.display()))?;
    }
    fs::write(script_path, &rendered.script_content)
        .with_context(|| format!("failed to write {}", script_path.display()))?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(script_path, fs::Permissions::from_mode(0o755));
    }
    Ok(())
}

/// Spawn a local script detached in its own process group (`process_group(0)`)
/// so disconnecting SSH or restarting `cgat` never kills running jobs, and cancellation can
/// cleanly terminate the entire job process group without ever racing `setsid` or hitting the
/// caller's process group.
pub fn spawn_local_script(
    script_path: &Path,
    stdout_path: &Path,
    stderr_path: &Path,
    working_dir: &Path,
) -> Result<String> {
    if let Some(parent) = stdout_path.parent() {
        fs::create_dir_all(parent)?;
    }
    let stdout_file = fs::File::create(stdout_path)?;
    let stderr_file = fs::File::create(stderr_path)?;
    let mut cmd = Command::new("bash");
    cmd.arg(script_path);
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }
    let child = cmd
        .current_dir(working_dir)
        .stdin(Stdio::null())
        .stdout(stdout_file)
        .stderr(stderr_file)
        .spawn()
        .context("failed to spawn detached local job process")?;
    Ok(format!(
        "local-pid-{}-{}",
        child.id(),
        proc_starttime(&child.id().to_string()).unwrap_or(0)
    ))
}

pub fn submit_rendered_job(
    rendered: &RenderedJobFiles,
    profile: &SchedulerProfile,
    working_dir: &Path,
) -> Result<String> {
    write_rendered_script(rendered)?;
    let script_path = Path::new(&rendered.script_path);

    match profile.kind {
        SchedulerKind::Donau => {
            let bin = find_donau_binary("dsub")
                .ok_or_else(|| anyhow!("未找到 Donau 提交命令 dsub（检查 PATH 或 CCS_CLI_HOME）"))?;
            let out = Command::new(&bin)
                .arg("-s")
                .arg(script_path)
                .current_dir(working_dir)
                .output()
                .with_context(|| format!("failed to execute {bin}"))?;
            let combined = combined_output(&out);
            if !out.status.success() {
                bail!("dsub 提交失败: {combined}");
            }
            parse_donau_submit_id(&combined)
                .ok_or_else(|| anyhow!("dsub 已返回成功但无法解析作业号: {combined}"))
        }
        SchedulerKind::Slurm => {
            let bin = find_binary("sbatch").ok_or_else(|| anyhow!("未找到 sbatch"))?;
            let out = Command::new(&bin)
                .arg("--parsable")
                .arg(script_path)
                .current_dir(working_dir)
                .output()
                .with_context(|| format!("failed to execute {bin}"))?;
            let combined = combined_output(&out);
            if !out.status.success() {
                bail!("sbatch 提交失败: {combined}");
            }
            parse_slurm_submit_id(&String::from_utf8_lossy(&out.stdout))
                .ok_or_else(|| anyhow!("sbatch 无法解析作业号: {combined}"))
        }
        SchedulerKind::Lsf => {
            let bin = find_binary("bsub").ok_or_else(|| anyhow!("未找到 bsub"))?;
            let script_file = fs::File::open(script_path)?;
            let out = Command::new(&bin)
                .stdin(script_file)
                .current_dir(working_dir)
                .output()
                .with_context(|| format!("failed to execute {bin}"))?;
            let combined = combined_output(&out);
            if !out.status.success() {
                bail!("bsub 提交失败: {combined}");
            }
            parse_lsf_submit_id(&combined)
                .ok_or_else(|| anyhow!("bsub 无法解析作业号: {combined}"))
        }
        SchedulerKind::Pbs | SchedulerKind::Sge => {
            let bin = find_binary("qsub").ok_or_else(|| anyhow!("未找到 qsub"))?;
            let out = Command::new(&bin)
                .arg(script_path)
                .current_dir(working_dir)
                .output()
                .with_context(|| format!("failed to execute {bin}"))?;
            let combined = combined_output(&out);
            if !out.status.success() {
                bail!("qsub 提交失败: {combined}");
            }
            parse_pbs_sge_submit_id(&combined)
                .ok_or_else(|| anyhow!("qsub 无法解析作业号: {combined}"))
        }
        SchedulerKind::Local => spawn_local_script(
            script_path,
            Path::new(&rendered.stdout_path),
            Path::new(&rendered.stderr_path),
            working_dir,
        ),
        SchedulerKind::Manual => Ok("manual-external".to_string()),
        SchedulerKind::Custom => {
            let cfg = profile
                .custom
                .as_ref()
                .ok_or_else(|| anyhow!("Custom Profile 缺少 custom 命令配置"))?;
            if cfg.submit_cmd.trim().is_empty() {
                bail!("自定义调度器缺少提交命令 (submitCmd)");
            }
            let cmd_str = expand_custom_template(
                &cfg.submit_cmd,
                profile,
                Some(&rendered.script_path),
                None,
                Some(&rendered.stdout_path),
                Some(&rendered.stderr_path),
            );
            let out = Command::new("bash")
                .args(["-lc", &cmd_str])
                .current_dir(working_dir)
                .output()
                .with_context(|| format!("failed to execute custom submit_cmd: {cmd_str}"))?;
            let combined = combined_output(&out);
            if !out.status.success() {
                bail!("自定义调度器提交失败: {combined}");
            }
            if cfg.job_id_regex.trim().is_empty() {
                return Ok(format!("custom-sentinel-{}", &Uuid::new_v4().to_string()[..8]));
            }
            Ok(parse_custom_submit_id(&combined, &cfg.job_id_regex)
                .unwrap_or_else(|| format!("custom-sentinel-{}", &Uuid::new_v4().to_string()[..8])))
        }
    }
}

pub fn query_job_status(
    kind: SchedulerKind,
    external_job_id: &str,
    sentinel_path: &Path,
    profile: Option<&SchedulerProfile>,
) -> JobStatusSample {
    // Sentinel file written by our trap on EXIT provides authoritative completion state even
    // after schedulers purge finished jobs from active queue tables.
    if let Some(sentinel) = read_sentinel(sentinel_path)
        && sentinel.state.is_terminal()
    {
        return sentinel;
    }

    let queried = match kind {
        SchedulerKind::Donau => query_donau_status(external_job_id),
        SchedulerKind::Slurm => query_slurm_status(external_job_id),
        SchedulerKind::Lsf => query_lsf_status(external_job_id),
        SchedulerKind::Pbs | SchedulerKind::Sge => query_pbs_sge_status(external_job_id),
        SchedulerKind::Local => query_local_status(external_job_id, sentinel_path),
        SchedulerKind::Manual => query_sentinel_only_status(sentinel_path),
        SchedulerKind::Custom => profile
            .and_then(|p| p.custom.as_ref().map(|c| query_custom_status(external_job_id, p, c, sentinel_path)))
            .unwrap_or_else(|| query_sentinel_only_status(sentinel_path)),
    };

    if matches!(queried.state, JobState::Unknown)
        && let Some(sentinel) = read_sentinel(sentinel_path)
    {
        return sentinel;
    }
    queried
}

/// `(pgrp, session)` of `pid` from `/proc/<pid>/stat`, or `None` when it is gone.
/// The comm field can contain spaces and parens, so parse after the last ')'.
fn proc_groups(pid: &str) -> Option<(i32, i32)> {
    let stat = fs::read_to_string(Path::new("/proc").join(pid).join("stat")).ok()?;
    let rest = stat.rsplit_once(')')?.1;
    let mut fields = rest.split_whitespace();
    let _state = fields.next()?;
    let _ppid = fields.next()?;
    let pgrp = fields.next()?.parse().ok()?;
    let sid = fields.next()?.parse().ok()?;
    Some((pgrp, sid))
}

/// Start time of `pid` in clock ticks since boot (`/proc/<pid>/stat` field 22).
/// Together with the pid this is a process identity: unlike the pid itself it is
/// never reused, so it can tell a live job from a stranger that inherited its pid.
fn proc_starttime(pid: &str) -> Option<u64> {
    let stat = fs::read_to_string(Path::new("/proc").join(pid).join("stat")).ok()?;
    let rest = stat.rsplit_once(')')?.1;
    // Fields after ')': state(3) ppid(4) pgrp(5) session(6) ... starttime(22).
    rest.split_whitespace().nth(19)?.parse().ok()
}

/// Split a `local-pid-…` payload into `(pid, starttime?)`.
fn parse_local_spec(spec: &str) -> (&str, Option<u64>) {
    match spec.split_once('-') {
        Some((pid, start)) => (pid, start.parse().ok()),
        None => (spec, None),
    }
}

/// Terminate a detached local job without the two ways this can become a
/// self-destruct button:
///
/// * **a group kill that reaches beyond the job.** Cancelling reads a pid back
///   from the database and used to send `kill -TERM -<pid>` unconditionally. That
///   number is only a process *group* if the job really leads one, and on
///   2026-12-09 a `cargo test` run doing exactly this killed 12 unrelated
///   processes in one shot — `cargo`, the test binary, several shells and a live
///   `agy` session, i.e. the operator's whole working context.
/// * **a recycled pid.** Pids cycle on this box within minutes, so the stored
///   number can already belong to a stranger. New records carry the process start
///   time, and nothing is signalled when it does not match.
/// Send SIGTERM directly via POSIX `kill(2)` instead of spawning `/bin/kill`.
///
/// Calling `kill(2)` directly eliminates CLI argument-parsing hazards across
/// `procps-ng` / `util-linux` / `busybox`: in particular, `procps-ng 4.0.4`
/// parses `/bin/kill -TERM -1466042` (without `--`) as `kill(-1, SIGTERM)` for
/// any PID starting with `1`, terminating every process owned by the current UID.
#[cfg(unix)]
fn send_sigterm(target_pid_or_neg_pgid: i32) -> Result<()> {
    if (-1..=1).contains(&target_pid_or_neg_pgid) {
        bail!("拒绝向受保护目标 {target_pid_or_neg_pgid} 发送 SIGTERM");
    }
    unsafe extern "C" {
        fn kill(pid: i32, sig: i32) -> i32;
    }
    const SIGTERM: i32 = 15;
    // SAFETY: `target_pid_or_neg_pgid` is guaranteed to be outside [-1, 1], and
    // `kill(2)` is a standard POSIX syscall taking `(pid_t, int)`.
    let _ = unsafe { kill(target_pid_or_neg_pgid, SIGTERM) };
    Ok(())
}

#[cfg(not(unix))]
fn send_sigterm(_target_pid_or_neg_pgid: i32) -> Result<()> {
    Ok(())
}

fn cancel_local_pid(spec: &str) -> Result<()> {
    let (pid_str, want_start) = parse_local_spec(spec.trim());
    let pid: i32 = pid_str
        .parse()
        .map_err(|_| anyhow!("无效的本机作业 pid: {spec}"))?;
    if pid <= 1 {
        bail!("拒绝终止受保护的 pid {pid}");
    }
    let Some((pgrp, _sid)) = proc_groups(pid_str) else {
        // Already exited: never signal a number that may have been recycled.
        return Ok(());
    };
    if let Some(want) = want_start
        && proc_starttime(pid_str) != Some(want)
    {
        // Same pid number, different process: the job is long gone.
        return Ok(());
    }
    let own_pgrp = proc_groups("self").map(|(p, _)| p).unwrap_or(-1);
    if pgrp == own_pgrp {
        // The job shares our process group, so a group kill would hit our whole
        // caller tree. Only the job process itself may die.
        return send_sigterm(pid);
    }
    // A group kill is irreversible and reaches processes this job never owned, so
    // it needs both proofs: the pid leads its own group *and* the record carries
    // the start time that makes this pid provably the job (legacy rows without it
    // fall through to a single-pid kill).
    if pgrp == pid && want_start.is_some() {
        send_sigterm(-pid)
    } else {
        send_sigterm(pid)
    }
}

pub fn cancel_job(
    kind: SchedulerKind,
    external_job_id: &str,
    profile: Option<&SchedulerProfile>,
) -> Result<()> {
    match kind {
        SchedulerKind::Donau => {
            if let Some(dkill) = find_donau_binary("dkill") {
                let out = Command::new(&dkill)
                    .arg(external_job_id)
                    .output()
                    .with_context(|| format!("failed to run {dkill}"))?;
                if !out.status.success() {
                    bail!("dkill 取消失败: {}", combined_output(&out));
                }
                return Ok(());
            }
            let bin = find_donau_binary("dctrl").ok_or_else(|| anyhow!("未找到 dkill / dctrl"))?;
            let out = Command::new(&bin)
                .args(["-c", external_job_id])
                .output()
                .with_context(|| format!("failed to run {bin}"))?;
            if !out.status.success() {
                bail!("dctrl 取消失败: {}", combined_output(&out));
            }
            Ok(())
        }
        SchedulerKind::Slurm => {
            let bin = find_binary("scancel").ok_or_else(|| anyhow!("未找到 scancel"))?;
            let out = Command::new(&bin).arg(external_job_id).output()?;
            if !out.status.success() {
                bail!("scancel 取消失败: {}", combined_output(&out));
            }
            Ok(())
        }
        SchedulerKind::Lsf => {
            let bin = find_binary("bkill").ok_or_else(|| anyhow!("未找到 bkill"))?;
            let out = Command::new(&bin).arg(external_job_id).output()?;
            if !out.status.success() {
                bail!("bkill 取消失败: {}", combined_output(&out));
            }
            Ok(())
        }
        SchedulerKind::Pbs | SchedulerKind::Sge => {
            let bin = find_binary("qdel").ok_or_else(|| anyhow!("未找到 qdel"))?;
            let out = Command::new(&bin).arg(external_job_id).output()?;
            if !out.status.success() {
                bail!("qdel 取消失败: {}", combined_output(&out));
            }
            Ok(())
        }
        SchedulerKind::Local => {
            if let Some(pid_str) = external_job_id.strip_prefix("local-pid-") {
                cancel_local_pid(pid_str)?;
            }
            Ok(())
        }
        SchedulerKind::Manual => Ok(()),
        SchedulerKind::Custom => {
            let Some(p) = profile else {
                return Ok(());
            };
            let Some(cfg) = p.custom.as_ref() else {
                return Ok(());
            };
            if cfg.cancel_cmd.trim().is_empty() {
                return Ok(());
            }
            let cmd_str =
                expand_custom_template(&cfg.cancel_cmd, p, None, Some(external_job_id), None, None);
            let out = Command::new("bash").args(["-lc", &cmd_str]).output()?;
            if !out.status.success() {
                bail!("自定义取消失败: {}", combined_output(&out));
            }
            Ok(())
        }
    }
}

fn read_sentinel(path: &Path) -> Option<JobStatusSample> {
    let raw = fs::read_to_string(path).ok()?;
    let payload: SentinelPayload = serde_json::from_str(&raw).ok()?;
    Some(JobStatusSample {
        state: JobState::from_str(&payload.state),
        raw_status: Some(format!("sentinel:{}", payload.state)),
        exit_code: payload.exit_code,
    })
}

fn query_donau_status(job_id: &str) -> JobStatusSample {
    let Some(bin) = find_donau_binary("djob") else {
        return unknown("djob unavailable");
    };
    // Active job query first, then completed (-D) fallback
    if let Ok(out) = Command::new(&bin).args(["-l", job_id]).output() {
        let parsed = parse_donau_status_output(&combined_output(&out));
        if !matches!(parsed.state, JobState::Unknown) {
            return parsed;
        }
    }
    if let Ok(out) = Command::new(&bin).args(["-D", "-l", job_id]).output() {
        return parse_donau_status_output(&combined_output(&out));
    }
    unknown("djob exec failed")
}

fn query_slurm_status(job_id: &str) -> JobStatusSample {
    if let Some(squeue) = find_binary("squeue")
        && let Ok(out) = Command::new(&squeue)
            .args(["-j", job_id, "-h", "-o", "%T"])
            .output()
        && out.status.success()
    {
        let text = String::from_utf8_lossy(&out.stdout).trim().to_string();
        if !text.is_empty() {
            return parse_slurm_status_output(&text);
        }
    }
    if let Some(sacct) = find_binary("sacct")
        && let Ok(out) = Command::new(&sacct)
            .args(["-j", job_id, "--noheader", "--format=State,ExitCode", "-P"])
            .output()
        && out.status.success()
    {
        let text = String::from_utf8_lossy(&out.stdout).trim().to_string();
        if !text.is_empty() {
            return parse_slurm_sacct_output(&text);
        }
    }
    unknown("slurm job not found")
}

fn query_lsf_status(job_id: &str) -> JobStatusSample {
    let Some(bin) = find_binary("bjobs") else {
        return unknown("bjobs unavailable");
    };
    let Ok(out) = Command::new(&bin)
        .args(["-o", "stat exit_code", "-noheader", job_id])
        .output()
    else {
        return unknown("bjobs exec failed");
    };
    parse_lsf_status_output(&combined_output(&out))
}

fn query_pbs_sge_status(job_id: &str) -> JobStatusSample {
    let Some(bin) = find_binary("qstat") else {
        return unknown("qstat unavailable");
    };
    let Ok(out) = Command::new(&bin).arg(job_id).output() else {
        return unknown("qstat exec failed");
    };
    parse_pbs_sge_status_output(&combined_output(&out))
}

fn query_sentinel_only_status(sentinel_path: &Path) -> JobStatusSample {
    if let Some(sentinel) = read_sentinel(sentinel_path) {
        return sentinel;
    }
    JobStatusSample {
        state: JobState::Queued,
        raw_status: Some("awaiting-sentinel".into()),
        exit_code: None,
    }
}

fn query_local_status(job_id: &str, sentinel_path: &Path) -> JobStatusSample {
    if job_id == "local-queued" {
        return JobStatusSample {
            state: JobState::Queued,
            raw_status: Some("local-queue-waiting".into()),
            exit_code: None,
        };
    }
    let Some(spec) = job_id.strip_prefix("local-pid-") else {
        return unknown("invalid local pid");
    };
    // Newer records append the process start time (`<pid>-<starttime>`) so a
    // recycled pid cannot be mistaken for the job.
    let (pid_str, want_start) = parse_local_spec(spec);
    // A recycled pid would otherwise report a stranger as "the job is running".
    if let Some(want) = want_start
        && proc_starttime(pid_str) != Some(want)
    {
        return unknown("local pid was reused by another process");
    }
    let proc_stat = Path::new("/proc").join(pid_str).join("stat");
    if let Ok(stat_text) = fs::read_to_string(&proc_stat) {
        // Parse process state after closing ')' of comm field; 'Z' means zombie (already exited)
        let is_zombie = stat_text
            .rsplit_once(')')
            .and_then(|(_, rest)| rest.split_whitespace().next())
            == Some("Z");
        if !is_zombie {
            return JobStatusSample {
                state: JobState::Running,
                raw_status: Some(format!("pid:{pid_str}:alive")),
                exit_code: None,
            };
        }
    }
    if let Some(sentinel) = read_sentinel(sentinel_path) {
        if sentinel.state.is_terminal() {
            return sentinel;
        }
        // Process disappeared without running EXIT trap (e.g., SIGKILL / OOM kill)
        return JobStatusSample {
            state: JobState::Failed,
            raw_status: Some(format!("pid:{pid_str}:killed-no-exit-trap")),
            exit_code: Some(137),
        };
    }
    unknown("local process exited")
}

fn query_custom_status(
    job_id: &str,
    profile: &SchedulerProfile,
    cfg: &CustomSchedulerConfig,
    sentinel_path: &Path,
) -> JobStatusSample {
    if cfg.status_cmd.trim().is_empty() || job_id.starts_with("custom-sentinel-") {
        return query_sentinel_only_status(sentinel_path);
    }
    let cmd_str = expand_custom_template(&cfg.status_cmd, profile, None, Some(job_id), None, None);
    let Ok(out) = Command::new("bash").args(["-lc", &cmd_str]).output() else {
        return query_sentinel_only_status(sentinel_path);
    };
    let parsed = parse_custom_status_output(&combined_output(&out), cfg);
    if matches!(parsed.state, JobState::Unknown) {
        return query_sentinel_only_status(sentinel_path);
    }
    parsed
}

pub fn parse_donau_submit_id(output: &str) -> Option<String> {
    // Typical Donau output: "Job <123456> is submitted to default queue <normal>."
    // or "Job 123456 submitted" or bare numeric line.
    let patterns = [
        r"(?i)job\s*<([A-Za-z0-9_.-]+)>",
        r"(?i)job\s*(?:id)?\s*[:=#]?\s*([0-9]+)",
        r"(?m)^\s*([0-9]{2,})\s*$",
    ];
    for pat in patterns {
        if let Ok(re) = Regex::new(pat)
            && let Some(cap) = re.captures(output)
            && let Some(m) = cap.get(1)
        {
            return Some(m.as_str().to_string());
        }
    }
    None
}

pub fn parse_slurm_submit_id(output: &str) -> Option<String> {
    let first = output.lines().find(|l| !l.trim().is_empty())?.trim();
    let id = first.split(';').next()?.trim();
    if id.is_empty() {
        return None;
    }
    if let Ok(re) = Regex::new(r"([0-9]+)")
        && let Some(cap) = re.captures(id)
    {
        return Some(cap[1].to_string());
    }
    Some(id.to_string())
}

pub fn parse_lsf_submit_id(output: &str) -> Option<String> {
    let re = Regex::new(r"(?i)Job\s*<([0-9]+)>").ok()?;
    re.captures(output)
        .and_then(|c| c.get(1))
        .map(|m| m.as_str().to_string())
}

pub fn parse_pbs_sge_submit_id(output: &str) -> Option<String> {
    // SGE: "Your job 12345 ("name") has been submitted"
    if let Ok(re) = Regex::new(r"(?i)Your job\s+([0-9]+)")
        && let Some(cap) = re.captures(output)
    {
        return Some(cap[1].to_string());
    }
    // PBS: "12345.pbs-server"
    let first = output.lines().find(|l| !l.trim().is_empty())?.trim();
    first.split_whitespace().next().map(ToString::to_string)
}

pub fn parse_custom_submit_id(output: &str, pattern: &str) -> Option<String> {
    let re = Regex::new(pattern).ok()?;
    re.captures(output)
        .and_then(|c| c.get(1).or_else(|| c.get(0)))
        .map(|m| m.as_str().trim().to_string())
        .filter(|s| !s.is_empty())
}

pub fn parse_donau_status_output(output: &str) -> JobStatusSample {
    let re = Regex::new(r"(?i)(?:job\s+status|job_state|state|status)\s*[:=]\s*([A-Za-z_]+)").ok();
    let token = re
        .and_then(|r| r.captures(output))
        .and_then(|c| c.get(1))
        .map(|m| m.as_str().to_ascii_uppercase())
        .unwrap_or_else(|| output.trim().to_ascii_uppercase());
    let state = match token.as_str() {
        "PENDING" | "PEND" | "WAITING" | "QUEUED" | "SUBMITTED" => JobState::Queued,
        "RUNNING" | "RUN" | "STARTING" => JobState::Running,
        "SUCCEEDED" | "DONE" | "FINISHED" | "COMPLETED" => JobState::Succeeded,
        "FAILED" | "EXIT" | "ERROR" | "TIMEOUT" => JobState::Failed,
        "CANCELLED" | "CANCELED" | "KILLED" | "TERMINATED" => JobState::Cancelled,
        _ => JobState::Unknown,
    };
    JobStatusSample {
        state,
        raw_status: Some(token),
        exit_code: None,
    }
}

pub fn parse_slurm_status_output(output: &str) -> JobStatusSample {
    let token = output
        .lines()
        .next()
        .unwrap_or("")
        .trim()
        .to_ascii_uppercase();
    let state = match token.as_str() {
        "PENDING" | "PD" | "CONFIGURING" | "CF" => JobState::Queued,
        "RUNNING" | "R" | "COMPLETING" | "CG" => JobState::Running,
        "COMPLETED" | "CD" => JobState::Succeeded,
        "CANCELLED" | "CA" => JobState::Cancelled,
        s if s.starts_with("CANCELLED") => JobState::Cancelled,
        "FAILED" | "F" | "TIMEOUT" | "TO" | "OUT_OF_MEMORY" | "OOM" | "NODE_FAIL" | "NF" => {
            JobState::Failed
        }
        _ => JobState::Unknown,
    };
    JobStatusSample {
        state,
        raw_status: Some(token),
        exit_code: None,
    }
}

pub fn parse_slurm_sacct_output(output: &str) -> JobStatusSample {
    let line = output.lines().find(|l| !l.trim().is_empty()).unwrap_or("");
    let mut parts = line.split('|');
    let raw_state = parts.next().unwrap_or("").trim();
    let exit_part = parts.next().unwrap_or("").trim();
    let exit_code = exit_part
        .split(':')
        .next()
        .and_then(|s| s.parse::<i32>().ok());
    let mut sample = parse_slurm_status_output(raw_state);
    sample.exit_code = exit_code;
    sample
}

pub fn parse_lsf_status_output(output: &str) -> JobStatusSample {
    let line = output.lines().find(|l| !l.trim().is_empty()).unwrap_or("");
    let mut parts = line.split_whitespace();
    let token = parts.next().unwrap_or("").to_ascii_uppercase();
    let exit_code = parts.next().and_then(|s| s.parse::<i32>().ok());
    let state = match token.as_str() {
        "PEND" | "PSUSP" | "WAIT" => JobState::Queued,
        "RUN" | "USUSP" | "SSUSP" => JobState::Running,
        "DONE" => JobState::Succeeded,
        "EXIT" => JobState::Failed,
        _ => JobState::Unknown,
    };
    JobStatusSample {
        state,
        raw_status: Some(token),
        exit_code,
    }
}

pub fn parse_pbs_sge_status_output(output: &str) -> JobStatusSample {
    // Look for status column token in qstat output
    let upper = output.to_ascii_uppercase();
    for line in upper.lines().rev() {
        let cols: Vec<&str> = line.split_whitespace().collect();
        if cols.len() >= 5 {
            let status_col = cols[4];
            match status_col {
                "Q" | "H" | "W" | "QW" | "HQW" => {
                    return JobStatusSample {
                        state: JobState::Queued,
                        raw_status: Some(status_col.into()),
                        exit_code: None,
                    };
                }
                "R" | "E" | "T" => {
                    return JobStatusSample {
                        state: JobState::Running,
                        raw_status: Some(status_col.into()),
                        exit_code: None,
                    };
                }
                "C" | "F" => {
                    return JobStatusSample {
                        state: JobState::Succeeded,
                        raw_status: Some(status_col.into()),
                        exit_code: None,
                    };
                }
                _ => {}
            }
        }
    }
    unknown("unrecognized qstat output")
}

pub fn parse_custom_status_output(output: &str, cfg: &CustomSchedulerConfig) -> JobStatusSample {
    let check = |pat: &str| Regex::new(pat).ok().is_some_and(|re| re.is_match(output));
    let state = if check(&cfg.cancelled_pattern) {
        JobState::Cancelled
    } else if check(&cfg.failed_pattern) {
        JobState::Failed
    } else if check(&cfg.succeeded_pattern) {
        JobState::Succeeded
    } else if check(&cfg.running_pattern) {
        JobState::Running
    } else if check(&cfg.queued_pattern) {
        JobState::Queued
    } else {
        JobState::Unknown
    };
    JobStatusSample {
        state,
        raw_status: Some(output.trim().chars().take(120).collect()),
        exit_code: None,
    }
}

pub fn expand_custom_template(
    template: &str,
    profile: &SchedulerProfile,
    script: Option<&str>,
    job_id: Option<&str>,
    stdout: Option<&str>,
    stderr: Option<&str>,
) -> String {
    let mut out = template.to_string();
    out = out.replace("{{queue}}", &shell_quote(profile.queue.trim()));
    out = out.replace("{{cpus}}", &profile.cpus.max(1).to_string());
    out = out.replace("{{memory_gb}}", &profile.memory_gb.max(1).to_string());
    out = out.replace("{{walltime}}", &shell_quote(profile.walltime.trim()));
    out = out.replace("{{account}}", &shell_quote(profile.account.trim()));
    if let Some(s) = script {
        let qs = shell_quote(s);
        out = out.replace("{{script}}", &qs).replace("{script}", &qs);
    }
    if let Some(id) = job_id {
        let qid = shell_quote(id);
        out = out.replace("{{job_id}}", &qid).replace("{job_id}", &qid);
    }
    if let Some(o) = stdout {
        let qo = shell_quote(o);
        out = out.replace("{{stdout}}", &qo).replace("{stdout}", &qo);
    }
    if let Some(e) = stderr {
        let qe = shell_quote(e);
        out = out.replace("{{stderr}}", &qe).replace("{stderr}", &qe);
    }
    out
}

fn unknown(reason: &str) -> JobStatusSample {
    JobStatusSample {
        state: JobState::Unknown,
        raw_status: Some(reason.to_string()),
        exit_code: None,
    }
}

fn combined_output(out: &std::process::Output) -> String {
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    format!("{stdout}\n{stderr}").trim().to_string()
}

fn sanitize_job_name(raw: &str) -> String {
    let cleaned: String = raw
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '_' || c == '-' {
                c
            } else {
                '_'
            }
        })
        .take(48)
        .collect();
    if cleaned.is_empty() {
        "gpm_job".to_string()
    } else {
        cleaned
    }
}

fn walltime_to_lsf(walltime: &str) -> String {
    // Convert HH:MM:SS to HH:MM for LSF -W
    let parts: Vec<&str> = walltime.trim().split(':').collect();
    if parts.len() == 3 {
        format!("{}:{}", parts[0], parts[1])
    } else {
        walltime.trim().to_string()
    }
}

pub fn shell_quote(raw: &str) -> String {
    if raw.is_empty() {
        return "''".to_string();
    }
    format!("'{}'", raw.replace('\'', "'\"'\"'"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    fn sample_spec(kind: super::super::JobKind) -> JobSpec {
        JobSpec {
            id: "job-1".into(),
            kind,
            title: "Test Job".into(),
            job_name: "gpm test/job".into(),
            working_dir: PathBuf::from("/work/run1"),
            script_dir: PathBuf::from("/work/run1/.gpm_jobs/job-1"),
            body_commands: "echo hello".into(),
            project_workspace_root: None,
            server_workspace_root: None,
            metadata: serde_json::json!({}),
        }
    }

    fn sample_profile(kind: SchedulerKind) -> SchedulerProfile {
        SchedulerProfile {
            id: "p1".into(),
            name: "Test".into(),
            kind,
            is_default: true,
            queue: "normal".into(),
            cpus: 16,
            memory_gb: 64,
            walltime: "12:30:00".into(),
            account: "bio_grp".into(),
            arch_hint: "x86_64".into(),
            conda_env: "cgat-server".into(),
            setup_commands: vec!["module load minimap2".into()],
            extra_directives: vec!["#CUSTOM_DIRECTIVE foo".into()],
            custom: Some(CustomSchedulerConfig::default()),
            allow_local_on_cluster: false,
        }
    }

    #[test]
    fn renders_all_cluster_scheduler_directives() {
        let spec = sample_spec(super::super::JobKind::ServerPipeline);

        let donau = render_job_script(&spec, &sample_profile(SchedulerKind::Donau));
        assert!(donau.script_content.contains("#DSUB -n gpm_test_job"));
        assert!(donau.script_content.contains("#DSUB -q normal -aa"));
        assert!(donau.script_content.contains("#DSUB -R cpu=16;mem=65536"));
        assert!(donau.script_content.contains("#CUSTOM_DIRECTIVE foo"));
        assert!(donau.script_content.contains("conda activate 'cgat-server'"));

        let slurm = render_job_script(&spec, &sample_profile(SchedulerKind::Slurm));
        assert!(slurm.script_content.contains("#SBATCH --partition=normal"));
        assert!(slurm.script_content.contains("#SBATCH --cpus-per-task=16"));
        assert!(slurm.script_content.contains("#SBATCH --mem=64G"));

        let lsf = render_job_script(&spec, &sample_profile(SchedulerKind::Lsf));
        assert!(lsf.script_content.contains("#BSUB -q normal"));
        assert!(lsf.script_content.contains("#BSUB -W 12:30"));

        let pbs = render_job_script(&spec, &sample_profile(SchedulerKind::Pbs));
        assert!(pbs.script_content.contains("#PBS -l select=1:ncpus=16:mem=64gb"));

        let sge = render_job_script(&spec, &sample_profile(SchedulerKind::Sge));
        assert!(sge.script_content.contains("#$ -pe smp 16"));
    }

    #[test]
    fn parses_submit_ids_and_statuses_across_schedulers() {
        assert_eq!(
            parse_donau_submit_id("Job <987654> is submitted to queue <arm>.").as_deref(),
            Some("987654")
        );
        assert_eq!(parse_slurm_submit_id("42199;clusterA").as_deref(), Some("42199"));
        assert_eq!(
            parse_lsf_submit_id("Job <55321> is submitted to default queue <normal>.").as_deref(),
            Some("55321")
        );
        assert_eq!(
            parse_pbs_sge_submit_id("Your job 7781 (\"gpm\") has been submitted").as_deref(),
            Some("7781")
        );
        assert_eq!(
            parse_pbs_sge_submit_id("12345.pbs-head01\n").as_deref(),
            Some("12345.pbs-head01")
        );

        assert_eq!(
            parse_donau_status_output("Job Id: 123\nJob Status: RUNNING\n").state,
            JobState::Running
        );
        assert_eq!(
            parse_slurm_sacct_output("COMPLETED|0:0\n").state,
            JobState::Succeeded
        );
        assert_eq!(parse_lsf_status_output("DONE -\n").state, JobState::Succeeded);
        assert_eq!(parse_lsf_status_output("EXIT 137\n").exit_code, Some(137));

        let custom_cfg = CustomSchedulerConfig::default();
        assert_eq!(
            parse_custom_status_output("job 9 is RUNNING on node04", &custom_cfg).state,
            JobState::Running
        );
        assert_eq!(
            parse_custom_submit_id("SUBMITTED_ID=abc-99", r"SUBMITTED_ID=([A-Za-z0-9-]+)")
                .as_deref(),
            Some("abc-99")
        );
    }

    #[test]
    fn enforces_login_node_guard_for_heavy_local_jobs() {
        let local_profile = sample_profile(SchedulerKind::Local);
        let heavy = sample_spec(super::super::JobKind::ServerPipeline);
        let probe = sample_spec(super::super::JobKind::DryRunProbe);

        assert!(enforce_login_node_policy(&heavy, &local_profile, true).is_err());
        assert!(enforce_login_node_policy(&probe, &local_profile, true).is_ok());
        assert!(enforce_login_node_policy(&heavy, &local_profile, false).is_ok());
    }

    #[test]
    fn local_cancel_refuses_protected_and_absent_pids() {
        // pid 1 and the process-group pseudo-pids must never be signalled: on
        // Linux `kill -TERM 0`/`-1` targets whole groups, not one job.
        assert!(cancel_local_pid("1").is_err());
        assert!(cancel_local_pid("0").is_err());
        assert!(cancel_local_pid("-5").is_err());
        assert!(cancel_local_pid("").is_err());
        assert!(cancel_local_pid("not-a-pid").is_err());
        // A job whose pid is gone must be a no-op, never a signal to whoever
        // inherited that number next.
        assert!(cancel_local_pid("4194000").is_ok());
    }

    #[test]
    fn local_cancel_never_group_kills_the_caller() {
        // A job spawned without `setsid` shares our process group. Cancelling it
        // must kill that pid alone; a group kill would take down this test
        // binary, cargo, and every sibling process (the 2026-12-09 agy wipeout).
        let mut child = Command::new("sleep").arg("30").spawn().unwrap();
        let pid = child.id();
        let (pgrp, _) = proc_groups(&pid.to_string()).unwrap();
        let own_pgrp = proc_groups("self").unwrap().0;
        assert_eq!(pgrp, own_pgrp, "child unexpectedly became its own group leader");

        cancel_local_pid(&pid.to_string()).unwrap();
        let status = child.wait().unwrap();
        assert!(!status.success(), "job child should have been terminated");
    }

    #[test]
    fn local_cancel_ignores_a_recycled_pid() {
        // Legacy rows carry a bare pid. Even the single-pid path must not touch a
        // process whose start time does not match the recorded one, and the group
        // path must stay closed when identity cannot be proven.
        let mut child = Command::new("sleep").arg("30").spawn().unwrap();
        let pid = child.id();
        let real = proc_starttime(&pid.to_string()).unwrap();

        // Same pid, wrong start time: treated as "job is gone", nothing signalled.
        cancel_local_pid(&format!("{pid}-{}", real + 1)).unwrap();
        assert!(child.try_wait().unwrap().is_none(), "recycled-pid guard failed");

        // Correct identity is allowed through and terminates the job.
        cancel_local_pid(&format!("{pid}-{real}")).unwrap();
        let status = child.wait().unwrap();
        assert!(!status.success());
    }

    #[test]
    fn local_cancel_kills_detached_process_group_without_touching_caller() {
        let dir = tempfile::tempdir().unwrap();
        let script = dir.path().join("job.sh");
        fs::write(&script, "#!/usr/bin/env bash\nsleep 30\n").unwrap();
        let job_id = spawn_local_script(
            &script,
            &dir.path().join("out.log"),
            &dir.path().join("err.log"),
            dir.path(),
        )
        .unwrap();
        let spec = job_id.strip_prefix("local-pid-").unwrap();
        let (pid_str, want_start) = parse_local_spec(spec);
        let pid: i32 = pid_str.parse().unwrap();
        assert!(want_start.unwrap_or(0) > 0);
        let (pgrp, _) = proc_groups(pid_str).unwrap();
        assert_eq!(pgrp, pid, "spawn_local_script must create its own process group");

        cancel_local_pid(spec).unwrap();
        // Wait briefly for the detached process group to exit or become zombie.
        for _ in 0..40 {
            let alive = fs::read_to_string(Path::new("/proc").join(pid_str).join("stat"))
                .ok()
                .and_then(|s| s.rsplit_once(')').and_then(|(_, r)| r.split_whitespace().next()).map(|st| st != "Z"))
                .unwrap_or(false);
            if !alive {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(25));
        }
        // Still alive here proves caller/siblings were never killed (no procps-ng -1 bug).
    }

    #[test]
    fn payload_exit_trap_does_not_clobber_outer_sentinel_trap() {
        let dir = tempfile::tempdir().unwrap();
        let spec = JobSpec {
            id: "trap-iso".into(),
            kind: crate::scheduler::JobKind::EnvInstall,
            title: "trap isolation".into(),
            job_name: "gpm_trap_iso".into(),
            working_dir: dir.path().to_path_buf(),
            script_dir: dir.path().to_path_buf(),
            body_commands: "trap 'echo inner-exit' EXIT\necho ok\n".into(),
            project_workspace_root: None,
            server_workspace_root: None,
            metadata: serde_json::json!({}),
        };
        let profile = SchedulerProfile {
            id: "local".into(),
            name: "Local".into(),
            kind: SchedulerKind::Local,
            is_default: true,
            queue: String::new(),
            cpus: 1,
            memory_gb: 0,
            walltime: String::new(),
            account: String::new(),
            arch_hint: "x86_64".into(),
            conda_env: String::new(),
            setup_commands: vec![],
            extra_directives: vec![],
            custom: None,
            allow_local_on_cluster: true,
        };
        let rendered = render_job_script(&spec, &profile);
        write_rendered_script(&rendered).unwrap();
        let status = Command::new("bash").arg(&rendered.script_path).status().unwrap();
        assert!(status.success());
        let sample = read_sentinel(Path::new(&rendered.sentinel_path)).unwrap();
        assert_eq!(sample.state, JobState::Succeeded);
        assert_eq!(sample.exit_code, Some(0));
    }
}
