"""Synthetic provisioning only: no browser, sockets, real client or token files."""
import importlib.util
import json
from pathlib import Path
import socket
from types import SimpleNamespace

import pytest

try:
    # Imported before the no-network guard below is installed: urllib3 (a requests dependency) probes IPv6 support
    # at import time by opening a local socket bound to ::1. Importing it inside a test made the result depend on
    # whether an earlier test had already imported it. Any socket opened DURING a test still fails it.
    import requests
except ImportError:  # the optional OAuth extra is not installed
    requests = None


SPEC = importlib.util.spec_from_file_location(
    'readonly_oauth', Path(__file__).resolve().parents[1] / 'scripts/gmail_readonly_oauth.py')
oauth = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(oauth)
SECRET = 'SYNTHETIC-SECRET-NEVER-PRINT'


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def denied(*args, **kwargs):
        pytest.fail('Unexpected network or browser access')
    monkeypatch.setattr(socket, 'socket', denied)
    monkeypatch.setattr(socket, 'getaddrinfo', denied)
    import webbrowser
    monkeypatch.setattr(webbrowser, 'get', denied)
    for name in oauth.UNSAFE_ENV:
        monkeypatch.delenv(name, raising=False)


def token(**changes):
    return {'scope': oauth.SCOPE, 'access_token': SECRET, 'expires_at': 2000,
            'token_type': 'Bearer', **changes}


@pytest.mark.parametrize('scope', [None, '', [], {}, 42, [oauth.SCOPE, oauth.SCOPE],
    oauth.SCOPE + ' ' + oauth.SCOPE, oauth.SCOPE + ' https://www.googleapis.com/auth/gmail.send',
    ['https://mail.google.com/'], [oauth.SCOPE, None], ' ' + oauth.SCOPE])
def test_reject_ambiguous_or_broader_scope(scope):
    with pytest.raises(oauth.SafeFailure):
        oauth.validate_token(token(scope=scope), now=1000)


def test_missing_scope_is_not_inferred_from_request():
    value = token(); del value['scope']
    with pytest.raises(oauth.SafeFailure):
        oauth.validate_token(value, now=1000)


@pytest.mark.parametrize('expiry', [None, True, '2000', float('nan'), float('inf'),
                                  -float('inf'), 0, 1000, 1030])
def test_expiry_is_finite_numeric_and_not_near_expiry(expiry):
    with pytest.raises(oauth.SafeFailure):
        oauth.validate_token(token(expires_at=expiry), now=1000)


@pytest.mark.parametrize('access', ['', 'short', SECRET + '\n', SECRET + 'é', 5])
def test_invalid_access_token(access):
    with pytest.raises(oauth.SafeFailure):
        oauth.validate_token(token(access_token=access), now=1000)


@pytest.mark.parametrize('scope', [oauth.SCOPE, [oauth.SCOPE]])
def test_minimal_loader_compatible_token(scope):
    assert oauth.validate_token(token(scope=scope), now=1000) == {
        'access_token': SECRET, 'expires_at': 2000}


@pytest.mark.parametrize('extra', [{'refresh_token': SECRET}, {'refresh_token': ''},
                                  {'token_type': 'MAC'}])
def test_reject_refresh_credentials_and_non_bearer(extra):
    with pytest.raises(oauth.SafeFailure):
        oauth.validate_token(token(**extra), now=1000)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(oauth.time, 'time', lambda: 1000)
    client = tmp_path / 'client.json'
    client.write_text(json.dumps({'installed': {'client_id': 'synthetic-client',
        'client_secret': SECRET, 'token_uri': oauth.TOKEN_URL,
        'auth_uri': oauth.AUTH_URL}}))
    calls = []; session = SimpleNamespace(token=token(), trust_env=True, adapters={})
    session.mount = lambda prefix, adapter: session.adapters.update({prefix: adapter})
    session.close = lambda: calls.append('closed')
    flow = SimpleNamespace(oauth2session=session)
    def run(**kwargs):
        calls.append(kwargs)
        # Simulate the validated raw token response seen by the transport.
        session.adapters['https://'].validated_token = oauth.validate_token(session.token, now=1000)
    flow.run_local_server = run
    def factory(config, **kwargs):
        calls.append(kwargs)
        return flow
    return tmp_path, client, factory, flow, calls


def test_flow_protections_and_exclusive_minimal_output(setup, capsys):
    root, client, factory, flow, calls = setup
    original = client.read_bytes()
    oauth.provision(root, client, factory)
    result = root / oauth.TOKEN_RELATIVE
    assert json.loads(result.read_text()) == {'access_token': SECRET, 'expires_at': 2000}
    assert client.read_bytes() == original
    assert calls[0] == {'scopes': [oauth.SCOPE], 'autogenerate_code_verifier': True}
    params = calls[1]
    assert params['host'] == params['bind_addr'] == '127.0.0.1'
    assert params['port'] == 0 and params['timeout_seconds'] == 300
    assert params['access_type'] == 'online' and params['include_granted_scopes'] == 'false'
    assert params['authorization_prompt_message'] is None
    assert params['login_hint'] == 'hello@northwind.example.org'
    assert not flow.oauth2session.trust_env and calls[-1] == 'closed'
    assert SECRET not in capsys.readouterr().out
    with pytest.raises(oauth.SafeFailure, match='token_exists'):
        oauth.provision(root, client, lambda *a, **k: pytest.fail('Overwrite started OAuth'))


def test_concurrent_destination_is_not_overwritten(setup, monkeypatch):
    root, client, factory, flow, calls = setup
    original_open = oauth.os.open
    def race(path, flags, mode):
        Path(path).write_text('preserve concurrent output')
        return original_open(path, flags, mode)
    monkeypatch.setattr(oauth.os, 'open', race)
    with pytest.raises(FileExistsError): oauth.provision(root, client, factory)
    assert (root / oauth.TOKEN_RELATIVE).read_text() == 'preserve concurrent output'


def test_unvalidated_library_scope_default_is_refused(setup):
    root, client, factory, flow, _ = setup
    flow.run_local_server = lambda **kwargs: None
    with pytest.raises(oauth.SafeFailure): oauth.provision(root, client, factory)
    assert not (root / oauth.TOKEN_RELATIVE).exists()


@pytest.mark.parametrize('error', [RuntimeError(SECRET + ' https://example.test/?code=' + SECRET),
                                  KeyboardInterrupt(SECRET)])
def test_cli_errors_are_secret_safe(setup, monkeypatch, capsys, error):
    root, client, factory, flow, _ = setup
    def fail(**kwargs): raise error
    flow.run_local_server = fail
    monkeypatch.setattr(oauth, 'ROOT', root)
    monkeypatch.setattr(oauth, 'default_client', lambda: client)
    monkeypatch.setattr(oauth, 'flow_factory', lambda: factory)
    assert oauth.cli(['--authorize']) == 1
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert 'https://' not in captured.out + captured.err
    assert not (root / oauth.TOKEN_RELATIVE).exists()


def test_default_cli_does_not_authorize(monkeypatch):
    monkeypatch.setattr(oauth, 'flow_factory', lambda: pytest.fail('Implicit OAuth'))
    assert oauth.cli([]) == 1


@pytest.mark.parametrize('value', [token(scope=None), token(scope=oauth.SCOPE + ' extra'),
                                  token(refresh_token=SECRET)])
def test_raw_response_validated_before_oauth_library(value):
    value['expires_in'] = 3600
    class Connection:
        def request(self, *args, **kwargs): pass
        def getresponse(self):
            return SimpleNamespace(status=200, read=lambda n: json.dumps(value).encode(),
                                   getheader=lambda name, default='': default)
        def close(self): pass
    adapter = oauth.TokenOnlyAdapter(connection_factory=Connection)
    request = SimpleNamespace(url=oauth.TOKEN_URL, method='POST',
                              body='grant_type=authorization_code&code=synthetic', headers={})
    with pytest.raises(oauth.SafeFailure): adapter.send(request)
    assert adapter.validated_token is None


@pytest.mark.parametrize('expiry', [None, True, '3600', float('nan'), float('inf'), 0, 30])
def test_raw_response_requires_valid_lifetime(expiry):
    value = token(expires_in=expiry)
    class Connection:
        def request(self, *args, **kwargs): pass
        def getresponse(self):
            return SimpleNamespace(status=200, read=lambda n: json.dumps(value).encode(),
                                   getheader=lambda name, default='': default)
        def close(self): pass
    adapter = oauth.TokenOnlyAdapter(connection_factory=Connection)
    with pytest.raises(oauth.SafeFailure):
        adapter.send(SimpleNamespace(url=oauth.TOKEN_URL, method='POST', headers={},
                                    body='grant_type=authorization_code&code=synthetic'))
    assert adapter.validated_token is None


def test_refresh_exchange_never_connects():
    adapter = oauth.TokenOnlyAdapter(connection_factory=lambda: pytest.fail('Refresh attempted'))
    with pytest.raises(oauth.SafeFailure):
        adapter.send(SimpleNamespace(url=oauth.TOKEN_URL, method='POST', headers={},
                                    body='grant_type=refresh_token&refresh_token=synthetic'))


@pytest.mark.parametrize('status', [302, 400, 401, 429, 500])
def test_no_redirect_or_replay(status):
    calls = []
    class Connection:
        def request(self, *args, **kwargs): calls.append('request')
        def getresponse(self): return SimpleNamespace(status=status)
        def close(self): calls.append('close')
    adapter = oauth.TokenOnlyAdapter(connection_factory=Connection)
    request = SimpleNamespace(url=oauth.TOKEN_URL, method='POST', headers={},
                              body='grant_type=authorization_code&code=synthetic')
    for _ in range(2):
        with pytest.raises(oauth.SafeFailure): adapter.send(request)
    assert calls == ['request', 'close']


def test_destination_link_is_refused_before_oauth(setup, monkeypatch):
    root, client, _, _, _ = setup
    original = Path.is_symlink
    monkeypatch.setattr(Path, 'is_symlink', lambda p: p == root / 'output' or original(p))
    with pytest.raises(oauth.SafeFailure, match='unsafe_destination'):
        oauth.provision(root, client, lambda *a, **k: pytest.fail('Linked output started OAuth'))


def test_duplicate_json_fields_are_ambiguous():
    with pytest.raises(oauth.SafeFailure):
        json.loads('{"scope":"one","scope":"two"}', object_pairs_hook=oauth.unique_object)


def test_pinned_transport_denies_private_dns(monkeypatch):
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *a, **k: [(0, 0, 0, '', ('127.0.0.1', 443))])
    with pytest.raises(oauth.SafeFailure): oauth.TokenConnection().connect()


@pytest.mark.parametrize('url,method', [('https://example.test/token', 'POST'),
                                      (oauth.TOKEN_URL, 'GET')])
def test_transport_is_token_post_only(url, method):
    adapter = oauth.TokenOnlyAdapter(connection_factory=lambda: pytest.fail('Unexpected connection'))
    with pytest.raises(oauth.SafeFailure):
        adapter.send(SimpleNamespace(url=url, method=method))


# ---- Campaign-mailer mode: exactly read and send, a new timestamped file per run.

def mailer_token(**changes):
    return token(scope=' '.join(oauth.MAILER_SCOPES), **changes)


@pytest.mark.parametrize('scope', [' '.join(oauth.MAILER_SCOPES), ' '.join(reversed(oauth.MAILER_SCOPES)),
                                   list(oauth.MAILER_SCOPES), list(reversed(oauth.MAILER_SCOPES))])
def test_mailer_scopes_in_any_order(scope):
    assert oauth.validate_token(token(scope=scope), now=1000, scopes=oauth.MAILER_SCOPES) == {
        'access_token': SECRET, 'expires_at': 2000}


@pytest.mark.parametrize('scope', [oauth.SCOPE, oauth.SEND_SCOPE, [oauth.SCOPE, oauth.SCOPE],
    oauth.SCOPE + '  ' + oauth.SEND_SCOPE, ' '.join(oauth.MAILER_SCOPES) + ' ', None, [],
    ' '.join(oauth.MAILER_SCOPES) + ' https://mail.google.com/', [oauth.SCOPE, oauth.SEND_SCOPE, oauth.SEND_SCOPE],
    [oauth.SCOPE, {}]])
def test_mailer_rejects_missing_duplicate_or_broader_scope(scope):
    with pytest.raises(oauth.SafeFailure):
        oauth.validate_token(token(scope=scope), now=1000, scopes=oauth.MAILER_SCOPES)


def test_mailer_rejects_refresh_credentials():
    with pytest.raises(oauth.SafeFailure):
        oauth.validate_token(mailer_token(refresh_token=SECRET), now=1000, scopes=oauth.MAILER_SCOPES)


def test_mailer_token_is_new_minimal_file_and_never_replaces_another(setup, capsys, monkeypatch):
    root, client, factory, flow, calls = setup
    flow.oauth2session.token = mailer_token()
    def run(**kwargs):
        calls.append(kwargs)
        flow.oauth2session.adapters['https://'].validated_token = oauth.validate_token(
            flow.oauth2session.token, now=1000, scopes=flow.oauth2session.adapters['https://'].scopes)
    flow.run_local_server = run
    oauth.provision(root, client, factory, mailer=True)
    saved = list((root / 'output/credentials').glob('mailer-*.json'))
    assert [x.name for x in saved] == ['mailer-19700101T001640Z.json']
    assert json.loads(saved[0].read_text()) == {'access_token': SECRET, 'expires_at': 2000}
    assert calls[0] == {'scopes': list(oauth.MAILER_SCOPES), 'autogenerate_code_verifier': True}
    assert calls[1]['access_type'] == 'online' and calls[1]['login_hint'] == 'hello@northwind.example.org'
    out = capsys.readouterr().out
    assert SECRET not in out and 'output/credentials/mailer-19700101T001640Z.json' in out and 'expires at' in out
    assert not (root / oauth.TOKEN_RELATIVE).exists()  # The read-only token is a separate file.
    # The same second would reuse the name: refused before consent, never overwritten.
    with pytest.raises(oauth.SafeFailure, match='token_exists'):
        oauth.provision(root, client, lambda *a, **k: pytest.fail('Overwrite started OAuth'), mailer=True)
    monkeypatch.setattr(oauth.time, 'time', lambda: 4600)
    flow.oauth2session.token = mailer_token(expires_at=8000)
    oauth.provision(root, client, factory, mailer=True)
    assert sorted(x.name for x in (root / 'output/credentials').glob('mailer-*.json')) == [
        'mailer-19700101T001640Z.json', 'mailer-19700101T011640Z.json']
    assert json.loads(saved[0].read_text())['expires_at'] == 2000  # The earlier file is unchanged.


def test_mailer_refuses_a_read_only_grant(setup):
    root, client, factory, flow, _ = setup  # The synthetic session grants read-only access.
    with pytest.raises(oauth.SafeFailure):
        oauth.provision(root, client, factory, mailer=True)
    assert not list((root / 'output').rglob('mailer-*.json'))


def test_mailer_raw_response_must_report_both_scopes():
    for scope, accepted in ((oauth.SCOPE, False), (' '.join(reversed(oauth.MAILER_SCOPES)), True)):
        value = {'access_token': SECRET, 'token_type': 'Bearer', 'scope': scope, 'expires_in': 3600}
        class Connection:
            def request(self, *args, **kwargs): pass
            def getresponse(self):
                return SimpleNamespace(status=200, read=lambda n: json.dumps(value).encode(),
                                       getheader=lambda name, default='': default)
            def close(self): pass
        adapter = oauth.TokenOnlyAdapter(connection_factory=Connection, scopes=oauth.MAILER_SCOPES)
        request = SimpleNamespace(url=oauth.TOKEN_URL, method='POST', headers={},
                                  body='grant_type=authorization_code&code=synthetic')
        if accepted:
            if requests is None:
                pytest.skip('requests (the OAuth extra) is not installed')
            adapter.send(request)
            assert adapter.validated_token['access_token'] == SECRET
        else:
            with pytest.raises(oauth.SafeFailure): adapter.send(request)
            assert adapter.validated_token is None


@pytest.mark.parametrize('error', [RuntimeError(SECRET + ' https://example.test/?code=' + SECRET),
                                  KeyboardInterrupt(SECRET)])
def test_mailer_cli_errors_are_secret_safe(setup, monkeypatch, capsys, error):
    root, client, factory, flow, _ = setup
    def fail(**kwargs): raise error
    flow.run_local_server = fail
    monkeypatch.setattr(oauth, 'ROOT', root)
    monkeypatch.setattr(oauth, 'default_client', lambda: client)
    monkeypatch.setattr(oauth, 'flow_factory', lambda: factory)
    assert oauth.cli(['--authorize-mailer']) == 1
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err and 'https://' not in captured.out + captured.err
    assert not list((root / 'output').rglob('mailer-*.json'))


@pytest.mark.parametrize('missing', ['client', 'identity'])
def test_setup_problems_print_fixed_guidance(setup, monkeypatch, capsys, missing):
    root, client, factory, flow, _ = setup
    monkeypatch.setattr(oauth, 'ROOT', root)
    monkeypatch.setattr(oauth, 'flow_factory', lambda: factory)
    if missing == 'client':
        monkeypatch.setattr(oauth, 'default_client', lambda: root / 'config/google-oauth-client.json')
    else:
        monkeypatch.setattr(oauth, 'default_client', lambda: client)
        monkeypatch.setenv('OUTREACH_BUSINESS_CONFIG', str(root / 'no-such-business.json'))
    assert oauth.cli(['--authorize-mailer']) == 1
    out = capsys.readouterr().out
    expected = 'config/google-oauth-client.json' if missing == 'client' else 'config/business.json'
    assert expected in out and SECRET not in out
    assert not list((root / 'output').rglob('mailer-*.json'))


def test_login_hint_is_the_configured_sender(setup):
    root, client, factory, flow, calls = setup
    flow.oauth2session.token = mailer_token()
    flow.run_local_server = lambda **kwargs: (calls.append(kwargs), setattr(
        flow.oauth2session.adapters['https://'], 'validated_token',
        oauth.validate_token(flow.oauth2session.token, now=1000, scopes=oauth.MAILER_SCOPES)))
    oauth.provision(root, client, factory, mailer=True)
    consent = next(c for c in calls if isinstance(c, dict) and 'login_hint' in c)
    assert consent['login_hint'] == oauth.configured_account(root) == 'hello@northwind.example.org'


def test_client_location_override_reads_an_existing_file_in_place(monkeypatch, tmp_path):
    monkeypatch.delenv(oauth.CLIENT_ENV, raising=False)
    assert oauth.default_client() == oauth.ROOT / oauth.CLIENT_RELATIVE
    elsewhere = tmp_path / 'client.json'
    monkeypatch.setenv(oauth.CLIENT_ENV, str(elsewhere))
    assert oauth.default_client() == elsewhere
    monkeypatch.setenv(oauth.CLIENT_ENV, 'relative/client.json')
    with pytest.raises(oauth.SafeFailure, match='invalid_client_file'):
        oauth.default_client()


# ---------------------------------------------------------------- offline (persistent) mailer grant
def offline_flow(flow, calls, refresh):
    def run(**kwargs):
        calls.append(kwargs)
        adapter = flow.oauth2session.adapters['https://']
        adapter.validated_token = oauth.validate_token(flow.oauth2session.token, now=1000, scopes=adapter.scopes,
                                                       allow_refresh=True)
        adapter.refresh_token = refresh
    flow.run_local_server = run


def test_offline_grant_stores_the_refresh_token_only_in_the_keychain(setup, capsys):
    import sys
    sys.path.insert(0, str(oauth.ROOT))
    from app.keychain import MemoryStore, target
    root, client, factory, flow, calls = setup
    refresh = 'SYNTHETIC-REFRESH-NEVER-PRINT'
    flow.oauth2session.token = mailer_token(refresh_token=refresh)
    offline_flow(flow, calls, refresh)
    store = MemoryStore()
    oauth.provision(root, client, factory, mailer=True, offline=True, store=store)
    assert calls[1]['access_type'] == 'offline' and 'consent' in calls[1]['prompt']
    assert store.values == {target('hello@northwind.example.org', 'synthetic-client'): refresh}
    files = [p for p in root.rglob('*') if p.is_file() and p != client]
    assert files and all(refresh not in p.read_text(errors='ignore') for p in files)
    assert json.loads((root / 'output/credentials/mailer-persistent.json').read_text()) == {
        'access_token': SECRET, 'expires_at': 2000}
    record = json.loads((root / 'output/credentials/gmail-persistent.json').read_text())
    assert record['account'] == 'hello@northwind.example.org' and record['state'] == 'ok'
    assert not list((root / 'output/credentials').glob('mailer-1970*.json'))  # no short-lived file in this mode
    out = capsys.readouterr().out
    assert refresh not in out and SECRET not in out and 'renews the access token automatically' in out


def test_offline_grant_without_a_refresh_token_stores_nothing(setup):
    import sys
    sys.path.insert(0, str(oauth.ROOT))
    from app.keychain import MemoryStore
    root, client, factory, flow, calls = setup
    flow.oauth2session.token = mailer_token()
    offline_flow(flow, calls, None)
    store = MemoryStore()
    with pytest.raises(oauth.SafeFailure, match='no_refresh_token'):
        oauth.provision(root, client, factory, mailer=True, offline=True, store=store)
    assert store.values == {} and not (root / 'output/credentials/gmail-persistent.json').exists()


def test_short_lived_modes_still_refuse_refresh_credentials_and_offline_needs_a_store(setup, monkeypatch):
    with pytest.raises(oauth.SafeFailure):
        oauth.validate_token(mailer_token(refresh_token=SECRET), now=1000, scopes=oauth.MAILER_SCOPES)
    root, client, factory, flow, calls = setup
    monkeypatch.setattr(oauth, 'persistent_store', lambda: None)
    with pytest.raises(oauth.SafeFailure, match='keychain_unavailable'):
        oauth.provision(root, client, lambda *a, **k: pytest.fail('started OAuth without a store'), mailer=True,
                        offline=True)
    with pytest.raises(oauth.SafeFailure, match='request_blocked'):
        oauth.provision(root, client, factory, offline=True)  # offline access is only for the mailer grant
