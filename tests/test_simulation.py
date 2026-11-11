import base64
from concurrent.futures import ThreadPoolExecutor
import copy
import json
from pathlib import Path
from threading import Barrier
import time
import uuid

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import event, func, inspect, select, text
from typer.testing import CliRunner

from app import concepts, materialization as m, schema as s, simulation as sim
from app import simulation_events as ev
from app.capture import enqueue_captures, publish_capture
from app.cli import app
from app.db import make_engine
from app.importer import import_csv
from app.jobs import claim
from app.outbox import reserve_attempt, save_draft
from app.policy import record_eligibility, suppress
from app.reports import status, make_report
from test_capture import fake_result, request_for
from test_concepts import concept, pilot, snapshot
from test_materialization import approved_package, configured
from test_message_review import draft, decide, hashes
from test_visual_email import fonts, visual_config, visual_draft


@pytest.fixture(autouse=True)
def sandbox(db):
    sim.initialize_simulation(db)
    sim.configure_campaign(db, 'offline-preview')


@pytest.fixture
def approved(db, draft, tmp_path):
    return decide(db, draft, tmp_path)


def dispatch(db, approved, root, scenario='accept', retry_of=None, request_id=None, **changes):
    request = dict(outbox_id=approved['outbox_id'], revision_id=approved['revision_id'],
        revision_sha256=approved['revision_sha256'], mime_sha256=approved['final_message_sha256'],
        approval_id=approved['review_record']['id'], request_id=request_id or str(uuid.uuid4()), scenario=scenario, retry_of=retry_of)
    return sim.simulate_dispatch(db, **{**request, **changes}, root=root)


def packet(result, kind, event_id=None, observed_at=None, **extra):
    return {'provider':sim.PROVIDER, 'event_id':event_id or str(uuid.uuid4()), 'kind':kind,
        'observed_at':int(time.time()) if observed_at is None else observed_at,
        'attempt_id':result['attempt_id'], 'provider_reference':result['provider_reference'],
        'revision_id':result['revision_id'], 'message_sha256':result['mime_sha256'], **extra}


def last_attempt(db):
    with db.connect() as conn:
        return conn.execute(select(s.simulation_attempts.c.attempt_id)).scalar_one()


def second_business(db, spec, root, campaign='offline-preview'):
    job = claim(db, stage='website_capture')
    request = request_for(db, job)
    result = fake_result(request['website_url'])
    for page in result['pages']:
        page['visible_text'] = 'We supply commercial refrigeration and cooking equipment.'
    identity = publish_capture(db, job, request, result, {}, root/'output/captures')
    with db.connect() as conn:
        page = conn.execute(select(s.evidence).where(s.evidence.c.capture_id == identity)).mappings().first()
        lead = conn.execute(select(s.leads).where(s.leads.c.id == job['lead_id'])).mappings().one()
    newer = copy.deepcopy(spec); newer['lead_id'] = lead['id']
    for category in newer['proposal']['categories']:
        category['evidence_id'] = page['id']
    package = concepts.generate_preview(db, newer, root)
    reviewed = concepts.record_review(package['package_id'], 'approved', 'Synthetic package reviewer',
        'Synthetic second business', package['manifest_sha256'], root)
    record_eligibility(db, lead['email'], 'eligible', 'Synthetic decision', 'Synthetic evidence', 'Fixture reviewer')
    return package, reviewed['reviews'][-1]['review_id']


def test_exact_visual_message_accepted_then_delivered(db, visual_draft, tmp_path):
    approved = decide(db, visual_draft, tmp_path)
    exported = Path(m.export_draft(db, approved['outbox_id'], tmp_path))
    result = dispatch(db, approved, tmp_path)
    assert result['state'] == 'accepted' and not result['simulated_outcomes']['delivered']
    with db.connect() as conn:
        meta = sim._meta(conn, result['attempt_id']); receipt = sim._receipt(meta)
        attempt = conn.execute(select(s.attempts)).mappings().one()
    assert base64.b64decode(receipt['received_mime_base64']) == (exported/'message.eml').read_bytes()
    assert meta['revision_id'] == approved['revision_id'] and meta['mime_sha256'] == approved['final_message_sha256']
    assert attempt['state'] == 'accepted' and attempt['provider_reference'].startswith('sim-')
    payload = packet(result, 'delivered')
    first = ev.ingest_event(db, payload); duplicate = ev.ingest_event(db, payload)
    assert first['status'] == 'matched' and duplicate['duplicate']
    final = sim.attempt_status(db, result['attempt_id'])
    assert final['state'] == 'accepted' and final['simulated_outcomes']['delivered']
    report = ev.simulation_status(db)
    assert report['simulated_metrics']['delivered'] == 1 and report['simulated_metrics']['accepted_attempts'] == 1
    assert report['simulation_only'] and report['real_delivery_metrics'].startswith('unavailable')
    for row in (result, first, duplicate, final, report):
        assert row['real_emails_sent'] == 0 and not row['sendable'] and not row['delivery_ready']
    assert status(db)['simulation_only']
    output = Path(make_report(db, tmp_path/'simulation-report.html'))
    assert 'SIMULATION ONLY' in output.read_text()


@pytest.mark.parametrize('mutation', ['final_revoked','package_revoked','suppressed','eligibility','evidence',
    'projection','wrong_revision','wrong_mime','wrong_approval','campaign_paused','global_paused','unknown_campaign'])
def test_gates_block_before_any_attempt_or_quota_reservation(db, approved, approved_package, concept, tmp_path, mutation):
    changes = {}
    if mutation == 'final_revoked':
        decide(db, approved, tmp_path, 'revoked', approved['review_record']['id'])
    elif mutation == 'package_revoked':
        package = approved_package[0]
        concepts.record_review(package['package_id'], 'rejected', 'Synthetic reviewer', 'Synthetic revocation', package['manifest_sha256'], tmp_path)
    elif mutation == 'suppressed':
        suppress(db, approved_package[1]['email'], 'Synthetic opt-out')
    elif mutation == 'eligibility':
        record_eligibility(db, approved_package[1]['email'], 'held', 'Synthetic hold', 'Synthetic reason', 'Reviewer')
    elif mutation == 'evidence':
        (tmp_path / concept[1]['text_path']).write_text('Synthetic alteration')
    elif mutation in {'projection','unknown_campaign'}:
        with db.begin() as conn:
            conn.execute(s.outbox.update().where(s.outbox.c.id == approved['outbox_id']).values(
                **({'subject':'Altered'} if mutation == 'projection' else {'campaign':'unconfigured'})))
    elif mutation == 'wrong_revision':
        changes['revision_id'] = str(uuid.uuid4())
    elif mutation == 'wrong_mime':
        changes['mime_sha256'] = '0'*64
    elif mutation == 'wrong_approval':
        changes['approval_id'] = str(uuid.uuid4())
    elif mutation == 'campaign_paused':
        sim.configure_campaign(db, 'offline-preview', status='paused')
    else:
        sim.pause_simulation(db)
    result = dispatch(db, approved, tmp_path, **changes)
    assert result['state'] == 'blocked' and result['blockers']
    with db.connect() as conn:
        assert conn.execute(select(func.count()).select_from(s.attempts)).scalar_one() == 0
        assert conn.execute(select(func.count()).select_from(s.simulation_attempts)).scalar_one() == 0


def test_missing_visual_asset_blocks_dispatch(db, visual_draft, visual_config, tmp_path):
    approved = decide(db, visual_draft, tmp_path)
    (Path(visual_config[1]['directory'])/'mobile.png').unlink()
    assert dispatch(db, approved, tmp_path)['state'] == 'blocked'


@pytest.mark.parametrize('same_request', [True, False])
def test_concurrent_dispatch_creates_one_attempt_and_one_receipt(db, approved, tmp_path, same_request):
    gate = Barrier(2); request = str(uuid.uuid4())
    def action(_):
        gate.wait(timeout=10)
        return dispatch(db, approved, tmp_path, request_id=request if same_request else None)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(action, range(2)))
    assert sum(result.get('created',False) for result in results) == 1
    with db.connect() as conn:
        assert conn.execute(select(s.attempts)).mappings().one()['state'] == 'accepted'
        assert conn.execute(select(s.simulation_attempts)).mappings().one()['provider_receipt_json']
    reused = dispatch(db, approved, tmp_path, request_id=request) if same_request else dispatch(db, approved, tmp_path)
    assert not reused['created']


@pytest.mark.parametrize('scope', ['global','campaign'])
def test_shared_limits_serialize_different_messages_and_workers(db, approved, concept, configured, tmp_path, scope):
    campaign = 'another-campaign' if scope == 'global' else 'offline-preview'
    if scope == 'global':
        sim.configure_campaign(db, campaign)
    package, approval = second_business(db, concept[0], tmp_path, campaign)
    created = m.materialize_email(db, package['package_id'], approval, configured, campaign=campaign, root=tmp_path)
    other = decide(db, m.draft_readiness(db, created['outbox_id'], tmp_path), tmp_path)
    with db.begin() as conn:
        if scope == 'global':
            conn.execute(s.simulation_control.update().values(global_limit=1))
        else:
            conn.execute(s.simulation_campaigns.update().where(s.simulation_campaigns.c.campaign == campaign).values(attempt_limit=1))
    gate = Barrier(2)
    def action(view):
        gate.wait(timeout=10)
        return dispatch(db, view, tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(action, [approved, other]))
    assert sum(result.get('created',False) for result in results) == 1
    assert any('shared_simulation_limit' in result.get('blockers',[]) for result in results)


@pytest.mark.parametrize('change', ['suppression','revocation','pause'])
def test_mutable_blockers_are_rechecked_after_reservation(db, approved, approved_package, tmp_path, monkeypatch, change):
    original = sim._dispatch_reserved
    def mutate(engine, identity, token, root):
        if change == 'suppression':
            suppress(db, approved_package[1]['email'], 'Synthetic late stop')
        elif change == 'revocation':
            decide(db, approved, tmp_path, 'revoked', approved['review_record']['id'])
        else:
            sim.pause_simulation(db)
        return original(engine, identity, token, root)
    monkeypatch.setattr(sim, '_dispatch_reserved', mutate)
    result = dispatch(db, approved, tmp_path)
    assert result['state'] == 'failed' and result['simulated_provider_result'] == 'no_receipt'
    assert result['finish_reason'].startswith('Not submitted:')
    with db.connect() as conn:
        assert conn.execute(select(func.count()).select_from(s.simulation_attempts)).scalar_one() == 1


@pytest.mark.parametrize('scenario,decision,state', [('timeout_accept','accepted','accepted'),
    ('timeout_reject','rejected','failed'), ('timeout_unknown','unknown','unknown')])
def test_unknown_never_retries_without_evidence_and_explicit_reconciliation(db, approved, tmp_path, scenario, decision, state):
    first = dispatch(db, approved, tmp_path, scenario)
    assert first['state'] == 'unknown'
    assert dispatch(db, approved, tmp_path, retry_of=first['attempt_id'])['state'] == 'blocked'
    reconciled = ev.reconcile_attempt(db, first['attempt_id'], 'Synthetic reviewer', 'Inspect simulated provider evidence')
    assert reconciled['state'] == state and reconciled['reconciliation'] == decision
    duplicate = ev.reconcile_attempt(db, first['attempt_id'], 'Synthetic reviewer', 'Inspect simulated provider evidence')
    assert not duplicate['reconciliation_created']
    if state == 'failed':
        assert dispatch(db, approved, tmp_path)['state'] == 'blocked'  # Retry must name its definite predecessor.
        second = dispatch(db, approved, tmp_path, retry_of=first['attempt_id'])
        assert second['state'] == 'accepted' and second['attempt_id'] != first['attempt_id']
    else:
        assert dispatch(db, approved, tmp_path, retry_of=first['attempt_id'])['state'] == 'blocked'


@pytest.mark.parametrize('scenario,decision', [('crash_after_reservation','not_submitted'),
    ('crash_before_dispatch','unknown'), ('crash_after_dispatch','accepted')])
def test_crashes_preserve_pending_and_reconcile_from_supported_evidence(db, approved, tmp_path, scenario, decision):
    request_id = str(uuid.uuid4())
    with pytest.raises(sim.SimulatedCrash):
        dispatch(db, approved, tmp_path, scenario, request_id=request_id)
    identity = last_attempt(db)
    assert sim.attempt_status(db, identity)['state'] == 'pending'
    assert not dispatch(db, approved, tmp_path, scenario, request_id=request_id)['created']
    assert dispatch(db, approved, tmp_path)['state'] == 'blocked'
    result = ev.reconcile_attempt(db, identity, 'Synthetic reviewer', 'Crash evidence inspection')
    assert result['reconciliation'] == decision
    if decision == 'not_submitted':
        assert dispatch(db, approved, tmp_path, retry_of=identity)['state'] == 'accepted'


def test_reconciled_reservation_fences_a_stale_worker(db, approved, tmp_path, monkeypatch):
    original = sim._dispatch_reserved
    def reconciled_first(engine, identity, token, root):
        ev.reconcile_attempt(engine, identity, 'Synthetic reviewer', 'Fence a never-started worker')
        return original(engine, identity, token, root)
    monkeypatch.setattr(sim, '_dispatch_reserved', reconciled_first)
    result = dispatch(db, approved, tmp_path)
    assert result['state'] == 'failed' and result['simulated_provider_result'] == 'no_receipt'


def test_reservation_failure_rolls_back_both_metadata_and_existing_ledger(db, approved, tmp_path):
    before = snapshot(db)
    def fail(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith('INSERT INTO simulation_attempts'):
            raise RuntimeError('Synthetic reservation crash')
    event.listen(db, 'before_cursor_execute', fail)
    try:
        with pytest.raises(RuntimeError, match='Synthetic'):
            dispatch(db, approved, tmp_path)
    finally:
        event.remove(db, 'before_cursor_execute', fail)
    assert snapshot(db) == before


def test_event_order_duplicates_and_terminal_conflicts_preserve_facts(db, approved, tmp_path):
    result = dispatch(db, approved, tmp_path, 'timeout_accept')
    delivered = packet(result, 'delivered', observed_at=20)
    assert ev.ingest_event(db, delivered)['status'] == 'matched'
    ev.ingest_event(db, packet(result, 'accepted', observed_at=10))
    ev.ingest_event(db, packet(result, 'bounce', observed_at=30))
    assert ev.ingest_event(db, delivered)['duplicate']
    final = sim.attempt_status(db, result['attempt_id'])
    assert final['state'] == 'accepted' and final['simulated_outcomes']['delivered'] and final['simulated_outcomes']['bounce']
    assert dispatch(db, approved, tmp_path)['state'] == 'blocked'


@pytest.mark.parametrize('kind', ['reply','opt_out','complaint'])
def test_contact_stops_survive_reimport_and_later_steps_or_campaigns(db, approved, approved_package, configured, pilot, tmp_path, kind):
    package, lead = approved_package
    result = dispatch(db, approved, tmp_path)
    sim.configure_campaign(db, 'future-campaign')
    step = m.materialize_email(db, package['package_id'], package['approval_id'], configured, step=1, root=tmp_path)
    future = decide(db, m.draft_readiness(db, step['outbox_id'], tmp_path), tmp_path)
    payload = packet(result, kind)
    gate = Barrier(2)
    def action(_):
        gate.wait(timeout=10)
        return ev.ingest_event(db, payload)
    with ThreadPoolExecutor(max_workers=2) as pool:
        events = list(pool.map(action, range(2)))
    assert sum(not row['duplicate'] for row in events) == 1
    import_csv(db, pilot)
    record_eligibility(db, lead['email'], 'eligible', 'Synthetic reassessment', 'Synthetic only', 'Fixture reviewer')
    assert dispatch(db, future, tmp_path)['state'] == 'blocked'
    another = m.materialize_email(db, package['package_id'], package['approval_id'], configured, campaign='future-campaign', root=tmp_path)
    assert another['state'] == 'blocked'
    with db.connect() as conn:
        count = conn.execute(select(func.count()).select_from(s.simulation_contact_holds if kind == 'reply' else s.suppressions)).scalar_one()
    assert count == 1


def test_unmatched_event_rematch_and_event_id_collision_are_auditable(db, approved, tmp_path, monkeypatch):
    original = sim._dispatch_reserved; early = []
    def event_before_dispatch(engine, identity, token, root):
        pending = sim.attempt_status(engine, identity)
        early.append(ev.ingest_event(engine, packet(pending, 'delivered', event_id='synthetic-early')))
        return original(engine, identity, token, root)
    monkeypatch.setattr(sim, '_dispatch_reserved', event_before_dispatch)
    result = dispatch(db, approved, tmp_path)
    assert early[0]['status'] == 'unmatched'
    matched = ev.rematch_event(db, early[0]['event_record_id'])
    assert matched['status'] == 'matched'
    collision = packet(result, 'reply', event_id='synthetic-early')
    conflicted = ev.ingest_event(db, collision)
    assert conflicted['status'] == 'conflict' and ev.ingest_event(db, collision)['duplicate']
    assert sim.attempt_status(db, result['attempt_id'])['evidence_conflict']
    with db.connect() as conn:
        assert conn.execute(select(func.count()).select_from(s.simulation_events)).scalar_one() == 2


@pytest.mark.parametrize('mismatch', ['unknown','recipient','mime','reference'])
def test_wrong_correlation_stays_unmatched_and_never_suppresses(db, approved, tmp_path, mismatch):
    result = dispatch(db, approved, tmp_path)
    payload = packet(result, 'opt_out')
    if mismatch == 'unknown':payload['attempt_id'] = str(uuid.uuid4())
    elif mismatch == 'recipient':payload['recipient'] = 'another@synthetic.example.com'
    elif mismatch == 'mime':payload['message_sha256'] = '0'*64
    else:payload['provider_reference'] = 'sim-other'
    report = ev.ingest_event(db, payload)
    assert report['status'] == 'unmatched'
    with db.connect() as conn:
        assert conn.execute(select(func.count()).select_from(s.suppressions)).scalar_one() == 0


def test_contradictory_positive_event_cannot_overwrite_definite_failure(db, approved, tmp_path):
    result = dispatch(db, approved, tmp_path, 'reject')
    event_result = ev.ingest_event(db, packet(result, 'accepted'))
    assert event_result['status'] == 'conflict'
    final = sim.attempt_status(db, result['attempt_id'])
    assert final['state'] == 'failed' and final['evidence_conflict']
    assert dispatch(db, approved, tmp_path, retry_of=result['attempt_id'])['state'] == 'blocked'


def test_limit_configuration_cannot_reset_history_or_reservations(db, approved, tmp_path):
    first = dispatch(db, approved, tmp_path, 'reject')
    with pytest.raises(ValueError, match='already initialized'):
        sim.initialize_simulation(db)
    with pytest.raises(ValueError, match='immutable'):
        sim.configure_campaign(db, 'offline-preview', attempt_limit=100)
    with db.begin() as conn:
        conn.execute(s.simulation_control.update().values(global_limit=1))
    assert dispatch(db, approved, tmp_path, retry_of=first['attempt_id'])['state'] == 'blocked'


def test_unknown_cannot_be_retried_by_accidentally_resetting_ledger_rows(db, approved, tmp_path):
    first = dispatch(db, approved, tmp_path, 'timeout_reject')
    with db.begin() as conn:
        conn.execute(s.attempts.update().where(s.attempts.c.id == first['attempt_id']).values(state='failed'))
        conn.execute(s.outbox.update().where(s.outbox.c.id == approved['outbox_id']).values(state='failed'))
    result = dispatch(db, approved, tmp_path, retry_of=first['attempt_id'])
    assert result['state'] == 'blocked' and 'prior_attempt_requires_evidence_based_reconciliation' in result['blockers']


def test_expired_reservation_is_not_dispatched_in_an_uncharged_new_window(db, approved, tmp_path, monkeypatch):
    original = sim._dispatch_reserved
    def expired(engine, identity, token, root):
        with engine.connect() as conn:
            reserved = sim._meta(conn, identity)['reserved_at']
        monkeypatch.setattr(sim.time, 'time', lambda: reserved + 3601)
        return original(engine, identity, token, root)
    monkeypatch.setattr(sim, '_dispatch_reserved', expired)
    result = dispatch(db, approved, tmp_path)
    assert result['state'] == 'failed' and result['simulated_provider_result'] == 'no_receipt'
    assert 'quota_reservation_expired' in result['finish_reason']


def test_message_attempt_cap_and_reservation_integrity(db, approved, tmp_path):
    first = dispatch(db, approved, tmp_path, 'reject')
    second = dispatch(db, approved, tmp_path, 'reject', retry_of=first['attempt_id'])
    third = dispatch(db, approved, tmp_path, retry_of=second['attempt_id'])
    assert third['state'] == 'blocked' and 'message_attempt_limit' in third['blockers']
    with db.begin() as conn:
        conn.execute(s.simulation_attempts.update().where(s.simulation_attempts.c.attempt_id == second['attempt_id']).values(reservation_json='{}'))
    with pytest.raises(ValueError, match='integrity'):
        sim.attempt_status(db, second['attempt_id'])


def test_complete_synthetic_simulated_delivery_demonstration(db, visual_draft, visual_config, approved_package,
                                                           concept, configured, pilot, tmp_path):
    package = approved_package[0]
    approved = decide(db, visual_draft, tmp_path)
    export = Path(m.export_draft(db, approved['outbox_id'], tmp_path))
    accepted = dispatch(db, approved, tmp_path)
    ev.ingest_event(db, packet(accepted, 'delivered', event_id='demo-delivered'))
    delivered = sim.attempt_status(db, accepted['attempt_id'])
    spare = m.materialize_email(db, package['package_id'], package['approval_id'], visual_config[0], step=1, root=tmp_path)
    spare_approval = decide(db, m.draft_readiness(db, spare['outbox_id'], tmp_path), tmp_path)
    decide(db, spare_approval, tmp_path, 'revoked', spare_approval['review_record']['id'])
    revoked_block = dispatch(db, spare_approval, tmp_path)
    assert revoked_block['state'] == 'blocked'
    second_package, second_review = second_business(db, concept[0], tmp_path)
    second = m.materialize_email(db, second_package['package_id'], second_review, configured, root=tmp_path)
    concurrent_approval = decide(db, m.draft_readiness(db, second['outbox_id'], tmp_path), tmp_path)
    barrier = Barrier(2)
    def worker(_):
        barrier.wait(timeout=10)
        return dispatch(db, concurrent_approval, tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        concurrent = list(pool.map(worker, range(2)))
    assert sum(result.get('created',False) for result in concurrent) == 1
    third_package, third_review = second_business(db, concept[0], tmp_path)
    third = m.materialize_email(db, third_package['package_id'], third_review, configured, root=tmp_path)
    third_approval = decide(db, m.draft_readiness(db, third['outbox_id'], tmp_path), tmp_path)
    unknown = dispatch(db, third_approval, tmp_path, 'timeout_reject')
    unknown_block = dispatch(db, third_approval, tmp_path, retry_of=unknown['attempt_id'])
    assert unknown_block['state'] == 'blocked'
    reconciliation = ev.reconcile_attempt(db, unknown['attempt_id'], 'Synthetic reviewer', 'Demonstration receipt proves rejection')
    retried = dispatch(db, third_approval, tmp_path, retry_of=unknown['attempt_id'])
    assert retried['state'] == 'accepted'
    followup = m.materialize_email(db, package['package_id'], package['approval_id'], visual_config[0], step=2, root=tmp_path)
    followup_approval = decide(db, m.draft_readiness(db, followup['outbox_id'], tmp_path), tmp_path)
    sim.configure_campaign(db, 'synthetic-later')
    later = m.materialize_email(db, package['package_id'], package['approval_id'], visual_config[0], campaign='synthetic-later', root=tmp_path)
    later_approval = decide(db, m.draft_readiness(db, later['outbox_id'], tmp_path), tmp_path)
    ev.ingest_event(db, packet(accepted, 'reply', event_id='demo-reply'))
    reply_block = dispatch(db, followup_approval, tmp_path)
    assert 'reply_hold' in reply_block['blockers']
    ev.ingest_event(db, packet(accepted, 'opt_out', event_id='demo-opt-out'))
    import_csv(db, pilot)
    optout_block = dispatch(db, later_approval, tmp_path)
    assert 'suppressed' in optout_block['blockers']
    report = sim.labelled(approved_visual=approved['final_message_sha256'], accepted=accepted, delivered=delivered,
        revoked_approval_block=revoked_block, concurrent_dispatch=concurrent, unknown=unknown,
        unknown_retry_block=unknown_block, reconciliation=reconciliation, explicit_retry=retried,
        reply_stops_next_step=reply_block, optout_survives_reimport_and_stops_campaign=optout_block,
        final_status=ev.simulation_status(db), reviewed_eml=str(export/'message.eml'))
    (tmp_path/'SIMULATED-delivery-demonstration.json').write_text(json.dumps(report,indent=2))
    with db.connect() as conn:
        receipt = sim._receipt(sim._meta(conn,accepted['attempt_id']))
    (tmp_path/'SIMULATED-provider-received.eml').write_bytes(base64.b64decode(receipt['received_mime_base64']))
    assert (tmp_path/'SIMULATED-provider-received.eml').read_bytes() == (export/'message.eml').read_bytes()


def test_simulation_cli_requires_explicit_new_sandbox_and_never_uses_env_db(tmp_path, monkeypatch):
    monkeypatch.setenv('SEND_MODE','dry-run'); monkeypatch.setenv('DATABASE_URL','sqlite:///never-open-this.db')
    create, open_db = sim.create_sandbox, sim.open_sandbox
    monkeypatch.setattr(sim, 'create_sandbox', lambda *args: create(*args, root=tmp_path))
    monkeypatch.setattr(sim, 'open_sandbox', lambda path: open_db(path, root=tmp_path))
    runner = CliRunner(); created = runner.invoke(app, ['sim-init'])
    assert created.exit_code == 0, created.output
    data = json.loads(created.output); path = data['database']
    assert data['simulation_only'] and data['real_emails_sent'] == 0
    campaign = runner.invoke(app, ['sim-campaign','--database',path,'--campaign','synthetic-cli'])
    assert campaign.exit_code == 0 and json.loads(campaign.output)['simulation_only']
    result = runner.invoke(app, ['sim-status','--database',path])
    assert result.exit_code == 0 and json.loads(result.output)['real_delivery_metrics'].startswith('unavailable')
    with pytest.raises(ValueError, match='working DB'):
        open_db(tmp_path/'test.db', root=tmp_path)


def test_simulation_cli_blocked_output_is_one_labelled_result(db, approved, tmp_path, monkeypatch):
    monkeypatch.setenv('SEND_MODE', 'dry-run')
    monkeypatch.setattr(sim, 'open_sandbox', lambda path: db)
    sim.pause_simulation(db)
    result = CliRunner().invoke(app, ['sim-dispatch', '--database', str(tmp_path/'explicit-test-sandbox.db'),
        '--outbox-id', approved['outbox_id'], '--revision-id', approved['revision_id'],
        '--revision-sha256', approved['revision_sha256'], '--message-sha256', approved['final_message_sha256'],
        '--approval-id', approved['review_record']['id'], '--request-id', str(uuid.uuid4())])
    assert result.exit_code == 1
    response = json.loads(result.output)
    assert response['state'] == 'blocked' and 'simulation_paused' in response['blockers']
    assert response['simulation_only'] and response['real_emails_sent'] == 0


def test_additive_migration_preserves_legacy_attempts_and_all_records(tmp_path, csv_file, lead):
    engine = make_engine('sqlite:///' + str(tmp_path/'legacy.db'))
    cfg = Config(str(Path(__file__).resolve().parents[1]/'alembic.ini'))
    cfg.set_main_option('script_location',str(Path(__file__).resolve().parents[1]/'migrations'))
    def upgrade(revision):
        with engine.begin() as conn:
            cfg.attributes['connection'] = conn; command.upgrade(cfg,revision)
    try:
        upgrade('d20261023'); import_csv(engine,csv_file([lead]))
        with engine.connect() as conn:
            row = conn.execute(select(s.leads)).mappings().one()
        identity = save_draft(engine,row['id'],row['email'],'legacy',0,'Synthetic legacy','Retained')
        with engine.begin() as conn:
            conn.execute(s.outbox.update().where(s.outbox.c.id == identity).values(state='ready'))
        reserve_attempt(engine,identity); suppress(engine,row['email'],'Synthetic historical opt-out')
        def originals():
            with engine.connect() as conn:
                return {name:conn.execute(text('SELECT * FROM "'+name+'" ORDER BY 1')).all() for name in inspect(conn).get_table_names()
                        if name!='alembic_version' and not name.startswith(('simulation_','gmail_'))}
        before = originals(); upgrade('head')
        assert originals() == {**before,'campaign_targeting':[],'recipient_geography':[],'owner_test_reviews':[],
                             'enrollment_state':[],'enrollment_stops':[],'mailer_events':[],'mailer_event_reviews':[],'mailer_approvals':[],'mailer_log':[]}
        with pytest.raises(ValueError, match='existing records'):
            sim.initialize_simulation(engine)
    finally:engine.dispose()
