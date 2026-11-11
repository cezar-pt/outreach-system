"""Separate, explicit desktop OAuth provisioning; no app imports or Gmail calls.

Run with the separate OAuth Python environment (requirements-oauth.lock.txt).
`--authorize-mailer` creates a new campaign-mailer token with exactly Gmail read and send
access, in a new timestamped file under output/credentials/. `--authorize` creates the
read-only token used by the bounded mailbox-read commands. The Google OAuth client is
read from config/google-oauth-client.json and the expected account from
config/business.json (or OUTREACH_BUSINESS_CONFIG). These two modes never request, store or use
refresh credentials. `--authorize-mailer-offline` requests offline access for unattended
automatic campaigns: the refresh token goes straight into the operating system's credential store
(app/keychain.py, Windows Credential Manager; never a file), the access token into
output/credentials/mailer-persistent.json, and the non-secret connection record into
output/credentials/gmail-persistent.json (app/gmail_access.py renews the access token before it
expires). Only those two standard-library app modules are imported, and only in that mode.
The historical helpers are neither imported nor modified.
Importing this module requires only the standard library and never reads
credentials or opens sockets.
"""
import http.client
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import socket
import ssl
import sys
import time
from urllib.parse import parse_qs
import warnings
import zlib


ROOT = Path(__file__).resolve().parents[1]
TOKEN_RELATIVE = Path('output/credentials/read-only.json')
CLIENT_RELATIVE = Path('config/google-oauth-client.json')
CLIENT_ENV = 'OUTREACH_OAUTH_CLIENT'
BUSINESS_RELATIVE = Path('config/business.json')
SCOPE = 'https://www.googleapis.com/auth/gmail.readonly'
SEND_SCOPE = 'https://www.googleapis.com/auth/gmail.send'
# The campaign mailer reads (replies, opt-outs, bounces, Sent reconciliation) and sends.
MAILER_SCOPES = (SCOPE, SEND_SCOPE)
MAILER_FOLDER = Path('output/credentials')
TOKEN_URL = 'https://oauth2.googleapis.com/token'
AUTH_URL = 'https://accounts.google.com/o/oauth2/auth'
MAX_RESPONSE_BYTES = 65536
UNSAFE_ENV = ('OAUTHLIB_INSECURE_TRANSPORT', 'OAUTHLIB_RELAX_TOKEN_SCOPE',
              'OAUTHLIB_IGNORE_SCOPE_CHANGE', 'SSLKEYLOGFILE')


class SafeFailure(Exception):
    """Internal codes only; CLI never formats arbitrary exceptions."""


SETUP_HELP = {
    'invalid_client_file': ('Save the Google OAuth desktop client JSON as config/google-oauth-client.json, or set '
                            'OUTREACH_OAUTH_CLIENT to the absolute path of an existing client file (see SETUP_AND_USAGE.md).'),
    'invalid_client_config': 'config/google-oauth-client.json is not a Google "Desktop app" OAuth client file; download it again.',
    'business_identity_missing': 'Fill in config/business.json first (copy config/business.example.json); its sender_email is the account to select.',
    'token_exists': 'A token file with this name already exists and was not replaced. Wait one second and run the command again.',
    'no_refresh_token': ('Google did not grant offline access. Run the connection again and approve the consent '
                         'screen; if it persists, remove the app under myaccount.google.com/permissions first.'),
    'keychain_unavailable': ('No operating-system credential store is available here, so persistent access '
                                     'cannot be stored safely. Use --authorize-mailer (short-lived) instead.'),
}


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise SafeFailure('ambiguous_json')
        value[key] = item
    return value


def validate_token(token, *, now=None, scopes=(SCOPE,), allow_refresh=False):
    if not isinstance(token, dict):
        raise SafeFailure('invalid_token')
    # Do not infer omitted scope, normalize duplicates or spacing, or accept scope supersets.
    # Exactly the requested scopes, in any order: one space-separated string or a list.
    granted = token.get('scope')
    parts = granted.split(' ') if isinstance(granted, str) else granted
    if not (type(parts) is list and all(isinstance(part, str) for part in parts)
            and len(parts) == len(scopes) and set(parts) == set(scopes)):
        raise SafeFailure('scope_mismatch')
    if ('refresh_token' in token and not allow_refresh) or token.get('token_type') != 'Bearer':
        raise SafeFailure('unexpected_credentials')
    access, expiry = token.get('access_token'), token.get('expires_at')
    now = time.time() if now is None else now
    if (not isinstance(access, str) or not 10 <= len(access) <= 8192
            or any(ord(c) < 33 or ord(c) > 126 for c in access)
            or type(expiry) not in (int, float) or not math.isfinite(expiry)
            or expiry <= now + 30):
        raise SafeFailure('invalid_token')
    return {'access_token': access, 'expires_at': expiry}


class TokenConnection(http.client.HTTPSConnection):
    def __init__(self):
        super().__init__('oauth2.googleapis.com', 443, timeout=30,
                         context=ssl.create_default_context())

    def connect(self):
        addresses = {item[4][0] for item in socket.getaddrinfo(
            self.host, 443, type=socket.SOCK_STREAM)}
        if not addresses or any(not ipaddress.ip_address(x).is_global for x in addresses):
            raise SafeFailure('unsafe_dns')
        target = sorted(addresses)[0]
        sock = socket.create_connection((target, 443), timeout=30)
        try:
            if ipaddress.ip_address(sock.getpeername()[0]) != ipaddress.ip_address(target):
                raise SafeFailure('unexpected_peer')
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def decode_body(body, encoding):
    if len(body) > MAX_RESPONSE_BYTES:
        raise SafeFailure('response_too_large')
    encoding = encoding.strip().lower()
    if encoding in ('', 'identity'):
        return body
    if encoding not in ('gzip', 'deflate'):
        raise SafeFailure('unsupported_encoding')
    windows = [31] if encoding == 'gzip' else [15, -15]
    for index, window in enumerate(windows):
        decoder = zlib.decompressobj(window)
        try:
            decoded = decoder.decompress(body, MAX_RESPONSE_BYTES + 1)
        except zlib.error:
            if index + 1 < len(windows):
                continue
            raise SafeFailure('invalid_compression') from None
        if len(decoded) > MAX_RESPONSE_BYTES or decoder.unconsumed_tail:
            raise SafeFailure('response_too_large')
        if not decoder.eof or decoder.unused_data:
            raise SafeFailure('invalid_compression')
        return decoded


class TokenOnlyAdapter:
    """Requests adapter interface, single pinned authorization-code exchange only.

    Raw response validation happens before requests-oauthlib can supply defaults.
    No redirects, proxy discovery, token introspection, refresh or request replay.
    """
    def __init__(self, connection_factory=TokenConnection, scopes=(SCOPE,)):
        self.connection_factory = connection_factory
        self.scopes = scopes
        self.used = False
        self.validated_token = None
        self.offline = False         # only the offline mailer grant may carry a refresh token
        self.refresh_token = None

    def send(self, request, **kwargs):
        if self.used or request.url != TOKEN_URL or request.method != 'POST':
            raise SafeFailure('request_blocked')
        self.used = True
        body = request.body
        if isinstance(body, bytes):
            body = body.decode('ascii')
        if not isinstance(body, str) or parse_qs(body).get('grant_type') != ['authorization_code']:
            raise SafeFailure('request_blocked')
        connection = self.connection_factory()
        try:
            requested_at = time.time()
            headers = dict(request.headers)
            headers['Accept-Encoding'] = 'identity'
            connection.request('POST', '/token', body=request.body, headers=headers)
            reply = connection.getresponse()
            if reply.status != 200:
                raise SafeFailure('token_exchange_failed')
            raw = decode_body(reply.read(MAX_RESPONSE_BYTES + 1),
                              reply.getheader('Content-Encoding', ''))
            value = json.loads(raw.decode('utf-8'), object_pairs_hook=unique_object)
            if not isinstance(value, dict) or 'error' in value:
                raise SafeFailure('token_exchange_failed')
            lifetime = value.get('expires_in')
            if type(lifetime) not in (int, float) or not math.isfinite(lifetime) or lifetime <= 30:
                raise SafeFailure('invalid_expiry')
            # Use our absolute expiry, not a library-defaulted or server-supplied
            # expires_at. The raw grant must explicitly report exactly our scope.
            minimal = validate_token({**value, 'expires_at': requested_at + lifetime}, scopes=self.scopes,
                                     allow_refresh=self.offline)
            refresh = value.get('refresh_token') if self.offline else None
            if refresh is not None and (not isinstance(refresh, str) or not 10 <= len(refresh) <= 2048
                                        or any(ord(c) < 33 or ord(c) > 126 for c in refresh)):
                raise SafeFailure('invalid_token')
            self.refresh_token = refresh
            from requests import Response
            response = Response()
            response.status_code = 200
            response.headers = {'Content-Type': 'application/json; charset=utf-8'}
            response._content = raw
            response._content_consumed = True
            response.encoding = 'utf-8'
            response.url = TOKEN_URL
            response.request = request
            self.validated_token = minimal
            return response
        finally:
            connection.close()

    def close(self):
        pass


def destination(root, relative=TOKEN_RELATIVE):
    root = Path(root).resolve()
    path = root / relative
    # Trusted local OS/operator boundary; refuse existing links and junctions.
    for item in (root / 'output', path.parent, path):
        if item.is_symlink() or item.is_junction():
            raise SafeFailure('unsafe_destination')
    if path.exists():
        raise SafeFailure('token_exists')
    if path.resolve() != path:
        raise SafeFailure('unsafe_destination')
    return path


def default_client():
    """The Google desktop OAuth client file downloaded by the operator (never committed).

    OUTREACH_OAUTH_CLIENT may name an existing client file kept elsewhere (an absolute path),
    so an installation reuses its client without another copy. The file is only read.
    """
    configured = os.environ.get(CLIENT_ENV)
    if configured:
        path = Path(configured)
        if not path.is_absolute():
            raise SafeFailure('invalid_client_file')
        return path
    return ROOT / CLIENT_RELATIVE


def configured_account(root):
    """The sender address from the business identity file; used only as Google's account hint."""
    value = os.environ.get('OUTREACH_BUSINESS_CONFIG')
    path = Path(value) if value else Path(root) / BUSINESS_RELATIVE
    path = path if path.is_absolute() else Path(root) / path
    try:
        if not path.is_file() or path.stat().st_size > MAX_RESPONSE_BYTES:
            raise SafeFailure('business_identity_missing')
        sender = json.loads(path.read_bytes(), object_pairs_hook=unique_object).get('sender_email')
    except (OSError, ValueError, AttributeError):
        raise SafeFailure('business_identity_missing') from None
    if (not isinstance(sender, str) or sender.count('@') != 1 or len(sender) > 254
            or any(ord(c) < 33 or ord(c) > 126 for c in sender) or 'REPLACE' in sender):
        raise SafeFailure('business_identity_missing')
    return sender.lower()


def flow_factory():
    from google_auth_oauthlib.flow import InstalledAppFlow
    return InstalledAppFlow.from_client_config


def persistent_store():
    """The OS credential store from app/keychain.py (standard library only), or None."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from app.keychain import default_store
    return default_store()


def provision(root, client, factory, *, mailer=False, offline=False, store=None):
    if any(os.environ.get(name) for name in UNSAFE_ENV):
        raise SafeFailure('unsafe_environment')
    if offline and not mailer:
        raise SafeFailure('request_blocked')
    scopes = MAILER_SCOPES if mailer else (SCOPE,)
    if offline:
        store = store if store is not None else persistent_store()
        if store is None:
            raise SafeFailure('keychain_unavailable')
    # Short-lived tokens: each mailer run creates a new file and never replaces an earlier one. The offline grant's
    # access token is written by app/gmail_access.py (output/credentials/mailer-persistent.json, replaced atomically).
    relative = (MAILER_FOLDER / time.strftime('mailer-%Y%m%dT%H%M%SZ.json', time.gmtime(time.time()))
                if mailer else TOKEN_RELATIVE)
    path = destination(root, relative)
    account = configured_account(root)
    if not client.is_file() or client.stat().st_size > MAX_RESPONSE_BYTES:
        raise SafeFailure('invalid_client_file')
    config = json.loads(client.read_bytes(), object_pairs_hook=unique_object)
    installed = config.get('installed') if isinstance(config, dict) else None
    if (not isinstance(installed, dict)
            or not all(isinstance(installed.get(key), str) and installed[key]
                       for key in ('client_id', 'client_secret'))
            or installed.get('token_uri') != TOKEN_URL
            or installed.get('auth_uri') not in (AUTH_URL, 'https://accounts.google.com/o/oauth2/v2/auth')):
        raise SafeFailure('invalid_client_config')
    path.parent.mkdir(parents=True, exist_ok=True)
    destination(root, relative)
    flow = factory(config, scopes=list(scopes), autogenerate_code_verifier=True)
    session = flow.oauth2session
    adapter = TokenOnlyAdapter()
    adapter.scopes = scopes
    adapter.offline = offline
    try:
        session.trust_env = False
        session.adapters.clear()
        session.mount('https://', adapter)
        session.mount('http://', adapter)
        if offline:
            print(f'Opening Google consent. Select {account}; allow both reading and sending Gmail. This grants '
                  'lasting (offline) access for automatic campaigns until you disconnect it.')
        elif mailer:
            print(f'Opening Google consent. Select {account}; allow both reading and sending Gmail.')
        else:
            print(f'Opening Google consent. Select {account}; approve Gmail read-only access only.')
        print('Complete consent within five minutes. No Gmail API request or email will be sent.')
        # InstalledAppFlow retains generated state and verifies it at fetch_token;
        # PKCE is generated by the library. Never accept a pasted callback/code.
        flow.run_local_server(
            host='127.0.0.1', bind_addr='127.0.0.1', port=0, timeout_seconds=300,
            authorization_prompt_message=None,
            success_message='Callback received. Close this tab and check PowerShell.',
            access_type='offline' if offline else 'online', prompt='select_account consent',
            login_hint=account, include_granted_scopes='false')
        minimal = validate_token(session.token, scopes=scopes, allow_refresh=offline)
        raw = adapter.validated_token
        if raw is None or raw['access_token'] != minimal['access_token']:
            raise SafeFailure('unvalidated_token_response')
        # Recheck the transport-derived expiry after the callback/processing delay.
        result = validate_token({**raw, 'scope': ' '.join(scopes), 'token_type': 'Bearer'}, scopes=scopes)
        if offline:
            if not adapter.refresh_token:
                raise SafeFailure('no_refresh_token')
            from app.gmail_access import GmailAccess
            client_id = installed['client_id']
            GmailAccess(root, store=store).connect(account, client.resolve(), client_id, adapter.refresh_token,
                                                    result['access_token'], result['expires_at'])
            print(f'Persistent Gmail access connected for {account}. The refresh credential is in '
                  f'{store.kind}; the dashboard renews the access token automatically before it expires.')
            print('Disconnect it on the dashboard (Automatic campaigns, Readiness) or at myaccount.google.com/permissions.')
            print(f'Mailbox identity is NOT verified yet; each mailer Gmail command checks it is {account}.')
            return
        destination(root, relative)
        # O_EXCL also refuses concurrent files/hard links and dangling symlinks.
        # POSIX uses 0600; Windows inherits the private directory's ACL.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as output:
            json.dump(result, output, allow_nan=False)
            output.flush()
            os.fsync(output.fileno())
        if mailer:
            expires = time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(result['expires_at']))
            minutes = int((result['expires_at'] - time.time()) // 60)
            print(f'Token saved to {relative.as_posix()}. Use it with --token-file.')
            print(f'It expires at {expires} (in about {minutes} minutes) and is never refreshed;')
            print('run this command again for a new token. Earlier token files are left unchanged.')
            print(f'Mailbox identity is NOT verified yet; each mailer Gmail command checks it is {account}.')
        else:
            print(f'Token saved to {TOKEN_RELATIVE.as_posix()}.')
            print('Mailbox identity is NOT API-verified. Later bounded reads need separate authorization.')
    finally:
        session.close()


def cli(args=None):
    args = sys.argv[1:] if args is None else args
    if args not in (['--authorize'], ['--authorize-mailer'], ['--authorize-mailer-offline']):
        print('Usage: gmail_readonly_oauth.py --authorize-mailer   (campaign mailer: Gmail read and send)')
        print('       gmail_readonly_oauth.py --authorize-mailer-offline   (the same, renewed automatically for '
              'automatic campaigns; refresh credential in the OS credential store)')
        print('       gmail_readonly_oauth.py --authorize          (read-only token for mailbox-read commands)')
        return 1
    previous_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')  # Library warnings can include server strings.
            provision(ROOT, default_client(), flow_factory(), mailer=args != ['--authorize'],
                      offline=args == ['--authorize-mailer-offline'])
        return 0
    except (Exception, KeyboardInterrupt) as error:
        # Never print exception text, URLs, codes, headers or credential contents; only fixed guidance.
        code = error.args[0] if isinstance(error, SafeFailure) and error.args else None
        print('Provisioning failed or was cancelled. No Gmail call or email was attempted.')
        if code in SETUP_HELP:
            print(SETUP_HELP[code])
        print('Preserve any existing output file; do not overwrite it or share credential contents.')
        return 1
    finally:
        logging.disable(previous_logging)


if __name__ == '__main__':
    sys.exit(cli())
