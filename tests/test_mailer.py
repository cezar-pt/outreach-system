"""Offline campaign-mailer workflow: isolated temporary roots and mocked Gmail only."""
import base64
import csv
from email.message import EmailMessage
from email.parser import BytesParser
from email import policy as email_policy
import hashlib
import json
from pathlib import Path
import re
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from app import mailer, schema as s, gmail_delivery as g
from app.adoption_inventory import sha
from app.campaigns import create_campaign
from app.capture import enqueue_captures, publish_capture
from app.cli import app
from app.db import make_engine
from app.gmail_api import GmailAPI, GmailAPIError
from app.gmail_transport import RESTError
from app.jobs import claim
from app.message_review import revise_draft, revision_view
from app.policy import suppress
from synthetic_identity import CLOSING, CONTACT_TEXT
from test_capture import fake_result, request_for
from test_gmail import ScriptedGmail
from test_draft_import import mockup_files
from test_signature import synthetic_png
from test_visual_email import fonts

LIMITS = {'version': 1, 'evidence_kind': 'mocked-api', 'daily_limit': 10, 'window_limit': 5, 'window_seconds': 60,
          'poll_max_age_seconds': 300}
ATTESTATION = 'Everyone in the CSVs has consented.'
POSTAL = 'SYNTHETIC ADDRESS, Fixture City'
OPT_OUT = 'Reply to this email to opt out of further messages.'
QUOTE = 'We supply commercial refrigeration and cooking equipment.'
HEADERS = ['company', 'contact_name', 'email', 'website', 'country', 'timezone', 'industry', 'source_url', 'notes', 'phone']
EMAILS = [f'contact{i}@business{i}.com' for i in range(3)]


def write_csv(path, rows):
    with path.open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=HEADERS)
        writer.writeheader()
        writer.writerows(rows)
    return path


def lead_rows():
    return [{'company': f'Business {i}', 'contact_name': f'Contact {i}', 'email': EMAILS[i],
             'website': f'https://business{i}.com/', 'country': 'US', 'notes': 'Synthetic fixture'} for i in range(3)]


class Mailbox(ScriptedGmail):
    """Mocked Gmail resources: a full-sync listing, history deliveries and recorded sends."""
    def __init__(self):
        super().__init__()
        self.resources, self.initial, self.pending, self.sent, self.history_id = {}, [], [], [], 10
        self.send_error = None
        self.handlers[('messages', 'list')] = self._list
        self.handlers[('history', 'list')] = self._history
        self.handlers[('messages', 'get')] = lambda kwargs: self.resources[kwargs['id']]
        self.handlers[('messages', 'send')] = self._send

    def add(self, identity, message, labels=('INBOX',), initial=False):
        data = message if isinstance(message, bytes) else message.as_bytes()
        self.resources[identity] = {'id': identity, 'threadId': 't' + identity, 'labelIds': list(labels),
                                    'raw': base64.urlsafe_b64encode(data).decode()}
        (self.initial if initial else self.pending).append(identity)

    def _list(self, kwargs):
        if kwargs.get('q'):
            return {}
        return {'messages': [{'id': x} for x in self.initial]}

    def _history(self, kwargs):
        self.history_id += 1
        added, self.pending = self.pending, []
        return {'history': [{'messagesAdded': [{'message': {'id': x}} for x in added]}] if added else [],
                'historyId': str(self.history_id)}

    def _send(self, kwargs):
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(base64.urlsafe_b64decode(kwargs['body']['raw']))
        return {'id': f'sent{len(self.sent)}', 'threadId': f'thread{len(self.sent)}'}

    def recipients(self):
        return [BytesParser(policy=email_policy.default).parsebytes(x)['To'] for x in self.sent]


def mail(sender, to, subject, body, **headers):
    message = EmailMessage()
    message['From'], message['To'], message['Subject'] = sender, to, subject
    for key, value in headers.items():
        message[key.replace('_', '-')] = value
    message.set_content(body)
    return message


def delivery_failure(reference, recipient):
    """A structured Gmail-style delivery-status report for one rejected recipient."""
    lines = ['From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>', 'To: hello@northwind.example.org',
             'Subject: Delivery Status Notification (Failure)', f'References: {reference}', f'In-Reply-To: {reference}',
             'MIME-Version: 1.0', 'Content-Type: multipart/report; report-type=delivery-status; boundary="b1"', '',
             '--b1', 'Content-Type: text/plain; charset="UTF-8"', '', 'Your message was not delivered.',
             '--b1', 'Content-Type: message/delivery-status', '', 'Reporting-MTA: dns; googlemail.com', '',
             f'Final-Recipient: rfc822; {recipient}', 'Action: failed', 'Status: 5.5.1',
             'Diagnostic-Code: smtp; 550 5.5.1 Recipient rejected', '', '--b1--', '']
    return '\r\n'.join(lines).encode()


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv('SEND_MODE', 'dry-run')
    png = tmp_path / 'data/email-signature/synthetic.png'
    png.parent.mkdir(parents=True)
    png.write_bytes(synthetic_png())
    sender = {'version': 1, 'config_id': 'synthetic-mailer', 'from_email': 'hello@northwind.example.org', 'reply_to': 'hello@northwind.example.org',
              'postal_address': POSTAL, 'opt_out_text': OPT_OUT, 'image_mode': 'text_only',
              'signature': {'path': 'data/email-signature/synthetic.png', 'sha256': sha(png)}}
    created = mailer.create(LIMITS, tmp_path)
    path = mailer.default_database(tmp_path)
    source = write_csv(tmp_path / 'leads.csv', lead_rows() + [{'company': 'Broken row', 'email': 'not-an-email'}])
    imported = mailer.import_leads(path, source, attestation=ATTESTATION, attested_by='Synthetic operator')
    capture_csv = write_csv(tmp_path / 'capture.csv', lead_rows())
    engine = make_engine('sqlite:///' + str(path))
    packages = {}
    try:
        enqueue_captures(engine, capture_csv)
        for _ in range(3):
            job = claim(engine, stage='website_capture')
            request = request_for(engine, job)
            result = fake_result(request['website_url'], 'success')
            for page in result['pages']:
                page['visible_text'] = QUOTE
            capture_id = publish_capture(engine, job, request, result, {}, tmp_path / 'output/captures')
            with engine.connect() as conn:
                page = conn.execute(select(s.evidence).where(s.evidence.c.capture_id == capture_id)).mappings().first()
                lead = conn.execute(select(s.leads).where(s.leads.c.id == job['lead_id'])).mappings().one()
            spec = {'version': 1, 'template': 'product-enquiry-v1', 'lead_id': lead['id'], 'lead_revision': lead['revision'],
                    'source_review': {'reviewer': 'Fixture reviewer', 'limitations': ['Synthetic capture text only.']},
                    'proposal': {'title': 'Equipment enquiry', 'rationale': 'A proposed structured enquiry.',
                                 'categories': [{'label': label, 'evidence_id': page['id'], 'quote': QUOTE}
                                                for label in ('commercial refrigeration', 'cooking equipment')]}}
            draft = {'version': 1, 'source_spec': spec, 'signature': sender['signature'],
                     'email': {'from': 'hello@northwind.example.org', 'subject': f"Growth Opportunities for {lead['company']}",
                               'body_text': f"Hello {lead['company']} team,\n\nYour website lists commercial refrigeration "
                                            'and cooking equipment.\n\nWhat does your team need before a quote?'
                                            + CLOSING + CONTACT_TEXT + '\n'}}
            packages[lead['email_key']] = mailer.import_draft(path, draft)['package_id']
        create_campaign(engine, 'batch-1', ['US'], 'Synthetic operator', 'Synthetic campaign evidence', root=tmp_path)
    finally:
        engine.dispose()
    box = Mailbox()
    yield SimpleNamespace(path=path, root=tmp_path, sender=sender, packages=packages, source=source, imported=imported,
                          created=created, box=box, api=GmailAPI(box, enabled=True, mocked=True))


def render(ledger, emails=EMAILS, campaign='batch-1', output=None):
    return mailer.render(ledger.path, campaign, ledger.sender, [ledger.packages[x] for x in emails], output)


def approve_all(ledger, emails=EMAILS, campaign='batch-1'):
    batch = json.loads(open(render(ledger, emails, campaign)['batch_file'], encoding='utf-8').read())
    result = mailer.approve(ledger.path, batch, 'Synthetic operator', 'Synthetic approval of these exact messages', None)
    assert result['approved'] == len(emails), result
    return batch


def send(ledger, limit=10, **kwargs):
    return mailer.send(ledger.path, 'batch-1', limit=limit, execute=True, api=ledger.api, operator='Synthetic operator',
                       sleep=lambda seconds: None, **kwargs)


def query(ledger, statement):
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        with engine.connect() as conn:
            return [dict(x) for x in conn.execute(statement).mappings()]
    finally:
        engine.dispose()


def message_id(ledger, recipient):
    for meta in query(ledger, select(s.gmail_attempts)):
        record, data = g.attempt_snapshot(meta)
        if record['recipient'] == recipient:
            return str(BytesParser(policy=email_policy.default).parsebytes(data)['Message-ID'])


def test_import_reports_bad_rows_records_attestation_and_reimport_keeps_progress_and_stops(ledger):
    assert ledger.created['paused'] and ledger.created['mailbox']['coverage'] == 'not_polled'
    assert ledger.imported['errors'] and ledger.imported['errors'][0]['row'] == 5
    assert sorted(ledger.imported['eligibility_recorded']) == EMAILS
    evidence = query(ledger, select(s.eligibility.c.evidence, s.eligibility.c.reviewer).where(s.eligibility.c.decision == 'eligible'))
    assert len(evidence) == 3 and all('recording date, not the consent date' in x['evidence']
                                      and 'not independently verified' in x['evidence'] for x in evidence)
    approve_all(ledger, EMAILS[:1])
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        suppress(engine, EMAILS[2], 'Opted out before this campaign')
    finally:
        engine.dispose()
    again = mailer.import_leads(ledger.path, ledger.source, attestation=ATTESTATION, attested_by='Synthetic operator')
    assert again['inserted'] == 0 and again['duplicate'] == 3 and again['eligibility_recorded'] == []
    assert len(query(ledger, select(s.leads))) == 3
    assert query(ledger, select(s.suppressions.c.target)) == [{'target': EMAILS[2]}]
    state = mailer.status(ledger.path, 'batch-1')['campaigns']['batch-1']
    assert state['counts'] == {'ready': 1}
    assert state['registered'] and state['configuration']['target_countries'] == ['US']
    assert state['configuration']['reviewer'] == 'Synthetic operator' and state['configuration']['record_sha256']
    assert mailer.status(ledger.path, 'not-registered')['campaigns']['not-registered']['registered'] is False
    # A missing country is never inferred from the operator or address.
    write_csv(ledger.root / 'nocountry.csv', [{'company': 'No Country Co', 'email': 'office@nocountry.example.org'}])
    mailer.import_leads(ledger.path, ledger.root / 'nocountry.csv', attestation=ATTESTATION, attested_by='Synthetic operator')
    assert query(ledger, select(s.leads.c.country).where(s.leads.c.email_key == 'office@nocountry.example.org')) == [{'country': ''}]


def test_review_artifact_exact_approval_and_edit_invalidation(ledger):
    first = render(ledger)
    page = (ledger.root / 'output/mailer/reviews').glob('*/review.html').__next__().read_text(encoding='utf-8')
    batch = json.loads(open(first['batch_file'], encoding='utf-8').read())
    for entry in batch['messages']:
        assert entry['to'] in page and entry['subject'] in page and entry['blockers'] == []
        assert entry['body_text'].endswith(CONTACT_TEXT + '\n\n' + POSTAL + '\n' + OPT_OUT + '\n')
    assert page.count('data:image/png;base64,') == 3 and '<script' not in page
    tampered = json.loads(json.dumps(batch))
    tampered['messages'][0]['subject'] = 'Edited after review'
    refused = mailer.approve(ledger.path, tampered, 'Synthetic operator', 'Approval attempt', [EMAILS[0]])
    assert refused['results'] == [{'to': EMAILS[0], 'result': 'changed_since_review', 'note': 'Render and review again.'}]
    assert query(ledger, select(s.gmail_authorizations)) == []
    chosen = mailer.approve(ledger.path, batch, 'Synthetic operator', 'Approved two exact messages', [EMAILS[0], EMAILS[1]])
    assert [x['result'] for x in chosen['results']] == ['approved', 'approved']
    again = mailer.approve(ledger.path, batch, 'Synthetic operator', 'Approved two exact messages', [EMAILS[0], EMAILS[1]])
    assert [x['result'] for x in again['results']] == ['already_approved', 'already_approved']
    counts = mailer.status(ledger.path, 'batch-1')['campaigns']['batch-1']['counts']
    assert counts == {'ready': 2}  # The unselected message has no outbox slot at all.
    # Editing approved content (new package, revised draft) invalidates that approval.
    outbox = chosen['results'][0]['outbox_id']
    view = revision_view(make_engine('sqlite:///' + str(ledger.path)), outbox, root=ledger.root)
    package = json.loads((ledger.root / 'output/concepts' / ledger.packages[EMAILS[0]] / 'draft-input.json').read_text())
    package['email']['body_text'] = package['email']['body_text'].replace('before a quote', 'before quoting')
    replacement = mailer.import_draft(ledger.path, package, ledger.packages[EMAILS[0]])
    from app.concepts import record_review
    review = record_review(replacement['package_id'], 'approved', 'Synthetic operator', 'Edited copy',
                           replacement['manifest_sha256'], ledger.root)['reviews'][-1]['review_id']
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        revise_draft(engine, outbox, view['revision_id'], view['revision_sha256'], replacement['package_id'], review,
                     ledger.sender, 'Synthetic operator', 'Edited wording', root=ledger.root)
    finally:
        engine.dispose()
    messages = mailer.status(ledger.path, 'batch-1')['campaigns']['batch-1']['messages']
    assert {x['to']: x['status'] for x in messages} == {EMAILS[0]: 'pending_approval', EMAILS[1]: 'ready'}
    mailer.resume(ledger.path, 'Synthetic operator', 'Start synthetic batch')
    assert send(ledger)['outcomes']['accepted'] == 1 and ledger.box.recipients() == [EMAILS[1]]


def test_dry_run_reads_nothing_from_gmail_and_changes_nothing(ledger):
    approve_all(ledger)
    paused = mailer.send(ledger.path, 'batch-1', limit=5)
    assert paused['would_send'] == [] and paused['global_blockers'][0].startswith('paused')
    mailer.resume(ledger.path, 'Synthetic operator', 'Ready to send later')
    before = sha(ledger.path)
    plan = mailer.send(ledger.path, 'batch-1', limit=2)
    assert plan['mode'] == 'dry-run' and plan['submissions'] == 0 and plan['would_poll_first']
    assert len(plan['would_send']) == 2 and set(plan['would_send']) <= set(EMAILS)
    assert ledger.box.calls == [] and sha(ledger.path) == before
    with pytest.raises(ValueError, match='explicit_execution'):
        mailer.send(ledger.path, 'batch-1', execute=True, api=None, operator='Synthetic operator')
    assert ledger.box.calls == []


def test_batch_send_within_limits_and_restart_never_duplicates(ledger):
    approve_all(ledger)
    mailer.resume(ledger.path, 'Synthetic operator', 'Synthetic batch')
    waits = []
    first = mailer.send(ledger.path, 'batch-1', limit=2, execute=True, api=ledger.api, operator='Synthetic operator',
                        sleep=waits.append)
    assert first['outcomes'] == {'accepted': 2, 'failed': 0, 'unknown': 0} and waits == [12]
    assert 'not confirmed Inbox delivery' in first['delivery']
    second = send(ledger)
    assert second['submissions'] == 1 and second['stopped'] == ['nothing_ready']
    third = send(ledger)
    assert third['submissions'] == 0 and sorted(ledger.box.recipients()) == EMAILS
    counts = mailer.status(ledger.path, 'batch-1')['campaigns']['batch-1']['counts']
    assert counts == {'accepted_by_gmail_api': 3}
    # A later campaign never re-sends to a contacted recipient.
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        create_campaign(engine, 'batch-2', ['US'], 'Synthetic operator', 'Second campaign', root=ledger.root)
    finally:
        engine.dispose()
    blocked = render(ledger, campaign='batch-2')['messages']
    assert all(any('Already contacted' in b for b in x['blockers']) for x in blocked)


def test_daily_limit_stops_the_run(ledger, monkeypatch):
    approve_all(ledger)
    config = json.loads(query(ledger, select(s.gmail_control.c.config_json))[0]['config_json'])
    assert config['daily_limit'] == 10
    mailer.resume(ledger.path, 'Synthetic operator', 'Synthetic batch')
    monkeypatch.setattr(mailer, '_global', lambda conn, config, real=mailer._global: (
        lambda row, blocks, quota: (row, blocks, {**quota, 'daily_remaining': max(0, 2 - len(ledger.box.sent))}))(*real(conn, config)))
    result = send(ledger)
    assert result['submissions'] == 2 and result['stopped'] == ['daily_limit_reached'] and len(ledger.box.sent) == 2


def test_unrelated_notifications_never_block_but_related_mail_does(ledger):
    box = ledger.box
    box.add('linkedin1', mail('LinkedIn <messages-noreply@linkedin.com>', 'hello@northwind.example.org', 'You have 1 new message',
                              'Someone sent you a message. View it on LinkedIn.'), ('INBOX', 'CATEGORY_SOCIAL'), True)
    box.add('security1', mail('Google <no-reply@accounts.google.com>', 'hello@northwind.example.org', 'Security alert',
                              'A new sign-in on Windows.'), ('INBOX',), True)
    box.add('manual1', mail('hello@northwind.example.org', EMAILS[1], 'Earlier manual email', 'A manual note.'), ('SENT',), True)
    box.add('linkedin2', mail('LinkedIn <notifications-noreply@linkedin.com>', 'hello@northwind.example.org', 'New message',
                              'A person at www.business2.com wrote to you.'), ('INBOX',), True)
    approve_all(ledger)
    mailer.resume(ledger.path, 'Synthetic operator', 'Synthetic batch')
    result = send(ledger)
    assert sorted(ledger.box.recipients()) == [EMAILS[0]] and result['stopped'] == ['nothing_ready']
    report = mailer.status(ledger.path, 'batch-1')
    messages = {x['to']: x for x in report['campaigns']['batch-1']['messages']}
    assert messages[EMAILS[1]]['status'] == 'held' and messages[EMAILS[2]]['status'] == 'held'
    assert report['mailbox_events']['informational_unrelated'] == 2 and report['mailbox_events']['related_pending_review'] == 2
    events = {x['event_id']: x for x in query(ledger, select(s.mailer_events))}
    stored = {x['provider_id']: x['id'] for x in query(ledger, select(s.gmail_mailbox_messages))}
    assert len(events) == 4 and all(events[stored[x]]['kind'] == 'message' for x in ['linkedin1', 'security1'])
    with pytest.raises(ValueError, match='not_pending_for_lead'):
        mailer.review_event(ledger.path, stored['linkedin1'], EMAILS[1], 'Synthetic operator', 'Not related')
    mailer.review_event(ledger.path, stored['manual1'], EMAILS[1], 'Synthetic operator',
                        'Earlier manual note was a one-off; the approved proposal may follow.')
    send(ledger)
    assert sorted(ledger.box.recipients()) == EMAILS[:2]
    assert len(query(ledger, select(s.gmail_mailbox_messages))) == 4  # Every original event retained.


def test_saved_runtime_events_are_copied_once_and_judged_per_recipient(ledger):
    from app.db import migrate
    runtime = ledger.root / 'saved-runtime.db'
    engine = make_engine('sqlite:///' + str(runtime))
    try:
        migrate(engine)
        resource = {'id': 'old1', 'threadId': 'told1', 'labelIds': ['SENT'], 'raw': base64.urlsafe_b64encode(
            mail('hello@northwind.example.org', 'owner@business0.com', 'Earlier manual outreach', 'Hello.').as_bytes()).decode()}
        with engine.begin() as conn:
            conn.execute(s.gmail_mailbox_messages.insert().values(id='e-old1', provider_id='old1', content_sha256=hashlib.sha256(
                base64.urlsafe_b64decode(resource['raw'])).hexdigest(), resource_json=json.dumps(resource), classification='ambiguous',
                reason='Sent message has no unique exact attempt match', received_at=1))
    finally:
        engine.dispose()
    before = sha(runtime)
    approve_all(ledger)
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        with engine.begin() as conn:
            copied = mailer._copy_events(conn, [str(runtime)], ledger.root)
            assert mailer._copy_events(conn, [str(runtime)], ledger.root) == []  # Identical content is never duplicated.
        assert mailer.scan(engine, ledger.root) == {'message': 1}
    finally:
        engine.dispose()
    assert [x['original_id'] for x in copied] == ['e-old1'] and sha(runtime) == before
    statuses = {x['to']: x for x in mailer.status(ledger.path, 'batch-1')['campaigns']['batch-1']['messages']}
    assert statuses[EMAILS[0]]['status'] == 'held' and 'e-old1' in statuses[EMAILS[0]]['reasons'][0]
    assert statuses[EMAILS[1]]['status'] == statuses[EMAILS[2]]['status'] == 'ready'


def test_reply_opt_out_and_bounce_stop_only_their_recipient(ledger):
    approve_all(ledger)
    mailer.resume(ledger.path, 'Synthetic operator', 'Synthetic batch')
    send(ledger)
    ids = {x: message_id(ledger, x) for x in EMAILS}
    box = ledger.box
    box.add('reply0', mail(EMAILS[0], 'hello@northwind.example.org', 'Re: proposal', 'Thanks, tell me more.',
                           In_Reply_To=ids[EMAILS[0]], References=ids[EMAILS[0]]))
    box.add('optout1', mail(EMAILS[1], 'hello@northwind.example.org', 'Re: proposal', 'unsubscribe',
                            In_Reply_To=ids[EMAILS[1]], References=ids[EMAILS[1]]))
    box.add('bounce2', delivery_failure(ids[EMAILS[2]], EMAILS[2]))
    assert mailer.poll(ledger.path, ledger.api)['coverage'] == 'fresh'
    kinds = {x['kind'] for x in query(ledger, select(s.mailer_events))}
    assert {'reply', 'opt_out', 'bounce'} <= kinds
    holds = {x['email_key']: x['reason'] for x in query(ledger, select(s.gmail_contact_holds))}
    assert set(holds) == set(EMAILS) and 'not a permanent-invalidity finding' in holds[EMAILS[2]]
    assert query(ledger, select(s.suppressions.c.target)) == [{'target': EMAILS[1]}]  # Opt-out only; no bounce suppression.
    # The opt-out survives a repeat import and applies to later campaigns.
    mailer.import_leads(ledger.path, ledger.source, attestation=ATTESTATION, attested_by='Synthetic operator')
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        create_campaign(engine, 'batch-2', ['US'], 'Synthetic operator', 'Second campaign', root=ledger.root)
    finally:
        engine.dispose()
    second = {x['to']: x['blockers'] for x in render(ledger, campaign='batch-2')['messages']}
    assert any(b.startswith('Suppressed') for b in second[EMAILS[1]])
    assert any('Reply hold' in b for b in second[EMAILS[0]]) and any('Delivery failure' in b for b in second[EMAILS[2]])


def test_incomplete_mailbox_reconciliation_never_looks_successful(ledger):
    approve_all(ledger)
    mailer.resume(ledger.path, 'Synthetic operator', 'Synthetic batch')
    pages = iter(range(10 ** 6))
    ledger.box.handlers[('messages', 'list')] = lambda kwargs: {'messages': [], 'nextPageToken': f'page{next(pages)}'}
    result = send(ledger)
    assert result['submissions'] == 0 and result['stopped'][0].startswith('mailbox_reconciliation_incomplete')
    assert ledger.box.sent == [] and mailer.status(ledger.path)['mailbox']['coverage'] == 'incomplete'
    ledger.box.handlers[('messages', 'list')] = lambda kwargs: (_ for _ in ()).throw(GmailAPIError(503))
    with pytest.raises(GmailAPIError):
        mailer.poll(ledger.path, ledger.api)
    assert ledger.box.sent == [] and mailer.status(ledger.path)['mailbox']['coverage'] != 'fresh'


def test_possible_submission_stays_unknown_and_is_never_resent(ledger):
    approve_all(ledger)
    mailer.resume(ledger.path, 'Synthetic operator', 'Synthetic batch')
    ledger.box.send_error = TimeoutError()  # The request may have reached Gmail before the connection was lost.
    first = send(ledger)
    assert first['outcomes']['unknown'] == 1 and first['stopped'] == ['stopped_after_unknown']
    ledger.box.send_error = None
    second = send(ledger)
    assert second['submissions'] == 0 and second['stopped'][0].startswith('unresolved_attempts')
    sends = sum(1 for c, name, _ in ledger.box.calls if (c, name) == ('messages', 'send'))
    assert sends == 1
    attempt = query(ledger, select(s.attempts.c.id).where(s.attempts.c.state == 'unknown'))[0]['id']
    settled = mailer.reconcile(ledger.path, attempt, ledger.api, 'Synthetic operator', 'Sent search found nothing')
    assert settled['reconciliation'] == 'unknown'
    assert send(ledger)['submissions'] == 0
    assert sum(1 for c, name, _ in ledger.box.calls if (c, name) == ('messages', 'send')) == 1


def test_crash_before_submission_blocks_until_reconciled_then_sends_once(ledger, monkeypatch):
    approve_all(ledger, EMAILS[:1])
    mailer.resume(ledger.path, 'Synthetic operator', 'Synthetic batch')
    monkeypatch.setattr(g, '_start_submission', lambda *args: (_ for _ in ()).throw(RuntimeError('Synthetic worker crash')))
    with pytest.raises(RuntimeError):
        send(ledger)
    monkeypatch.undo()
    state = mailer.status(ledger.path, 'batch-1')
    assert not state['enabled'] and state['campaigns']['batch-1']['messages'][0]['status'] == 'unknown'
    assert send(ledger)['stopped'][0].startswith('unresolved_attempts') and ledger.box.sent == []
    attempt = query(ledger, select(s.attempts.c.id).where(s.attempts.c.state == 'unknown'))[0]['id']
    assert mailer.reconcile(ledger.path, attempt, ledger.api, 'Synthetic operator', 'No start marker')['reconciliation'] == 'not_submitted'
    # Proven never submitted: the approved message may go once, and only once.
    assert send(ledger)['outcomes']['accepted'] == 1 and send(ledger)['submissions'] == 0
    assert ledger.box.recipients() == [EMAILS[0]]


def test_expired_approval_is_never_sent_and_a_new_approval_is_needed(ledger, monkeypatch):
    batch = approve_all(ledger, EMAILS[:1])
    mailer.resume(ledger.path, 'Synthetic operator', 'Synthetic batch')
    later = mailer.time.time() + 31 * 86400
    monkeypatch.setattr(mailer, 'time', SimpleNamespace(time=lambda: later, sleep=lambda seconds: None))
    plan = mailer.send(ledger.path, 'batch-1')
    assert plan['would_send'] == [] and plan['queue'][0]['status'] == 'approval_expired'
    auth = query(ledger, select(s.mailer_approvals.c.authorization_id))[0]['authorization_id']
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        with engine.connect() as conn:
            message = conn.execute(select(s.outbox)).mappings().one()
            with pytest.raises(ValueError, match='approval_missing_or_expired'):
                mailer.send_gate(conn, message, auth, ledger.root)
    finally:
        engine.dispose()
    again = mailer.approve(ledger.path, batch, 'Synthetic operator', 'Renewed approval', None)
    assert again['results'][0]['result'] == 'approved' and mailer.send(ledger.path, 'batch-1')['would_send'] == [EMAILS[0]]
    monkeypatch.undo()
    assert send(ledger)['outcomes']['accepted'] == 1 and ledger.box.recipients() == [EMAILS[0]]


def test_provider_refusals_fail_definitively_and_pause_at_mailbox_scope(ledger):
    approve_all(ledger)
    mailer.resume(ledger.path, 'Synthetic operator', 'Synthetic batch')
    ledger.box.send_error = RESTError(400)
    first = send(ledger, limit=1)
    assert first['results'][0]['state'] == 'failed' and not mailer.status(ledger.path)['paused']
    ledger.box.send_error = RESTError(429)
    second = send(ledger, limit=5)
    assert second['outcomes'] == {'accepted': 0, 'failed': 1, 'unknown': 0} and second['stopped'] == ['stopped_after_failed']
    state = mailer.status(ledger.path)
    assert state['paused'] and 'HTTP 429' in state['global_blockers'][0]
    assert mailer.send(ledger.path, 'batch-1')['would_send'] == []
    ledger.box.send_error = None
    mailer.resume(ledger.path, 'Synthetic operator', 'Rate limit window passed')
    third = send(ledger)
    assert third['outcomes']['accepted'] == 2  # The refused message once more, then the next; never the 400 one.
    statuses = {x['to']: x['status'] for x in mailer.status(ledger.path, 'batch-1')['campaigns']['batch-1']['messages']}
    assert statuses == {EMAILS[0]: 'failed', EMAILS[1]: 'accepted_by_gmail_api', EMAILS[2]: 'accepted_by_gmail_api'}
    assert sorted(ledger.box.recipients()) == EMAILS[1:]


def test_unapproved_and_suppressed_recipients_are_never_sent(ledger):
    approve_all(ledger, EMAILS[:2])
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        suppress(engine, 'business1.com', 'Organization asked not to be contacted', scope='domain')
    finally:
        engine.dispose()
    mailer.resume(ledger.path, 'Synthetic operator', 'Synthetic batch')
    send(ledger)
    assert ledger.box.recipients() == [EMAILS[0]]
    statuses = {x['to']: x['status'] for x in mailer.status(ledger.path, 'batch-1')['campaigns']['batch-1']['messages']}
    assert statuses == {EMAILS[0]: 'accepted_by_gmail_api', EMAILS[1]: 'suppressed'}


def test_real_adapter_requires_explicit_execution_and_never_reads_tokens_in_dry_run(ledger, monkeypatch):
    api = mailer.gmail_api(ledger.root / 'output/no-such-token.json', allow_send=True)
    with pytest.raises(ValueError, match='explicit --execute'):
        api.profile()
    monkeypatch.setenv('SEND_MODE', 'gmail-controlled-test')
    with pytest.raises(ValueError):
        mailer.send(ledger.path, 'batch-1', execute=True, api=ledger.api, operator='Synthetic operator')
    monkeypatch.setenv('SEND_MODE', 'dry-run')
    runner = CliRunner()
    plan = runner.invoke(app, ['mail-send', '--campaign', 'batch-1', '--database', str(ledger.path),
                               '--token-file', str(ledger.root / 'output/no-such-token.json')])
    assert plan.exit_code == 0 and json.loads(plan.stdout)['submissions'] == 0
    refused = runner.invoke(app, ['mail-send', '--campaign', 'batch-1', '--database', str(ledger.path), '--execute'])
    assert refused.exit_code == 1 and 'requires --token-file' in refused.stderr
    shown = runner.invoke(app, ['mail-status', '--database', str(ledger.path)])
    assert shown.exit_code == 0 and json.loads(shown.stdout)['emails_sent'] == 0
    # The operator approval command: an explicit selection is required, and only the batch's recipients count.
    batch = render(ledger, EMAILS[:1])['batch_file']
    approve = ['mail-approve', '--batch', batch, '--reviewer', 'Synthetic operator', '--statement', 'Synthetic approval',
               '--database', str(ledger.path)]
    assert 'choose --all or one or more --recipient' in runner.invoke(app, approve).stderr
    assert runner.invoke(app, approve + ['--recipient', EMAILS[1]]).exit_code == 1
    approved = runner.invoke(app, approve + ['--recipient', EMAILS[0]])
    assert approved.exit_code == 0 and json.loads(approved.stdout)['approved'] == 1


def test_failed_initialization_leaves_no_ledger_and_a_rerun_creates_one(tmp_path, monkeypatch):
    def interrupted(conn, runtimes, root=None):
        raise RuntimeError('synthetic interruption after migration')
    monkeypatch.setattr(mailer, '_copy_events', interrupted)
    with pytest.raises(RuntimeError):
        mailer.create(LIMITS, tmp_path)
    assert not mailer.default_database(tmp_path).exists() and not (mailer.folder(tmp_path) / 'mail.json').exists()
    monkeypatch.undo()
    assert mailer.create(LIMITS, tmp_path)['paused']
    with pytest.raises(ValueError, match='mailer_ledger_exists'):
        mailer.create(LIMITS, tmp_path)


def mockup(name, png):
    return {'filename': name, 'sha256': hashlib.sha256(png).hexdigest(), 'width': 1, 'height': 1, 'bytes': len(png),
            'content_type': 'image/png', 'alt': f'Proposed {name} mockup', 'cid': f'{name}-synthetic@northwind.example.org',
            'data_base64': base64.b64encode(png).decode('ascii')}


def test_review_states_every_included_image_and_its_delivery(ledger):
    result = render(ledger, EMAILS[:1])
    entry = json.loads(open(result['batch_file'], encoding='utf-8').read())['messages'][0]
    assert entry['image_mode'] == 'text_only' and entry['assets'] == [] and entry['package_email_inclusion'] == 'none'
    assert '_mockup_data' not in entry and entry['package_mockups'] == []
    page = open(result['review_html'], encoding='utf-8').read()
    assert 'Mockup: none.' in page and 'email_inclusion=none' in page
    assert 'Signature banner signature.png' in page and 'Content-ID signature-' in page and 'not a file attachment' in page
    assert 'src="data:image/png;base64,' in page and 'src="cid:' not in page


def test_included_mockups_are_shown_inline_and_bound_to_approval(ledger, monkeypatch):
    visual = {**ledger.sender, 'image_mode': 'visual', 'raster_bundle_id': 'synthetic', 'raster_manifest_sha256': '0' * 64}
    # A raster bundle that does not come from this package's own mockups blocks instead of being reused.
    blocked = mailer.render(ledger.path, 'batch-1', visual, [ledger.packages[EMAILS[0]]])
    assert blocked['messages'][0]['blockers'] == ["Visual mode needs a raster bundle made from this package's own mockups; none matches."]
    first = [mockup('desktop.png', synthetic_png()), mockup('mobile.png', synthetic_png())]
    monkeypatch.setattr(mailer, '_mockups', lambda *args: first)
    result = mailer.render(ledger.path, 'batch-1', visual, [ledger.packages[EMAILS[0]]])
    batch = json.loads(open(result['batch_file'], encoding='utf-8').read())
    assert [a['filename'] for a in batch['messages'][0]['assets']] == ['desktop.png', 'mobile.png']
    assert all('data_base64' not in a for a in batch['messages'][0]['assets'])
    page = open(result['review_html'], encoding='utf-8').read()
    assert 'Mockup desktop.png' in page and 'Content-ID desktop.png-synthetic@northwind.example.org' in page and 'src="cid:' not in page
    # A changed image, or a batch reviewed before images were bound, cannot reuse the review.
    changed = mockup('desktop.png', synthetic_png() + b'\0')
    monkeypatch.setattr(mailer, '_mockups', lambda *args: [changed, first[1]])
    refused = mailer.approve(ledger.path, batch, 'Synthetic operator', 'Synthetic approval', None)
    assert [x['result'] for x in refused['results']] == ['changed_since_review']
    monkeypatch.setattr(mailer, '_mockups', lambda *args: [])
    old = json.loads(open(render(ledger, EMAILS[:1])['batch_file'], encoding='utf-8').read())
    for item in old['messages']:
        del item['assets']
    refused = mailer.approve(ledger.path, old, 'Synthetic operator', 'Synthetic approval', None)
    assert [x['result'] for x in refused['results']] == ['changed_since_review']
    assert query(ledger, select(s.mailer_approvals)) == []


def test_package_mockups_go_inline_per_message_supersede_text_only_and_bind_approval(ledger, fonts):
    from app import raster
    from app.materialization import mime_bytes
    from app.message_review import load_revisions
    old = ledger.packages[EMAILS[0]]
    draft = json.loads((ledger.root / 'output/concepts' / old / 'draft-input.json').read_bytes())
    intro = 'The mockup below shows the idea with demo data.'
    draft = {**draft, 'version': 2, 'mockups': mockup_files(ledger.root, intro=intro)}
    new = mailer.import_draft(ledger.path, draft, previous=old)['package_id']
    bundle = raster.export_rasters(new, fonts, root=ledger.root)
    own = {new: {'raster_bundle_id': bundle['bundle_id'], 'raster_manifest_sha256': bundle['manifest_sha256']}}
    # Without its own bundle the visual package is blocked; the text-only version it replaces is superseded.
    plain = mailer.render(ledger.path, 'batch-1', ledger.sender, [new])['messages'][0]['blockers']
    assert plain and 'mail-render --raster' in plain[0]
    assert render(ledger, EMAILS[:1])['messages'][0]['blockers'] == [f'Superseded by newer package {new}; review that version instead.']
    result = mailer.render(ledger.path, 'batch-1', ledger.sender, [new, ledger.packages[EMAILS[1]]], rasters=own)
    batch = json.loads(open(result['batch_file'], encoding='utf-8').read())
    visual, text_only = batch['messages']
    assert visual['raster'] == own[new] and [a['sha256'] for a in visual['assets']] == [a['sha256'] for a in bundle['assets']]
    assert text_only['raster'] is None and text_only['assets'] == [] and not visual['blockers']
    assert visual['mockup_intro'] == intro and text_only['mockup_intro'] is None and 'mockup' not in visual['body_text']
    page = open(result['review_html'], encoding='utf-8').read()
    shown = (Path(bundle['directory']) / 'desktop.png').read_bytes()
    assert base64.b64encode(shown).decode() in page and 'Mockups from this package' in page and 'src="cid:' not in page
    # A different raster of the same package, or a damaged image, no longer matches the reviewed batch.
    other = raster.export_rasters(new, fonts, scale=2, root=ledger.root)
    swapped = json.loads(json.dumps(batch))
    swapped['messages'][0]['raster'] = {'raster_bundle_id': other['bundle_id'], 'raster_manifest_sha256': other['manifest_sha256']}
    assert [x['result'] for x in mailer.approve(ledger.path, swapped, 'Synthetic operator', 'Synthetic approval',
                                                [EMAILS[0]])['results']] == ['changed_since_review']
    reworded = json.loads(json.dumps(batch))
    reworded['messages'][0]['mockup_intro'] = 'A different introduction with demo data.'
    assert [x['result'] for x in mailer.approve(ledger.path, reworded, 'Synthetic operator', 'Synthetic approval',
                                                [EMAILS[0]])['results']] == ['changed_since_review']
    png = Path(bundle['directory']) / 'mobile.png'
    original = png.read_bytes()
    png.write_bytes(original[:-12] + b'\0' * 12)
    assert [x['result'] for x in mailer.approve(ledger.path, batch, 'Synthetic operator', 'Synthetic approval',
                                                [EMAILS[0]])['results']] == ['changed_since_review']
    assert query(ledger, select(s.mailer_approvals)) == []
    png.write_bytes(original)
    approved = mailer.approve(ledger.path, batch, 'Synthetic operator', 'Synthetic approval', [EMAILS[0]])
    assert [x['result'] for x in approved['results']] == ['approved']
    with make_engine('sqlite:///' + str(ledger.path)).connect() as conn:
        row = conn.execute(select(s.outbox).where(s.outbox.c.id == approved['results'][0]['outbox_id'])).mappings().one()
        message = load_revisions(conn, dict(row), ledger.root)[-1]['message']
    parsed = BytesParser(policy=email_policy.default).parsebytes(mime_bytes(message))
    images = {str(p['Content-ID']).strip('<>'): p.get_payload(decode=True) for p in parsed.walk() if p.get_content_type() == 'image/png'}
    assert {k: hashlib.sha256(v).hexdigest() for k, v in images.items() if not k.startswith('signature-')} == \
        {f'{a["filename"][:-4]}-{a["sha256"]}@northwind.example.org': a['sha256'] for a in bundle['assets']}
    html = parsed.get_body(preferencelist=('html',)).get_content()
    assert set(re.findall(r'src="cid:([^"]+)"', html)) == set(images) and len(images) == 3
    assert html.count(intro) == 1 and html.index(intro) < html.index('cid:desktop-')
    assert 'mockup' not in parsed.get_body(preferencelist=('plain',)).get_content()
