"""The default contact rule: a nonempty, syntactically valid email address is enough to include a contact in an
authorized campaign. No separate assessment is needed and none is fabricated; genuine records (do-not-contact,
permission) are kept; suppressions, reply/opt-out/bounce holds, targeting, duplicate protection and limits still apply.
Also: requeuing contacts that the earlier rule skipped, and the completion wording of a campaign that sent nothing.
Synthetic data and mocked Gmail only."""
from contextlib import contextmanager
import json
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import automation, mailer, schema as s
from app.capture_runtime import RuntimeUnavailable
from app.db import make_engine
from app.importer import import_csv
from app.policy import EMAIL_INVALID, EMAIL_MISSING, blocked_reasons, contact_standing, record_eligibility, suppress
from test_automation import CAMPAIGN, CLOCK, POLICY, clock, drive, sends, world  # noqa: F401 - fixtures
from test_mailer import (ATTESTATION, EMAILS, approve_all, delivery_failure, ledger, mail, message_id, query,  # noqa: F401
                         render, send)
from test_visual_email import fonts  # noqa: F401 - fixture

NOT_ASSESSED = {'decision': 'unknown', 'reason': 'Not assessed.', 'evidence': '', 'reviewer': ''}


def lead_of(email, key=None):
    return {'email': email, 'email_key': key if key is not None else (email or '').strip().casefold()}


# ---------------------------------------------------------------- the rule itself
def test_a_valid_address_needs_no_assessment_and_is_never_labelled_consent():
    standing = contact_standing(lead_of('Office@Example.com'), NOT_ASSESSED)
    assert standing['contactable'] and standing['blocker'] is None and standing['state'] == 'valid_email'
    assert 'consent' not in (standing['label'] + standing['detail']).lower()
    assert contact_standing(lead_of('office@example.com'), None)['contactable']  # no record at all: same rule
    recorded = contact_standing(lead_of('office@example.com'), {'decision': 'eligible', 'reason': 'Signed up at a fair',
                                                                  'evidence': 'Form 12', 'reviewer': 'Owner'})
    assert recorded['contactable'] and recorded['label'] == 'Permission recorded'


@pytest.mark.parametrize('email,key,expected', [('', '', EMAIL_MISSING), ('   ', '', EMAIL_MISSING),
                                                ('not-an-email', None, EMAIL_INVALID),
                                                ('office@example', None, EMAIL_INVALID),
                                                ('office@example.com', 'other@example.com', EMAIL_INVALID)])
def test_missing_and_malformed_addresses_get_clear_reasons(email, key, expected):
    standing = contact_standing(lead_of(email, key), NOT_ASSESSED)
    assert not standing['contactable'] and standing['blocker'] == expected and standing['state'] == 'email_problem'
    assert expected.startswith('Email address ')


def test_a_do_not_contact_record_always_blocks():
    held = {'decision': 'held', 'reason': 'Asked not to be contacted', 'evidence': 'Phone note', 'reviewer': 'Owner'}
    standing = contact_standing(lead_of('office@example.com'), held)
    assert not standing['contactable'] and standing['blocker'] == 'Eligibility held: Asked not to be contacted'
    assert standing['label'] == 'Do not contact'


def test_imports_reject_missing_and_malformed_addresses_with_clear_reasons(db, csv_file, lead):
    result = import_csv(db, csv_file([lead, {**lead, 'email': ''}, {**lead, 'email': 'bad@'}]))
    assert result['inserted'] == 1 and result['error'] == 2
    with db.connect() as conn:
        errors = conn.execute(select(s.import_rows.c.error).where(s.import_rows.c.status == 'error')
                              .order_by(s.import_rows.c.row_number)).scalars().all()
    assert errors == ['Email address is missing.', 'Email address has invalid syntax.']


@pytest.mark.parametrize('reason', ['Not assessed.', 'Lead changed; reassessment required.'])
def test_existing_unassessed_contacts_pass_and_genuine_stops_still_block(db, csv_file, lead, reason):
    import_csv(db, csv_file([lead]))
    with db.begin() as conn:  # an existing record written by the earlier rule
        conn.execute(s.eligibility.update().values(decision='unknown', reason=reason))
    with db.connect() as conn:
        row = conn.execute(select(s.leads)).mappings().one()
        assert blocked_reasons(conn, row) == []
        assert any('outside' in r.lower() for r in blocked_reasons(conn, {**row, 'country': 'CA'}))  # targeting stays
    suppress(db, 'sample.example.com', 'Organization opted out', 'domain')
    with db.connect() as conn:
        assert any(r.startswith('Suppressed: Organization opted out') for r in blocked_reasons(conn, row))
    with db.connect() as conn:
        record = conn.execute(select(s.eligibility)).mappings().one()
    assert record['decision'] == 'unknown' and record['evidence'] == ''  # nothing was fabricated


# ---------------------------------------------------------------- the send path (mocked Gmail)
@contextmanager
def engine_of(ledger):  # noqa: F811
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        yield engine
    finally:
        engine.dispose()


def reset_to_unassessed(ledger):  # noqa: F811
    with engine_of(ledger) as engine, engine.begin() as conn:
        conn.execute(s.eligibility.update().values(decision='unknown', reason='Not assessed.', evidence='', reviewer=''))


def test_unassessed_contacts_are_sent_and_replies_opt_outs_bounces_and_holds_still_stop(ledger):  # noqa: F811
    reset_to_unassessed(ledger)
    before = query(ledger, select(s.eligibility))
    approve_all(ledger)  # every check passes without any assessment
    mailer.resume(ledger.path, 'Synthetic operator', 'Synthetic batch')
    assert send(ledger)['submissions'] == 3 and sorted(ledger.box.recipients()) == sorted(EMAILS)
    assert query(ledger, select(s.eligibility)) == before  # no consent or permission was recorded by sending
    # Duplicate protection: a repeat sends nothing.
    assert send(ledger)['submissions'] == 0 and sends(ledger.box) == 3
    ids = {x: message_id(ledger, x) for x in EMAILS}
    ledger.box.add('reply0', mail(EMAILS[0], 'hello@northwind.example.org', 'Re: proposal', 'Tell me more.',
                                  In_Reply_To=ids[EMAILS[0]], References=ids[EMAILS[0]]))
    ledger.box.add('optout1', mail(EMAILS[1], 'hello@northwind.example.org', 'Re: proposal', 'unsubscribe',
                                   In_Reply_To=ids[EMAILS[1]], References=ids[EMAILS[1]]))
    ledger.box.add('bounce2', delivery_failure(ids[EMAILS[2]], EMAILS[2]))
    assert mailer.poll(ledger.path, ledger.api)['coverage'] == 'fresh'
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        from app.campaigns import create_campaign
        create_campaign(engine, 'batch-2', ['US'], 'Synthetic operator', 'Second campaign', root=ledger.root)
    finally:
        engine.dispose()
    second = {x['to']: x['blockers'] for x in render(ledger, campaign='batch-2')['messages']}
    assert any('Reply hold' in b for b in second[EMAILS[0]])
    assert any(b.startswith('Suppressed') for b in second[EMAILS[1]])
    assert any('Delivery failure' in b for b in second[EMAILS[2]])


def test_a_do_not_contact_record_blocks_approval_and_is_not_erased_by_an_attested_reimport(ledger):  # noqa: F811
    reset_to_unassessed(ledger)
    with engine_of(ledger) as engine:
        record_eligibility(engine, EMAILS[1], 'held', 'Asked not to be contacted', 'Synthetic phone note',
                           'Synthetic operator')
    blockers = {x['to']: x['blockers'] for x in render(ledger)['messages']}
    assert blockers[EMAILS[0]] == [] and blockers[EMAILS[2]] == []
    assert any(b.startswith('Eligibility held: Asked not to be contacted') for b in blockers[EMAILS[1]])
    again = mailer.import_leads(ledger.path, ledger.source, attestation=ATTESTATION, attested_by='Synthetic operator')
    assert {'email': EMAILS[1], 'decision': 'held'} in again['eligibility_unchanged']
    records = {r['lead_id']: r for r in query(ledger, select(s.eligibility))}
    keys = {r['id']: r['email_key'] for r in query(ledger, select(s.leads))}
    assert {keys[k]: v['decision'] for k, v in records.items() if keys[k] in EMAILS} == {
        EMAILS[0]: 'eligible', EMAILS[1]: 'held', EMAILS[2]: 'eligible'}  # the attestation is the operator's own


# ---------------------------------------------------------------- automatic campaigns
def old_rule_outcome(dashboard, leads, reasons):
    """The state the earlier rule left: contacts skipped at the first check, the campaign completed."""
    store = dashboard.automation
    for lead_id, reason in reasons.items():
        store.update_lead(CAMPAIGN, lead_id, status='skipped', reason=reason)
        store.event(CAMPAIGN, f'skipped at check - {reason}', 'warning', lead_id)
    store.set_run(CAMPAIGN, state='completed', reason='Every contact is finished and the reply monitoring period '
                                                      'after the last send has ended.')


def test_skipped_unassessed_contacts_are_requeued_once_and_the_campaign_then_runs_automatically(world):  # noqa: F811
    ledger = world['ledger']
    reset_to_unassessed(ledger)
    dashboard, client = world['start']()
    ids = [world['leads'][e] for e in EMAILS]
    client.post('/api/automation', {**POLICY, 'lead_ids': ids,
                                    'limits': {**POLICY['limits'], 'daily_sends': 1}})
    old_rule_outcome(dashboard, ids, {ids[0]: 'Eligibility unknown: Not assessed.',
                                      ids[1]: 'website capture refused or failed: Capture verification is stale.',
                                      ids[2]: 'Eligibility unknown: Lead changed; reassessment required.'})
    with engine_of(ledger) as engine:
        suppress(engine, EMAILS[2], 'Synthetic opt-out')
    events_before = [e['text'] for e in dashboard.automation.events(CAMPAIGN, 500)]
    automation_db = dashboard.automation.path
    view = client.get('/api/automation')['campaigns'][0]
    assert view['unassessed_skips'] == 2
    # Refused while running; a report changes nothing.
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner'})
    status, refused, _ = client.request('POST', f'/api/automation/{CAMPAIGN}/requeue',
                                        {'operator': 'Synthetic owner', 'execute': True, 'kinds': ['unassessed']})
    assert status == 400 and 'automation_requeue_running' in json.dumps(refused)
    client.post(f'/api/automation/{CAMPAIGN}/pause', {'operator': 'Synthetic owner'})
    dashboard.automation.set_run(CAMPAIGN, state='completed')
    raw = automation_db.read_bytes()
    report = client.post(f'/api/automation/{CAMPAIGN}/requeue', {'operator': 'Synthetic owner', 'execute': False, 'kinds': ['unassessed']})
    assert automation_db.read_bytes() == raw and report['backup'] is None
    assert [x['lead_id'] for x in report['requeued']] == [ids[0]]
    kept = {x['lead_id']: x['blockers'] for x in report['not_requeued']}
    assert kept[ids[1]][0].startswith('not requeued: Temporary infrastructure')
    assert any(b.startswith('Suppressed: Synthetic opt-out') for b in kept[ids[2]])
    # Apply: only the qualifying contact changes; the campaign is stopped, nothing runs or sends.
    done = client.post(f'/api/automation/{CAMPAIGN}/requeue', {'operator': 'Synthetic owner', 'execute': True, 'kinds': ['unassessed']})
    assert [x['lead_id'] for x in done['requeued']] == [ids[0]] and done['run_state'] == 'stopped'
    backup = sqlite3.connect(done['backup'])
    try:
        assert backup.execute("SELECT status FROM leads WHERE lead_id=?", (ids[0],)).fetchone()[0] == 'skipped'
    finally:
        backup.close()
    leads = {x['lead_id']: x for x in dashboard.automation.leads(CAMPAIGN)}
    assert leads[ids[0]]['status'] == 'pending' and leads[ids[0]]['stage'] == 'check'
    assert leads[ids[0]]['data']['requeued'][0]['from_reason'] == 'Eligibility unknown: Not assessed.'
    assert leads[ids[0]]['data']['requeued'][0]['by'] == 'Synthetic owner'
    assert leads[ids[1]]['status'] == leads[ids[2]]['status'] == 'skipped'
    events_after = [e['text'] for e in dashboard.automation.events(CAMPAIGN, 500)]
    assert set(events_before) <= set(events_after)  # the history stays
    assert any('requeued by Synthetic owner' in e for e in events_after)
    run = dashboard.automation.run(CAMPAIGN)
    assert run['state'] == 'stopped' and 'press Start' in run['reason']
    assert dashboard.automation_tick(CLOCK['now']) == [] and ledger.box.sent == []
    # Idempotent: a repeat finds nothing and writes nothing.
    raw = automation_db.read_bytes()
    again = client.post(f'/api/automation/{CAMPAIGN}/requeue', {'operator': 'Synthetic owner', 'execute': True, 'kinds': ['unassessed']})
    assert again['requeued'] == [] and again['backup'] is None and automation_db.read_bytes() == raw
    # Start: the contact passes the checks without any per-contact approval and is sent; nothing else is.
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    drive(dashboard, 2_000_000_000.0)
    assert ledger.box.recipients() == [EMAILS[0]] and sends(ledger.box) == 1
    lead = dashboard.automation.lead(CAMPAIGN, ids[0])
    assert lead['status'] == 'sent'
    assert any('checks passed: valid email address' in e['text'] for e in dashboard.automation.events(CAMPAIGN))
    assert {r['decision'] for r in query(ledger, select(s.eligibility))} == {'unknown'}  # no consent fabricated
    # A sent contact is never requeued, even if its record were made to look skipped.
    dashboard.automation.update_lead(CAMPAIGN, ids[0], status='skipped', reason='Eligibility unknown: Not assessed.')
    dashboard.automation.set_run(CAMPAIGN, state='paused')
    blocked = client.post(f'/api/automation/{CAMPAIGN}/requeue', {'operator': 'Synthetic owner', 'execute': True, 'kinds': ['unassessed']})
    assert blocked['requeued'] == [] and 'send attempt exists' in blocked['not_requeued'][0]['blockers'][0]
    assert dashboard.automation.run(CAMPAIGN)['state'] == 'paused'  # a pause is never lifted


def test_an_uncertain_send_is_never_requeued_and_a_pause_stays(world):  # noqa: F811
    dashboard, client = world['start']()
    lead_id = world['leads'][EMAILS[0]]
    client.post('/api/automation', {**POLICY, 'lead_ids': [lead_id]})
    old_rule_outcome(dashboard, [lead_id], {lead_id: 'Eligibility unknown: Not assessed.'})
    dashboard.automation.set_run(CAMPAIGN, state='paused')
    with dashboard.automation.connect() as conn:
        conn.execute('INSERT INTO sends (attempt_id, campaign, lead_id, state, at) VALUES (?,?,?,?,?)',
                     ('synthetic-attempt', CAMPAIGN, lead_id, 'unknown', CLOCK['now']))
    result = automation.requeue_unassessed(dashboard.automation, world['ledger'].path, CAMPAIGN, 'Synthetic owner',
                                           execute=True)
    assert result['requeued'] == [] and result['backup'] is None
    assert dashboard.automation.lead(CAMPAIGN, lead_id)['status'] == 'skipped'
    assert dashboard.automation.run(CAMPAIGN)['state'] == 'paused'


def test_a_campaign_that_sent_nothing_does_not_claim_a_monitoring_period_after_a_last_send(tmp_path):
    store = automation.Store(tmp_path)
    record = automation._json({'version': 1, 'campaign': 'quiet', 'limits': {'monitor_days': 30,
                                                                             'poll_interval_seconds': 900}})
    with store.connect() as conn:
        conn.execute('INSERT INTO policies VALUES (?,?,?,?,?)', ('quiet', 1, record, automation.sha(record), 0))
        conn.execute("INSERT INTO runs (campaign, version, state, updated_at) VALUES ('quiet', 1, 'running', 0)")
        for i, status in enumerate(('skipped', 'skipped', 'stopped')):
            conn.execute('INSERT INTO leads (campaign, lead_id, position, company, email, stage, status, attempts, '
                         "data, updated_at) VALUES ('quiet', ?, ?, 'C', ?, 'check', ?, '{}', '{}', 0)",
                         (f'l{i}', i, f'c{i}@example.com', status))
    assert automation.plan(store, 'quiet', 2_000_000_000.0, {}, True, False) == []
    run = store.run('quiet')
    assert run['state'] == 'completed' and run['reason'].startswith('Finished without sending')
    assert '2 skipped, 1 stopped' in run['reason'] and 'after the last send' not in run['reason']
    assert 'after the last send' not in store.events('quiet')[0]['text']
    # After real sends, the monitoring wording applies.
    reason, text = automation.completion({'last_send_at': 1.0}, [{'status': 'sent', 'data': {}, 'stage': 'sent'}])
    assert reason.startswith('Finished: 1 message(s) sent') and 'after the last send has ended' in reason


def test_an_unavailable_capture_browser_makes_the_campaign_wait_instead_of_skipping(monkeypatch):
    row = {'id': 'l1', 'revision': 1, 'company': 'C', 'website': 'https://c.example.com/', 'industry': '',
           'country': 'US', 'source_url': '', 'notes': 'Synthetic', 'updated_at': 1}
    monkeypatch.setattr(automation, '_website_rows', lambda ledger, lead_id: (row, None, []))

    def capture(*args):
        raise RuntimeUnavailable('Capture verification is stale. Run `python -m app capture-doctor --verify` again.')

    services = SimpleNamespace(ledger='unused', capture=capture)
    with pytest.raises(automation.Wait) as waited:
        automation.step_evidence(services, None, {'campaign': CAMPAIGN}, {'lead_id': 'l1', 'company': 'C'}, print)
    assert 'capture check (Setup)' in str(waited.value) and 'capture-doctor' not in str(waited.value)
    # A refusal about this website is recorded as its standing, never as proof that no website exists; with too
    # little imported evidence the contact is skipped with a specific, recoverable "needs evidence" reason.
    services.capture = lambda *a: (_ for _ in ()).throw(ValueError('robots_disallowed'))
    with pytest.raises(automation.NeedsEvidence) as needs:
        automation.step_evidence(services, None, {'campaign': CAMPAIGN}, {'lead_id': 'l1', 'company': 'C'}, print)
    assert 'not proof that no website exists' in str(needs.value) and 'research notes' in str(needs.value)
    # With enough imported facts the contact continues on the imported contact record (clearly labelled).
    row.update(industry='Catering', notes='Corporate catering for offices; orders are taken by phone and email.')
    data, stage, note = automation.step_evidence(services, None, {'campaign': CAMPAIGN},
                                                 {'lead_id': 'l1', 'company': 'C'}, print)
    from app import lead_facts
    assert stage == 'brief' and data['evidence_kind'] == 'imported_record' and data['site_images'] == []
    assert data['evidence_ids'] == [lead_facts.record_id(row)] and data['website_standing']['state'] == 'inaccessible'
    assert 'imported contact record' in note
