"""Bounded local simulation. No network transport, credentials or live authorization."""
import base64
import hashlib
import json
import os
from pathlib import Path
import time
import uuid

from sqlalchemy import func, inspect, select

from app.concepts import _hash, _json, _text, _uuid
from app.db import make_engine, migrate
from app.materialization import mime_bytes
from app.message_review import _locked_slot, _view, load_revisions
from app.outbox import reserve_attempt_on_connection, record_outcome_on_connection
from app.paths import ROOT
from app.raster import MAX_MESSAGE_BYTES
from app import schema as s

PROVIDER = 'simulated-v1'
LABEL = 'SIMULATION ONLY — NOT REAL DELIVERY'
SCENARIOS = {'accept', 'reject', 'timeout_accept', 'timeout_reject', 'timeout_unknown',
             'crash_after_reservation', 'crash_before_dispatch', 'crash_after_dispatch'}


class SimulationBlocked(ValueError):
    def __init__(self, reasons):
        self.reasons = reasons
        super().__init__('Simulation blocked: ' + ', '.join(reasons))


class SimulatedCrash(RuntimeError):
    """A deliberate process-loss fixture. The persisted attempt requires reconciliation."""


def labelled(**result):
    return {**result, 'simulation_only': True, 'label': LABEL, 'provider': PROVIDER,
            'real_emails_sent': 0, 'sendable': False, 'delivery_ready': False, 'send_mode': 'dry-run'}


def _control(conn, lock=True):
    if os.getenv('SEND_MODE', 'dry-run') != 'dry-run':
        raise ValueError('Simulation requires SEND_MODE=dry-run.')
    if not inspect(conn).has_table('simulation_control'):
        raise ValueError('Simulation schema missing; migrate only a new disposable sandbox.')
    query = select(s.simulation_control).where(s.simulation_control.c.id == 1)
    row = conn.execute(query.with_for_update() if lock else query).mappings().one_or_none()
    if row is None or row['label'] != LABEL:
        raise ValueError('An explicitly initialized empty simulation sandbox is required.')
    _uuid(row['sandbox_id'])
    return dict(row)


def _clock(conn, control):
    now = max(int(time.time()), control['last_observed_at'])
    conn.execute(s.simulation_control.update().where(s.simulation_control.c.id == 1).values(last_observed_at=now))
    return now


def initialize_simulation(engine, global_limit=10, window_seconds=3600, message_attempt_limit=2):
    if (type(global_limit) is not int or not 1 <= global_limit <= 1000
            or type(window_seconds) is not int or not 1 <= window_seconds <= 86400
            or type(message_attempt_limit) is not int or not 1 <= message_attempt_limit <= 5):
        raise ValueError('Invalid bounded simulation limits.')
    if os.getenv('SEND_MODE', 'dry-run') != 'dry-run':
        raise ValueError('Simulation requires SEND_MODE=dry-run.')
    with engine.begin() as conn:
        if not inspect(conn).has_table('simulation_control'):
            raise ValueError('Initialize only a disposable database with the current schema.')
        if conn.execute(select(s.simulation_control)).first():
            raise ValueError('Simulation already initialized; limits cannot be reset.')
        if any(conn.execute(select(func.count()).select_from(table)).scalar_one() for table in s.metadata.sorted_tables):
            raise ValueError('Simulation initialization refuses databases containing existing records.')
        now = int(time.time())
        identity = str(uuid.uuid4())
        conn.execute(s.simulation_control.insert().values(id=1, sandbox_id=identity, label=LABEL,
            global_limit=global_limit, window_seconds=window_seconds, message_attempt_limit=message_attempt_limit,
            paused=0, last_observed_at=now, created_at=now))
    return labelled(sandbox_id=identity, global_limit=global_limit, window_seconds=window_seconds)


def create_sandbox(global_limit=10, window_seconds=3600, message_attempt_limit=2, root=ROOT):
    directory = Path(root) / 'output/simulations' / str(uuid.uuid4())
    directory.mkdir(parents=True, exist_ok=False)
    path = directory / 'simulation.db'
    engine = make_engine('sqlite:///' + str(path.resolve()))
    try:
        migrate(engine)  # This path is newly created, never the working database.
        result = initialize_simulation(engine, global_limit, window_seconds, message_attempt_limit)
        return {**result, 'database': str(path.resolve())}
    finally:
        engine.dispose()


def open_sandbox(path, root=ROOT):
    path = Path(path).resolve()
    base = (Path(root) / 'output/simulations').resolve()
    if path.name != 'simulation.db' or path.parent.parent != base or not path.is_file():
        raise ValueError('Select an existing output/simulations/<uuid>/simulation.db; never the working DB.')
    _uuid(path.parent.name)
    engine = make_engine('sqlite:///' + str(path))
    try:
        with engine.connect() as conn:
            _control(conn, lock=False)
    except Exception:
        engine.dispose()
        raise
    return engine


def configure_campaign(engine, campaign, attempt_limit=10, status='active'):
    _text(campaign, 255)
    if status not in {'active', 'paused'} or type(attempt_limit) is not int or not 1 <= attempt_limit <= 1000:
        raise ValueError('Invalid simulation campaign status/limit.')
    with engine.begin() as conn:
        control = _control(conn)
        old = conn.execute(select(s.simulation_campaigns).where(s.simulation_campaigns.c.campaign == campaign)).mappings().one_or_none()
        if old:
            if old['attempt_limit'] != attempt_limit:
                raise ValueError('Simulation campaign limits are immutable; do not reset reservations.')
            conn.execute(s.simulation_campaigns.update().where(s.simulation_campaigns.c.campaign == campaign).values(status=status))
        else:
            conn.execute(s.simulation_campaigns.insert().values(campaign=campaign, status=status,
                attempt_limit=attempt_limit, created_at=_clock(conn, control)))
    return labelled(campaign=campaign, status=status, attempt_limit=attempt_limit)


def pause_simulation(engine, paused=True):
    if type(paused) is not bool:
        raise ValueError('Pause must be explicit boolean.')
    with engine.begin() as conn:
        _control(conn)
        conn.execute(s.simulation_control.update().where(s.simulation_control.c.id == 1).values(paused=int(paused)))
    return labelled(paused=paused)


def _meta(conn, attempt_id):
    meta = dict(conn.execute(select(s.simulation_attempts).where(
        s.simulation_attempts.c.attempt_id == attempt_id)).mappings().one())
    record, _ = _verify_meta(meta)
    original = conn.execute(select(s.attempts.c.outbox_id).where(s.attempts.c.id == attempt_id)).scalar_one()
    if record['outbox_id'] != original:
        raise ValueError('Simulation metadata belongs to another outbox slot.')
    return meta


def _verify_meta(meta):
    record = json.loads(meta['reservation_json'])
    if _hash(_json(record)) != meta['reservation_sha256']:
        raise ValueError('Simulation reservation integrity failed.')
    for key in ('attempt_id', 'request_id', 'revision_id', 'approval_id', 'mime_sha256', 'reserved_at', 'worker_token', 'provider_reference'):
        if record[key] != meta[key]:
            raise ValueError('Simulation reservation references disagree.')
    request_keys = ('outbox_id','revision_id','revision_sha256','mime_sha256','approval_id','scenario','retry_of')
    if _hash(_json({key:record[key] for key in request_keys})) != meta['request_hash']:
        raise ValueError('Simulation request fingerprint changed.')
    encoded = record['mime_base64']
    if not isinstance(encoded, str) or len(encoded) > (MAX_MESSAGE_BYTES + 2) // 3 * 4:
        raise ValueError('Simulation MIME snapshot exceeds its bound.')
    data = base64.b64decode(encoded, validate=True)
    if len(data) > MAX_MESSAGE_BYTES or hashlib.sha256(data).hexdigest() != meta['mime_sha256']:
        raise ValueError('Simulation MIME snapshot hash mismatch.')
    return record, data


def _receipt(meta):
    if meta['provider_receipt_json'] is None:
        if meta['receipt_sha256'] is not None:
            raise ValueError('Incomplete simulated provider receipt.')
        return None
    if meta['dispatch_started_at'] is None:
        raise ValueError('Provider receipt without a dispatch marker is inconsistent.')
    receipt = json.loads(meta['provider_receipt_json'])
    _, expected = _verify_meta(meta)
    if (_hash(_json(receipt)) != meta['receipt_sha256'] or receipt['provider'] != PROVIDER
            or receipt['attempt_id'] != meta['attempt_id'] or receipt['reference'] != meta['provider_reference']
            or receipt['mime_sha256'] != meta['mime_sha256']
            or base64.b64decode(receipt['received_mime_base64'], validate=True) != expected
            or receipt['result'] not in {'accepted', 'rejected', 'unknown'}):
        raise ValueError('Simulated provider receipt integrity failed.')
    return receipt


def _definite_failure(meta):
    receipt = _receipt(meta)
    reason = meta['finish_reason'] or ''
    if meta['finished_at'] is None:
        return False
    if receipt:
        return receipt['result'] == 'rejected' and reason in {
            'SIMULATED provider response: failed', 'SIMULATED reconciliation: rejected'}
    return reason.startswith('Not submitted:') or reason == 'SIMULATED reconciliation: not_submitted'


def _gate(conn, control, message, request, now, pending_attempt_id=None):
    reasons = []
    campaign = conn.execute(select(s.simulation_campaigns).where(
        s.simulation_campaigns.c.campaign == message['campaign'])).mappings().one_or_none()
    if control['paused']:
        reasons.append('simulation_paused')
    if campaign is None or campaign['status'] != 'active':
        reasons.append('campaign_not_active')
    prior = conn.execute(select(s.attempts).where(s.attempts.c.outbox_id == message['id']).order_by(
        s.attempts.c.attempt_number)).mappings().all()
    if pending_attempt_id:
        if now - request['reserved_at'] >= control['window_seconds']:
            reasons.append('quota_reservation_expired')
        if message['state'] != 'pending' or not prior or prior[-1]['id'] != pending_attempt_id or prior[-1]['state'] != 'pending':
            reasons.append('attempt_no_longer_dispatchable')
    else:
        if message['state'] not in {'held', 'draft', 'failed'}:
            reasons.append('message_already_in_delivery')
        if any(row['state'] in {'pending', 'unknown', 'accepted'} for row in prior):
            reasons.append('accepted_or_unresolved_attempt_reconcile_first')
        if prior and (prior[-1]['state'] != 'failed' or request['retry_of'] != prior[-1]['id']):
            reasons.append('explicit_retry_of_definite_failure_required')
        if not prior and request['retry_of'] is not None:
            reasons.append('retry_predecessor_missing')
        if len(prior) >= control['message_attempt_limit']:
            reasons.append('message_attempt_limit')
        for old in prior:
            meta = conn.execute(select(s.simulation_attempts).where(s.simulation_attempts.c.attempt_id == old['id'])).mappings().one_or_none()
            if meta is None or meta['mime_sha256'] != request['mime_sha256']:
                reasons.append('untraced_or_changed_prior_attempt')
            elif old['state'] == 'failed':
                try:
                    _verify_meta(meta)
                    if not _definite_failure(meta):
                        reasons.append('prior_attempt_requires_evidence_based_reconciliation')
                except (ValueError, KeyError, TypeError):
                    reasons.append('prior_simulation_evidence_integrity_failed')
    ledger = s.simulation_attempts.join(s.attempts, s.simulation_attempts.c.attempt_id == s.attempts.c.id).join(
        s.outbox, s.attempts.c.outbox_id == s.outbox.c.id)
    conflict = conn.execute(select(s.simulation_attempts.c.attempt_id).select_from(ledger).where(
        s.outbox.c.lead_id == message['lead_id'], s.simulation_attempts.c.conflict == 1)).first()
    if conflict:
        reasons.append('conflicting_provider_evidence_requires_review')
    try:
        history = load_revisions(conn, message, ROOT if request.get('_root') is None else request['_root'])
        current = history[-1]
        root = request.get('_root') or ROOT
        view = _view(conn, message, history, request['revision_id'], request['approval_id'], root,
                     check_attempt_history=False, ignored_attempt_id=pending_attempt_id)
        if not view['final_approval_usable']:
            reasons.extend(view['readiness']['local_blockers'] + view['final_review_blockers'])
        if (current['revision']['id'] != request['revision_id'] or current['revision']['revision_sha256'] != request['revision_sha256']
                or current['materialization']['final_message_sha256'] != request['mime_sha256']):
            reasons.append('exact_reviewed_revision_mismatch')
        data = mime_bytes(current['message'])
    except (ValueError, OSError, KeyError, TypeError):
        reasons.append('message_package_assets_or_review_integrity_failed')
        data = None
    recent = s.simulation_attempts.c.reserved_at > now - control['window_seconds']
    used = conn.execute(select(func.count()).select_from(s.simulation_attempts).where(recent)).scalar_one()
    campaign_used = conn.execute(select(func.count()).select_from(ledger).where(
        recent, s.outbox.c.campaign == message['campaign'])).scalar_one()
    offset = 0 if pending_attempt_id else 1
    if used + offset > control['global_limit'] or campaign and campaign_used + offset > campaign['attempt_limit']:
        reasons.append('shared_simulation_limit')
    if reasons:
        raise SimulationBlocked(list(dict.fromkeys(reasons)))
    return data, {'global_limit':control['global_limit'], 'window_seconds':control['window_seconds'],
                  'message_attempt_limit':control['message_attempt_limit'], 'campaign_limit':campaign['attempt_limit']}


def _reserve(engine, request, request_id, root):
    request_hash = _hash(_json(request))
    with engine.begin() as conn:
        control = _control(conn)
        existing = conn.execute(select(s.simulation_attempts).where(s.simulation_attempts.c.request_id == request_id)).mappings().one_or_none()
        if existing:
            if existing['request_hash'] != request_hash:
                raise SimulationBlocked(['request_id_reused_with_different_arguments'])
            _verify_meta(existing)
            return dict(existing), False
        message = _locked_slot(conn, request['outbox_id'])
        now = _clock(conn, control)
        data, limits = _gate(conn, control, message, {**request, '_root': root}, now)
        identity = reserve_attempt_on_connection(conn, message['id'], ('draft', 'held', 'failed'))
        token = str(uuid.uuid4())
        record = {**request, 'attempt_id':identity, 'request_id':request_id, 'reserved_at':now,
                  'worker_token':token, 'provider_reference':'sim-' + identity,
                  'recipient':message['recipient'], 'lead_id':message['lead_id'],
                  'campaign':message['campaign'], 'step':message['step'],
                  'limits':limits, 'mime_base64':base64.b64encode(data).decode('ascii')}
        conn.execute(s.simulation_attempts.insert().values(attempt_id=identity, request_id=request_id,
            request_hash=request_hash, revision_id=request['revision_id'], approval_id=request['approval_id'],
            mime_sha256=request['mime_sha256'], reserved_at=now, worker_token=token,
            provider_reference=record['provider_reference'], reservation_json=_json(record),
            reservation_sha256=_hash(_json(record)), conflict=0))
        return _meta(conn, identity), True


def _finish(conn, meta, state, reason):
    attempt = conn.execute(select(s.attempts).where(s.attempts.c.id == meta['attempt_id'])).mappings().one()
    if attempt['state'] in {'accepted', 'failed'}:
        return  # Never downgrade a terminal fact because a timeout arrived later.
    record_outcome_on_connection(conn, meta['attempt_id'], state, meta['provider_reference'])
    conn.execute(s.simulation_attempts.update().where(s.simulation_attempts.c.attempt_id == meta['attempt_id']).values(
        finished_at=max(int(time.time()), meta['reserved_at'], meta['dispatch_started_at'] or 0), finish_reason=reason))


def _submit(conn, meta, data, now):
    """The only transport: a durable local receipt of the exact bytes. No network API."""
    record, expected = _verify_meta(meta)
    if data != expected or meta['provider_receipt_json'] is not None:
        raise ValueError('Simulated transport refuses differing bytes or duplicate dispatch.')
    scenario = record['scenario']
    result = 'rejected' if scenario in {'reject', 'timeout_reject'} else 'unknown' if scenario == 'timeout_unknown' else 'accepted'
    receipt = {'provider':PROVIDER, 'simulation_only':True, 'attempt_id':meta['attempt_id'],
        'reference':meta['provider_reference'], 'received_at':now, 'mime_sha256':meta['mime_sha256'],
        'received_mime_base64':base64.b64encode(data).decode('ascii'), 'result':result}
    conn.execute(s.simulation_attempts.update().where(s.simulation_attempts.c.attempt_id == meta['attempt_id']).values(
        provider_receipt_json=_json(receipt), receipt_sha256=_hash(_json(receipt))))
    return result


def _dispatch_reserved(engine, identity, token, root):
    # Persist a marker before entering the provider boundary; a lost worker is not resumed blindly.
    with engine.begin() as conn:
        control = _control(conn)
        meta = _meta(conn, identity); record, _ = _verify_meta(meta)
        message = _locked_slot(conn, record['outbox_id'])
        if meta['worker_token'] != token or meta['dispatch_started_at'] is not None:
            raise SimulationBlocked(['attempt_already_claimed'])
        now = _clock(conn, control)
        try:
            _, limits = _gate(conn, control, message, {**record, '_root':root}, now, identity)
            if limits != record['limits']:
                raise SimulationBlocked(['reserved_limits_changed'])
        except SimulationBlocked as exc:
            if meta['provider_receipt_json'] is not None:
                _finish(conn, meta, 'unknown', 'Existing provider evidence requires reconciliation.')
            else:
                _finish(conn, meta, 'failed', 'Not submitted: ' + ','.join(exc.reasons))
            return
        conn.execute(s.simulation_attempts.update().where(s.simulation_attempts.c.attempt_id == identity).values(dispatch_started_at=now))
    if record['scenario'] == 'crash_before_dispatch':
        raise SimulatedCrash('SIMULATION ONLY: crash after dispatch marker, before provider receipt.')
    # Final recheck and local dispatch share DB locks. Filesystem approval writers remain a documented race boundary.
    with engine.begin() as conn:
        control = _control(conn); meta = _meta(conn, identity); record, _ = _verify_meta(meta)
        message = _locked_slot(conn, record['outbox_id']); now = _clock(conn, control)
        try:
            data, limits = _gate(conn, control, message, {**record, '_root':root}, now, identity)
            if meta['worker_token'] != token or meta['provider_receipt_json'] is not None or limits != record['limits']:
                raise SimulationBlocked(['attempt_or_limits_changed'])
        except SimulationBlocked as exc:
            if meta['provider_receipt_json'] is not None:
                _finish(conn, meta, 'unknown', 'Existing provider evidence requires reconciliation.')
            else:
                _finish(conn, meta, 'failed', 'Not submitted: ' + ','.join(exc.reasons))
            return
        result = _submit(conn, meta, data, now)
    if record['scenario'] == 'crash_after_dispatch':
        raise SimulatedCrash('SIMULATION ONLY: provider receipt persisted; local outcome was not recorded.')
    with engine.begin() as conn:
        _control(conn); meta = _meta(conn, identity); _locked_slot(conn, record['outbox_id'])
        _receipt(meta)
        state = 'unknown' if record['scenario'].startswith('timeout_') else 'failed' if result == 'rejected' else 'accepted'
        _finish(conn, meta, state, 'SIMULATED provider response: ' + state)


def simulate_dispatch(engine, outbox_id, revision_id, revision_sha256, mime_sha256, approval_id,
                      request_id, scenario='accept', retry_of=None, root=ROOT):
    for value in [outbox_id, revision_id, approval_id, request_id] + ([retry_of] if retry_of else []):
        _uuid(value)
    if scenario not in SCENARIOS:
        raise ValueError('Choose a supported simulated scenario; no live adapter exists.')
    request = dict(outbox_id=outbox_id, revision_id=revision_id, revision_sha256=revision_sha256,
                   mime_sha256=mime_sha256, approval_id=approval_id, scenario=scenario, retry_of=retry_of)
    try:
        meta, created = _reserve(engine, request, request_id, root)
        if created:
            if scenario == 'crash_after_reservation':
                raise SimulatedCrash('SIMULATION ONLY: durable pending reservation; no dispatch marker.')
            try:
                _dispatch_reserved(engine, meta['attempt_id'], meta['worker_token'], root)
            except SimulatedCrash:
                raise
            except Exception:
                with engine.begin() as conn:
                    _control(conn); current = _meta(conn, meta['attempt_id']); _locked_slot(conn, outbox_id)
                    _finish(conn, current, 'unknown', 'SIMULATED dispatch error; explicit reconciliation required.')
                raise
        return attempt_status(engine, meta['attempt_id'], created=created)
    except SimulationBlocked as exc:
        return labelled(state='blocked', blockers=exc.reasons, created=False)


def attempt_status(engine, attempt_id, created=False):
    with engine.connect() as conn:
        _control(conn, lock=False); meta = _meta(conn, attempt_id); record, _ = _verify_meta(meta)
        receipt = _receipt(meta)
        attempt = conn.execute(select(s.attempts).where(s.attempts.c.id == attempt_id)).mappings().one()
        events = conn.execute(select(s.simulation_events.c.kind, s.simulation_events.c.id).where(
            s.simulation_events.c.matched_attempt_id == attempt_id, s.simulation_events.c.status == 'matched')).all()
    return labelled(attempt_id=attempt_id, outbox_id=attempt['outbox_id'], revision_id=meta['revision_id'],
        final_approval_id=meta['approval_id'], mime_sha256=meta['mime_sha256'], state=attempt['state'], created=created,
        reserved_at=meta['reserved_at'], dispatch_started_at=meta['dispatch_started_at'], finished_at=meta['finished_at'],
        finish_reason=meta['finish_reason'], provider_reference=meta['provider_reference'],
        simulated_provider_result=receipt['result'] if receipt else 'no_receipt', evidence_conflict=bool(meta['conflict']),
        simulated_outcomes={kind:any(event[0] == kind for event in events) for kind in ('delivered','bounce','complaint','reply','opt_out')})
