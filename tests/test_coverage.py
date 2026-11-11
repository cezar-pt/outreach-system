import json
from pathlib import Path
import shutil
import socket
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from app import coverage as c, enrollment as e, mailbox_recovery as r, schema as s, gmail_delivery as g
from app.adoption_lineage import digest
from app.adoption_inventory import sha
from app.db import make_engine
from app.outbox import save_draft, reserve_attempt
from app.policy import blocked_reasons
from app.cli import app
from test_mailbox_recovery import enrolled, create, finish, profile, hist, exchange, app_rows
from test_gmail import db, integration, ready, api, service, draft, approved_package, configured, concept, pilot, dispatch, reply_resource


@pytest.fixture
def spare(db, ready):
    with db.connect() as conn:
        message = conn.execute(select(s.outbox).where(s.outbox.c.id == ready[0]['outbox_id'])).mappings().one()
    identity = save_draft(db, message['lead_id'], message['recipient'], 'coverage-synthetic', 0, 'Synthetic', 'Synthetic')
    with db.begin() as conn:
        conn.execute(s.outbox.update().where(s.outbox.c.id == identity).values(state='ready'))
    return identity


@pytest.fixture
def seed(spare, enrolled):
    return enrolled


def runtime(seed, tmp_path, exchanges=None):
    return create(seed, tmp_path, exchanges or [profile(), hist(seed[2]['history_id'])])


def directory(created, tmp_path):
    return c._directory(c._owner(created['runtime'], tmp_path), tmp_path)


def codes(result):
    return {x['code'] for x in result['evaluation']['findings']}


def test_complete_history_assessment_real_readiness_and_preservation(seed, spare, ready, api, service, tmp_path, monkeypatch):
    created = runtime(seed, tmp_path); finish(created, tmp_path)
    before = {str(p): sha(p) for base in ['output/enrollments', 'output/adoption-rehearsals', 'output/adoption-decisions', 'output/reconciliations']
              for p in (tmp_path/base).rglob('*') if p.is_file()}
    old_rows = app_rows(tmp_path / created['runtime']); calls = list(service.calls)
    monkeypatch.setattr(socket, 'socket', lambda *a, **kw: pytest.fail('Assessment must be offline'))
    assert c.status(created['runtime'], tmp_path)['applicability'] == 'missing'
    result = c.assess(created['runtime'], tmp_path)
    assert result['applicability'] == 'current' and not result['reused']
    evaluation = result['evaluation']
    assert evaluation['evaluation_status'] == 'technically_complete' and evaluation['technical_gaps'] == []
    assert evaluation['technical_run_complete'] and not evaluation['real_mailbox_coverage_verified']
    assert evaluation['requested_history_interval_observed']
    assert not evaluation['clearance_permitted'] and 'mock_origin_only' in codes(result)
    assert all(f['evidence'] for f in evaluation['findings'])
    repeated = c.assess(created['runtime'], tmp_path)
    assert repeated['reused'] and repeated['assessment_id'] == result['assessment_id'] and len(repeated['history']) == 1
    engine = make_engine('sqlite:///' + str(tmp_path / created['runtime']))
    try:
        with engine.connect() as conn:
            lead = conn.execute(select(s.leads)).mappings().first()
            reasons = blocked_reasons(conn, lead, root=tmp_path)
            assert e.COVERAGE in reasons and any('technically_complete' in x for x in reasons)
        with pytest.raises(ValueError, match='coverage unresolved'): reserve_attempt(engine, spare)
        with pytest.raises(g.GmailBlocked, match='coverage unresolved'): dispatch(engine, ready, api, tmp_path)
        assert app_rows(tmp_path / created['runtime']) == old_rows
        assert all(sha(p) == h for p, h in before.items())
        with engine.begin() as conn: conn.execute(s.gmail_control.update().values(enabled=1, paused=0, last_poll_at=9999999999))
        assert c.status(created['runtime'], tmp_path)['applicability'] == 'invalid'
        with pytest.raises(ValueError, match='prohibited'): reserve_attempt(engine, spare)
        with pytest.raises(g.GmailBlocked, match='prohibited'): dispatch(engine, ready, api, tmp_path)
        assert service.calls == calls
    finally: engine.dispose()


def test_runtime_advance_and_rule_invalidation_keep_history(seed, tmp_path, monkeypatch):
    created = runtime(seed, tmp_path); finish(created, tmp_path, 1)
    first = c.assess(created['runtime'], tmp_path)
    assert first['evaluation']['evaluation_status'] == 'incomplete'
    path = directory(created, tmp_path)/'000001.assessment.json'; old_hash = sha(path)
    finish(created, tmp_path)
    stale = c.status(created['runtime'], tmp_path)
    assert stale['applicability'] == 'outdated' and stale['reason_codes'] == ['assessment_runtime_advanced']
    second = c.assess(created['runtime'], tmp_path)
    assert second['assessment_id'] != first['assessment_id'] and len(second['history']) == 2 and sha(path) == old_hash
    monkeypatch.setattr(c, 'RULES', {**c.RULES, 'version': c.RULES['version'] + 1})
    assert c.status(created['runtime'], tmp_path)['reason_codes'] == ['assessment_rules_changed']
    third = c.assess(created['runtime'], tmp_path)
    assert third['applicability'] == 'current' and len(third['history']) == 3 and sha(path) == old_hash
    monkeypatch.setattr(c, 'EVALUATOR_VERSION', c.EVALUATOR_VERSION + 1)
    assert c.status(created['runtime'], tmp_path)['reason_codes'] == ['assessment_rules_changed']


def test_unrelated_files_and_inspection_do_not_invalidate(seed, tmp_path):
    created = runtime(seed, tmp_path); finish(created, tmp_path); result = c.assess(created['runtime'], tmp_path)
    (tmp_path/'operator-note.txt').write_text('Unrelated synthetic note')
    (directory(created, tmp_path)/'note.txt').write_text('Local note, not assessment input')
    assert c.status(created['runtime'], tmp_path)['assessment_id'] == result['assessment_id']
    assert c.assess(created['runtime'], tmp_path)['reused']


def test_assessment_time_is_not_provider_freshness(seed, tmp_path, monkeypatch):
    created = runtime(seed, tmp_path); finish(created, tmp_path)
    first = c.assess(created['runtime'], tmp_path)
    monkeypatch.setattr(c.time, 'time', lambda: 9999999999)
    second = c.assess(created['runtime'], tmp_path)
    assert first['assessment_id'] == second['assessment_id'] and second['reused']
    assert 'provider_freshness_unverified' in codes(second)


@pytest.mark.parametrize('fault', ['cursor', 'missing_ingestion', 'classification', 'canonical_resource'])
def test_inconsistent_findings_cannot_claim_technical_completion(seed, db, tmp_path, fault):
    exchanges = [profile(), hist(seed[2]['history_id'], ids=['reply1']),
                 exchange('message', reply_resource(db), id='reply1')]
    created = runtime(seed, tmp_path, exchanges); finish(created, tmp_path)
    engine = make_engine('sqlite:///' + str(tmp_path / created['runtime']))
    try:
        with engine.connect() as conn: snapshot = c._snapshot(conn, created['runtime'], tmp_path)
    finally: engine.dispose()
    if fault == 'cursor': snapshot['records'][-1]['state']['cursor'] = '999'
    if fault == 'missing_ingestion': snapshot['events'] = []
    if fault == 'classification':
        receipt = next(x for x in snapshot['records'] if x['observation'].get('request', {}).get('method') == 'message')
        receipt['observation']['result']['classification'] = 'sent'
    if fault == 'canonical_resource':
        event = next(x for x in snapshot['events'] if x['provider_id'] == 'reply1')
        resource = json.loads(event['resource_json']); resource['threadId'] = 'different-thread'
        event['resource_json'] = json.dumps(resource)
    result = c.evaluate(snapshot)
    assert result['evaluation_status'] == 'invalid' and not result['technical_run_complete']
    assert not result['requested_history_interval_observed']


@pytest.mark.parametrize('missing', [False, True])
def test_full_scan_catchup_has_bounded_scope_and_historical_limits(seed, tmp_path, missing):
    anchor = seed[2]['history_id']
    exchanges = [profile(), exchange('history', 404, error=True, start=anchor, page=None), profile('200'),
                 exchange('messages', {}, page=None, includeSpamTrash=True),
                 hist('200', '205', deleted=['gone'] if missing else [])]
    if missing: exchanges.append(exchange('message', 404, error=True, id='gone'))
    created = runtime(seed, tmp_path, exchanges); finish(created, tmp_path)
    result = c.assess(created['runtime'], tmp_path)
    assert result['evaluation']['evaluation_status'] == ('complete_with_gaps' if missing else 'technically_complete')
    assert result['evaluation']['observed_ranges'] == [{'start': '200', 'end': '205', 'mode': 'catchup'}]
    assert result['evaluation']['requested_scope']['start_anchor'] == anchor
    assert not result['evaluation']['requested_history_interval_observed']
    assert 'full_scan_historical_limit' in codes(result) and 'before_anchor_unassessed' in codes(result)
    if missing: assert {'unavailable_observations', 'deletions_observed_history_not_reconstructed'} <= codes(result)


@pytest.mark.parametrize('kind', ['page', 'pending', 'invalid', 'exhausted', 'recovered', 'missing_exchange'])
def test_partial_and_failed_evidence_are_distinct(seed, db, tmp_path, kind):
    anchor = seed[2]['history_id']; reply = reply_resource(db)
    exchanges = [profile(), hist(anchor, ids=['reply1']), exchange('message', reply, id='reply1')]
    if kind == 'page': exchanges = [profile(), hist(anchor)]
    if kind == 'invalid': reply['raw'] = '!!invalid'
    if kind in {'exhausted', 'recovered'}:
        exchanges = [profile()] + [exchange('history', 503, error=True, start=anchor, page=None)] * (3 if kind == 'exhausted' else 1)
        if kind == 'recovered': exchanges.append(hist(anchor))
    if kind == 'missing_exchange': exchanges = [profile()]
    created = runtime(seed, tmp_path, exchanges); finish(created, tmp_path, 2 if kind in {'page', 'pending'} else 100)
    result = c.assess(created['runtime'], tmp_path)
    expected = 'invalid' if kind == 'invalid' else 'technically_complete' if kind == 'recovered' else 'incomplete'
    assert result['evaluation']['evaluation_status'] == expected
    if kind == 'invalid': assert 'invalid_response_retained' in codes(result)
    if kind == 'recovered': assert 'request_errors_retained' in codes(result)
    assert not result['coverage_cleared']


@pytest.mark.parametrize('kind', ['ambiguous', 'conflict', 'opt_out'])
def test_feedback_findings_and_assessment_do_not_change_history(seed, db, tmp_path, kind):
    anchor = seed[2]['history_id']
    reply = reply_resource(db, headers=kind != 'ambiguous', body='please unsubscribe me')
    exchanges = [profile(), hist(anchor, ids=['reply1'], next_token='p' if kind == 'conflict' else None),
                 exchange('message', reply, id='reply1')]
    if kind == 'conflict':
        exchanges += [hist(anchor, '102', ids=['reply1'], token='p'), exchange('message', reply_resource(db, body='changed'), id='reply1')]
    created = runtime(seed, tmp_path, exchanges); finish(created, tmp_path)
    before = app_rows(tmp_path / created['runtime']); result = c.assess(created['runtime'], tmp_path)
    assert result['evaluation']['evaluation_status'] == {'ambiguous':'complete_with_gaps', 'conflict':'conflicting', 'opt_out':'technically_complete'}[kind]
    assert app_rows(tmp_path / created['runtime']) == before
    if kind == 'opt_out': assert before['suppressions'] and before['gmail_contact_holds']
    for table in ['send_attempts', 'gmail_attempts', 'gmail_authorizations', 'final_message_reviews', 'owner_test_reviews']:
        assert before[table] == app_rows(tmp_path / seed[1]['database'])[table]


@pytest.mark.parametrize('fault', ['identity', 'origin', 'journal', 'findings', 'index', 'record', 'owner', 'hardlink', 'moved'])
def test_tampering_and_missing_required_state_fail_closed(seed, tmp_path, fault):
    created = runtime(seed, tmp_path); finish(created, tmp_path); c.assess(created['runtime'], tmp_path)
    dest = directory(created, tmp_path); path = (tmp_path / created['runtime'])
    if fault in {'identity', 'origin', 'journal'}:
        with sqlite3.connect(path) as conn:
            if fault == 'identity': conn.execute("UPDATE gmail_control SET integration_id='wrong'")
            if fault == 'origin': conn.execute("UPDATE gmail_control SET evidence_kind='gmail-controlled-test'")
            if fault == 'journal': conn.execute("UPDATE gmail_recovery_steps SET record_json='{}' WHERE sequence=2")
    if fault == 'findings':
        file = dest/'000001.assessment.json'; value = json.loads(file.read_bytes()); value['record']['evaluation']['technical_run_complete'] = False
        # Even recomputed local hashes cannot make a false finding applicable.
        record = value['record']; record['assessment_id'] = digest({'binding':record['binding'],'evaluation':record['evaluation']})
        value['sha256'] = digest(record)
        file.write_text(json.dumps(value))
        (dest/'index.json').write_text(json.dumps(c._index(record['owner'], [record])))
    if fault in {'index', 'record', 'owner'}: (dest/{'index':'index.json','record':'000001.assessment.json','owner':'owner.json'}[fault]).unlink()
    if fault == 'hardlink': (tmp_path/'alias.json').hardlink_to(dest/'000001.assessment.json')
    if fault == 'moved':
        moved = tmp_path/'moved.db'; shutil.copyfile(path, moved); path = moved
    assert c.status(path, tmp_path)['applicability'] == 'invalid'
    engine = make_engine('sqlite:///' + str(path))
    try:
        with engine.connect() as conn:
            reasons = e.reasons(conn)
            assert e.COVERAGE in reasons or e.INVALID in reasons
    finally: engine.dispose()


@pytest.mark.parametrize('claim', ['origin', 'identity', 'scope'])
def test_forged_origin_identity_scope_fail_even_with_local_pins_rewritten(seed, tmp_path, claim):
    created = runtime(seed, tmp_path); finish(created, tmp_path)
    # Exercise the origin rule after integrity verification, not just a broken hash.
    engine = make_engine('sqlite:///' + str(tmp_path / created['runtime']))
    try:
        with engine.connect() as conn: snapshot = c._snapshot(conn, created['runtime'], tmp_path)
    finally: engine.dispose()
    manifest = snapshot['manifest']
    if claim == 'origin': manifest['scope']['namespace'] = 'gmail-controlled-test'
    if claim == 'identity': manifest['scope']['integration_id'] = 'wrong-identity'
    if claim == 'scope': manifest['requested_scope']['start_anchor'] = '999'
    target = (tmp_path / created['runtime']).parent.parent
    (target/'ready.json').write_text(json.dumps(manifest))
    with sqlite3.connect(tmp_path / created['runtime']) as conn:
        records = [json.loads(x[0]) for x in conn.execute('SELECT record_json FROM gmail_recovery_steps ORDER BY sequence')]
        records[0]['binding'] = manifest
        previous = None
        for record in records:
            record['previous_sha256'] = previous; previous = digest(record)
            conn.execute('UPDATE gmail_recovery_steps SET record_json=?,record_sha256=? WHERE sequence=?',
                         (json.dumps(record),previous,record['sequence']))
    assert c.status(created['runtime'], tmp_path)['applicability'] == 'invalid'


@pytest.mark.parametrize('stage', ['owner', 'record', 'publication'])
def test_interrupted_assessment_restart_keeps_record(seed, tmp_path, monkeypatch, stage):
    created = runtime(seed, tmp_path); finish(created, tmp_path)
    original = c.write_json
    def crash(path, value):
        if (stage == 'owner' and path.name == 'owner.json') or (stage == 'record' and path.name.endswith('.assessment.json')) or (stage == 'publication' and path.name == 'index.json'):
            raise RuntimeError('Synthetic assessment interruption')
        return original(path, value)
    monkeypatch.setattr(c, 'write_json', crash)
    with pytest.raises(RuntimeError): c.assess(created['runtime'], tmp_path)
    files = {str(p):sha(p) for p in directory(created, tmp_path).glob('*.assessment.json')}
    assert c.status(created['runtime'], tmp_path)['applicability'] in {'missing', 'invalid'}
    monkeypatch.setattr(c, 'write_json', original)
    result = c.assess(created['runtime'], tmp_path)
    assert result['applicability'] == 'current' and len(result['history']) == 1
    assert all(sha(p) == h for p,h in files.items())


def test_concurrent_creation_and_restart_are_idempotent(seed, tmp_path):
    created = runtime(seed, tmp_path); finish(created, tmp_path); barrier = Barrier(2)
    def invoke(): barrier.wait(timeout=20); return c.assess(created['runtime'], tmp_path)
    with ThreadPoolExecutor(2) as pool:
        results = [x.result(timeout=90) for x in [pool.submit(invoke), pool.submit(invoke)]]
    assert results[0]['assessment_id'] == results[1]['assessment_id'] and sum(x['reused'] for x in results) == 1
    assert len(c.status(created['runtime'], tmp_path)['history']) == 1


def test_assessment_lock_does_not_resolve_a_byte_locked_leaf(seed, tmp_path, monkeypatch):
    created = runtime(seed, tmp_path); finish(created, tmp_path)
    original = Path.resolve
    def transient(path, *args, **kwargs):
        if path.parent.name == 'coverage-assessments' and path.name.endswith('.lock'):
            return Path('Z:/synthetic-outside-root')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'resolve', transient)
    assert c.assess(created['runtime'], tmp_path)['applicability'] == 'current'


def test_hardlinked_assessment_lock_is_refused(seed, tmp_path):
    created = runtime(seed, tmp_path); finish(created, tmp_path)
    dest = directory(created, tmp_path); dest.parent.mkdir(parents=True, exist_ok=True)
    original = tmp_path/'unrelated-lock'; original.write_bytes(b'protected')
    (dest.parent/('.'+dest.name+'.lock')).hardlink_to(original)
    with pytest.raises(ValueError, match='Unsafe assessment lock'): c.assess(created['runtime'], tmp_path)
    assert original.read_bytes() == b'protected' and not dest.exists()


def test_reconciliation_advance_at_publication_is_reported_outdated(seed, tmp_path, monkeypatch):
    created = runtime(seed, tmp_path); finish(created, tmp_path, 1)
    original = c.status
    def advance_then_inspect(path, root):
        finish(created, tmp_path)
        return original(path, root)
    monkeypatch.setattr(c, 'status', advance_then_inspect)
    result = c.assess(created['runtime'], tmp_path)
    assert result['applicability'] == 'outdated' and result['reason_codes'] == ['assessment_runtime_advanced']
    assert result['recorded_assessment_id'] and not result['assessment_id']
    monkeypatch.setattr(c, 'status', original)
    assert len(c.assess(created['runtime'], tmp_path)['history']) == 2


def test_restored_old_runtime_cannot_reactivate_old_assessment(seed, tmp_path):
    created = runtime(seed, tmp_path); finish(created, tmp_path, 1)
    c.assess(created['runtime'], tmp_path)
    earlier = tmp_path/'earlier-runtime.db'; shutil.copyfile(tmp_path / created['runtime'], earlier)
    finish(created, tmp_path); c.assess(created['runtime'], tmp_path)
    stored = {str(p):sha(p) for p in directory(created, tmp_path).glob('*.assessment.json')}
    shutil.copyfile(earlier, tmp_path / created['runtime'])
    result = c.status(created['runtime'], tmp_path)
    assert result['applicability'] == 'outdated' and result['reason_codes'] == ['assessment_runtime_regressed']
    assert result['assessment_id'] is None and not any(x['applicable'] for x in result['history'])
    assert c.assess(created['runtime'], tmp_path)['applicability'] == 'outdated'
    assert all(sha(p)==h for p,h in stored.items())


def test_resealed_observation_still_must_match_pinned_replay(seed, tmp_path):
    created = runtime(seed, tmp_path); finish(created, tmp_path)
    with sqlite3.connect(tmp_path / created['runtime']) as conn:
        records = [json.loads(x[0]) for x in conn.execute('SELECT record_json FROM gmail_recovery_steps ORDER BY sequence')]
        records[1]['observation']['exchange']['response']['historyId'] = '999'
        records[1]['observation']['result']['checkpoint'] = '999'
        previous = None
        for record in records:
            record['previous_sha256'] = previous; previous = digest(record)
            conn.execute('UPDATE gmail_recovery_steps SET record_json=?,record_sha256=? WHERE sequence=?',
                         (json.dumps(record),previous,record['sequence']))
    assert c.status(created['runtime'], tmp_path)['applicability'] == 'invalid'
    with pytest.raises(ValueError, match='pinned replay'): c.assess(created['runtime'], tmp_path)


@pytest.mark.parametrize('enrolled', ['pending', 'unknown'], indirect=True)
def test_uncertain_attempts_are_assessed_but_never_retried(seed, ready, tmp_path):
    created = runtime(seed, tmp_path); finish(created, tmp_path)
    before = app_rows(tmp_path / created['runtime']); result = c.assess(created['runtime'], tmp_path)
    assert result['evaluation']['evaluation_status'] == 'complete_with_gaps'
    assert 'uncertain_attempts_remain_nonretryable' in codes(result)
    engine = make_engine('sqlite:///' + str(tmp_path / created['runtime']))
    try:
        with pytest.raises(ValueError, match='Reconcile'): reserve_attempt(engine, ready[0]['outbox_id'])
    finally: engine.dispose()
    assert app_rows(tmp_path / created['runtime']) == before


def test_retained_ambiguous_feedback_is_not_hidden_by_clean_new_run(db, ready, api, service, tmp_path, monkeypatch):
    from app.gmail_mailbox import ingest_message
    from test_adoption_recovery import make_case, decide, run, bundle
    from app.adoption_inventory import database
    g.set_controls(db, enabled=True, paused=False, root=tmp_path); dispatch(db, ready, api, tmp_path)
    response = reply_resource(db, headers=False)
    with db.begin() as conn:
        row = dict(conn.execute(select(s.gmail_control)).mappings().one())
        assert ingest_message(conn, row, response, 123) == 'ambiguous'
    g.set_controls(db, enabled=False, paused=True, root=tmp_path)
    case = make_case(db, api, service, tmp_path, monkeypatch)
    path = bundle(run(case, decide(case, tmp_path), tmp_path), tmp_path)
    result = e.enroll(path, sha(path), 'enrolled', tmp_path)
    partition = next(x for x in result['partitions'] if x['namespace'] == 'mocked-api')
    row = database((tmp_path / partition['database']))['rows']['gmail_control'][0]
    created = runtime((result, partition, row), tmp_path); finish(created, tmp_path)
    assessed = c.assess(created['runtime'], tmp_path)
    assert assessed['evaluation']['evaluation_status'] == 'complete_with_gaps'
    assert 'retained_ambiguous_feedback' in codes(assessed)


def test_cli_summary_is_content_free_and_uses_real_assessment_path(seed, tmp_path, monkeypatch):
    import app.cli as cli
    original = cli._recovery_result
    monkeypatch.setattr(cli, '_recovery_result', lambda fn,*a,**kw: original(fn,*a,**kw,root=tmp_path))
    created = runtime(seed, tmp_path); finish(created, tmp_path)
    monkeypatch.chdir(tmp_path)  # Commands run from the project folder, so printed project paths work as typed.
    runner = CliRunner()
    assessed = runner.invoke(app, ['mailbox-coverage-assess', '--runtime', created['runtime']])
    assert assessed.exit_code == 0, assessed.output
    checked = runner.invoke(app, ['mailbox-coverage-status', '--runtime', created['runtime']])
    assert checked.exit_code == 0 and json.loads(checked.output)['applicability'] == 'current'
    assert all(word not in checked.output for word in ['"raw"', '"recipient"', '"body"', '"pageToken"'])


def test_changed_labels_keep_canonical_ambiguity_and_new_optout_effects(seed, db, tmp_path):
    anchor = seed[2]['history_id']; response = reply_resource(db, body='please unsubscribe me')
    first = {**response, 'labelIds': ['SENT']}
    created = runtime(seed, tmp_path, [profile(), hist(anchor, ids=['reply1'], next_token='p2'),
        exchange('message', first, id='reply1'), hist(anchor, '102', ids=['reply1'], token='p2'),
        exchange('message', response, id='reply1')])
    finish(created, tmp_path); before = app_rows(tmp_path / created['runtime'])
    assessed = c.assess(created['runtime'], tmp_path)
    assert assessed['applicability'] == 'current'
    assert assessed['evaluation']['technical_run_complete']
    assert assessed['evaluation']['evaluation_status'] == 'complete_with_gaps'
    assert 'ambiguous_feedback' in codes(assessed)
    assert len(before['gmail_mailbox_messages']) == 1
    assert before['gmail_mailbox_messages'][0]['classification'] == 'ambiguous'
    assert len(before['suppressions']) == len(before['gmail_contact_holds']) == 1
    assert app_rows(tmp_path / created['runtime']) == before
