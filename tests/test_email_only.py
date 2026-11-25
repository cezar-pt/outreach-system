"""Template email-only preparation (no AI, capture, renderer or mockups): template validation and safe, factual
personalization; complete preparation and mocked delivery while AI and Docker are unavailable; template versions,
re-preparation and stale jobs; the signature without a phone number; unlimited and finite local daily caps with
pacing and provider throttling; restart recovery; conversion of an AI-assisted campaign (intermediate and skipped
stages) that protects sent, uncertain, replied, opted-out and suppressed contacts; and the AI mode unchanged.
Synthetic data, recorded model answers and mocked Gmail only; nothing is sent anywhere."""
import csv
import json
import threading
from email import policy as email_policy
from email.parser import BytesParser

import pytest
from sqlalchemy import select

from app import automation, email_templates, identity, mailer, personalization, schema as s
from app import signature as sig
from app.dashboard import Dashboard
from app.db import make_engine
from app.gmail_transport import RESTError
from synthetic_identity import NORTHWIND, write_identity
from test_automation import CAMPAIGN, CLOCK, POLICY, clock, drive, sends, world  # noqa: F401 - fixtures
from test_dashboard import Client, TOKEN
from test_html_mockups import FakeRenderer
from test_mailer import EMAILS, ledger, mail, message_id, query  # noqa: F401 - fixture
from test_visual_email import fonts  # noqa: F401 - fixture

T0 = 2_000_000_000.0
TEMPLATE = {
    'subject': 'Growth Opportunities for {{company}}',
    'body': ("[[Hi {{first_name}},||Hello {{company}} team,]]\n\n"
             "I'm {{sender_name}} from {{business_name}}. [[I'm writing to {{industry}} companies in {{location}}.||"
             "I'm writing to {{industry}} companies.||I'm writing to introduce our software studio.]]\n\n"
             "[[{{opening_line}}\n\n]]We build custom software around the way each team already works.\n\n"
             'Would a short online meeting on Teams or Google Meet be useful?'),
    'variants': [{'name': 'plumbing', 'match': ['plumbing'], 'subject': 'A question for {{company}}'}]}
EXTRA = [  # contacts added to the ledger fixture: no website or research at all, and one with curated fields
    {'company': 'Quiet Fixture', 'email': 'quiet@quiet-fixture.com', 'contact_name': '', 'website': '', 'country': 'US',
     'industry': '', 'notes': '', 'city': '', 'state': '', 'opening_line': ''},
    {'company': 'Pipe Fixture LLC', 'email': 'dana@pipe-fixture.com', 'contact_name': 'Dana Fixture - owner',
     'website': 'https://pipe-fixture.com/', 'country': 'US', 'industry': 'Plumbing and mechanical contracting',
     'notes': 'State: New Jersey\nInternal research note: never quoted.', 'city': 'Trenton', 'state': 'NJ',
     'opening_line': 'Thank you for replying to our trade association survey last spring.'}]


def no_phone_identity(business_identity):
    write_identity(business_identity, {**NORTHWIND, 'show_phone': False})


class Forbidden:
    """Counts calls to a dependency the template email-only mode must never use."""

    def __init__(self):
        self.calls = []

    def __call__(self, name):
        def refuse(*args, **kwargs):
            self.calls.append(name)
            raise AssertionError(f'{name} must not be used in template email-only mode')
        return refuse


@pytest.fixture
def email_world(ledger, tmp_path, monkeypatch, business_identity):  # noqa: F811
    """The mailer ledger fixture (3 captured contacts) plus two uncaptured contacts, a text-only sender, NO
    config/ai.json, an unavailable mockup renderer, and every AI, capture, picture and renderer entry point refused."""
    no_phone_identity(business_identity)
    path = tmp_path / 'extra.csv'
    with path.open('w', encoding='utf-8', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(EXTRA[0]))
        writer.writeheader()
        writer.writerows(EXTRA)
    mailer.import_leads(ledger.path, path)
    sender = ledger.root / 'output/mailer-inputs/sender-auto.json'
    sender.parent.mkdir(parents=True, exist_ok=True)
    sender.write_text(json.dumps(ledger.sender))
    static = tmp_path / 'static'
    (static / 'assets').mkdir(parents=True)
    (static / 'index.html').write_text('<!doctype html><title>bundle</title>', encoding='utf-8')
    forbidden = Forbidden()
    from app import ai_mockups, dashboard as dash, raster
    monkeypatch.setattr(ai_mockups, 'run_generation', forbidden('AI generation'))
    monkeypatch.setattr(dash._AutoServices, 'capture', forbidden('website capture'))
    monkeypatch.setattr(dash._AutoServices, 'site_images', forbidden('website pictures'))
    monkeypatch.setattr(raster, 'export_rasters', forbidden('picture rendering'))
    renderer = FakeRenderer(available=False)  # Docker is down
    leads = {r['email_key']: r['id'] for r in query(ledger, select(s.leads.c.id, s.leads.c.email_key))}
    holder = {'dashboards': [], 'ledger': ledger, 'leads': leads, 'forbidden': forbidden, 'renderer': renderer,
              'emails': EMAILS + [x['email'] for x in EXTRA]}

    def start(**extra):
        dashboard = Dashboard(ledger.path, port=0, static_dir=static, login_token=TOKEN, probe_capture=False,
                              enable_sending=True, scheduler_interval=0, api_factory=lambda allow_send: ledger.api,
                              ai_provider_factory=lambda config: forbidden('AI provider')(), ai_renderer=renderer,
                              **extra)
        server = dashboard.make_server()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        holder['dashboards'].append(dashboard)
        return dashboard, Client(dashboard).login()

    holder['start'] = start
    yield holder
    for dashboard in holder['dashboards']:
        dashboard.shutdown()


def template_policy(world_, version=1, **limits):
    return {'campaign': CAMPAIGN, 'confirm_campaign': CAMPAIGN, 'enabled_by': 'Synthetic owner',
            'statement': 'Synthetic campaign: send the template email to these contacts within the limits.',
            'sender': 'sender-auto.json', 'mode': 'template_email', 'template_version': version,
            'lead_ids': [world_['leads'][e] for e in world_['emails']],
            'limits': {'max_design_runs': 2, 'max_text_runs': 2, 'daily_sends': 0, 'min_interval_seconds': 10,
                       'poll_interval_seconds': 900, 'authorization_days': 7, **limits}}


def parsed(raw):
    message = BytesParser(policy=email_policy.default).parsebytes(raw)
    text = message.get_body(('plain',)).get_content().replace('\r\n', '\n')
    markup = message.get_body(('html',)).get_content()
    return message, text, markup


def run_until(dashboard, start, steps=12, every=100):
    for number in range(steps):
        drive(dashboard, start + number * every)


# ---------------------------------------------------------------- template syntax, validation and rendering
def test_template_validation_refuses_unsafe_or_dishonest_text_with_specific_messages(business_identity):
    me = identity.load()
    good, warnings = email_templates.validate(TEMPLATE, me)
    assert good['variants'][0]['match'] == ['plumbing'] and warnings == []
    bad = {
        'unknown variable': ({**TEMPLATE, 'body': 'Hello {{owner}}'}, 'unknown variable'),
        'nested segment': ({**TEMPLATE, 'body': '[[a [[b]] c]]'}, 'cannot be nested'),
        'open segment': ({**TEMPLATE, 'body': 'Hello [[{{first_name}}'}, 'not closed'),
        'stray braces': ({**TEMPLATE, 'body': 'Hello {{first name}}'}, 'not a complete variable'),
        'html': ({**TEMPLATE, 'body': 'Hello <b>there</b>'}, 'HTML tags'),
        'bold': ({**TEMPLATE, 'body': 'Hello **there**'}, 'no bold'),
        'price': ({**TEMPLATE, 'body': 'Hello, it costs $499 per site.'}, 'no prices'),
        'mockup claim': ({**TEMPLATE, 'body': 'Hello, see the mockup attached.'}, 'no attachment or mockup'),
        'sign-off': ({**TEMPLATE, 'body': 'Hello.\n\nKind regards,\nRobin'}, 'added automatically'),
        'two-line subject': ({**TEMPLATE, 'subject': 'Hello\nBcc: someone@example.org'}, 'one line'),
        'placeholder': ({**TEMPLATE, 'body': 'REPLACE with your text'}, 'REPLACE'),
        'gap': ({**TEMPLATE, 'body': 'Hello{{company}} , ( [[{{industry}}]] ) team.'}, 'broken punctuation'),
    }
    for name, (record, words) in bad.items():
        with pytest.raises(email_templates.TemplateInvalid, match=words):
            email_templates.validate(record, me)
    # A required optional field is a warning at saving (activation checks the real contacts) ...
    required = email_templates.validate({**TEMPLATE, 'body': 'Hi {{first_name}}, a question.'}, me)[1]
    assert required and '{{first_name}}' in required[0] and 'outside [[' in required[0]
    # ... and a request for a phone call is a warning, not an error.
    assert any('phone call' in w for w in email_templates.validate({**TEMPLATE, 'body': 'Give us a call?'}, me)[1])


def test_values_are_inserted_once_as_text_and_fallbacks_read_naturally(business_identity):
    me = identity.load()
    record = email_templates.validate(TEMPLATE, me)[0]
    hostile = {'company': 'Evil {{first_name}} [[x]] Co\r\nBcc: victim@example.org', 'first_name': '',
               'industry': '', 'location': '', 'opening_line': ''}
    hostile = {**hostile, 'company': personalization.company_name(hostile['company'])}
    out = email_templates.render(record, hostile, me)
    assert '\n' not in out['subject'] and '\r' not in out['subject']
    assert out['subject'] == 'Growth Opportunities for Evil {{first_name}} [[x]] Co Bcc: victim@example.org'
    assert out['problems'] == ['subject: unresolved template markup', 'body: unresolved template markup']
    bare = email_templates.render(record, {'company': 'Quiet Fixture'}, me)
    assert bare['missing'] == [] and bare['problems'] == [] and bare['variant'] == 'default'
    assert bare['body'].startswith("Hello Quiet Fixture team,\n\nI'm Robin Fixture from Northwind Synthetic Studio. "
                                   "I'm writing to introduce our software studio.\n\nWe build custom software")
    full = email_templates.render(record, {'company': 'Pipe Fixture', 'first_name': 'Dana',
                                           'industry': 'plumbing and mechanical contracting',
                                           'location': 'Trenton, New Jersey',
                                           'opening_line': 'Thank you for the survey.'}, me,
                                  'Plumbing and mechanical contracting')
    assert full['variant'] == 'plumbing' and full['subject'] == 'A question for Pipe Fixture'
    assert ("Hi Dana,\n\nI'm Robin Fixture from Northwind Synthetic Studio. I'm writing to plumbing and mechanical "
            "contracting companies in Trenton, New Jersey.\n\nThank you for the survey.\n\nWe build") in full['body']
    assert set(full['inputs']) == {'company', 'first_name', 'industry', 'location', 'opening_line'}
    # Keywords match whole words only: electromechanical work is not plumbing.
    assert email_templates.choose(record, 'Electromechanical plumbingworks') is None
    # A variable required outside a segment: the contact without it gets no email, only the missing field's name.
    strict = email_templates.validate({**TEMPLATE, 'body': 'Hi {{first_name}}, a question.'}, me)[0]
    assert email_templates.render(strict, {'company': 'Quiet Fixture'}, me)['missing'] == ['first_name']


def test_personalization_uses_only_record_fields_through_documented_rules():
    assert [personalization.first_name(x) for x in ('Robin Fixture – principal', 'J. Sample Person', 'JOHN DOE',
                                                    'Office Manager', 'Dr. Ann Lee', 'Contact 0', '')] == \
        ['Robin', '', 'John', '', '', '', '']
    assert personalization.industry_phrase('Construction and contracting') == 'construction and contracting'
    assert personalization.industry_phrase('HVAC and plumbing services') == 'HVAC and plumbing services'
    assert personalization.industry_phrase('Fixture cleaning, repair and seasonal storage') == ''
    assert personalization.company_name('Northwind Tools, Inc.') == 'Northwind Tools'
    assert personalization.notes_state('City: X\nState: Connecticut\nObserved: anything') == 'Connecticut'
    assert personalization.notes_state('Our state: Texas is mentioned in passing') == ''
    assert personalization.notes_state('State: Atlantis') == ''
    with pytest.raises(ValueError, match='opening_line'):
        personalization.parse_curated({'opening_line': 'See https://example.org now.'})
    with pytest.raises(ValueError, match='state'):
        personalization.parse_curated({'state': 'Atlantis'})


# ---------------------------------------------------------------- signature without a phone number
def test_the_signature_hides_the_phone_everywhere_and_older_records_keep_verifying(business_identity, ledger):  # noqa: F811
    with_phone = identity.load()
    assert '+1 555 0100' in with_phone.contact_text and '+1 555 0100' in with_phone.alt
    old_body = 'Hello Business 0 team,\n\nA question.' + sig.ending()
    old_html = sig.signed_html(old_body, [], None)
    banner = sig.load_signature(ledger.sender['signature'], ledger.root)
    old_banner_html = sig.signed_html(old_body, [], banner)
    no_phone_identity(business_identity)
    me = identity.load()
    assert me.show_phone is False and '555 0100' not in me.contact_text and '555 0100' not in me.alt
    assert sig.ending() == '\n\nKind regards,\nRobin Fixture\nNorthwind Synthetic Studio\nhello@northwind.example.org\n'
    new_body = 'Hello Business 0 team,\n\nA question.' + sig.ending()
    for markup in (sig.signed_html(new_body, [], None), sig.signed_html(new_body, [], sig.load_signature(
            ledger.sender['signature'], ledger.root))):
        assert '555 0100' not in markup and 'tel:' not in markup
    # The banner keeps its artwork, size, link and Content-ID; only its alt text loses the phone.
    fresh = sig.load_signature(ledger.sender['signature'], ledger.root)
    assert {k: fresh[k] for k in ('sha256', 'width', 'height', 'cid')} == {k: banner[k] for k in
                                                                           ('sha256', 'width', 'height', 'cid')}
    markup = sig.signed_html(new_body, [], fresh)
    assert f'cid:{fresh["cid"]}' in markup and 'href="https://northwind.example.org"' in markup
    assert 'max-width:480px' in markup
    # Stored records made with the phone still verify exactly (history), and their stored contact block is kept.
    assert sig.is_signed_html(old_html, old_body, [], None) and '555 0100' in old_html
    assert sig.is_signed_html(old_banner_html, old_body, [], banner)
    sig.checked_signature({'signature_version': sig.VERSION, 'signature': banner})
    assert sig.with_contacts(old_body) == old_body and sig.signed_layout(old_body)
    # New drafts and readiness need the current block (draft import, materialization), so an unsent draft with the
    # phone can no longer be packaged, materialized or sent (the conversion test sends such a contact anew).
    assert old_body.endswith(sig.endings()[1]) and not old_body.endswith(sig.ending())


def test_a_business_identity_with_an_invalid_show_phone_value_is_refused(business_identity):
    write_identity(business_identity, {**NORTHWIND, 'show_phone': 'no'})
    with pytest.raises(identity.IdentityMissing, match='show_phone'):
        identity.load()


# ---------------------------------------------------------------- the email-only campaign end to end
def test_an_email_only_campaign_prepares_and_sends_without_ai_capture_or_renderer(email_world):
    ledger = email_world['ledger']
    dashboard, client = email_world['start']()
    assert not (ledger.root / 'config/ai.json').exists()
    # The template editor: the generic starter is offered, a template is saved and previewed for real contacts.
    view = client.get(f'/api/automation/{CAMPAIGN}/templates')
    assert view['versions'] == [] and 'REPLACE' in view['starter']['body']
    refused = client.request('POST', f'/api/automation/{CAMPAIGN}/templates', {**view['starter'],
                                                                              'operator': 'Synthetic owner'})
    assert refused[0] == 400 and 'REPLACE' in json.dumps(refused[1])
    saved = client.post(f'/api/automation/{CAMPAIGN}/templates', {**TEMPLATE, 'operator': 'Synthetic owner'})
    assert saved['version'] == 1 and len(saved['sha256']) == 64
    preview = client.post(f'/api/automation/{CAMPAIGN}/templates/preview',
                          {'version': 1, 'limit': 10, 'lead_ids': [email_world['leads'][e] for e in email_world['emails']]})
    assert preview['failing'] == [] and preview['emails_sent'] == 0
    samples = {x['email']: x for x in preview['samples']}
    assert samples['dana@pipe-fixture.com']['inputs']['location'] == 'Trenton, New Jersey'
    # The campaign policy activates the template; neither AI configuration, a font nor an offer text is needed.
    policy = client.post('/api/automation', template_policy(email_world))
    assert policy['mode'] == 'template_email' and policy['template'] == {'version': 1, 'sha256': saved['sha256']}
    automatic = client.get('/api/automation')
    card = automatic['campaigns'][0]
    assert card['mode_label'] == 'Template email only' and card['readiness']['blockers'] == []
    assert 'mockup renderer (Docker)' in card['readiness']['not_required'] and card['daily_cap']['unlimited']
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    run_until(dashboard, T0)
    leads = {x['email']: x for x in client.get('/api/automation')['campaigns'][0]['leads']}
    assert all(x['status'] == 'sent' for x in leads.values()), [e['text'] for e in dashboard.automation.events(CAMPAIGN)][:6] or {k: (v['stage'], v['status'], v['reason'])
                                                                 for k, v in leads.items()}
    assert sorted(ledger.box.recipients()) == sorted(email_world['emails']) and sends(ledger.box) == 5
    # Zero AI, capture, picture and renderer use, while AI was unconfigured and Docker unavailable.
    assert email_world['forbidden'].calls == [] and email_world['renderer'].batches == []
    sent = {parsed(raw)[0]['To']: parsed(raw) for raw in ledger.box.sent}
    message, text, markup = sent['quiet@quiet-fixture.com']
    assert message['Subject'] == 'Growth Opportunities for Quiet Fixture'
    assert text.startswith('Hello Quiet Fixture team,\n\n') and "introduce our software studio" in text
    message, text, markup = sent['dana@pipe-fixture.com']
    assert message['Subject'] == 'A question for Pipe Fixture' and text.startswith('Hi Dana,')
    assert 'Thank you for replying to our trade association survey last spring.' in text
    assert 'Internal research note' not in text and 'never quoted' not in text  # notes are never pasted
    for message, text, markup in sent.values():
        assert '555 0100' not in text and '555 0100' not in markup and 'tel:' not in markup
        assert 'Northwind Synthetic Studio\nhello@northwind.example.org' in text
        assert 'SYNTHETIC ADDRESS' in text and 'opt out' in text  # postal address and opt-out stay
        assert 'cid:signature-' in markup and '<b>' not in markup and 'mockup' not in text.lower()
        assert len([p for p in message.walk() if p.get_content_type() == 'image/png']) == 1  # the banner only
    # Records: every package names the template version and its contact-field snapshot; the policy decided.
    lead = dashboard.automation.lead(CAMPAIGN, email_world['leads']['dana@pipe-fixture.com'])
    assert lead['data']['template']['version'] == 1 and lead['data']['template']['inputs']['first_name'] == 'Dana'
    spec = json.loads((ledger.root / 'output/concepts' / lead['data']['package_id'] / 'spec.json').read_text())
    assert spec['template'] == 'campaign-template-v1' and spec['personalization']['template_version'] == 1
    sources = json.loads((ledger.root / 'output/concepts' / lead['data']['package_id'] / 'sources.json').read_text())
    assert sources[0]['kind'] == 'contact_record_fields' and 'No website visit' in sources[0]['note']
    approvals = query(ledger, select(s.mailer_approvals.c.reviewer))
    assert {a['reviewer'] for a in approvals} == {'Automatic campaign policy batch-1 v1'}
    # Nothing is sent twice however long the scheduler keeps running.
    run_until(dashboard, T0 + 5000, steps=4, every=1000)
    assert sends(ledger.box) == 5


def test_template_problems_wait_campaign_wide_and_missing_data_skips_without_attempts(email_world):
    ledger = email_world['ledger']
    dashboard, client = email_world['start']()
    client.post(f'/api/automation/{CAMPAIGN}/templates', {**TEMPLATE, 'operator': 'Synthetic owner'})
    # Activation names the contacts a template cannot prepare (here: no usable first name) and refuses.
    strict = {**TEMPLATE, 'body': 'Hi {{first_name}},\n\nA short question about online requests?', 'variants': []}
    client.post(f'/api/automation/{CAMPAIGN}/templates', {**strict, 'operator': 'Synthetic owner'})
    status, refused, _ = client.request('POST', '/api/automation', template_policy(email_world, version=2))
    assert status == 400 and 'cannot prepare 4 unfinished contact(s)' in json.dumps(refused)
    assert 'first_name' in json.dumps(refused)
    policy = client.post('/api/automation', template_policy(email_world, version=1))
    # The stored template is changed on disk afterwards: a campaign-wide wait, no contact skipped or attempt used.
    with dashboard.automation.connect() as conn:
        conn.execute("UPDATE templates SET record=replace(record, 'Growth', 'Grow') WHERE version=1")
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    drive(dashboard, T0)
    run = dashboard.automation.run(CAMPAIGN)
    leads = dashboard.automation.leads(CAMPAIGN)
    assert run['waiting_kind'] == 'template' and 'Campaign template problem' in run['waiting']
    assert not any(x['status'] == 'skipped' for x in leads) and all(x['attempts'] == {} for x in leads)
    assert sends(ledger.box) == 0 and policy['version'] == 1
    # A contact that later lacks a required value is a recoverable 'needs template data' skip without attempts.
    with dashboard.automation.connect() as conn:
        conn.execute("UPDATE templates SET record=replace(record, 'Grow', 'Growth') WHERE version=1")
    lead = dashboard.automation.lead(CAMPAIGN, email_world['leads']['quiet@quiet-fixture.com'])
    import app.email_templates as module
    original = module.render

    def missing(record, values, me, industry=''):
        out = original(record, values, me, industry)
        return {**out, 'missing': ['first_name']} if values.get('company') == 'Quiet Fixture' else out
    module.render = missing
    try:
        dashboard.automation.set_run(CAMPAIGN, waiting=None, waiting_until=None, waiting_kind=None)
        run_until(dashboard, T0 + 100, steps=3)
    finally:
        module.render = original
    lead = dashboard.automation.lead(CAMPAIGN, lead['lead_id'])
    assert lead['status'] == 'skipped' and lead['reason'].startswith('needs template data: ') and lead['attempts'] == {}
    report = automation.skip_report(dashboard.automation, ledger.path, CAMPAIGN)
    assert [x['kind'] for x in report] == ['template_data'] and report[0]['recoverable']


# ---------------------------------------------------------------- template versions and stale jobs
def test_a_new_template_version_reprepares_unsent_messages_and_stale_jobs_change_nothing(email_world):
    ledger = email_world['ledger']
    dashboard, client = email_world['start']()
    client.post(f'/api/automation/{CAMPAIGN}/templates', {**TEMPLATE, 'operator': 'Synthetic owner'})
    client.post('/api/automation', template_policy(email_world, min_interval_seconds=86400))
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    run_until(dashboard, T0, steps=3)
    assert sends(ledger.box) == 1  # the next send waits a day: four messages are prepared, authorized and ready
    ready = [x for x in dashboard.automation.leads(CAMPAIGN) if x['status'] == 'ready']
    assert len(ready) == 4 and all(x['data']['template']['version'] == 1 for x in ready)
    client.post(f'/api/automation/{CAMPAIGN}/pause', {'operator': 'Synthetic owner'})
    # A step job queued before the change (old stage and epoch) ...
    target = ready[0]
    stale = {'campaign': CAMPAIGN, 'lead_id': target['lead_id'], 'stage': 'authorize', 'epoch': target['epoch']}
    v2 = {**TEMPLATE, 'body': TEMPLATE['body'].replace('We build custom software', 'We design and build software')}
    client.post(f'/api/automation/{CAMPAIGN}/templates', {**v2, 'operator': 'Synthetic owner'})
    activated = client.post(f'/api/automation/{CAMPAIGN}/activate', {
        'operator': 'Synthetic owner', 'mode': 'template_email', 'template_version': 2, 'confirm_campaign': CAMPAIGN,
        'limits': {'min_interval_seconds': 10}})
    assert activated['version'] == 2 and activated['template']['version'] == 2
    leads = {x['lead_id']: x for x in dashboard.automation.leads(CAMPAIGN)}
    for item in ready:  # prepared again from v2: authorization revoked, nothing sendable from v1
        lead = leads[item['lead_id']]
        assert (lead['stage'], lead['status'], lead['epoch']) == ('template', 'pending', item['epoch'] + 1)
        assert lead['data']['previous_outbox_id'] == item['data']['outbox_id']
    with mailer.open_ledger(ledger.path)[0].connect() as conn:
        queue = mailer._queue(conn, CAMPAIGN, ledger.root)
    assert not [x for x in queue if x['status'] == 'ready']
    # ... changes nothing when it runs now.
    from types import SimpleNamespace
    services = SimpleNamespace(ledger=ledger.path, root=ledger.root, active_countries={'US'})
    result = automation.prepare(services, dashboard.automation, CAMPAIGN, target['lead_id'], lambda *_: None,
                                expect_stage=stale['stage'], expect_epoch=stale['epoch'])
    assert result['status'] == 'stale_job' and dashboard.automation.lead(CAMPAIGN, target['lead_id'])['stage'] == 'template'
    # A step that was already running when the contact changed: its result is discarded.
    lead = dashboard.automation.lead(CAMPAIGN, target['lead_id'])
    assert not dashboard.automation.update_lead(CAMPAIGN, target['lead_id'], expect_epoch=lead['epoch'] - 1,
                                                stage='send', status='ready')
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner'})
    run_until(dashboard, T0 + 200, steps=10)
    texts = [parsed(raw)[1] for raw in ledger.box.sent]
    assert sends(ledger.box) == 5 and sorted(ledger.box.recipients()) == sorted(email_world['emails'])
    assert sum('We build custom software' in t for t in texts) == 1  # only the message sent before the change
    assert sum('We design and build software' in t for t in texts) == 4
    for item in ready:  # each slot was revised in place: history kept, one message per contact
        assert len(query(ledger, select(s.outbox).where(s.outbox.c.lead_id == item['lead_id']))) == 1


# ---------------------------------------------------------------- limits, pacing and throttling
def test_zero_means_no_local_daily_count_cap_while_pacing_and_finite_caps_still_apply(email_world):
    ledger = email_world['ledger']
    state = mailer.set_limits(ledger.path, {'daily_limit': 0}, 'Synthetic owner', 'No local daily cap')
    assert state['limits']['daily_limit'] == 0 and state['daily_unlimited'] and state['next_allowed_at'] is None
    status = mailer.status(ledger.path)
    assert status['quota']['daily_remaining'] is None and status['quota']['daily_unlimited']
    with pytest.raises(ValueError, match='whole number from 0 to 500'):
        mailer.set_limits(ledger.path, {'daily_limit': -1}, 'Synthetic owner', 'Invalid')
    dashboard, client = email_world['start']()
    client.post(f'/api/automation/{CAMPAIGN}/templates', {**TEMPLATE, 'operator': 'Synthetic owner'})
    client.post('/api/automation', template_policy(email_world, daily_sends=0, min_interval_seconds=10))
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    # The campaign spacing (10 s) and the mailbox pacing window (5 per 60 s in this fixture) still space the sends.
    drive(dashboard, T0)
    assert sends(ledger.box) == 1
    drive(dashboard, T0 + 5)
    assert sends(ledger.box) == 1 and dashboard.automation.run(CAMPAIGN)['next_send_reason'] == 'campaign_spacing'
    run_until(dashboard, T0 + 20, steps=8, every=30)
    assert sends(ledger.box) == 5
    policy = dashboard.automation.policy(CAMPAIGN)
    schedule = automation.send_schedule(dashboard.automation, CAMPAIGN, policy, {}, T0 + 400)
    assert schedule['reason'] != 'campaign_daily'
    # A finite campaign cap still binds, and a finite mailbox cap still stops the mailer at its count.
    finite = {**policy, 'limits': {**policy['limits'], 'daily_sends': 2}}
    assert automation.send_schedule(dashboard.automation, CAMPAIGN, finite, {}, T0 + 400)['reason'] == 'campaign_daily'
    capped = mailer.set_limits(ledger.path, {'daily_limit': 5}, 'Synthetic owner', 'Finite cap again')
    assert capped['binding'] == 'mailbox_daily' and capped['next_allowed_at'] is not None


def test_gmail_throttling_backs_off_with_retry_after_and_pauses_the_mailer(email_world):
    ledger = email_world['ledger']
    dashboard, client = email_world['start']()
    client.post(f'/api/automation/{CAMPAIGN}/templates', {**TEMPLATE, 'operator': 'Synthetic owner'})
    client.post('/api/automation', template_policy(email_world))
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    ledger.box.send_error = RESTError(429, 1800)
    drive(dashboard, T0)
    assert ledger.box.sent == [] and sends(ledger.box) == 1  # one refused request
    backoff = dashboard.automation.mailbox_state()
    assert backoff['backoff_until'] == T0 + 1800 and 'Gmail asked to wait 1800 s' in backoff['reason']
    assert mailer.status(ledger.path)['paused']  # a rate refusal pauses the mailbox for the owner to check
    ledger.box.send_error = None
    drive(dashboard, T0 + 60)
    assert sends(ledger.box) == 1  # never retried automatically: paused, and the backoff still runs
    mailer.resume(ledger.path, 'Synthetic owner', 'Rate window passed')
    drive(dashboard, T0 + 1801)
    assert len(ledger.box.sent) == 1 and sends(ledger.box) == 2


# ---------------------------------------------------------------- restart recovery
def test_a_crash_during_a_template_send_is_reconciled_and_never_sent_twice(email_world, monkeypatch):
    from app import gmail_delivery as g
    ledger = email_world['ledger']
    # The mailbox window (real time) also counts the crashed attempt: room for it and the five messages.
    mailer.set_limits(ledger.path, {'window_limit': 10}, 'Synthetic owner', 'Room for the crashed attempt')
    dashboard, client = email_world['start']()
    client.post(f'/api/automation/{CAMPAIGN}/templates', {**TEMPLATE, 'operator': 'Synthetic owner'})
    client.post('/api/automation', template_policy(email_world))
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    original = g._start_submission
    monkeypatch.setattr(g, '_start_submission', lambda *a: (_ for _ in ()).throw(RuntimeError('Synthetic crash')))
    for _ in range(20):
        jobs = dashboard.automation_tick(T0)
        if not jobs:
            break
        done = [dashboard.runner.wait(j['id'], 120) | {'kind': j['kind']} for j in jobs]
        if any(j['kind'] == 'auto_send' for j in done):
            break
    assert ledger.box.sent == [] and any(x['status'] == 'uncertain' for x in dashboard.automation.leads(CAMPAIGN))
    dashboard.shutdown()
    monkeypatch.setattr(g, '_start_submission', original)
    dashboard, client = email_world['start']()  # restart: reconciled from Sent evidence first, then one send each
    run_until(dashboard, T0 + 100)
    assert sends(ledger.box) == 5 and sorted(ledger.box.recipients()) == sorted(email_world['emails'])


# ---------------------------------------------------------------- conversion of an AI-assisted campaign
def test_converting_an_ai_campaign_moves_only_recoverable_contacts_and_never_resends(world, business_identity):  # noqa: F811
    ledger = world['ledger']
    dashboard, client = world['start']()
    ids = [world['leads'][e] for e in EMAILS]
    client.post('/api/automation', {**POLICY, 'lead_ids': ids})
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    drive(dashboard, T0)  # AI mode: Business 0 sent, Business 1 skipped (design checks), Business 2 ready + authorized
    leads = {x['email']: x for x in dashboard.automation.leads(CAMPAIGN)}
    assert [leads[e]['status'] for e in EMAILS] == ['sent', 'skipped', 'ready']
    ai_outbox = leads[EMAILS[2]]['data']['outbox_id']
    client.post(f'/api/automation/{CAMPAIGN}/pause', {'operator': 'Synthetic owner'})
    # While the policy still uses the AI mode, the preview has nothing to move.
    unchanged = client.post(f'/api/automation/{CAMPAIGN}/convert', {'execute': False})
    assert unchanged['counts']['convert'] == 0, unchanged['convert']
    # The owner hides the phone, saves a template and switches the campaign to template email-only mode.
    no_phone_identity(business_identity)
    client.post(f'/api/automation/{CAMPAIGN}/templates', {**TEMPLATE, 'operator': 'Synthetic owner'})
    switched = client.post(f'/api/automation/{CAMPAIGN}/activate', {
        'operator': 'Synthetic owner', 'mode': 'template_email', 'template_version': 1, 'confirm_campaign': CAMPAIGN,
        'limits': {'daily_sends': 0}})
    assert switched['mode'] == 'template_email' and switched['limits']['daily_sends'] == 0
    assert switched['limits']['min_interval_seconds'] == POLICY['limits']['min_interval_seconds']  # kept
    # Until the conversion runs, the old-mode contacts are not scheduled and cannot be sent.
    plan = client.post(f'/api/automation/{CAMPAIGN}/convert', {'execute': False})
    assert {x['company'] for x in plan['convert']} == {'Business 1', 'Business 2'}
    assert {x['company'] for x in plan['protected']} == {'Business 0'}
    assert plan['counts'] == {'convert': 2, 'on_path': 0, 'protected': 1, 'kept': 0, 'blocked': 0}
    business2 = next(x for x in plan['convert'] if x['company'] == 'Business 2')
    assert business2['outbox_id'] == ai_outbox and 'ready' == business2['status']
    assert sends(ledger.box) == 1
    done = client.post(f'/api/automation/{CAMPAIGN}/convert', {'execute': True, 'operator': 'Synthetic owner'})
    assert len(done['converted']) == 2 and done['revoked'] == [ai_outbox] and len(done['backups']) == 2
    assert done['run_state'] == 'paused' and done['emails_sent'] == 0
    with mailer.open_ledger(ledger.path)[0].connect() as conn:
        queue = {x['outbox_id']: x['status'] for x in mailer._queue(conn, CAMPAIGN, ledger.root)}
    assert queue[ai_outbox] == 'pending_approval'  # the mockup email can no longer be sent
    converted = dashboard.automation.lead(CAMPAIGN, world['leads'][EMAILS[2]])
    assert (converted['stage'], converted['status'], converted['attempts']) == ('check', 'pending', {})
    assert converted['data']['earlier_preparations'][-1]['data']['generation_id']  # the designs stay as history
    assert converted['data']['conversions'][-1]['by'] == 'Synthetic owner'
    # Running again: the converted contacts get template emails without any AI request (the recorded answers are
    # used up, so a request would fail the job); Business 0 is never resent.
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner'})
    run_until(dashboard, T0 + 100, every=70)
    assert sends(ledger.box) == 3 and sorted(ledger.box.recipients()) == sorted(EMAILS)
    texts = {parsed(raw)[0]['To']: parsed(raw) for raw in ledger.box.sent}
    for email in EMAILS[1:]:
        message, text, markup = texts[email]
        assert 'We build custom software' in text and 'concept below' not in text.lower()
        assert '555 0100' not in text and len([p for p in message.walk() if p.get_content_type() == 'image/png']) == 1
    assert len(query(ledger, select(s.outbox).where(s.outbox.c.lead_id == world['leads'][EMAILS[2]]))) == 1
    # A second conversion finds nothing to move.
    assert client.post(f'/api/automation/{CAMPAIGN}/convert', {'execute': False})['counts']['convert'] == 0


def test_conversion_protects_uncertain_replied_opted_out_and_suppressed_contacts(email_world, tmp_path):
    ledger = email_world['ledger']
    store = automation.Store(ledger.root)
    dashboard, client = email_world['start']()
    client.post(f'/api/automation/{CAMPAIGN}/templates', {**TEMPLATE, 'operator': 'Synthetic owner'})
    client.post('/api/automation', template_policy(email_world))
    ids = email_world['leads']
    # Synthetic earlier states (as an AI-mode run leaves them).
    states = {EMAILS[0]: ('mockups', 'skipped', 'mockups: unresolved after 2 attempt(s) - technical problems remain: x'),
              EMAILS[1]: ('mockups', 'uncertain', 'Send outcome uncertain'),
              EMAILS[2]: ('send', 'stopped', 'Stopped before sending: replied or held (reply).'),
              'quiet@quiet-fixture.com': ('evidence', 'skipped', 'needs evidence: nothing usable'),
              'dana@pipe-fixture.com': ('brief', 'pending', 'AI provider temporarily unavailable')}
    for email, (stage, status_, reason) in states.items():
        store.update_lead(CAMPAIGN, ids[email], stage=stage, status=status_, reason=reason)
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        from app.policy import suppress
        suppress(engine, 'quiet@quiet-fixture.com', 'Opted out', 'email')
    finally:
        engine.dispose()
    plan = automation.conversion_plan(store, ledger.path, CAMPAIGN)
    assert {x['company'] for x in plan['convert']} == {'Business 0', 'Pipe Fixture LLC'}
    assert {x['company'] for x in plan['protected']} == {'Business 1', 'Business 2'}
    blocked = plan['blocked']
    assert [x['company'] for x in blocked] == ['Quiet Fixture'] and 'Suppressed' in blocked[0]['blockers'][0]
    with pytest.raises(ValueError, match='pause the campaign first'):
        store.set_run(CAMPAIGN, state='running')
        automation.convert(store, ledger.path, CAMPAIGN, 'Synthetic owner', execute=True)
    store.set_run(CAMPAIGN, state='paused')
    done = automation.convert(store, ledger.path, CAMPAIGN, 'Synthetic owner', execute=True)
    after = {x['email']: x for x in store.leads(CAMPAIGN)}
    assert {e for e, x in after.items() if x['epoch'] == 1} == {EMAILS[0], 'dana@pipe-fixture.com'}
    assert after[EMAILS[1]]['status'] == 'uncertain' and after[EMAILS[2]]['status'] == 'stopped'
    assert after['quiet@quiet-fixture.com']['status'] == 'skipped' and done['run_state'] == 'paused'
    assert sends(ledger.box) == 0


def test_reserved_example_addresses_are_stopped_at_the_first_check_in_template_mode(email_world, tmp_path):
    ledger = email_world['ledger']
    path = tmp_path / 'demo.csv'
    path.write_text('company,email,country\nMaple Demo Fixture,info@maple-demo.example.com,US\n', encoding='utf-8')
    mailer.import_leads(ledger.path, path)
    demo = query(ledger, select(s.leads.c.id).where(s.leads.c.email_key == 'info@maple-demo.example.com'))[0]['id']
    dashboard, client = email_world['start']()
    client.post(f'/api/automation/{CAMPAIGN}/templates', {**TEMPLATE, 'operator': 'Synthetic owner'})
    client.post('/api/automation', {**template_policy(email_world), 'lead_ids': [demo, email_world['leads'][EMAILS[0]]]})
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    run_until(dashboard, T0, steps=3)
    lead = dashboard.automation.lead(CAMPAIGN, demo)
    assert lead['status'] == 'skipped' and lead['stage'] == 'check' and 'Reserved example' in lead['reason']
    assert [x['kind'] for x in automation.skip_report(dashboard.automation, ledger.path, CAMPAIGN)] == ['demo_contact']
    assert ledger.box.recipients() == [EMAILS[0]]


def test_the_campaign_send_interval_and_daily_cap_can_be_changed_from_the_command_line(email_world):
    """automation-mode --send-interval / --daily-sends: a new policy version with only those limits changed (the
    simplified dashboard shows them; new campaigns inherit the latest campaign's values)."""
    from typer.testing import CliRunner
    from app import cli
    ledger = email_world['ledger']
    dashboard, client = email_world['start']()
    client.post(f'/api/automation/{CAMPAIGN}/templates', {**TEMPLATE, 'operator': 'Synthetic owner'})
    first = client.post('/api/automation', template_policy(email_world, daily_sends=20, min_interval_seconds=600))
    base = ['automation-mode', CAMPAIGN, '--mode', 'template_email', '--operator', 'Synthetic owner',
            '--database', str(ledger.path)]
    check = CliRunner().invoke(cli.app, base + ['--send-interval', '60', '--daily-sends', '0'])
    assert check.exit_code == 0, check.output
    assert dashboard.automation.policy(CAMPAIGN)['version'] == first['version']  # a check changes nothing
    refused = CliRunner().invoke(cli.app, base + ['--send-interval', '5', '--execute'])
    assert refused.exit_code != 0 and dashboard.automation.policy(CAMPAIGN)['version'] == first['version']
    done = CliRunner().invoke(cli.app, base + ['--send-interval', '60', '--daily-sends', '0', '--execute'])
    assert done.exit_code == 0, done.output
    policy = dashboard.automation.policy(CAMPAIGN)
    assert policy['version'] == first['version'] + 1 and policy['mode'] == 'template_email'
    assert policy['limits'] == {**first['limits'], 'min_interval_seconds': 60, 'daily_sends': 0}
    assert policy['template'] == first['template'] and policy['sender'] == first['sender']
    assert ledger.box.recipients() == []  # nothing started or sent


# ---------------------------------------------------------------- the AI mode stays available
def test_the_ai_mode_still_requires_its_configuration_and_keeps_its_stages(world):  # noqa: F811
    dashboard, client = world['start']()
    saved = client.post('/api/automation', {**POLICY, 'lead_ids': [world['leads'][EMAILS[0]]]})
    assert saved['mode'] == 'ai_mockups' and 'template' not in saved
    assert automation.stages_for(saved) == automation.AI_STAGES
    (world['ledger'].root / 'config/ai.json').unlink()
    status, refused, _ = client.request('POST', '/api/automation', {**POLICY, 'lead_ids': [world['leads'][EMAILS[0]]]})
    assert status == 400 and 'AI generation with HTML mockups must be configured' in json.dumps(refused)
    legacy = {k: v for k, v in saved.items() if k not in ('mode', 'sha256')}
    assert automation.mode(legacy) == 'ai_mockups'  # policies saved before modes existed
