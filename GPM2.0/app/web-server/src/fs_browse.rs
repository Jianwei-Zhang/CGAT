use std::fs;
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

use anyhow::{Context, Result, bail};
use gpm_next_backend::workspace::looks_like_bundle_root;
use serde::{Deserialize, Serialize};

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct FsListRequest {
    pub path: Option<String>,
    #[serde(default)]
    pub show_hidden: bool,
    #[serde(default)]
    pub mode: Option<String>,
    #[serde(default)]
    pub extensions: Option<Vec<String>>,
    #[serde(default)]
    pub filter: Option<String>,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct FsEntry {
    pub name: String,
    pub path: String,
    pub is_dir: bool,
    pub is_symlink: bool,
    pub size_bytes: Option<u64>,
    pub modified_epoch_ms: Option<u64>,
    pub kind: String,
    pub badges: Vec<String>,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct FsBookmark {
    pub label: String,
    pub path: String,
    pub kind: String,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct FsListResponse {
    pub current_path: String,
    pub parent_path: Option<String>,
    pub entries: Vec<FsEntry>,
    pub bookmarks: Vec<FsBookmark>,
    pub current_workspace_hint: Option<ServerWorkspaceInspection>,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ServerWorkspaceInspection {
    pub path: String,
    pub kind: String,
    pub has_run_all: bool,
    pub has_gpm_db: bool,
    pub is_extracted_bundle: bool,
    pub delivery_archives: Vec<String>,
    pub extracted_bundle_candidates: Vec<String>,
    pub final_fastas: Vec<String>,
    pub suggested_open_path: Option<String>,
    pub summary: String,
}

pub fn default_bookmarks(
    workspace_root: Option<&Path>,
    raw_data_root: Option<&Path>,
    server_root: Option<&Path>,
) -> Vec<FsBookmark> {
    let mut bookmarks = Vec::new();
    if let Some(raw) = raw_data_root {
        bookmarks.push(FsBookmark {
            label: "原始数据库 (~/.cgat/raw_data)".into(),
            path: raw.to_string_lossy().into_owned(),
            kind: "raw_data".into(),
        });
    }
    if let Some(ws) = workspace_root {
        bookmarks.push(FsBookmark {
            label: "GPM 工作区 (~/.cgat/workspaces)".into(),
            path: ws.to_string_lossy().into_owned(),
            kind: "gpm_workspace".into(),
        });
    }
    if let Some(srv) = server_root {
        bookmarks.push(FsBookmark {
            label: "CGAT Server 目录".into(),
            path: srv.to_string_lossy().into_owned(),
            kind: "server_root".into(),
        });
    }
    if let Ok(home) = std::env::var("HOME")
        && !home.trim().is_empty()
    {
        bookmarks.push(FsBookmark {
            label: "主目录 (~)".into(),
            path: home,
            kind: "home".into(),
        });
    }
    if let Ok(cwd) = std::env::current_dir() {
        let cwd_str = cwd.to_string_lossy().into_owned();
        if !bookmarks.iter().any(|b| b.path == cwd_str) {
            bookmarks.push(FsBookmark {
                label: "当前启动目录".into(),
                path: cwd_str,
                kind: "cwd".into(),
            });
        }
    }
    bookmarks
}

pub fn list_directory(
    request: &FsListRequest,
    default_root: &Path,
    raw_data_root: Option<&Path>,
    server_root: Option<&Path>,
) -> Result<FsListResponse> {
    let target = request
        .path
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(expand_tilde)
        .unwrap_or_else(|| default_root.to_path_buf());

    if !target.exists() {
        bail!("路径不存在: {}", target.display());
    }
    let dir = if target.is_dir() {
        target
    } else {
        target
            .parent()
            .map(Path::to_path_buf)
            .unwrap_or_else(|| default_root.to_path_buf())
    };
    let canonical = fs::canonicalize(&dir).unwrap_or(dir);
    let parent_path = canonical.parent().map(|p| p.to_string_lossy().into_owned());

    let dirs_only = matches!(request.mode.as_deref(), Some("directory") | Some("workspace"));
    let allowed_exts: Vec<String> = request
        .extensions
        .clone()
        .unwrap_or_default()
        .into_iter()
        .map(|e| e.trim().trim_start_matches('.').to_ascii_lowercase())
        .filter(|e| !e.is_empty())
        .collect();
    let needle = request
        .filter
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_ascii_lowercase);

    let mut entries = Vec::new();
    let read_dir = fs::read_dir(&canonical)
        .with_context(|| format!("无法读取目录: {}", canonical.display()))?;

    for item in read_dir.flatten() {
        let name = item.file_name().to_string_lossy().into_owned();
        if !request.show_hidden && name.starts_with('.') {
            continue;
        }
        if let Some(ref q) = needle
            && !name.to_ascii_lowercase().contains(q)
        {
            continue;
        }
        let path = item.path();
        let symlink_meta = fs::symlink_metadata(&path).ok();
        let is_symlink = symlink_meta
            .as_ref()
            .is_some_and(|m| m.file_type().is_symlink());
        let meta = fs::metadata(&path).ok();
        let is_dir = meta.as_ref().is_some_and(|m| m.is_dir());

        if dirs_only && !is_dir {
            continue;
        }
        if !is_dir && !allowed_exts.is_empty() && !matches_extensions(&name, &allowed_exts) {
            continue;
        }

        let size_bytes = if is_dir {
            None
        } else {
            meta.as_ref().map(|m| m.len())
        };
        let modified_epoch_ms = meta
            .as_ref()
            .and_then(|m| m.modified().ok())
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_millis() as u64);

        let (kind, badges) = classify_entry(&path, &name, is_dir);
        entries.push(FsEntry {
            name,
            path: path.to_string_lossy().into_owned(),
            is_dir,
            is_symlink,
            size_bytes,
            modified_epoch_ms,
            kind,
            badges,
        });
    }

    entries.sort_by(|a, b| {
        b.is_dir
            .cmp(&a.is_dir)
            .then_with(|| a.name.to_ascii_lowercase().cmp(&b.name.to_ascii_lowercase()))
    });

    let current_workspace_hint = inspect_server_workspace(&canonical).ok();

    Ok(FsListResponse {
        current_path: canonical.to_string_lossy().into_owned(),
        parent_path,
        entries,
        bookmarks: default_bookmarks(Some(default_root), raw_data_root, server_root),
        current_workspace_hint,
    })
}

pub fn inspect_server_workspace(path: &Path) -> Result<ServerWorkspaceInspection> {
    if path.is_file() {
        let lower = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("")
            .to_ascii_lowercase();
        if lower.ends_with(".zip") || lower.ends_with(".tar.gz") || lower.ends_with(".tgz") {
            let p_str = path.to_string_lossy().into_owned();
            return Ok(ServerWorkspaceInspection {
                path: p_str.clone(),
                kind: "delivery_archive".to_string(),
                has_run_all: false,
                has_gpm_db: false,
                is_extracted_bundle: false,
                delivery_archives: vec![p_str.clone()],
                extracted_bundle_candidates: vec![],
                final_fastas: vec![],
                suggested_open_path: Some(p_str),
                summary: "交付压缩包，可原地导入打开".to_string(),
            });
        }
        bail!("不是有效目录或交付压缩包: {}", path.display());
    }
    if !path.is_dir() {
        bail!("不是有效目录: {}", path.display());
    }
    let has_run_all = path.join("run_all.sh").is_file()
        || path.join(".runtime").join("workspace.json").is_file();
    let has_gpm_db = path.join("gpm.db").is_file() || path.join(".gpm").join("gpm.db").is_file();
    let is_extracted_bundle = looks_like_bundle_root(path);

    // If user picked a parent directory containing a standard `cgat-out/` run folder, inspect it transparently.
    if !has_run_all
        && !has_gpm_db
        && !is_extracted_bundle
        && !path.join("07_delivery").is_dir()
        && path.join("cgat-out").is_dir()
    {
        return inspect_server_workspace(&path.join("cgat-out"));
    }

    let mut delivery_archives = Vec::new();
    let mut extracted_bundle_candidates = Vec::new();
    let mut final_fastas = Vec::new();

    if is_extracted_bundle {
        extracted_bundle_candidates.push(path.to_string_lossy().into_owned());
    }

    let delivery_dir = path.join("07_delivery");
    if delivery_dir.is_dir()
        && let Ok(rd) = fs::read_dir(&delivery_dir)
    {
        for entry in rd.flatten() {
            let p = entry.path();
            let name = entry.file_name().to_string_lossy().into_owned();
            if p.is_dir() && looks_like_bundle_root(&p) {
                extracted_bundle_candidates.push(p.to_string_lossy().into_owned());
            } else if p.is_file()
                && (name.ends_with(".zip") || name.ends_with(".tar.gz") || name.ends_with(".tgz"))
            {
                delivery_archives.push(p.to_string_lossy().into_owned());
            }
        }
    }

    for candidate_dir in ["06_app_package", "app_package", "bundle"] {
        let p = path.join(candidate_dir);
        if p.is_dir() && looks_like_bundle_root(&p) {
            extracted_bundle_candidates.push(p.to_string_lossy().into_owned());
        }
    }

    let final_dir = path.join("05_final");
    if final_dir.is_dir()
        && let Ok(rd) = fs::read_dir(&final_dir)
    {
        for entry in rd.flatten() {
            let p = entry.path();
            let name = entry.file_name().to_string_lossy().into_owned();
            if p.is_file() && is_fasta_name(&name) {
                final_fastas.push(p.to_string_lossy().into_owned());
            }
        }
    }

    delivery_archives.sort();
    extracted_bundle_candidates.sort();
    extracted_bundle_candidates.dedup();
    final_fastas.sort();

    let (kind, suggested_open_path, summary) = if has_gpm_db {
        (
            "gpm_workspace".to_string(),
            Some(path.to_string_lossy().into_owned()),
            "已有 GPM 项目工作区（含 gpm.db），可直接打开。".to_string(),
        )
    } else if !extracted_bundle_candidates.is_empty() {
        let first = extracted_bundle_candidates[0].clone();
        (
            if has_run_all {
                "server_workspace_with_bundle"
            } else {
                "extracted_bundle"
            }
            .to_string(),
            Some(first),
            "检测到未压缩交付目录，可在服务端直接打开（免下载 Full 包）。".to_string(),
        )
    } else if has_run_all || !delivery_archives.is_empty() || !final_fastas.is_empty() {
        let preferred_zip = delivery_archives
            .iter()
            .find(|p| p.contains(".full.") || p.contains("full"))
            .or_else(|| delivery_archives.first())
            .cloned();
        (
            "server_workspace".to_string(),
            preferred_zip,
            format!(
                "检测到 CGAT Server 工作区（{} 个交付包，{} 个最终 FASTA），可在服务端原地导入打开。",
                delivery_archives.len(),
                final_fastas.len()
            ),
        )
    } else {
        (
            "plain_directory".to_string(),
            None,
            "普通目录".to_string(),
        )
    };

    Ok(ServerWorkspaceInspection {
        path: path.to_string_lossy().into_owned(),
        kind,
        has_run_all,
        has_gpm_db,
        is_extracted_bundle,
        delivery_archives,
        extracted_bundle_candidates,
        final_fastas,
        suggested_open_path,
        summary,
    })
}

fn classify_entry(path: &Path, name: &str, is_dir: bool) -> (String, Vec<String>) {
    let mut badges = Vec::new();
    if is_dir {
        if path.join("gpm.db").is_file() || path.join(".gpm").join("gpm.db").is_file() {
            badges.push("GPM工作区".into());
            return ("gpm_workspace".into(), badges);
        }
        if path.join("run_all.sh").is_file() {
            badges.push("Server工作区".into());
            if path.join("07_delivery").is_dir() {
                badges.push("含交付".into());
            }
            return ("server_workspace".into(), badges);
        }
        if looks_like_bundle_root(path) {
            badges.push("解压交付目录".into());
            return ("extracted_bundle".into(), badges);
        }
        return ("directory".into(), badges);
    }

    let lower = name.to_ascii_lowercase();
    if is_fasta_name(&lower) {
        badges.push("FASTA".into());
        ("fasta".into(), badges)
    } else if is_fastq_name(&lower) {
        badges.push("FASTQ".into());
        ("fastq".into(), badges)
    } else if lower.ends_with(".zip") || lower.ends_with(".tar.gz") || lower.ends_with(".tgz") {
        badges.push("压缩包".into());
        ("archive".into(), badges)
    } else if lower.ends_with(".paf") || lower.ends_with(".paf.gz") || lower.ends_with(".agp") {
        badges.push("比对/结构".into());
        ("bio_data".into(), badges)
    } else {
        ("file".into(), badges)
    }
}

fn is_fasta_name(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    [".fa", ".fasta", ".fna", ".fa.gz", ".fasta.gz", ".fna.gz"]
        .iter()
        .any(|ext| lower.ends_with(ext))
}

fn is_fastq_name(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    [".fq", ".fastq", ".fq.gz", ".fastq.gz"]
        .iter()
        .any(|ext| lower.ends_with(ext))
}

fn matches_extensions(name: &str, allowed: &[String]) -> bool {
    let lower = name.to_ascii_lowercase();
    allowed.iter().any(|ext| lower.ends_with(&format!(".{ext}")))
}

pub fn expand_tilde(raw: &str) -> PathBuf {
    if raw == "~"
        && let Ok(home) = std::env::var("HOME")
    {
        return PathBuf::from(home);
    }
    if let Some(rest) = raw.strip_prefix("~/")
        && let Ok(home) = std::env::var("HOME")
    {
        return PathBuf::from(home).join(rest);
    }
    PathBuf::from(raw)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn detects_server_workspace_and_files() {
        let dir = tempfile::tempdir().unwrap();
        let ws = dir.path().join("wheat_run");
        fs::create_dir_all(ws.join("07_delivery")).unwrap();
        fs::create_dir_all(ws.join("05_final")).unwrap();
        fs::write(ws.join("run_all.sh"), "#!/usr/bin/env bash\n").unwrap();
        fs::write(ws.join("07_delivery/sample.full.zip"), b"PK").unwrap();
        fs::write(ws.join("05_final/sample.fa"), b">chr1\nACGT\n").unwrap();

        let inspected = inspect_server_workspace(&ws).unwrap();
        assert_eq!(inspected.kind, "server_workspace");
        assert!(inspected.has_run_all);
        assert_eq!(inspected.delivery_archives.len(), 1);
        assert_eq!(inspected.final_fastas.len(), 1);
        assert!(inspected.suggested_open_path.unwrap().ends_with("sample.full.zip"));

        let listed = list_directory(
            &FsListRequest {
                path: Some(dir.path().to_string_lossy().into_owned()),
                show_hidden: false,
                mode: None,
                extensions: None,
                filter: None,
            },
            dir.path(),
            None,
            None,
        )
        .unwrap();
        assert_eq!(listed.entries.len(), 1);
        assert_eq!(listed.entries[0].kind, "server_workspace");
    }
}
