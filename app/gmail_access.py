"""Persistent Gmail access for unattended operation: a refresh token in the OS credential store (app.keychain)
renews the short-lived access token BEFORE it expires.

Separation of concerns:
- The refresh token never leaves the credential store except for one pinned HTTPS request to Google's token endpoint;
  it is never written to a file, a log, a dashboard response or a report.
- The access token is written, as before, to a short-lived token file under output/credentials/ (the format the
  existing transport reads: access_token + expires_at), replaced atomically. Gmail calls are unchanged.
- Refreshing is a separate step run by the scheduler before Gmail work; it never sends, never retries a message,
  never changes a pause (the mailer's or a campaign's) and never resumes anything.

States (non-secret, output/credentials/gmail-persistent.json): ok, retrying (a transient failure: network, timeout,
HTTP 5xx or 429; bounded exponential backoff, capped at MAX_BACKOFF and retried indefinitely at that cap) and
reconnect_required (the grant was revoked or expired, the client was removed, or the scopes changed: a new consent is
needed; nothing retries until then). When Google omits a refresh token in a refresh response the stored one is kept;
a new one replaces it.
"""
from contextlib import contextmanager
import hashlib
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import socket
import ssl
import threading
import time
from urllib.parse import urlencode

TOKEN_URL = 'https://oauth2.googleapis.com/token'
SCOPES = ('https://www.googleapis.com/auth/gmail.readonly', 'https://www.googleapis.com/auth/gmail.send')
CONFIG_RELATIVE = Path('output/credentials/gmail-persistent.json')
TOKEN_RELATIVE = Path('output/credentials/mailer-persistent.json')
LOCK_RELATIVE = Path('output/credentials/.gmail-refresh.lock')
REFRESH_BEFORE = 900       # refresh when less than 15 minutes remain
OPERATION_MARGIN = 600     # Gmail work starts only with at least 10 minutes of validity left
BASE_BACKOFF, MAX_BACKOFF = 30, 900
MAX_RESPONSE = 65536
_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


class Transient(Exception):
    pass


class Revoked(Exception):
    pass


class PinnedTokenConnection(http.client.HTTPSConnection):
    """oauth2.googleapis.com only, public addresses only, certificate-verified (as the sign-in helper)."""

    def __init__(self):
        super().__init__('oauth2.googleapis.com', 443, timeout=30, context=ssl.create_default_context())

    def connect(self):
        addresses = {item[4][0] for item in socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)}
        if not addresses or any(not ipaddress.ip_address(x).is_global for x in addresses):
            raise Transient('unsafe_dns')
        target = sorted(addresses)[0]
        sock = socket.create_connection((target, 443), timeout=30)
        try:
            if ipaddress.ip_address(sock.getpeername()[0]) != ipaddress.ip_address(target):
                raise Transient('unexpected_peer')
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def post_refresh(client_id, client_secret, refresh_token, connection_factory=PinnedTokenConnection):
    """One refresh request; returns the parsed JSON. Raises Transient or Revoked (codes only, never content)."""
    body = urlencode({'grant_type': 'refresh_token', 'client_id': client_id, 'client_secret': client_secret,
                      'refresh_token': refresh_token})
    try:
        connection = connection_factory()
        try:
            connection.request('POST', '/token', body=body, headers={
                'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json',
                'Accept-Encoding': 'identity'})
            reply = connection.getresponse()
            status, raw = reply.status, reply.read(MAX_RESPONSE + 1)
        finally:
            connection.close()
    except (OSError, http.client.HTTPException) as exc:
        raise Transient('network') from None
    if len(raw) > MAX_RESPONSE:
        raise Transient('response_too_large')
    try:
        value = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        value = {}
    if status == 200 and isinstance(value, dict):
        return value
    error = value.get('error') if isinstance(value, dict) else None
    if status in (400, 401) and error in ('invalid_grant', 'invalid_client', 'unauthorized_client'):
        raise Revoked(error)
    if status == 429 or status >= 500:
        raise Transient(f'http_{status}')
    raise Revoked(f'http_{status}')


@contextmanager
def _process_lock(path):
    """One refresh at a time per workspace, also across dashboard processes (OS file lock)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCKS_GUARD:
        local = _LOCKS.setdefault(str(path), threading.Lock())
    with local:
        handle = open(path, 'a+b')
        try:
            deadline = time.monotonic() + 30
            while True:
                try:
                    if os.name == 'nt':
                        import msvcrt
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise Transient('refresh_lock_busy') from None
                    time.sleep(.1)
            try:
                yield
            finally:
                if os.name == 'nt':
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _write_json(path, value, private=False):
    temporary = path.with_name(path.name + '.tmp')
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(temporary, flags, 0o600 if private else 0o644)
    with os.fdopen(fd, 'w', encoding='utf-8') as output:
        json.dump(value, output, indent=None if private else 2, allow_nan=False)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)


class GmailAccess:
    """Persistent access for one workspace. clock and connection_factory are injectable (tests, demo)."""

    def __init__(self, root, store=None, clock=time.time, connection_factory=PinnedTokenConnection):
        from app import keychain
        self.root = Path(root)
        self.store = store if store is not None else keychain.default_store()
        self.clock, self.connection_factory = clock, connection_factory
        self.config_path, self.token_path = self.root / CONFIG_RELATIVE, self.root / TOKEN_RELATIVE
        self.lock_path = self.root / LOCK_RELATIVE

    # ------------------------------------------------------------ state
    def config(self):
        try:
            value = json.loads(self.config_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) and value.get('version') == 1 else None

    def configured(self):
        return self.config() is not None

    def expires_at(self):
        try:
            value = json.loads(self.token_path.read_bytes())
            expires = value.get('expires_at')
            return expires if type(expires) in (int, float) and math.isfinite(expires) else None
        except (OSError, ValueError, AttributeError):
            return None

    def valid_for(self, seconds):
        expires = self.expires_at()
        return expires is not None and expires - self.clock() >= seconds

    def status(self):
        """For the dashboard: never a credential, only states and times."""
        config = self.config()
        if config is None:
            return {'mode': 'short-lived', 'persistent': False,
                    'store': getattr(self.store, 'kind', None), 'store_available': self.store is not None}
        return {'mode': 'persistent', 'persistent': True, 'store': getattr(self.store, 'kind', None),
                'store_available': self.store is not None, 'account': config.get('account'),
                'state': config.get('state'), 'reason': config.get('reason'), 'failures': config.get('failures', 0),
                'next_retry_at': config.get('next_retry_at'), 'last_refresh_at': config.get('last_refresh_at'),
                'connected_at': config.get('connected_at'), 'expires_at': self.expires_at(),
                'refreshes': config.get('refreshes', 0)}

    def _save(self, config):
        _write_json(self.config_path, config)

    # ------------------------------------------------------------ refresh
    def ensure(self, margin=REFRESH_BEFORE):
        """(ready, reason): refresh when less than `margin` seconds of validity remain. Coordinated by a lock; a
        caller that waited for another refresh uses its result. Ready means at least OPERATION_MARGIN left."""
        config = self.config()
        if config is None:
            return False, 'persistent Gmail access is not connected'
        if config.get('state') == 'reconnect_required':
            return False, 'Gmail access must be reconnected: ' + (config.get('reason') or 'the grant is no longer valid')
        if self.valid_for(margin):
            return True, None
        now = self.clock()
        if config.get('next_retry_at') and now < config['next_retry_at']:
            return self.valid_for(OPERATION_MARGIN), ('Gmail token refresh failed temporarily; retrying at '
                                                      + time.strftime('%H:%M:%S', time.localtime(config['next_retry_at'])))
        with _process_lock(self.lock_path):
            config = self.config()  # another caller may have refreshed or failed meanwhile
            if config is None:
                return False, 'persistent Gmail access is not connected'
            if config.get('state') == 'reconnect_required':
                return False, 'Gmail access must be reconnected: ' + (config.get('reason') or 'the grant is no longer valid')
            if self.valid_for(margin):
                return True, None
            if config.get('next_retry_at') and self.clock() < config['next_retry_at']:
                return self.valid_for(OPERATION_MARGIN), 'Gmail token refresh failed temporarily; retrying later'
            return self._refresh(config)

    def _client(self, config):
        path = Path(config.get('client_file') or '')
        value = json.loads(path.read_bytes())
        installed = value.get('installed') or {}
        if installed.get('client_id') != config.get('client_id') or not installed.get('client_secret'):
            raise Revoked('client_changed')
        return installed['client_id'], installed['client_secret']

    def _refresh(self, config):
        from app.keychain import CredentialStoreError
        now = self.clock()
        try:
            if self.store is None:
                raise Revoked('keychain_unavailable')
            try:
                secret = self.store.get(config['target'])
            except CredentialStoreError:
                raise Transient('keychain_read_failed') from None
            if not secret:
                raise Revoked('refresh_credential_missing')
            try:
                client_id, client_secret = self._client(config)
            except (OSError, ValueError, AttributeError):
                raise Revoked('client_file_unreadable') from None
            value = post_refresh(client_id, client_secret, secret, self.connection_factory)
            access, lifetime = value.get('access_token'), value.get('expires_in')
            granted = value.get('scope')
            parts = granted.split(' ') if isinstance(granted, str) else None
            if parts is not None and set(parts) != set(SCOPES):
                raise Revoked('scope_changed')
            if (not isinstance(access, str) or not 10 <= len(access) <= 8192
                    or any(ord(c) < 33 or ord(c) > 126 for c in access) or value.get('token_type') not in (None, 'Bearer')
                    or type(lifetime) not in (int, float) or not math.isfinite(lifetime) or lifetime <= 60):
                raise Transient('invalid_response')
            rotated = value.get('refresh_token')
            if isinstance(rotated, str) and rotated and rotated != secret:
                self.store.set(config['target'], rotated)  # Google sent a new one; otherwise the stored one is kept
            _write_json(self.token_path, {'access_token': access, 'expires_at': now + lifetime}, private=True)
        except Transient as exc:
            failures = int(config.get('failures', 0)) + 1
            delay = min(MAX_BACKOFF, BASE_BACKOFF * 2 ** (failures - 1))
            self._save({**config, 'state': 'retrying', 'reason': f'temporary refresh failure ({exc})',
                        'failures': failures, 'next_retry_at': now + delay})
            return self.valid_for(OPERATION_MARGIN), f'Gmail token refresh failed temporarily ({exc}); retrying in {delay} s'
        except Revoked as exc:
            self._save({**config, 'state': 'reconnect_required', 'reason': str(exc), 'next_retry_at': None})
            return False, f'Gmail access must be reconnected ({exc})'
        self._save({**config, 'state': 'ok', 'reason': None, 'failures': 0, 'next_retry_at': None,
                    'last_refresh_at': now, 'refreshes': int(config.get('refreshes', 0)) + 1})
        return True, None

    # ------------------------------------------------------------ connect / disconnect
    def connect(self, account, client_file, client_id, refresh_token, access_token, expires_at):
        """Record a new offline grant (used by the sign-in helper and by tests)."""
        from app.keychain import target
        name = target(account, client_id)
        self.store.set(name, refresh_token)
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        _write_json(self.token_path, {'access_token': access_token, 'expires_at': expires_at}, private=True)
        self._save({'version': 1, 'account': account.lower(), 'client_id': client_id, 'client_file': str(client_file),
                    'target': name, 'scopes': list(SCOPES), 'connected_at': self.clock(), 'state': 'ok',
                    'reason': None, 'failures': 0, 'next_retry_at': None, 'last_refresh_at': None, 'refreshes': 0})

    def disconnect(self):
        config = self.config()
        if config and self.store is not None:
            self.store.delete(config['target'])
        for path in (self.config_path, self.token_path):
            path.unlink(missing_ok=True)


def workspace_key(root):
    return hashlib.sha256(str(Path(root).resolve()).lower().encode()).hexdigest()[:16]
