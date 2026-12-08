use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::Arc;

use anyhow::{Context, Result};
use clap::Parser;
use tokio::net::TcpListener;
use tokio::sync::broadcast;

use gpm_next_web::auth::{AuthManager, validate_bind_host};
use gpm_next_web::fs_browse::expand_tilde;
use gpm_next_web::rpc::WorkspaceWriteLocks;
use gpm_next_web::scheduler::detect_environment;
use gpm_next_web::scheduler::jobs::JobManager;
use gpm_next_web::scheduler::profiles::ProfileStore;
use gpm_next_web::server::{AppState, build_router};

#[derive(Debug, Parser)]
#[command(
    name = "gpm-web",
    version,
    about = "GPM 2.0 Linux / HPC Web Daemon (headless backend + browser UI + scheduler engine)"
)]
struct Cli {
    /// Listen host (defaults to 127.0.0.1; non-loopback requires --allow-unsafe-bind)
    #[arg(long, default_value = "127.0.0.1", env = "GPM_WEB_HOST")]
    host: String,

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

    /// Allow binding to a non-loopback address such as 0.0.0.0
    #[arg(long, default_value_t = false)]
    allow_unsafe_bind: bool,
}

#[tokio::main]
async fn main() -> Result<()> {
    let cli = Cli::parse();
    validate_bind_host(&cli.host, cli.allow_unsafe_bind)?;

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

    let auth = AuthManager::new(cli.token, cli.no_auth);
    let state = AppState {
        auth: auth.clone(),
        jobs,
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
    let bind_addr = format!("{}:{}", cli.host, cli.port);
    let listener = TcpListener::bind(&bind_addr)
        .await
        .with_context(|| format!("failed to bind {bind_addr}"))?;
    let local_addr: SocketAddr = listener.local_addr()?;
    let port = local_addr.port();

    eprintln!("================================================================");
    eprintln!(" Genome Puzzle Master 2.0 — Linux / HPC Web Daemon (v{})", env!("CARGO_PKG_VERSION"));
    eprintln!("================================================================");
    eprintln!(" Host / Arch : {} ({})", env_caps.hostname, env_caps.arch);
    eprintln!(" Scheduler   : {} (detected {} backend(s))", env_caps.default_scheduler.display_name(), env_caps.detected_schedulers.len());
    eprintln!(" CGAT Home   : {}", cgat_home.display());
    eprintln!(" Raw Data DB : {}", raw_data_root.display());
    eprintln!(" Workspace   : {}", workspace_root.display());
    if let Some(ref srv) = server_root {
        eprintln!(" Server Root : {}", srv.display());
    }
    if let Some(ref st) = static_dir {
        eprintln!(" Frontend    : {}", st.display());
    } else {
        eprintln!(" Frontend    : <none> (pass --static-dir /path/to/frontend/dist)");
    }
    eprintln!(" Listening   : http://{local_addr}");
    eprintln!("----------------------------------------------------------------");
    eprintln!(" SSH Tunnel  : ssh -N -L {port}:127.0.0.1:{port} <your-hpc-alias>");
    if auth.is_disabled() {
        eprintln!(" Open URL    : http://127.0.0.1:{port}/  (auth disabled)");
    } else {
        eprintln!(
            " Open URL    : http://127.0.0.1:{port}/?token={}",
            auth.bootstrap_token()
        );
    }
    eprintln!("================================================================");

    axum::serve(listener, router)
        .with_graceful_shutdown(shutdown_signal())
        .await
        .context("gpm-web server exited unexpectedly")?;
    Ok(())
}

async fn shutdown_signal() {
    let _ = tokio::signal::ctrl_c().await;
    eprintln!("\ngpm-web shutting down...");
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
