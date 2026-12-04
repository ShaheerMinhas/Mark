const TOKEN_KEY = "mark_token";
const USER_KEY = "mark_user";
const ADMIN_TOKEN_KEY = "mark_admin_token";
const ADMIN_USER_KEY = "mark_admin_user";
// Requests stay on this site's origin (/api/...). Netlify rewrites those to
// Railway at build time, and the Vite dev server proxies them locally.
// VITE_API_URL is only for that rewrite. Putting it on the browser request
// skips the proxy, and Railway rejects deploy-preview origins.
const API_BASE = "";
export const AUTH_EXPIRED_EVENT = "mark:auth-expired";
export const ADMIN_AUTH_EXPIRED_EVENT = "mark:admin-auth-expired";

export function getToken() {
  return readStoredToken(TOKEN_KEY);
}

export function setToken(token) {
  if (token) localStorage.setItem(TOKEN_KEY, token);
  else localStorage.removeItem(TOKEN_KEY);
}

export function clearSession() {
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(USER_KEY);
}

function readStoredToken(key) {
  const raw = localStorage.getItem(key);
  if (!raw) return null;
  let token = raw.trim();
  if (
    (token.startsWith('"') && token.endsWith('"')) ||
    (token.startsWith("'") && token.endsWith("'"))
  ) {
    try {
      token = JSON.parse(token);
    } catch {
      token = token.slice(1, -1);
    }
  }
  if (typeof token !== "string") return null;
  token = token.trim();
  if (token.toLowerCase().startsWith("bearer ")) token = token.slice(7).trim();
  return token || null;
}

export function getAdminToken() {
  return readStoredToken(ADMIN_TOKEN_KEY);
}

export function setAdminToken(token) {
  if (token) localStorage.setItem(ADMIN_TOKEN_KEY, token);
  else localStorage.removeItem(ADMIN_TOKEN_KEY);
}

export function clearAdminSession() {
  localStorage.removeItem(ADMIN_TOKEN_KEY);
  localStorage.removeItem(ADMIN_USER_KEY);
}

function apiUrl(path) {
  return `${API_BASE}${path}`;
}

function errorMessage(data, status) {
  let msg = `Server error (${status})`;
  if (data && typeof data === "object") {
    if (Array.isArray(data.detail)) {
      msg = data.detail.map((d) => d.msg || String(d)).join(". ");
    } else if (data.detail) {
      msg = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
    } else if (data.message) {
      msg = data.message;
    }
  }
  return msg;
}

function isAuthFailure(status, message, path) {
  if (status !== 401) return false;
  if (String(path).includes("/api/auth/login") || String(path).includes("/api/auth/admin/login")) return false;
  return /invalid token|not authenticated|user not found|session expired|session required/i.test(message);
}

function expireSession() {
  clearSession();
  window.dispatchEvent(new Event(AUTH_EXPIRED_EVENT));
}

function unreachableError(err) {
  const raw = String(err?.message || "");
  if (
    err instanceof TypeError ||
    /networkerror|failed to fetch|load failed|network request failed|fetch resource/i.test(raw)
  ) {
    return new Error("Could not reach Mark. Check your connection and try again.");
  }
  return err instanceof Error ? err : new Error(raw || "Could not reach Mark. Check your connection and try again.");
}

async function request(path, opts, token, onUnauthorized) {
  const headers = { ...(opts.headers || {}) };
  if (token) headers.Authorization = `Bearer ${token}`;

  let body = opts.body;
  if (body && typeof body === "object" && !(body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }

  let res;
  try {
    res = await fetch(apiUrl(path), { ...opts, headers, body });
  } catch (err) {
    throw unreachableError(err);
  }
  const isJson = res.headers.get("content-type")?.includes("json");
  const data = isJson ? await res.json() : await res.text();

  if (!res.ok) {
    const msg = errorMessage(data, res.status);
    if (isAuthFailure(res.status, msg, path)) {
      onUnauthorized();
      throw new Error("Your session expired. Please sign in again.");
    }
    throw new Error(msg);
  }

  return data;
}

export async function api(path, opts = {}) {
  return request(path, opts, getToken(), expireSession);
}

export async function adminApi(path, opts = {}) {
  return request(path, opts, getAdminToken(), () => {
    clearAdminSession();
    window.dispatchEvent(new Event(ADMIN_AUTH_EXPIRED_EVENT));
  });
}

export async function downloadExport(searchId, format) {
  const token = getToken();
  let res;
  try {
    res = await fetch(apiUrl(`/api/searches/${searchId}/export?format=${format}`), {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    });
  } catch (err) {
    throw unreachableError(err);
  }
  if (res.status === 401) {
    expireSession();
    throw new Error("Your session expired. Please sign in again.");
  }
  if (!res.ok) throw new Error(`Export failed (${res.status})`);
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `mark-leads-${searchId}.${format}`;
  a.click();
  URL.revokeObjectURL(url);
}
