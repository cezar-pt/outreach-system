"""Persistent Gmail access: refresh before expiry, refresh-token retention and rotation, bounded backoff, reconnect state,
coordinated concurrent refreshes and the OS credential store. Synthetic values and a fake token endpoint only."""
import json
import sys
import threading
import uuid

import pytest

from app import keychain, gmail_access as ga

ACCOUNT = 'hello@northwind.example.org'
CLIENT_ID = 'synthetic-client.apps.example'
REFRESH = 'synthetic-refresh-token-0001'


class Endpoint:
    """A stand-in for Google's token endpoint: each call takes the next scripted answer."""

    def __init__(self, *answers):
        self.answers, self.calls, self.lock = list(answers), [], threading.Lock()

    def __call__(self):
        endpoint = self

        class Connection:
            def request(self, method, path, body, headers):
                with endpoint.lock:
                    endpoint.calls.append(dict(part.split('=', 1) for part in body.split('&')))
                    self.answer = endpoint.answers.pop(0) if endpoint.answers else ok(len(endpoint.calls))

            def getresponse(self):
                if isinstance(self.answer, Exception):
                    raise self.answer
                status, value = self.answer
                return type('Reply', (), {'status': status, 'read': lambda _, n: json.dumps(value).encode()})()

            def close(self):
                pass

        return Connection()


def ok(n, refresh=None, lifetime=3600):
    value = {'access_token': f'synthetic-access-{n:04d}', 'expires_in': lifetime, 'token_type': 'Bearer',
             'scope': ' '.join(ga.SCOPES)}
    if refresh:
        value['refresh_token'] = refresh
    return 200, value


@pytest.fixture
def access(tmp_path):
    clock = {'now': 1_000_000.0}
    client = tmp_path / 'client.json'
    client.write_text(json.dumps({'installed': {'client_id': CLIENT_ID, 'client_secret': 'synthetic-client-secret'}}))
    store = keychain.MemoryStore()
    endpoint = Endpoint()
    made = ga.GmailAccess(tmp_path, store=store, clock=lambda: clock['now'], connection_factory=endpoint)
    made.connect(ACCOUNT, client, CLIENT_ID, REFRESH, 'synthetic-access-0000', clock['now'] + 3600)
    return made, store, endpoint, clock


def test_connect_keeps_the_refresh_token_out_of_every_file(access, tmp_path):
    made, store, _, _ = access
    files = [p for p in tmp_path.rglob('*') if p.is_file()]
    assert all(REFRESH not in p.read_text(errors='ignore') for p in files)
    assert store.get(keychain.target(ACCOUNT, CLIENT_ID)) == REFRESH
    assert json.loads(made.token_path.read_text()) == {'access_token': 'synthetic-access-0000', 'expires_at': 1_003_600.0}
    status = made.status()
    assert status['persistent'] and status['state'] == 'ok' and REFRESH not in json.dumps(status)


def test_refreshes_only_near_expiry_and_keeps_or_rotates_the_refresh_token(access):
    made, store, endpoint, clock = access
    assert made.ensure() == (True, None) and endpoint.calls == []  # an hour left: nothing to do
    clock['now'] += 3600 - 800  # less than 15 minutes left
    assert made.ensure() == (True, None)
    assert endpoint.calls[0]['grant_type'] == 'refresh_token' and endpoint.calls[0]['refresh_token'] == REFRESH
    assert made.valid_for(3500) and store.get(keychain.target(ACCOUNT, CLIENT_ID)) == REFRESH  # kept
    endpoint.answers.append(ok(9, refresh='synthetic-refresh-token-0002'))
    clock['now'] += 3600
    assert made.ensure() == (True, None)
    assert store.get(keychain.target(ACCOUNT, CLIENT_ID)) == 'synthetic-refresh-token-0002'  # rotated
    assert made.status()['refreshes'] == 2


def test_transient_failures_back_off_and_recover_without_a_reconnect(access):
    made, _, endpoint, clock = access
    endpoint.answers[:] = [OSError('network down'), (503, {'error': 'backend'}), ok(3)]
    clock['now'] += 3600 + 60  # expired
    ready, reason = made.ensure()
    assert not ready and 'temporarily' in reason and made.status()['state'] == 'retrying'
    first_retry = made.status()['next_retry_at']
    assert first_retry - clock['now'] == ga.BASE_BACKOFF
    assert made.ensure()[0] is False and len(endpoint.calls) == 1  # waits for the backoff, no extra request
    clock['now'] = first_retry
    made.ensure()
    assert made.status()['failures'] == 2 and made.status()['next_retry_at'] - clock['now'] == 2 * ga.BASE_BACKOFF
    clock['now'] = made.status()['next_retry_at']
    assert made.ensure() == (True, None) and made.status()['state'] == 'ok' and made.status()['failures'] == 0
    # The backoff is bounded.
    config = made.config()
    made._save({**config, 'failures': 30})
    endpoint.answers[:] = [OSError('again')]
    clock['now'] += 4000
    made.ensure()
    assert made.status()['next_retry_at'] - clock['now'] == ga.MAX_BACKOFF


def test_a_revoked_grant_requires_reconnecting_and_stops_retrying(access):
    made, store, endpoint, clock = access
    endpoint.answers[:] = [(400, {'error': 'invalid_grant', 'error_description': 'Token has been revoked.'})]
    clock['now'] += 3600
    ready, reason = made.ensure()
    assert not ready and 'reconnect' in reason and made.status()['state'] == 'reconnect_required'
    clock['now'] += 10_000
    assert made.ensure()[0] is False and len(endpoint.calls) == 1  # no retry loop against a revoked grant
    made.connect(ACCOUNT, made.config()['client_file'], CLIENT_ID, 'synthetic-refresh-token-0003', 'synthetic-access-new',
                 clock['now'] + 3600)
    assert made.ensure() == (True, None) and made.status()['state'] == 'ok'
    made.disconnect()
    assert not made.configured() and store.values == {} and not made.token_path.exists()


def test_concurrent_callers_share_one_refresh(access):
    made, _, endpoint, clock = access
    clock['now'] += 3600 - 60
    results = []
    workers = [threading.Thread(target=lambda: results.append(made.ensure())) for _ in range(6)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(30)
    assert results == [(True, None)] * 6 and len(endpoint.calls) == 1


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows Credential Manager')
def test_the_windows_credential_manager_round_trip_with_a_synthetic_value():
    store = keychain.WindowsStore()
    name = f'{keychain.PREFIX}/test-{uuid.uuid4().hex}@example.org/synthetic-client'
    try:
        assert store.get(name) is None
        store.set(name, 'synthetic-value-not-a-secret')
        assert store.get(name) == 'synthetic-value-not-a-secret'
        store.set(name, 'synthetic-value-replaced')
        assert store.get(name) == 'synthetic-value-replaced'
    finally:
        store.delete(name)
    assert store.get(name) is None
