"""SETUP_AND_USAGE.md first-run walkthrough on an empty folder, with mocked external services.

Each step runs the documented command (CLI where one exists) and feeds the next step only
with what the previous one produced. Mocked: the Docker capture browser (synthetic page
results), Google consent (synthetic OAuth flow) and Gmail at the HTTP layer, so the real
mailer transport reads the provisioned token file. Not live verification of any of them.
"""
import base64
from email import policy as email_policy
from email.message import EmailMessage
from email.parser import BytesParser
import functools
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from app import capture as capture_module, cli, mailer, raster, schema as s
from app.db import make_engine
from app.gmail_api import GmailAPI
from synthetic_identity import CLOSING, CONTACT_TEXT, NORTHWIND, SENDER
from test_capture import fake_result
from test_signature import synthetic_png
from test_visual_email import fonts

GUIDE = (Path(__file__).resolve().parents[1] / 'SETUP_AND_USAGE.md').read_text(encoding='utf-8')
SPEC = importlib.util.spec_from_file_location(
    'walkthrough_oauth', Path(__file__).resolve().parents[1] / 'scripts/gmail_readonly_oauth.py')
oauth = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(oauth)
ACCESS = 'SYNTHETIC-ACCESS-NEVER-PRINT'
TEXT = 'We supply commercial refrigeration and cooking equipment for restaurants.'
CONTACTS = [('Business Zero Supply', 'owner@business0.com', 'https://business0.com/'),
            ('Business One Supply', 'office@business1.com', 'https://business1.com/')]


class FakeGmail:
    """Gmail REST endpoints at the HTTP layer; every request must carry the token file's bearer."""
    def __init__(self, access, mailbox='hello@northwind.example.org'):
        self.access, self.mailbox = access, mailbox
        self.resources, self.initial, self.pending, self.sent, self.paths = {}, [], [], [], []
        self.history_id = 100

    def add(self, identity, message, labels=('INBOX',), initial=False):
        self.resources[identity] = {'id': identity, 'threadId': 't' + identity, 'labelIds': list(labels),
                                    'raw': base64.urlsafe_b64encode(message.as_bytes()).decode()}
        (self.initial if initial else self.pending).append(identity)

    def handle(self, verb, url, body, headers):
        if headers.get('Authorization') != 'Bearer ' + self.access:
            return 401, {}
        parts = urlsplit(url)
        path, query = parts.path.removeprefix('/gmail/v1/users/me/'), parse_qs(parts.query)
        self.paths.append((verb, path))
        if path == 'profile':
            return 200, {'emailAddress': self.mailbox, 'historyId': str(self.history_id)}
        if path == 'messages' and verb == 'GET':
            return 200, {} if 'q' in query else {'messages': [{'id': x} for x in self.initial]}
        if path == 'history':
            self.history_id += 1
            added, self.pending = self.pending, []
            return 200, {'history': [{'messagesAdded': [{'message': {'id': x}} for x in added]}] if added else [],
                         'historyId': str(self.history_id)}
        if path == 'messages/send':
            data = base64.urlsafe_b64decode(json.loads(body)['raw'])
            self.sent.append(data)
            identity = f'sent{len(self.sent)}'
            self.resources[identity] = {'id': identity, 'threadId': 'thread' + identity, 'labelIds': ['SENT'],
                                        'raw': base64.urlsafe_b64encode(data).decode()}
            self.pending.append(identity)
            return 200, {'id': identity, 'threadId': 'thread' + identity}
        if path.startswith('messages/'):
            return 200, self.resources[path.removeprefix('messages/')]
        return 404, {}

    def connection(self):
        gmail = self
        class Connection:
            def request(self, verb, url, body=None, headers=None):
                self.reply = gmail.handle(verb, url, body, headers or {})
            def getresponse(self):
                status, value = self.reply
                data = json.dumps(value).encode()
                return SimpleNamespace(status=status, read=lambda n: data)
            def close(self):
                pass
        return Connection()


def guide_json(start):
    return re.search(r'```json\n(' + re.escape(start) + r'.*?)```', GUIDE, re.S).group(1)


def run(*args, ok=True):
    result = CliRunner().invoke(cli.app, [str(x) for x in args])
    if ok:
        assert result.exit_code == 0, (args[0], result.stdout, result.stderr)
    return result


def output(*args):
    return json.loads(run(*args).stdout)


def test_documented_first_run_on_an_empty_folder(tmp_path, monkeypatch, request):
    root = tmp_path / 'outreach-system'
    root.mkdir()
    monkeypatch.delenv('SEND_MODE', raising=False)
    monkeypatch.setattr(cli, 'ROOT', root)  # The project folder chosen before initialization.
    try:
        font_files = request.getfixturevalue('fonts')
    except pytest.skip.Exception:
        font_files = None  # Without the optional renderer, both emails are text-only.
    ledger = root / 'output/mailer/mail.db'
    config = root / 'config'
    for folder in ('config/campaigns', 'input/drafts', 'data/email-signature', 'data/mockups', 'output/credentials'):
        (root / folder).mkdir(parents=True)

    # Step 4: the business identity, from the shipped template with every placeholder replaced.
    template = json.loads((Path(__file__).resolve().parents[1] / 'config/business.example.json').read_text(encoding='utf-8'))
    assert set(template) == set(NORTHWIND) | {'positioning', 'email_language', 'subject_template'}
    filled = {**template, **NORTHWIND, 'positioning': 'a synthetic studio that designs ordering tools for test kitchens'}
    (config / 'business.json').write_text(json.dumps(filled), encoding='utf-8')
    monkeypatch.setenv('OUTREACH_BUSINESS_CONFIG', str(config / 'business.json'))

    # Initialize: the documented limits file, then mail-init (new installation: empty and paused).
    limits = {'version': 1, 'evidence_kind': 'gmail-controlled-test', 'daily_limit': 20, 'window_limit': 1,
              'window_seconds': 120, 'poll_max_age_seconds': 120}
    (config / 'mailer.json').write_text(json.dumps(limits), encoding='utf-8')
    created = output('mail-init', '--config', config / 'mailer.json')
    assert created['paused'] and not created['enabled'] and created['mailbox']['coverage'] == 'not_polled'
    assert 'mailer_ledger_exists' in run('mail-init', '--config', config / 'mailer.json', ok=False).stderr
    campaign = {'campaign': 'first-batch', 'purpose': 'commercial', 'target_countries': ['US'],
                'reviewer': 'Synthetic operator', 'evidence': 'Synthetic campaign scope'}
    (config / 'campaigns/first-batch.json').write_text(json.dumps(campaign), encoding='utf-8')
    run('campaign-create', '--config', config / 'campaigns/first-batch.json', '--database', ledger)

    # Step 5: the sender settings, taking the sender address from config/business.json.
    png = root / 'data/email-signature/signature.png'
    png.write_bytes(synthetic_png())
    signature = {'path': 'data/email-signature/signature.png', 'sha256': hashlib.sha256(png.read_bytes()).hexdigest()}
    business = json.loads((config / 'business.json').read_text(encoding='utf-8'))
    sender = {'version': 1, 'config_id': 'sender-1', 'from_email': business['sender_email'], 'reply_to': None,
              'postal_address': 'SYNTHETIC ADDRESS, Fixture City', 'opt_out_text': 'Reply to opt out.',
              'image_mode': 'text_only', 'signature': signature}
    (config / 'sender.json').write_text(json.dumps(sender), encoding='utf-8')

    # Import contacts with the operator's own attestation (section 4).
    header = 'company,contact_name,email,website,country,timezone,industry,source_url,notes,phone'
    assert header in GUIDE
    csv = root / 'input/contacts.csv'
    csv.write_text(header + '\n' + ''.join(f'{c},,{e},{w},US,America/Chicago,Wholesale,,Synthetic,\n'
                                           for c, e, w in CONTACTS) + 'Broken row,,not-an-email,,US,,,,,\n', encoding='utf-8')
    imported = json.loads(run('mail-import', csv, '--consent-attestation', 'Synthetic consent statement',
                              '--attested-by', 'Synthetic operator', '--database', ledger, ok=False).stdout)
    assert imported['inserted'] == 2 and imported['errors'][0]['row'] == 4
    assert sorted(imported['eligibility_recorded']) == sorted(e for _, e, _ in CONTACTS)

    # Step 9: queue-captures and run-captures as documented; only the Docker browser is replaced.
    monkeypatch.setenv('DATABASE_URL', 'sqlite:///' + str(ledger))
    capture_csv = root / 'input/capture-1.csv'
    capture_csv.write_text(header + '\n' + ''.join(f'{c},,{e},{w},US,America/Chicago,Wholesale,,Synthetic,\n'
                                                   for c, e, w in CONTACTS), encoding='utf-8')
    class Browser:
        image = 'synthetic-browser'
        def render(self, url, settings, broker, heartbeat):
            result = fake_result(url, 'success')
            for page in result['pages']:
                page['visible_text'] = TEXT
            return result
    monkeypatch.setattr(capture_module, 'require_verified_runtime', lambda: Browser())
    original_publish = capture_module.publish_capture
    monkeypatch.setattr(capture_module, 'publish_capture',
                        lambda *a, **kw: original_publish(*a, output_root=root / 'output/captures', **kw))
    run('queue-captures', '--pilot-csv', capture_csv, '--limit', 2, '--campaign', 'first-batch')
    captured = output('run-captures', '--pilot-csv', capture_csv, '--limit', 2, '--campaign', 'first-batch')
    assert sorted(x['status'] for x in captured['captures']) == ['success', 'success']
    run('capture-report', '--output', root / 'output/capture-review.html')

    # Find the IDs and quotations exactly as section 5.2 reads them from each manifest.
    found = {}
    for manifest in (root / 'output/captures').glob('*/manifest.json'):
        m = json.loads(manifest.read_text(encoding='utf-8'))
        page = next(p for p in m['evidence'] if p['http_status'] == 200 and p['viewport'] == 'desktop')
        assert {'id', 'source_url', 'viewport', 'http_status', 'text_path'} <= set(page)
        found[m['lead_id']] = (m['lead_revision'], page['id'], (root / page['text_path']).read_text(encoding='utf-8'))
    assert len(found) == 2

    # Write and import drafts from the guide's sample (section 5.3); the second gets mockups (5.4).
    snippet = re.search(r'-c "(import json; from app.signature import ending; print\(json.dumps\(ending\(\)\)\))"', GUIDE).group(1)
    printed = subprocess.run([sys.executable, '-B', '-c', snippet], capture_output=True, text=True, check=True,
                             cwd=Path(__file__).resolve().parents[1], env={**os.environ}).stdout.strip()
    ending = json.loads(printed)  # Pasted without the outer quotation marks, i.e. the decoded string.
    assert ending == CLOSING + CONTACT_TEXT + '\n'
    packages, rasters = [], []
    for number, (lead_id, (revision, evidence_id, text)) in enumerate(sorted(found.items())):
        draft = json.loads(guide_json('{\n  "version": 1,'))
        spec = draft['source_spec']
        spec.update(lead_id=lead_id, lead_revision=revision)
        spec['source_review']['reviewer'] = 'Synthetic operator'
        quote = 'refrigeration and cooking equipment'
        assert quote in text
        for category in spec['proposal']['categories']:
            category.update(evidence_id=evidence_id, quote=quote)
        draft['email']['subject'] = 'A faster equipment enquiry'
        draft['email']['from'] = SENDER
        draft['email']['body_text'] = draft['email']['body_text'].replace('REPLACE team', 'there').replace(
            'REPLACE your message.', 'Your website lists refrigeration and cooking equipment.').replace(
            'PASTE-REQUIRED-ENDING-HERE', ending)
        draft['signature'] = signature
        visual = font_files is not None and number == 1
        if visual:
            desktop = re.search(r'```xml\n(.*?)```', GUIDE, re.S).group(1)
            mobile = desktop.replace('688', '300').replace('640', '252')
            views = {'desktop': desktop, 'mobile': mobile}
            mockups = json.loads('{' + guide_json('"mockups": {') + '}')['mockups']
            for view, svg in views.items():
                path = root / f'data/mockups/{view}.svg'
                path.write_text(svg, encoding='utf-8')
                mockups[view].update(path=f'data/mockups/{view}.svg', sha256=hashlib.sha256(path.read_bytes()).hexdigest())
            draft.update(version=2, mockups=mockups)
        draft_file = root / f'input/drafts/draft-{number}.json'
        draft_file.parent.mkdir(parents=True, exist_ok=True)
        draft_file.write_text(json.dumps(draft), encoding='utf-8')
        package = output('mail-import-draft', draft_file, '--database', ledger)
        assert Path(package['review']).is_file()
        packages.append(package['package_id'])
        if visual:
            monkeypatch.setattr(raster, 'export_rasters', functools.partial(raster.export_rasters, root=root))
            bundle = output('concept-raster', package['package_id'], '--font-file', font_files[0],
                            '--bold-font-file', font_files[1])
            rasters.append(f"{package['package_id']}={bundle['bundle_id']}:{bundle['manifest_sha256']}")

    # Preview, approve and dry-run (sections 6 and 7.1).
    render_args = ['mail-render', '--campaign', 'first-batch', '--sender-config', config / 'sender.json', '--database', ledger]
    for package_id in packages:
        render_args += ['--package', package_id]
    for value in rasters:
        render_args += ['--raster', value]
    rendered = output(*render_args)
    assert [x['blockers'] for x in rendered['messages']] == [[], []]
    batch = json.loads(Path(rendered['batch_file']).read_text(encoding='utf-8'))
    assert sum(len(x['assets']) for x in batch['messages']) == (2 if font_files else 0)
    approve = ['mail-approve', '--batch', rendered['batch_file'], '--reviewer', 'Synthetic operator',
               '--statement', 'Synthetic approval of these exact messages', '--database', ledger]
    for _, email, _ in CONTACTS:
        approve += ['--recipient', email]
    assert output(*approve)['approved'] == 2
    plan = output('mail-send', '--campaign', 'first-batch', '--limit', 5, '--database', ledger)
    assert plan['would_send'] == [] and plan['global_blockers'][0].startswith('paused') and plan['gmail_requests'] == 0

    # Connect Gmail: the documented OAuth helper (mailer mode) with synthetic Google consent.
    client = tmp_path / 'client_secret.json'
    client.write_text(json.dumps({'installed': {'client_id': 'synthetic', 'client_secret': 'synthetic',
                                                'token_uri': oauth.TOKEN_URL, 'auth_uri': oauth.AUTH_URL}}))
    granted = {'scope': ' '.join(oauth.MAILER_SCOPES), 'access_token': ACCESS, 'token_type': 'Bearer',
               'expires_at': time.time() + 3600}
    session = SimpleNamespace(token=granted, adapters={}, close=lambda: None)
    session.mount = lambda prefix, adapter: session.adapters.update({prefix: adapter})
    flow = SimpleNamespace(oauth2session=session)
    flow.run_local_server = lambda **kwargs: setattr(session.adapters['https://'], 'validated_token',
                                                     oauth.validate_token(granted, scopes=oauth.MAILER_SCOPES))
    oauth.provision(root, client, lambda config, **kwargs: flow, mailer=True)
    token = sorted((root / 'output/credentials').glob('mailer-*.json'))[-1]  # The guide picks the newest file.

    # Gmail is faked at HTTP; the real mailer transport reads the token file. Time advances only by pacing.
    gmail = FakeGmail(ACCESS)
    gmail.add('notice1', mail('LinkedIn <messages-noreply@linkedin.com>', 'hello@northwind.example.org', 'New message', 'View it.'),
              initial=True)
    monkeypatch.setattr(mailer, 'gmail_api', lambda token_file, *, allow_send: GmailAPI(
        mailer.MailerService(token_file, allow_send=allow_send, connection_factory=gmail.connection), enabled=True))
    clock = [time.time()]
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    waits = []
    def pace(seconds):
        waits.append(seconds); clock[0] += seconds
    monkeypatch.setattr(mailer, 'send', functools.partial(mailer.send, sleep=pace))

    # Troubleshooting rows: a wrong account and an expired token stop before anything is read or sent.
    gmail.mailbox = 'someone-else@example.org'
    assert 'Authenticated mailbox differs' in run('mail-poll', '--token-file', token, '--execute',
                                                  '--database', ledger, ok=False).stderr
    gmail.mailbox = 'hello@northwind.example.org'
    expired = root / 'output/credentials/expired.json'
    expired.write_text(json.dumps({'access_token': ACCESS, 'expires_at': clock[0] - 60}))
    before = len(gmail.paths)
    assert run('mail-poll', '--token-file', expired, '--execute', '--database', ledger, ok=False).exit_code == 1
    assert len(gmail.paths) == before

    # First mailbox check, then the bounded send with pause afterwards (sections 7.2 and 7.3).
    assert output('mail-poll', '--token-file', token, '--execute', '--database', ledger)['coverage'] == 'fresh'
    run('mail-resume', '--operator', 'Synthetic operator', '--notes', 'Send run', '--database', ledger)
    try:
        sent = output('mail-send', '--campaign', 'first-batch', '--limit', 5, '--execute', '--token-file', token,
                      '--operator', 'Synthetic operator', '--database', ledger)
    finally:
        run('mail-pause', '--reason', 'Send run finished', '--operator', 'Synthetic operator', '--database', ledger)
    assert sent['outcomes'] == {'accepted': 2, 'failed': 0, 'unknown': 0} and sent['stopped'] == ['nothing_ready']
    assert waits == [120] and 'not confirmed Inbox delivery' in sent['delivery']
    delivered = [BytesParser(policy=email_policy.default).parsebytes(x) for x in gmail.sent]
    assert sorted(str(x['To']) for x in delivered) == sorted(e for _, e, _ in CONTACTS)
    assert all(str(x['From']) == 'hello@northwind.example.org' for x in delivered)
    inline = [p for x in delivered for p in x.walk() if p.get_content_type() == 'image/png']
    # Signature banner in both; the second also carries its desktop and mobile mockups.
    assert len(inline) == (4 if font_files else 2) and all(p.get_content_disposition() == 'inline' for p in inline)

    # Check results: a reply holds only its sender; status shows the paused mailer and both acceptances.
    first = delivered[0]
    reply = mail(str(first['To']), 'hello@northwind.example.org', 'Re: ' + str(first['Subject']), 'Tell me more.')
    reply['In-Reply-To'] = reply['References'] = str(first['Message-ID'])
    gmail.add('reply1', reply)
    clock[0] += 300
    assert output('mail-poll', '--token-file', token, '--execute', '--database', ledger)['coverage'] == 'fresh'
    state = output('mail-status', '--campaign', 'first-batch', '--database', ledger)
    assert state['paused'] and not state['enabled'] and state['global_blockers'][0].startswith('paused')
    assert state['campaigns']['first-batch']['counts'] == {'accepted_by_gmail_api': 2}
    assert state['stops']['contact_holds'] == 1 and state['mailbox_events']['informational_unrelated'] == 1
    engine = make_engine('sqlite:///' + str(ledger))
    try:
        with engine.connect() as conn:
            held = conn.execute(select(s.gmail_contact_holds.c.email_key)).scalars().all()
    finally:
        engine.dispose()
    assert held == [str(first['To'])]
    # No step read or wrote the real project folder's output.
    assert all(str(root) in str(Path(x)) for x in (rendered['batch_file'], rendered['review_html'], token))


def mail(sender, to, subject, body):
    message = EmailMessage()
    message['From'], message['To'], message['Subject'] = sender, to, subject
    message.set_content(body)
    return message
