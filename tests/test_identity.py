"""The business identity comes only from configuration; two businesses never share any identity value."""
from email import policy as email_policy
from email.parser import BytesParser
import json
from pathlib import Path
import re

import pytest
from sqlalchemy import select

from app import identity, mailer, schema as s
from app.adoption_inventory import sha
from app.campaigns import create_campaign
from app.capture import enqueue_captures, publish_capture
from app.capture_net import user_agent
from app.db import make_engine
from app.gmail_api import GmailAPI
from app.jobs import claim
from synthetic_identity import HARBOR, NORTHWIND, write_identity
from test_capture import fake_result, request_for
from test_mailer import LIMITS, Mailbox, lead_rows, write_csv
from test_signature import synthetic_png

ROOT = Path(__file__).resolve().parents[1]
QUOTE = 'We supply commercial refrigeration and cooking equipment.'


def use(values, path, monkeypatch):
    monkeypatch.setenv('OUTREACH_BUSINESS_CONFIG', str(write_identity(path, values)))
    return identity.load()


def test_missing_identity_gives_instructions(tmp_path, monkeypatch):
    monkeypatch.setenv('OUTREACH_BUSINESS_CONFIG', str(tmp_path / 'missing.json'))
    with pytest.raises(identity.IdentityMissing, match='config/business.example.json'):
        identity.load()


def test_the_shipped_template_is_refused_until_filled_in(monkeypatch):
    monkeypatch.setenv('OUTREACH_BUSINESS_CONFIG', str(ROOT / 'config/business.example.json'))
    with pytest.raises(identity.IdentityMissing, match='placeholder'):
        identity.load()


@pytest.mark.parametrize('change', [{'sender_email': 'not an address'}, {'website': 'northwind.example.org'},
                                    {'sign_off': 'Line one\nline two'}, {'extra': 'field'}, {'version': 2}])
def test_invalid_identity_values_are_refused(tmp_path, monkeypatch, change):
    with pytest.raises(identity.IdentityMissing):
        use({**NORTHWIND, **change}, tmp_path / 'business.json', monkeypatch)


def test_optional_phone_is_left_out_cleanly(tmp_path, monkeypatch):
    me = use(HARBOR, tmp_path / 'business.json', monkeypatch)
    assert me.contact_text == 'Harbor Fictional Works\nteam@harbor.example.net'
    assert me.alt == 'Harbor Fictional Works — harbor.example.net | team@harbor.example.net'
    assert me.closing == '\n\nBest wishes,\nSam Placeholder\n' and me.domain == 'harbor.example.net'


def run_business(root, values, monkeypatch, artwork=True):
    """Ledger, import, synthetic capture, draft, preview, approval and mocked send for one business."""
    me = use(values, root.parent / (root.name + '-business.json'), monkeypatch)
    sender = {'version': 1, 'config_id': 'sender', 'from_email': me.sender_email, 'reply_to': None,
              'postal_address': 'SYNTHETIC ADDRESS', 'opt_out_text': 'Reply to opt out.', 'image_mode': 'text_only'}
    if artwork:
        png = root / 'data/email-signature/banner.png'
        png.parent.mkdir(parents=True)
        png.write_bytes(synthetic_png())
        sender['signature'] = {'path': 'data/email-signature/banner.png', 'sha256': sha(png)}
    mailer.create(LIMITS, root)
    path = mailer.default_database(root)
    csv = write_csv(root / 'contacts.csv', lead_rows()[:1])
    mailer.import_leads(path, csv, attestation='Synthetic consent', attested_by='Synthetic operator')
    engine = make_engine('sqlite:///' + str(path))
    try:
        enqueue_captures(engine, csv, limit=1)
        job = claim(engine, stage='website_capture')
        request = request_for(engine, job)
        result = fake_result(request['website_url'], 'success')
        for page in result['pages']:
            page['visible_text'] = QUOTE
        capture_id = publish_capture(engine, job, request, result, {}, root / 'output/captures')
        with engine.connect() as conn:
            page = conn.execute(select(s.evidence).where(s.evidence.c.capture_id == capture_id)).mappings().first()
            lead = conn.execute(select(s.leads).where(s.leads.c.id == job['lead_id'])).mappings().one()
        create_campaign(engine, 'batch', ['US'], 'Synthetic operator', 'Synthetic scope', root=root)
    finally:
        engine.dispose()
    spec = {'version': 1, 'template': 'product-enquiry-v1', 'lead_id': lead['id'], 'lead_revision': lead['revision'],
            'source_review': {'reviewer': 'Synthetic reviewer', 'limitations': ['Synthetic text only.']},
            'proposal': {'title': 'Equipment enquiry', 'rationale': 'A proposed structured enquiry.',
                         'categories': [{'label': label, 'evidence_id': page['id'], 'quote': QUOTE}
                                        for label in ('commercial refrigeration', 'cooking equipment')]}}
    draft = {'version': 1, 'source_spec': spec, **({'signature': sender['signature']} if artwork else {}),
             'email': {'from': me.sender_email, 'subject': 'A faster equipment enquiry',
                       'body_text': 'Hello there,\n\nYour website lists refrigeration.' + me.closing + me.contact_text + '\n'}}
    package = mailer.import_draft(path, draft)['package_id']
    rendered = mailer.render(path, 'batch', sender, [package])
    batch = json.loads(Path(rendered['batch_file']).read_text(encoding='utf-8'))
    assert mailer.approve(path, batch, 'Synthetic operator', 'Synthetic approval', None)['approved'] == 1
    mailer.resume(path, 'Synthetic operator', 'Synthetic run')
    box = Mailbox()
    box.handlers[(None, 'getProfile')] = lambda kwargs: {'emailAddress': me.sender_email, 'historyId': '10'}
    sent = mailer.send(path, 'batch', limit=1, execute=True, api=GmailAPI(box, enabled=True, mocked=True),
                       operator='Synthetic operator', sleep=lambda seconds: None)
    assert sent['outcomes']['accepted'] == 1
    preview = (root / 'output/concepts' / package / 'review.html').read_text(encoding='utf-8')
    return me, box.sent[0], Path(rendered['review_html']).read_text(encoding='utf-8') + preview


def identity_strings(values):
    host = values['website'].split('//', 1)[1]
    return {values['business_name'], values['sender_name'], values['sender_email'], host, values['sign_off']} - {''}


def test_two_businesses_never_share_identity_values(tmp_path, monkeypatch):
    results = {}
    for name, values in (('northwind', NORTHWIND), ('harbor', HARBOR)):
        root = tmp_path / name
        root.mkdir()
        results[name] = (values, *run_business(root, values, monkeypatch))
    for name, (values, me, raw, pages) in results.items():
        other = HARBOR if values is NORTHWIND else NORTHWIND
        message = BytesParser(policy=email_policy.default).parsebytes(raw)
        text = message.get_body(('plain',)).get_content().replace('\r\n', '\n')
        html = message.get_body(('html',)).get_content()
        assert str(message['From']) == me.sender_email and me.domain in str(message['Message-ID'])
        assert me.closing.strip() in text and me.contact_text in text
        assert all(cid.endswith('@' + me.domain) for cid in re.findall(r'cid:([^"]+)', html))
        assert me.website in html and me.alt in html
        everything = raw.decode('utf-8', 'replace') + pages
        leaked = [value for value in identity_strings(other) if value in everything]
        assert leaked == [], (name, leaked)


def test_capture_identifies_itself_with_the_configured_contact(tmp_path, monkeypatch):
    for values in (NORTHWIND, HARBOR):
        me = use(values, tmp_path / (values['sender_name'] + '.json'), monkeypatch)
        assert user_agent() == f'OutreachEvidence/0.1 (+mailto:{me.sender_email})'


def test_a_ledger_refuses_a_different_configured_business(tmp_path, monkeypatch):
    use(NORTHWIND, tmp_path / 'northwind.json', monkeypatch)
    mailer.create(LIMITS, tmp_path)
    use(HARBOR, tmp_path / 'harbor.json', monkeypatch)
    with pytest.raises(ValueError, match='mailer_sender_identity_invalid'):
        mailer.status(mailer.default_database(tmp_path))


CUSTOM = {**HARBOR, 'subject_template': 'An idea for {business_name}', 'signature_text': 'Harbor Fictional Works banner',
          'brand': {'accent': '#AA3300', 'canvas': '#ffffff'}}


def test_optional_personalization_fields_apply_only_when_configured(tmp_path, monkeypatch):
    from app import concepts
    plain = use(HARBOR, tmp_path / 'plain.json', monkeypatch)
    assert plain.subject_template == identity.DEFAULT_SUBJECT and plain.brand == identity.DEFAULT_BRAND
    assert concepts.default_config() == concepts.DEFAULT_CONFIG
    proposal = {'title': 'Enquiry', 'rationale': 'r', 'categories': [{'label': 'Repairs'}]}
    assert concepts.render_svg('Acme', proposal, brand=plain.brand) == concepts.render_svg('Acme', proposal)
    me = use(CUSTOM, tmp_path / 'custom.json', monkeypatch)
    assert me.alt == 'Harbor Fictional Works banner' and me.brand['accent'] == '#aa3300'
    assert me.brand['panel'] == identity.DEFAULT_BRAND['panel']
    config = concepts.default_config()
    assert config['subject'] == {'variant_id': 'configured-subject-v1', 'template': 'An idea for {business_name}'}
    concepts.validate_config(config)
    svg = concepts.render_svg('Acme', proposal, brand=me.brand)
    assert 'fill="#aa3300"' in svg and '<rect width="1440"' in svg and 'fill="#ffffff"/>' in svg
    assert concepts.email_preview('Acme', proposal, [{'label': 'repairs'}])['subject'] == 'An idea for Acme'


@pytest.mark.parametrize('change', [{'subject_template': 'Hi {name}'}, {'subject_template': 'Hi {business_name'},
                                    {'brand': {'accent': 'red'}}, {'brand': {'logo': '#000000'}}, {'brand': []},
                                    {'signature_text': ''}, {'signature_text': 'two\nlines'}])
def test_invalid_optional_fields_are_refused(tmp_path, monkeypatch, change):
    with pytest.raises(identity.IdentityMissing):
        use({**NORTHWIND, **change}, tmp_path / 'business.json', monkeypatch)


def test_config_show_validates_identity_and_sender_from_any_folder(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from app.cli import app
    use(CUSTOM, tmp_path / 'custom.json', monkeypatch)
    text_only = {'version': 1, 'config_id': 'text', 'from_email': HARBOR['sender_email'], 'reply_to': 'replies@harbor.example.net',
                 'postal_address': 'SYNTHETIC ADDRESS', 'opt_out_text': 'Reply to opt out.', 'image_mode': 'text_only'}
    good = tmp_path / 'sender.json'
    good.write_text(json.dumps(text_only), encoding='utf-8')
    wrong = tmp_path / 'wrong.json'
    wrong.write_text(json.dumps({**text_only, 'from_email': NORTHWIND['sender_email']}), encoding='utf-8')
    elsewhere = tmp_path / 'unrelated cwd'
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    shown = CliRunner().invoke(app, ['config-show', '--sender', str(good)])
    assert shown.exit_code == 0, shown.output
    data = json.loads(shown.stdout)
    assert data['identity']['business_name'] == HARBOR['business_name'] and data['identity']['signature_text'] == CUSTOM['signature_text']
    assert data['sender']['valid'] and data['sender']['signature'] is None and data['sender']['reply_to'] == 'replies@harbor.example.net'
    assert data['derived']['closing'] == '\n\nBest wishes,\nSam Placeholder\n'
    refused = json.loads(CliRunner().invoke(app, ['config-show', '--sender', str(wrong)]).stdout)
    assert not refused['sender']['valid'] and 'sender_identity_mismatch' in refused['sender']['issues']


def test_text_only_business_without_any_artwork_sends(tmp_path, monkeypatch):
    from app.concepts import verify_package
    root = tmp_path / 'plain'
    root.mkdir()
    me, raw, pages = run_business(root, HARBOR, monkeypatch, artwork=False)
    message = BytesParser(policy=email_policy.default).parsebytes(raw)
    text = message.get_body(('plain',)).get_content().replace('\r\n', '\n')
    html = message.get_body(('html',)).get_content()
    assert me.closing.strip() in text and me.contact_text in text and 'SYNTHETIC ADDRESS' in text
    assert '<img' not in html and 'cid:' not in html and not list(message.iter_attachments())
    assert 'Harbor Fictional Works<br>team@harbor.example.net' in html and me.website in html and 'SYNTHETIC ADDRESS' in html
    assert not (root / 'data').exists()
    package = next((root / 'output/concepts').iterdir()).name
    manifest, _ = verify_package(package, root)
    assert manifest['signature_artwork'] is False and 'signature.json' not in manifest['files']
