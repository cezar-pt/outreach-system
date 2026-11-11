// Same-origin JSON client for the local dashboard API. The session cookie is HttpOnly; every
// change carries the CSRF token returned by /api/session. Errors keep the server's explanation.

let csrf = null;

export function setCsrf(value) {
  csrf = value;
}

export class ApiError extends Error {
  // kind: 'unreachable' (no answer from the dashboard process), 'session' (signed out or expired), 'server'
  // (an internal error without the usual explanation) or 'refused' (the server explained why).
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

async function request(method, path, body, { raw, contentType } = {}) {
  const headers = {};
  if (method !== 'GET') {
    headers['X-CSRF-Token'] = csrf || '';
    headers['Content-Type'] = contentType || 'application/json';
  }
  let response;
  try {
    response = await fetch('/api' + path, {
      method,
      headers,
      credentials: 'same-origin',
      body: raw !== undefined ? raw : body !== undefined ? JSON.stringify(body) : method === 'GET' ? undefined : '{}',
    });
  } catch {
    // The browser's own "Failed to fetch": no HTTP answer at all (server stopped, port closed, network error).
    throw unreachable(method);
  }
  let data = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }
  if (!response.ok) {
    if (response.status === 401) {
      if (path !== '/session' && window.location.pathname !== '/login') {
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
  get: (path) => request('GET', path),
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
