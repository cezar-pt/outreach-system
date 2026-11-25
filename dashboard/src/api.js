// Same-origin JSON client for the local dashboard API. The session cookie is HttpOnly; every
// change carries the CSRF token returned by /api/session. Errors keep the server's explanation.

let csrf = null;

export function setCsrf(value) {
  csrf = value;
}

export class ApiError extends Error {
  // kind: 'unreachable' (no answer from the dashboard process), 'session' (signed out or expired), 'server'
  // (an internal error without the usual explanation), 'refused' (the server explained why), 'timeout' (a read got
  // no answer in time) or 'aborted' (the page no longer needs the answer; never shown).
  constructor(status, message, hint, kind = 'refused') {
    super(message);
    this.status = status;
    this.hint = hint;
    this.kind = kind;
  }
}

const RESTART_HINT =
  'Check or restart it with the launcher: scripts\\outreach-control.ps1 -Action Status, -Action Start, then ' +
  '-Action Open (opens the private sign-in link). Restarting never resumes a paused campaign or the mailer.';

// Never retried automatically: a change (sending, requeueing, starting) may or may not have been applied when the
// connection broke, so the page says so and the operator checks the state before repeating it.
function unreachable(method) {
  return new ApiError(
    0,
    'The dashboard server did not answer: its process may have stopped or restarted, or the connection broke.',
    (method === 'GET' ? '' : 'This change was not retried automatically and may or may not have been applied; reload the page and check the state before repeating it. ') +
      RESTART_HINT,
    'unreachable',
  );
}

// How long a page waits for a read before it says so (reads normally answer within a second or two). Changes (POST,
// PUT, DELETE) are never timed out here: whether they were applied would be unknown.
export const READ_TIMEOUT_MS = 45000;

// The page to return to after signing in again (kept for this browser tab only).
export const AFTER_LOGIN = 'outreach.afterLogin';
let redirecting = false;

function timedOut() {
  return new ApiError(
    0,
    `The dashboard did not answer within ${READ_TIMEOUT_MS / 1000} s.`,
    'The page keeps the last data it loaded and tries again at its next refresh (or press Retry). If this repeats, ' +
      'the dashboard process may be stuck or stopped: ' + RESTART_HINT,
    'timeout',
  );
}

// signal: an AbortSignal of the caller (a page that was left or whose request was replaced); an aborted request
// rejects with kind 'aborted' and has no other effect (in particular it never redirects to the sign-in page).
async function request(method, path, body, { raw, contentType, signal } = {}) {
  const headers = {};
  if (method !== 'GET') {
    headers['X-CSRF-Token'] = csrf || '';
    headers['Content-Type'] = contentType || 'application/json';
  }
  const controller = new AbortController();
  let expired = false;
  const abort = () => controller.abort();
  if (signal) {
    if (signal.aborted) controller.abort();
    else signal.addEventListener('abort', abort, { once: true });
  }
  const timer = method === 'GET' ? setTimeout(() => { expired = true; controller.abort(); }, READ_TIMEOUT_MS) : null;
  const stopped = () => (expired ? timedOut() : new ApiError(0, 'Request cancelled.', null, 'aborted'));
  let response;
  let data = null;
  try {
    try {
      response = await fetch('/api' + path, {
        method,
        headers,
        credentials: 'same-origin',
        signal: controller.signal,
        body: raw !== undefined ? raw : body !== undefined ? JSON.stringify(body) : method === 'GET' ? undefined : '{}',
      });
    } catch {
      if (controller.signal.aborted) throw stopped();
      // The browser's own "Failed to fetch": no HTTP answer at all (server stopped, port closed, network error).
      throw unreachable(method);
    }
    try {
      data = await response.json();
    } catch {
      if (controller.signal.aborted) throw stopped();
      data = null;
    }
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener('abort', abort);
  }
  if (!response.ok) {
    if (response.status === 401) {
      if (path !== '/session' && window.location.pathname !== '/login' && !redirecting) {
        redirecting = true;
        try {
          sessionStorage.setItem(AFTER_LOGIN, window.location.pathname + window.location.search + window.location.hash);
        } catch {
          /* storage unavailable: sign-in returns to the overview */
        }
        window.location.assign('/login');
      }
      throw new ApiError(
        401,
        data?.error || 'Your dashboard session has ended (signed out, expired, or the dashboard restarted).',
        'Sign in again with the private sign-in link (the launcher’s Open button, or the link printed when the dashboard started).',
        'session',
      );
    }
    if (response.status >= 500 && !data?.error) {
      throw new ApiError(
        response.status,
        `The dashboard server reported an internal error (HTTP ${response.status}).`,
        'Nothing was retried automatically. Check the dashboard log in %LOCALAPPDATA%\\outreach-system\\instances and the campaign state before repeating the action.',
        'server',
      );
    }
    throw new ApiError(response.status, data?.error || `Request failed (HTTP ${response.status}).`, data?.hint);
  }
  return data;
}

export const api = {
  get: (path, options) => request('GET', path, undefined, options),
  post: (path, body) => request('POST', path, body),
  put: (path, body) => request('PUT', path, body),
  del: (path) => request('DELETE', path),
  upload: (path, file, contentType = 'text/csv') => request('PUT', path, undefined, { raw: file, contentType }),
};

// One key per user action: a repeated click or a network retry returns the same server-side job.
export function requestKey() {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}
