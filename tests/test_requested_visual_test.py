"""A requested single-recipient test carrying one approved concept image. Disposable ledger and mocked Gmail only."""
from email import policy as email_policy
from email.parser import BytesParser
import json
import re

import pytest
from sqlalchemy import select

from app import mailer, raster, schema as s
from app.campaigns import create_campaign
from app.db import make_engine
from synthetic_identity import CLOSING, CONTACT_TEXT, SENDER
from test_mailer import ATTESTATION, HEADERS, ledger, query, write_csv  # noqa: F401
from test_single_mockup import CAPTION, concept_file
from test_visual_email import fonts  # noqa: F401

OWNER = 'owner.requested@gmail.com'
SUBJECT = '[TEST] Growth Opportunities for Business 0'


def add_owner(ledger):
    rows = [{'company': 'Requested test recipient (no company affiliation)', 'contact_name': 'Owner', 'email': OWNER,
             'website': '', 'country': '', 'notes': 'Synthetic requesting recipient'}]
    mailer.import_leads(ledger.path, write_csv(ledger.root / 'owner.csv', rows), attestation=ATTESTATION,
                        attested_by='Synthetic operator')
    return query(ledger, select(s.leads).where(s.leads.c.email_key == OWNER))[0]


def requested_campaign(ledger, name, recipient=OWNER):
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        create_campaign(engine, name, [], 'Synthetic owner', 'Synthetic: the recipient asked for this one test email.',
                        purpose='requested_test', root=ledger.root, recipient=recipient)
    finally:
        engine.dispose()


def requested_package(ledger, lead, fonts, subject=SUBJECT):
    draft = {'version': 3, 'signature': ledger.sender['signature'],
             'source_spec': {'version': 3, 'template': 'requested-test-v1', 'lead_id': lead['id'],
                             'lead_revision': lead['revision'],
                             'source_review': {'reviewer': 'Synthetic owner', 'limitations': ['Requested test copy.']},
                             'request': {'statement': 'The recipient asked for one test of the approved visual email.'}},
             'email': {'from': SENDER, 'subject': subject,
                       'body_text': 'Hello team,\n\nReviewed copy for the test.\n\nWould this help?' + CLOSING + CONTACT_TEXT + '\n'},
             'mockups': concept_file(ledger.root)}
    package = mailer.import_draft(ledger.path, draft)['package_id']
    bundle = raster.export_rasters(package, fonts, scale=2, root=ledger.root)
    return package, {package: {'raster_bundle_id': bundle['bundle_id'], 'raster_manifest_sha256': bundle['manifest_sha256']}}


def send_test(ledger, campaign, package, rasters):
    result = mailer.render(ledger.path, campaign, ledger.sender, [package], rasters=rasters)
    assert result['messages'][0]['blockers'] == [], result
    batch = json.loads(open(result['batch_file'], encoding='utf-8').read())
    approved = mailer.approve(ledger.path, batch, 'Synthetic owner', 'Owner-requested single test', [OWNER])
    assert approved['approved'] == 1, approved
    dry = mailer.send(ledger.path, campaign, limit=1)  # paused: ready, but nothing would be sent
    assert [(x['to'], x['status']) for x in dry['queue']] == [(OWNER, 'ready')] and dry['submissions'] == 0
    assert dry['would_send'] == [] and [b.split(':')[0] for b in dry['global_blockers']] == ['paused']
    mailer.resume(ledger.path, 'Synthetic operator', 'Synthetic test window')
    try:
        return mailer.send(ledger.path, campaign, limit=1, execute=True, api=ledger.api, operator='Synthetic operator',
                           sleep=lambda seconds: None)
    finally:
        mailer.pause(ledger.path, 'Synthetic test window closed', 'Synthetic operator')


def test_requested_visual_test_goes_once_to_its_one_recipient(ledger, fonts):
    owner = add_owner(ledger)
    requested_campaign(ledger, 'requested-1')
    package, rasters = requested_package(ledger, owner, fonts)
    first = send_test(ledger, 'requested-1', package, rasters)
    assert first['outcomes'] == {'accepted': 1, 'failed': 0, 'unknown': 0}
    assert ledger.box.recipients() == [OWNER]
    message = BytesParser(policy=email_policy.default).parsebytes(ledger.box.sent[0])
    assert message['Subject'] == SUBJECT and message['From'] == SENDER and message['Cc'] is None
    images = [p for p in message.walk() if p.get_content_type() == 'image/png']
    html = message.get_body(preferencelist=('html',)).get_content()
    assert [p.get_filename() for p in images] == ['concept.png', 'signature.png']
    assert html.count(CAPTION) == 1 and re.findall(r'src="cid:([^"]+)"', html) == [str(p['Content-ID']).strip('<>') for p in images]
    # Repeating sends nothing more; the commercial batch was never touched.
    assert [x['status'] for x in mailer.send(ledger.path, 'requested-1', limit=1)['queue']] == ['accepted_by_gmail_api']
    assert query(ledger, select(s.outbox).where(s.outbox.c.campaign == 'batch-1')) == []
    # A later requested test to the same recipient is not blocked by that earlier contact...
    requested_campaign(ledger, 'requested-2')
    second = send_test(ledger, 'requested-2', *requested_package(ledger, owner, fonts, '[TEST] Second requested test'))
    assert second['outcomes']['accepted'] == 1 and ledger.box.recipients() == [OWNER, OWNER]
    # ...but commercial campaigns keep the cross-campaign "already contacted" stop.
    engine = make_engine('sqlite:///' + str(ledger.path))
    with engine.connect() as conn:
        assert mailer._contacted(conn, owner, 'batch-1')
        assert mailer._contacted(conn, owner, 'requested-1') == []
    engine.dispose()


def test_requested_campaign_stays_bound_to_its_recipient(ledger, fonts):
    add_owner(ledger)
    requested_campaign(ledger, 'requested-1')
    # A researched prospect's package cannot be rendered into the owner's requested-test campaign.
    blockers = mailer.render(ledger.path, 'requested-1', ledger.sender, [ledger.packages['contact0@business0.com']])['messages'][0]['blockers']
    assert any('Requested-test campaign is bound' in b for b in blockers)
    # Requested tests cannot be repurposed for an address with research behind it.
    with pytest.raises(ValueError):
        requested_campaign(ledger, 'requested-1', recipient='contact1@business1.com')


def test_requested_test_drafts_may_carry_a_desktop_mobile_pair(ledger):
    from test_draft_import import mockup_files
    owner = add_owner(ledger)
    draft = {'version': 2, 'signature': ledger.sender['signature'], 'mockups': mockup_files(ledger.root),
             'source_spec': {'version': 3, 'template': 'requested-test-v1', 'lead_id': owner['id'],
                             'lead_revision': owner['revision'],
                             'source_review': {'reviewer': 'Synthetic owner', 'limitations': ['Requested test copy.']},
                             'request': {'statement': 'The recipient asked for one test.'}},
             'email': {'from': SENDER, 'subject': SUBJECT,
                       'body_text': 'Hello,\n\nCopy.' + CLOSING + CONTACT_TEXT + '\n'}}
    package = mailer.import_draft(ledger.path, draft)
    manifest = json.loads((ledger.root / 'output/concepts' / package['package_id'] / 'manifest.json').read_bytes())
    assert {'desktop.svg', 'mobile.svg'} <= set(manifest['files']) and 'layout' not in manifest['mockups']
