import copy
import json
from pathlib import Path
import socket
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from app import mailbox_recovery as r, enrollment as e, gmail_delivery as g, schema as s
from app.adoption_inventory import database, sha
from app.db import make_engine
from app.cli import app
from app.outbox import reserve_attempt
from test_adoption_recovery import make_case, decide, run, bundle
from test_gmail import db, integration, ready, api, service, draft, approved_package, configured, concept, pilot, dispatch, reply_resource


@pytest.fixture
def enrolled(db, ready, api, service, tmp_path, monkeypatch, request):
    g.set_controls(db, enabled=True, paused=False, root=tmp_path)
    dispatch(db, ready, api, tmp_path)
    if getattr(request, 'param', 'accepted') in {'pending', 'unknown'}:
        with db.begin() as conn:
            conn.execute(s.attempts.update().values(state=request.param))
            conn.execute(s.outbox.update().where(s.outbox.c.id == ready[0]['outbox_id']).values(state=request.param))
            conn.execute(s.gmail_attempts.update().values(result=None, finished_at=None, provider_message_id=None,
                provider_thread_id=None, evidence_json=None, evidence_sha256=None))
    g.set_controls(db, enabled=False, paused=True, root=tmp_path)
    sample = make_case(db, api, service, tmp_path, monkeypatch)
    recovered = bundle(run(sample, decide(sample, tmp_path), tmp_path), tmp_path)
    result = e.enroll(recovered, sha(recovered), 'enrolled', tmp_path)
    p = next(x for x in result['partitions'] if x['namespace'] == 'mocked-api')
    row = database((tmp_path / p['database']))['rows']['gmail_control'][0]
    return result, p, row


def exchange(method, response=None, *, error=False, **args):
    return {'request': {'method': method, 'args': args},
            **({'error': response} if error else {'response': response})}


def profile(cursor='100', mailbox='hello@northwind.example.org'):
    return exchange('profile', {'emailAddress': mailbox, 'historyId': cursor})


def hist(start, end='101', ids=(), token=None, next_token=None, deleted=()):
    result = {'historyId': end}
    if ids or deleted:
        result['history'] = [{'id': end, 'messagesAdded': [{'message': {'id': x}} for x in ids],
                              'messagesDeleted': [{'message': {'id': x}} for x in deleted]}]
    if next_token: result['nextPageToken'] = next_token
    return exchange('history', result, start=start, page=token)


def create(enrolled, tmp_path, exchanges, name='recovery'):
    result, p, row = enrolled
    path = tmp_path / (name + '.json')
    path.write_text(json.dumps({'version': 1, 'evidence_kind': 'mocked-api', 'integration_id': row['integration_id'],
                               'mailbox': 'hello@northwind.example.org', 'exchanges': exchanges}))
    return r.create(result['workspace'], p['source'], path, sha(path), name, tmp_path)


def finish(created, tmp_path, steps=100):
    return r.resume(created['runtime'], steps, tmp_path)


def app_rows(path):
    return {k: v for k, v in database(Path(path))['rows'].items() if k not in {'alembic_version', r.TABLE}}


def test_paginated_overlap_stops_and_preservation(enrolled, db, ready, api, tmp_path, monkeypatch):
    anchor = enrolled[2]['history_id']; reply = reply_resource(db, body='please unsubscribe me')
    before = app_rows(tmp_path / enrolled[1]['database']); source_hash = sha(tmp_path / enrolled[1]['database'])
    created = create(enrolled, tmp_path, [profile(), hist(anchor, ids=['reply1', 'reply1'], next_token='p2'),
        exchange('message', reply, id='reply1'), hist(anchor, '102', ids=['reply1'], token='p2'),
        exchange('message', reply, id='reply1')])
    # A network primitive cannot be reached by the executable replay path.
    monkeypatch.setattr(socket, 'socket', lambda *a, **kw: pytest.fail('Network prohibited'))
    partial = finish(created, tmp_path, 2)
    assert partial['run_state'] == 'incomplete' and partial['pending_resources'] == 1 and partial['cursor'] == anchor
    result = finish(created, tmp_path)
    assert result['reconciliation_complete'] and result['observations'] == 2 and result['duplicates'] == 1
    assert not result['coverage_cleared'] and e.COVERAGE in result['blockers']
    assert finish(created, tmp_path) == result
    after = app_rows(tmp_path / created['runtime'])
    for table in ['gmail_attempts', 'send_attempts', 'gmail_authorizations', 'final_message_reviews', 'owner_test_reviews', 'gmail_control']:
        assert after[table] == before[table]
    assert after['suppressions'] and after['gmail_contact_holds']
    assert len(after['gmail_mailbox_messages']) == len(before['gmail_mailbox_messages']) + 1
    assert sha(tmp_path / enrolled[1]['database']) == source_hash
    engine = make_engine('sqlite:///' + str(tmp_path / result['runtime']))
    try:
        with pytest.raises(ValueError, match='Reconcile'): reserve_attempt(engine, ready[0]['outbox_id'])
        with pytest.raises(g.GmailBlocked, match='coverage unresolved'): dispatch(engine, ready, api, tmp_path)
        with engine.begin() as conn:
            conn.execute(s.gmail_control.update().values(enabled=1, paused=0, last_poll_at=9999999999))
        with pytest.raises(g.GmailBlocked, match='prohibited'): dispatch(engine, ready, api, tmp_path)
    finally: engine.dispose()


def test_expired_cursor_full_scan_then_catchup_changes_and_missing(enrolled, db, tmp_path):
    anchor = enrolled[2]['history_id']; reply = reply_resource(db)
    created = create(enrolled, tmp_path, [profile(), exchange('history', 404, error=True, start=anchor, page=None),
        profile('200'), exchange('messages', {'messages': [{'id': 'gone'}], 'nextPageToken': 'next'}, page=None, includeSpamTrash=True),
        exchange('message', 404, error=True, id='gone'),
        exchange('messages', {}, page='next', includeSpamTrash=True),
        hist('200', '205', ids=['reply1'], deleted=['gone']),
        exchange('message', 404, error=True, id='gone'), exchange('message', reply, id='reply1')])
    partial = finish(created, tmp_path, 8)
    assert partial['stage'] == 'catchup' and not partial['reconciliation_complete']
    result = finish(created, tmp_path)
    assert result['reconciliation_complete'] and result['cursor'] == '205'
    assert result['missing'] == 2 and result['observations'] == 1
    assert result['observed_ranges'] == [{'start': '200', 'end': '205', 'mode': 'catchup'}]
    assert 'full_scan_cannot_restore_missing_history' in result['residual_gaps']
    assert 'history_cursor_expired_or_invalid' in result['residual_gaps']
    assert e.COVERAGE in result['blockers']


@pytest.mark.parametrize('when', ['before_evidence', 'after_evidence', 'after_page'])
def test_interrupted_atomic_progress_resumes_once(enrolled, db, tmp_path, monkeypatch, when):
    anchor = enrolled[2]['history_id']; reply = reply_resource(db, body='please unsubscribe me')
    created = create(enrolled, tmp_path, [profile(), hist(anchor, ids=['reply1']), exchange('message', reply, id='reply1')])
    finish(created, tmp_path, 2)
    if when == 'before_evidence':
        original = r._append
        def crash(*a, **kw): raise RuntimeError('Synthetic interruption before evidence/progress commit')
        monkeypatch.setattr(r, '_append', crash)
    else:
        original = r._after_commit
        def crash(): raise RuntimeError('Synthetic interruption after commit')
        if when == 'after_page': finish(created, tmp_path, 1)
        monkeypatch.setattr(r, '_after_commit', crash)
    with pytest.raises(RuntimeError): finish(created, tmp_path, 1)
    monkeypatch.setattr(r, '_append' if when == 'before_evidence' else '_after_commit', original)
    result = finish(created, tmp_path)
    assert result['reconciliation_complete'] and result['observations'] == 1
    rows = app_rows(tmp_path / created['runtime'])
    assert len(rows['gmail_contact_holds']) == 1 and len(rows['suppressions']) == 1


def test_retry_budget_durable_and_no_resume_reset(enrolled, tmp_path):
    anchor = enrolled[2]['history_id']
    created = create(enrolled, tmp_path, [profile()] + [exchange('history', 503, error=True, start=anchor, page=None)] * 3)
    result = finish(created, tmp_path)
    assert result['run_state'] == 'exhausted' and result['calls'] == 4 and not result['reconciliation_complete']
    assert finish(created, tmp_path) == result and result['cursor'] == anchor


def test_transient_failure_retained_then_success(enrolled, tmp_path):
    anchor = enrolled[2]['history_id']
    created = create(enrolled, tmp_path, [profile(), exchange('history', 429, error=True, start=anchor, page=None), hist(anchor)])
    result = finish(created, tmp_path)
    assert result['reconciliation_complete'] and 'request_failure_recorded' in result['residual_gaps']


@pytest.mark.parametrize('enrolled', ['pending', 'unknown'], indirect=True)
def test_missing_messages_never_make_uncertain_attempt_retryable(enrolled, tmp_path, ready):
    anchor = enrolled[2]['history_id']
    created = create(enrolled, tmp_path, [profile(), hist(anchor, deleted=['gone']), exchange('message', 404, error=True, id='gone')])
    result = finish(created, tmp_path)
    assert result['reconciliation_complete'] and result['scope']['uncertain_attempts'] == 1
    before, after = app_rows(tmp_path / enrolled[1]['database']), app_rows(tmp_path / created['runtime'])
    assert before['send_attempts'] == after['send_attempts'] and before['gmail_attempts'] == after['gmail_attempts']
    engine = make_engine('sqlite:///' + str(tmp_path / created['runtime']))
    try:
        with pytest.raises(ValueError, match='Reconcile'): reserve_attempt(engine, ready[0]['outbox_id'])
    finally: engine.dispose()


def test_future_anchor_uses_scan_and_expired_catchup_is_bounded(enrolled, tmp_path):
    created = create(enrolled, tmp_path, [profile('1'),
        exchange('messages', {}, page=None, includeSpamTrash=True),
        exchange('history', 404, error=True, start='1', page=None), profile('2'),
        exchange('messages', {}, page=None, includeSpamTrash=True),
        exchange('history', 404, error=True, start='2', page=None)])
    result = finish(created, tmp_path)
    assert result['run_state'] == 'exhausted' and result['fallback_scans'] == 2
    assert 'fallback_limit_reached' in result['residual_gaps']


def test_existing_suppression_reason_and_timestamp_survive_optout(db, ready, api, service, tmp_path):
    from app.gmail_mailbox import ingest_message
    from app.policy import suppress
    from app.outbox import save_draft
    g.set_controls(db, enabled=True, paused=False, root=tmp_path); dispatch(db, ready, api, tmp_path)
    response = reply_resource(db, body='please unsubscribe me')
    with db.connect() as conn:
        message = conn.execute(select(s.outbox).where(s.outbox.c.id == ready[0]['outbox_id'])).mappings().one()
        recipient = message['recipient']
    suppress(db, recipient, 'Existing audited stop reason')
    followup = save_draft(db, message['lead_id'], recipient, 'synthetic-followup', 0, 'Synthetic draft', 'Synthetic body')
    with db.begin() as conn:
        before = [dict(x) for x in conn.execute(select(s.suppressions)).mappings()]
        row = dict(conn.execute(select(s.gmail_control)).mappings().one())
        assert ingest_message(conn, row, response, 123) == 'opt_out'
        assert [dict(x) for x in conn.execute(select(s.suppressions)).mappings()] == before
        assert conn.execute(select(s.gmail_contact_holds.c.email_key)).scalar_one() == recipient
        assert conn.execute(select(s.outbox.c.state).where(s.outbox.c.id == followup)).scalar_one() == 'held'


@pytest.mark.parametrize('namespace', ['gmail-controlled-test', 'operational'])
def test_real_and_operational_sources_cannot_consume_mock_observations(enrolled, tmp_path, monkeypatch, namespace):
    inv = r.inventory(enrolled[0]['workspace'], tmp_path)
    record = copy.deepcopy(e._read(tmp_path / enrolled[0]['workspace']))
    for p in record['partitions']:
        if p['source'] == enrolled[1]['source']: p['namespace'] = namespace
    monkeypatch.setattr(r, 'inventory', lambda *a: inv)
    monkeypatch.setattr(e, '_read', lambda *a: record)
    with pytest.raises(ValueError, match='Only a mocked'):
        r.create(enrolled[0]['workspace'], enrolled[1]['source'], tmp_path/'missing.json', '0'*64, 'no', tmp_path)
    assert not (tmp_path/'output/reconciliations').exists()


@pytest.mark.parametrize('fault', ['mailbox', 'corrupt_raw', 'message_identity', 'page_token', 'history_missing', 'history_regression', 'history_member', 'request', 'missing_fixture'])
def test_invalid_evidence_retained_without_advancing(enrolled, db, tmp_path, fault):
    anchor = enrolled[2]['history_id']; reply = reply_resource(db)
    exchanges = [profile(), hist(anchor, ids=['reply1']), exchange('message', reply, id='reply1')]
    if fault == 'mailbox': exchanges[0] = profile(mailbox='wrong@synthetic.example.com')
    if fault == 'corrupt_raw': reply['raw'] = '!!invalid'
    if fault == 'message_identity': reply['id'] = 'wrong'
    if fault == 'page_token': exchanges = [profile(), hist(anchor, next_token='p'), hist(anchor, token='p', next_token='p')]
    if fault == 'history_missing': exchanges[1]['response'] = {}
    if fault == 'history_regression': exchanges[1]['response']['historyId'] = '0'
    if fault == 'history_member': exchanges[1]['response']['history'] = [None]
    if fault == 'request': exchanges[1]['request']['args']['start'] = 'wrong'
    if fault == 'missing_fixture': exchanges = [profile()]
    created = create(enrolled, tmp_path, exchanges); result = finish(created, tmp_path)
    assert result['run_state'] == 'blocked' and result['cursor'] == anchor
    assert e.COVERAGE in result['blockers'] and not result['reconciliation_complete']
    assert result['calls'] > 0
    with sqlite3.connect(tmp_path / created['runtime']) as conn:
        receipts = [json.loads(x[0]) for x in conn.execute('SELECT record_json FROM gmail_recovery_steps ORDER BY sequence')]
    assert any(x['observation']['kind'] in {'mocked_response', 'missing_exchange'} for x in receipts)
    if fault == 'history_member':
        assert receipts[-1]['observation']['exchange'] == exchanges[1]
        assert app_rows(tmp_path / created['runtime']) == app_rows(tmp_path / enrolled[1]['database'])
        assert finish(created, tmp_path) == result


def test_conflicting_raw_and_thread_variants_retained(enrolled, db, tmp_path):
    anchor = enrolled[2]['history_id']; first = reply_resource(db); conflict = reply_resource(db, body='changed bytes')
    thread = {**conflict, 'threadId': 'different_thread'}
    created = create(enrolled, tmp_path, [profile(), hist(anchor, ids=['reply1'], next_token='p2'),
        exchange('message', first, id='reply1'), hist(anchor, '102', ids=['reply1'], token='p2', next_token='p3'),
        exchange('message', conflict, id='reply1'), hist(anchor, '103', ids=['reply1'], token='p3'),
        exchange('message', thread, id='reply1')])
    result = finish(created, tmp_path)
    assert result['reconciliation_complete'] and result['conflicts'] == 2 and result['review_hold']
    rows = app_rows(tmp_path / created['runtime'])
    assert len(rows['gmail_mailbox_messages']) == 2 and len(rows['gmail_contact_holds']) == 1
    assert rows['send_attempts'] == app_rows(tmp_path / enrolled[1]['database'])['send_attempts']


def test_ambiguous_feedback_never_authorizes_or_changes_attempts(enrolled, db, tmp_path):
    anchor = enrolled[2]['history_id']; response = reply_resource(db, headers=False)
    created = create(enrolled, tmp_path, [profile(), hist(anchor, ids=['reply1']), exchange('message', response, id='reply1')])
    result = finish(created, tmp_path)
    assert result['ambiguous'] == 1 and 'ambiguous_feedback_requires_review' in result['residual_gaps']
    assert app_rows(tmp_path / created['runtime'])['send_attempts'] == app_rows(tmp_path / enrolled[1]['database'])['send_attempts']


def test_concurrent_resume_and_creation_are_idempotent(enrolled, tmp_path):
    anchor = enrolled[2]['history_id']; created = create(enrolled, tmp_path, [profile(), hist(anchor)])
    barrier = Barrier(2)
    def invoke(): barrier.wait(timeout=20); return finish(created, tmp_path)
    with ThreadPoolExecutor(2) as pool:
        results = [f.result(timeout=90) for f in [pool.submit(invoke), pool.submit(invoke)]]
    assert results[0] == results[1] and results[0]['calls'] == 2
    path = tmp_path / 'recovery.json'
    repeated = r.create(enrolled[0]['workspace'], enrolled[1]['source'], path, sha(path), 'recovery', tmp_path)
    assert repeated['reused'] and repeated['calls'] == 2


def test_concurrent_first_creation_claims_one_runtime(enrolled, tmp_path):
    create(enrolled, tmp_path, [profile(), hist(enrolled[2]['history_id'])])
    fixture = tmp_path/'recovery.json'; barrier = Barrier(2)
    def invoke():
        barrier.wait(timeout=20)
        return r.create(enrolled[0]['workspace'], enrolled[1]['source'], fixture, sha(fixture), 'parallel', tmp_path)
    with ThreadPoolExecutor(2) as pool:
        results = [f.result(timeout=90) for f in [pool.submit(invoke), pool.submit(invoke)]]
    assert results[0]['runtime'] == results[1]['runtime'] and sum(x['reused'] for x in results) == 1
    assert len(list((tmp_path/'output/reconciliations/parallel').glob('pass-*'))) == 1


@pytest.mark.parametrize('stage', ['migration', 'publication'])
def test_interrupted_creation_retains_pass_and_restarts(enrolled, tmp_path, monkeypatch, stage):
    original = r.migrate if stage == 'migration' else r.write_json
    def fail(*args, **kwargs):
        if stage == 'migration' or Path(args[0]).name == 'ready.json': raise RuntimeError('Synthetic creation interruption')
        return original(*args, **kwargs)
    name = 'migrate' if stage == 'migration' else 'write_json'
    monkeypatch.setattr(r, name, fail)
    with pytest.raises(RuntimeError): create(enrolled, tmp_path, [profile(), hist(enrolled[2]['history_id'])])
    incomplete = tmp_path/'output/reconciliations/recovery/pass-1/runtime.db'
    before = sha(incomplete)
    with pytest.raises((ValueError, OSError)): r.status(incomplete, tmp_path)
    monkeypatch.setattr(r, name, original)
    created = create(enrolled, tmp_path, [profile(), hist(enrolled[2]['history_id'])])
    assert (tmp_path / created['runtime']).parent.name == 'pass-2' and sha(incomplete) == before
    assert finish(created, tmp_path)['reconciliation_complete']


def test_total_work_budget_cannot_be_reset_by_resume(enrolled, tmp_path, monkeypatch):
    monkeypatch.setattr(r, 'MAX_ACTIONS', 3)
    created = create(enrolled, tmp_path, [profile(), hist(enrolled[2]['history_id'])])
    result = finish(created, tmp_path)
    assert result['run_state'] == 'exhausted' and 'work_limit_reached' in result['residual_gaps']
    assert result['page_completion_pending'] and finish(created, tmp_path) == result


@pytest.mark.parametrize('fault', ['journal', 'runtime', 'fixture', 'marker', 'hardlink'])
def test_damaged_runtime_refuses_resume(enrolled, tmp_path, fault):
    created = create(enrolled, tmp_path, [profile(), hist(enrolled[2]['history_id'])]); path = (tmp_path / created['runtime'])
    if fault in {'journal', 'runtime'}:
        with sqlite3.connect(path) as conn:
            conn.execute('DELETE FROM gmail_recovery_steps' if fault == 'journal' else "UPDATE gmail_control SET history_id='999999'")
    if fault == 'fixture': (path.parent / 'replay.json').write_text('{}')
    if fault == 'marker': (path.parent.parent / 'ready.json').unlink()
    if fault == 'hardlink': (tmp_path / 'alias.db').hardlink_to(path)
    before = sha(path)
    with pytest.raises((ValueError, OSError)): finish(created, tmp_path)
    assert sha(path) == before


def test_cli_summaries(enrolled, tmp_path, monkeypatch):
    import app.cli as cli
    original = cli._recovery_result
    monkeypatch.setattr(cli, '_recovery_result', lambda fn, *a, **kw: original(fn, *a, **kw, root=tmp_path))
    created = create(enrolled, tmp_path, [profile(), hist(enrolled[2]['history_id'])])
    monkeypatch.chdir(tmp_path)  # Commands run from the project folder, so printed project paths work as typed.
    runner = CliRunner()
    result = runner.invoke(app, ['mailbox-recovery-resume', '--runtime', created['runtime']])
    assert result.exit_code == 0, result.output
    summary = json.loads(result.output); assert summary['reconciliation_complete'] and not summary['coverage_cleared']
    assert 'raw' not in summary and 'recipient' not in result.output and 'body' not in result.output
    inv = runner.invoke(app, ['mailbox-recovery-inventory', '--workspace', enrolled[0]['workspace']])
    assert inv.exit_code == 0 and json.loads(inv.output)['mailbox_coverage'] == 'unresolved'


def test_additive_migration_preserves_data_and_refuses_receipt_loss(enrolled, db, tmp_path):
    from alembic import command
    from alembic.config import Config
    from app.db import migrate, snapshot_sqlite
    cfg = Config(str(Path(__file__).resolve().parents[1] / 'alembic.ini'))
    cfg.set_main_option('script_location', str(Path(__file__).resolve().parents[1] / 'migrations'))
    with db.begin() as conn:
        cfg.attributes['connection'] = conn; command.downgrade(cfg, 'j20261024')
    before = app_rows(db.url.database)
    assert before['send_attempts'] and before['gmail_attempts'] and before['gmail_authorizations']
    historical = database(Path(db.url.database))
    backup = migrate(db, backup=True)
    assert database(Path(backup)) == historical
    restored = tmp_path / 'restored-k.db'
    snapshot_sqlite(backup, restored)
    assert database(restored) == historical
    assert app_rows(db.url.database) == {**before, 'mailer_events':[],'mailer_event_reviews':[],'mailer_approvals':[],'mailer_log':[]}
    with db.begin() as conn:
        assert not conn.execute(select(s.gmail_recovery_steps)).first()
        conn.execute(s.gmail_recovery_steps.insert().values(sequence=1, record_json='{}', record_sha256='0' * 64))
    with pytest.raises(ValueError, match='must not be discarded'):
        with db.begin() as conn:
            cfg.attributes['connection'] = conn; command.downgrade(cfg, 'j20261024')
    assert database(Path(db.url.database))['rows']['gmail_recovery_steps']


def test_retained_recovery_marker_blocks_even_without_enrollment_or_reserved_path(db, ready, api, service, tmp_path):
    before = list(service.calls)
    with db.begin() as conn:
        assert e.reasons(conn) == []
        conn.execute(s.gmail_recovery_steps.insert().values(sequence=1, record_json='{}', record_sha256='0'*64))
        assert e.reasons(conn) == [e.INVALID]
        conn.exec_driver_sql('DROP TABLE enrollment_state')
        assert e.reasons(conn) == [e.INVALID]
    with pytest.raises(g.GmailBlocked, match='metadata'): dispatch(db, ready, api, tmp_path)
    assert service.calls == before


def test_repeated_raw_with_new_labels_applies_optout_without_rewriting_classification(enrolled, db, tmp_path):
    anchor = enrolled[2]['history_id']; response = reply_resource(db, body='please unsubscribe me')
    first = {**response, 'labelIds': ['SENT']}
    created = create(enrolled, tmp_path, [profile(), hist(anchor, ids=['reply1'], next_token='p2'),
        exchange('message', first, id='reply1'), hist(anchor, '102', ids=['reply1'], token='p2'),
        exchange('message', response, id='reply1')])
    result = finish(created, tmp_path); rows = app_rows(tmp_path / created['runtime'])
    assert result['reconciliation_complete'] and result['duplicates'] == 1
    assert len(rows['gmail_mailbox_messages']) == 1 and rows['gmail_mailbox_messages'][0]['classification'] == 'ambiguous'
    assert len(rows['suppressions']) == 1 and len(rows['gmail_contact_holds']) == 1


def test_new_reservation_refuses_coverage_after_complete_recovery(db, ready, api, service, tmp_path, monkeypatch):
    from app.outbox import save_draft
    with db.connect() as conn:
        message = dict(conn.execute(select(s.outbox).where(s.outbox.c.id == ready[0]['outbox_id'])).mappings().one())
    spare = save_draft(db, message['lead_id'], message['recipient'], 'synthetic-future', 0, 'Synthetic draft', 'Synthetic body')
    with db.begin() as conn: conn.execute(s.outbox.update().where(s.outbox.c.id == spare).values(state='ready'))
    sample = make_case(db, api, service, tmp_path, monkeypatch)
    path = bundle(run(sample, decide(sample, tmp_path), tmp_path), tmp_path)
    enrolled = e.enroll(path, sha(path), 'enrolled', tmp_path)
    p = next(x for x in enrolled['partitions'] if x['namespace'] == 'mocked-api')
    row = database((tmp_path / p['database']))['rows']['gmail_control'][0]
    created = create((enrolled, p, row), tmp_path, [profile(), hist(row['history_id'])])
    assert finish(created, tmp_path)['reconciliation_complete']
    before = app_rows(tmp_path / created['runtime']); engine = make_engine('sqlite:///' + str(tmp_path / created['runtime']))
    try:
        with pytest.raises(ValueError, match='coverage unresolved'): reserve_attempt(engine, spare)
    finally: engine.dispose()
    assert app_rows(tmp_path / created['runtime']) == before
