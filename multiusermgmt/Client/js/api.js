// API client. The access token lives only in memory; the refresh token is an HttpOnly cookie
// the browser sends to api/auth (relative: the app may live under a path prefix), so a page reload or SSO return signs in again via refresh().

let accessToken = null;
let currentUser = null;
let refreshing = null;
const signedOutListeners = new Set();
const FETCH_HEADER = { 'X-Requested-With': 'fetch' };

export class ApiError extends Error {
  constructor(status, code, message, fields = []) {
    super(message);
    this.status = status;
    this.code = code;
    this.fields = fields;  // the request fields that were refused (422)
  }
}

export const session = {
  get user() { return currentUser; },
  get signedIn() { return accessToken !== null; },
};

export function onSignedOut(listener) {
  signedOutListeners.add(listener);
}

function accept(body) {
  accessToken = body.access_token;
  currentUser = body.user;
  return body;
}

function forget() {
  accessToken = null;
  currentUser = null;
}

async function toError(response) {
  let detail = null;
  try {
    detail = (await response.json()).detail;
  } catch {
    // Not JSON (a proxy error page): fall back to the status code.
  }
  const message = typeof detail?.message === 'string' ? detail.message : `请求失败（HTTP ${response.status}）`;
  return new ApiError(response.status, detail?.code ?? 'http_error', message,
    Array.isArray(detail?.fields) ? detail.fields : []);
}

export function refreshSession() {
  if (refreshing) return refreshing;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 10000);
  refreshing = fetch('api/auth/refresh', {
    method: 'POST', credentials: 'same-origin', headers: FETCH_HEADER, signal: controller.signal,
  })
    .then(async (response) => {
      if (response.status === 401) {
        forget();
        return false;
      }
      if (!response.ok) throw await toError(response);
      accept(await response.json());
      return true;
    })
    .catch((error) => {
      if (controller.signal.aborted) throw new ApiError(0, 'refresh_timeout', '登录状态检查超时，请检查网络后重试。');
      throw error;
    })
    .finally(() => {
      clearTimeout(timeout);
      refreshing = null;
    });
  return refreshing;
}

function upload(path, headers, body, signal, progress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', path);
    for (const [name, value] of Object.entries(headers)) xhr.setRequestHeader(name, value);
    xhr.upload.onprogress = e => { if (e.lengthComputable) progress(Math.round(e.loaded * 100 / e.total)); };
    xhr.onload = () => resolve(new Response(xhr.responseText, { status: xhr.status }));
    xhr.onerror = () => reject(new Error('上传失败，请检查网络'));
    xhr.onabort = () => reject(new DOMException('已取消', 'AbortError'));
    signal?.throwIfAborted();
    signal?.addEventListener('abort', () => xhr.abort(), { once: true });
    xhr.send(body);
  });
}

async function send(path, { method = 'GET', body, signal, progress } = {}, retry = true) {
  const headers = {};
  if (body !== undefined && !progress) headers['Content-Type'] = 'application/json';
  if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
  const response = progress ? await upload(path, headers, body, signal, progress) : await fetch(path, {
    method, headers, signal, credentials: 'same-origin',
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  // Only a rejected session signs the user out; a temporary network error does not.
  if (response.status === 401 && retry && accessToken !== null) {
    if (await refreshSession()) return send(path, { method, body, signal, progress }, false);
    forget();
    signedOutListeners.forEach((listener) => listener());
  }
  return response;
}

export async function api(path, options) {
  const response = await send(path, options);
  if (!response.ok) throw await toError(response);
  if (options?.download) return response.blob();
  return response.status === 204 ? null : response.json();
}

// POST that answers with NDJSON; calls onEvent for every line as it arrives.
export async function streamApi(path, body, onEvent, signal) {
  const response = await send(path, { method: 'POST', body, signal });
  if (!response.ok) throw await toError(response);
  await readLines(response, onEvent);
}

// Empty lines are keep-alives.
async function readLines(response, onEvent) {
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = '';
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += value;
    let newline;
    while ((newline = buffer.indexOf('\n')) >= 0) {
      const line = buffer.slice(0, newline).trim();
      buffer = buffer.slice(newline + 1);
      if (line) onEvent(JSON.parse(line));
    }
  }
  if (buffer.trim()) onEvent(JSON.parse(buffer));
}

export const auth = {
  providers: () => api('api/auth/providers'),
  register: (email, password, displayName) =>
    api('api/auth/register', { method: 'POST', body: { email, password, display_name: displayName || null } }),
  resendCode: (email) => api('api/auth/resend-code', { method: 'POST', body: { email } }),
  async verifyEmail(email, code, password) {
    return accept(await api('api/auth/verify-email', { method: 'POST', body: { email, code, password } }));
  },
  async login(email, password) {
    return accept(await api('api/auth/login', { method: 'POST', body: { email, password } }));
  },
  async logout() {
    try {
      await fetch('api/auth/logout', { method: 'POST', credentials: 'same-origin', headers: FETCH_HEADER });
    } finally {
      forget();
    }
  },
};
