"""Append-only offline feedback reviews outside sealed reconciliation databases.

Reviews are local operator testimony, never transport, contact eligibility,
classification rewrites, stop releases or coverage clearance.
"""
import json
import os
from pathlib import Path
import time
import uuid

from app import enrollment as e, mailbox_recovery as r
from app.adoption import write_json
from app.adoption_inventory import rel
from app.adoption_lineage import digest, require
from app.concepts import local_readonly_engine
from app.gmail_mailbox import CLASSIFICATION_VERSION, _classification, raw_message
from app.paths import ROOT
from app.review_lock import local_lock

VERSION = 1
DISPOSITIONS = {'verified_correlation', 'out_of_scope', 'unresolved'}
FIELDS = {'version', 'scope', 'event', 'disposition', 'reviewer', 'rationale', 'evidence', 'previous_id'}


def _boundary(name):
    """Offline interruption-test seam."""


def owner(runtime, root):
    return {'version': VERSION, 'runtime': rel(e._destination(runtime, root), root), 'root': '.'}


def directory(identity, root):
    return e._destination(Path(root) / 'output/feedback-reviews' / digest(identity)[:32], root)


def _head(records):
    return {'count': len(records), 'sha256': digest(records[-1]) if records else None}


def _check_assessed_history(identity, records, root):
    """An already assessed review prefix must not disappear or be replaced."""
    from app import coverage as c
    assessment_owner = c._owner(identity['runtime'], root)
    assessments = c._history(c._directory(assessment_owner, root), assessment_owner, root)
    for assessment in assessments:
        head = assessment['binding'].get('feedback_reviews')
        if head is not None:
            require(type(head['count']) is int and 0 <= head['count'] <= len(records)
                    and head == _head(records[:head['count']]), 'Assessed feedback history changed.')


def _validate(request):
    require(isinstance(request, dict) and set(request) == FIELDS and
            type(request['version']) is int and request['version'] == VERSION, 'Exact feedback review fields required.')
    require(request['disposition'] in DISPOSITIONS, 'Unsupported feedback disposition.')
    require(all(isinstance(request[k], str) and request[k].strip() and len(request[k]) <= 2000
                for k in ('reviewer', 'rationale')), 'Reviewer and rationale required.')
    require(isinstance(request['scope'], dict) and isinstance(request['event'], dict) and
            isinstance(request['evidence'], list) and 1 <= len(request['evidence']) <= 100,
            'Bound scope, event and supporting evidence required.')
    require(request['previous_id'] is None or isinstance(request['previous_id'], str) and
            len(request['previous_id']) == 64, 'Explicit predecessor required.')
    require(len(json.dumps(request).encode()) <= 65536, 'Bound feedback review size.')


def history(identity, root, repair=False):
    folder = directory(identity, root)
    if not folder.exists():
        _check_assessed_history(identity, [], root)
        return []
    for path in folder.rglob('*'): e._destination(path, root)
    require(json.loads((folder/'owner.json').read_bytes()) == identity, 'Feedback ownership mismatch.')
    records = []; latest = {}
    for number, path in enumerate(sorted(folder.glob('*.review.json')), 1):
        value = json.loads(path.read_bytes()); record = value['record']; request = record['request']
        _validate(request)
        event = request['event']['event_id']
        require(path.name == f'{number:06d}.review.json' and record['sequence'] == number
                and record['owner'] == identity and digest(record) == value['sha256']
                and record['previous_sha256'] == _head(records)['sha256']
                and record['request_key'] == digest(request)
                and request['previous_id'] == latest.get(event)
                and type(record['recorded_at_ns']) is int and record['recorded_at_ns'] > 0,
                'Feedback audit integrity failed.')
        records.append(record); latest[event] = digest(record)
    index = json.loads((folder/'index.json').read_bytes()) if (folder/'index.json').exists() else _head([])
    require(type(index['count']) is int and 0 <= index['count'] <= len(records)
            and index == _head(records[:index['count']]), 'Feedback publication mismatch.')
    _check_assessed_history(identity, records, root)
    if index['count'] != len(records):
        require(repair and index['count']+1 == len(records), 'Feedback publication incomplete.')
        write_json(folder/'index.json', _head(records))
    return records


def _scope(snapshot):
    # Review applicability binds immutable evidence and the classifier, not the
    # review head itself or an unrelated wording change in the coverage evaluator.
    binding = snapshot['binding']
    return {**{k: v for k, v in binding.items() if k not in
               {'evaluator_version', 'rules_sha256', 'feedback_reviews'}},
            'review_version': VERSION, 'classifier_version': CLASSIFICATION_VERSION}


def catalog(conn, snapshot):
    from app import schema as s
    from sqlalchemy import select
    scope = _scope(snapshot)
    original = {x['id'] for x in snapshot['original_events']}
    ambiguous = {x['provider_id'] for x in snapshot['events'] if x['classification'] == 'ambiguous'}
    for record in snapshot['records']:
        observation = record['observation']
        if observation.get('result', {}).get('classification') == 'ambiguous':
            ambiguous.add(observation['request']['args']['id'])
    control = dict(conn.execute(select(s.gmail_control)).mappings().one())
    attempts = {x['attempt_id']: dict(x) for x in conn.execute(select(s.gmail_attempts)).mappings()}
    evidence = [{'kind': 'receipt', 'sequence': x['sequence'], 'sha256': digest(x)} for x in snapshot['records']]
    evidence += [{'kind': 'attempt', 'attempt_id': key, 'sha256': digest(value)} for key, value in sorted(attempts.items())]
    events = []
    for event in sorted(snapshot['events'], key=lambda x: x['id']):
        resource = json.loads(event['resource_json'])
        ref = {'kind': 'mailbox_event', 'event_id': event['id'], 'sha256': digest(event)}
        evidence.append(ref)
        proof = None; problem = None
        try:
            raw, message = raw_message(resource)
            meta, kind, reason = _classification(conn, resource, raw, message)
            if meta is not None and kind in {'sent', 'reply', 'opt_out'}:
                proof = {'classification': kind, 'attempt_id': meta['attempt_id'],
                         'attempt_sha256': digest(attempts[meta['attempt_id']]),
                         'classifier_version': CLASSIFICATION_VERSION}
        except (ValueError, KeyError, TypeError, IndexError):
            problem = 'correlation_evidence_invalid'; kind = 'ambiguous'; reason = problem
        versions = [x for x in snapshot['events'] if x['provider_id'] == event['provider_id']]
        conflict = len(versions) != 1
        if conflict: proof = None
        events.append({'binding': {'event_id': event['id'], 'provider_id': event['provider_id'],
                       'event_sha256': digest(event), 'raw_sha256': event['content_sha256'],
                       'resource_sha256': digest(resource), 'retained': event['id'] in original},
                       'reference': ref, 'reviewable': event['provider_id'] in ambiguous,
                       'original_classification': event['classification'], 'correlation': proof,
                       'correlation_reason': reason, 'conflicting_evidence': conflict,
                       'correlation_error': problem})
    return {'scope': scope, 'events': events, 'evidence_catalog': evidence}


def _validate_current(request, view):
    _validate(request)
    require(request['scope'] == view['scope'], 'Stale or mismatched feedback scope.')
    event = next((x for x in view['events'] if x['binding'] == request['event']), None)
    require(event is not None and event['reviewable'], 'Feedback event binding mismatch or not ambiguous.')
    refs = request['evidence']; allowed = {digest(x) for x in view['evidence_catalog']}
    require(len({digest(x) for x in refs}) == len(refs) and all(digest(x) in allowed for x in refs)
            and event['reference'] in refs, 'Exact supporting evidence references required.')
    if request['disposition'] != 'unresolved':
        require(not event['conflicting_evidence'] and not event['correlation_error'], 'Conflicting evidence remains unresolved.')
    if request['disposition'] == 'verified_correlation':
        require(event['correlation'] is not None, 'Unique verified correlation required.')
        require(any(x['kind'] == 'attempt' and x['attempt_id'] == event['correlation']['attempt_id'] for x in refs),
                'Verified correlation must reference its attempt evidence.')
    elif request['disposition'] == 'out_of_scope':
        require(event['correlation'] is None, 'Verified outreach correlation cannot be dismissed as out of scope.')
    return event['correlation'] if request['disposition'] == 'verified_correlation' else None


def summarize(view, records):
    require(all(x['request']['scope']['runtime_revision'] <= view['scope']['runtime_revision'] for x in records),
            'Runtime regressed behind reviewed evidence.')
    latest = {}
    for record in records: latest[record['request']['event']['event_id']] = record
    counts = {'original_ambiguous_events': sum(x['reviewable'] for x in view['events']),
              'retained_ambiguous_events': sum(x['reviewable'] and x['binding']['retained'] for x in view['events']),
              'verified_correlation': 0, 'out_of_scope': 0, 'unresolved': 0, 'stale': 0, 'unreviewed': 0}
    effective = []
    for event in view['events']:
        if not event['reviewable']: continue
        record = latest.get(event['binding']['event_id'])
        if record is None:
            counts['unreviewed'] += 1; continue
        request = record['request']; current = request['scope'] == view['scope']
        if current:
            proof = _validate_current(request, view)
            require(record['correlation'] == proof, 'Reviewed correlation proof changed.')
            counts[request['disposition']] += 1
        else: counts['stale'] += 1
        effective.append({'event_id': event['binding']['event_id'], 'review_id': digest(record),
                          'disposition': request['disposition'], 'applicability': 'current' if current else 'stale',
                          'correlation': record['correlation'] if current else None})
    return {'summary': counts, 'effective': effective, 'audit': _head(records)}


def attach(conn, snapshot, root):
    """Read-only assessment integration; no publication repair or review writes."""
    identity = owner(snapshot['binding']['runtime'], root)
    records = history(identity, root)
    view = catalog(conn, snapshot)
    return {**summarize(view, records), 'records': records}


def _read(runtime, root):
    from app import coverage as c
    engine = local_readonly_engine('sqlite:///' + str(e._destination(runtime, root)))
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql('BEGIN')
            snapshot = c._snapshot(conn, runtime, root, include_feedback=False)
            c._audit(snapshot)
            return catalog(conn, snapshot)
    finally: engine.dispose()


def inspect_feedback(runtime, root=ROOT):
    root = Path(root).resolve(); view = _read(runtime, root)
    records = history(owner(runtime, root), root)
    return {**view, **summarize(view, records), 'reviews': records,
            'sendable': False, 'coverage_cleared': False}


def record(runtime, request, root=ROOT):
    r._dry(); root = Path(root).resolve(); identity = owner(runtime, root)
    folder = directory(identity, root)
    # Same runtime mutex as reconciliation, then a dedicated publication lock.
    runtime_lock = e._destination(e._destination(identity['runtime'], root).parent.parent / 'operation.lock', root)
    lock = e._destination(folder.parent, root) / ('.' + folder.name + '.lock')
    require(not lock.is_symlink() and not lock.is_junction() and
            (not lock.exists() or lock.is_file() and lock.stat().st_nlink == 1), 'Unsafe feedback lock.')
    with local_lock(runtime_lock, timeout=30), local_lock(lock, timeout=30):
        view = _read(runtime, root)
        proof = _validate_current(request, view)
        if not folder.exists():
            stage = e._destination(folder.parent / ('.' + folder.name + '.' + uuid.uuid4().hex + '.pending'), root)
            stage.mkdir(parents=True); write_json(stage/'owner.json', identity); os.rename(stage, folder)
        records = history(identity, root, repair=True)
        summarize(view, records)  # Validate current stored reviews before appending.
        prior = next((x for x in records if x['request_key'] == digest(request)), None)
        if prior: return {'review_id': digest(prior), 'reused': True, 'sendable': False, 'coverage_cleared': False}
        latest = next((x for x in reversed(records) if x['request']['event']['event_id'] == request['event']['event_id']), None)
        require(request['previous_id'] == (digest(latest) if latest else None), 'Feedback predecessor changed.')
        value = {'sequence': len(records)+1, 'owner': identity, 'previous_sha256': _head(records)['sha256'],
                 'request': request, 'request_key': digest(request), 'correlation': proof, 'recorded_at_ns': time.time_ns()}
        path = folder/f'{len(records)+1:06d}.review.json'
        require(not path.exists(), 'Feedback review must not be overwritten.')
        write_json(path, {'record': value, 'sha256': digest(value)})
        _boundary('before_feedback_publication')
        records.append(value); write_json(folder/'index.json', _head(records))
        return {'review_id': digest(value), 'reused': False, 'sendable': False, 'coverage_cleared': False}
