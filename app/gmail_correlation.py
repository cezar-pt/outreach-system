"""Verified provider Sent identity and append-only reclassification of saved evidence.

No send, retry, OAuth refresh, implicit migration, or manual classification override.
"""
from collections import Counter
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
import hashlib
import json
import re
import time
import uuid

from sqlalchemy import inspect, select

from app import schema as s
from app.concepts import _hash, _json, _text, _uuid
from app.gmail_delivery import (GmailBlocked, assert_api, attempt_snapshot, control,
                                operation, verify_account)
from app.paths import ROOT

VERSION = 1


def _require(condition):
    if not condition:
        raise GmailBlocked('Gmail correlation evidence is missing, conflicting or altered.')


def _schema(conn):
    _require(all(inspect(conn).has_table(t.name) for t in
                 (s.gmail_sent_associations, s.gmail_reclassifications)))


def _disabled(row):
    _require(not row['enabled'] and row['paused'] and not row['review_hold'])


def _message_id(message):
    values = message.get_all('Message-ID', [])
    _require(len(values) == 1)
    value = str(values[0]).strip()
    _require(re.fullmatch(r'<[A-Za-z0-9.!#$%&\x27*+/=?^_`{|}~@-]{1,250}>', value) is not None)
    return value


def _authored(message, *, added_date=False):
    """Compare MIME structure/headers/decoded payload, allowing only listed changes.

    Top-level Received additions and a Date added to an undated original are
    transport metadata. Message-ID is checked separately. Boundary values,
    transfer encoding and text CRLF/LF can differ. Everything else must match.
    """
    def part(node, top=False):
        _require(not node.defects)
        counts = Counter(k.lower() for k in node.keys())
        _require(all(n == 1 or top and k == 'received' for k, n in counts.items()))
        headers = []
        for name, value in node.items():
            name = name.lower()
            if top and name in {'received', 'message-id'}:
                continue
            if top and name == 'date' and added_date:
                _require(parsedate_to_datetime(str(value)) is not None)
                continue
            if name == 'content-transfer-encoding':
                _require(str(value).lower() in {'7bit', '8bit', 'binary', 'base64', 'quoted-printable'})
                continue
            if name == 'content-type':
                params = [(k.lower(), v) for k, v in node.get_params()[1:] if k.lower() != 'boundary']
                _require(len({k for k, v in params}) == len(params))
                headers.append([name, node.get_content_type(), sorted(params)])
            else:
                _require(not getattr(value, 'defects', ()))
                headers.append([name, str(value)])
        headers.sort(key=lambda v: v[0])
        if node.is_multipart():
            _require(not (node.preamble or '').strip() and not (node.epilogue or '').strip())
            return [headers, [part(child) for child in node.iter_parts()]]
        data = node.get_payload(decode=True)
        _require(isinstance(data, bytes) and not node.defects)
        if node.get_content_maintype() == 'text':
            data = data.replace(b'\r\n', b'\n')
        return [headers, hashlib.sha256(data).hexdigest()]
    return _hash(_json(part(message, True)))


def saved_event(conn, event_id):
    from app.gmail_mailbox import raw_message
    event = dict(conn.execute(select(s.gmail_mailbox_messages).where(
        s.gmail_mailbox_messages.c.id == event_id)).mappings().one())
    resource = json.loads(event['resource_json'])
    data, message = raw_message(resource)
    _require(resource['id'] == event['provider_id'] and hashlib.sha256(data).hexdigest() == event['content_sha256'])
    # A provider ID with conflicting raw versions must never become trusted evidence.
    versions = conn.execute(select(s.gmail_mailbox_messages.c.id).where(
        s.gmail_mailbox_messages.c.provider_id == event['provider_id'])).all()
    _require(len(versions) == 1)
    return event, resource, data, message


def _accepted_resource(conn, row, meta, resource):
    """Shared strict proof for an accepted resource, before or after ingestion."""
    from app.gmail_mailbox import raw_message
    state = conn.execute(select(s.attempts.c.state).where(s.attempts.c.id == meta['attempt_id'])).scalar_one()
    _require(state == 'accepted' and meta['started_at'] is not None)
    # Pin the accepted provider resource, never a search result selected by subject/thread.
    accepted = json.loads(meta['evidence_json'])
    _require(_hash(_json(accepted)) == meta['evidence_sha256'])
    _require(accepted['id'] == meta['provider_message_id'] and accepted['threadId'] == meta['provider_thread_id'])
    record, expected = attempt_snapshot(meta)
    data, sent = raw_message(resource)
    _require(resource['id'] == meta['provider_message_id'] and resource['threadId'] == meta['provider_thread_id'])
    labels = resource.get('labelIds')
    _require(isinstance(labels, list) and all(isinstance(label, str) for label in labels) and 'SENT' in labels)
    original = BytesParser(policy=policy.default).parsebytes(expected)
    original_id, sent_id = _message_id(original), _message_id(sent)
    original_digest = _authored(original)
    _require(original_digest == _authored(sent, added_date=original.get('Date') is None))
    return dict(version=VERSION, attempt_id=meta['attempt_id'],
        config_sha256=row['config_sha256'], snapshot_sha256=meta['snapshot_sha256'],
        accepted_evidence_sha256=meta['evidence_sha256'], provider_message_id=resource['id'],
        sent_resource_sha256=_hash(_json(resource)),
        original_message_id=original_id, sent_message_id=sent_id, authored_sha256=original_digest)


def _evidence(conn, row, attempt_id, event_id):
    meta = dict(conn.execute(select(s.gmail_attempts).where(s.gmail_attempts.c.attempt_id == attempt_id)).mappings().one())
    event, resource, _, _ = saved_event(conn, event_id)
    return {**_accepted_resource(conn, row, meta, resource),
            'event_id': event_id, 'event_sha256': _hash(_json(event))}


def verified_sent_matches(conn, row, resource):
    """Never infer identity from subject/thread alone or pick among collisions."""
    from app.gmail_mailbox import raw_message
    try:
        data, _ = raw_message(resource)
        old = conn.execute(select(s.gmail_mailbox_messages).where(
            s.gmail_mailbox_messages.c.provider_id == resource['id'])).mappings().all()
        _require(len(old) <= 1 and all(x['content_sha256'] == hashlib.sha256(data).hexdigest()
                 and json.loads(x['resource_json'])['threadId'] == resource['threadId'] for x in old))
        candidates = conn.execute(select(s.gmail_attempts).where(
            s.gmail_attempts.c.provider_message_id == resource['id'])).mappings().all()
        _require(len(candidates) == 1)
        meta = dict(candidates[0])
        _accepted_resource(conn, row, meta, resource)
        return [meta]
    except (ValueError, KeyError, TypeError, IndexError):
        return []


def verified_associations(conn, row):
    # Old dedicated DBs keep their original behavior until explicitly migrated.
    if not inspect(conn).has_table(s.gmail_sent_associations.name):
        return []
    records = []
    for association in conn.execute(select(s.gmail_sent_associations)).mappings():
        record = json.loads(association['record_json'])
        _require(_hash(_json(record)) == association['record_sha256'])
        _require(all(record[k] == association[k] for k in ('id', 'attempt_id', 'event_id', 'sent_message_id', 'created_at')))
        _require(record['mailbox_email'] == json.loads(row['config_json'])['mailbox_email'])
        expected = _evidence(conn, row, association['attempt_id'], association['event_id'])
        _require(all(record[k] == v for k, v in expected.items()))
        records.append(dict(association))
    return records


def associate_sent(engine, attempt_id, event_id, api, reviewer, notes, root=ROOT):
    """Authenticate the mailbox, then verify an existing saved Sent resource.

    Calls only getProfile; never fetches an arbitrary resource, sends, or changes
    the accepted attempt. Repeating identical evidence returns the original record.
    """
    _uuid(attempt_id); _uuid(event_id); _text(reviewer, 255); _text(notes, 2000)
    with operation(engine, root):
        with engine.connect() as conn:
            row, config = control(conn, root); _schema(conn); _disabled(row); assert_api(row, api)
        profile = verify_account(api, config)
        with engine.begin() as conn:
            row, config = control(conn, root); _disabled(row)
            records = verified_associations(conn, row)
            evidence = _evidence(conn, row, attempt_id, event_id)
            old = next((r for r in records if r['attempt_id'] == attempt_id), None)
            if old:
                _require(all(json.loads(old['record_json'])[k] == v for k, v in evidence.items()))
                return {'association_id': old['id'], 'created': False}
            _require(not any(r['sent_message_id'] == evidence['sent_message_id'] for r in records))
            identity, now = str(uuid.uuid4()), int(time.time())
            record = dict(evidence, id=identity, mailbox_email=profile['emailAddress'],
                          reviewer=reviewer, notes=notes, created_at=now)
            conn.execute(s.gmail_sent_associations.insert().values(id=identity, attempt_id=attempt_id,
                event_id=event_id, sent_message_id=evidence['sent_message_id'], record_json=_json(record),
                record_sha256=_hash(_json(record)), created_at=now))
            return {'association_id': identity, 'created': True}


def classification_history(conn, event):
    _schema(conn)
    records = [dict(r) for r in conn.execute(select(s.gmail_reclassifications).where(
        s.gmail_reclassifications.c.event_id == event['id']).order_by(s.gmail_reclassifications.c.sequence)).mappings()]
    previous = _hash(_json(event))
    for number, item in enumerate(records, 1):
        record = json.loads(item['record_json'])
        _require(record['previous_sha256'] == previous and record['event_sha256'] == _hash(_json(event)))
        _require(_hash(_json(record)) == item['record_sha256'] and item['sequence'] == number)
        _require(all(record[k] == item[k] for k in ('id', 'event_id', 'sequence', 'request_key', 'classification', 'matched_attempt_id', 'created_at')))
        previous = item['record_sha256']
    return records


def reprocess_event(engine, event_id, reviewer, notes, root=ROOT):
    """Re-run the automatic classifier, append its decision, atomically apply stops.

    Original raw evidence and initial classification stay unchanged. Idempotency
    binds the event, classifier version and verified association set, not an
    operator-supplied result.
    """
    from app.gmail_mailbox import _classification, _apply_response, CLASSIFICATION_VERSION
    _uuid(event_id); _text(reviewer, 255); _text(notes, 2000)
    with operation(engine, root), engine.begin() as conn:
        row, _ = control(conn, root); _schema(conn); _disabled(row)
        associations = verified_associations(conn, row)
        event, resource, data, message = saved_event(conn, event_id)
        history = classification_history(conn, event)
        key = _hash(_json({'version': VERSION, 'event_sha256': _hash(_json(event)),
                          'classifier_version': CLASSIFICATION_VERSION,
                          'associations': sorted(a['record_sha256'] for a in associations)}))
        old = next((r for r in history if r['request_key'] == key), None)
        if old:
            return {'reclassification_id': old['id'], 'classification': old['classification'],
                    'matched_attempt_id': old['matched_attempt_id'], 'created': False}
        meta, kind, reason = _classification(conn, resource, data, message)
        # A reply may strengthen to opt-out for the same attempt, never weaken
        # or silently rematch. Original evidence and prior decisions stay intact.
        prior_kind = history[-1]['classification'] if history else event['classification']
        prior_attempt = history[-1]['matched_attempt_id'] if history else event['matched_attempt_id']
        if prior_kind in {'reply', 'opt_out', 'sent'}:
            _require(meta is not None and meta['attempt_id'] == prior_attempt
                     and (kind == prior_kind or prior_kind == 'reply' and kind == 'opt_out'))
        identity, now = str(uuid.uuid4()), int(time.time())
        record = dict(id=identity, event_id=event_id, event_sha256=_hash(_json(event)),
            sequence=len(history)+1, request_key=key, classification=kind,
            matched_attempt_id=meta['attempt_id'] if meta else None, reason=reason,
            association_sha256s=sorted(a['record_sha256'] for a in associations),
            previous_sha256=history[-1]['record_sha256'] if history else _hash(_json(event)),
            reviewer=reviewer, notes=notes, created_at=now, version=VERSION,
            classifier_version=CLASSIFICATION_VERSION)
        conn.execute(s.gmail_reclassifications.insert().values(**{k: record[k] for k in
            ('id','event_id','sequence','request_key','classification','matched_attempt_id','created_at')},
            record_json=_json(record), record_sha256=_hash(_json(record))))
        _apply_response(conn, event_id, meta, kind, now)
        return {'reclassification_id': identity, 'classification': kind,
                'matched_attempt_id': record['matched_attempt_id'], 'created': True}
