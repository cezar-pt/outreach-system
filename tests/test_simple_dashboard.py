"""The everyday dashboard workflow (app/campaign_flow.py): CSV upload -> campaign containing ONLY that upload's rows ->
email text (preview, versions) -> Start/Pause/Resume with automatic preparation and paced sending -> signature ->
campaign deletion with honest retention. Synthetic data and mocked Gmail only; nothing is sent anywhere."""
import csv
import io
import json
from pathlib import Path
import re
import uuid

import pytest
from sqlalchemy import select

from app import automation, campaign_flow, mailer, schema as s
from app.dashboard import Dashboard
from test_automation import CLOCK, clock, drive, sends  # noqa: F401 - fixtures
from test_dashboard import Client, TOKEN
from test_email_only import EXTRA, T0, TEMPLATE, email_world  # noqa: F401 - fixtures
from test_mailer import EMAILS, ledger, query  # noqa: F401 - fixture
from test_visual_email import fonts  # noqa: F401 - fixture

PROJECT = Path(__file__).resolve().parents[1]
SPACING = 700  # longer than the default 600 s between sends of a first campaign
OWNER = 'Synthetic owner'
HEADERS = ['Business Name', 'email', 'name', 'industry', 'country', 'city', 'state']


def run_until(dashboard, start, steps=12, every=SPACING):
    for number in range(steps):
        drive(dashboard, start + number * every)


def row(i, **values):
    return {'Business Name': f'Upload Fixture {i}', 'email': f'owner{i}@upload-fixture-{i}.com', 'name': f'Avery {i}',
            'industry': 'Plumbing' if i % 2 else 'Roofing', 'country': 'US', 'city': 'Trenton', 'state': 'NJ',
            **values}


def upload(client, rows, name='contacts.csv', headers=HEADERS):
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=headers)
    writer.writeheader()
    writer.writerows(rows)
    status, value, _ = client.request('PUT', f'/api/uploads?filename={name}', raw=buffer.getvalue().encode('utf-8'),
                                      headers={'Content-Type': 'text/csv'})
    assert status == 200, value
    return value['upload_id']


def create(dashboard, client, upload_id, name, key=None, **extra):
    job = client.post('/api/mail-campaigns', {'upload_id': upload_id, 'campaign': name,
                                              'idempotency_key': key or uuid.uuid4().hex, **extra})
    final = dashboard.runner.wait(job['id'], 60)
    assert final['state'] == 'succeeded', (final, dashboard.runner.logs(job['id']))
    return final['result']


def started(email_world, **extra):  # noqa: F811
    dashboard, client = email_world['start'](**extra)
    assert client.request('PUT', '/api/config/dashboard', {'operator': OWNER})[0] == 200
    return dashboard, client


def members(dashboard, name):
    return [x['email'] for x in dashboard.automation.leads(name)] or \
        [x['email'] for x in campaign_flow.recipients(dashboard.automation, dashboard.ledger, name)['recipients']]


def ready_email(dashboard, client, name):
    """Give a new campaign its email text (activates it: policy v1) and return the detail page."""
    client.post(f'/api/mail-campaigns/{name}/email', {**TEMPLATE})
    return client.get(f'/api/mail-campaigns/{name}')


# ---------------------------------------------------------------- upload and create
def test_a_campaign_contains_only_the_rows_of_its_upload_with_understandable_counts(email_world):
    dashboard, client = started(email_world)
    before = {r['email_key'] for r in query(email_world['ledger'], select(s.leads.c.email_key))}
    assert len(before) == 5  # contacts already in the database must not join the new campaign
    rows = [row(1), row(2), row(3),
            row(4, email='OWNER1@upload-fixture-1.com'),           # the same address again (case-insensitive)
            row(5, email='not-an-address'),                       # invalid
            row(6, email=EMAILS[0], **{'Business Name': 'Business 0'}),  # an existing contact of the database
            row(7, country=''),                                    # country missing
            row(8, email='demo@example.com')]                      # reserved example address
    upload_id = upload(client, rows)
    preview = client.post(f'/api/uploads/{upload_id}/preview', {})
    counts = preview['counts']
    assert counts == {'rows': 8, 'members': 6, 'new': 5, 'known': 1, 'invalid': 1, 'duplicates': 1, 'blocked': 2,
                      'usable': 4, 'over_limit': 0}
    assert preview['invalid'] == [{'row': 6, 'problem': 'The email address is not valid.', 'email': 'not-an-address'}]
    assert preview['duplicates'][0]['first_row'] == 2
    assert set(preview['blocked_by_kind']) == {'country', 'example'}
    assert {c['header']: c['field'] for c in preview['columns']}['Business Name'] == 'company'
    assert [x['company'] for x in preview['sample']][:2] == ['Upload Fixture 1', 'Upload Fixture 2']
    assert not any(re.match(r'^[a-z_]+:', x['problem']) for x in preview['invalid'])  # plain words, no codes
    # Nothing was written by the preview.
    assert {r['email_key'] for r in query(email_world['ledger'], select(s.leads.c.email_key))} == before
    # A double click (same request key) is one job and one campaign; a second campaign from the same file is refused.
    key = uuid.uuid4().hex
    first = client.post('/api/mail-campaigns', {'upload_id': upload_id, 'campaign': 'ohio-1', 'idempotency_key': key})
    again = client.post('/api/mail-campaigns', {'upload_id': upload_id, 'campaign': 'ohio-1', 'idempotency_key': key})
    assert again['id'] == first['id']
    assert dashboard.runner.wait(first['id'], 60)['state'] == 'succeeded'
    other = client.post('/api/mail-campaigns', {'upload_id': upload_id, 'campaign': 'ohio-2',
                                                'idempotency_key': uuid.uuid4().hex})
    refused = dashboard.runner.wait(other['id'], 60)
    assert refused['state'] == 'failed' and 'already used for campaign ohio-1' in refused['error']
    listed = client.get('/api/mail-campaigns')['campaigns']
    assert [x['campaign'] for x in listed] == ['ohio-1'] and listed[0]['status'] == 'draft'
    assert listed[0]['counts']['total'] == 6
    got = set(members(dashboard, 'ohio-1'))
    assert got == {'owner1@upload-fixture-1.com', 'owner2@upload-fixture-2.com', 'owner3@upload-fixture-3.com',
                   EMAILS[0], 'owner7@upload-fixture-7.com', 'demo@example.com'}
    assert not got & (before - {EMAILS[0]})  # no unrelated older contact joined
    # A file whose columns are not recognized asks for the two required columns, then imports with that choice.
    odd = upload(client, [{'Firm': 'Odd Fixture', 'Mail': 'odd@odd-fixture.com', 'country': 'US'}], 'odd.csv',
                 ['Firm', 'Mail', 'country'])
    asked = client.post(f'/api/uploads/{odd}/preview', {})
    assert asked['needs_mapping'] and asked['missing'] == ['company', 'email'] and asked['counts'] is None
    mapping = {'Firm': 'company', 'Mail': 'email'}
    assert client.post(f'/api/uploads/{odd}/preview', {'mapping': mapping})['counts']['usable'] == 1
    create(dashboard, client, odd, 'odd-1', mapping=mapping)
    assert members(dashboard, 'odd-1') == ['odd@odd-fixture.com']
    # Names: no spaces, never reused.
    third = upload(client, [row(9)])
    assert client.request('POST', '/api/mail-campaigns', {'upload_id': third, 'campaign': 'bad name',
                                                          'idempotency_key': uuid.uuid4().hex})[0] == 400


def test_an_uploaded_campaign_prepares_and_sends_continuously_and_survives_pause_edit_and_restart(email_world):
    dashboard, client = started(email_world)
    upload_id = upload(client, [row(i) for i in range(1, 6)])
    created = create(dashboard, client, upload_id, 'nj-1')
    assert created['status'] == 'draft' and not created['has_policy']
    page = client.get('/api/mail-campaigns/nj-1')
    assert page['email'] is None and 'REPLACE' in page['starter']['body'] and page['signature']['banner']
    # Preview with the campaign's own contacts before anything is saved; nothing is prepared or sent.
    preview = client.post('/api/mail-campaigns/nj-1/preview', {'template': TEMPLATE})
    assert preview['contacts'] == 5 and preview['failing'] == [] and preview['emails_sent'] == 0
    sample = next(x for x in preview['samples'] if x['variant'] == 'plumbing')
    assert sample['subject'] == 'A question for Upload Fixture 1' and sample['plain_text'].startswith('Hi Avery')
    # The starter's placeholder is refused with a plain message; a real text is saved and activated.
    refused = client.request('POST', '/api/mail-campaigns/nj-1/email', page['starter'])
    assert refused[0] == 400 and 'REPLACE' in refused[1]['error']
    page = ready_email(dashboard, client, 'nj-1')
    assert page['email']['version'] == 1 and page['email']['active'] and page['policy']['version'] == 1
    assert page['status'] == 'draft' and page['counts']['total'] == 5
    client.post('/api/automation/nj-1/start', {'resume_mailer': True})  # the operator name comes from Settings
    assert client.get('/api/mail-campaigns')['campaigns'][0]['status'] == 'running'
    # Preparation runs ahead while sends follow the pacing: the first send does not wait for the whole list.
    drive(dashboard, T0)
    view = client.get('/api/mail-campaigns/nj-1')
    assert view['counts']['sent'] >= 1 and view['counts']['ready'] >= 1
    sent_before = sends(email_world['ledger'].box)
    client.post('/api/automation/nj-1/pause', {})
    run_until(dashboard, T0 + 100, steps=3)
    assert sends(email_world['ledger'].box) == sent_before  # paused: nothing more goes out
    # A new text while paused: unsent prepared emails are prepared again; sent ones stay as they were.
    changed = {**TEMPLATE, 'subject': 'Hello {{company}}', 'variants': []}
    saved = client.post('/api/mail-campaigns/nj-1/email', changed)
    assert saved['version'] == 2
    leads = dashboard.automation.leads('nj-1')
    assert all(x['data'].get('template', {}).get('version') in (None, 1) for x in leads if x['status'] == 'sent')
    assert not any(x['status'] == 'ready' for x in leads)  # every unsent ready email is prepared again
    # Restart (a new dashboard process on the same workspace) and resume: nothing is lost or sent twice.
    dashboard.shutdown()
    email_world['dashboards'].remove(dashboard)
    dashboard, client = started(email_world)
    assert client.get('/api/mail-campaigns')['campaigns'][0]['status'] == 'paused'
    client.post('/api/automation/nj-1/start', {})
    run_until(dashboard, T0 + 2000, steps=12)
    box = email_world['ledger'].box
    assert sorted(box.recipients()) == sorted(f'owner{i}@upload-fixture-{i}.com' for i in range(1, 6))
    assert sends(box) == 5
    subjects = sorted(x['subject'] for x in query(email_world['ledger'], select(s.outbox.c.subject).where(
        s.outbox.c.campaign == 'nj-1')))
    assert sum(1 for x in subjects if x.startswith('Hello ')) == 5 - sent_before
    page = client.get('/api/mail-campaigns/nj-1')
    assert page['counts']['sent'] == 5 and page['recent_sends'][0]['state'] == 'accepted'
    recipients = client.get('/api/mail-campaigns/nj-1/recipients')['recipients']
    assert {x['label'] for x in recipients} == {'Sent'}
    run_until(dashboard, T0 + 20000, steps=3, every=1000)
    assert sends(box) == 5


def test_previous_sends_and_opt_outs_stay_blocked_for_a_new_upload(email_world):
    dashboard, client = started(email_world)
    first = upload(client, [row(1), row(2)])
    create(dashboard, client, first, 'first')
    ready_email(dashboard, client, 'first')
    client.post('/api/automation/first/start', {'resume_mailer': True})
    run_until(dashboard, T0, steps=6)
    assert sends(email_world['ledger'].box) == 2
    client.post('/api/suppressions', {'target': 'owner3@upload-fixture-3.com', 'reason': 'Asked not to be contacted',
                                      'operator': OWNER})
    second = upload(client, [row(1), row(3), row(4)], 'again.csv')
    preview = client.post(f'/api/uploads/{second}/preview', {})
    assert preview['counts']['blocked'] == 2 and preview['counts']['usable'] == 1
    assert set(preview['blocked_by_kind']) == {'contacted', 'stopped'}
    create(dashboard, client, second, 'second', template_from='first')  # starts from the first campaign's text
    page = client.get('/api/mail-campaigns/second')
    assert page['email']['version'] == 1 and page['email']['subject'] == TEMPLATE['subject'] and page['policy']
    assert page['policy']['limits'] == dashboard.automation.policy('first')['limits']  # the installation's settings
    client.post('/api/automation/second/start', {})
    run_until(dashboard, T0 + 5000, steps=8)
    box = email_world['ledger'].box
    assert sends(box) == 3 and box.recipients().count('owner1@upload-fixture-1.com') == 1
    assert 'owner3@upload-fixture-3.com' not in box.recipients()
    # Stopped at the first check, or by the mailbox step that reads stops (an opt-out): never sent either way.
    stopped = {x['email']: x['reason'] for x in dashboard.automation.leads('second')
               if x['status'] in ('skipped', 'stopped')}
    assert set(stopped) == {'owner1@upload-fixture-1.com', 'owner3@upload-fixture-3.com'}
    assert 'Already contacted' in stopped['owner1@upload-fixture-1.com']
    assert re.search('Suppressed|opted out', stopped['owner3@upload-fixture-3.com'])
    page = client.get('/api/mail-campaigns/second')
    assert page['counts']['skipped'] == 2 and page['counts']['sent'] == 1


def test_summary_pages_never_verify_messages(email_world, monkeypatch):
    dashboard, client = started(email_world)
    upload_id = upload(client, [row(i) for i in range(1, 4)])
    create(dashboard, client, upload_id, 'quick')
    ready_email(dashboard, client, 'quick')
    client.post('/api/automation/quick/start', {'resume_mailer': True})
    from app import gmail_delivery
    calls = []
    for module, name in ((mailer, '_queue'), (mailer, '_queue_items'), (mailer, 'status'),
                         (gmail_delivery, 'exact_message')):
        original = getattr(module, name)
        monkeypatch.setattr(module, name, lambda *a, _o=original, _n=name, **k: (calls.append(_n), _o(*a, **k))[1])
    for path in ('/api/mail-campaigns', '/api/mail-campaigns/quick', '/api/mail-campaigns/quick/recipients',
                 '/api/signature', '/api/settings/overview'):
        client.get(path)
    assert calls == []


# ---------------------------------------------------------------- signature
def test_the_signature_page_shows_the_phone_free_signature_and_a_change_prepares_unsent_emails_again(email_world):
    dashboard, client = started(email_world)
    view = client.get('/api/signature')
    assert view['show_phone'] is False and '555' not in view['contact_text'] and '555' not in view['alt']
    assert view['sender']['name'] == 'sender-auto.json' and view['sender']['banner'] == 'synthetic.png'
    assert 'SYNTHETIC ADDRESS' in view['sender']['preview'] and 'opt out' in view['sender']['preview']
    upload_id = upload(client, [row(i) for i in range(1, 4)])
    create(dashboard, client, upload_id, 'sig')
    ready_email(dashboard, client, 'sig')
    client.post('/api/automation/sig/start', {'resume_mailer': True})
    drive(dashboard, T0)
    sent = {x['lead_id'] for x in dashboard.automation.leads('sig') if x['status'] == 'sent'}
    assert sent and any(x['status'] == 'ready' for x in dashboard.automation.leads('sig'))
    footer = {k: view['sender'][k] for k in ('postal_address', 'opt_out_text', 'reply_to', 'banner')}
    new = {**footer, 'postal_address': 'SYNTHETIC ADDRESS 2, Fixture Town'}
    assert client.request('POST', '/api/signature', {'footer': new})[0] == 409  # running: pause first
    client.post('/api/automation/sig/pause', {})
    old = (email_world['ledger'].root / 'output/mailer-inputs/sender-auto.json').read_bytes()
    saved = client.post('/api/signature', {'footer': new, 'expected_sha256': view['config_sha256']})
    assert saved['sender'].startswith('sender-signature-') and saved['campaigns'] == ['sig']
    assert (email_world['ledger'].root / 'output/mailer-inputs/sender-auto.json').read_bytes() == old  # never edited
    assert dashboard.automation.policy('sig')['sender'] == saved['sender']
    assert saved['signature']['sender']['postal_address'] == 'SYNTHETIC ADDRESS 2, Fixture Town'
    leads = dashboard.automation.leads('sig')
    assert {x['lead_id'] for x in leads if x['status'] == 'sent'} == sent
    assert not any(x['status'] == 'ready' for x in leads)
    # Saving the same values again creates nothing new.
    again = client.post('/api/signature', {'footer': {**new}})
    assert again['sender'] is None
    client.post('/api/automation/sig/start', {})
    run_until(dashboard, T0 + 400, steps=8)
    box = email_world['ledger'].box
    assert sends(box) == 3
    texts = [raw.decode('utf-8', 'replace') for raw in box.sent]
    assert sum('Fixture Town' in t for t in texts) == 3 - len(sent)


# ---------------------------------------------------------------- deletion
def _ledger_counts(world, name):
    return {'outbox': len(query(world['ledger'], select(s.outbox.c.id).where(s.outbox.c.campaign == name))),
            'attempts': len(query(world['ledger'], select(s.attempts.c.id).select_from(
                s.attempts.join(s.outbox, s.attempts.c.outbox_id == s.outbox.c.id)).where(
                s.outbox.c.campaign == name)))}


def delete(dashboard, client, name):
    result = client.post(f'/api/mail-campaigns/{name}/delete', {'confirm': name})
    final = dashboard.runner.wait(result['job']['id'], 60)
    assert final['state'] == 'succeeded', (final, dashboard.runner.logs(final['id']))
    return final['result']


def test_deleting_draft_paused_and_completed_campaigns_keeps_only_the_minimal_records(email_world):
    world = email_world
    dashboard, client = started(world)
    root = world['ledger'].root
    # Completed: two contacts emailed.
    done = upload(client, [row(1), row(2)], 'done.csv')
    create(dashboard, client, done, 'done')
    ready_email(dashboard, client, 'done')
    client.post('/api/automation/done/start', {'resume_mailer': True})
    run_until(dashboard, T0, steps=6)
    run_until(dashboard, T0 + 31 * 86400, steps=2)
    assert client.get('/api/mail-campaigns/done')['status'] == 'completed'
    done_packages = [x['data']['package_id'] for x in dashboard.automation.leads('done')]
    # Paused: emails prepared, one sent, the rest unsent; its contacts include one of the completed campaign too.
    paused_upload = upload(client, [row(3), row(4), row(5), row(1)], 'paused.csv')
    create(dashboard, client, paused_upload, 'paused', template_from='done')
    client.post('/api/automation/paused/start', {})
    drive(dashboard, T0 + 32 * 86400)
    client.post('/api/automation/paused/pause', {})
    run_until(dashboard, T0 + 32 * 86400 + 10, steps=3)
    paused_leads = dashboard.automation.leads('paused')
    unsent = [x for x in paused_leads if x['status'] == 'ready']
    assert unsent and any(x['status'] == 'sent' for x in paused_leads)
    unsent_packages = [x['data']['package_id'] for x in unsent]
    unsent_batches = [(root / x['data']['batch_file']).parent for x in unsent]
    # Draft: uploaded, never started.
    draft = upload(client, [row(6), row(7)], 'draft.csv')
    create(dashboard, client, draft, 'draft')
    sent_total = sends(world['ledger'].box)
    banner = (root / 'data/email-signature/synthetic.png').read_bytes()
    sender = (root / 'output/mailer-inputs/sender-auto.json').read_bytes()

    # The confirmation says what goes and what stays.
    plan = client.get('/api/mail-campaigns/draft/deletion')
    assert plan['contacts_removed'] == 2 and plan['upload_file'] and plan['sent'] == 0 and plan['blockers'] == []
    assert any('never emailed again' in x for x in plan['retained'])
    report = delete(dashboard, client, 'draft')
    assert report['contacts_removed'] == 2 and report['upload_removed']
    assert not (root / 'output/dashboard/uploads' / draft).exists()
    assert not query(world['ledger'], select(s.leads.c.id).where(s.leads.c.email_key.in_(
        ['owner6@upload-fixture-6.com', 'owner7@upload-fixture-7.com'])))

    plan = client.get('/api/mail-campaigns/paused/deletion')
    assert plan['unsent_messages'] == len(unsent) and plan['sent'] == 1
    report = delete(dashboard, client, 'paused')
    assert report['messages_removed'] == len(unsent) and report['packages_removed'] == len(unsent)
    assert report['contacts_kept'].get('sent') == 1 + 1  # its own sent contact and the one emailed by "done"
    assert all(not (root / 'output/concepts' / p).exists() for p in unsent_packages)
    assert all(not b.exists() for b in unsent_batches)
    assert all((root / 'output/concepts' / p).is_dir() for p in done_packages)  # the other campaign keeps its files
    assert _ledger_counts(world, 'paused') == {'outbox': 1, 'attempts': 1}  # the sent message stays recorded
    assert (root / 'data/email-signature/synthetic.png').read_bytes() == banner
    assert (root / 'output/mailer-inputs/sender-auto.json').read_bytes() == sender

    report = delete(dashboard, client, 'done')
    assert report['messages_removed'] == 0 and report['contacts_kept'] == {'sent': 2}
    assert _ledger_counts(world, 'done') == {'outbox': 2, 'attempts': 2}
    listed = client.get('/api/mail-campaigns')['campaigns']
    assert listed == []
    assert sends(world['ledger'].box) == sent_total  # deletion never sends
    assert dashboard.automation.campaigns() == [] and dashboard.automation.leads('paused') == []
    # Deleted names stay reserved; every deleted campaign is a tombstone with counts only.
    again = upload(client, [row(1)], 'name.csv')
    job = client.post('/api/mail-campaigns', {'upload_id': again, 'campaign': 'done', 'idempotency_key': uuid.uuid4().hex})
    assert 'reserved' in dashboard.runner.wait(job['id'], 60)['error']
    tomb = dashboard.automation.tombstone('paused')
    assert tomb['state'] == 'deleted' and '@' not in json.dumps(tomb)
    # Uploading a deleted campaign's file again never emails anyone twice.
    reupload = upload(client, [row(1), row(2), row(3), row(4), row(5)], 'paused.csv')
    preview = client.post(f'/api/uploads/{reupload}/preview', {})
    assert preview['counts']['blocked'] == 3 and preview['blocked_by_kind']['contacted']['count'] == 3
    create(dashboard, client, reupload, 'again', template_from=None)
    ready_email(dashboard, client, 'again')
    client.post('/api/automation/again/start', {})
    run_until(dashboard, T0 + 40 * 86400, steps=10)
    box = world['ledger'].box
    assert sorted(box.recipients()) == sorted(set(box.recipients()))  # nobody twice
    assert sends(box) == sent_total + (5 - 3)


def test_deletion_refuses_uncertain_sends_and_stale_work_never_revives_a_deleted_campaign(email_world):
    world = email_world
    dashboard, client = started(world)
    upload_id = upload(client, [row(1), row(2), row(3)])
    create(dashboard, client, upload_id, 'unsure')
    ready_email(dashboard, client, 'unsure')
    client.post('/api/automation/unsure/start', {'resume_mailer': True})
    drive(dashboard, T0)
    attempt = query(world['ledger'], select(s.attempts.c.id).select_from(s.attempts.join(
        s.outbox, s.attempts.c.outbox_id == s.outbox.c.id)).where(s.outbox.c.campaign == 'unsure'))[0]['id']
    engine, _ = mailer.open_ledger(world['ledger'].path)
    try:
        with engine.begin() as conn:  # synthetic: the outcome of this send became unknown
            conn.execute(s.attempts.update().where(s.attempts.c.id == attempt).values(state='unknown'))
    finally:
        engine.dispose()
    client.post('/api/automation/unsure/pause', {})
    plan = client.get('/api/mail-campaigns/unsure/deletion')
    assert plan['blockers'] and plan['uncertain'][0]['state'] == 'unknown'
    refused = client.request('POST', '/api/mail-campaigns/unsure/delete', {'confirm': 'unsure'})
    assert refused[0] == 400 and 'uncertain' in refused[1]['error'] and 'campaign_delete' not in refused[1]['error'][:0]
    assert dashboard.automation.tombstone('unsure') is None  # nothing was removed or hidden
    checking = client.post('/api/mail-campaigns/unsure/check-sends', {})
    assert checking['checking'] == 1 and checking['jobs'][0]['kind'] == 'reconcile_attempt'
    dashboard.runner.wait(checking['jobs'][0]['id'], 60)
    engine, _ = mailer.open_ledger(world['ledger'].path)
    try:
        with engine.begin() as conn:  # settled (as the reconciliation from Sent evidence would record it)
            conn.execute(s.attempts.update().where(s.attempts.c.id == attempt).values(state='accepted'))
    finally:
        engine.dispose()
    # Work that was queued or running before the deletion does nothing afterwards.
    lead = next(x for x in dashboard.automation.leads('unsure') if x['status'] != 'sent')
    result = client.post('/api/mail-campaigns/unsure/delete', {'confirm': 'unsure'})
    final = dashboard.runner.wait(result['job']['id'], 60)
    assert final['state'] == 'succeeded', dashboard.runner.logs(final['id'])
    logs = []
    assert automation.prepare(None, dashboard.automation, 'unsure', lead['lead_id'], logs.append)['status'] == \
        'campaign_deleted'
    assert automation.send_one(None, dashboard.automation, 'unsure', logs.append)['stopped'] == ['campaign_deleted']
    with pytest.raises(ValueError):
        automation.start(dashboard.automation, world['ledger'].path, 'unsure', OWNER)
    assert dashboard.automation_tick(T0 + 999) == [] and dashboard.automation.leads('unsure') == []
    assert 'unsure' not in [x['campaign'] for x in client.get('/api/mail-campaigns')['campaigns']]


def test_an_interrupted_cleanup_continues_from_its_plan_and_only_inside_its_folders(email_world, monkeypatch):
    world = email_world
    dashboard, client = started(world)
    root = world['ledger'].root
    upload_id = upload(client, [row(1), row(2)])
    create(dashboard, client, upload_id, 'stop-mid')
    ready_email(dashboard, client, 'stop-mid')
    outside = root / 'output/mailer/reviews/unrelated-keep'
    outside.mkdir(parents=True)
    (outside / 'batch.json').write_text('{}')
    real = campaign_flow.shutil.rmtree
    calls = []

    def flaky(path, *args, **kwargs):
        calls.append(Path(path))
        if len(calls) == 1:
            raise OSError('synthetic interruption')
        return real(path, *args, **kwargs)

    monkeypatch.setattr(campaign_flow.shutil, 'rmtree', flaky)
    result = client.post('/api/mail-campaigns/stop-mid/delete', {'confirm': 'stop-mid'})
    assert dashboard.runner.wait(result['job']['id'], 60)['state'] == 'failed'
    tomb = dashboard.automation.tombstone('stop-mid')
    assert tomb['state'] == 'deleting' and tomb['plan'] is not None
    assert client.request('POST', '/api/mail-campaigns/stop-mid/keep', {})[0] == 400  # cleanup started: it finishes
    assert 'stop-mid' not in dashboard.automation.campaigns()
    submitted = dashboard.automation_tick(T0 + 60)
    job = next(j for j in submitted if j['kind'] == 'delete_campaign') if submitted else None
    if job is None:  # the tick submits without returning it: find the queued deletion job
        job = next(j for j in dashboard.runner.list(20) if j['kind'] == 'delete_campaign' and j['state'] != 'failed')
    assert dashboard.runner.wait(job['id'], 60)['state'] == 'succeeded'
    assert dashboard.automation.tombstone('stop-mid')['state'] == 'deleted'
    assert outside.is_dir()  # outside the campaign's own folders: never touched
    assert all(p.resolve().is_relative_to(root.resolve()) for p in calls)


def test_a_deletion_request_can_be_cancelled_before_its_cleanup_starts(email_world):
    dashboard, client = started(email_world)
    upload_id = upload(client, [row(1)])
    create(dashboard, client, upload_id, 'keep-me')
    tomb = campaign_flow.request_deletion(dashboard.automation, dashboard.ledger, 'keep-me', OWNER)
    assert tomb['state'] == 'deleting' and 'keep-me' not in [x['campaign'] for x in campaign_flow.campaign_list(
        dashboard.automation) if x['status'] != 'deleting']
    client.post('/api/mail-campaigns/keep-me/keep', {})
    assert dashboard.automation.tombstone('keep-me') is None
    assert client.get('/api/mail-campaigns')['campaigns'][0]['campaign'] == 'keep-me'


# ---------------------------------------------------------------- the browser bundle's navigation
def test_the_dashboard_has_exactly_three_main_sections_and_no_removed_pages():
    layout = (PROJECT / 'dashboard/src/components/Layout.jsx').read_text(encoding='utf-8')
    links = re.search(r'const links = \[(.*?)\];', layout, re.S).group(1)
    assert re.findall(r"label: '([^']+)'", links) == ['CSV uploads', 'Campaigns', 'Signature']
    app = (PROJECT / 'dashboard/src/App.jsx').read_text(encoding='utf-8')
    for removed in ('Overview', 'Leads', 'Senders', 'Automation'):
        assert f"pages/{removed}'" not in app and not (PROJECT / f'dashboard/src/pages/{removed}.jsx').exists()
    assert "path=\"/\" element={<Navigate to=\"/campaigns\"" in app


class LapsedToken:
    """Persistent Gmail access whose current short-lived token has lapsed (it is renewed before any Gmail work)."""

    def __init__(self, state='ok'):
        self.state = state

    def configured(self):
        return True

    def valid_for(self, seconds):
        return False

    def ensure(self, margin=None):
        return False, 'renewal not reached in this test'

    def status(self):
        return {'mode': 'persistent', 'persistent': True, 'state': self.state, 'account': 'hello@northwind.example.org',
                'reason': None if self.state == 'ok' else 'the grant was revoked', 'store_available': True}


@pytest.mark.parametrize('state', ['ok', 'reconnect_required'])
def test_pages_show_gmail_as_connected_while_only_the_short_lived_token_lapsed(email_world, state):
    dashboard, client = started(email_world, gmail_access=LapsedToken(state))
    upload_id = upload(client, [row(1)])
    create(dashboard, client, upload_id, 'gm')
    listed = client.get('/api/mail-campaigns')['gmail']
    page = client.get('/api/mail-campaigns/gm')['connection']['gmail']
    settings = client.get('/api/settings/overview')['gmail']
    connected = state == 'ok'
    assert listed['ready'] is page['ready'] is settings['ready'] is connected
    if not connected:
        assert 'reconnected' in listed['reason'] and listed['reconnect']
    # The scheduler's own check is unchanged: no Gmail work while the token is not valid.
    assert dashboard.gmail_ready(refresh=False)[0] is False
