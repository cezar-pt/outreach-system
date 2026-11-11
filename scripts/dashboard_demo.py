"""Run the dashboard on SYNTHETIC demo data with a MOCKED Gmail mailbox (development and screenshots only).

    python scripts/dashboard_demo.py --folder C:\\Temp\\dash-demo [--port 8766]

Creates a new, separate demo project folder (never this installation): a synthetic business identity,
a mocked-API mailer ledger with three synthetic contacts, captures, packages and a registered campaign,
reusing the test-suite fixtures. Gmail is an in-memory mock; nothing leaves this computer. The dashboard
shows a permanent demo banner. Delete the folder afterwards.
"""
import argparse
import json
import os
from pathlib import Path
import sys
import threading

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT), str(PROJECT / 'tests')]


def build(folder):
    from sqlalchemy import select
    from app import mailer, schema as s
    from app.adoption_inventory import sha
    from app.campaigns import create_campaign
    from app.capture import enqueue_captures, publish_capture
    from app.db import make_engine
    from app.jobs import claim
    from synthetic_identity import CLOSING, CONTACT_TEXT
    from test_capture import fake_result, request_for
    from test_mailer import LIMITS, QUOTE, lead_rows, write_csv
    from test_signature import synthetic_png

    png = folder / 'data/email-signature/synthetic.png'
    png.parent.mkdir(parents=True)
    png.write_bytes(synthetic_png())
    sender = {'version': 1, 'config_id': 'demo-sender', 'from_email': 'hello@northwind.example.org',
              'reply_to': 'hello@northwind.example.org', 'postal_address': 'SYNTHETIC ADDRESS, Fixture City',
              'opt_out_text': 'Reply to this email to opt out of further messages.', 'image_mode': 'text_only',
              'signature': {'path': 'data/email-signature/synthetic.png', 'sha256': sha(png)}}
    inputs = folder / 'output/mailer-inputs'
    inputs.mkdir(parents=True)
    (inputs / 'sender-demo-batch.json').write_text(json.dumps(sender, indent=2), encoding='utf-8')
    mailer.create(LIMITS, folder)
    path = mailer.default_database(folder)
    rows = lead_rows()
    mailer.import_leads(path, write_csv(folder / 'demo-contacts.csv', rows),
                        attestation='Synthetic demo contacts; no real person.', attested_by='Demo operator')
    write_csv(folder / 'demo-new-contacts.csv', [{'company': 'Business 3', 'email': 'contact3@business3.example.com',
                                                   'country': 'US', 'notes': 'Synthetic'},
                                                  {'company': 'Broken row', 'email': 'not-an-email'}])
    engine = make_engine('sqlite:///' + str(path))
    try:
        enqueue_captures(engine, write_csv(folder / 'capture.csv', rows))
        for _ in range(3):
            job = claim(engine, stage='website_capture')
            request = request_for(engine, job)
            result = fake_result(request['website_url'], 'success')
            for page in result['pages']:
                page['visible_text'] = QUOTE
            capture_id = publish_capture(engine, job, request, result, {}, folder / 'output/captures')
            with engine.connect() as conn:
                page = conn.execute(select(s.evidence).where(s.evidence.c.capture_id == capture_id)).mappings().first()
                lead = conn.execute(select(s.leads).where(s.leads.c.id == job['lead_id'])).mappings().one()
            spec = {'version': 1, 'template': 'product-enquiry-v1', 'lead_id': lead['id'], 'lead_revision': lead['revision'],
                    'source_review': {'reviewer': 'Demo reviewer', 'limitations': ['Synthetic capture text only.']},
                    'proposal': {'title': 'Equipment enquiry', 'rationale': 'A proposed structured enquiry.',
                                 'categories': [{'label': label, 'evidence_id': page['id'], 'quote': QUOTE}
                                                for label in ('commercial refrigeration', 'cooking equipment')]}}
            draft = {'version': 1, 'source_spec': spec, 'signature': sender['signature'],
                     'email': {'from': 'hello@northwind.example.org', 'subject': f"Growth Opportunities for {lead['company']}",
                               'body_text': f"Hello {lead['company']} team,\n\nYour website lists commercial refrigeration "
                                            'and cooking equipment.\n\nWhat does your team need before a quote?'
                                            + CLOSING + CONTACT_TEXT + '\n'}}
            mailer.import_draft(path, draft)
        create_campaign(engine, 'demo-batch', ['US'], 'Demo operator', 'Synthetic demo campaign', root=folder)
    finally:
        engine.dispose()
    return path


DEMO_TEXT = ('Synthetic demo page. We service commercial refrigeration and cooking equipment for restaurants, '
             'and offer same-week repair visits.')


def demo_capture():
    """Website capture in the demo uses a stand-in renderer: synthetic pages, no Docker and no website visited."""
    import time
    import app.capture as capture
    from app import dashboard_workflow as flow
    from test_capture_explicit import ControlledRenderer

    class DemoRenderer(ControlledRenderer):
        image = 'demo-renderer (synthetic pages; no website is visited)'

        def render(self, url, settings, broker, heartbeat=lambda: True):
            result = super().render(url, settings, broker, heartbeat)
            for page in result['pages']:
                page['visible_text'] = DEMO_TEXT
            return result

    capture.require_verified_runtime = DemoRenderer
    flow.capture_status = lambda: {'docker': True, 'image': DemoRenderer.image, 'image_present': True, 'verified': True,
                                   'verified_at': int(time.time()), 'problem': None}


def automation_demo(folder, path, box):
    """--automation: recorded model answers (no provider request), the AI configuration for HTML mockups and a mocked
    mailbox that answers sent proposals (Business 0 opts out, Business 1 replies). Business 2's recorded designs keep
    failing a technical check, so the automatic campaign skips it."""
    import time
    from email import policy as email_policy
    from email.parser import BytesParser
    from app.dashboard_workflow import lead_evidence
    from app.dashboard_views import reading
    from sqlalchemy import select
    from app import schema as s
    from test_ai_mockups import FakeProvider, brief, email
    from test_html_mockups import CONFIG, DESKTOP, LITE, html_design
    from test_mailer import EMAILS, mail
    (folder / 'config').mkdir(exist_ok=True)
    (folder / 'config/ai.json').write_text(json.dumps(CONFIG), encoding='utf-8')
    with reading(path) as (conn, _):
        leads = {r['email_key']: r['id'] for r in conn.execute(select(s.leads.c.id, s.leads.c.email_key)).mappings()}
    pages = {e: lead_evidence(path, leads[e])['pages'][0]['id'] for e in EMAILS}

    def recorded(i, design):
        body = (f'Hello Business {i} team,\n\nYour website says: We supply commercial refrigeration and cooking '
                'equipment. The concept below shows an equipment quote builder where kitchen operators choose items '
                'and send one itemised request, so your sales team receives complete requests.\n\nWould a guided '
                'quote request like this fit how your team handles enquiries?')
        return [brief(pages[EMAILS[i]])] + design + [email(pages[EMAILS[i]], body)]

    broken = html_design(DESKTOP.replace('Proposed concept', 'Concept'))
    answers = {'Business 0': recorded(0, [html_design()]), 'Business 1': recorded(1, [html_design()]),
               'Business 2': [brief(pages[EMAILS[2]]), broken, None]}

    class Recorded(FakeProvider):
        """The recorded answer for this business and kind of request (brief, design, email); a restarted demo
        answers the same way."""

        def __init__(self):
            super().__init__([], served=LITE)

        def complete(self, *, system, parts, max_tokens, cancelled, deadline, json_output=True):
            text = system + ' '.join(p.get('text', '') for p in parts)
            company = next(c for c in answers if c in text)
            kind = 2 if '"claims"' in text else 1 if '"desktop_html"' in text else 0
            self.answers = [answers[company][kind] or '{}']
            return super().complete(system=system, parts=parts, max_tokens=max_tokens, cancelled=cancelled,
                                    deadline=deadline, json_output=json_output)

    provider = Recorded()

    started = int(time.time())

    def answer_mail():
        answered = set()
        while True:
            for raw in list(box.sent):
                message = BytesParser(policy=email_policy.default).parsebytes(raw)
                to, ident = str(message['To']), str(message['Message-ID'])
                if to in answered or to not in (EMAILS[0], EMAILS[1]):
                    continue
                answered.add(to)
                body = 'unsubscribe' if to == EMAILS[0] else 'Thanks, this looks useful. Can we talk next week?'
                # IDs unique across demo restarts: a reused Gmail ID with other content is a review hold.
                box.add(f'answer-{started}-{len(answered)}', mail(to, 'hello@northwind.example.org', 'Re: ' + str(message['Subject']),
                                                        body, In_Reply_To=ident, References=ident))
            time.sleep(2)

    threading.Thread(target=answer_mail, name='demo-mail-answers', daemon=True).start()
    return lambda config: provider


def demo_gmail_access(folder):
    """--automation: persistent Gmail access with a stand-in token endpoint (20-minute tokens, so renewals show) and a
    demo-only credential file inside the demo folder (the real application uses Windows Credential Manager)."""
    import json as json_
    import time
    from app.keychain import MemoryStore
    from app.gmail_access import GmailAccess, SCOPES

    class DemoStore(MemoryStore):
        kind = 'demo file in the demo folder (the application uses Windows Credential Manager)'

        def __init__(self, path):
            super().__init__()
            self.path = path
            self.values = json_.loads(path.read_text()) if path.is_file() else {}

        def set(self, name, secret):
            super().set(name, secret)
            self.path.write_text(json_.dumps(self.values))

        def delete(self, name):
            super().delete(name)
            self.path.write_text(json_.dumps(self.values))

    class DemoEndpoint:
        """Answers refresh requests like Google's token endpoint, with synthetic 20-minute tokens."""

        def request(self, method, path, body, headers):
            pass

        def getresponse(self):
            value = {'access_token': f'demo-access-{int(time.time())}', 'expires_in': 1200, 'token_type': 'Bearer',
                     'scope': ' '.join(SCOPES)}
            return type('Reply', (), {'status': 200, 'read': lambda _, n: json_.dumps(value).encode()})()

        def close(self):
            pass

    access = GmailAccess(folder, store=DemoStore(folder / 'demo-credential-store.json'), connection_factory=DemoEndpoint)
    if not access.configured():
        client = folder / 'demo-oauth-client.json'
        client.write_text(json_.dumps({'installed': {'client_id': 'demo-client.apps.example',
                                                     'client_secret': 'demo-client-secret'}}))
        access.connect('hello@northwind.example.org', client, 'demo-client.apps.example', 'demo-refresh-token-0001',
                       'demo-access-initial', time.time() + 1200)
    return access


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('--folder', type=Path, required=True)
    parser.add_argument('--port', type=int, default=8766)
    parser.add_argument('--automation', action='store_true',
                        help='Automatic-campaign demo: recorded model answers, the isolated HTML renderer (Docker) and '
                             'a mocked mailbox that answers the sent proposals.')
    parser.add_argument('--background', action='store_true',
                        help='Run as the launcher does (scripts/outreach-control.ps1 -DemoFolder): no console link; '
                             'instance record outside the folder; graceful stop on request.')
    args = parser.parse_args()
    folder = args.folder.resolve()
    if args.background:   # detached from the launcher: log to the instance folder from the very start
        from app import instance
        instance.redirect_output(folder)
    if folder == PROJECT or folder.is_relative_to(PROJECT) or PROJECT.is_relative_to(folder):
        raise SystemExit('Choose a demo folder outside this project.')
    if folder.exists() and any(folder.iterdir()) and not (folder / '.dashboard-demo').is_file():
        raise SystemExit('The demo folder exists and is not a previous demo; choose a new folder.')
    from synthetic_identity import write_identity
    folder.mkdir(parents=True, exist_ok=True)
    os.environ['OUTREACH_BUSINESS_CONFIG'] = str(write_identity(folder / 'business.json'))
    os.environ['SEND_MODE'] = 'dry-run'
    from app import mailer
    from app.dashboard import Dashboard
    from app.gmail_api import GmailAPI
    from test_mailer import EMAILS, Mailbox, mail
    marker = folder / '.dashboard-demo'
    path = mailer.default_database(folder)
    if not marker.is_file():
        path = build(folder)
        marker.write_text('synthetic dashboard demo\n', encoding='utf-8')
    if json.loads((path.parent / 'mail.json').read_text())['record'].get('predecessor') is not None:
        raise SystemExit('Not a demo ledger.')
    box = Mailbox()
    # Provider message IDs stay unique across demo restarts (the in-memory mock would otherwise start again at
    # "sent1", which the ledger rightly refuses as a reused Gmail ID).
    import time as clock
    started = int(clock.time())

    def unique_send(kwargs, original=box.handlers[('messages', 'send')]):
        result = original(kwargs)
        return {'id': f"demo{started}-{result['id']}", 'threadId': f"demo{started}-{result['threadId']}"}

    box.handlers[('messages', 'send')] = unique_send
    if not args.automation:
        # Earlier mail from the first synthetic contact: it holds only that recipient until reviewed.
        box.add('demo-reply', mail(f'Contact 0 <{EMAILS[0]}>', 'hello@northwind.example.org',
                                   'Re: earlier conversation', 'Synthetic earlier mail from this contact.'), initial=True)
    box.add('demo-notice', mail('Notifications <notify@service.example.com>', 'hello@northwind.example.org',
                                'Your weekly summary', 'Synthetic notice naming no recipient.'), initial=True)
    api = GmailAPI(box, enabled=True, mocked=True)
    demo_capture()
    extra = {'ai_provider_factory': automation_demo(folder, path, box),
             'gmail_access': demo_gmail_access(folder)} if args.automation else {}
    dashboard = Dashboard(path, port=args.port, enable_sending=True, demo=True, api_factory=lambda allow_send: api,
                          **extra)
    threading.current_thread().name = 'dashboard-demo'
    dashboard.serve(background=args.background)


if __name__ == '__main__':
    main()
