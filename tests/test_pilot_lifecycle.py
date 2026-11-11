"""Synthetic, offline acceptance tests for successive supervised pilots."""
import base64
from concurrent.futures import ThreadPoolExecutor
from email import policy as email_policy
from email.parser import BytesParser
import json
from pathlib import Path
import time

import pytest
from sqlalchemy import select

from app import pilot_activation as p, schema as s, gmail_delivery as g, mailbox_access as a
from app.adoption_inventory import database, sha
from app.paths import located
from synthetic_identity import CLOSING, CONTACT_TEXT
from test_gmail import db, integration, ready, api, service, draft, approved_package, configured, concept, pilot
from test_pilot_activation import build, PilotTransport, offline
from test_signature import synthetic_png

POSTAL = '521 Synthetic Avenue, Fixture City'
OPT_OUT = 'Reply to this email to opt out of further messages.'
SUBJECT = 'Northwind requested pilot test'
BODY = 'Hi Requested Tester,\n\nYou asked Northwind to send this one-time test email.' + CLOSING + CONTACT_TEXT + '\n'
REQUEST = {'email': 'requested.tester@example.net', 'contact_name': 'Requested Tester', 'country': '',
           'evidence': 'Synthetic: the recipient explicitly requested one test email in the operator conversation.'}


def signed_sender(root):
    png = root/'data/email-signature/synthetic.png'
    png.parent.mkdir(parents=True, exist_ok=True)
    png.write_bytes(synthetic_png())
    return {'version': 1, 'config_id': 'synthetic-requested-test', 'from_email': 'hello@northwind.example.org',
            'reply_to': 'hello@northwind.example.org', 'postal_address': POSTAL, 'opt_out_text': OPT_OUT, 'image_mode': 'text_only',
            'signature': {'path': 'data/email-signature/synthetic.png', 'sha256': sha(png)}}


def requested_item(sender):
    return {'to': REQUEST['email'], 'from': 'hello@northwind.example.org', 'reply_to': 'hello@northwind.example.org', 'subject': SUBJECT,
            'body_text': BODY + '\n' + POSTAL + '\n' + OPT_OUT + '\n', 'signature_sha256': sender['signature']['sha256']}


def approve(root, *items, days=7, statement='Synthetic advance approval of these exact messages only'):
    return p.approve_messages({'version': 1, 'reviewer': 'Synthetic operator', 'statement': statement,
                               'expires_at': int(time.time()) + days*86400, 'messages': list(items)}, root)['approval_id']


def first_inputs(base, sender, approval, item=0):
    return {'version': 1, 'workspace': base['workspace'], 'source': base['source'], 'baseline': base['baseline'],
            'recipient': {'requested': REQUEST}, 'campaign': 'requested-self-test-1', 'target_countries': [],
            'reviewer': 'Synthetic operator', 'evidence': REQUEST['evidence'],
            'eligibility': {'reason': 'Recipient-requested single test', 'evidence': REQUEST['evidence']},
            'message': {'subject': SUBJECT, 'body_text': BODY}, 'sender': sender,
            'approval': {'id': approval, 'item': item} if approval else None}


def successor_inputs(inputs, predecessor, campaign):
    changed = {k: v for k, v in inputs.items() if k not in {'workspace', 'source', 'baseline'}}
    return {**changed, 'predecessor': predecessor, 'campaign': campaign}


class SequencedTransport(PilotTransport):
    """Like Gmail, each accepted submission receives its own provider identity."""
    sends = 0
    def __call__(self):
        connection, owner = super().__call__(), self
        original = connection.request
        def request(verb, url, body=None, headers=None):
            original(verb, url, body, headers)
            if verb == 'POST':
                SequencedTransport.sends += 1
                connection.value = {'id': f'pilot-message-{owner.sends}', 'threadId': f'pilot-thread-{owner.sends}'}
        connection.request = request
        return connection


def transport_for(checkpoint, resource=None):
    transport = SequencedTransport()
    def handler(path, query):
        if path.endswith('/profile'): return 200, {'emailAddress': 'hello@northwind.example.org', 'historyId': checkpoint}
        if resource is not None and path.endswith('/' + resource['id']): return 200, resource
        added = {'history': [{'id': checkpoint, 'messagesAdded': [{'message': {'id': resource['id']}}]}]} if resource else {}
        return 200, {'historyId': checkpoint, **added}
    transport.handler = handler
    return transport


def run(path, root, transport, residual=None):
    return p.run(path, root/'output/synthetic-pilot-token.json', 'Synthetic operator', 'One supervised message',
                 residual, execute_once=True, root=root, connection_factory=transport)


def posts(transport):
    return sum(verb == 'POST' for verb, _ in transport.calls)


def sent_resource(path, root, identity=None, thread=None, message_id=None):
    engine = p.open_context(path, root)
    try:
        with engine.connect() as conn: meta = conn.execute(select(s.gmail_attempts)).mappings().all()[-1]
    finally: engine.dispose()
    _, data = g.attempt_snapshot(meta)
    identity, thread = identity or meta['provider_message_id'], thread or meta['provider_thread_id']
    if message_id:
        message = BytesParser(policy=email_policy.default).parsebytes(data)
        message.replace_header('Message-ID', message_id)
        data = message.as_bytes(policy=email_policy.SMTP)
    return {'id': identity, 'threadId': thread, 'labelIds': ['SENT'], 'internalDate': str(int(time.time()*1000)),
            'raw': base64.urlsafe_b64encode(data).decode()}


def advance(monkeypatch, seconds):
    real, real_ns = time.time, time.time_ns
    monkeypatch.setattr(time, 'time', lambda: real() + seconds)
    monkeypatch.setattr(time, 'time_ns', lambda: real_ns() + seconds*10**9)


def test_invocation_memo_rehashes_changed_files_and_is_scoped(tmp_path):
    from app import adoption_inventory as ai
    target = tmp_path/'evidence.json'
    target.write_text('{"a": 1}')
    first = ai.sha(target)
    with ai.invocation_memo():
        assert ai.sha(target) == first and ai.local_path(target, tmp_path) == target.resolve()
        target.write_text('{"a": 1234}')
        assert ai.sha(target) != first  # A rewritten file is hashed again inside the memo.
    assert ai._MEMO is None
    target.write_text('{"a": 1}')
    assert ai.sha(target) == first


def test_requested_self_test_then_independently_approved_prospect_successor(db, ready, api, service, approved_package,
                                                                             configured, tmp_path, monkeypatch):
    from app.campaigns import campaign_policy
    from app.policy import suppress
    _, base, baseline, token, protected = build(db, ready, api, service, approved_package, tmp_path, monkeypatch, create=False)
    sender = signed_sender(tmp_path)
    approval = approve(tmp_path, requested_item(sender))
    first = p.start(first_inputs(base, sender, approval), 'self-test-1', tmp_path)
    assert first['final_approval'] and first['mismatched'] == [] and not first['status']['enabled'], (
        first['mismatched'], first['decisions_required'], first['preview'])
    path1 = first['database']
    mime = BytesParser(policy=email_policy.default).parsebytes(Path(first['preview']['eml']).read_bytes())
    plain = mime.get_body(('plain',)).get_content().replace('\r\n', '\n')
    assert mime['To'] == REQUEST['email'] and plain == requested_item(sender)['body_text']
    engine = p.open_context(path1, tmp_path)
    try:
        with engine.connect() as conn:
            lead = conn.execute(select(s.leads).where(s.leads.c.email_key == REQUEST['email'])).mappings().one()
            assert lead['country'] == ''  # Requested test: unspecified, never inferred.
            policy = campaign_policy(conn, 'requested-self-test-1')
            assert (policy['purpose'], policy['target_countries'], policy['recipient']) == ('requested_test', [], REQUEST['email'])
        suppress(engine, 'new-stop@example.org', 'Synthetic stop recorded during the first pilot')
    finally: engine.dispose()

    transport = transport_for('102')
    result = run(path1, tmp_path, transport)
    assert result['state'] == 'accepted' and posts(transport) == 1 and result['closed']['outcome'] == 'accepted'
    with pytest.raises(ValueError, match='pilot_context_closed'): run(path1, tmp_path, transport)
    assert posts(transport) == 1

    prospect = approved_package[1]
    preview = json.loads((tmp_path/'output/concepts'/approved_package[0]['package_id']/'email-preview.json').read_text())
    item = {'to': prospect['email_key'], 'from': 'hello@northwind.example.org', 'reply_to': None, 'subject': preview['subject'],
            'body_text': preview['body_text'].rstrip('\n') + '\n\n' + configured['postal_address'] + '\n'
                         + configured['opt_out_text'] + '\n', 'signature_sha256': None}
    second_inputs = {'version': 1, 'predecessor': 'self-test-1', 'recipient': {'lead_id': prospect['id']},
                     'campaign': 'prospect-pilot-2', 'target_countries': ['US'], 'reviewer': 'Synthetic operator',
                     'evidence': 'Synthetic explicitly requested proposal',
                     'eligibility': {'reason': 'Synthetic requested proposal', 'evidence': 'Synthetic evidence only'},
                     'message': {'package_id': approved_package[0]['package_id']}, 'sender': configured,
                     'approval': {'id': approve(tmp_path, item), 'item': 0}}
    second = p.start(second_inputs, 'prospect-2', tmp_path)
    assert second['final_approval'], second
    path2 = second['database']
    record = located(json.loads((Path(path2).parent/'pilot.json').read_text())['record'], tmp_path)
    assert record['predecessor']['context'] == 'self-test-1' and record['baseline']['checkpoint'] == '102'
    assert len(record['inherited_attempts']) == 1
    engine = p.open_context(path2, tmp_path)
    try:
        with engine.connect() as conn:
            for target in ['new-stop@example.org', 'stopped@historical.example.com']:
                assert conn.execute(select(s.suppressions.c.reason).where(s.suppressions.c.target == target)).scalar_one()
            assert json.loads(conn.execute(select(s.gmail_control.c.config_json)).scalar_one())['lifetime_limit'] == 2
            assert conn.execute(select(s.attempts.c.state)).scalars().all() == ['accepted']
    finally: engine.dispose()

    # The predecessor's own Sent message appears in the next delta and is verified, not left unresolved.
    observed = sent_resource(path1, tmp_path)
    transport = transport_for('103', observed)
    with pytest.raises(ValueError, match='rate_window'): run(path2, tmp_path, transport)
    assert transport.calls == []  # Refused before any mailbox request.
    advance(monkeypatch, 601)
    result = run(path2, tmp_path, transport)
    assert result['state'] == 'accepted' and posts(transport) == 1 and result['closed']['outcome'] == 'accepted'
    assert any(path.endswith('/' + observed['id']) for verb, path in transport.calls if verb == 'GET')
    from app import mailbox_recovery as r
    runtime = next(x['request']['runtime'] for x in p.history(record) if x['kind'] == 'read_invocation')
    assert r._manifest(runtime, tmp_path)['requested_scope']['start_anchor'] == '102'
    with pytest.raises(ValueError, match='approval_consumed'):
        p.start(successor_inputs(second_inputs, 'prospect-2', 'prospect-pilot-3'), 'prospect-3', tmp_path)
    closed = {x['context']: x for x in p.ledger(tmp_path) if x['kind'] == 'close'}
    assert closed['self-test-1']['database_sha256'] == sha(path1) and closed['prospect-2']['database_sha256'] == sha(path2)
    assert all(sha(file) == pin for file, pin in protected.items())


def test_advance_approval_requires_exact_content_and_cancelled_context_releases_item(db, ready, api, service,
                                                                                      approved_package, tmp_path, monkeypatch):
    _, base, *_ = build(db, ready, api, service, approved_package, tmp_path, monkeypatch, create=False)
    sender = signed_sender(tmp_path)
    approval = approve(tmp_path, requested_item(sender))
    # Explicit, bounded approvals only; refused before any lifecycle record exists.
    with pytest.raises(ValueError): approve(tmp_path, {**requested_item(sender), 'cc': 'other@example.org'})
    with pytest.raises(ValueError): approve(tmp_path, requested_item(sender), days=0)
    with pytest.raises(ValueError): approve(tmp_path, requested_item(sender), days=120)
    with pytest.raises(ValueError, match='approval_item'):
        p.start(first_inputs(base, sender, approval, item=1), 'bad-item', tmp_path)
    other = approve(tmp_path, {**requested_item(sender), 'to': 'someone.else@example.net'})
    with pytest.raises(ValueError, match='approval_recipient'): p.start(first_inputs(base, sender, other), 'bad-to', tmp_path)
    assert not (tmp_path/'output/pilots/lifecycle').exists()

    # A substantive footer change is outside the approved text: prepared, but not approved.
    changed = p.start(first_inputs(base, {**sender, 'postal_address': 'Different Street 1'}, approval), 'changed-1', tmp_path)
    assert not changed['final_approval'] and changed['mismatched'] == ['body_text']
    with pytest.raises(ValueError, match='message_not_prepared'): run(changed['database'], tmp_path, transport_for('102'))
    closed = p.close(changed['database'], 'Synthetic operator', 'Content outside approval; cancelled before submission', tmp_path)
    assert closed['outcome'] == 'cancelled'
    with pytest.raises(ValueError, match='pilot_context_closed'):
        p.prepare(changed['database'], 'eligibility', {'email': REQUEST['email']}, tmp_path)

    # Cancelled before submission: the exact approval item remains available; generated MIME
    # metadata differs between materializations but is not substantive.
    again = p.start(successor_inputs(first_inputs(base, sender, approval), 'changed-1', 'requested-self-test-2'),
                    'self-test-2', tmp_path)
    assert again['final_approval'] and again['mismatched'] == []
    transport = transport_for('102')
    # A missing token is refused before any read is prepared: no budget, request or runtime.
    with pytest.raises(ValueError, match='pilot_token_missing_or_expiring'):
        p.run(again['database'], tmp_path/'output/credentials/absent.json', 'Synthetic operator', 'Missing token',
              None, execute_once=True, root=tmp_path, connection_factory=transport)
    value = located(json.loads(((tmp_path / again['database']).parent/'pilot.json').read_text())['record'], tmp_path)
    assert transport.calls == [] and not any(x['kind'] == 'read_prepared' for x in p.history(value))
    assert run(again['database'], tmp_path, transport)['state'] == 'accepted' and posts(transport) == 1


def notice(identity, sender, subject):
    from email.message import EmailMessage
    message = EmailMessage()
    message['From'] = sender; message['To'] = 'hello@northwind.example.org'; message['Subject'] = subject
    message['Message-ID'] = f'<{identity}@synthetic.example.com>'
    domain = sender.rsplit('@', 1)[-1]
    message['Authentication-Results'] = (f'mx.google.com; dkim=pass header.i=@{domain} header.s=s1 header.b=abc; '
                                         f'spf=pass smtp.mailfrom={domain}; dmarc=pass header.from={domain}')
    message.set_content('Synthetic notification body.')
    return {'id': identity, 'threadId': 't-' + identity, 'labelIds': ['INBOX', 'CATEGORY_SOCIAL'],
            'internalDate': str(int(time.time()*1000)), 'raw': base64.urlsafe_b64encode(message.as_bytes()).decode()}


class Mailbox(SequencedTransport):
    """History by start checkpoint; an optional crash after one request is persisted."""
    pages = {}; resources = {}; current = '101'; crash_on = None
    def __init__(self):
        super().__init__(); self.handler = self.route
    def route(self, path, query):
        if path.endswith('/profile'): return 200, {'emailAddress': 'hello@northwind.example.org', 'historyId': Mailbox.current}
        if path.endswith('/history'):
            start = query['startHistoryId'][0]; end, ids = Mailbox.pages[start]
            added = [{'id': end, 'messagesAdded': [{'message': {'id': x}} for x in ids]}] if ids else []
            return 200, {'historyId': end, **({'history': added} if added else {})}
        identity = path.rsplit('/', 1)[-1]
        if identity == Mailbox.crash_on:
            Mailbox.crash_on = None
            raise SystemExit('synthetic process termination after the request was persisted')
        return 200, Mailbox.resources[identity]


def test_backlog_continues_across_bounded_runs_and_decisions_stay_scoped(db, ready, api, service, approved_package,
                                                                       tmp_path, monkeypatch):
    _, base, *_ = build(db, ready, api, service, approved_package, tmp_path, monkeypatch, create=False)
    sender = signed_sender(tmp_path)
    inputs = first_inputs(base, sender, approve(tmp_path, requested_item(sender)))
    path = p.start(inputs, 'self-test-1', tmp_path)['database']
    p.approve_rules({'version': 1, 'reviewer': 'Synthetic operator', 'statement': 'Routine LinkedIn notices for this test',
                     'expires_at': int(time.time())+86400, 'recipient': REQUEST['email'],
                     'rules': [{'name': 'LinkedIn notifications', 'sender_domain': 'linkedin.com'}]}, tmp_path)
    with pytest.raises(ValueError, match='domain_not_permitted'):
        p.approve_rules({'version': 1, 'reviewer': 'Synthetic', 'statement': 'Never security senders',
                         'expires_at': int(time.time())+86400, 'recipient': REQUEST['email'],
                         'rules': [{'name': 'Google security', 'sender_domain': 'accounts.google.com'}]}, tmp_path)
    backlog = [f'n{i:02d}' for i in range(12)]
    Mailbox.resources = {x: notice(x, 'notifications-noreply@linkedin.com', f'Notification {x}') for x in backlog}
    Mailbox.resources['alert'] = notice('alert', 'no-reply@accounts.google.com', 'Security alert')
    Mailbox.pages = {'101': ('120', backlog), '120': ('121', ['alert']), '121': ('121', [])}
    Mailbox.current = '120'; Mailbox.crash_on = 'n09'
    mailbox = Mailbox()
    def gets():
        return [x for verb, x in mailbox.calls if verb == 'GET']

    first = run(path, tmp_path, mailbox)
    assert first['state'] == 'read_incomplete' and not first['sent'] and posts(mailbox) == 0
    progress = first['progress']
    assert 0 < progress['saved_messages'] < 12 and progress['pending_resources'] > 0 and len(gets()) <= 20
    assert 'Run the same pilot-run command again' in first['next']
    before = len(gets())
    with pytest.raises(SystemExit): run(path, tmp_path, mailbox)  # Interrupted mid-request.
    assert len(gets()) - before <= 20 and posts(mailbox) == 0
    advance(monkeypatch, 61)
    completed = run(path, tmp_path, mailbox)
    # Complete coverage, but its terminal history check is older than the freshness limit.
    assert completed['state'] == 'fresh_check_required' and not completed['sent'] and posts(mailbox) == 0
    runtime = completed['runtime']
    stored = database(tmp_path / runtime)['rows']['gmail_mailbox_messages']
    assert sorted(x['provider_id'] for x in stored) == backlog  # Every event once, none skipped.
    fetched = [x.rsplit('/', 1)[-1] for x in gets() if '/messages/' in x]
    assert fetched.count('n09') == 2 and all(fetched.count(x) == 1 for x in backlog if x != 'n09')
    from app import mailbox_access as a
    from app import mailbox_recovery as r
    audit = a.history(r._manifest(runtime, tmp_path))
    grants = [x for x in audit if x['kind'] == 'decision' and x['request']['decision'] == 'authorized']
    assert len(grants) == 3 and all(sum(y['kind'] == 'attempt' and y['authorization_id'] == p.digest(g) for y in audit) <= 20
                                    for g in grants)

    Mailbox.current = '121'
    alert = run(path, tmp_path, mailbox)
    # Only the genuinely new security alert needs a decision; routine notices match the rule.
    assert alert['state'] == 'decisions_required' and posts(mailbox) == 0
    assert [x['event']['event_id'] for x in alert['unresolved_feedback']] == [
        next(x['id'] for x in database((tmp_path / alert['runtime']))['rows']['gmail_mailbox_messages'] if x['provider_id'] == 'alert')]
    event = alert['unresolved_feedback'][0]
    decision = {'event': event['event'], 'runtime': event['runtime'], 'impact': 'outside_selected_contact',
                'rationale': 'Synthetic operator confirmed this alert was their own token provisioning.',
                'evidence': [event['reference']], 'mailbox_risk_accepted': True}
    assert p.record_residual(path, [{**decision, 'mailbox_risk_accepted': False}], 'Synthetic operator', tmp_path)['recorded'] == 0
    assert p.record_residual(path, [decision], 'Synthetic operator', tmp_path)['recorded'] == 1
    scope = p.clearance_scope(path, alert['runtime'], tmp_path)

    sent = run(path, tmp_path, mailbox)
    assert sent['state'] == 'accepted' and posts(mailbox) == 1 and sent['closed']['outcome'] == 'accepted'
    with pytest.raises(ValueError, match='pilot_context_closed'): run(path, tmp_path, mailbox)
    assert posts(mailbox) == 1

    # Earlier decisions and rules hold only for their original recipient.
    prospect = approved_package[1]
    other = p.start({**successor_inputs(inputs, 'self-test-1', 'prospect-2'), 'recipient': {'lead_id': prospect['id']},
                     'target_countries': ['US'], 'message': {'package_id': approved_package[0]['package_id']},
                     'sender': {k: v for k, v in sender.items() if k != 'signature'}, 'approval': None}, 'prospect-2', tmp_path)
    value = lambda result: located(json.loads(((tmp_path / result['database']).parent/'pilot.json').read_text())['record'], tmp_path)
    assert p._residual(value(other), scope, [], tmp_path) == []
    p.close(other['database'], 'Synthetic operator', 'Scope check only', tmp_path)
    same = p.start({**successor_inputs(inputs, 'prospect-2', 'requested-self-test-3'), 'approval': None}, 'self-test-3', tmp_path)
    assert len(p._residual(value(same), scope, [], tmp_path)) == len(scope['unresolved_feedback'])


@pytest.mark.parametrize('stage', ['after-post', 'before-post'])
def test_unknown_outcomes_block_close_and_successors_until_resolved(db, ready, api, service, approved_package,
                                                                     tmp_path, monkeypatch, stage):
    _, base, *_ = build(db, ready, api, service, approved_package, tmp_path, monkeypatch, create=False)
    sender = signed_sender(tmp_path)
    inputs = first_inputs(base, sender, approve(tmp_path, requested_item(sender)))
    path = p.start(inputs, 'self-test-1', tmp_path)['database']
    transport = transport_for('102'); reached = []
    def assert_posts():
        if stage == 'before-post': assert posts(transport) == 0  # Crashed before the claim: no POST at all.
        else: assert posts(transport) == 1  # Exactly one POST; only its response was lost.
    if stage == 'after-post':
        old = transport.__class__.__call__
        def failed(self):
            connection = old(self); original = connection.request
            def attempt(verb, url, body=None, headers=None):
                original(verb, url, body, headers)
                if verb == 'POST':
                    reached.append('response-lost-after-post')
                    raise TimeoutError('synthetic interrupted response')
            connection.request = attempt
            return connection
        monkeypatch.setattr(transport.__class__, '__call__', failed)
    else:
        def crashed(*args, **kwargs):
            reached.append('crash-before-submission-claim')
            raise RuntimeError('synthetic crash before the submission claim')
        monkeypatch.setattr(g, '_start_submission', crashed)
    outcome = run(path, tmp_path, transport)
    # The injected fault was actually reached, exactly once.
    assert reached == (['response-lost-after-post'] if stage == 'after-post' else ['crash-before-submission-claim'])
    # Structured outcome instead of an exception; never a retry instruction.
    assert outcome['state'] == 'unknown' and outcome['sent'] == 'unknown' and 'pilot-resolve' in outcome['next']
    # Persisted state behind that outcome.
    folder = Path(path).parent
    assert (folder/'submission.claim').exists() == (stage == 'after-post')
    engine = p.open_context(path, tmp_path)
    try:
        with engine.connect() as conn:
            meta = conn.execute(select(s.gmail_attempts)).mappings().one()
            assert conn.execute(select(s.attempts.c.state).where(s.attempts.c.id == meta['attempt_id'])).scalar_one() == 'unknown'
            assert (meta['started_at'] is not None) == (stage == 'after-post') and meta['result'] == 'submission_interrupted'
            assert meta['provider_message_id'] is None
            control = conn.execute(select(s.gmail_control)).mappings().one()
            assert not control['enabled'] and control['paused']
    finally: engine.dispose()
    value = located(json.loads((folder/'pilot.json').read_text())['record'], tmp_path)
    assert sum(x['kind'] == 'execution' for x in p.history(value)) == 1
    assert not any(x['kind'] == 'close' for x in p.ledger(tmp_path))
    status = p.status(path, tmp_path)
    assert [x['state'] for x in status['attempts']] == ['unknown'] and status['lifecycle']['state'] == 'open'
    assert_posts()
    # No duplicate submission: a further run is refused before any mailbox request.
    calls = len(transport.calls)
    with pytest.raises(ValueError, match='invocation_spent'): run(path, tmp_path, transport)
    assert len(transport.calls) == calls
    assert_posts()
    with pytest.raises(ValueError, match='requires_resolution'): p.close(path, 'Synthetic operator', 'Close attempt', tmp_path)
    succession = successor_inputs(inputs, 'self-test-1', 'requested-self-test-2')
    with pytest.raises(ValueError, match='active_context'): p.start(succession, 'self-test-2', tmp_path)
    assert status['lifecycle']['state'] == 'open' and not any(x['kind'] == 'close' for x in p.ledger(tmp_path))
    assert_posts()

    if stage == 'before-post':
        resolved = p.resolve(path, 'Synthetic operator', 'No submission claim exists', tmp_path)
        assert resolved['decision'] == 'not_submitted'
        assert p.close(path, 'Synthetic operator', 'Definitively not submitted', tmp_path)['outcome'] == 'failed'
    else:
        with pytest.raises(ValueError, match='sent_evidence_required'): p.resolve(path, 'Synthetic operator', 'No read', tmp_path)
        value = located(json.loads((Path(path).parent/'pilot.json').read_text())['record'], tmp_path)
        previous = next(x['request']['runtime'] for x in p.history(value) if x['kind'] == 'read_invocation')
        resource = sent_resource(path, tmp_path, identity='provider-assigned', thread='provider-thread',
                                 message_id='<rewritten@mail.gmail.com>')
        fresh = p.prepare_read(path, tmp_path/'output/synthetic-pilot-token.json', 'resolve-read', tmp_path, checkpoint_from=previous)
        from app import mailbox_recovery as r
        grant = a.authorize(fresh['runtime'], dict(scope=a.scope(r._manifest(fresh['runtime'], tmp_path)),
            operations=sorted(a.OPERATIONS), expires_at=int(time.time())+600, max_requests=20, reviewer='Synthetic',
            notes='Bounded resolution read', decision='authorized', previous_id=None), tmp_path)
        evidence_read = transport_for('103', resource)
        p.read_once(path, fresh['runtime'], grant['authorization_id'], execute_read_only=True, root=tmp_path,
                    connection_factory=evidence_read)
        assert posts(evidence_read) == 0 and evidence_read.calls  # Resolution reads; it never submits.
        resolved = p.resolve(path, 'Synthetic operator', 'Unique exact Sent evidence', tmp_path, runtime=fresh['runtime'])
        assert resolved['decision'] == 'accepted'
        assert p.close(path, 'Synthetic operator', 'Resolved accepted', tmp_path)['outcome'] == 'accepted'
        # That accepted message consumed its approval; a successor needs its own explicit approval.
        with pytest.raises(ValueError, match='approval_consumed'): p.start(succession, 'self-test-2', tmp_path)
        succession['approval'] = {'id': approve(tmp_path, requested_item(sender), statement='Second requested test'), 'item': 0}

    # Resolution is recorded from evidence and bound into the close record.
    expected = ('failed', 'reconciled_not_submitted', None) if stage == 'before-post' else (
        'accepted', 'reconciled_accepted', 'provider-assigned')
    engine = p.open_context(path, tmp_path)
    try:
        with engine.connect() as conn:
            meta = conn.execute(select(s.gmail_attempts)).mappings().one()
            state = conn.execute(select(s.attempts.c.state).where(s.attempts.c.id == meta['attempt_id'])).scalar_one()
            assert (state, meta['result'], meta['provider_message_id']) == expected
    finally: engine.dispose()
    assert [x['request']['decision'] for x in p.history(value) if x['kind'] == 'resolution'] == [resolved['decision']]
    closing = next(x for x in p.ledger(tmp_path) if x['kind'] == 'close' and x['context'] == 'self-test-1')
    assert closing['outcome'] == expected[0] and closing['attempt']['attempt_id'] == meta['attempt_id']
    assert_posts()

    def attempt(run_id):
        try: p.start(succession, run_id, tmp_path); return 'created'
        except ValueError: return 'refused'
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(attempt, ['self-test-2', 'self-test-3'])) == ['created', 'refused']
    assert sum(x['kind'] == 'open' and x['context'] in {'self-test-2', 'self-test-3'} for x in p.ledger(tmp_path)) == 1
    assert_posts()
