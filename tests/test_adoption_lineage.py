import copy
import json
from pathlib import Path

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from app.paths import portable
from app import adoption as a, adoption_lineage as lineage, gmail_mailbox as box, gmail_delivery as g, schema as s
from app.adoption_inventory import database, inventory, sha
from app.cli import app
from app.db import make_engine, snapshot_sqlite
from app.gmail_api import GmailAPIError
from app.gmail_stops import record_stop
from app.outbox import reserve_attempt
from app.policy import blocked_reasons
from test_adoption import plan, integration_config
from test_gmail import db, integration, ready, api, service, draft, approved_package, configured, concept, pilot, dispatch
from test_gmail_stops import stop_case


def transition(db, api, service, root, monkeypatch):
    """Capture a synthetic execution, never reconstruct evidence for private data."""
    g.set_controls(db, enabled=False, paused=True, root=root)
    old_path = root / 'old.db'
    snapshot_sqlite(db.url.database, old_path)
    before = database(old_path)
    old = before['rows']['gmail_control'][0]
    tick = old['last_observed_at'] + 10
    monkeypatch.setattr(box.time, 'time', lambda: tick)
    response = {'historyId': '12', 'history': []}
    def history(kwargs):
        assert kwargs['startHistoryId'] == old['history_id']
        return response
    service.handlers[('history', 'list')] = history
    box.poll_mailbox(db, api, root)
    after = database(Path(db.url.database))
    new = after['rows']['gmail_control'][0]
    poll = next(p for p in after['rows']['gmail_poll_runs'] if p not in before['rows']['gmail_poll_runs'])
    receipt = {'version': 1, 'kind': 'completed-empty-history-poll', 'identity': old['integration_id'],
               'evidence_kind': old['evidence_kind'], 'predecessor_control_sha256': lineage.digest(old),
               'successor_control_sha256': lineage.digest(new), 'poll_run': poll,
               'profile': {'emailAddress': 'hello@northwind.example.org', 'historyId': '10'},
               'request': {'start_history_id': old['history_id'], 'page_token': None}, 'response': response, 'clock': tick}
    evidence = root / 'receipt.json'
    evidence.write_text(json.dumps(receipt))
    spec = plan(root, db, [old_path])
    spec['artifact_files'] = [{'path': str(evidence), 'sha256': sha(evidence)}]
    found = inventory(spec, root)
    peers = [(src, database((root / src['path']))) for src in found['sources'] if src['evidence_kind'] == 'mocked-api']
    left = next(pair for pair in peers if pair[0]['path'] == portable(old_path, root))
    right = next(pair for pair in peers if pair[0]['path'] == portable(db.url.database, root))
    decision = {'predecessor': lineage.binding(*left), 'successor': lineage.binding(*right),
                'evidence': spec['artifact_files'][0]}
    doc = {'version': 1, 'decisions': [decision]}
    path = root / 'lineage.json'
    path.write_text(json.dumps(doc))
    return spec, doc, path, found, peers, receipt


@pytest.mark.parametrize('outcome', ['accepted', 'unknown', 'pending'])
def test_resolved_bundle_retains_controls_stops_attempts_and_quota(db, ready, api, service, stop_case, tmp_path, monkeypatch, outcome):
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
    spec, doc, path, found, peers, receipt = transition(db, api, service, tmp_path, monkeypatch)
    calls = list(service.calls)
    strict = a.rehearse(spec, 'strict', tmp_path)
    assert strict['state'] == 'blocked'
    assert {c['kind'] for c in strict['errors']} == {'divergent_history', 'no_complete_history'}
    result = a.rehearse(spec, 'proof', tmp_path, lineage_path=path)
    assert result['state'] == 'complete', result['errors']
    cat = result['catalog']
    assert cat['reserved_quota_by_namespace'] == {'mocked-api': 1}
    assert cat['resolved_control_overlaps'] == 1
    assert len(cat['lineage']['accepted_decisions']) == 1 and not cat['lineage']['unresolved']
    states = cat['lineage']['retained_states'][0]['states']
    assert len(states) == 2 and set(states) == {lineage.digest(data['rows']['gmail_control'][0]) for _, data in peers}
    selected = next(p for p in cat['selected_partitions'] if p['namespace'] == 'mocked-api')
    assert selected['source'] == doc['decisions'][0]['successor']['source_id']
    source = next(p for p in result['sources'] if p['source_id'] == selected['source'])
    engine = make_engine('sqlite:///' + str(tmp_path / source['adopted_copy']))
    try:
        with engine.connect() as conn:
            control = conn.execute(select(s.gmail_control)).mappings().one()
            assert not control['enabled'] and control['paused'] and control['review_hold']
            lead = conn.execute(select(s.leads).where(s.leads.c.id == stop_case['lead_id'])).mappings().one()
            reasons = blocked_reasons(conn, lead)
            assert any(r.startswith('Suppressed:') for r in reasons) and any(r.startswith('Reply hold:') for r in reasons)
        with pytest.raises(ValueError, match='Reconcile'): reserve_attempt(engine, ready[0]['outbox_id'])
        with pytest.raises(ValueError, match='exact dedicated'): dispatch(engine, ready, api, tmp_path)
        with pytest.raises(ValueError, match='refuses existing'):
            g.initialize_integration(engine, {**integration_config(db), 'database': source['adopted_copy']}, tmp_path)
    finally:
        engine.dispose()
    assert service.calls == calls and result['source_files_unchanged']
    assert all(r['verified'] for r in result['recovery'])
    assert a.rehearse(spec, 'proof', tmp_path, lineage_path=path)['reused']
    for src, original in peers:
        assert database((tmp_path / src['path'])) == original


@pytest.mark.parametrize('fault', ['state', 'source', 'namespace', 'identity', 'receipt_hash', 'unpinned',
                                   'response', 'profile', 'request', 'clock', 'extra_poll', 'missing_ledger',
                                   'hold', 'enabled', 'config', 'approval', 'quota', 'attempt'])
def test_invalid_or_unsupported_proofs_never_alias_controls(db, ready, api, service, tmp_path, monkeypatch, fault):
    dispatch(db, ready, api, tmp_path)
    spec, doc, path, found, peers, receipt = transition(db, api, service, tmp_path, monkeypatch)
    decision = doc['decisions'][0]
    left = next(pair for pair in peers if pair[0]['source_id'] == decision['predecessor']['source_id'])
    right = next(pair for pair in peers if pair[0]['source_id'] == decision['successor']['source_id'])
    if fault == 'state': decision['successor']['control_sha256'] = '0' * 64
    if fault == 'source': decision['predecessor']['sha256'] = '0' * 64
    if fault == 'namespace': right[0]['evidence_kind'] = 'gmail-controlled-test'
    if fault == 'identity': right[0]['identity'] = 'unrelated'
    if fault == 'unpinned': found['artifacts'] = {}
    if fault == 'response': receipt['response']['history'] = [{'id': 'unrecorded-event'}]
    if fault == 'profile': receipt['profile']['emailAddress'] = 'unrelated@example.com'
    if fault == 'request': receipt['request']['start_history_id'] = '999'
    if fault == 'clock': receipt['clock'] += 1
    if fault == 'extra_poll': right[1]['rows']['gmail_poll_runs'].append({**receipt['poll_run'], 'id': 'extra'})
    if fault == 'missing_ledger': right[1]['rows']['gmail_authorizations'] = []
    if fault == 'approval': right[1]['rows']['final_message_reviews'][0]['record_sha256'] = '0' * 64
    if fault == 'quota': right[1]['rows']['gmail_attempts'] = []
    if fault == 'attempt': right[1]['rows']['send_attempts'][0]['state'] = 'unknown'
    if fault in {'hold', 'enabled', 'config'}:
        key = {'hold': 'review_hold', 'enabled': 'enabled', 'config': 'config_sha256'}[fault]
        right[1]['rows']['gmail_control'][0][key] = '0' * 64 if fault == 'config' else 1
        decision['successor'] = lineage.binding(*right)
        receipt['successor_control_sha256'] = decision['successor']['control_sha256']
    file = (tmp_path / decision['evidence']['path'])
    file.write_text(json.dumps(receipt))
    if fault != 'receipt_hash':
        decision['evidence']['sha256'] = sha(file)
        if fault != 'unpinned': found['artifacts'][portable(file, tmp_path)] = sha(file)
    else:
        file.write_text('tampered')
    result = a.catalog(peers, doc, found['artifacts'], tmp_path)
    assert any(e['kind'] == 'invalid_lineage_decision' for e in result['conflicts']), result
    if fault not in {'namespace', 'identity'}:
        assert any(e['kind'] == 'divergent_history' for e in result['conflicts'])
        assert result['lineage']['unresolved']


def test_ambiguous_branches_and_uncovered_states_block(db, ready, api, service, tmp_path, monkeypatch):
    spec, doc, path, found, peers, receipt = transition(db, api, service, tmp_path, monkeypatch)
    right = next(pair for pair in peers if pair[0]['source_id'] == doc['decisions'][0]['successor']['source_id'])
    branch = copy.deepcopy(right)
    branch[0]['source_id'] = 'branch'
    branch[1]['rows']['gmail_control'][0]['history_id'] = '13'
    peers.append(branch)
    missing = a.catalog(peers, doc, found['artifacts'], tmp_path)
    assert missing['lineage']['unresolved'] and missing['conflicts']
    branched = copy.deepcopy(doc['decisions'][0])
    branched['successor'] = lineage.binding(*branch)
    receipt['successor_control_sha256'] = branched['successor']['control_sha256']
    receipt['response']['historyId'] = '13'
    file = tmp_path / 'branch.json'
    file.write_text(json.dumps(receipt))
    branched['evidence'] = {'path': str(file), 'sha256': sha(file)}
    doc['decisions'].append(branched)
    found['artifacts'][portable(file, tmp_path)] = sha(file)
    result = a.catalog(peers, doc, found['artifacts'], tmp_path)
    assert len(result['lineage']['accepted_decisions']) == 2
    assert 'branch' in result['lineage']['unresolved'][0]['reason']
    assert any(c['kind'] == 'no_complete_history' for c in result['conflicts'])


def test_complete_catalog_still_requires_all_peer_immutable_records(db, ready, api, service, tmp_path, monkeypatch):
    spec, doc, path, found, peers, receipt = transition(db, api, service, tmp_path, monkeypatch)
    old = next(pair for pair in peers if pair[0]['source_id'] == doc['decisions'][0]['predecessor']['source_id'])
    other = copy.deepcopy(old)
    other[0]['source_id'] = 'retained'
    other[1]['rows']['suppressions'].append({'id': 'extra', 'scope': 'email', 'target': 'stop@example.com', 'reason': 'Synthetic stop', 'created_at': 1})
    peers.append(other)
    result = a.catalog(peers, doc, found['artifacts'], tmp_path)
    assert not result['lineage']['unresolved']
    missing = next(e for e in result['conflicts'] if e['kind'] == 'no_complete_history')
    successor = doc['decisions'][0]['successor']['source_id']
    assert missing['missing_record_counts_by_source'][successor] == {'suppressions': 1}
    assert all(e.get('table') != 'gmail_control' for e in result['conflicts'])


def test_lineage_cli_restart_and_changed_evidence_fail_closed(db, ready, api, service, tmp_path, monkeypatch):
    spec, doc, path, found, peers, receipt = transition(db, api, service, tmp_path, monkeypatch)
    original = a.catalog
    def crash(*args): raise KeyboardInterrupt('Synthetic interruption')
    monkeypatch.setattr(a, 'catalog', crash)
    with pytest.raises(KeyboardInterrupt): a.rehearse(spec, 'restart', tmp_path, lineage_path=path)
    folder = tmp_path / 'output/adoption-rehearsals/restart'
    assert not list(folder.rglob('adopted.json'))
    monkeypatch.setattr(a, 'catalog', original)
    invoke = a.rehearse
    monkeypatch.setattr(a, 'rehearse', lambda spec, run, **kwargs: invoke(spec, run, tmp_path, **kwargs))
    manifest = tmp_path / 'inventory.json'
    manifest.write_text(json.dumps(spec))
    result = CliRunner().invoke(app, ['adoption-rehearse', '--manifest', str(manifest), '--run-id', 'restart', '--lineage', str(path)])
    assert result.exit_code == 0, result.output
    saved = json.loads((folder / 'report.json').read_bytes())
    assert saved['pass'] == 2 and saved['state'] == 'complete'
    (tmp_path / doc['decisions'][0]['evidence']['path']).write_text('corrupt receipt')
    # Completed reuse must not trust unchanged manifest hashes when evidence changed.
    with pytest.raises(ValueError, match='Sources changed'):
        invoke(spec, 'restart', tmp_path, lineage_path=path)
    blocked = invoke(spec, 'tampered', tmp_path, lineage_path=path)
    assert blocked['state'] == 'blocked' and not list((tmp_path / blocked['report_path']).parent.rglob('adopted.json'))


def test_original_flag_changes_cannot_hide_behind_disabled_copies(db, ready, api, service, tmp_path, monkeypatch):
    import sqlite3
    spec, doc, path, found, peers, receipt = transition(db, api, service, tmp_path, monkeypatch)
    old = (tmp_path / doc['decisions'][0]['predecessor']['path'])
    with sqlite3.connect(old) as conn: conn.execute('UPDATE gmail_control SET enabled=1')
    spec = plan(tmp_path, db, [old])
    source = next(src for src in inventory(spec, tmp_path)['sources'] if src['path'] == portable(old, tmp_path))
    doc['decisions'][0]['predecessor'] = lineage.binding(source, database(old))
    receipt['predecessor_control_sha256'] = doc['decisions'][0]['predecessor']['control_sha256']
    evidence = (tmp_path / doc['decisions'][0]['evidence']['path'])
    evidence.write_text(json.dumps(receipt))
    doc['decisions'][0]['evidence']['sha256'] = sha(evidence)
    spec['artifact_files'] = [doc['decisions'][0]['evidence']]
    path.write_text(json.dumps(doc))
    result = a.rehearse(spec, 'flags', tmp_path, lineage_path=path)
    assert result['state'] == 'blocked'
    assert any('Unsupported control change' in e.get('detail', '') for e in result['errors'])
    assert all(s['preserved'] for s in result['sources'])
    assert all(not c['enabled'] and c['paused'] for s in result['sources']
               for c in database(tmp_path / s['adopted_copy'])['rows']['gmail_control'])


@pytest.mark.parametrize('document', [{}, {'version': 1, 'decisions': [None]}, {'version': 1, 'decisions': []}])
def test_missing_or_malformed_decisions_leave_conflicts(db, ready, api, service, tmp_path, monkeypatch, document):
    spec, doc, path, found, peers, receipt = transition(db, api, service, tmp_path, monkeypatch)
    result = a.catalog(peers, document, found['artifacts'], tmp_path)
    assert result['lineage']['unresolved']
    assert any(e['kind'] == 'no_complete_history' for e in result['conflicts'])


def test_changed_decision_document_cannot_reuse_a_run(db, ready, api, service, tmp_path, monkeypatch):
    spec, doc, path, found, peers, receipt = transition(db, api, service, tmp_path, monkeypatch)
    assert a.rehearse(spec, 'bound', tmp_path, lineage_path=path)['state'] == 'complete'
    path.write_text(json.dumps({'version': 1, 'decisions': []}))
    with pytest.raises(ValueError, match='not this rehearsal'):
        a.rehearse(spec, 'bound', tmp_path, lineage_path=path)
