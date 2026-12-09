const eventListeners = new Map();
let sharedSocket = null;
let reconnectTimer = null;
let reconnectAttempt = 0;

export function getHpcWebBootstrap() {
  return globalThis.window?.__GPM_WEB_RUNTIME__ || null;
}

export function isHpcWebRuntime() {
  return getHpcWebBootstrap()?.mode === "hpc-web";
}

async function requestJson(url, options = {}) {
  const response = await fetch(url, {
    credentials: "same-origin",
    headers: {
      "content-type": "application/json",
      ...(options.headers || {}),
    },
    ...options,
  });
  let body = null;
  const text = await response.text();
  if (text) {
    try {
      body = JSON.parse(text);
    } catch {
      body = { message: text };
    }
  }
  if (!response.ok) {
    const err = new Error(body?.message || body?.error || `HTTP ${response.status}`);
    err.code = body?.code || (response.status === 401 ? "UNAUTHORIZED" : "HTTP_ERROR");
    err.operation = body?.operation || url;
    err.data = body?.data ?? null;
    err.status = response.status;
    throw err;
  }
  return body;
}

export async function hpcRpcInvoke(command, args = {}) {
  return requestJson(`/api/rpc/${encodeURIComponent(command)}`, {
    method: "POST",
    body: JSON.stringify(args ?? {}),
  });
}

function ensureWebSocket() {
  if (!isHpcWebRuntime() || typeof globalThis.WebSocket !== "function") {
    return;
  }
  if (sharedSocket && (sharedSocket.readyState === WebSocket.OPEN || sharedSocket.readyState === WebSocket.CONNECTING)) {
    return;
  }
  const loc = globalThis.window?.location;
  if (!loc) return;
  const proto = loc.protocol === "https:" ? "wss:" : "ws:";
  const wsUrl = `${proto}//${loc.host}/api/events`;
  try {
    const ws = new WebSocket(wsUrl);
    sharedSocket = ws;
    ws.addEventListener("open", () => {
      reconnectAttempt = 0;
    });
    ws.addEventListener("message", (evt) => {
      try {
        const parsed = JSON.parse(evt.data);
        const name = parsed?.event;
        const handlers = eventListeners.get(name);
        if (handlers) {
          for (const fn of Array.from(handlers)) {
            try {
              fn({ event: name, payload: parsed?.payload });
            } catch {
              // Isolate listener errors
            }
          }
        }
      } catch {
        // Ignore malformed event frame
      }
    });
    ws.addEventListener("close", () => {
      if (sharedSocket === ws) {
        sharedSocket = null;
      }
      if (eventListeners.size > 0 && !reconnectTimer) {
        const delay = Math.min(1000 * 2 ** reconnectAttempt, 15000);
        reconnectAttempt += 1;
        reconnectTimer = setTimeout(() => {
          reconnectTimer = null;
          ensureWebSocket();
        }, delay);
      }
    });
  } catch {
    // Ignore websocket construction error in non-browser contexts
  }
}

export async function hpcSubscribeEvent(eventName, handler) {
  if (typeof handler !== "function") {
    return () => {};
  }
  let set = eventListeners.get(eventName);
  if (!set) {
    set = new Set();
    eventListeners.set(eventName, set);
  }
  set.add(handler);
  ensureWebSocket();
  return () => {
    const current = eventListeners.get(eventName);
    if (current) {
      current.delete(handler);
      if (current.size === 0) {
        eventListeners.delete(eventName);
      }
    }
  };
}

export function fetchHpcCapabilities() {
  return requestJson("/api/runtime/capabilities", { method: "GET" });
}

export function listServerFs(payload = {}) {
  return requestJson("/api/fs/list", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function inspectServerWorkspace(path) {
  return requestJson("/api/fs/inspect-workspace", {
    method: "POST",
    body: JSON.stringify({ path }),
  });
}

export function detectSchedulers() {
  return requestJson("/api/scheduler/detect", { method: "GET" });
}

export function redetectSchedulers() {
  return requestJson("/api/scheduler/redetect", { method: "POST", body: "{}" });
}

export function listSchedulerProfiles() {
  return requestJson("/api/scheduler/profiles", { method: "GET" });
}

export function saveSchedulerProfile(profile) {
  return requestJson("/api/scheduler/profiles", {
    method: "POST",
    body: JSON.stringify(profile),
  });
}

export function deleteSchedulerProfile(profileId) {
  return requestJson(`/api/scheduler/profiles/${encodeURIComponent(profileId)}`, {
    method: "DELETE",
  });
}

export function runSchedulerDryRun(profileId = "") {
  return requestJson("/api/scheduler/dry-run", {
    method: "POST",
    body: JSON.stringify({ profileId: profileId || null }),
  });
}

export function listHpcJobs(limit = 100) {
  return requestJson(`/api/jobs?limit=${encodeURIComponent(String(limit))}`, {
    method: "GET",
  });
}

export function pollHpcJobs() {
  return requestJson("/api/jobs/poll", { method: "POST", body: "{}" });
}

export function getHpcJob(jobId) {
  return requestJson(`/api/jobs/${encodeURIComponent(jobId)}`, { method: "GET" });
}

export function readHpcJobLog(jobId, stream = "stdout", maxBytes = 65536) {
  return requestJson(
    `/api/jobs/${encodeURIComponent(jobId)}/logs?stream=${encodeURIComponent(stream)}&maxBytes=${encodeURIComponent(String(maxBytes))}`,
    { method: "GET" },
  );
}

export function cancelHpcJob(jobId) {
  return requestJson(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, {
    method: "POST",
    body: "{}",
  });
}

export function linkServerWorkspace(payload) {
  return requestJson("/api/links", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function getLinkedServerWorkspaces(workspaceRoot = "") {
  const qs = workspaceRoot ? `?workspaceRoot=${encodeURIComponent(workspaceRoot)}` : "";
  return requestJson(`/api/links${qs}`, { method: "GET" });
}

export function fetchManagedEnvStatus() {
  return requestJson("/api/env/status", { method: "GET" });
}

export function runManagedEnvAction(payload) {
  return requestJson("/api/env/action", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function previewRawPipeline(payload) {
  return requestJson("/api/pipeline/preview", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function submitRawPipeline(payload) {
  return requestJson("/api/pipeline/submit", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function submitManualRefinementClusterJob(payload) {
  return requestJson("/api/manual-refinement/submit", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function importManualRefinementFromJob(jobId) {
  return requestJson(`/api/manual-refinement/import-from-job/${encodeURIComponent(jobId)}`, {
    method: "POST",
    body: "{}",
  });
}

export function fetchHpcJobProgress(jobId) {
  return requestJson(`/api/jobs/${encodeURIComponent(jobId)}/progress`, {
    method: "GET",
  });
}

export function buildJobReportUrl(jobId, reportId = "") {
  const base = `/api/jobs/${encodeURIComponent(jobId)}/report`;
  return reportId ? `${base}?id=${encodeURIComponent(reportId)}` : base;
}

export function fetchHpcProjects() {
  return requestJson("/api/projects", { method: "GET" });
}

export function createHpcProject(payload) {
  return requestJson("/api/projects", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function updateHpcProject(projectId, payload) {
  return requestJson(`/api/projects/${encodeURIComponent(projectId)}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

export function deleteHpcProject(projectId, deleteFiles = false) {
  return requestJson(
    `/api/projects/${encodeURIComponent(projectId)}?deleteFiles=${deleteFiles ? "true" : "false"}`,
    { method: "DELETE" },
  );
}

export function previewHpcProjectJob(projectId, payload = {}) {
  return requestJson(`/api/projects/${encodeURIComponent(projectId)}/preview`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function submitHpcProjectJob(projectId, payload = {}) {
  return requestJson(`/api/projects/${encodeURIComponent(projectId)}/submit`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function buildProjectReportUrl(projectId) {
  return `/api/projects/${encodeURIComponent(projectId)}/report`;
}

export function saveHpcProjectGroup(payload) {
  return requestJson("/api/project-groups", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function deleteHpcProjectGroup(groupId) {
  return requestJson(`/api/project-groups/${encodeURIComponent(groupId)}`, {
    method: "DELETE",
  });
}

export function fetchSelfUpdateStatus(force = false) {
  return requestJson(`/api/self-update/status${force ? "?force=1" : ""}`, {
    method: "GET",
  });
}

export function applySelfUpdate(payload = {}) {
  return requestJson("/api/self-update/apply", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}
