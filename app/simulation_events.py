"""Local simulated event inbox, sticky contact stops and evidence-based reconciliation."""
import json
import time
import uuid

from sqlalchemy import select

from app import schema as s
from app.concepts import _hash, _json, _text, _uuid
from app.normalize import email_address
from app.policy import suppress_on_connection
from app.simulation import (PROVIDER, _control, _clock, _meta, _verify_meta, _receipt,
                            _finish, labelled, attempt_status)
from app.message_review import _locked_slot

KINDS = {'accepted', 'delivered', 'bounce', 'complaint', 'reply', 'opt_out'}


def _validate(payload):
    required = {'provider', 'event_id', 'kind', 'observed_at'}
    optional = {'attempt_id', 'provider_reference', 'recipient', 'message_sha256', 'revision_id', 'detail'}
    if (not isinstance(payload, dict) or not required <= set(payload) or set(payload) - required - optional
            or payload['provider'] != PROVIDER or payload['kind'] not in KINDS
            or type(payload['observed_at']) is not int or not 0 <= payload['observed_at'] < 2**63
            or len(_json(payload).encode()) > 8192):
        raise ValueError('Invalid bounded simulated event; real provider events are not accepted.')
    _text(payload['event_id'], 255)
    if not payload.get('attempt_id') and not payload.get('provider_reference'):
        raise ValueError('An attempt/reference is required; unmatched events are retained for review.')
    for key in optional:
        if key in payload:
            _text(payload[key], 2000 if key == 'detail' else 320)
    for key in ('attempt_id', 'revision_id'):
        if payload.get(key):
            _uuid(payload[key])


def _match(conn, payload):
    if payload.get('attempt_id'):
        query = select(s.simulation_attempts).where(s.simulation_attempts.c.attempt_id == payload['attempt_id'])
    else:
        query = select(s.simulation_attempts).where(s.simulation_attempts.c.provider_reference == payload['provider_reference'])
    meta = conn.execute(query).mappings().one_or_none()
    if meta is None:
        return None, 'unknown_simulated_attempt_or_reference'
    try:
        record, _ = _verify_meta(meta)
        if (payload.get('provider_reference', meta['provider_reference']) != meta['provider_reference']
                or payload.get('message_sha256', meta['mime_sha256']) != meta['mime_sha256']
                or payload.get('revision_id', meta['revision_id']) != meta['revision_id']):
            return None, 'correlation_references_disagree'
        if payload.get('recipient'):
            recipient = email_address(payload['recipient'])[1]
            if recipient != email_address(record['recipient'])[1]:
                return None, 'recipient_does_not_match_attempt'
        if meta['dispatch_started_at'] is None and payload['kind'] in {'accepted', 'delivered', 'bounce'}:
            return None, 'awaiting_dispatch_evidence'
    except (ValueError, KeyError, TypeError):
        return None, 'simulation_reservation_integrity_failed'
    return dict(meta), ''


def _apply(conn, event, meta):
    record, _ = _verify_meta(meta)
    message = _locked_slot(conn, record['outbox_id'])
    attempt = conn.execute(select(s.attempts).where(s.attempts.c.id == meta['attempt_id'])).mappings().one()
    kind = event['kind']
    if kind in {'accepted', 'delivered'}:
        receipt = _receipt(meta)
        if attempt['state'] == 'failed' or receipt and receipt['result'] == 'rejected':
            conn.execute(s.simulation_attempts.update().where(s.simulation_attempts.c.attempt_id == meta['attempt_id']).values(conflict=1))
            return 'conflict', 'positive_event_conflicts_with_definite_rejection'
        _finish(conn, meta, 'accepted', 'SIMULATED ' + kind + ' event evidence')
    if kind == 'reply':
        recipient = email_address(record['recipient'])[1]
        old = conn.execute(select(s.simulation_contact_holds).where(s.simulation_contact_holds.c.email_key == recipient)).first()
        if old is None:
            conn.execute(s.simulation_contact_holds.insert().values(email_key=recipient, lead_id=record['lead_id'],
                event_id=event['id'], reason='SIMULATED reply received; automated outreach held', created_at=event['received_at']))
        conn.execute(s.outbox.update().where(s.outbox.c.lead_id == record['lead_id'],
            s.outbox.c.state.in_(['draft', 'ready', 'failed'])).values(state='held'))
    if kind in {'bounce', 'complaint', 'opt_out'}:
        suppress_on_connection(conn, record['recipient'], 'SIMULATED ' + kind + ' event; no further outreach')
    return 'matched', ''


def ingest_event(engine, payload):
    _validate(payload)
    encoded = _json(payload); digest = _hash(encoded)
    with engine.begin() as conn:
        control = _control(conn); now = _clock(conn, control)
        previous = conn.execute(select(s.simulation_events).where(s.simulation_events.c.event_key == payload['event_id']).order_by(
            s.simulation_events.c.received_at, s.simulation_events.c.id)).mappings().all()
        same = next((row for row in previous if row['payload_sha256'] == digest), None)
        if same:
            if _hash(same['payload_json']) != digest:
                raise ValueError('Stored event integrity failed.')
            return labelled(event_record_id=same['id'], status=same['status'], reason=same['reason'], duplicate=True)
        event = dict(id=str(uuid.uuid4()), event_key=payload['event_id'], payload_json=encoded, payload_sha256=digest,
            kind=payload['kind'], observed_at=payload['observed_at'], received_at=now,
            matched_attempt_id=None, status='unmatched', reason='')
        if previous:
            event.update(status='conflict', reason='event_id_collision_preserved_for_review')
            for old in previous:
                if old['matched_attempt_id']:
                    conn.execute(s.simulation_attempts.update().where(
                        s.simulation_attempts.c.attempt_id == old['matched_attempt_id']).values(conflict=1))
        else:
            meta, reason = _match(conn, payload)
            event['reason'] = reason
            if meta:
                event['matched_attempt_id'] = meta['attempt_id']
        conn.execute(s.simulation_events.insert().values(**event))
        if event['matched_attempt_id']:
            event['status'], event['reason'] = _apply(conn, event, meta)
            conn.execute(s.simulation_events.update().where(s.simulation_events.c.id == event['id']).values(
                status=event['status'], reason=event['reason']))
        return labelled(event_record_id=event['id'], status=event['status'], reason=event['reason'], duplicate=False)


def rematch_event(engine, event_record_id):
    _uuid(event_record_id)
    with engine.begin() as conn:
        _control(conn)
        event = dict(conn.execute(select(s.simulation_events).where(s.simulation_events.c.id == event_record_id)).mappings().one())
        if _hash(event['payload_json']) != event['payload_sha256']:
            raise ValueError('Stored event integrity failed.')
        if event['status'] != 'unmatched':
            return labelled(event_record_id=event_record_id, status=event['status'], reason=event['reason'], duplicate=True)
        payload = json.loads(event['payload_json']); _validate(payload)
        meta, reason = _match(conn, payload)
        if meta:
            event['matched_attempt_id'] = meta['attempt_id']
            event['status'], reason = _apply(conn, event, meta)
        conn.execute(s.simulation_events.update().where(s.simulation_events.c.id == event_record_id).values(
            status=event['status'], reason=reason, matched_attempt_id=event['matched_attempt_id']))
        return labelled(event_record_id=event_record_id, status=event['status'], reason=reason, duplicate=False)


def reconcile_attempt(engine, attempt_id, reviewer, notes):
    _uuid(attempt_id); _text(reviewer, 255); _text(notes, 2000)
    with engine.begin() as conn:
        _control(conn); meta = _meta(conn, attempt_id); record, _ = _verify_meta(meta)
        _locked_slot(conn, record['outbox_id'])
        event_rows = conn.execute(select(s.simulation_events).where(s.simulation_events.c.matched_attempt_id == attempt_id)).mappings().all()
        evidence = {'receipt_sha256':meta['receipt_sha256'], 'dispatch_started_at':meta['dispatch_started_at'],
                    'event_hashes':sorted(row['payload_sha256'] for row in event_rows), 'mime_sha256':meta['mime_sha256']}
        try:
            receipt = _receipt(meta)
            positive = any(row['status'] == 'matched' and row['kind'] in {'accepted','delivered'} for row in event_rows)
            if meta['conflict']:
                decision = 'conflict'
            elif receipt and receipt['result'] == 'accepted' or positive:
                decision = 'accepted'
            elif receipt and receipt['result'] == 'rejected':
                decision = 'rejected'
            elif meta['dispatch_started_at'] is None or (meta['finish_reason'] or '').startswith('Not submitted:'):
                decision = 'not_submitted'
            else:
                decision = 'unknown'  # Missing provider evidence after the marker is not proof of absence.
        except (ValueError, KeyError, TypeError):
            decision = 'conflict'; evidence['error'] = 'receipt_integrity_failed'
        attempt = conn.execute(select(s.attempts).where(s.attempts.c.id == attempt_id)).mappings().one()
        state = {'accepted':'accepted','rejected':'failed','not_submitted':'failed','unknown':'unknown'}.get(decision)
        if state and attempt['state'] in {'accepted','failed'} and state != attempt['state']:
            decision = 'conflict'; state = None
        key = _hash(_json(dict(attempt_id=attempt_id, decision=decision, evidence=evidence, reviewer=reviewer, notes=notes)))
        previous = conn.execute(select(s.simulation_reconciliations.c.id).where(s.simulation_reconciliations.c.request_key == key)).scalar_one_or_none()
        if not previous:
            conn.execute(s.simulation_reconciliations.insert().values(id=str(uuid.uuid4()), attempt_id=attempt_id,
                request_key=key, reviewer=reviewer, notes=notes, decision=decision, evidence_json=_json(evidence), created_at=int(time.time())))
            if decision == 'conflict':
                conn.execute(s.simulation_attempts.update().where(s.simulation_attempts.c.attempt_id == attempt_id).values(conflict=1))
            else:
                _finish(conn, meta, state, 'SIMULATED reconciliation: ' + decision)
    return {**attempt_status(engine, attempt_id), 'reconciliation':decision, 'reconciliation_created':not bool(previous)}


def simulation_status(engine):
    with engine.connect() as conn:
        control = _control(conn, lock=False)
        ids = conn.execute(select(s.simulation_attempts.c.attempt_id).order_by(s.simulation_attempts.c.reserved_at)).scalars().all()
        events = [dict(row) for row in conn.execute(select(s.simulation_events.c.id, s.simulation_events.c.event_key,
            s.simulation_events.c.kind, s.simulation_events.c.observed_at, s.simulation_events.c.received_at,
            s.simulation_events.c.matched_attempt_id, s.simulation_events.c.status, s.simulation_events.c.reason).order_by(
            s.simulation_events.c.observed_at, s.simulation_events.c.received_at, s.simulation_events.c.id)).mappings()]
    attempts = [attempt_status(engine, identity) for identity in ids]
    return labelled(sandbox_id=control['sandbox_id'], global_limit=control['global_limit'], window_seconds=control['window_seconds'],
        paused=bool(control['paused']), attempts=attempts, events=events,
        simulated_metrics={'accepted_attempts':sum(a['state'] == 'accepted' for a in attempts),
            **{kind:sum(a['simulated_outcomes'][kind] for a in attempts) for kind in ('delivered','bounce','complaint','reply','opt_out')}},
        real_delivery_metrics='unavailable — no live adapter', inbox_placement='unavailable')
