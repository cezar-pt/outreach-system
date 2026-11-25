"""Dashboard page loads do not verify every prepared message and never hold the ledger's write lock.

Summary pages (overview, campaign list, outbox) report the RECORDED queue state (the same statuses as full verification
for intact records), a campaign's own page and every send still verify each message, status reads use a read-only
connection (a writer holding the ledger lock does not make them wait), identical concurrent page reads share one
computation, the contacts page reads mailbox events once with the same matching rule, and the mockup renderer probe
never makes the Automatic campaigns page wait. Synthetic data and mocked Gmail only; nothing is sent anywhere."""
import sqlite3
import threading
import time

from sqlalchemy import select

from app import gmail_delivery as g, mailer, message_review, schema as s
from app.dashboard import SharedReads
from test_dashboard import Client, approve_everything, served  # noqa: F401 - fixture
from test_mailer import EMAILS, ledger, mail, query  # noqa: F401 - fixture


def counting(monkeypatch):
    """Counts full verifications: the revision history check and the exact-message rebuild."""
    calls = {'revisions': 0, 'exact': 0}
    revisions, exact = message_review.load_revisions, g.exact_message

    def load(*a, **k):
        calls['revisions'] += 1
        return revisions(*a, **k)

    def rebuilt(*a, **k):
        calls['exact'] += 1
        return exact(*a, **k)

    monkeypatch.setattr(message_review, 'load_revisions', load)
    monkeypatch.setattr(g, 'exact_message', rebuilt)
    return calls


def test_summary_pages_report_recorded_state_without_verifying_messages(served, ledger, monkeypatch):
    approve_everything(ledger)
    verified = mailer.status(ledger.path)
    assert verified['campaigns']['batch-1']['counts'] == {'ready': 3}
    client = Client(served()).login()
    calls = counting(monkeypatch)
    overview = client.get('/api/overview')
    campaigns = client.get('/api/campaigns')['campaigns']
    outbox = client.get('/api/outbox')
    assert calls == {'revisions': 0, 'exact': 0}  # no message rebuilt for a summary page
    # For intact records the recorded state is the verified state, and parity with mail-status holds.
    assert overview['campaigns'] == verified['campaigns'] and overview['queue_check'] == 'recorded'
    assert campaigns[0]['queue_counts'] == {'ready': 3} and campaigns[0]['ready'] == 3
    assert {m['queue']['status'] for m in outbox['messages']} == {'ready'}
    assert all(m['queue']['recorded'] and 'verified again immediately before it is sent' in m['queue']['meaning']
               for m in outbox['messages'])
    # The campaign's own page verifies each message once (it used to verify them twice: status, then the plan).
    detail = client.get('/api/campaigns/batch-1')
    assert detail['queue_check'] == 'verified' and detail['counts'] == {'ready': 3}
    assert calls['exact'] == 3 and calls['revisions'] == 3
    assert not any(x.get('recorded') for x in detail['queue'])


def test_recorded_state_still_shows_stops_and_attempts(served, ledger):
    approve_everything(ledger)
    client = Client(served(enable_sending=True)).login()
    client.post('/api/suppressions', {'target': EMAILS[0], 'reason': 'Opted out', 'operator': 'Synthetic operator'})
    overview = client.get('/api/overview')
    assert overview['campaigns']['batch-1']['counts'] == {'suppressed': 1, 'ready': 2}
    assert overview['campaigns'] == mailer.status(ledger.path)['campaigns']
    queue = {m['recipient']: m['queue'] for m in client.get('/api/outbox')['messages']}
    assert queue[EMAILS[0]]['status'] == 'suppressed' and queue[EMAILS[0]]['reasons']


def test_a_send_still_verifies_the_exact_content_the_summary_does_not_rebuild(served, ledger):
    # Damaged stored content: the summary reports what the records say; the dry-run plan and the mailer refuse it.
    approve_everything(ledger)
    engine_path = str(ledger.path)
    with sqlite3.connect(engine_path) as conn:
        conn.execute("UPDATE outbox SET body_text = body_text || ' changed' WHERE recipient = ?", (EMAILS[0],))
    client = Client(served()).login()
    recorded = {m['recipient']: m['queue']['status'] for m in client.get('/api/outbox')['messages']}
    assert recorded[EMAILS[0]] == 'ready'
    plan = client.post('/api/campaigns/batch-1/dry-run', {'limit': 5})
    assert {x['to']: x['status'] for x in plan['queue']} == {EMAILS[0]: 'unverifiable', EMAILS[1]: 'ready',
                                                             EMAILS[2]: 'ready'}
    with mailer.reading_ledger(ledger.path) as (conn, root):
        assert mailer.next_ready(conn, 'batch-1', root)['to'] in EMAILS[1:]  # the sender's own choice skips it
    assert {x['to']: x['status'] for x in client.get('/api/campaigns/batch-1')['queue']}[EMAILS[0]] == 'unverifiable'


def test_status_reads_do_not_wait_for_a_writer_holding_the_ledger(ledger):
    approve_everything(ledger)
    writer = sqlite3.connect(str(ledger.path), timeout=1, isolation_level=None)
    writer.execute('BEGIN IMMEDIATE')  # a send or mailbox read in progress holds the write lock
    try:
        started = time.monotonic()
        assert mailer.status(ledger.path, verify=False)['campaigns']['batch-1']['counts'] == {'ready': 3}
        mailer.mailbox_status(ledger.path)
        mailer.pacing(ledger.path)
        assert time.monotonic() - started < 5  # before: each waited for the 30 s busy timeout, then failed
        # ...and a status read in progress never keeps a writer out (no write lock is taken for reading).
    finally:
        writer.execute('ROLLBACK')
        writer.close()
    with mailer.reading_ledger(ledger.path) as (conn, _):
        other = sqlite3.connect(str(ledger.path), timeout=1, isolation_level=None)
        try:
            other.execute('BEGIN IMMEDIATE')
            other.execute('ROLLBACK')
        finally:
            other.close()
        assert conn.execute(select(s.gmail_control.c.paused)).scalar_one() in (0, 1)


def test_related_index_matches_related_for_every_lead(ledger):
    box = ledger.box
    box.add('earlier0', mail(EMAILS[0], 'hello@northwind.example.org', 'Question', 'Hello there.'), initial=True)
    box.add('colleague1', mail('Sales <sales@mail.business1.com>', 'hello@northwind.example.org', 'Hello', 'Hi.'),
            initial=True)
    box.add('notice', mail('Notifications <notify@service.example.com>', 'hello@northwind.example.org', 'Summary',
                           'A notice naming no recipient.'), initial=True)
    assert mailer.poll(ledger.path, ledger.api)['coverage'] == 'fresh'
    leads = query(ledger, select(s.leads))
    with mailer.reading_ledger(ledger.path) as (conn, _):
        index = mailer.related_index(conn, leads)
        each = {lead['id']: mailer.related(conn, lead) for lead in leads}
    assert index == each
    found = {lead['email_key']: [e['event_id'] for e in index[lead['id']]] for lead in leads}
    assert found[EMAILS[0]] and found[EMAILS[1]] and not found[EMAILS[2]]


def test_identical_page_reads_share_one_computation():
    shared, started, release, calls = SharedReads(), threading.Event(), threading.Event(), []

    def compute():
        calls.append(1)
        started.set()
        release.wait(5)
        return {'value': len(calls)}

    results = []
    first = threading.Thread(target=lambda: results.append(shared.get('overview', compute)))
    first.start()
    started.wait(5)
    others = [threading.Thread(target=lambda: results.append(shared.get('overview', compute))) for _ in range(4)]
    for thread in others:
        thread.start()
    time.sleep(.2)
    release.set()
    for thread in [first, *others]:
        thread.join(5)
    assert len(calls) == 1 and results == [{'value': 1}] * 5
    assert shared.get('overview', compute) == {'value': 2}  # a later read computes again


def test_the_automation_page_never_waits_for_the_renderer_probe(served, ledger):
    class SlowRenderer:
        image = 'slow-stand-in'

        def __init__(self):
            self.probes = 0

        def status(self, probe=False):
            self.probes += 1
            time.sleep(4)
            return {'available': True, 'engine': 'stand-in'}

    renderer = SlowRenderer()
    board = served()
    board.ai_renderer = renderer
    client = Client(board).login()
    started = time.monotonic()
    first = client.get('/api/automation')['readiness']['renderer']
    assert time.monotonic() - started < 3.5 and first['state'] == 'checking'
    time.sleep(4.5)
    started = time.monotonic()
    assert client.get('/api/automation')['readiness']['renderer']['available'] is True
    assert time.monotonic() - started < 2 and renderer.probes == 1


def test_a_browser_abandoning_a_kept_alive_connection_is_not_an_error(served, ledger, capfd):
    import socket
    import struct
    board = served()
    with socket.create_connection(('127.0.0.1', board.port), timeout=5) as conn:
        conn.sendall(f'GET /api/session HTTP/1.1\r\nHost: 127.0.0.1:{board.port}\r\n\r\n'.encode())
        assert conn.recv(65536).startswith(b'HTTP/1.1 200')
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))  # reset, as an aborted fetch
    time.sleep(.5)
    assert Client(board).request('GET', '/api/session')[0] == 200  # the server keeps answering
    assert 'Traceback' not in capfd.readouterr().err
