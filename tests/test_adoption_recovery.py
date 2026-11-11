import copy
import json
from pathlib import Path
import sqlite3

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from app.paths import portable
from app import adoption as a, adoption_recovery as r, gmail_delivery as g, schema as s
from app.adoption_inventory import database, sha
from app.adoption_lineage import digest, fingerprints
from app.cli import app
from app.db import make_engine
from app.gmail_api import GmailAPIError
from app.gmail_stops import record_stop
from app.outbox import reserve_attempt
from app.policy import blocked_reasons
from test_adoption import plan, integration_config
from test_adoption_lineage import transition
from test_gmail import db, integration, ready, api, service, draft, approved_package, configured, concept, pilot, dispatch
from test_gmail_stops import stop_case


def make_case(db, api, service, root, monkeypatch, fault=None):
    spec, _, _, _, _, _ = transition(db, api, service, root, monkeypatch)
    if fault:
        old = root / 'old.db'
        target = old if fault in {'hold', 'identity', 'namespace'} else Path(db.url.database)
        with sqlite3.connect(target) as conn:
            if fault == 'hold': conn.execute('UPDATE gmail_control SET review_hold=1')
            if fault == 'identity': conn.execute("UPDATE gmail_control SET integration_id='different-identity'")
            if fault == 'namespace': conn.execute("UPDATE gmail_control SET evidence_kind='gmail-controlled-test'")
            if fault == 'missing': conn.execute('DELETE FROM gmail_authorizations')
            if fault == 'conflict': conn.execute("UPDATE leads SET notes='Conflicting synthetic historical fact'")
        artifacts = spec['artifact_files']
        spec = plan(root, db, [old]); spec['artifact_files'] = artifacts
    report = a.rehearse(spec, 'prior', root)
    report_path = root / report['report_path']
    sources = report['inventory']['sources']
    groups = report['catalog']['lineage']['retained_states']
    chosen = next(src for src in sources if src['path'] == portable(db.url.database, root))
    group = next(item for item in groups if item['identity'] == chosen['identity'])
    candidate = next(state for state in group['states'].values() if any(x['binding']['path'] == chosen['path'] for x in state['sources']))
    pin = next(x['binding'] for x in candidate['sources'] if x['binding']['path'] == chosen['path'])
    migrated = next(item for item in report['sources'] if item['path'] == chosen['path'])
    proposal = {'version': 1, 'applied': False, 'sending_authorized': False, 'bundle_published': False,
        'inputs': {'lineage_report': {'path': portable(report_path, root), 'sha256': sha(report_path)}},
        'all_required_sources': [{k: src[k] for k in ('source_id', 'path', 'sha256', 'before')} for src in sources],
        'artifact_references': report['inventory']['artifacts'],
        'identities': [{'namespace': group['namespace'], 'identity': group['identity'], 'competing_states': group['states'],
            'proposed_candidate': {'binding': pin, 'whole_original_control': candidate['control'],
                'immutable_union_sha256': digest(sorted(fingerprints(database((root / migrated['adopted_copy'])))))}}]}
    file = root / 'proposal.json'; file.write_text(json.dumps(proposal))
    auth = {'version': 1, 'kind': 'relayed-user-conversation', 'approved': True, 'proposal_sha256': sha(file),
            'scope': 'disposable-offline-recovery-only', 'selected_controls': r.authorization_choices(proposal),
            'statement': 'Synthetic explicit user approval relayed from this test conversation; offline copies only.',
            'authenticated_operator': None}
    authorization = root / 'authorization.json'; authorization.write_text(json.dumps(auth))
    return spec, file, authorization, proposal


@pytest.fixture
def case(db, ready, api, service, tmp_path, monkeypatch):
    return make_case(db, api, service, tmp_path, monkeypatch)


def decide(case, root):
    _, file, auth, _ = case
    return r.record_decision(file, sha(file), auth, root)


def run(case, decision, root, run_id='recovered'):
    return a.rehearse(case[0], run_id, root, recovery_path=decision['decision_path'], recovery_sha256=decision['decision_sha256'])


def bundle(report, root):
    return (root / report['report_path']).parent / ('pass-' + str(report['pass'])) / 'adopted.json'


@pytest.mark.parametrize('outcome', ['accepted', 'unknown', 'pending'])
def test_recovery_keeps_stops_attempts_quotas_and_dispatch_blocked(db, ready, api, service, stop_case, tmp_path, monkeypatch, outcome):
    g.set_controls(db, enabled=True, paused=False, root=tmp_path)
    if outcome == 'unknown':
        def timeout(_): raise TimeoutError('Synthetic uncertain send')
        service.handlers[('messages', 'send')] = timeout
        with pytest.raises(GmailAPIError): dispatch(db, ready, api, tmp_path)
    else:
        dispatch(db, ready, api, tmp_path)
        if outcome == 'pending':
            with db.begin() as conn:
                conn.execute(s.attempts.update().values(state='pending'))
                conn.execute(s.outbox.update().where(s.outbox.c.id == ready[0]['outbox_id']).values(state='pending'))
                conn.execute(s.gmail_attempts.update().values(result=None, finished_at=None, provider_message_id=None,
                    provider_thread_id=None, evidence_json=None, evidence_sha256=None))
    g.set_controls(db, enabled=False, paused=True, root=tmp_path)
    record_stop(db, {**stop_case, 'action': 'suppress'}, tmp_path)
    with db.begin() as conn: conn.execute(s.gmail_control.update().values(review_hold=1))
    case = make_case(db, api, service, tmp_path, monkeypatch)
    originals = {src['path']: sha(tmp_path / src['path']) for src in case[3]['all_required_sources']}
    calls = list(service.calls)
    decision = decide(case, tmp_path)
    assert decide(case, tmp_path) == decision
    assert len(list((tmp_path / 'output/adoption-decisions').rglob('decision.json'))) == 1
    record = json.loads((tmp_path / decision['decision_path']).read_bytes())
    assert record['authorization']['record']['authenticated_operator'] is None
    assert record['authorization']['record']['kind'] == 'relayed-user-conversation'
    result = run(case, decision, tmp_path)
    assert result['state'] == 'complete', result['errors']
    path = bundle(result, tmp_path); data = json.loads(path.read_bytes())
    assert all(data[k] == v for k, v in r.CONDITIONS.items())
    assert r.validate_bundle(path, sha(path), tmp_path)['valid']
    cat = data['catalog']
    assert cat['resolved_control_overlaps'] == 0 and cat['operator_selected_control_overlaps'] == 1
    assert cat['reserved_quota_by_namespace'] == {'mocked-api': 1}
    assert cat['lineage']['unresolved'] and not cat['lineage']['accepted_decisions']
    assert len(cat['lineage']['retained_states'][0]['states']) == 2
    selected = next(p for p in data['partitions'] if p['namespace'] == 'mocked-api')
    engine = make_engine('sqlite:///' + str(tmp_path / selected['database']))
    try:
        with engine.connect() as conn:
            controls = conn.execute(select(s.gmail_control)).mappings().one()
            assert not controls['enabled'] and controls['paused'] and controls['review_hold']
            lead = conn.execute(select(s.leads).where(s.leads.c.id == stop_case['lead_id'])).mappings().one()
            reasons = blocked_reasons(conn, lead)
            assert any(x.startswith('Suppressed:') for x in reasons) and any(x.startswith('Reply hold:') for x in reasons)
        with pytest.raises(ValueError, match='Reconcile'): reserve_attempt(engine, ready[0]['outbox_id'])
        with pytest.raises(ValueError, match='exact dedicated'): dispatch(engine, ready, api, tmp_path)
        with pytest.raises(ValueError, match='refuses existing'):
            g.initialize_integration(engine, {**integration_config(db), 'database': selected['database']}, tmp_path)
    finally: engine.dispose()
    assert run(case, decision, tmp_path)['reused']
    assert all(sha(tmp_path / p) == h for p, h in originals.items()) and service.calls == calls
    assert all(x['verified'] for x in result['recovery'])


@pytest.mark.parametrize('fault', ['absent', 'denied', 'wrong_hash', 'wrong_selection', 'identity_claim', 'scope', 'changed_proposal', 'changed_source'])
def test_invalid_authorization_never_records_decision(case, tmp_path, fault):
    _, file, auth_path, proposal = case
    approved_hash = sha(file)
    auth = json.loads(auth_path.read_bytes())
    if fault == 'absent': auth_path.unlink()
    if fault == 'denied': auth['approved'] = False
    if fault == 'wrong_hash': auth['proposal_sha256'] = '0' * 64
    if fault == 'wrong_selection': auth['selected_controls'][0]['control_sha256'] = '0' * 64
    if fault == 'identity_claim': auth['authenticated_operator'] = 'Invented authenticated identity'
    if fault == 'scope': auth['scope'] = 'operational-enrollment'
    if fault == 'changed_proposal': file.write_text(json.dumps({**proposal, 'extra': 'changed'}))
    if fault == 'changed_source':
        with sqlite3.connect(tmp_path / proposal['all_required_sources'][0]['path']) as conn:
            conn.execute('CREATE TABLE unexpected (id INTEGER)')
    if fault != 'absent': auth_path.write_text(json.dumps(auth))
    with pytest.raises((ValueError, OSError)): r.record_decision(file, approved_hash, auth_path, tmp_path)
    assert not list((tmp_path / 'output/adoption-decisions').rglob('decision.json'))


@pytest.mark.parametrize('fault', ['hold', 'missing', 'conflict'])
def test_recovery_rejects_other_control_and_immutable_conflicts(db, ready, api, service, tmp_path, monkeypatch, fault):
    case = make_case(db, api, service, tmp_path, monkeypatch, fault)
    with pytest.raises(ValueError): decide(case, tmp_path)


@pytest.mark.parametrize('field', ['identity', 'evidence_kind'])
def test_proposal_cannot_relabel_selected_identity(case, tmp_path, field):
    _, path, auth_path, proposal = case
    proposal['identities'][0]['proposed_candidate']['binding'][field] = 'different-identity'
    path.write_text(json.dumps(proposal))
    auth = json.loads(auth_path.read_bytes()); auth['proposal_sha256'] = sha(path)
    auth['selected_controls'] = r.authorization_choices(proposal); auth_path.write_text(json.dumps(auth))
    with pytest.raises(ValueError, match='identity/hash'): decide(case, tmp_path)


def test_labels_are_not_source_identity_and_inventory_must_be_complete(case, tmp_path, monkeypatch):
    decision = decide(case, tmp_path)
    original = a.inventory
    def renamed(*args):
        found = original(*args)
        for i, source in enumerate(reversed(found['sources'])): source['source_id'] = 'new' + str(i)
        return found
    monkeypatch.setattr(a, 'inventory', renamed)
    result = run(case, decision, tmp_path)
    assert result['state'] == 'complete', result['errors']
    choice = result['catalog']['recovery']['selections'][0]
    assert choice['source'].startswith('new')
    assert choice['approved_binding']['path'] == choice['current_binding']['path']
    assert choice['approved_binding']['source_id'] != choice['source']
    def omitted(*args):
        found = original(*args); found['sources'].pop(); return found
    monkeypatch.setattr(a, 'inventory', omitted)
    with pytest.raises(ValueError, match='inventory differs'): run(case, decision, tmp_path, 'omitted')


@pytest.mark.parametrize('fault', ['missing_metadata', 'coverage', 'lineage', 'sendable', 'partition', 'catalog', 'decision_copy', 'fresh_poll', 'duplicate_label'])
def test_bundle_validation_rejects_missing_or_tampered_coverage(case, tmp_path, fault):
    decision = decide(case, tmp_path); result = run(case, decision, tmp_path)
    path = bundle(result, tmp_path); data = json.loads(path.read_bytes())
    if fault == 'missing_metadata': del data['recovery']
    if fault == 'coverage': data['mailbox_coverage'] = 'resolved'
    if fault == 'lineage': data['recovery']['historical_lineage'] = 'proven'
    if fault == 'sendable': data['sendable'] = True
    if fault == 'partition': data['partitions'][0]['source'] = 'invented'
    if fault == 'catalog': data['catalog']['reserved_quota_by_namespace'] = {'mocked-api': 0}
    if fault == 'duplicate_label': data['recovery']['sources'][1]['source_id'] = data['recovery']['sources'][0]['source_id']
    if fault == 'decision_copy':
        (tmp_path / next(c['path'] for c in data['recovery']['input_copies'] if c['name'] == 'decision')).write_text('{}')
    if fault == 'fresh_poll':
        record = next(c for c in data['recovery']['sources'] if database((tmp_path / c['adopted_copy']))['rows']['gmail_control'])
        with sqlite3.connect(tmp_path / record['adopted_copy']) as conn: conn.execute('UPDATE gmail_control SET last_poll_at=last_poll_at+1000')
        record['copy_sha256'] = sha(tmp_path / record['adopted_copy'])
    # Even rehashing untrusted metadata cannot waive semantic requirements.
    if 'recovery' in data:
        info = data['recovery']; info['catalog_sha256'] = digest(data['catalog']); info['partitions_sha256'] = digest(data['partitions'])
        info['record_sha256'] = digest({k: v for k, v in info.items() if k != 'record_sha256'})
    path.write_text(json.dumps(data))
    with pytest.raises((ValueError, KeyError)): r.validate_bundle(path, sha(path), tmp_path)
    with pytest.raises(ValueError, match='output changed'): run(case, decision, tmp_path)


def test_decision_tampering_staleness_and_mixed_modes_block(case, tmp_path):
    decision = decide(case, tmp_path)
    with pytest.raises(ValueError, match='cannot be mixed'):
        a.rehearse(case[0], 'mixed', tmp_path, lineage_path=tmp_path/'anything.json',
                   recovery_path=decision['decision_path'], recovery_sha256=decision['decision_sha256'])
    file = (tmp_path / decision['decision_path']); record = json.loads(file.read_bytes())
    record['conditions']['mailbox_coverage'] = 'resolved'
    record['record_sha256'] = digest({k: v for k, v in record.items() if k != 'record_sha256'})
    file.write_text(json.dumps(record))
    with pytest.raises(ValueError, match='Pinned recovery input changed'): run(case, decision, tmp_path)
    with pytest.raises(ValueError, match='conflicting recovery decision'): decide(case, tmp_path)


@pytest.mark.parametrize('changed', ['authorization', 'proposal', 'source', 'artifact'])
def test_decision_becomes_stale_if_bound_inputs_change(case, tmp_path, changed):
    decision = decide(case, tmp_path)
    if changed == 'authorization': case[2].write_text('{}')
    if changed == 'proposal': case[1].write_text('{}')
    if changed == 'source':
        with sqlite3.connect(tmp_path / case[3]['all_required_sources'][0]['path']) as conn:
            conn.execute('CREATE TABLE unexpected (id INTEGER)')
    if changed == 'artifact': (tmp_path / next(iter(case[3]['artifact_references']))).write_bytes(b'changed')
    with pytest.raises((ValueError, OSError)): run(case, decision, tmp_path)
    assert not (tmp_path / 'output/adoption-rehearsals/recovered').exists()


def test_decision_publication_is_exclusive_and_restartable(case, tmp_path, monkeypatch):
    original = r.os.link
    def crash(*args): raise KeyboardInterrupt('Synthetic interruption before decision publication')
    monkeypatch.setattr(r.os, 'link', crash)
    with pytest.raises(KeyboardInterrupt): decide(case, tmp_path)
    assert not list((tmp_path / 'output/adoption-decisions').rglob('decision.json'))
    monkeypatch.setattr(r.os, 'link', original)
    decision = decide(case, tmp_path)
    assert decide(case, tmp_path) == decision
    assert len(list((tmp_path / 'output/adoption-decisions').rglob('decision.json'))) == 1


def test_interrupted_publication_retains_decision_and_restarts(case, tmp_path, monkeypatch):
    decision = decide(case, tmp_path); original = r.validate_bundle
    def crash(*args): raise KeyboardInterrupt('Synthetic interruption before publication')
    monkeypatch.setattr(r, 'validate_bundle', crash)
    with pytest.raises(KeyboardInterrupt): run(case, decision, tmp_path)
    directory = tmp_path / 'output/adoption-rehearsals/recovered'
    assert not list(directory.rglob('adopted.json'))
    assert list(directory.rglob('pending-bundle.json'))
    assert decide(case, tmp_path) == decision
    monkeypatch.setattr(r, 'validate_bundle', original)
    result = run(case, decision, tmp_path)
    assert result['pass'] == 2 and result['state'] == 'complete'
    assert run(case, decision, tmp_path)['reused']


def test_cli_records_rehearses_and_validates_offline(case, tmp_path, monkeypatch):
    record, rehearse, validate = r.record_decision, a.rehearse, r.validate_bundle
    monkeypatch.setattr(r, 'record_decision', lambda p, h, auth: record(p, h, auth, tmp_path))
    monkeypatch.setattr(a, 'rehearse', lambda spec, run, **kw: rehearse(spec, run, tmp_path, **kw))
    monkeypatch.chdir(tmp_path)  # Commands run from the project folder, so printed project paths work as typed.
    runner = CliRunner()
    result = runner.invoke(app, ['adoption-record-recovery', '--proposal', str(case[1]), '--proposal-sha256', sha(case[1]), '--authorization', str(case[2])])
    assert result.exit_code == 0, result.output
    decision = json.loads(result.stdout)
    manifest = tmp_path / 'manifest.json'; manifest.write_text(json.dumps(case[0]))
    result = runner.invoke(app, ['adoption-rehearse', '--manifest', str(manifest), '--run-id', 'cli',
        '--recovery-decision', decision['decision_path'], '--recovery-sha256', decision['decision_sha256']])
    assert result.exit_code == 0, result.output
    report = json.loads((tmp_path / json.loads(result.stdout)['report_path']).read_bytes()); path = bundle(report, tmp_path)
    monkeypatch.setattr(r, 'validate_bundle', lambda p, h: validate(p, h, tmp_path))
    result = runner.invoke(app, ['adoption-validate-recovery-bundle', '--bundle', str(path), '--sha256', sha(path)])
    assert result.exit_code == 0 and json.loads(result.stdout)['sendable'] is False


def test_concurrent_decision_recording_reuses_one_record(case, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    start = Barrier(2)
    def invoke():
        start.wait(timeout=10)
        return decide(case, tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(invoke) for _ in range(2)]
        results = [f.result(timeout=20) for f in futures]
    assert results[0] == results[1]
    assert len(list((tmp_path / 'output/adoption-decisions').rglob('decision.json'))) == 1


@pytest.mark.parametrize('recovery', [False, True])
def test_concurrent_run_claim_waits_for_complete_ownership(case, tmp_path, monkeypatch, recovery):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    decision = decide(case, tmp_path) if recovery else None
    target = tmp_path / 'output/adoption-rehearsals/concurrent'
    claim = target.parent / '.concurrent.claim.lock'
    owner_pending, release, second_arrived = Event(), Event(), Event()
    write, lock = a.write_json, a.local_lock
    def delayed_owner(path, value):
        if path == target / 'owner.json':
            owner_pending.set()
            assert release.wait(timeout=15)
        return write(path, value)
    def observed_lock(path, *args, **kwargs):
        if path == claim and owner_pending.is_set():
            second_arrived.set()
        return lock(path, *args, **kwargs)
    monkeypatch.setattr(a, 'write_json', delayed_owner)
    monkeypatch.setattr(a, 'local_lock', observed_lock)
    def invoke(second=False):
        try:
            return run(case, decision, tmp_path, 'concurrent') if recovery else a.rehearse(case[0], 'concurrent', tmp_path)
        finally:
            if second:
                second_arrived.set()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(invoke)
        assert owner_pending.wait(timeout=15)
        second = pool.submit(invoke, True)
        try:
            assert second_arrived.wait(timeout=15)
        finally:
            release.set()
        one, two = first.result(timeout=20), second.result(timeout=20)
    if recovery:
        assert one['state'] == two['state'] == 'complete'
        assert one['pass'] == two['pass'] == 1
        assert sum(bool(r.get('reused')) for r in (one, two)) == 1
        assert r.validate_bundle(bundle(two, tmp_path), sha(bundle(two, tmp_path)), tmp_path)['valid']
    else:
        assert one['state'] == two['state'] == 'blocked'
        assert sorted(r['pass'] for r in (one, two)) == [1, 2]
        assert not list(target.rglob('adopted.json'))
