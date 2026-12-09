use std::sync::Arc;

use axum::body::Body;
use axum::http::{Request, StatusCode, header};
use serde_json::{Value, json};
use tokio::sync::broadcast;
use tower::ServiceExt;

use gpm_next_web::auth::AuthManager;
use gpm_next_web::projects::ProjectStore;
use gpm_next_web::rpc::WorkspaceWriteLocks;
use gpm_next_web::scheduler::detect_environment;
use gpm_next_web::scheduler::jobs::JobManager;
use gpm_next_web::scheduler::profiles::ProfileStore;
use gpm_next_web::server::{AppState, build_router};

fn build_test_app() -> (axum::Router, tempfile::TempDir, String) {
    let dir = tempfile::tempdir().unwrap();
    let ws = dir.path().join("workspaces");
    let raw_data = dir.path().join("raw_data");
    let cfg = dir.path().join("cgat_home");
    std::fs::create_dir_all(&ws).unwrap();
    std::fs::create_dir_all(&raw_data).unwrap();
    std::fs::create_dir_all(&cfg).unwrap();

    let env = detect_environment(None);
    let profiles = ProfileStore::load_or_init(&cfg, &env).unwrap();
    let (event_tx, _) = broadcast::channel(64);
    let jobs = Arc::new(JobManager::open(&cfg, profiles, env, event_tx.clone()).unwrap());
    let projects = ProjectStore::open(&cfg).unwrap();
    let token = "test-secret-token-42".to_string();
    let auth = AuthManager::new(Some(token.clone()), false);

    let state = AppState {
        auth,
        jobs,
        projects,
        latest_update: Arc::new(std::sync::Mutex::new(None)),
        event_tx,
        write_locks: WorkspaceWriteLocks::default(),
        cgat_home: cfg,
        workspace_root: ws,
        raw_data_root: raw_data,
        server_root: None,
        static_dir: None,
        version: "2.0.24-test".into(),
    };
    (build_router(state), dir, token)
}

async fn read_json(resp: axum::response::Response) -> Value {
    let bytes = axum::body::to_bytes(resp.into_body(), 1024 * 1024)
        .await
        .unwrap();
    serde_json::from_slice(&bytes).unwrap()
}

#[tokio::test]
async fn enforces_token_auth_and_exposes_hpc_web_endpoints() {
    let (app, _dir, token) = build_test_app();

    // 1. Unauthenticated API call is rejected with 401
    let unauth = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/runtime/capabilities")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(unauth.status(), StatusCode::UNAUTHORIZED);

    // 2. Bearer token succeeds on capabilities
    let caps_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/runtime/capabilities")
                .header(header::AUTHORIZATION, format!("Bearer {token}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(caps_resp.status(), StatusCode::OK);
    let caps = read_json(caps_resp).await;
    assert_eq!(caps["mode"], "hpc-web");
    assert_eq!(caps["features"]["jobExecutionPanel"], true);

    // 3. Scheduler profiles CRUD & custom profile support
    let save_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/scheduler/profiles")
                .header(header::AUTHORIZATION, format!("Bearer {token}"))
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from(
                    json!({
                        "id": "custom-180",
                        "name": "180 Custom Donau",
                        "kind": "donau",
                        "isDefault": false,
                        "queue": "x86_64",
                        "cpus": 32,
                        "memoryGb": 128,
                        "walltime": "48:00:00",
                        "extraDirectives": ["#DSUB -A bio_team"]
                    })
                    .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(save_resp.status(), StatusCode::OK);
    let saved = read_json(save_resp).await;
    assert_eq!(saved["profile"]["id"], "custom-180");

    // 4. RPC endpoint works with same contract as Tauri invoke
    let rpc_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/rpc/app_update_status")
                .header(header::AUTHORIZATION, format!("Bearer {token}"))
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from("{}"))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(rpc_resp.status(), StatusCode::OK);
    let rpc_json = read_json(rpc_resp).await;
    assert_eq!(rpc_json["source"], "hpc-web");

    // 5. Server FS list works
    let fs_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/fs/list")
                .header(header::AUTHORIZATION, format!("Bearer {token}"))
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from("{}"))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(fs_resp.status(), StatusCode::OK);
    let fs_json = read_json(fs_resp).await;
    assert!(fs_json["currentPath"].is_string());

    // 6. Managed environment & VCS probe endpoint works
    let env_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/env/status")
                .header(header::AUTHORIZATION, format!("Bearer {token}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(env_resp.status(), StatusCode::OK);
    let env_json = read_json(env_resp).await;
    assert_eq!(env_json["envName"], "cgat-server");
    assert!(env_json["vcsTools"].is_array());
}
