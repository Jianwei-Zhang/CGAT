use std::collections::HashSet;
use std::net::IpAddr;
use std::sync::{Arc, Mutex};

use anyhow::{Result, bail};
use axum::{
    extract::{Query, Request, State},
    http::{HeaderMap, HeaderValue, StatusCode, header},
    middleware::Next,
    response::{IntoResponse, Redirect, Response},
};
use serde::{Deserialize, Serialize};

pub const SESSION_COOKIE_NAME: &str = "gpm_web_session";

#[derive(Clone)]
pub struct AuthManager {
    inner: Arc<AuthInner>,
}

struct AuthInner {
    bootstrap_token: String,
    api_token: String,
    sessions: Mutex<HashSet<String>>,
    disabled: bool,
}

#[derive(Debug, Deserialize)]
pub struct AuthQuery {
    pub token: Option<String>,
    pub next: Option<String>,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct AuthStatusResponse {
    pub authenticated: bool,
    pub auth_disabled: bool,
}

impl AuthManager {
    pub fn new(explicit_token: Option<String>, disabled: bool) -> Self {
        let token = explicit_token
            .map(|t| t.trim().to_string())
            .filter(|t| !t.is_empty())
            .unwrap_or_else(generate_hex_token);
        Self {
            inner: Arc::new(AuthInner {
                bootstrap_token: token.clone(),
                api_token: token,
                sessions: Mutex::new(HashSet::new()),
                disabled,
            }),
        }
    }

    pub fn bootstrap_token(&self) -> &str {
        &self.inner.bootstrap_token
    }

    pub fn is_disabled(&self) -> bool {
        self.inner.disabled
    }

    pub fn verify_token(&self, candidate: &str) -> bool {
        if self.inner.disabled {
            return true;
        }
        constant_time_eq(candidate.as_bytes(), self.inner.api_token.as_bytes())
    }

    pub fn create_session(&self) -> String {
        let session_id = generate_hex_token();
        if let Ok(mut guard) = self.inner.sessions.lock() {
            guard.insert(session_id.clone());
        }
        session_id
    }

    pub fn verify_session(&self, session_id: &str) -> bool {
        if self.inner.disabled {
            return true;
        }
        let Ok(guard) = self.inner.sessions.lock() else {
            return false;
        };
        guard.contains(session_id)
    }

    pub fn is_authorized_headers(&self, headers: &HeaderMap, query_token: Option<&str>) -> bool {
        if self.inner.disabled {
            return true;
        }
        if let Some(token) = query_token
            && self.verify_token(token)
        {
            return true;
        }
        if let Some(auth_val) = headers.get(header::AUTHORIZATION).and_then(|v| v.to_str().ok())
            && let Some(bearer) = auth_val.strip_prefix("Bearer ").map(str::trim)
            && self.verify_token(bearer)
        {
            return true;
        }
        if let Some(token_hdr) = headers.get("x-gpm-token").and_then(|v| v.to_str().ok())
            && self.verify_token(token_hdr.trim())
        {
            return true;
        }
        if let Some(cookie) = extract_cookie(headers, SESSION_COOKIE_NAME)
            && self.verify_session(cookie)
        {
            return true;
        }
        false
    }
}

pub fn is_loopback_host(host: &str) -> bool {
    let trimmed = host.trim();
    if trimmed.eq_ignore_ascii_case("localhost") {
        return true;
    }
    matches!(trimmed.parse::<IpAddr>(), Ok(ip) if ip.is_loopback())
}

pub fn validate_bind_host(host: &str, allow_unsafe_bind: bool) -> Result<()> {
    if allow_unsafe_bind || is_loopback_host(host) {
        return Ok(());
    }
    let trimmed = host.trim();
    bail!(
        "Refusing to bind to non-loopback address '{trimmed}' without --allow-unsafe-bind. \
         Bind to 127.0.0.1 and use SSH port forwarding (ssh -N -L <port>:127.0.0.1:<port> <host>)."
    );
}

pub fn validate_bind_policy(host: &str, no_auth: bool) -> Result<()> {
    if is_loopback_host(host) {
        return Ok(());
    }
    if no_auth {
        bail!(
            "Refusing to bind non-loopback address '{}' with --no-auth. \
             Token authentication is mandatory for direct browser access.",
            host.trim()
        );
    }
    Ok(())
}

pub async fn auth_middleware(
    State(auth): State<AuthManager>,
    request: Request,
    next: Next,
) -> Response {
    let path = request.uri().path();
    // Health endpoint & token login endpoint stay accessible.
    if path == "/api/health" || path == "/api/auth/login" {
        return next.run(request).await;
    }

    let query_token = request.uri().query().and_then(|q| {
        q.split('&')
            .filter_map(|pair| pair.split_once('='))
            .find_map(|(k, v)| (k == "token").then_some(v))
    });

    // If visiting root with ?token=..., exchange for HttpOnly cookie and redirect to clean URL.
    if !path.starts_with("/api/")
        && let Some(token) = query_token
        && auth.verify_token(token)
    {
        let session = auth.create_session();
        let mut resp = Redirect::temporary(path).into_response();
        set_session_cookie(resp.headers_mut(), &session);
        return resp;
    }

    if auth.is_authorized_headers(request.headers(), query_token) {
        return next.run(request).await;
    }

    if path.starts_with("/api/") {
        return (
            StatusCode::UNAUTHORIZED,
            axum::Json(serde_json::json!({
                "code": "UNAUTHORIZED",
                "message": "Authentication required. Open the tokenized URL printed by gpm-web or pass Authorization: Bearer <token>."
            })),
        )
            .into_response();
    }

    // For browser navigation to non-API pages without session, serve a clean token entry page.
    (
        StatusCode::UNAUTHORIZED,
        [(header::CONTENT_TYPE, "text/html; charset=utf-8")],
        TOKEN_LOGIN_HTML,
    )
        .into_response()
}

pub async fn login_handler(
    State(auth): State<AuthManager>,
    Query(query): Query<AuthQuery>,
) -> Response {
    let Some(token) = query.token.as_deref() else {
        return (StatusCode::BAD_REQUEST, "missing token").into_response();
    };
    if !auth.verify_token(token) {
        return (StatusCode::UNAUTHORIZED, "invalid token").into_response();
    }
    let session = auth.create_session();
    let target = query
        .next
        .as_deref()
        .filter(|p| p.starts_with('/') && !p.starts_with("//"))
        .unwrap_or("/");
    let mut resp = Redirect::temporary(target).into_response();
    set_session_cookie(resp.headers_mut(), &session);
    resp
}

fn set_session_cookie(headers: &mut HeaderMap, session: &str) {
    let value = format!("{SESSION_COOKIE_NAME}={session}; Path=/; HttpOnly; SameSite=Strict");
    if let Ok(hv) = HeaderValue::from_str(&value) {
        headers.append(header::SET_COOKIE, hv);
    }
}

fn extract_cookie<'a>(headers: &'a HeaderMap, name: &str) -> Option<&'a str> {
    for raw in headers.get_all(header::COOKIE) {
        let Ok(text) = raw.to_str() else {
            continue;
        };
        for pair in text.split(';') {
            let Some((k, v)) = pair.trim().split_once('=') else {
                continue;
            };
            if k.trim() == name {
                return Some(v.trim());
            }
        }
    }
    None
}

pub fn generate_hex_token() -> String {
    let mut bytes = [0u8; 24];
    getrandom::fill(&mut bytes).expect("OS CSPRNG unavailable");
    let mut out = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        use std::fmt::Write;
        let _ = write!(&mut out, "{b:02x}");
    }
    out
}

fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for (x, y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

const TOKEN_LOGIN_HTML: &str = r#"<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>GPM 2.0 HPC Web — 登录验证</title>
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #e2e8f0; display: grid; place-items: center; min-height: 100vh; margin: 0; }
    .card { background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 28px 32px; width: min(460px, 92vw); box-shadow: 0 20px 50px rgba(0,0,0,.35); }
    h1 { font-size: 18px; margin: 0 0 8px; }
    p { font-size: 13px; color: #94a3b8; line-height: 1.5; margin: 0 0 18px; }
    input { width: 100%; box-sizing: border-box; padding: 10px 12px; border-radius: 8px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; font-family: ui-monospace, monospace; font-size: 13px; }
    button { margin-top: 12px; width: 100%; padding: 10px 14px; border-radius: 8px; border: none; background: #3b82f6; color: #fff; font-weight: 600; cursor: pointer; }
    button:hover { background: #2563eb; }
  </style>
</head>
<body>
  <form class="card" method="get" action="/api/auth/login">
    <h1>Genome Puzzle Master 2.0 (HPC Web)</h1>
    <p>请粘贴终端运行 <code>cgat</code> 时打印的访问令牌（Token），或直接打开终端提供的完整带 Token 链接。</p>
    <input type="password" name="token" placeholder="粘贴访问令牌 Token..." required autofocus />
    <input type="hidden" name="next" value="/" />
    <button type="submit">验证并进入工作台</button>
  </form>
</body>
</html>
"#;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_non_loopback_without_unsafe_flag() {
        assert!(validate_bind_host("127.0.0.1", false).is_ok());
        assert!(validate_bind_host("::1", false).is_ok());
        assert!(validate_bind_host("localhost", false).is_ok());
        assert!(validate_bind_host("0.0.0.0", false).is_err());
        assert!(validate_bind_host("192.168.1.10", false).is_err());
        assert!(validate_bind_host("0.0.0.0", true).is_ok());
    }

    #[test]
    fn bind_policy_allows_token_protected_lan_and_blocks_no_auth_lan() {
        assert!(validate_bind_policy("0.0.0.0", false).is_ok());
        assert!(validate_bind_policy("10.160.128.3", false).is_ok());
        assert!(validate_bind_policy("127.0.0.1", true).is_ok());
        assert!(validate_bind_policy("0.0.0.0", true).is_err());
    }

    #[test]
    fn token_and_session_verification_works() {
        let auth = AuthManager::new(Some("secret-token-123".into()), false);
        assert!(auth.verify_token("secret-token-123"));
        assert!(!auth.verify_token("wrong"));
        let session = auth.create_session();
        assert!(auth.verify_session(&session));
        assert!(!auth.verify_session("invalid"));
    }
}
