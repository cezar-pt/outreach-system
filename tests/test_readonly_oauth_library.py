"""Real OAuth libraries with synthetic client, callback, browser and HTTP.

Also runnable with the existing OAuth environment's `python -m unittest`.
No app imports, actual credentials, loopback listener or network are used.
"""
import base64
from contextlib import redirect_stdout, redirect_stderr
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit, urlencode


SPEC = importlib.util.spec_from_file_location(
    'readonly_oauth_contract', Path(__file__).resolve().parents[1] / 'scripts/gmail_readonly_oauth.py')
oauth = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(oauth)
HAS_OAUTH = importlib.util.find_spec('google_auth_oauthlib') is not None
ACCOUNT = 'hello@northwind.example.org'


@unittest.skipUnless(HAS_OAUTH, 'Separate optional desktop OAuth environment required')
class LibraryContract(unittest.TestCase):
    def exercise(self, fault=None, mailer=False, offline=False):
        # Import before denying sockets, since dependencies may import ssl.
        factory = oauth.flow_factory()
        calls = []; authorization = {}; callbacks = {}; output = io.StringIO()
        secret = 'SYNTHETIC-SECRET-NEVER-PRINT'
        scope = ' '.join(reversed(oauth.MAILER_SCOPES)) if mailer else oauth.SCOPE  # Order may differ from the request.
        response = {'access_token': secret, 'expires_in': 3600, 'token_type': 'Bearer', 'scope': scope}
        if fault == 'read_only_grant': response['scope'] = oauth.SCOPE
        if fault == 'missing_scope': del response['scope']
        if fault == 'broad_scope': response['scope'] += ' https://www.googleapis.com/auth/gmail.send'
        if fault == 'refresh': response['refresh_token'] = secret
        refresh = 'SYNTHETIC-REFRESH-NEVER-PRINT'
        if offline: response['refresh_token'] = refresh
        if fault == 'missing_expiry': del response['expires_in']
        if fault == 'duplicate_scope':
            response = None
        class Connection:
            def request(inner, method, path, body, headers):
                fields = parse_qs(body)
                self.assertEqual(fields['grant_type'], ['authorization_code'])
                verifier = fields['code_verifier'][0]
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
                self.assertEqual(authorization['code_challenge'], [challenge])
                calls.append('token-post')
            def getresponse(inner):
                raw = json.dumps(response).encode() if response is not None else b'{"scope":"a","scope":"b"}'
                return SimpleNamespace(status=200, read=lambda n: raw,
                                       getheader=lambda name, default='': default)
            def close(inner): pass
        def open_browser(url, **kwargs):
            authorization.update(parse_qs(urlsplit(url).query))
            return True
        def server(host, port, app, **kwargs):
            self.assertEqual((host, port), ('127.0.0.1', 0))
            def callback():
                state = 'wrong-state' if fault == 'state' else authorization['state'][0]
                app.last_request_uri = 'http://127.0.0.1:43210/?' + urlencode({'state': state, 'code': secret})
            callbacks['class'] = kwargs['server_class']
            return SimpleNamespace(server_port=43210, handle_request=callback, server_close=lambda: None)
        original_adapter = oauth.TokenOnlyAdapter
        from app.keychain import MemoryStore  # the test runs from the project folder
        store = MemoryStore()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); client = root / 'synthetic-client.json'
            client.write_text(json.dumps({'installed': {'client_id': 'synthetic-client', 'client_secret': secret,
                'token_uri': oauth.TOKEN_URL, 'auth_uri': oauth.AUTH_URL}}))
            # The configured business identity supplies the expected Google account (synthetic here).
            (root / 'config').mkdir()
            (root / 'config/business.json').write_text(json.dumps({'sender_email': ACCOUNT}))
            with patch.object(oauth, 'ROOT', root), patch.object(oauth, 'default_client', lambda: client), \
                 patch.dict('os.environ', {k: v for k, v in os.environ.items() if k != 'OUTREACH_BUSINESS_CONFIG'}, clear=True), \
                 patch.object(oauth, 'flow_factory', lambda: factory), \
                 patch.object(oauth, 'TokenOnlyAdapter', lambda: original_adapter(Connection)), \
                 patch.object(oauth, 'persistent_store', lambda: store), \
                 patch('wsgiref.simple_server.make_server', server), \
                 patch('webbrowser.get', lambda *a, **k: SimpleNamespace(open=open_browser)), \
                 patch('socket.socket', side_effect=AssertionError('Network forbidden')), \
                 patch('socket.getaddrinfo', side_effect=AssertionError('DNS forbidden')), \
                 redirect_stdout(output), redirect_stderr(output):
                result = oauth.cli(['--authorize-mailer-offline' if offline else
                                    '--authorize-mailer' if mailer else '--authorize'])
            self.assertNotIn(secret, output.getvalue())
            self.assertNotIn(refresh, output.getvalue())
            self.assertNotIn('https://', output.getvalue())
            self.assertEqual(authorization['scope'], [' '.join(oauth.MAILER_SCOPES) if mailer else oauth.SCOPE])
            self.assertEqual(authorization['access_type'], ['offline' if offline else 'online'])
            self.assertEqual(authorization['login_hint'], [ACCOUNT])
            self.assertEqual(authorization['include_granted_scopes'], ['false'])
            self.assertEqual(authorization['code_challenge_method'], ['S256'])
            self.assertTrue(authorization['state'][0])
            self.assertFalse(callbacks['class'].allow_reuse_address)
            if offline:
                self.assertEqual(result, 0, output.getvalue())
                self.assertEqual(list(store.values.values()), [refresh])  # only in the credential store
                files = [x for x in root.rglob('*') if x.is_file()]
                self.assertTrue(all(refresh not in x.read_text(errors='ignore') for x in files))
                saved = json.loads((root / 'output/credentials/mailer-persistent.json').read_text())
                self.assertEqual(set(saved), {'access_token', 'expires_at'})
                self.assertEqual(calls, ['token-post'])
                return
            found = sorted((root / 'output/credentials').glob('mailer-*.json'))
            path = (found[0] if found else root / oauth.MAILER_FOLDER / 'missing.json') if mailer else root / oauth.TOKEN_RELATIVE
            if mailer: self.assertLessEqual(len(found), 1)
            if fault:
                self.assertEqual(result, 1)
                self.assertFalse(path.exists())
            else:
                self.assertEqual(result, 0, output.getvalue())
                saved = json.loads(path.read_text())
                self.assertEqual(set(saved), {'access_token', 'expires_at'})
                self.assertEqual(saved['access_token'], secret)
                self.assertGreater(saved['expires_at'], oauth.time.time() + 30)
            self.assertEqual(calls, [] if fault == 'state' else ['token-post'])

    def test_success_with_actual_pkce_and_parser(self): self.exercise()
    def test_wrong_state_prevents_exchange(self): self.exercise('state')
    def test_missing_scope_before_library_default(self): self.exercise('missing_scope')
    def test_broader_scope(self): self.exercise('broad_scope')
    def test_unexpected_refresh_token(self): self.exercise('refresh')
    def test_missing_expiry(self): self.exercise('missing_expiry')
    def test_duplicate_json_scope(self): self.exercise('duplicate_scope')
    def test_mailer_success_with_both_scopes(self): self.exercise(mailer=True)
    def test_mailer_refuses_read_only_grant(self): self.exercise('read_only_grant', mailer=True)
    def test_mailer_wrong_state_prevents_exchange(self): self.exercise('state', mailer=True)
    def test_mailer_unexpected_refresh_token(self): self.exercise('refresh', mailer=True)
    def test_mailer_offline_grant_goes_to_the_keychain(self): self.exercise(mailer=True, offline=True)


if __name__ == '__main__':
    unittest.main()
