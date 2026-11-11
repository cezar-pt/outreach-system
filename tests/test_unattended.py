"""Unattended operation of an automatic campaign: persistent Gmail access renewed across several token expiries,
credentials surviving a restart, a transient refresh failure recovering by itself, a revoked grant producing a
reconnect state, pauses that a refresh never lifts, one scheduler per workspace, and the background launcher's
graceful stop. Recorded model answers, mocked Gmail delivery, a fake token endpoint and an injected clock only."""
import json
from pathlib import Path
import threading

import pytest
from sqlalchemy import select

from app import automation, keychain, mailer, schema as s
from app.dashboard import Dashboard
from app.gmail_access import GmailAccess
from test_automation import CAMPAIGN, CLOCK, POLICY, clock, drive, sends, world  # noqa: F401 - fixtures
from test_dashboard import TOKEN
from test_gmail_access import ACCOUNT, CLIENT_ID, REFRESH, Endpoint
from test_mailer import EMAILS, ledger, mail, message_id, query  # noqa: F401 - fixture
from test_visual_email import fonts  # noqa: F401 - fixture

T0 = 2_000_000_000.0


def access_for(root, store, endpoint):
    client = Path(root).parent / 'oauth-client.json'
    client.write_text(json.dumps({'installed': {'client_id': CLIENT_ID, 'client_secret': 'synthetic-client-secret'}}))
    return GmailAccess(root, store=store, clock=lambda: CLOCK['now'], connection_factory=endpoint), client


def gmail_work(ran):
    return [j['kind'] for j in ran if j['kind'] in ('auto_send', 'auto_mailbox')]


def test_unattended_campaign_across_token_expiries_restart_failures_revocation_and_pauses(world):
    ledger = world['ledger']
    store, endpoint = keychain.MemoryStore(), Endpoint()
    CLOCK['now'] = T0
    access, client_file = access_for(ledger.root, store, endpoint)
    access.connect(ACCOUNT, client_file, CLIENT_ID, REFRESH, 'synthetic-access-0000', T0 + 3600)
    dashboard, client = world['start'](gmail_access=access)
    limits = {**POLICY['limits'], 'min_interval_seconds': 4000}
    client.post('/api/automation', {**POLICY, 'limits': limits, 'lead_ids': [world['leads'][e] for e in EMAILS]})
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})

    # Generation -> mockups -> email -> package -> pictures -> authorization -> paced send, without any approval.
    drive(dashboard, T0)
    assert ledger.box.recipients() == [EMAILS[0]] and endpoint.calls == []  # the first token is still fresh

    # Token 1 nears expiry: renewed by the scheduler before Gmail work, never inside a send.
    drive(dashboard, T0 + 3000)
    assert len(endpoint.calls) == 1 and access.valid_for(3500)
    assert ledger.box.recipients() == [EMAILS[0]]  # pacing: the next send is due at T0 + 4000

    # Token 2 nears expiry and the refresh fails transiently: no Gmail work without a safe token, nothing sent,
    # no uncertain attempt; after the backoff the refresh succeeds and the paced send goes out.
    endpoint.answers[:] = [OSError('network down')]
    ran = drive(dashboard, T0 + 3000 + 3600 - 100)
    assert gmail_work(ran) == [] and access.status()['state'] == 'retrying'
    assert ledger.box.recipients() == [EMAILS[0]]
    ran = drive(dashboard, T0 + 3000 + 3600 - 100 + 31)
    assert access.status()['state'] == 'ok' and 'auto_send' in gmail_work(ran)
    assert ledger.box.recipients() == [EMAILS[0], EMAILS[2]] and len(endpoint.calls) == 3

    # Restart: the refresh credential survives (OS store + connection record); renewal continues with it.
    dashboard.shutdown()
    access2, _ = access_for(ledger.root, store, endpoint)
    dashboard, client = world['start'](gmail_access=access2)
    assert access2.status()['persistent'] and access2.status()['state'] == 'ok'
    ids = {e: message_id(ledger, e) for e in (EMAILS[0], EMAILS[2])}
    ledger.box.add('r0', mail(EMAILS[0], 'hello@northwind.example.org', 'Re: proposal', 'Interested.',
                              In_Reply_To=ids[EMAILS[0]], References=ids[EMAILS[0]]))
    ledger.box.add('o2', mail(EMAILS[2], 'hello@northwind.example.org', 'Re: proposal', 'unsubscribe',
                              In_Reply_To=ids[EMAILS[2]], References=ids[EMAILS[2]]))
    later = T0 + 6600 + 3600 - 200  # third token nears expiry; reply monitoring continues after the last send
    ran = drive(dashboard, later)
    assert endpoint.calls[-1]['refresh_token'] == REFRESH and 'auto_mailbox' in gmail_work(ran)
    view = client.get('/api/automation')
    counts = view['campaigns'][0]['counts']
    assert counts['sent'] == 2 and counts['replied'] == 1 and counts['opted_out'] == 1
    assert view['campaigns'][0]['run']['state'] == 'running'  # monitoring continues

    # Revoked grant: a clear reconnect state; no retry loop, no Gmail work, the campaign is not paused by it.
    endpoint.answers[:] = [(400, {'error': 'invalid_grant'})]
    calls = len(endpoint.calls)
    ran = drive(dashboard, later + 3600)
    assert gmail_work(ran) == [] and access2.status()['state'] == 'reconnect_required'
    drive(dashboard, later + 3600 + 600)
    assert len(endpoint.calls) == calls + 1
    readiness = client.get('/api/automation')['readiness']
    assert readiness['gmail_access']['state'] == 'reconnect_required' and readiness['gmail_ready'] is False
    assert REFRESH not in json.dumps(readiness) and client.get('/api/automation')['campaigns'][0]['run']['state'] == 'running'

    # Manual pauses stay: a successful reconnect and refresh never resume the campaign or the mailer.
    client.post(f'/api/automation/{CAMPAIGN}/pause', {'operator': 'Synthetic owner', 'reason': 'Holiday'})
    mailer.pause(ledger.path, 'Synthetic pause', 'Synthetic owner')
    access2.connect(ACCOUNT, client_file, CLIENT_ID, 'synthetic-refresh-token-0009', 'synthetic-access-new',
                    later + 3600 + 600)
    CLOCK['now'] = later + 3600 + 600 + 3500
    assert dashboard.gmail_ready() == (True, None) and access2.status()['state'] == 'ok'
    assert dashboard.automation_tick(CLOCK['now']) == []
    assert dashboard.automation.run(CAMPAIGN)['state'] == 'paused' and mailer.status(ledger.path)['paused']

    # Exactly two submissions, both accepted; nothing uncertain, nothing duplicated.
    assert sends(ledger.box) == 2
    assert [a['state'] for a in query(ledger, select(s.attempts))] == ['accepted', 'accepted']


def test_one_scheduler_per_workspace_and_duplicate_start_clicks(world):
    ledger = world['ledger']
    first, client = world['start']()
    second = Dashboard(ledger.path, port=0, login_token=TOKEN, probe_capture=False, scheduler_interval=0,
                       api_factory=lambda allow_send: ledger.api)
    assert second.start_scheduler() is False and second.scheduler_state()['running'] is False
    assert second.automation_tick() == []
    with pytest.raises(ValueError, match='dashboard_already_running'):
        second.serve()
    client.post('/api/automation', {**POLICY, 'lead_ids': [world['leads'][EMAILS[0]]]})
    for _ in range(3):  # repeated Start clicks
        client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    CLOCK['now'] = T0
    jobs = [first.automation_tick(T0) for _ in range(3)]  # repeated ticks (the read may finish between them)
    work = [(j['kind'], json.dumps(j['params'], sort_keys=True)) for batch in jobs for j in batch]
    submitted = [j['id'] for batch in jobs for j in batch]
    # Never the same work twice: a repeated tick gets the existing job back (idempotency key and job scope).
    assert len(set(work)) == len(set(submitted)) and sum(k == 'auto_mailbox' for k, _ in set(work)) == 1
    for job in set(submitted):
        first.runner.wait(job, 60)
    drive(first, T0)
    drive(first, T0 + 30)
    assert ledger.box.recipients() == [EMAILS[0]] and sends(ledger.box) == 1
    first.shutdown()
    assert second.start_scheduler() is True  # the lock is free once the first process ends
    second.shutdown()


def test_background_mode_records_the_instance_outside_the_project_and_stops_gracefully(world, tmp_path_factory,
                                                                                         monkeypatch):
    from app import instance
    monkeypatch.setenv('OUTREACH_INSTANCE_DIR', str(tmp_path_factory.mktemp('instances')))
    ledger = world['ledger']
    dashboard = Dashboard(ledger.path, port=0, login_token=TOKEN, probe_capture=False, scheduler_interval=0,
                          api_factory=lambda allow_send: ledger.api)
    done = threading.Event()
    threading.Thread(target=lambda: (dashboard.serve(background=True), done.set()), daemon=True).start()
    record = instance.instance_dir(ledger.root) / 'instance.json'
    for _ in range(100):
        if record.is_file():
            break
        threading.Event().wait(.1)
    value = json.loads(record.read_text())
    assert value['port'] == dashboard.port and value['login'].endswith(TOKEN)
    assert not str(record).startswith(str(ledger.root))  # outside the project folder
    second = Dashboard(ledger.path, port=0, login_token=TOKEN, probe_capture=False, scheduler_interval=0,
                       api_factory=lambda allow_send: ledger.api)
    with pytest.raises(ValueError, match='dashboard_already_running'):
        second.serve(background=True)
    (record.parent / 'stop.request').write_text('stop')
    assert done.wait(30) and not record.exists()
