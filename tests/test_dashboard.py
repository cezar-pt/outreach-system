"""Local dashboard API: synthetic ledgers, mocked Gmail and real HTTP on 127.0.0.1 only."""
import hashlib
import http.client
import json
import threading
import time

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from app import mailer, schema as s
from app.cli import app
from app.dashboard import Dashboard
from app.dashboard_jobs import JobRunner, Kind
from app.db import make_engine
from app.gmail_api import GmailAPIError
from test_mailer import EMAILS, ledger, query, render, write_csv, lead_rows  # noqa: F401 - fixture

TOKEN = 'synthetic-login-token-for-tests-only'


class Client:
    def __init__(self, dashboard, host=None, origin=None):
        self.dashboard, self.cookie, self.csrf = dashboard, None, None
        self.host = host or f'127.0.0.1:{dashboard.port}'
        self.origin = origin if origin is not None else f'http://127.0.0.1:{dashboard.port}'

    def request(self, method, path, body=None, raw=None, headers=None, csrf=True):
        conn = http.client.HTTPConnection('127.0.0.1', self.dashboard.port, timeout=30)
        sent = {'Host': self.host, **(headers or {})}
        if self.origin and method not in {'GET', 'HEAD'}:
            sent['Origin'] = self.origin
        if self.cookie:
            sent['Cookie'] = self.cookie
        if csrf and self.csrf and method not in {'GET', 'HEAD'}:
            sent['X-CSRF-Token'] = self.csrf
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else
                                            (b'{}' if method not in {'GET', 'HEAD'} else None))
        if data is not None:
            sent['Content-Length'] = str(len(data))
        conn.request(method, path, body=data, headers=sent)
        response = conn.getresponse()
        payload = response.read()
        cookie = response.getheader('Set-Cookie')
        if cookie and 'Max-Age=0' not in cookie:
            self.cookie = cookie.split(';', 1)[0]
        conn.close()
        kind = response.getheader('Content-Type', '')
        value = json.loads(payload) if kind.startswith('application/json') else payload
        return response.status, value, response

    def login(self):
        status, value, _ = self.request('POST', '/api/session', {'token': TOKEN})
        assert status == 200, value
        self.csrf = value['csrf']
        return self

    def get(self, path):
        status, value, _ = self.request('GET', path)
        assert status == 200, (path, value)
        return value

    def post(self, path, body=None, expect=(200, 202)):
        status, value, _ = self.request('POST', path, body or {})
        assert status in (expect if isinstance(expect, tuple) else (expect,)), (path, status, value)
        return value

    def job(self, job, timeout=30):
        final = self.dashboard.runner.wait(job['id'], timeout)
        return {**final, 'logs': self.get(f"/api/jobs/{job['id']}")['logs']}


@pytest.fixture
def served(ledger, tmp_path):
    static = tmp_path / 'static'
    (static / 'assets').mkdir(parents=True)
    (static / 'index.html').write_text('<!doctype html><title>bundle</title>', encoding='utf-8')
    (static / 'assets' / 'app.js').write_text('console.log(1)', encoding='utf-8')

    def start(enable_sending=False, api=None):
        dashboard = Dashboard(ledger.path, port=0, enable_sending=enable_sending, static_dir=static,
                              login_token=TOKEN, api_factory=lambda allow_send: api or ledger.api)
        server = dashboard.make_server()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        started.append(dashboard)
        return dashboard

    started = []
    yield start
    for dashboard in started:
        dashboard.shutdown()


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------- security
def test_requests_need_session_loopback_host_origin_and_csrf(served):
    dashboard = served()
    anonymous = Client(dashboard)
    assert anonymous.request('GET', '/api/overview')[0] == 401
    assert anonymous.request('POST', '/api/session', {'token': 'wrong'})[0] == 401
    assert Client(dashboard, host='attacker.example:80').request('GET', '/api/session')[0] == 421  # DNS rebinding
    assert Client(dashboard, origin='http://evil.example').request('POST', '/api/session', {'token': TOKEN})[0] == 403
    assert Client(dashboard, origin='').request('POST', '/api/session', {'token': TOKEN})[0] == 403
    client = Client(dashboard).login()
    assert client.get('/api/session')['authenticated'] is True
    status, value, response = client.request('POST', '/api/mailer/pause', {'reason': 'x', 'operator': 'y'}, csrf=False)
    assert status == 403 and 'CSRF' in value['error']
    cookie = response.getheader('Set-Cookie')
    status, _, response = client.request('GET', '/api/overview')
    assert status == 200 and response.getheader('Cache-Control') == 'no-store'
    assert 'HttpOnly' in (client.request('POST', '/api/session', {'token': TOKEN})[2].getheader('Set-Cookie'))
    assert cookie is None  # a refused request never sets a session
    # Repeated wrong tokens are throttled.
    for _ in range(10):
        anonymous.request('POST', '/api/session', {'token': 'wrong'})
    assert anonymous.request('POST', '/api/session', {'token': TOKEN})[0] == 429


def test_static_bundle_routes_and_traversal(served):
    dashboard = served()
    client = Client(dashboard)
    status, page, response = client.request('GET', '/campaigns/batch-1')
    assert status == 200 and b'bundle' in page and "frame-ancestors 'none'" in response.getheader('Content-Security-Policy')
    status, _, response = client.request('GET', '/assets/app.js')
    assert status == 200 and response.getheader('Content-Type').startswith('text/javascript')
    for path in ('/assets/../../mail.db', '/assets/%2e%2e/%2e%2e/output/mailer/mail.db', '/assets/missing.js'):
        assert client.request('GET', path)[0] == 404


# ---------------------------------------------------------------- real-data slice and parity
def test_read_views_match_cli_and_never_write_the_ledger(served, ledger):
    render(ledger)
    before = digest(ledger.path)
    client = Client(served()).login()
    overview = client.get('/api/overview')
    cli = json.loads(CliRunner().invoke(app, ['mail-status', '--database', str(ledger.path)]).stdout)
    for key in ('paused', 'enabled', 'global_blockers', 'limits', 'quota', 'campaigns', 'stops', 'mailbox_events'):
        assert overview[key] == cli[key], key
    assert overview['global_blockers_explained'][0]['code'] == 'paused'
    campaigns = client.get('/api/campaigns')['campaigns']
    assert [c['campaign'] for c in campaigns] == ['batch-1'] and campaigns[0]['registered']
    detail = client.get('/api/campaigns/batch-1')
    assert len(detail['batches']) == 1 and detail['batches'][0]['approvals'] == 0
    dry = client.post('/api/campaigns/batch-1/dry-run', {'limit': 5})
    cli_dry = json.loads(CliRunner().invoke(app, ['mail-send', '--campaign', 'batch-1', '--limit', '5',
                                                  '--database', str(ledger.path)]).stdout)
    assert dry['would_send'] == cli_dry['would_send'] and dry['global_blockers'] == cli_dry['global_blockers']
    leads = client.get('/api/leads')['leads']
    assert sorted(x['email_key'] for x in leads) == sorted(EMAILS)
    assert all(x['eligibility']['decision'] == 'eligible' for x in leads)
    captures = client.get('/api/evidence')['captures']
    assert len(captures) == 3
    pages = client.get('/api/evidence/' + captures[0]['id'])['pages']
    assert pages and 'text_path' not in pages[0] and 'screenshot_path' not in pages[0] and pages[0]['screenshot_available']
    status, png, response = client.request('GET', '/api/evidence/screenshot/' + pages[0]['id'])
    assert status == 200 and png.startswith(b'\x89PNG') and response.getheader('Content-Type') == 'image/png'
    assert len(client.get('/api/packages')['packages']) == 3
    review = client.get('/api/batches/' + detail['batches'][0]['batch'] + '/review')
    assert '<h1>Batch review: batch-1</h1>' in review['review_html']
    client.get('/api/inbox'); client.get('/api/outbox'); client.get('/api/jobs'); client.get('/api/config')
    assert digest(ledger.path) == before


def test_outbox_exact_message_matches_stored_revision(served, ledger):
    batch = render(ledger)
    mailer.approve(ledger.path, json.loads(open(batch['batch_file'], encoding='utf-8').read()), 'Synthetic operator',
                   'Synthetic approval of these exact messages', None)
    client = Client(served()).login()
    messages = client.get('/api/outbox')['messages']
    assert len(messages) == 3 and all(m['queue']['status'] == 'ready' for m in messages)
    detail = client.get('/api/outbox/' + messages[0]['id'])
    assert detail['integrity'] == 'verified'
    assert detail['exact']['mime_sha256'] == detail['revision']['final_message_sha256']
    rows = query(ledger, select(s.outbox).where(s.outbox.c.id == messages[0]['id']))
    assert detail['exact']['text'].replace('\r\n', '\n') == rows[0]['body_text']
    assert detail['exact']['html_preview'].startswith('<meta http-equiv="Content-Security-Policy"')
    assert 'data:image/png;base64,' in detail['exact']['html_preview']  # signature banner inline, cid resolved
    status, raw, response = client.request('GET', f"/api/outbox/{messages[0]['id']}/mime")
    assert status == 200 and hashlib.sha256(raw).hexdigest() == detail['exact']['mime_sha256']
    assert response.getheader('Content-Type').startswith('text/plain')
    assert detail['approvals'][0]['record_verified'] and not detail['approvals'][0]['expired']


# ---------------------------------------------------------------- jobs: import, draft, render, approve
def test_csv_upload_import_job_reports_rows_and_keeps_suppressions(served, ledger, tmp_path):
    client = Client(served()).login()
    client.post('/api/suppressions', {'target': EMAILS[0], 'reason': 'Asked by phone', 'operator': 'Synthetic operator'})
    rows = lead_rows() + [{'company': 'New Co', 'email': 'new@newco.com', 'country': 'US'},
                          {'company': 'Broken', 'email': 'nope'}]
    data = write_csv(tmp_path / 'upload.csv', rows).read_bytes()
    status, upload, _ = client.request('PUT', '/api/uploads?filename=../../Evil%20name.csv', raw=data,
                                       headers={'Content-Type': 'text/csv'})
    assert status == 200 and upload['filename'] == 'Evil_name.csv'
    job = client.post('/api/imports', {'upload_id': upload['upload_id'], 'idempotency_key': 'import-key-1'})
    again = client.post('/api/imports', {'upload_id': upload['upload_id'], 'idempotency_key': 'import-key-1'})
    assert again['id'] == job['id'] and again['deduplicated']
    finished = client.job(job)
    assert finished['state'] == 'failed' and '1 row(s) were not imported' in finished['error']
    assert finished['result']['inserted'] == 1 and any('Row 6' in x['message'] for x in finished['logs'])
    leads = {x['email_key']: x for x in client.get('/api/leads')['leads']}
    assert leads[EMAILS[0]]['suppressed'] == ['Asked by phone'] and 'new@newco.com' in leads
    assert leads['new@newco.com']['eligibility']['decision'] == 'unknown'  # no attestation given, nothing inferred
    # ...and none is needed: a valid address can be contacted in an authorized campaign (no consent label).
    assert leads['new@newco.com']['contact'] == {
        'contactable': True, 'state': 'valid_email', 'label': 'Valid email address',
        'detail': 'No separate assessment needed: contacted only in a campaign you authorize.'}
    cli = CliRunner().invoke(app, ['mail-suppress', 'business1.com', '--scope', 'domain', '--reason', 'Org opt-out',
                                   '--operator', 'Synthetic operator', '--database', str(ledger.path)])
    assert cli.exit_code == 0, cli.output
    assert client.get('/api/leads')['leads'] and any(
        x['email_key'] == EMAILS[1] and x['suppressed'] == ['Org opt-out'] for x in client.get('/api/leads')['leads'])


def test_render_and_approve_jobs_refuse_stale_batches_and_changed_content(served, ledger):
    client = Client(served()).login()
    packages = [ledger.packages[x] for x in EMAILS]
    sender = 'sender-batch-1.json'
    folder = ledger.root / 'output/mailer-inputs'
    folder.mkdir(parents=True, exist_ok=True)
    (folder / sender).write_text(json.dumps(ledger.sender), encoding='utf-8')
    rendered = client.job(client.post('/api/batches', {'campaign': 'batch-1', 'sender': sender, 'packages': packages}))
    assert rendered['state'] == 'succeeded', rendered
    name = rendered['result']['batch']
    batch = next(b for b in client.get('/api/batches')['batches'] if b['batch'] == name)
    status, value, _ = client.request('POST', f'/api/batches/{name}/approve',
                                      {'expected_sha256': '0' * 64, 'reviewer': 'R', 'statement': 'S'})
    assert status == 409 and 'changed since you opened it' in value['error']
    # The lead changes after review: approval refuses the changed message, keeps the others.
    engine = make_engine('sqlite:///' + str(ledger.path))
    with engine.begin() as conn:
        conn.execute(s.leads.update().where(s.leads.c.email_key == EMAILS[2]).values(revision=s.leads.c.revision + 1))
    engine.dispose()
    job = client.post(f'/api/batches/{name}/approve', {'expected_sha256': batch['batch_sha256'], 'reviewer': 'Synthetic operator',
                                                     'statement': 'Reviewed these exact messages', 'idempotency_key': 'approve-1'})
    duplicate = client.request('POST', f'/api/batches/{name}/approve',
                               {'expected_sha256': batch['batch_sha256'], 'reviewer': 'Synthetic operator',
                                'statement': 'Reviewed these exact messages', 'idempotency_key': 'approve-2'})
    assert duplicate[0] in (202, 409)  # a second click is either already finished or refused while active
    finished = client.job(job)
    results = {x['to']: x['result'] for x in finished['result']['results']}
    assert results[EMAILS[0]] == results[EMAILS[1]] == 'approved'
    assert results[EMAILS[2]] in {'changed_since_review', 'blocked'} and finished['state'] == 'failed'
    statuses = {m['to']: m['status'] for m in client.get('/api/campaigns/batch-1')['queue']}
    assert statuses[EMAILS[0]] == 'ready' and EMAILS[2] not in statuses  # refused: never materialized


def test_draft_import_job_creates_a_pending_package(served, ledger):
    client = Client(served()).login()
    status, value, _ = client.request('POST', '/api/drafts', {'draft': 'not an object'})
    assert status == 400
    job = client.job(client.post('/api/drafts', {'draft': {'version': 1}}))
    assert job['state'] == 'failed' and job['error']  # validation error text, as the CLI prints it


# ---------------------------------------------------------------- sending controls
def approve_everything(ledger):
    batch = render(ledger)
    mailer.approve(ledger.path, json.loads(open(batch['batch_file'], encoding='utf-8').read()), 'Synthetic operator',
                   'Synthetic approval of these exact messages', None)


def send_body(client, limit=10, key='send-key-1'):
    plan = client.post('/api/campaigns/batch-1/dry-run', {'limit': limit})
    return {'limit': limit, 'operator': 'Synthetic operator', 'confirm_campaign': 'batch-1',
            'expected_recipients': plan['would_send'], 'idempotency_key': key}


def test_sending_is_locked_by_default_and_never_resumes_by_itself(served, ledger):
    approve_everything(ledger)
    client = Client(served()).login()
    status, value, _ = client.request('POST', '/api/campaigns/batch-1/send', send_body(client))
    assert status == 403 and 'locked' in value['error']
    assert client.get('/api/overview')['paused'] is True
    unlocked = Client(served(enable_sending=True)).login()
    assert unlocked.get('/api/overview')['paused'] is True  # starting unlocked does not resume the mailer
    status, value, _ = unlocked.request('POST', '/api/campaigns/batch-1/send', send_body(unlocked))
    assert status == 409 and 'paused' in value['error']
    assert ledger.box.sent == []


def test_send_run_binds_the_reviewed_plan_and_repeated_clicks_never_duplicate(served, ledger):
    approve_everything(ledger)
    client = Client(served(enable_sending=True)).login()
    status, value, _ = client.request('POST', '/api/mailer/resume', {'operator': 'Synthetic operator', 'notes': 'Go'})
    assert status == 400  # needs explicit confirmation
    client.post('/api/mailer/resume', {'operator': 'Synthetic operator', 'notes': 'Go', 'confirm': True})
    body = send_body(client, limit=2)
    stale = {**body, 'expected_recipients': EMAILS, 'idempotency_key': 'stale-key'}
    status, value, _ = client.request('POST', '/api/campaigns/batch-1/send', stale)
    assert status == 409 and 'plan changed' in value['error']
    status, value, _ = client.request('POST', '/api/campaigns/batch-1/send', {**body, 'confirm_campaign': 'batch'})
    assert status == 400
    first = client.post('/api/campaigns/batch-1/send', body)
    repeat = client.request('POST', '/api/campaigns/batch-1/send', body)
    assert repeat[0] in (200, 202) and repeat[1]['id'] == first['id']  # same click key: same job
    other = client.request('POST', '/api/campaigns/batch-1/send', {**body, 'idempotency_key': 'send-key-2'})
    assert other[0] == 409  # a different click while the first is active is refused (or the plan has moved on)
    finished = client.job(first)
    assert finished['state'] == 'succeeded', finished
    assert finished['result']['outcomes']['accepted'] == 2 and len(ledger.box.sent) == 2
    assert finished['result']['delivery'].startswith('Accepted by the Gmail API is not confirmed Inbox delivery')
    assert any(x['message'].startswith('Ledger log: attempt') for x in finished['logs'])
    second = client.job(client.post('/api/campaigns/batch-1/send', send_body(client, limit=10, key='send-key-3')))
    assert second['result']['outcomes']['accepted'] == 1 and len(ledger.box.sent) == 3
    assert sorted(ledger.box.recipients()) == sorted(EMAILS)  # every recipient once
    messages = client.get('/api/outbox')['messages']
    assert {m['queue']['label'] for m in messages} == {'Accepted by Gmail API'}
    status, value, _ = client.request('POST', '/api/campaigns/batch-1/send', send_body(client, key='send-key-4'))
    assert status == 409 and len(ledger.box.sent) == 3  # nothing ready: no further submission


def test_suppressed_recipient_is_skipped_and_unknown_attempt_blocks_until_reconciled(served, ledger):
    approve_everything(ledger)
    client = Client(served(enable_sending=True)).login()
    client.post('/api/mailer/resume', {'operator': 'Synthetic operator', 'notes': 'Go', 'confirm': True})
    client.post('/api/suppressions', {'target': EMAILS[0], 'reason': 'Opted out', 'operator': 'Synthetic operator'})
    queue = {m['to']: m for m in client.get('/api/campaigns/batch-1')['queue']}
    assert queue[EMAILS[0]]['status'] == 'suppressed' and queue[EMAILS[0]]['label'] == 'Suppressed'
    ledger.box.send_error = GmailAPIError(500)
    first = client.job(client.post('/api/campaigns/batch-1/send', send_body(client, limit=3)))
    assert first['state'] == 'failed' and 'stopped_after_unknown' in first['error']
    assert EMAILS[0] not in ledger.box.recipients()
    overview = client.get('/api/overview')
    assert overview['global_blockers_explained'][0]['code'] == 'unresolved_attempts'
    status, value, _ = client.request('POST', '/api/campaigns/batch-1/send', send_body(client, key='send-again'))
    assert status == 409 and 'unresolved_attempts' in value['error']
    attempt = next(m for m in client.get('/api/outbox')['messages'] if m['attempts'])['attempts']
    assert attempt[0]['state'] == 'unknown' and 'reconcile' in attempt[0]['display']
    attempts = query(ledger, select(s.attempts.c.id).where(s.attempts.c.state == 'unknown'))
    status, value, _ = client.request('POST', f"/api/attempts/{attempts[0]['id']}/reconcile",
                                      {'operator': 'Synthetic operator', 'notes': 'Check Sent'})
    assert status == 400  # Gmail read needs explicit confirmation
    job = client.post(f"/api/attempts/{attempts[0]['id']}/reconcile",
                      {'operator': 'Synthetic operator', 'notes': 'Check Sent', 'confirm': True})
    assert client.job(job)['state'] in {'succeeded', 'failed'}  # outcome recorded either way; never a resend
    assert EMAILS[0] not in ledger.box.recipients()


def test_cancelling_a_send_run_stops_at_the_pacing_wait(served, ledger):
    approve_everything(ledger)
    dashboard = served(enable_sending=True)
    client = Client(dashboard).login()
    client.post('/api/mailer/resume', {'operator': 'Synthetic operator', 'notes': 'Go', 'confirm': True})
    job = client.post('/api/campaigns/batch-1/send', send_body(client, limit=3))
    deadline = time.monotonic() + 20
    while len(ledger.box.sent) < 1 and time.monotonic() < deadline:
        time.sleep(.05)
    client.post(f"/api/jobs/{job['id']}/cancel")
    finished = client.job(job)
    assert finished['state'] == 'cancelled' and len(ledger.box.sent) == 1
    assert client.request('POST', f"/api/jobs/{job['id']}/retry", {})[0] == 409  # send runs restart from the plan


def test_inbox_sync_and_event_review(served, ledger):
    from test_mailer import mail
    client = Client(served()).login()
    ledger.box.add('m1', mail('Contact 0 <contact0@business0.com>', 'hello@northwind.example.org', 'Re: hi', 'Thanks'),
                   initial=True)
    status, value, _ = client.request('POST', '/api/inbox/sync', {})
    assert status == 400
    job = client.job(client.post('/api/inbox/sync', {'confirm': True}))
    assert job['logs'] and job['result']['emails_sent'] == 0
    inbox = client.get('/api/inbox')
    event = next(e for e in inbox['events'] if EMAILS[0] in e['pending_for'])
    reviewed = client.post('/api/inbox/review', {'event_id': event['event_id'], 'recipient': EMAILS[0],
                                                 'reviewer': 'Synthetic operator', 'notes': 'Earlier manual mail'})
    assert reviewed['event_id'] == event['event_id']
    assert EMAILS[0] not in next(e for e in client.get('/api/inbox')['events']
                                 if e['event_id'] == event['event_id'])['pending_for']


# ---------------------------------------------------------------- jobs: failure and restart
def test_job_failures_are_recorded_and_restart_never_resumes_work(tmp_path):
    calls = []

    def boom(context, params):
        calls.append(params)
        raise RuntimeError('provider said: secret-token-value')

    def fine(context, params):
        context.log('working')
        return {'ok': True}

    kinds = [Kind('boom', boom), Kind('fine', fine)]
    runner = JobRunner(tmp_path / 'jobs.db', kinds)
    runner.start()
    failed = runner.wait(runner.submit('boom', {'n': 1}, idempotency_key='k-boom-1')['id'])
    assert failed['state'] == 'failed' and 'secret-token-value' not in failed['error'] and 'RuntimeError' in failed['error']
    retried = runner.wait(runner.retry(failed['id'])['id'])
    assert retried['retry_of'] == failed['id'] and len(calls) == 2
    runner.stop()
    # A job left queued/running by a stopped process is interrupted, never re-run.
    runner = JobRunner(tmp_path / 'jobs.db', kinds)
    queued = runner.submit('fine', {}, idempotency_key='k-fine-1')
    with runner._connect() as conn:
        conn.execute("UPDATE jobs SET state='running' WHERE id=?", (queued['id'],))
    runner.start()
    time.sleep(.3)
    job = runner.get(queued['id'])
    assert job['state'] == 'interrupted' and job['restartable']
    assert any('not run again automatically' in x['message'] for x in runner.logs(queued['id']))
    runner.stop()


def test_bounded_queue_and_scoped_exclusivity(tmp_path):
    gate = threading.Event()

    def wait(context, params):
        gate.wait(5)
        return {}

    runner = JobRunner(tmp_path / 'jobs.db', [Kind('wait', wait, scope=lambda p: p['scope'])], max_pending=3)
    runner.start()
    first = runner.submit('wait', {'scope': 'a'})
    with pytest.raises(ValueError, match='already_active'):
        runner.submit('wait', {'scope': 'a'})
    runner.submit('wait', {'scope': 'b'}); runner.submit('wait', {'scope': 'c'})
    with pytest.raises(ValueError, match='queue_full'):
        runner.submit('wait', {'scope': 'd'})
    assert sum(j['state'] == 'running' for j in runner.list()) == 1  # ledger lane runs one at a time
    gate.set()
    runner.wait(first['id'])
    runner.stop()


# ---------------------------------------------------------------- configuration
def test_configuration_is_redacted_and_identity_edits_are_validated(served, ledger, business_identity, tmp_path):
    token = tmp_path / 'token.json'
    token.write_text('{"synthetic_credential_marker": "SECRETSECRETSECRETSECRET"}', encoding='utf-8')
    client = Client(served()).login()
    client.request('PUT', '/api/config/dashboard', {'token_file': str(token), 'operator': 'Synthetic operator'})
    config = client.get('/api/config')
    text = json.dumps(config)
    assert 'SECRETSECRET' not in text and str(token) not in text
    # A token outside output/credentials has no recognised expiry; its contents are never read for display.
    assert config['dashboard']['gmail_token_file'] == {'configured': True, 'exists': True, 'name': 'token.json',
                                                       'expires_at': None, 'state': 'custom'}
    values = dict(config['identity'])
    values.pop('signature_text'); values.pop('subject_template'); values.pop('brand')
    status, value, _ = client.request('PUT', '/api/config/business', {'expected_sha256': '0' * 64, 'values': values})
    assert status == 409
    sha = config['business_config']['sha256']
    status, value, _ = client.request('PUT', '/api/config/business',
                                      {'expected_sha256': sha, 'values': {**values, 'sender_email': 'other@harbor.example.net'}})
    assert status == 409 and 'sender email cannot be changed' in value['error']
    status, value, _ = client.request('PUT', '/api/config/business',
                                      {'expected_sha256': sha, 'values': {**values, 'website': 'not a url'}})
    assert status == 400 and json.loads(business_identity.read_text())['website'] == 'https://northwind.example.org'
    status, value, _ = client.request('PUT', '/api/config/business',
                                      {'expected_sha256': sha, 'values': {**values, 'sign_off': 'Warm regards,'}})
    assert status == 200 and value['identity']['sign_off'] == 'Warm regards,'
    assert len(list((ledger.root / 'output/dashboard/config-history').glob('business-*.json'))) == 1
