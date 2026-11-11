"""Offline operator stops tied to saved Gmail evidence. Never clear or classify mail."""
import hashlib
import copy
import json
import re
import time
import uuid

from sqlalchemy import inspect, select

from app import schema as s
from app.concepts import _hash, _json, _object, _text, _uuid
from app.gmail_delivery import GmailBlocked, attempt_snapshot, control, operation, result
from app.gmail_mailbox import raw_message
from app.normalize import email_address
from app.paths import ROOT
from app.policy import suppress_on_connection
from app.review_lock import review_boundary

FIELDS = 'version event_id event_sha256 lead_id recipient action reviewer reason previous_id'


def validate_review(review):
    _object(review, FIELDS)
    if type(review['version']) is not int or review['version'] != 1:
        raise ValueError('Unsupported operator stop review version.')
    for name in ('event_id', 'lead_id'):
        _uuid(review[name])
    if review['previous_id'] is not None:
        _uuid(review['previous_id'])
    if not isinstance(review['event_sha256'], str) or not re.fullmatch('[0-9a-f]{64}', review['event_sha256']):
        raise ValueError('Exact saved raw-message SHA-256 required.')
    if review['action'] not in ('hold', 'suppress'):
        raise ValueError('Only hold or suppress is supported; no release or approval action.')
    _text(review['recipient'], 320)
    if email_address(review['recipient'])[1] != review['recipient']:
        raise ValueError('Use the exact normalized recipient address.')
    _text(review['reviewer'], 255)
    _text(review['reason'], 2000)


def _history(conn, lead_id):
    if not inspect(conn).has_table('gmail_stop_reviews'):
        raise GmailBlocked('Operator stop schema missing; no implicit migration.')
    rows = conn.execute(select(s.gmail_stop_reviews).where(
        s.gmail_stop_reviews.c.lead_id == lead_id).order_by(s.gmail_stop_reviews.c.sequence)).mappings().all()
    records, previous = [], None
    for number, row in enumerate(rows, 1):
        record = json.loads(row['record_json'])
        request = {key: record[key] for key in FIELDS.split()}
        validate_review(request)
        evidence = conn.execute(select(s.gmail_mailbox_messages).where(
            s.gmail_mailbox_messages.c.id == row['event_id'])).mappings().one()
        if (_hash(_json(record)) != row['record_sha256'] or _hash(_json(request)) != row['request_key']
                or _hash(_json(dict(evidence))) != record['event_record_sha256']
                or record['previous_sha256'] != (previous['record_sha256'] if previous else None)
                or record['previous_id'] != (previous['id'] if previous else None)
                or row['sequence'] != number
                or any(record[key] != row[key] for key in ('id', 'lead_id', 'event_id', 'sequence', 'action', 'created_at'))):
            raise GmailBlocked('Operator stop audit integrity failed.')
        previous = {**record, 'record_sha256': row['record_sha256'], 'request_key': row['request_key']}
        records.append(previous)
    return records


def stop_history(engine, lead_id, root=ROOT):
    _uuid(lead_id)
    with engine.connect() as conn:
        row, _ = control(conn, root)
        records = _history(conn, lead_id)
    return result(row, lead_id=lead_id, reviews=records)


def record_stop(engine, review, root=ROOT):
    """Atomically append human evidence linkage and impose durable stops only.

    The supplied reason must explain why this saved event concerns this contact.
    It is operator testimony, not an authenticated bounce/complaint classification.
    """
    review = copy.deepcopy(review)
    validate_review(review)
    request_key = _hash(_json(review))
    with operation(engine, root), review_boundary(root), engine.begin() as conn:
        row, _ = control(conn, root)
        if row['enabled'] or not row['paused']:
            raise GmailBlocked('Disable and pause the integration before recording an operator stop.')
        lead = conn.execute(select(s.leads).where(s.leads.c.id == review['lead_id']).with_for_update()).mappings().one()
        if lead['email_key'] != review['recipient']:
            raise GmailBlocked('Recipient no longer matches the selected lead.')
        records = _history(conn, lead['id'])
        event = dict(conn.execute(select(s.gmail_mailbox_messages).where(
            s.gmail_mailbox_messages.c.id == review['event_id'])).mappings().one())
        resource = json.loads(event['resource_json'])
        data, _ = raw_message(resource)
        if (hashlib.sha256(data).hexdigest() != event['content_sha256']
                or event['content_sha256'] != review['event_sha256'] or resource['id'] != event['provider_id']):
            raise GmailBlocked('Saved mailbox evidence changed or does not match the expected hash.')
        if event['matched_attempt_id']:
            meta = conn.execute(select(s.gmail_attempts).where(
                s.gmail_attempts.c.attempt_id == event['matched_attempt_id'])).mappings().one()
            snapshot, _ = attempt_snapshot(meta)
            if snapshot['lead_id'] != lead['id'] or email_address(snapshot['recipient'])[1] != review['recipient']:
                raise GmailBlocked('Saved automatic correlation belongs to a different contact.')
        held = conn.execute(select(s.gmail_contact_holds).where(
            s.gmail_contact_holds.c.email_key == review['recipient'])).mappings().one_or_none()
        suppression = conn.execute(select(s.suppressions).where(
            s.suppressions.c.scope == 'email', s.suppressions.c.target == review['recipient'])).mappings().one_or_none()
        prior = next((record for record in records if record['request_key'] == request_key), None)
        if prior:
            if not held or prior['action'] == 'suppress' and not suppression:
                raise GmailBlocked('Previously recorded durable stop is missing; investigate without clearing history.')
            return result(row, review_id=prior['id'], action=prior['action'], created=False)
        if review['previous_id'] != (records[-1]['id'] if records else None):
            raise GmailBlocked('Operator stop history changed; inspect the latest decision.')
        identity = str(uuid.uuid4())
        now = max(int(time.time()), records[-1]['created_at'] if records else 0)
        record = {**review, 'id': identity, 'sequence': len(records) + 1, 'created_at': now,
            'previous_sha256': records[-1]['record_sha256'] if records else None,
            'event_record_sha256': _hash(_json(event)), 'config_sha256': row['config_sha256'],
            'evidence_kind': row['evidence_kind'],
            'scope': 'Operator-imposed contact stop only; no automatic classification, approval or delivery claim'}
        conn.execute(s.gmail_stop_reviews.insert().values(id=identity, lead_id=lead['id'], event_id=event['id'],
            sequence=record['sequence'], action=review['action'], request_key=request_key,
            record_json=_json(record), record_sha256=_hash(_json(record)), created_at=now))
        if held is None:
            conn.execute(s.gmail_contact_holds.insert().values(email_key=review['recipient'], lead_id=lead['id'],
                event_id=event['id'], reason='Operator-imposed mailbox hold; audit ' + identity, created_at=now))
        # Do not overwrite an earlier suppression's reason or timestamp.
        if review['action'] == 'suppress' and suppression is None:
            suppress_on_connection(conn, review['recipient'], 'Operator-imposed stop; audit ' + identity)
        conn.execute(s.outbox.update().where(s.outbox.c.lead_id == lead['id'],
            s.outbox.c.state.in_(['draft', 'held', 'ready', 'failed'])).values(state='held'))
        # No attempt, original event, authorization, eligibility, targeting or control is changed.
    return result(row, review_id=identity, action=review['action'], created=True)
