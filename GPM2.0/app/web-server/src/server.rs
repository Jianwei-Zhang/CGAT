use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use axum::{
    Json, Router,
    extract::{
        Path as AxumPath, Query, State,
        ws::{Message, WebSocket, WebSocketUpgrade},
    },
    http::{StatusCode, header},
    middleware,
    response::{Html, IntoResponse, Response},
    routing::{delete, get, post},
};
use futures_util::{SinkExt, StreamExt};
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::sync::broadcast;
use tower_http::services::ServeDir;

use crate::auth::{AuthManager, auth_middleware, login_handler};
use crate::environment::{EnvActionRequest, probe_managed_environment, submit_environment_action};
use crate::fs_browse::{FsListRequest, inspect_server_workspace, list_directory};
use crate::job_reports::{inspect_job_progress, render_job_report_html};
use crate::manual_refinement::{SubmitManualRefinementRequest, submit_manual_refinement_job};
use crate::pipeline::{RawPipelineRequest, preview_pipeline, submit_pipeline};
use crate::projects::{
    CreateProjectRequest, ProjectJobConfig, ProjectStore, ProjectSubmitRequest,
    UpdateProjectRequest, UpsertGroupRequest, preview_project_job, submit_project_job,
};
use crate::rpc::{AppHandle, WorkspaceWriteLocks, execute_rpc};
use crate::scheduler::SchedulerProfile;
use crate::scheduler::jobs::JobManager;
use crate::self_update::{
    SelfUpdateApplyRequest, SelfUpdateStatus, check_self_update, submit_self_update_job,
};

#[derive(Clone)]
pub struct AppState {
    pub auth: AuthManager,
    pub jobs: Arc<JobManager>,
    pub projects: ProjectStore,
    pub latest_update: Arc<Mutex<Option<SelfUpdateStatus>>>,
    pub event_tx: broadcast::Sender<(String, Value)>,
    pub write_locks: WorkspaceWriteLocks,
    pub cgat_home: PathBuf,
    pub workspace_root: PathBuf,
    pub raw_data_root: PathBuf,
    pub server_root: Option<PathBuf>,
    pub static_dir: Option<PathBuf>,
    pub version: String,
}

impl axum::extract::FromRef<AppState> for AuthManager {
    fn from_ref(state: &AppState) -> Self {
        state.auth.clone()
    }
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct InspectWorkspaceRequest {
    path: String,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct DryRunRequest {
    profile_id: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct JobListQuery {
    limit: Option<usize>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct JobLogQuery {
    stream: Option<String>,
    max_bytes: Option<usize>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct JobReportQuery {
    id: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct LinkWorkspaceRequest {
    workspace_root: String,
    server_workspace_root: String,
    server_root: Option<String>,
    source_kind: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct LinkLookupQuery {
    workspace_root: Option<String>,
}

pub fn build_router(state: AppState) -> Router {
    let auth = state.auth.clone();
    let mut app = Router::new()
        .route("/api/health", get(health_handler))
        .route("/api/auth/login", get(login_handler))
        .route("/api/runtime/capabilities", get(capabilities_handler))
        .route("/api/rpc/{command}", post(rpc_handler))
        .route("/api/events", get(ws_events_handler))
        .route("/api/fs/list", post(fs_list_handler))
        .route("/api/fs/inspect-workspace", post(fs_inspect_workspace_handler))
        .route("/api/scheduler/detect", get(scheduler_detect_handler))
        .route("/api/scheduler/redetect", post(scheduler_redetect_handler))
        .route(
            "/api/scheduler/profiles",
            get(scheduler_list_profiles).post(scheduler_upsert_profile),
        )
        .route("/api/scheduler/profiles/{id}", delete(scheduler_delete_profile))
        .route("/api/scheduler/dry-run", post(scheduler_dry_run_handler))
        .route("/api/jobs", get(jobs_list_handler))
        .route("/api/jobs/poll", post(jobs_poll_handler))
        .route("/api/jobs/{id}", get(jobs_get_handler))
        .route("/api/jobs/{id}/logs", get(jobs_logs_handler))
        .route("/api/jobs/{id}/progress", get(jobs_progress_handler))
        .route("/api/jobs/{id}/report", get(jobs_report_handler))
        .route("/api/jobs/{id}/cancel", post(jobs_cancel_handler))
        .route("/api/env/status", get(env_status_handler))
        .route("/api/env/action", post(env_action_handler))
        .route("/api/self-update/status", get(self_update_status_handler))
        .route("/api/self-update/apply", post(self_update_apply_handler))
        .route(
            "/api/projects",
            get(projects_list_handler).post(projects_create_handler),
        )
        .route(
            "/api/projects/{id}",
            axum::routing::patch(projects_update_handler).delete(projects_delete_handler),
        )
        .route("/api/projects/{id}/preview", post(projects_preview_handler))
        .route("/api/projects/{id}/submit", post(projects_submit_handler))
        .route("/api/projects/{id}/report", get(projects_report_handler))
        .route("/api/project-groups", post(project_groups_upsert_handler))
        .route(
            "/api/project-groups/{id}",
            delete(project_groups_delete_handler),
        )
        .route("/api/pipeline/preview", post(pipeline_preview_handler))
        .route("/api/pipeline/submit", post(pipeline_submit_handler))
        .route(
            "/api/manual-refinement/submit",
            post(manual_refinement_submit_handler),
        )
        .route(
            "/api/manual-refinement/import-from-job/{id}",
            post(manual_refinement_import_handler),
        )
        .route(
            "/api/links",
            get(links_get_handler).post(links_upsert_handler),
        )
        .route("/", get(index_handler))
        .route("/index.html", get(index_handler));

    if let Some(ref static_dir) = state.static_dir
        && static_dir.is_dir()
    {
        app = app.fallback_service(ServeDir::new(static_dir));
    }

    app.layer(middleware::from_fn_with_state(auth, auth_middleware))
        .with_state(state)
}

async fn health_handler() -> Json<Value> {
    Json(json!({ "ok": true, "service": "gpm-web" }))
}

async fn capabilities_handler(State(state): State<AppState>) -> Json<Value> {
    let env = state.jobs.environment();
    let profiles = state.jobs.profiles().list();
    let active_jobs = state
        .jobs
        .list_jobs(100)
        .map(|list| list.iter().filter(|j| !j.state.is_terminal()).count())
        .unwrap_or(0);
    Json(json!({
        "mode": "hpc-web",
        "version": state.version,
        "cgatHome": state.cgat_home.to_string_lossy(),
        "workspaceRoot": state.workspace_root.to_string_lossy(),
        "rawDataRoot": state.raw_data_root.to_string_lossy(),
        "serverRoot": state.server_root.as_ref().map(|p| p.to_string_lossy().into_owned()),
        "environment": env,
        "profileCount": profiles.len(),
        "activeJobCount": active_jobs,
        "features": {
            "serverFsBrowser": true,
            "jobExecutionPanel": true,
            "schedulerAutoDetect": true,
            "schedulerCustom": true,
            "directServerWorkspaceOpen": true,
            "environmentManager": true,
            "rawDataPipelineWizard": true,
            "manualRefinementClusterLoop": true,
        }
    }))
}

async fn rpc_handler(
    State(state): State<AppState>,
    AxumPath(command): AxumPath<String>,
    body: Option<Json<Value>>,
) -> Response {
    let args = body.map(|Json(v)| v).unwrap_or_else(|| json!({}));
    let handle = AppHandle::new(state.event_tx.clone());
    match execute_rpc(&command, args, handle, &state.write_locks).await {
        Ok(value) => (StatusCode::OK, Json(value)).into_response(),
        Err(err) => (
            StatusCode::BAD_REQUEST,
            Json(json!({
                "code": err.code,
                "message": err.message,
                "operation": if err.operation.is_empty() { command } else { err.operation },
                "data": err.data,
            })),
        )
            .into_response(),
    }
}

async fn ws_events_handler(
    State(state): State<AppState>,
    ws: WebSocketUpgrade,
) -> impl IntoResponse {
    let rx = state.event_tx.subscribe();
    ws.on_upgrade(move |socket| handle_ws_client(socket, rx))
}

async fn handle_ws_client(socket: WebSocket, mut rx: broadcast::Receiver<(String, Value)>) {
    let (mut sender, mut receiver) = socket.split();
    let send_task = tokio::spawn(async move {
        while let Ok((event, payload)) = rx.recv().await {
            let msg = json!({ "event": event, "payload": payload }).to_string();
            if sender.send(Message::Text(msg.into())).await.is_err() {
                break;
            }
        }
    });
    while let Some(Ok(msg)) = receiver.next().await {
        if matches!(msg, Message::Close(_)) {
            break;
        }
    }
    send_task.abort();
}

async fn fs_list_handler(
    State(state): State<AppState>,
    Json(request): Json<FsListRequest>,
) -> Response {
    let ws = state.workspace_root.clone();
    let raw = state.raw_data_root.clone();
    let srv = state.server_root.clone();
    match tokio::task::spawn_blocking(move || list_directory(&request, &ws, Some(&raw), srv.as_deref())).await {
        Ok(Ok(result)) => (StatusCode::OK, Json(result)).into_response(),
        Ok(Err(err)) => error_response(StatusCode::BAD_REQUEST, "FS_LIST_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn fs_inspect_workspace_handler(
    Json(request): Json<InspectWorkspaceRequest>,
) -> Response {
    match tokio::task::spawn_blocking(move || inspect_server_workspace(Path::new(&request.path))).await {
        Ok(Ok(result)) => (StatusCode::OK, Json(result)).into_response(),
        Ok(Err(err)) => error_response(StatusCode::BAD_REQUEST, "FS_INSPECT_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn scheduler_detect_handler(State(state): State<AppState>) -> Json<Value> {
    Json(json!({
        "environment": state.jobs.environment(),
        "profilesPath": state.jobs.profiles().path().to_string_lossy(),
        "schedulerConfigured": state.jobs.profiles().is_configured(),
        "defaultProfile": state.jobs.profiles().default_profile(),
    }))
}

async fn scheduler_redetect_handler(State(state): State<AppState>) -> Response {
    let jobs = Arc::clone(&state.jobs);
    let srv = state.server_root.clone();
    match tokio::task::spawn_blocking(move || jobs.redetect_environment(srv.as_deref())).await {
        Ok(env) => (
            StatusCode::OK,
            Json(json!({
                "environment": env,
                "schedulerConfigured": state.jobs.profiles().is_configured(),
                "defaultProfile": state.jobs.profiles().default_profile(),
            })),
        )
            .into_response(),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn scheduler_list_profiles(State(state): State<AppState>) -> Json<Value> {
    Json(json!({
        "items": state.jobs.profiles().list(),
        "profilesPath": state.jobs.profiles().path().to_string_lossy(),
        "schedulerConfigured": state.jobs.profiles().is_configured(),
        "defaultProfile": state.jobs.profiles().default_profile(),
    }))
}

async fn scheduler_upsert_profile(
    State(state): State<AppState>,
    Json(profile): Json<SchedulerProfile>,
) -> Response {
    match state.jobs.profiles().upsert(profile) {
        Ok(saved) => (
            StatusCode::OK,
            Json(json!({
                "profile": saved,
                "items": state.jobs.profiles().list(),
                "schedulerConfigured": state.jobs.profiles().is_configured(),
                "defaultProfile": state.jobs.profiles().default_profile(),
            })),
        )
            .into_response(),
        Err(err) => error_response(StatusCode::BAD_REQUEST, "PROFILE_INVALID", format!("{err:#}")),
    }
}

async fn scheduler_delete_profile(
    State(state): State<AppState>,
    AxumPath(id): AxumPath<String>,
) -> Response {
    match state.jobs.profiles().delete(&id) {
        Ok(deleted) => (StatusCode::OK, Json(json!({ "deleted": deleted, "items": state.jobs.profiles().list() }))).into_response(),
        Err(err) => error_response(StatusCode::BAD_REQUEST, "PROFILE_DELETE_ERROR", format!("{err:#}")),
    }
}

async fn scheduler_dry_run_handler(
    State(state): State<AppState>,
    body: Option<Json<DryRunRequest>>,
) -> Response {
    let profile_id = body.and_then(|Json(r)| r.profile_id);
    let jobs = Arc::clone(&state.jobs);
    match tokio::task::spawn_blocking(move || jobs.submit_dry_run_probe(profile_id.as_deref())).await {
        Ok(Ok(record)) => (StatusCode::OK, Json(json!({ "job": record }))).into_response(),
        Ok(Err(err)) => error_response(StatusCode::BAD_REQUEST, "DRY_RUN_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn jobs_list_handler(
    State(state): State<AppState>,
    Query(query): Query<JobListQuery>,
) -> Response {
    let limit = query.limit.unwrap_or(100).clamp(1, 500);
    let jobs = Arc::clone(&state.jobs);
    match tokio::task::spawn_blocking(move || jobs.list_jobs(limit)).await {
        Ok(Ok(items)) => (StatusCode::OK, Json(json!({ "items": items }))).into_response(),
        Ok(Err(err)) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "JOB_LIST_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn jobs_poll_handler(State(state): State<AppState>) -> Response {
    let jobs = Arc::clone(&state.jobs);
    match tokio::task::spawn_blocking(move || {
        let changed = jobs.poll_active_jobs_once()?;
        let items = jobs.list_jobs(100)?;
        Ok::<_, anyhow::Error>((changed, items))
    })
    .await
    {
        Ok(Ok((changed, items))) => {
            (StatusCode::OK, Json(json!({ "changed": changed, "items": items }))).into_response()
        }
        Ok(Err(err)) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "JOB_POLL_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn jobs_get_handler(
    State(state): State<AppState>,
    AxumPath(id): AxumPath<String>,
) -> Response {
    let jobs = Arc::clone(&state.jobs);
    match tokio::task::spawn_blocking(move || jobs.get_job(&id)).await {
        Ok(Ok(Some(job))) => (StatusCode::OK, Json(json!({ "job": job }))).into_response(),
        Ok(Ok(None)) => error_response(StatusCode::NOT_FOUND, "JOB_NOT_FOUND", "作业不存在".into()),
        Ok(Err(err)) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "JOB_GET_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn jobs_logs_handler(
    State(state): State<AppState>,
    AxumPath(id): AxumPath<String>,
    Query(query): Query<JobLogQuery>,
) -> Response {
    let stream = query.stream.unwrap_or_else(|| "stdout".to_string());
    let max_bytes = query.max_bytes.unwrap_or(65536);
    let jobs = Arc::clone(&state.jobs);
    match tokio::task::spawn_blocking(move || jobs.read_job_log(&id, &stream, max_bytes)).await {
        Ok(Ok(chunk)) => (StatusCode::OK, Json(chunk)).into_response(),
        Ok(Err(err)) => error_response(StatusCode::BAD_REQUEST, "JOB_LOG_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn jobs_progress_handler(
    State(state): State<AppState>,
    AxumPath(id): AxumPath<String>,
) -> Response {
    let jobs = Arc::clone(&state.jobs);
    match tokio::task::spawn_blocking(move || {
        let job = jobs
            .get_job(&id)?
            .ok_or_else(|| anyhow::anyhow!("作业不存在: {id}"))?;
        Ok::<_, anyhow::Error>(inspect_job_progress(&job))
    })
    .await
    {
        Ok(Ok(snapshot)) => (StatusCode::OK, Json(snapshot)).into_response(),
        Ok(Err(err)) => error_response(StatusCode::NOT_FOUND, "JOB_PROGRESS_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn jobs_report_handler(
    State(state): State<AppState>,
    AxumPath(id): AxumPath<String>,
    Query(query): Query<JobReportQuery>,
) -> Response {
    let jobs = Arc::clone(&state.jobs);
    let report_id = query.id;
    match tokio::task::spawn_blocking(move || {
        let job = jobs
            .get_job(&id)?
            .ok_or_else(|| anyhow::anyhow!("作业不存在: {id}"))?;
        render_job_report_html(&job, report_id.as_deref())
    })
    .await
    {
        Ok(Ok(html)) => (
            StatusCode::OK,
            [(header::CONTENT_TYPE, "text/html; charset=utf-8")],
            Html(html),
        )
            .into_response(),
        Ok(Err(err)) => error_response(StatusCode::NOT_FOUND, "JOB_REPORT_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn jobs_cancel_handler(
    State(state): State<AppState>,
    AxumPath(id): AxumPath<String>,
) -> Response {
    let jobs = Arc::clone(&state.jobs);
    match tokio::task::spawn_blocking(move || jobs.cancel_job(&id)).await {
        Ok(Ok(job)) => (StatusCode::OK, Json(json!({ "job": job }))).into_response(),
        Ok(Err(err)) => error_response(StatusCode::BAD_REQUEST, "JOB_CANCEL_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn env_status_handler(State(state): State<AppState>) -> Response {
    let srv = state.server_root.clone();
    let cgat_home = state.cgat_home.clone();
    match tokio::task::spawn_blocking(move || {
        probe_managed_environment(srv.as_deref(), Some(&cgat_home), "cgat-server")
    })
    .await
    {
        Ok(status) => (StatusCode::OK, Json(status)).into_response(),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "ENV_PROBE_ERROR", err.to_string()),
    }
}

async fn env_action_handler(
    State(state): State<AppState>,
    Json(req): Json<EnvActionRequest>,
) -> Response {
    let jobs = Arc::clone(&state.jobs);
    let srv = state.server_root.clone();
    let cgat_home = state.cgat_home.clone();
    match tokio::task::spawn_blocking(move || {
        submit_environment_action(&jobs, srv.as_deref(), &cgat_home, &req)
    })
    .await
    {
        Ok(Ok(job)) => (StatusCode::OK, Json(json!({ "job": job }))).into_response(),
        Ok(Err(err)) => error_response(StatusCode::BAD_REQUEST, "ENV_ACTION_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn pipeline_preview_handler(
    State(state): State<AppState>,
    Json(req): Json<RawPipelineRequest>,
) -> Response {
    let jobs = Arc::clone(&state.jobs);
    let srv = state.server_root.clone();
    let ws = state.workspace_root.clone();
    let raw = state.raw_data_root.clone();
    match tokio::task::spawn_blocking(move || preview_pipeline(&req, srv.as_deref(), &ws, &raw, &jobs)).await {
        Ok(Ok(preview)) => (StatusCode::OK, Json(preview)).into_response(),
        Ok(Err(err)) => error_response(StatusCode::BAD_REQUEST, "PIPELINE_PREVIEW_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn pipeline_submit_handler(
    State(state): State<AppState>,
    Json(req): Json<RawPipelineRequest>,
) -> Response {
    let jobs = Arc::clone(&state.jobs);
    let srv = state.server_root.clone();
    let ws = state.workspace_root.clone();
    let raw = state.raw_data_root.clone();
    match tokio::task::spawn_blocking(move || submit_pipeline(&req, srv.as_deref(), &ws, &raw, &jobs)).await {
        Ok(Ok(job)) => (StatusCode::OK, Json(json!({ "job": job }))).into_response(),
        Ok(Err(err)) => error_response(StatusCode::BAD_REQUEST, "PIPELINE_SUBMIT_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn manual_refinement_submit_handler(
    State(state): State<AppState>,
    Json(req): Json<SubmitManualRefinementRequest>,
) -> Response {
    match submit_manual_refinement_job(
        req,
        state.server_root.as_deref(),
        &state.jobs,
        &state.write_locks,
    )
    .await
    {
        Ok(res) => (StatusCode::OK, Json(res)).into_response(),
        Err(err) => {
            let msg = format!("{err:#}");
            let code = if msg.contains("SERVER_WORKSPACE_NOT_LINKED") {
                "SERVER_WORKSPACE_NOT_LINKED"
            } else {
                "MANUAL_REFINEMENT_SUBMIT_ERROR"
            };
            error_response(StatusCode::BAD_REQUEST, code, msg)
        }
    }
}

async fn manual_refinement_import_handler(
    State(state): State<AppState>,
    AxumPath(id): AxumPath<String>,
) -> Response {
    let jobs = Arc::clone(&state.jobs);
    let write_locks = state.write_locks.clone();
    let ws_key = jobs
        .get_job(&id)
        .ok()
        .flatten()
        .and_then(|j| j.project_workspace_root);
    let _ws_guard = if let Some(ref key) = ws_key {
        let mutex = write_locks.lock_for(key);
        Some(mutex.lock_owned().await)
    } else {
        None
    };
    match tokio::task::spawn_blocking(move || jobs.import_manual_refinement_from_job(&id)).await {
        Ok(Ok((job, outcome))) => (
            StatusCode::OK,
            Json(json!({ "job": job, "outcome": outcome })),
        )
            .into_response(),
        Ok(Err(err)) => error_response(
            StatusCode::BAD_REQUEST,
            "MANUAL_REFINEMENT_IMPORT_ERROR",
            format!("{err:#}"),
        ),
        Err(err) => error_response(
            StatusCode::INTERNAL_SERVER_ERROR,
            "RUNTIME_ERROR",
            err.to_string(),
        ),
    }
}

async fn links_get_handler(
    State(state): State<AppState>,
    Query(query): Query<LinkLookupQuery>,
) -> Response {
    let jobs = Arc::clone(&state.jobs);
    match tokio::task::spawn_blocking(move || {
        if let Some(ws) = query.workspace_root.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
            Ok::<Value, anyhow::Error>(json!({ "link": jobs.get_linked_server_workspace(ws)? }))
        } else {
            Ok(json!({ "items": jobs.list_linked_server_workspaces()? }))
        }
    })
    .await
    {
        Ok(Ok(val)) => (StatusCode::OK, Json(val)).into_response(),
        Ok(Err(err)) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "LINK_READ_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn links_upsert_handler(
    State(state): State<AppState>,
    Json(req): Json<LinkWorkspaceRequest>,
) -> Response {
    let jobs = Arc::clone(&state.jobs);
    let default_srv = state.server_root.as_ref().map(|p| p.to_string_lossy().into_owned());
    match tokio::task::spawn_blocking(move || {
        jobs.link_server_workspace(
            req.workspace_root.trim(),
            req.server_workspace_root.trim(),
            req.server_root.as_deref().or(default_srv.as_deref()),
            req.source_kind.as_deref().unwrap_or("extracted"),
        )
    })
    .await
    {
        Ok(Ok(link)) => (StatusCode::OK, Json(json!({ "link": link }))).into_response(),
        Ok(Err(err)) => error_response(StatusCode::BAD_REQUEST, "LINK_WRITE_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct DeleteProjectQuery {
    #[serde(default)]
    delete_files: bool,
}

#[derive(Debug, Deserialize, Default)]
#[serde(rename_all = "camelCase")]
struct ProjectPreviewRequest {
    #[serde(default)]
    job_config: Option<ProjectJobConfig>,
    #[serde(default)]
    confirm_move: bool,
}

async fn projects_list_handler(State(state): State<AppState>) -> Response {
    let projects = state.projects.clone();
    let jobs = Arc::clone(&state.jobs);
    match tokio::task::spawn_blocking(move || projects.snapshot(&jobs)).await {
        Ok(Ok(snap)) => (StatusCode::OK, Json(snap)).into_response(),
        Ok(Err(err)) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "PROJECTS_LIST_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn projects_create_handler(
    State(state): State<AppState>,
    Json(req): Json<CreateProjectRequest>,
) -> Response {
    let projects = state.projects.clone();
    match tokio::task::spawn_blocking(move || projects.create_project(req)).await {
        Ok(Ok(project)) => (StatusCode::OK, Json(json!({ "project": project }))).into_response(),
        Ok(Err(err)) => error_response(StatusCode::BAD_REQUEST, "PROJECT_CREATE_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn projects_update_handler(
    State(state): State<AppState>,
    AxumPath(id): AxumPath<String>,
    Json(req): Json<UpdateProjectRequest>,
) -> Response {
    let projects = state.projects.clone();
    match tokio::task::spawn_blocking(move || projects.update_project(&id, req)).await {
        Ok(Ok(project)) => (StatusCode::OK, Json(json!({ "project": project }))).into_response(),
        Ok(Err(err)) => error_response(StatusCode::BAD_REQUEST, "PROJECT_UPDATE_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn projects_delete_handler(
    State(state): State<AppState>,
    AxumPath(id): AxumPath<String>,
    Query(query): Query<DeleteProjectQuery>,
) -> Response {
    let projects = state.projects.clone();
    match tokio::task::spawn_blocking(move || projects.delete_project(&id, query.delete_files)).await {
        Ok(Ok(())) => (StatusCode::OK, Json(json!({ "ok": true }))).into_response(),
        Ok(Err(err)) => error_response(StatusCode::BAD_REQUEST, "PROJECT_DELETE_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn projects_preview_handler(
    State(state): State<AppState>,
    AxumPath(id): AxumPath<String>,
    Json(req): Json<ProjectPreviewRequest>,
) -> Response {
    let projects = state.projects.clone();
    let jobs = Arc::clone(&state.jobs);
    let srv = state.server_root.clone();
    let ws = state.workspace_root.clone();
    let raw = state.raw_data_root.clone();
    match tokio::task::spawn_blocking(move || {
        preview_project_job(
            &projects,
            &id,
            req.job_config,
            req.confirm_move,
            srv.as_deref(),
            &ws,
            &raw,
            &jobs,
        )
    })
    .await
    {
        Ok(Ok(preview)) => (StatusCode::OK, Json(preview)).into_response(),
        Ok(Err(err)) => error_response(StatusCode::BAD_REQUEST, "PROJECT_PREVIEW_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn projects_submit_handler(
    State(state): State<AppState>,
    AxumPath(id): AxumPath<String>,
    Json(req): Json<ProjectSubmitRequest>,
) -> Response {
    let projects = state.projects.clone();
    let jobs = Arc::clone(&state.jobs);
    let srv = state.server_root.clone();
    let ws = state.workspace_root.clone();
    let raw = state.raw_data_root.clone();
    match tokio::task::spawn_blocking(move || {
        submit_project_job(&projects, &id, &req, srv.as_deref(), &ws, &raw, &jobs)
    })
    .await
    {
        Ok(Ok((project, job))) => {
            (StatusCode::OK, Json(json!({ "project": project, "job": job }))).into_response()
        }
        Ok(Err(err)) => error_response(StatusCode::BAD_REQUEST, "PROJECT_SUBMIT_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn project_groups_upsert_handler(
    State(state): State<AppState>,
    Json(req): Json<UpsertGroupRequest>,
) -> Response {
    let projects = state.projects.clone();
    match tokio::task::spawn_blocking(move || projects.upsert_group(req)).await {
        Ok(Ok(group)) => (StatusCode::OK, Json(json!({ "group": group }))).into_response(),
        Ok(Err(err)) => error_response(StatusCode::BAD_REQUEST, "GROUP_SAVE_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn project_groups_delete_handler(
    State(state): State<AppState>,
    AxumPath(id): AxumPath<String>,
) -> Response {
    let projects = state.projects.clone();
    match tokio::task::spawn_blocking(move || projects.delete_group(&id)).await {
        Ok(Ok(())) => (StatusCode::OK, Json(json!({ "ok": true }))).into_response(),
        Ok(Err(err)) => error_response(StatusCode::BAD_REQUEST, "GROUP_DELETE_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

#[derive(Debug, Deserialize, Default)]
#[serde(rename_all = "camelCase")]
struct SelfUpdateStatusQuery {
    #[serde(default)]
    force: bool,
}

async fn self_update_status_handler(
    State(state): State<AppState>,
    Query(query): Query<SelfUpdateStatusQuery>,
) -> Response {
    if !query.force
        && let Ok(guard) = state.latest_update.lock()
        && let Some(cached) = guard.clone()
    {
        return (StatusCode::OK, Json(cached)).into_response();
    }
    let version = state.version.clone();
    let cache = Arc::clone(&state.latest_update);
    let event_tx = state.event_tx.clone();
    match tokio::task::spawn_blocking(move || check_self_update(&version)).await {
        Ok(status) => {
            if let Ok(mut guard) = cache.lock() {
                *guard = Some(status.clone());
            }
            if status.has_update
                && let Ok(payload) = serde_json::to_value(&status)
            {
                let _ = event_tx.send(("gpm-hpc://self-update-available".to_string(), payload));
            }
            (StatusCode::OK, Json(status)).into_response()
        }
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "SELF_UPDATE_ERROR", err.to_string()),
    }
}

async fn self_update_apply_handler(
    State(state): State<AppState>,
    Json(req): Json<SelfUpdateApplyRequest>,
) -> Response {
    let jobs = Arc::clone(&state.jobs);
    let cgat_home = state.cgat_home.clone();
    match tokio::task::spawn_blocking(move || submit_self_update_job(&jobs, &cgat_home, &req)).await {
        Ok(Ok(job)) => (StatusCode::OK, Json(json!({ "job": job }))).into_response(),
        Ok(Err(err)) => error_response(StatusCode::BAD_REQUEST, "SELF_UPDATE_ERROR", format!("{err:#}")),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "RUNTIME_ERROR", err.to_string()),
    }
}

async fn projects_report_handler(
    State(state): State<AppState>,
    AxumPath(id): AxumPath<String>,
) -> Response {
    let Ok(Some(project)) = state.projects.get_project(&id) else {
        return error_response(StatusCode::NOT_FOUND, "NOT_FOUND", "项目不存在".into());
    };
    let report_path = PathBuf::from(&project.run_dir)
        .join("06_report")
        .join("report.html");
    if !report_path.is_file() {
        return error_response(StatusCode::NOT_FOUND, "REPORT_NOT_FOUND", "尚未生成 06_report/report.html".into());
    }
    match fs::read_to_string(&report_path) {
        Ok(html) => (StatusCode::OK, [(header::CACHE_CONTROL, "no-store")], Html(html)).into_response(),
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "REPORT_READ_ERROR", err.to_string()),
    }
}

async fn index_handler(State(state): State<AppState>) -> Response {
    let runtime_bootstrap = json!({
        "mode": "hpc-web",
        "version": state.version,
        "cgatHome": state.cgat_home.to_string_lossy(),
        "workspaceRoot": state.workspace_root.to_string_lossy(),
        "rawDataRoot": state.raw_data_root.to_string_lossy(),
        "serverRoot": state.server_root.as_ref().map(|p| p.to_string_lossy().into_owned()),
    });
    let inject = format!(
        "<script>window.__GPM_WEB_RUNTIME__ = {};</script>",
        runtime_bootstrap
    );

    if let Some(ref static_dir) = state.static_dir {
        let index_path = static_dir.join("index.html");
        if let Ok(html) = fs::read_to_string(&index_path) {
            let patched = if html.contains("</head>") {
                html.replacen("</head>", &format!("{inject}\n</head>"), 1)
            } else {
                format!("{inject}\n{html}")
            };
            return (
                StatusCode::OK,
                [(header::CACHE_CONTROL, "no-store")],
                Html(patched),
            )
                .into_response();
        }
    }

    (
        StatusCode::OK,
        Html(format!(
            "<!doctype html><html><head><meta charset='utf-8'><title>GPM 2.0 HPC Web</title>{inject}</head><body><h2>GPM 2.0 HPC Web Daemon 已运行</h2><p>未指定前端静态资源目录（--static-dir），请指向已构建的 frontend/dist 目录，或直接调用 /api/* 接口。</p></body></html>"
        )),
    )
        .into_response()
}

fn error_response(status: StatusCode, code: &str, message: String) -> Response {
    (status, Json(json!({ "code": code, "message": message }))).into_response()
}
