use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use anyhow::{Context, Result, bail};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

use super::{CustomSchedulerConfig, EnvironmentCapabilities, SchedulerKind, SchedulerProfile};

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase")]
struct ProfilesFile {
    #[serde(default)]
    profiles: Vec<SchedulerProfile>,
}

#[derive(Clone)]
pub struct ProfileStore {
    path: PathBuf,
    profiles: Arc<Mutex<Vec<SchedulerProfile>>>,
}

impl ProfileStore {
    pub fn load_or_init(config_dir: &Path, env: &EnvironmentCapabilities) -> Result<Self> {
        fs::create_dir_all(config_dir)
            .with_context(|| format!("failed to create config dir {}", config_dir.display()))?;
        let path = config_dir.join("scheduler_profiles.toml");
        let mut profiles = if path.is_file() {
            let raw = fs::read_to_string(&path)
                .with_context(|| format!("failed to read {}", path.display()))?;
            let parsed: ProfilesFile = toml::from_str(&raw)
                .with_context(|| format!("invalid TOML in {}", path.display()))?;
            parsed.profiles
        } else {
            Vec::new()
        };

        if profiles.is_empty() {
            profiles = seed_default_profiles(env);
            save_profiles_file(&path, &profiles)?;
        }

        Ok(Self {
            path,
            profiles: Arc::new(Mutex::new(profiles)),
        })
    }

    pub fn list(&self) -> Vec<SchedulerProfile> {
        self.profiles
            .lock()
            .expect("profile store mutex poisoned")
            .clone()
    }

    pub fn get(&self, id: &str) -> Option<SchedulerProfile> {
        self.profiles
            .lock()
            .expect("profile store mutex poisoned")
            .iter()
            .find(|p| p.id == id)
            .cloned()
    }

    pub fn default_profile(&self) -> Option<SchedulerProfile> {
        let guard = self.profiles.lock().expect("profile store mutex poisoned");
        guard
            .iter()
            .find(|p| p.is_default)
            .or_else(|| guard.first())
            .cloned()
    }

    pub fn upsert(&self, mut profile: SchedulerProfile) -> Result<SchedulerProfile> {
        if profile.name.trim().is_empty() {
            bail!("Profile 名称不能为空");
        }
        if profile.id.trim().is_empty() {
            profile.id = format!("profile-{}", &Uuid::new_v4().to_string()[..8]);
        }
        if profile.kind == SchedulerKind::Custom && profile.custom.is_none() {
            profile.custom = Some(CustomSchedulerConfig::default());
        }
        profile.cpus = profile.cpus.max(1);

        let mut guard = self.profiles.lock().expect("profile store mutex poisoned");
        if profile.is_default {
            for existing in guard.iter_mut() {
                existing.is_default = false;
            }
        }
        if let Some(slot) = guard.iter_mut().find(|p| p.id == profile.id) {
            *slot = profile.clone();
        } else {
            if guard.is_empty() {
                profile.is_default = true;
            }
            guard.push(profile.clone());
        }
        if !guard.iter().any(|p| p.is_default)
            && let Some(first) = guard.first_mut()
        {
            first.is_default = true;
        }
        save_profiles_file(&self.path, &guard)?;
        Ok(profile)
    }

    pub fn delete(&self, id: &str) -> Result<bool> {
        let mut guard = self.profiles.lock().expect("profile store mutex poisoned");
        let before = guard.len();
        guard.retain(|p| p.id != id);
        let removed = guard.len() != before;
        if removed {
            if !guard.iter().any(|p| p.is_default)
                && let Some(first) = guard.first_mut()
            {
                first.is_default = true;
            }
            save_profiles_file(&self.path, &guard)?;
        }
        Ok(removed)
    }

    pub fn path(&self) -> &Path {
        &self.path
    }
}

fn save_profiles_file(path: &Path, profiles: &[SchedulerProfile]) -> Result<()> {
    let content = toml::to_string_pretty(&ProfilesFile {
        profiles: profiles.to_vec(),
    })
    .context("failed to serialize scheduler profiles TOML")?;
    let tmp = path.with_extension("toml.tmp");
    fs::write(&tmp, content).with_context(|| format!("failed to write {}", tmp.display()))?;
    fs::rename(&tmp, path).with_context(|| format!("failed to replace {}", path.display()))?;
    Ok(())
}

fn seed_default_profiles(env: &EnvironmentCapabilities) -> Vec<SchedulerProfile> {
    let mut seeded = Vec::new();
    let default_kind = env.default_scheduler;
    let detected_queues: Vec<String> = env
        .detected_schedulers
        .iter()
        .find(|d| d.kind == default_kind)
        .map(|d| d.queues.clone())
        .unwrap_or_default();
    let preferred_candidates: &[&str] = match default_kind {
        SchedulerKind::Lsf => &["normal", "short", "smp", "high"],
        SchedulerKind::Donau => {
            if env.arch == "aarch64" {
                &["arm", "default", "x86"]
            } else {
                &["x86", "default", "arm"]
            }
        }
        _ => &["normal", "default", "batch", "main"],
    };
    let first_queue = preferred_candidates
        .iter()
        .find_map(|cand| {
            detected_queues
                .iter()
                .find(|q| q.eq_ignore_ascii_case(cand))
                .cloned()
        })
        .or_else(|| detected_queues.first().cloned())
        .unwrap_or_default();

    seeded.push(SchedulerProfile {
        id: format!("auto-{}", default_kind.as_str()),
        name: format!("自动识别默认 ({})", default_kind.display_name()),
        kind: default_kind,
        is_default: true,
        queue: first_queue,
        cpus: if default_kind == SchedulerKind::Local {
            (env.cpu_count / 2).clamp(1, 32) as u32
        } else {
            16
        },
        memory_gb: match default_kind {
            SchedulerKind::Lsf | SchedulerKind::Local | SchedulerKind::Manual => 0,
            _ => 64,
        },
        walltime: match default_kind {
            SchedulerKind::Lsf | SchedulerKind::Local | SchedulerKind::Manual => String::new(),
            _ => "24:00:00".into(),
        },
        account: String::new(),
        arch_hint: env.arch.clone(),
        conda_env: "cgat-server".into(),
        setup_commands: vec![],
        extra_directives: vec![],
        custom: None,
        allow_local_on_cluster: false,
    });

    if default_kind != SchedulerKind::Local {
        seeded.push(SchedulerProfile {
            id: "local-probe".into(),
            name: "本机探针 / 轻量测试 (Local)".into(),
            kind: SchedulerKind::Local,
            is_default: false,
            queue: String::new(),
            cpus: 2,
            memory_gb: 4,
            walltime: "01:00:00".into(),
            account: String::new(),
            arch_hint: env.arch.clone(),
            conda_env: "cgat-server".into(),
            setup_commands: vec![],
            extra_directives: vec![],
            custom: None,
            allow_local_on_cluster: false,
        });
    } else {
        seeded.push(SchedulerProfile {
            id: "manual-external".into(),
            name: "仅生成脚本 · 外部调度器手动提交 (Manual)".into(),
            kind: SchedulerKind::Manual,
            is_default: false,
            queue: String::new(),
            cpus: 16,
            memory_gb: 0,
            walltime: String::new(),
            account: String::new(),
            arch_hint: env.arch.clone(),
            conda_env: "cgat-server".into(),
            setup_commands: vec![],
            extra_directives: vec![],
            custom: None,
            allow_local_on_cluster: false,
        });
    }

    seeded
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::scheduler::detect_environment;

    #[test]
    fn persists_and_updates_profiles() {
        let dir = tempfile::tempdir().unwrap();
        let env = detect_environment(None);
        let store = ProfileStore::load_or_init(dir.path(), &env).unwrap();
        assert!(!store.list().is_empty());

        let custom = store
            .upsert(SchedulerProfile {
                id: String::new(),
                name: "My Custom Cluster".into(),
                kind: SchedulerKind::Custom,
                is_default: true,
                queue: "gpu".into(),
                cpus: 32,
                memory_gb: 128,
                walltime: "48:00:00".into(),
                account: "lab1".into(),
                arch_hint: "x86_64".into(),
                conda_env: "cgat-server".into(),
                setup_commands: vec![],
                extra_directives: vec!["#X-TEST 1".into()],
                custom: None,
                allow_local_on_cluster: false,
            })
            .unwrap();
        assert!(custom.custom.is_some());
        assert_eq!(store.default_profile().unwrap().id, custom.id);

        // Reload from disk
        let reloaded = ProfileStore::load_or_init(dir.path(), &env).unwrap();
        assert!(reloaded.get(&custom.id).is_some());
        assert!(reloaded.delete(&custom.id).unwrap());
    }
}
