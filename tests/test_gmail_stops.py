import base64
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
import hashlib
import json
from pathlib import Path
import uuid

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import event, inspect, select, text
from sqlalchemy.exc import SQLAlchemyError
from typer.testing import CliRunner

from app import campaigns, gmail_delivery as g, gmail_mailbox as box, gmail_stops as stops, schema as s
from app.cli import app
from app.db import migrate
from app.importer import import_csv
from app.gmail_api import GmailAPIError
from app.outbox import reserve_attempt
from app.policy import record_eligibility, suppress
from test_concepts import snapshot
from test_gmail import (db, integration, service, api, ready, draft, approved_package, configured, concept, pilot,
                        dispatch, meta)


@pytest.fixture
def stop_case(db, ready, api, service, tmp_path):
    message = EmailMessage()
    message['From'] = 'mailer-daemon@synthetic.example.com'
    message['To'] = 'hello@northwind.example.org'
    message['Subject'] = 'Synthetic unclassified delivery feedback'
    message.set_content('Synthetic fixture only: operator must establish the affected recipient.')
    raw = message.as_bytes()
    resource = {'id': 'feedback1', 'threadId': 'feedbackthread', 'labelIds': ['INBOX'],
                'raw': base64.urlsafe_b64encode(raw).decode()}
    service.handlers[('history', 'list')] = lambda _: {'historyId': '12', 'history': [
        {'messagesAdded': [{'message': {'id': 'feedback1'}}]}]}
    service.handlers[('messages', 'get')] = lambda _: resource
    assert box.poll_mailbox(db, api, tmp_path)['poll_state'] == 'complete'
    with db.connect() as conn:
        observed = conn.execute(select(s.gmail_mailbox_messages)).mappings().one()
        message = conn.execute(select(s.outbox).where(s.outbox.c.id == ready[0]['outbox_id'])).mappings().one()
        assert observed['classification'] == 'ambiguous' and observed['matched_attempt_id'] is None
    g.set_controls(db, enabled=False, paused=True, root=tmp_path)
    return {'version': 1, 'event_id': observed['id'], 'event_sha256': hashlib.sha256(raw).hexdigest(),
            'lead_id': message['lead_id'], 'recipient': message['recipient'], 'action': 'hold',
            'reviewer': 'Synthetic operator', 'reason': 'Synthetic evidence linkage reviewed; hold pending investigation.',
            'previous_id': None}


@pytest.mark.parametrize('action', ['hold', 'suppress'])
def test_mocked_mailbox_to_audited_stop_blocks_existing_dispatch(db, stop_case, ready, api, service, tmp_path, action):
    review = {**stop_case, 'action': action}
    before, calls = snapshot(db), list(service.calls)
    result = stops.record_stop(db, review, tmp_path)
    assert result['created'] and not result['sendable'] and result['real_emails_sent'] == 0
    after = snapshot(db)
    assert all(after[name] == value for name, value in before.items()
               if name not in {'gmail_stop_reviews', 'gmail_contact_holds', 'suppressions', 'outbox'})
    assert service.calls == calls
    history = stops.stop_history(db, review['lead_id'], tmp_path)['reviews']
    assert history[0]['event_sha256'] == review['event_sha256']
    assert history[0]['action'] == action and history[0]['scope'].startswith('Operator-imposed')
    assert len(after['suppressions']) == (1 if action == 'suppress' else 0)
    g.set_controls(db, enabled=True, paused=False, root=tmp_path)  # Mock-only fixture.
    with pytest.raises(g.GmailBlocked, match='blocked'):
        dispatch(db, ready, api, tmp_path)
    assert not any(call[1] == 'send' for call in service.calls)
    assert snapshot(db)['send_attempts'] == []


def test_idempotent_concurrent_stop_and_monotonic_suppression(db, stop_case, tmp_path):
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: stops.record_stop(db, stop_case, tmp_path), range(2)))
    assert sum(result['created'] for result in results) == 1
    assert results[0]['review_id'] == results[1]['review_id']
    first = snapshot(db)
    escalation = {**stop_case, 'action': 'suppress', 'previous_id': results[0]['review_id']}
    suppressed = stops.record_stop(db, escalation, tmp_path)
    second = snapshot(db)
    assert second['gmail_contact_holds'] == first['gmail_contact_holds']
    assert len(second['gmail_stop_reviews']) == 2
    assert not stops.record_stop(db, stop_case, tmp_path)['created']
    assert snapshot(db) == second  # Retrying an older hold never weakens the later suppression.
    stops.record_stop(db, {**stop_case, 'previous_id': suppressed['review_id'], 'reason': 'Further synthetic investigation'}, tmp_path)
    assert snapshot(db)['suppressions'] == second['suppressions']


@pytest.mark.parametrize('mutation', ['hash', 'raw', 'provider_id', 'recipient', 'event', 'release', 'approved',
                                      'enabled', 'unpaused', 'reviewer', 'reason', 'previous', 'extra', 'history'])
def test_invalid_or_stale_operator_review_has_no_partial_writes(db, stop_case, tmp_path, mutation):
    review = dict(stop_case)
    if mutation == 'hash': review['event_sha256'] = '0' * 64
    elif mutation in {'raw', 'provider_id'}:
        with db.begin() as conn:
            row = conn.execute(select(s.gmail_mailbox_messages)).mappings().one()
            resource = json.loads(row['resource_json'])
            resource['raw' if mutation == 'raw' else 'id'] = 'YWx0ZXJlZA==' if mutation == 'raw' else 'different'
            conn.execute(s.gmail_mailbox_messages.update().values(resource_json=json.dumps(resource)))
    elif mutation == 'recipient': review['recipient'] = 'different@synthetic.example.com'
    elif mutation == 'event': review['event_id'] = str(uuid.uuid4())
    elif mutation in {'release', 'approved'}: review['action'] = mutation
    elif mutation == 'enabled': g.set_controls(db, enabled=True, paused=True, root=tmp_path)
    elif mutation == 'unpaused': g.set_controls(db, enabled=False, paused=False, root=tmp_path)
    elif mutation in {'reviewer', 'reason'}: review[mutation] = ''
    elif mutation == 'previous': review['previous_id'] = str(uuid.uuid4())
    elif mutation == 'extra': review['clear_review_hold'] = True
    elif mutation == 'history':
        stops.record_stop(db, review, tmp_path)
        with db.begin() as conn: conn.execute(s.gmail_stop_reviews.update().values(action='suppress'))
    before = snapshot(db)
    with pytest.raises((ValueError, SQLAlchemyError)):
        stops.record_stop(db, review, tmp_path)
    assert snapshot(db) == before


def test_prior_stops_control_holds_and_history_are_never_overwritten(db, stop_case, tmp_path, csv_file):
    suppress(db, stop_case['recipient'], 'Original suppression evidence')
    with db.begin() as conn:
        conn.execute(s.gmail_control.update().values(review_hold=1))
        conn.execute(s.gmail_contact_holds.insert().values(email_key=stop_case['recipient'], lead_id=stop_case['lead_id'],
            event_id=stop_case['event_id'], reason='Original response hold', created_at=1))
        lead = dict(conn.execute(select(s.leads).where(s.leads.c.id == stop_case['lead_id'])).mappings().one())
    before = snapshot(db)
    stops.record_stop(db, {**stop_case, 'action': 'suppress'}, tmp_path)
    after = snapshot(db)
    assert all(after[name] == before[name] for name in before if name != 'gmail_stop_reviews')
    import_csv(db, csv_file([{'company': lead['company'], 'email': lead['email'], 'country': 'CA'}]))
    record_eligibility(db, lead['email'], 'eligible', 'Synthetic assessment', 'Synthetic evidence', 'Fixture')
    campaigns.create_campaign(db, 'future-canada', ['CA'], 'Fixture', 'Synthetic country scope', root=tmp_path)
    after_import = snapshot(db)
    assert after_import['gmail_contact_holds'] == before['gmail_contact_holds']
    assert after_import['suppressions'] == before['suppressions']


@pytest.mark.parametrize('outcome', ['accepted', 'unknown', 'pending'])
def test_accepted_or_uncertain_attempt_and_content_history_survive(db, stop_case, ready, api, service, tmp_path, outcome):
    g.set_controls(db, enabled=True, paused=False, root=tmp_path)
    if outcome == 'unknown':
        def fail(_): raise TimeoutError('Synthetic timeout')
        service.handlers[('messages', 'send')] = fail
    if outcome == 'unknown':
        with pytest.raises(GmailAPIError): dispatch(db, ready, api, tmp_path)
    elif outcome == 'pending':
        with db.begin() as conn:
            conn.execute(s.outbox.update().where(s.outbox.c.id == ready[0]['outbox_id']).values(state='ready'))
        reserve_attempt(db, ready[0]['outbox_id'])
    else:
        assert dispatch(db, ready, api, tmp_path)['state'] == outcome
    with db.connect() as conn: assert conn.execute(select(s.attempts.c.state)).scalar_one() == outcome
    g.set_controls(db, enabled=False, paused=True, root=tmp_path)
    before = snapshot(db)
    stops.record_stop(db, {**stop_case, 'action': 'suppress'}, tmp_path)
    after = snapshot(db)
    assert all(after[name] == value for name, value in before.items()
               if name not in {'gmail_stop_reviews', 'gmail_contact_holds', 'suppressions'})


def test_atomic_rollback_if_stop_persistence_fails(db, stop_case, tmp_path):
    before = snapshot(db)
    def fail(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith('INSERT INTO gmail_contact_holds'): raise RuntimeError('Synthetic write failure')
    event.listen(db, 'before_cursor_execute', fail)
    try:
        with pytest.raises(RuntimeError, match='Synthetic'):
            stops.record_stop(db, stop_case, tmp_path)
    finally: event.remove(db, 'before_cursor_execute', fail)
    assert snapshot(db) == before


@pytest.mark.parametrize('same_contact', [True, False])
def test_correlated_mail_cannot_be_assigned_to_another_contact(db, stop_case, ready, api, tmp_path, same_contact):
    g.set_controls(db, enabled=True, paused=False, root=tmp_path)
    accepted = dispatch(db, ready, api, tmp_path)
    g.set_controls(db, enabled=False, paused=True, root=tmp_path)
    attempt, original = g.attempt_snapshot(meta(db))
    from email.parser import BytesParser
    reply = EmailMessage()
    reply['From'] = stop_case['recipient']
    reply['To'] = 'hello@northwind.example.org'
    reply['In-Reply-To'] = BytesParser().parsebytes(original)['Message-ID']
    reply.set_content('Synthetic reply for correlation only.')
    raw = reply.as_bytes()
    resource = {'id': 'correlated1', 'threadId': 'correlatedthread', 'labelIds': ['INBOX'],
                'raw': base64.urlsafe_b64encode(raw).decode()}
    with db.begin() as conn:
        assert box.ingest_message(conn, g.control(conn, tmp_path)[0], resource, 1) == 'reply'
        observed = conn.execute(select(s.gmail_mailbox_messages).where(s.gmail_mailbox_messages.c.provider_id == 'correlated1')).mappings().one()
        assert observed['matched_attempt_id'] == accepted['attempt_id']
        other = conn.execute(select(s.leads).where(s.leads.c.id != stop_case['lead_id'])).mappings().first()
    review = {**stop_case, 'event_id': observed['id'], 'event_sha256': observed['content_sha256']}
    if not same_contact: review.update(lead_id=other['id'], recipient=other['email_key'])
    before = snapshot(db)
    if same_contact:
        stops.record_stop(db, review, tmp_path)
        assert all(value == snapshot(db)[name] for name, value in before.items() if name != 'gmail_stop_reviews')
    else:
        with pytest.raises(g.GmailBlocked, match='different contact'): stops.record_stop(db, review, tmp_path)
        assert snapshot(db) == before


def test_historical_source_tampering_invalidates_audit_view(db, stop_case, tmp_path):
    stops.record_stop(db, stop_case, tmp_path)
    with db.begin() as conn:
        conn.execute(s.gmail_mailbox_messages.update().values(reason='Altered original evidence metadata'))
    before = snapshot(db)
    with pytest.raises(g.GmailBlocked, match='audit integrity'):
        stops.stop_history(db, stop_case['lead_id'], tmp_path)
    assert snapshot(db) == before


def test_additive_migration_preserves_populated_h_and_protects_new_audit(db, stop_case, tmp_path):
    cfg = Config(str(Path(__file__).resolve().parents[1] / 'alembic.ini'))
    cfg.set_main_option('script_location', str(Path(__file__).resolve().parents[1] / 'migrations'))
    before = snapshot(db)
    with db.begin() as conn:
        cfg.attributes['connection'] = conn
        command.downgrade(cfg, 'h20261024')
    with pytest.raises(g.GmailBlocked, match='schema missing'):
        stops.record_stop(db, stop_case, tmp_path)
    with db.connect() as conn: assert not inspect(conn).has_table('gmail_stop_reviews')
    migrate(db)
    assert snapshot(db) == before
    stops.record_stop(db, stop_case, tmp_path)
    after = snapshot(db)
    with pytest.raises(ValueError, match='must not be discarded'):
        with db.begin() as conn:
            cfg.attributes['connection'] = conn
            command.downgrade(cfg, 'h20261024')
    assert snapshot(db) == after


def test_cli_records_only_stop_and_reports_history(db, stop_case, tmp_path, monkeypatch):
    monkeypatch.setattr(g, 'open_integration', lambda path: db)
    original_record, original_history = stops.record_stop, stops.stop_history
    monkeypatch.setattr(stops, 'record_stop', lambda engine, review: original_record(engine, review, tmp_path))
    monkeypatch.setattr(stops, 'stop_history', lambda engine, lead_id: original_history(engine, lead_id, tmp_path))
    path = tmp_path / 'review.json'
    path.write_text(json.dumps(stop_case))
    result = CliRunner().invoke(app, ['gmail-record-stop', '--database', str(db.url.database), '--review', str(path)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)['action'] == 'hold'
    history = CliRunner().invoke(app, ['gmail-stop-history', '--database', str(db.url.database), '--lead-id', stop_case['lead_id']])
    assert history.exit_code == 0, history.output
    assert len(json.loads(history.stdout)['reviews']) == 1
    invalid = {**stop_case, 'action': 'release'}
    path.write_text(json.dumps(invalid))
    before = snapshot(db)
    failed = CliRunner().invoke(app, ['gmail-record-stop', '--database', str(db.url.database), '--review', str(path)])
    assert failed.exit_code == 1 and snapshot(db) == before
