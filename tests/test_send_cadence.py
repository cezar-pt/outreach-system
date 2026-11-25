"""Send cadence of a template email-only campaign under the production mailbox pacing (one message per 60 s, a mailbox
read no older than 30 s before every submission), with ONE controllable clock for the scheduler, the automation
records and the mailer ledger, and mocked Gmail whose mailbox reads and sends take simulated time.

Ready messages go one per pacing window: the mailbox read that each submission needs happens while the pacing wait
runs, so neither it nor the job's bookkeeping is added to the interval; the campaign spacing and the mailbox window are
combined, not added; a send's cost does not grow with the number of prepared messages and the page refresh verifies
none of them; a stuck preparation step never delays a send; concurrent ticks and a restart never duplicate a send;
Gmail's Retry-After, opt-outs and replies still apply; and there is no catch-up burst after an interruption.
Synthetic data and mocked Gmail only; nothing is sent anywhere."""
import math
import threading
import time

import pytest

from app import automation, gmail_delivery as g, mailer
from app.gmail_transport import RESTError
from test_automation import CAMPAIGN, CLOCK, clock  # noqa: F401 - autouse fixture (automation clock)
from test_email_only import TEMPLATE, email_world, template_policy  # noqa: F401 - fixtures
from test_mailer import ledger, mail  # noqa: F401 - fixture

T0 = 2_000_000_000.0   # after real time, so the ledger's own observed-time floor never wins over the test clock
READ, SEND = 8, 2      # simulated Gmail latency (seconds) of one mailbox read and of one submission
PRODUCTION = {'window_limit': 1, 'window_seconds': 60, 'poll_max_age_seconds': 30, 'daily_limit': 0}


@pytest.fixture
def one_clock(monkeypatch):
    """time.time() everywhere (mailer ledger, jobs, dashboard) follows the same clock as the automation records."""
    CLOCK['now'] = T0
    monkeypatch.setattr(time, 'time', lambda: CLOCK['now'])
    return CLOCK


def slow_gmail(box):
    """Mailbox reads and submissions take simulated time; returns the log of (what, clock) per Gmail call."""
    history, submit = box.handlers[('history', 'list')], box.handlers[('messages', 'send')]
    log = []

    def read(kwargs):
        log.append(('read', CLOCK['now']))
        if box.read_error is not None:
            error, box.read_error = box.read_error, None
            raise error
        CLOCK['now'] += READ
        return history(kwargs)

    def send(kwargs):
        CLOCK['now'] += SEND
        result = submit(kwargs)
        log.append(('send', CLOCK['now']))
        return result

    box.read_error = None
    box.handlers[('history', 'list')], box.handlers[('messages', 'send')] = read, send
    return log


def run(dashboard, until, wait=lambda job: True):
    """A scheduler tick every simulated second (and again at once after a job finishes, as the dashboard does) until
    `until`; every submitted job selected by `wait` runs to its end before the clock moves on."""
    finals = []
    while CLOCK['now'] < until:
        for _ in range(80):
            jobs = [j for j in dashboard.automation_tick(CLOCK['now'])
                    if j.get('job_created') and wait(j)]
            if not jobs:
                break
            for job in jobs:
                finals.append({**dashboard.runner.wait(job['id'], 120), 'kind': job['kind']})
        CLOCK['now'] = math.floor(CLOCK['now']) + 1
    return finals


def accepted(log):
    return [at for what, at in log if what == 'send']


def started(email_world, **limits):
    ledger = email_world['ledger']
    mailer.set_limits(ledger.path, PRODUCTION, 'Synthetic owner', 'Production pacing: one per minute')
    log = slow_gmail(ledger.box)
    dashboard, client = email_world['start']()
    client.post(f'/api/automation/{CAMPAIGN}/templates', {**TEMPLATE, 'operator': 'Synthetic owner'})
    client.post('/api/automation', template_policy(email_world, **limits))
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    return ledger, dashboard, client, log


def test_ready_messages_go_every_60_seconds_with_the_mailbox_read_inside_the_wait(email_world, one_clock):
    ledger, dashboard, client, log = started(email_world, min_interval_seconds=10)
    run(dashboard, T0 + 20)
    first = accepted(log)
    assert len(first) == 1  # every contact is prepared at once; the first message goes as soon as it is ready
    # While the pacing window runs, the card says when the next message goes and why (the real binding limit).
    CLOCK['now'] = first[0] + 20
    run(dashboard, first[0] + 21)
    card = client.get('/api/automation')['campaigns'][0]
    assert card['send_schedule']['reason'] == 'mailbox_window'
    assert card['send_schedule']['at'] == pytest.approx(first[0] - SEND + 60, abs=1)
    assert dashboard.automation.run(CAMPAIGN)['next_send_reason'] == 'mailbox_window'
    run(dashboard, first[0] + 300)
    sent = accepted(log)
    assert len(sent) == 5 and sorted(ledger.box.recipients()) == sorted(email_world['emails'])
    intervals = [b - a for a, b in zip(sent, sent[1:])]
    # Exactly the pacing window: the 8-second read and the job's bookkeeping are not added to it (before the fix
    # each interval was 60 s + the read made inside the send job).
    assert intervals == [60, 60, 60, 60], log
    for at in sent[1:]:
        reads = [t for what, t in log if what == 'read' and at - 60 < t < at]
        assert len(reads) == 1  # one read per send, as before: no extra Gmail requests
        assert at - SEND - (reads[0] + READ) <= 30  # and it was fresh at the submission
    # Nothing more is ever sent, however long the scheduler keeps running.
    run(dashboard, first[0] + 600)
    assert len(accepted(log)) == 5


def test_campaign_spacing_and_mailbox_window_are_combined_not_added(email_world, one_clock):
    # A campaign spacing equal to the mailbox window counts from the submission too, so the slow submission (2 s) and
    # the recording after it do not push the next send to 62 s or more.
    ledger, dashboard, client, log = started(email_world, min_interval_seconds=60)
    run(dashboard, T0 + 260)
    sent = accepted(log)
    assert len(sent) >= 4 and [b - a for a, b in zip(sent, sent[1:])] == [60] * (len(sent) - 1)


def test_a_send_verifies_only_the_message_it_submits_and_the_page_verifies_none(email_world, one_clock, monkeypatch):
    from app.dashboard_views import reading
    ledger, dashboard, client, log = started(email_world)
    # The mailer is paused so that all five messages are prepared before the first send.
    mailer.pause(ledger.path, 'Prepare everything first', 'Synthetic owner')
    run(dashboard, T0 + 5)
    assert sum(x['status'] == 'ready' for x in dashboard.automation.leads(CAMPAIGN)) == 5 and accepted(log) == []
    calls = []
    original = g.exact_message
    monkeypatch.setattr(g, 'exact_message', lambda *a, **k: calls.append(1) or original(*a, **k))
    view = client.get('/api/automation')
    assert view['readiness']['mailer']['paused'] and calls == []  # the 5-second page refresh verifies nothing
    mailer.resume(ledger.path, 'Synthetic owner', 'Send now')
    calls.clear()  # resume() reports the full status (every message verified once); the send starts here
    run(dashboard, CLOCK['now'] + 2)
    assert len(accepted(log)) == 1
    # The guard and the mailer check the next message once each, the dispatch gate twice: 4 verifications, however
    # many prepared messages wait (before the fix: every ready message three to four times per send).
    assert len(calls) <= 4
    with reading(ledger.path) as (conn, root):  # the full queue (campaign pages, status) still lists every message
        statuses = sorted(x['status'] for x in mailer._queue(conn, CAMPAIGN, root))
    assert statuses == ['accepted_by_gmail_api'] + ['ready'] * 4


def test_a_stuck_preparation_step_never_delays_ready_messages(email_world, one_clock, monkeypatch):
    victim = email_world['emails'][-1]
    gate = threading.Event()
    original = automation.STEP['batch']

    def slow(services, store, policy, lead, log_):
        if lead['email'] == victim:
            gate.wait(600)  # a preparation step that hangs (for example a slow disk) while the others are ready
        return original(services, store, policy, lead, log_)

    monkeypatch.setitem(automation.STEP, 'batch', slow)
    ledger, dashboard, client, log = started(email_world)
    victim_id = email_world['leads'][victim]
    try:
        gmail_only = lambda job: job['kind'] in ('auto_send', 'auto_mailbox')  # noqa: E731
        # Everything but the victim gets ready; the victim's batch step hangs (its jobs are never waited for here).
        stuck = []
        for _ in range(40):
            run(dashboard, CLOCK['now'] + 1, wait=lambda job: job['params'].get('lead_id') != victim_id)
            stuck = [j for j in dashboard.runner.list(200) if j['state'] == 'running'
                     and j['params'].get('lead_id') == victim_id and j['params'].get('stage') == 'batch']
            if stuck:
                break
        assert len(stuck) == 1
        run(dashboard, CLOCK['now'] + 200, wait=gmail_only)
        sent = accepted(log)
        assert len(sent) == 4 and [b - a for a, b in zip(sent, sent[1:])] == [60, 60, 60]
        assert victim not in ledger.box.recipients()
        assert dashboard.runner.get(stuck[0]['id'])['state'] == 'running'  # still stuck the whole time
    finally:
        gate.set()
    dashboard.runner.wait(stuck[0]['id'], 60)
    run(dashboard, CLOCK['now'] + 120)
    assert sorted(ledger.box.recipients()) == sorted(email_world['emails']) and len(accepted(log)) == 5


def test_concurrent_ticks_and_a_restart_never_duplicate_a_send(email_world, one_clock):
    ledger, dashboard, client, log = started(email_world)
    run(dashboard, T0 + 20)
    first = accepted(log)[0]
    run(dashboard, first + 57)  # the pre-send read has happened; the slot is at first + 58 (reservation + 60)
    slot = first - SEND + 60
    CLOCK['now'] = slot
    results = []
    threads = [threading.Thread(target=lambda: results.append(dashboard.automation_tick(slot))) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    sends_jobs = {j['id'] for batch in results for j in batch if j['kind'] == 'auto_send'}
    assert len(sends_jobs) == 1  # four racing ticks: one send job
    for job_id in sends_jobs:
        dashboard.runner.wait(job_id, 60)
    assert len(accepted(log)) == 2
    # Restart right after that send: the new process sends nothing before the next slot, then one message.
    dashboard.shutdown()
    dashboard, client = email_world['start']()
    after = accepted(log)[-1]
    run(dashboard, after + 50)
    assert len(accepted(log)) == 2
    run(dashboard, after + 70)
    assert len(accepted(log)) == 3 and accepted(log)[-1] - after == 60


def test_retry_after_and_recipient_stops_still_apply_and_there_is_no_burst_after_an_interruption(email_world, one_clock):
    ledger, dashboard, client, log = started(email_world)
    run(dashboard, T0 + 20)
    first = accepted(log)[0]
    # Gmail answers the pre-send read with 429 and Retry-After 200: no read or send before it has passed.
    ledger.box.read_error = RESTError(429, 200)
    run(dashboard, first + 50)
    refused = [t for what, t in log if what == 'read'][-1]
    assert dashboard.automation.mailbox_state()['backoff_until'] == pytest.approx(refused + 200, abs=1)
    card = client.get('/api/automation')['campaigns'][0]
    assert card['send_schedule']['reason'] == 'provider_backoff'
    run(dashboard, refused + 199)
    assert len(accepted(log)) == 1 and not [t for what, t in log if what == 'read' and refused < t < refused + 199]
    run(dashboard, refused + 240)
    sent = accepted(log)
    assert len(sent) == 2 and sent[1] >= refused + 200
    # An unsent contact writes to unsubscribe: the next read records it and that contact is never sent.
    ready = [x['email'] for x in dashboard.automation.leads(CAMPAIGN) if x['status'] == 'ready']
    ledger.box.add('optout', mail(ready[-1], 'hello@northwind.example.org', 'Remove me', 'unsubscribe'))
    # The owner pauses for ten minutes, then starts again: one message at once, then one per minute, no catch-up.
    client.post(f'/api/automation/{CAMPAIGN}/pause', {'operator': 'Synthetic owner'})
    run(dashboard, sent[1] + 600)
    assert len(accepted(log)) == 2
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner'})
    resumed = CLOCK['now']
    run(dashboard, resumed + 400)
    later = accepted(log)[2:]
    assert ready[-1] not in ledger.box.recipients()
    assert len(later) == 2 and later[0] - resumed <= READ + SEND + 2 and later[1] - later[0] == 60
    # The mailer holds it until the owner reviews the message; the contact shows the mailer's own reason, and with
    # only that message left no Gmail read or send is made for it.
    held = {x['email']: x for x in dashboard.automation.leads(CAMPAIGN)}[ready[-1]]
    assert held['reason'].startswith(automation.HELD_BY_MAILER + 'held') and 'mail-review-event' in held['reason']
    calls = len(ledger.box.calls)
    run(dashboard, CLOCK['now'] + 300)
    assert len(ledger.box.calls) == calls and len(accepted(log)) == 4
    assert 'held by the mailer' in dashboard.automation.run(CAMPAIGN)['waiting']
