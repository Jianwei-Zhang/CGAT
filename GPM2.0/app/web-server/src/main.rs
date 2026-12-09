use std::net::{IpAddr, SocketAddr, UdpSocket};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use anyhow::{Context, Result};
use clap::Parser;
use tokio::net::TcpListener;
use tokio::sync::broadcast;

use gpm_next_web::auth::{AuthManager, is_loopback_host, validate_bind_policy};
use gpm_next_web::fs_browse::expand_tilde;
use gpm_next_web::projects::ProjectStore;
use gpm_next_web::rpc::WorkspaceWriteLocks;
use gpm_next_web::scheduler::detect_environment;
use gpm_next_web::scheduler::jobs::JobManager;
use gpm_next_web::scheduler::profiles::ProfileStore;
use gpm_next_web::self_update::check_self_update;
use gpm_next_web::server::{AppState, build_router};

#[derive(Debug, Parser)]
#[command(
    name = "cgat",
    version,
    about = "CGAT / GPM 2.0 Linux & HPC Web Daemon — run `cgat` and copy the printed URL into your browser"
)]
struct Cli {
    /// Listen host (defaults to 0.0.0.0 with mandatory random token auth; use --local for 127.0.0.1 only)
    #[arg(long, default_value = "0.0.0.0", env = "GPM_WEB_HOST")]
    host: String,

    /// Bind strictly to 127.0.0.1 (for SSH tunnel / local-only mode)
    #[arg(long, default_value_t = false)]
    local: bool,

    /// Listen port (0 picks a free port automatically)
    #[arg(long, default_value_t = 0, env = "GPM_WEB_PORT")]
    port: u16,

    /// Unified CGAT home directory (default: ~/.cgat; stores configs, jobs DB, raw_data, workspaces)
    #[arg(long, env = "CGAT_HOME")]
    cgat_home: Option<String>,

    /// Default GPM project workspace root directory (default: ~/.cgat/workspaces)
    #[arg(long, env = "GPM_WEB_WORKSPACE_ROOT")]
    workspace_root: Option<String>,

    /// Default raw data library root directory (default: ~/.cgat/raw_data)
    #[arg(long, env = "GPM_WEB_RAW_DATA_ROOT")]
    raw_data_root: Option<String>,

    /// Path to installed GPM2.0/server directory (containing run.sh)
    #[arg(long, env = "GPM_WEB_SERVER_ROOT")]
    server_root: Option<String>,

    /// Directory containing built frontend dist assets (index.html + assets/)
    #[arg(long, env = "GPM_WEB_STATIC_DIR")]
    static_dir: Option<String>,

    /// Config & state directory (default: ~/.cgat)
    #[arg(long, env = "GPM_WEB_CONFIG_DIR")]
    config_dir: Option<String>,

    /// Explicit access token (if omitted, generates a random 48-char hex token)
    #[arg(long, env = "GPM_WEB_TOKEN")]
    token: Option<String>,

    /// Disable token authentication (ONLY for isolated local tests behind trusted proxy)
    #[arg(long, default_value_t = false)]
    no_auth: bool,

    /// Retained for compatibility (non-loopback binding with random token auth is now enabled by default)
    #[arg(long, default_value_t = false, hide = true)]
    allow_unsafe_bind: bool,
}

#[tokio::main]
async fn main() -> Result<()> {
    let cli = Cli::parse();
    let effective_host = if cli.local {
        "127.0.0.1".to_string()
    } else {
        cli.host.clone()
    };
    let _ = cli.allow_unsafe_bind;
    validate_bind_policy(&effective_host, cli.no_auth)?;

    let cgat_home = cli
        .cgat_home
        .as_deref()
        .map(expand_tilde)
        .unwrap_or_else(|| {
            std::env::var("HOME")
                .map(|h| PathBuf::from(h).join(".cgat"))
                .unwrap_or_else(|_| std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")).join(".cgat"))
        });
    std::fs::create_dir_all(&cgat_home)
        .with_context(|| format!("failed to ensure CGAT home {}", cgat_home.display()))?;

    let workspace_root = cli
        .workspace_root
        .as_deref()
        .map(expand_tilde)
        .unwrap_or_else(|| cgat_home.join("workspaces"));
    std::fs::create_dir_all(&workspace_root)
        .with_context(|| format!("failed to ensure workspace root {}", workspace_root.display()))?;

    let raw_data_root = cli
        .raw_data_root
        .as_deref()
        .map(expand_tilde)
        .unwrap_or_else(|| cgat_home.join("raw_data"));
    std::fs::create_dir_all(&raw_data_root)
        .with_context(|| format!("failed to ensure raw data root {}", raw_data_root.display()))?;

    let config_dir = cli
        .config_dir
        .as_deref()
        .map(expand_tilde)
        .unwrap_or_else(|| cgat_home.clone());

    let server_root = cli
        .server_root
        .as_deref()
        .map(expand_tilde)
        .or_else(auto_locate_server_root);
    let static_dir = cli
        .static_dir
        .as_deref()
        .map(expand_tilde)
        .or_else(auto_locate_static_dir);

    let env_caps = detect_environment(server_root.as_deref());
    let profiles = ProfileStore::load_or_init(&config_dir, &env_caps)?;
    let (event_tx, _) = broadcast::channel(512);
    let jobs = Arc::new(JobManager::open(
        &config_dir,
        profiles,
        env_caps.clone(),
        event_tx.clone(),
    )?);
    Arc::clone(&jobs).spawn_background_poller();

    let projects = ProjectStore::open(&cgat_home)?;
    let latest_update = Arc::new(Mutex::new(None));
    // Background periodic version check -> pushes `gpm-hpc://self-update-available` via WebSocket
    {
        let cache = Arc::clone(&latest_update);
        let tx = event_tx.clone();
        let current_ver = env!("CARGO_PKG_VERSION").to_string();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_secs(4)).await;
            loop {
                let ver = current_ver.clone();
                if let Ok(status) = tokio::task::spawn_blocking(move || check_self_update(&ver)).await {
                    if let Ok(mut guard) = cache.lock() {
                        *guard = Some(status.clone());
                    }
                    if status.has_update
                        && let Ok(payload) = serde_json::to_value(&status)
                    {
                        let _ = tx.send(("gpm-hpc://self-update-available".to_string(), payload));
                    }
                }
                tokio::time::sleep(Duration::from_secs(6 * 3600)).await;
            }
        });
    }
    let auth = AuthManager::new(cli.token, cli.no_auth);
    let state = AppState {
        auth: auth.clone(),
        jobs,
        projects,
        latest_update,
        event_tx,
        write_locks: WorkspaceWriteLocks::default(),
        cgat_home: cgat_home.clone(),
        workspace_root: workspace_root.clone(),
        raw_data_root: raw_data_root.clone(),
        server_root: server_root.clone(),
        static_dir: static_dir.clone(),
        version: env!("CARGO_PKG_VERSION").to_string(),
    };

    let router = build_router(state);
    let bind_addr = format!("{effective_host}:{}", cli.port);
    let listener = TcpListener::bind(&bind_addr)
        .await
        .with_context(|| format!("failed to bind {bind_addr}"))?;
    let local_addr: SocketAddr = listener.local_addr()?;
    let port = local_addr.port();

    let token_suffix = if auth.is_disabled() {
        String::new()
    } else {
        format!("?token={}", auth.bootstrap_token())
    };
    let direct_ip = if is_loopback_host(&effective_host) {
        None
    } else if effective_host == "0.0.0.0" || effective_host == "::" {
        detect_primary_ipv4()
    } else {
        Some(effective_host.clone())
    };

    eprintln!("================================================================");
    eprintln!(" CGAT / GPM 2.0 Web 已启动 (v{})", env!("CARGO_PKG_VERSION"));
    eprintln!(" 节点 / 架构 : {} ({})", env_caps.hostname, env_caps.arch);
    eprintln!(" 调度器      : {}", env_caps.default_scheduler.display_name());
    eprintln!(" 配置与数据  : {}", cgat_home.display());
    eprintln!("----------------------------------------------------------------");
    if let Some(ref ip) = direct_ip {
        eprintln!(" 直接复制下方链接到浏览器打开（已含随机访问令牌，他人无法访问）：");
        eprintln!();
        eprintln!("   >>  http://{ip}:{port}/{token_suffix}");
        eprintln!();
        eprintln!(" 本机 / VSCode 自动转发链接：");
        eprintln!("       http://127.0.0.1:{port}/{token_suffix}");
        eprintln!("----------------------------------------------------------------");
        eprintln!(" （若在校外无法直连，可在本地另开终端执行：");
        eprintln!("   ssh -N -L {port}:127.0.0.1:{port} <主机别名>  后打开上面的 127.0.0.1 链接）");
    } else {
        eprintln!(" 仅本机监听模式 (--local)，本地终端执行转发后打开链接：");
        eprintln!("   ssh -N -L {port}:127.0.0.1:{port} <主机别名>");
        eprintln!("   >>  http://127.0.0.1:{port}/{token_suffix}");
    }
    eprintln!(" 按 Ctrl+C 停止服务");
    eprintln!("================================================================");

    axum::serve(listener, router)
        .with_graceful_shutdown(shutdown_signal())
        .await
        .context("gpm-web server exited unexpectedly")?;
    Ok(())
}

async fn shutdown_signal() {
    let _ = tokio::signal::ctrl_c().await;
    eprintln!("\ncgat web server shutting down...");
}

/// Ask the kernel routing table for the preferred outbound IPv4 address (no packets transmitted).
fn detect_primary_ipv4() -> Option<String> {
    for probe_target in ["211.69.141.1:80", "10.0.0.1:80", "8.8.8.8:80"] {
        if let Ok(sock) = UdpSocket::bind("0.0.0.0:0")
            && sock.connect(probe_target).is_ok()
            && let Ok(local) = sock.local_addr()
            && let IpAddr::V4(v4) = local.ip()
            && !v4.is_loopback()
            && !v4.is_link_local()
            && !v4.is_unspecified()
        {
            return Some(v4.to_string());
        }
    }
    None
}

fn auto_locate_server_root() -> Option<PathBuf> {
    let exe = std::env::current_exe().ok()?;
    for ancestor in exe.ancestors() {
        let candidate = ancestor.join("server");
        if candidate.join("run.sh").is_file() {
            return Some(candidate);
        }
    }
    None
}

fn auto_locate_static_dir() -> Option<PathBuf> {
    let exe = std::env::current_exe().ok()?;
    for ancestor in exe.ancestors() {
        let candidate = ancestor.join("frontend").join("dist");
        if candidate.join("index.html").is_file() {
            return Some(candidate);
        }
        let sibling = ancestor.join("dist");
        if sibling.join("index.html").is_file() {
            return Some(sibling);
        }
    }
    None
}
