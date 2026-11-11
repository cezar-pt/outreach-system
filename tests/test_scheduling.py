"""Timing and scheduling of automatic campaigns with controlled clocks (no real waiting): both timers accept 10 seconds,
saved policies keep their values, sends follow the binding constraint (campaign spacing and daily limit, mailbox-wide
pacing, provider backoff, a paused mailer) without an extra interval after slow preparation, preparation continues
while sends wait, mailbox reading has its own shared schedule, Retry-After and temporary errors back off, the
mailbox pacing can be changed (renewing approvals) and the skip classification and recovery. Synthetic data and
mocked Gmail only."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import automation, mailer, schema as s
from app.db import make_engine
from app.gmail_api import GmailAPIError
from app.gmail_transport import retry_after_seconds
from test_automation import CAMPAIGN, CLOCK, POLICY, clock, drive, sends, world  # noqa: F401 - fixtures
from test_mailer import EMAILS, approve_all, ledger, query, render, send  # noqa: F401 - fixtures
from test_visual_email import fonts  # noqa: F401 - fixture

T0 = 2_000_000_000.0


def store_with(tmp_path, limits=None, statuses=('pending',), stages=None, name='timing'):
    """A store with one saved policy (as an older version wrote it: no preparation_slots) and leads."""
    store = automation.Store(tmp_path)
    base = {'max_design_runs': 2, 'max_text_runs': 2, 'daily_sends': 20, 'min_interval_seconds': 60,
            'poll_interval_seconds': 240, 'authorization_days': 7, 'monitor_days': 30}
    record = automation._json({'version': 1, 'campaign': name, 'limits': {**base, **(limits or {})},
                               'lead_ids': [f'l{i}' for i in range(len(statuses))]})
    with store.connect() as conn:
        conn.execute('INSERT INTO policies VALUES (?,?,?,?,?)', (name, 1, record, automation.sha(record), 0))
        conn.execute("INSERT INTO runs (campaign, version, state, updated_at, last_poll_at) VALUES (?,1,'running',0,?)",
                     (name, T0 - 30))
        for i, status in enumerate(statuses):
            stage = (stages or {}).get(i, 'send' if status == 'ready' else 'check')
            conn.execute('INSERT INTO leads (campaign, lead_id, position, company, email, stage, status, attempts, '
                         "data, updated_at) VALUES (?, ?, ?, 'C', ?, ?, ?, '{}', '{}', 0)",
                         (name, f'l{i}', i, f'c{i}@business{i}.com', stage, status))
    return store


def record_send(store, at, campaign='timing', state='accepted'):
    with store.connect() as conn:
        conn.execute('INSERT INTO sends (attempt_id, campaign, lead_id, state, at) VALUES (?,?,?,?,?)',
                     (f'a{at}', campaign, 'l0', state, at))


# ---------------------------------------------------------------- limits and saved policies
@pytest.mark.parametrize('key', ['min_interval_seconds', 'poll_interval_seconds'])
def test_both_timers_accept_10_seconds_and_refuse_less(world, key):  # noqa: F811
    dashboard, client = world['start']()
    ids = [world['leads'][e] for e in EMAILS[:1]]
    status, refused, _ = client.request('POST', '/api/automation', {**POLICY, 'lead_ids': ids,
                                                                    'limits': {**POLICY['limits'], key: 9}})
    assert status == 400 and f'{key} is a whole number from 10' in json.dumps(refused)
    saved = client.post('/api/automation', {**POLICY, 'lead_ids': ids, 'limits': {**POLICY['limits'], key: 10}})
    assert saved['limits'][key] == 10
    view = client.get('/api/automation')
    assert view['limits'][key]['min'] == 10 and view['limits']['preparation_slots'] == {'min': 1, 'max': 3, 'default': 2}


def test_a_saved_policy_keeps_its_values_and_gets_defaults_only_for_new_settings(tmp_path):
    store = store_with(tmp_path, statuses=('pending', 'pending', 'pending'))
    before = store.policy('timing')
    assert 'preparation_slots' not in before['limits']
    jobs = automation.plan(store, 'timing', T0, {}, True, True, {'last_poll_at': T0 - 10})
    assert store.policy('timing') == before  # read, never rewritten (its sha256 still verifies)
    assert len([j for j in jobs if j[0] == 'auto_finish']) == 2  # the default of 2 preparation slots applies


# ---------------------------------------------------------------- the send schedule
def test_the_campaign_spacing_counts_from_the_previous_send_and_adds_nothing_after_slow_preparation(tmp_path):
    store = store_with(tmp_path, limits={'min_interval_seconds': 10}, statuses=('ready',))
    policy = store.policy('timing')
    record_send(store, T0)
    early = automation.send_schedule(store, 'timing', policy, {}, T0 + 4)
    assert early == {**early, 'at': T0 + 10, 'reason': 'campaign_spacing', 'due': False}
    # Preparation finished long after the slot: the message goes now, not ten seconds after it was ready.
    late = automation.send_schedule(store, 'timing', policy, {}, T0 + 300)
    assert late['due'] and late['at'] == T0 + 300 and late['reason'] is None


def test_the_binding_constraint_is_the_latest_of_campaign_mailbox_and_backoff(tmp_path):
    store = store_with(tmp_path, limits={'min_interval_seconds': 10, 'daily_sends': 2}, statuses=('ready',))
    policy = store.policy('timing')
    record_send(store, T0)
    mailbox = {'next_allowed_at': T0 + 120, 'binding': 'mailbox_window'}
    assert automation.send_schedule(store, 'timing', policy, mailbox, T0 + 5)['reason'] == 'mailbox_window'
    assert automation.send_schedule(store, 'timing', policy, {**mailbox, 'backoff_until': T0 + 600},
                                    T0 + 5) == {**automation.send_schedule(store, 'timing', policy, {
                                        **mailbox, 'backoff_until': T0 + 600}, T0 + 5), 'at': T0 + 600,
                                        'reason': 'provider_backoff'}
    record_send(store, T0 + 20)  # two sends in 24 hours: the campaign's daily limit binds
    daily = automation.send_schedule(store, 'timing', policy, {}, T0 + 30)
    assert daily['reason'] == 'campaign_daily' and daily['at'] == T0 + 86400
    paused = automation.send_schedule(store, 'timing', policy, {'paused': True}, T0 + 30)
    assert paused['at'] is None and paused['reason'] == 'mailer_paused' and not paused['due']


def test_preparation_continues_while_a_ready_message_waits_and_the_reason_is_shown(tmp_path):
    store = store_with(tmp_path, limits={'min_interval_seconds': 10}, statuses=('ready', 'pending', 'pending', 'pending'))
    record_send(store, T0)
    mailbox = {'last_poll_at': T0, 'next_allowed_at': T0 + 120, 'binding': 'mailbox_window'}
    jobs = automation.plan(store, 'timing', T0 + 5, {}, True, True, mailbox)
    kinds = [j[0] for j in jobs]
    assert 'auto_send' not in kinds and kinds.count('auto_finish') == 2  # two contacts start, the third waits a slot
    run = store.run('timing')
    assert run['next_send_at'] == T0 + 120 and run['next_send_reason'] == 'mailbox_window'
    # At the slot the send is submitted; preparation of the others is not delayed by it.
    busy = {f'job{i}': {'state': 'running'} for i in (1, 2)}
    for i in (1, 2):
        store.update_lead('timing', f'l{i}', job_id=f'job{i}', status='active')
    jobs = automation.plan(store, 'timing', T0 + 121, busy, True, True, {**mailbox, 'next_allowed_at': None})
    assert [j[0] for j in jobs] == ['auto_send'] and store.run('timing')['next_send_at'] is None


def test_each_step_runs_in_the_lane_of_its_resource(tmp_path, world):  # noqa: F811
    stages = {i: stage for i, stage in enumerate(automation.STAGES)}
    store = store_with(tmp_path, statuses=('pending',) * len(stages), stages=stages,
                       limits={'preparation_slots': 3})
    jobs = automation.plan(store, 'timing', T0, {}, True, True, {'last_poll_at': T0})
    by_stage = {params['stage']: kind for kind, params, _ in jobs}
    assert by_stage['evidence'] == 'auto_capture' and by_stage['mockups'] == 'auto_prepare'
    assert by_stage['raster'] == 'auto_render' and by_stage['authorize'] == 'auto_finish'
    dashboard, _ = world['start']()
    lanes = {k.name: k.lane for k in dashboard.runner.kinds.values()}
    assert lanes['auto_capture'] == 'capture' and lanes['auto_prepare'] == 'ai' and lanes['auto_render'] == 'local'
    assert lanes['auto_send'] == lanes['auto_mailbox'] == lanes['poll_inbox'] == 'gmail'  # never behind ledger work


# ---------------------------------------------------------------- mailbox reading
def test_mailbox_reading_has_its_own_shared_schedule(tmp_path):
    store = store_with(tmp_path, limits={'poll_interval_seconds': 10, 'min_interval_seconds': 3600},
                       statuses=('sent', 'ready'))
    record_send(store, T0)
    # Another campaign read the shared mailbox 4 s ago: no read yet, and the send still waits for its own slot.
    jobs = automation.plan(store, 'timing', T0 + 20, {}, True, True, {'last_poll_at': T0 + 16})
    assert jobs == []
    jobs = automation.plan(store, 'timing', T0 + 27, {}, True, True, {'last_poll_at': T0 + 16})
    assert [j[0] for j in jobs] == ['auto_mailbox']  # polling follows its 10 s interval, sending its hour
    # During a provider backoff neither reading nor sending is scheduled.
    assert automation.plan(store, 'timing', T0 + 27, {}, True, True,
                           {'last_poll_at': T0 + 16, 'backoff_until': T0 + 60}) == []


def test_one_read_serves_every_campaign_and_errors_back_off(tmp_path, monkeypatch):
    store = store_with(tmp_path, name='one', statuses=('sent',))
    store_with(tmp_path, name='two', statuses=('sent',))
    calls = []
    monkeypatch.setattr(mailer, 'poll', lambda ledger, api: calls.append(ledger) or
                        {'coverage': 'fresh', 'new_events': 0, 'poll_state': 'complete'})
    monkeypatch.setattr(automation, '_apply_stops', lambda services, store, campaign: None)
    import app.dashboard_views as views
    from contextlib import contextmanager

    @contextmanager
    def no_attempts(path):
        yield SimpleNamespace(execute=lambda *a: SimpleNamespace(all=lambda: [])), None
    monkeypatch.setattr(views, 'reading', no_attempts)
    services = SimpleNamespace(ledger='ledger', api=lambda send: None)
    result = automation.mailbox(services, store, ['one', 'two'], print)
    assert calls == ['ledger'] and result['campaigns'] == ['one', 'two']
    assert store.run('one')['last_poll_at'] == store.run('two')['last_poll_at'] == CLOCK['now']
    # Gmail asks to wait: Retry-After is honoured; without it the wait doubles from 60 s, at most an hour.
    monkeypatch.setattr(mailer, 'poll', lambda ledger, api: (_ for _ in ()).throw(GmailAPIError(429, 120)))
    with pytest.raises(GmailAPIError):
        automation.mailbox(services, store, ['one'], print)
    assert store.mailbox_state()['backoff_until'] == CLOCK['now'] + 120
    until, _ = store.provider_error(GmailAPIError(503), 'mailbox read', now=T0)
    assert until == T0 + 120  # second failure in a row: 60 s doubled
    store.provider_ok()
    assert store.mailbox_state()['backoff_until'] is None and store.mailbox_state()['failures'] == 0


def test_retry_after_header_values_are_bounded():
    assert retry_after_seconds('120') == 120 and retry_after_seconds('999999') == 86400
    assert retry_after_seconds('Wed, 21 Oct 2015 07:28:00 GMT', now=1445412400) == 80
    assert retry_after_seconds('soon') is None and retry_after_seconds(None) is None


# ---------------------------------------------------------------- end to end with mocked Gmail
def test_ten_second_spacing_end_to_end_pause_and_no_duplicates(world):  # noqa: F811
    ledger = world['ledger']
    dashboard, client = world['start']()
    ids = [world['leads'][e] for e in EMAILS]
    client.post('/api/automation', {**POLICY, 'lead_ids': [ids[0], ids[2]],
                                    'limits': {**POLICY['limits'], 'min_interval_seconds': 10,
                                               'poll_interval_seconds': 10}})
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    drive(dashboard, T0)
    first = ledger.box.recipients()
    assert len(first) >= 1  # the first message went as soon as it was ready
    view = client.get('/api/automation')
    assert view['readiness']['pacing']['limits']['window_limit'] == 5  # the mailbox pacing is shown
    if len(first) == 1:  # the second was ready later: it goes 10 s after the first, not a full minute
        drive(dashboard, T0 + 11)
    assert sorted(ledger.box.recipients()) == sorted([EMAILS[0], EMAILS[2]]) and sends(ledger.box) == 2
    # Pause: nothing more is scheduled, and a send job queued before the pause submits nothing.
    client.post(f'/api/automation/{CAMPAIGN}/pause', {'operator': 'Synthetic owner'})
    assert dashboard.automation_tick(T0 + 500) == []
    from app.dashboard import _AutoServices
    result = automation.send_one(_AutoServices(dashboard, SimpleNamespace(job_id='x', cancelled=lambda: False)),
                                 dashboard.automation, CAMPAIGN, print)
    assert result['stopped'] == ['campaign_not_running'] and sends(ledger.box) == 2
    # Restart: the sent contacts are never sent again.
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner'})
    drive(dashboard, T0 + 1000)
    assert sends(ledger.box) == 2


def test_a_refused_submission_does_not_restart_the_spacing_clock(world, monkeypatch):  # noqa: F811
    dashboard, client = world['start']()
    client.post('/api/automation', {**POLICY, 'lead_ids': [world['leads'][EMAILS[0]]]})
    dashboard.automation.set_run(CAMPAIGN, state='running', last_send_at=None)
    monkeypatch.setattr(mailer, 'send', lambda *a, **k: {'results': [], 'stopped': ['gate_refused: limits reached']})
    from app.dashboard import _AutoServices
    automation.send_one(_AutoServices(dashboard, SimpleNamespace(job_id='x', cancelled=lambda: False)),
                        dashboard.automation, CAMPAIGN, print)
    assert dashboard.automation.run(CAMPAIGN)['last_send_at'] is None


# ---------------------------------------------------------------- mailbox pacing
def test_mailbox_pacing_change_is_logged_bounded_and_renews_approvals(ledger):  # noqa: F811
    approve_all(ledger)
    before = mailer.pacing(ledger.path)
    assert before['limits'] == {'daily_limit': 10, 'window_limit': 5, 'window_seconds': 60, 'poll_max_age_seconds': 300}
    with pytest.raises(ValueError, match='window_seconds is a whole number from 60'):
        mailer.set_limits(ledger.path, {'window_seconds': 59}, 'Synthetic operator', 'Too short')
    changed = mailer.set_limits(ledger.path, {'window_limit': 6, 'window_seconds': 60}, 'Synthetic operator',
                                'Ten-second spacing')
    assert changed['changed'] and changed['changed_values'] == {'window_limit': 6} and changed['spacing_seconds'] == 10
    assert changed['approvals_to_renew'] == 3
    manifest = json.loads((ledger.path.parent / 'mail.json').read_text())['record']
    assert manifest['config_sha256'] == changed['config_sha256'] and manifest['config_history'][-1]['by'] == \
        'Synthetic operator'
    log = query(ledger, select(s.mailer_log).where(s.mailer_log.c.kind == 'limits_changed'))
    assert len(log) == 1 and json.loads(log[0]['detail_json'])['before'] == {'window_limit': 5}
    statuses = {x['to']: x['status'] for x in mailer.status(ledger.path, 'batch-1')['campaigns']['batch-1']['messages']}
    assert set(statuses.values()) == {'approval_invalid'}  # an approval under the old pacing is never reused
    mailer.resume(ledger.path, 'Synthetic operator', 'Synthetic batch')
    assert send(ledger)['submissions'] == 0 and ledger.box.sent == []
    approve_all(ledger)  # approving again records new authorizations under the new configuration
    assert send(ledger)['submissions'] == 3
    assert mailer.set_limits(ledger.path, {'window_limit': 6}, 'Synthetic operator', 'Same')['changed'] is False


def test_mailbox_pacing_is_never_changed_while_an_attempt_is_unresolved(ledger):  # noqa: F811
    approve_all(ledger)
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        with engine.begin() as conn:
            outbox = conn.execute(select(s.outbox.c.id)).scalars().first()
            conn.execute(s.attempts.insert().values(id='synthetic-open', outbox_id=outbox, attempt_number=1,
                                                    state='unknown', created_at=1))
    finally:
        engine.dispose()
    raw = (ledger.path.parent / 'mail.json').read_bytes()
    with pytest.raises(ValueError, match='mailer_limits_unresolved_attempts'):
        mailer.set_limits(ledger.path, {'daily_limit': 20}, 'Synthetic operator', 'Raise')
    assert (ledger.path.parent / 'mail.json').read_bytes() == raw
