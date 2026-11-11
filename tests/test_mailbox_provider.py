import copy
import json
from pathlib import Path
import socket
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from app import mailbox_recovery as r, mailbox_provider as p, coverage as c, enrollment as e, schema as s, gmail_delivery as g
from app.adoption_lineage import digest
from app.adoption_inventory import sha
from app.db import make_engine
from app.gmail_api import GmailAPI
from app.gmail_transport import GmailRESTService
from app.cli import app
from app.policy import blocked_reasons
from app.outbox import reserve_attempt
from test_coverage import spare, seed
from test_mailbox_recovery import enrolled, app_rows
from test_gmail import db, integration, ready, api, service, draft, approved_package, configured, concept, pilot, dispatch, reply_resource, ScriptedGmail


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def denied(*a, **k): pytest.fail('Network prohibited in provider integration tests')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(socket.socket, 'connect_ex', denied)
    monkeypatch.setattr(socket, 'create_connection', denied)
    monkeypatch.setattr(socket, 'getaddrinfo', denied)


def create(seed, tmp_path, name='provider'):
    return r.create_provider(seed[0]['workspace'], seed[1]['source'], 'hello@northwind.example.org', name, tmp_path)


def client():
    service = ScriptedGmail()
    service.handlers[(None, 'getProfile')] = lambda _: {'emailAddress': 'hello@northwind.example.org', 'historyId': '100'}
    service.handlers[('history', 'list')] = lambda _: {'historyId': '101'}
    return GmailAPI(service, enabled=True, mocked=True), service


def finish(created, api, tmp_path, steps=100):
    return r.resume(created['runtime'], steps, tmp_path, api=api)


def journal(created, root):
    with sqlite3.connect(root / created['runtime']) as conn:
        return [json.loads(x[0]) for x in conn.execute('SELECT record_json FROM gmail_recovery_steps ORDER BY sequence')]


def error(status):
    exc = RuntimeError('sensitive mocked transport error must not be recorded')
    exc.resp = SimpleNamespace(status=status)
    raise exc


def test_adapter_to_assessment_and_all_guards(seed, spare, ready, tmp_path):
    created = create(seed, tmp_path); reader, service = client()
    assert created['execution'] == 'gmail-client-mocked'
    manifest = r._manifest(created['runtime'], tmp_path)
    assert manifest['fixture'] is None and not list((tmp_path / created['runtime']).parent.glob('replay.json'))
    original = app_rows(tmp_path / created['runtime']); original_hash = sha(tmp_path / seed[1]['database'])
    first = c.assess(created['runtime'], tmp_path)
    partial = finish(created, reader, tmp_path, 1)
    assert partial['provider_pending'] == 'response' and partial['calls'] == 0
    assert c.status(created['runtime'], tmp_path)['applicability'] == 'outdated'
    result = finish(created, reader, tmp_path)
    assert result['reconciliation_complete'] and not result['coverage_cleared']
    assessment = c.assess(created['runtime'], tmp_path)
    assert assessment['applicability'] == 'current'
    assert assessment['evaluation']['evaluation_status'] == 'technically_complete'
    assert not assessment['evaluation']['real_mailbox_coverage_verified']
    assert assessment['assessment_id'] != first['assessment_id'] and len(assessment['history']) == 2
    assert c.assess(created['runtime'], tmp_path)['reused']
    before_calls = list(service.calls); before_runtime = sha(tmp_path / created['runtime'])
    assert finish(created, reader, tmp_path)['reconciliation_complete']
    assert sha(tmp_path / created['runtime']) == before_runtime
    assert service.calls == before_calls
    assert [x[:2] for x in service.calls] == [(None,'getProfile'), (None,'getProfile'), ('history','list')]
    assert service.calls[-1][2] == {'userId':'me','startHistoryId':seed[2]['history_id'],'maxResults':50}
    engine = make_engine('sqlite:///' + str(tmp_path / created['runtime']))
    try:
        with engine.connect() as conn:
            lead = conn.execute(select(s.leads)).mappings().first()
            assert e.COVERAGE in blocked_reasons(conn, lead, root=tmp_path)
        with pytest.raises(ValueError, match='coverage unresolved'): reserve_attempt(engine, spare)
        with pytest.raises(g.GmailBlocked, match='coverage unresolved'): dispatch(engine, ready, reader, tmp_path)
        assert app_rows(tmp_path / created['runtime']) == original
        with engine.begin() as conn: conn.execute(s.gmail_control.update().values(enabled=1,paused=0,last_poll_at=9999999999))
        with pytest.raises(ValueError, match='prohibited'): reserve_attempt(engine, spare)
        with pytest.raises(g.GmailBlocked, match='prohibited'): dispatch(engine, ready, reader, tmp_path)
    finally: engine.dispose()
    assert service.calls == before_calls and sha(tmp_path / seed[1]['database']) == original_hash


@pytest.mark.parametrize('when', ['initial', 'resume'])
def test_wrong_account_refused_before_resource_requests(seed, tmp_path, when):
    created = create(seed, tmp_path); reader, service = client()
    if when == 'resume': finish(created, reader, tmp_path, 2)
    service.handlers[(None,'getProfile')] = lambda _: {'emailAddress':'wrong@example.test','historyId':'100'}
    before = app_rows(tmp_path / created['runtime']); result = finish(created, reader, tmp_path)
    assert result['run_state'] == 'blocked' and app_rows(tmp_path / created['runtime']) == before
    assert all(name == 'getProfile' for _,name,_ in service.calls)
    assert c.assess(created['runtime'], tmp_path)['evaluation']['evaluation_status'] == 'invalid'


@pytest.mark.parametrize('mocked', [False, True])
def test_real_transport_never_loads_credentials(seed, tmp_path, mocked, monkeypatch):
    created = create(seed, tmp_path)
    token = tmp_path/'never-read.json'
    real = GmailRESTService(token, enabled=True)
    monkeypatch.setattr(real, '_execute', lambda *a: pytest.fail('Real transport reached'))
    before = sha(tmp_path / created['runtime'])
    with pytest.raises(ValueError): finish(created, GmailAPI(real, enabled=True, mocked=mocked), tmp_path)
    assert sha(tmp_path / created['runtime']) == before and not token.exists()


def test_cli_cannot_activate_provider_access(seed, tmp_path, monkeypatch):
    import app.cli as cli
    original = cli._recovery_result
    monkeypatch.setattr(cli, '_recovery_result', lambda fn,*a,**kw: original(fn,*a,**kw,root=tmp_path))
    monkeypatch.chdir(tmp_path)  # Commands run from the project folder, so printed project paths work as typed.
    runner = CliRunner()
    result = runner.invoke(app, ['mailbox-provider-start','--workspace',seed[0]['workspace'],
        '--source',seed[1]['source'],'--expected-mailbox','hello@northwind.example.org','--run-id','cli-provider'])
    assert result.exit_code == 0, result.output
    created = json.loads(result.output)
    refused = runner.invoke(app, ['mailbox-recovery-resume','--runtime',created['runtime']])
    assert refused.exit_code == 1 and 'blocked' in refused.output
    assert journal(created, tmp_path)[-1]['state']['calls'] == 0


def page(end, ids=(), token=None, deleted=()):
    value = {'historyId':end, 'history':[{'id':end,
        'messagesAdded':[{'message':{'id':i}} for i in ids],
        'messagesDeleted':[{'message':{'id':i}} for i in deleted]}]}
    if token: value['nextPageToken'] = token
    return value


@pytest.mark.parametrize('variant', ['overlap', 'labels', 'conflict'])
def test_paginated_feedback_and_conflicts(seed, db, tmp_path, variant):
    created = create(seed, tmp_path); reader, service = client()
    response = reply_resource(db, body='please unsubscribe me'); seen = []
    def history(args):
        seen.append(args.copy())
        return page('101' if len(seen)==1 else '102', ['reply1'], 'p2' if len(seen)==1 else None)
    resources = [response, response]
    if variant == 'labels': resources[0] = {**response,'labelIds':['SENT']}
    if variant == 'conflict': resources[1] = reply_resource(db, body='different evidence')
    service.handlers[('history','list')] = history
    service.handlers[('messages','get')] = lambda args: resources.pop(0)
    before = app_rows(tmp_path / created['runtime']); result = finish(created, reader, tmp_path)
    assert result['reconciliation_complete'] and result['observations'] == 2
    assert seen[1]['pageToken']=='p2' and seen[0]['startHistoryId']==seen[1]['startHistoryId']==seed[2]['history_id']
    after = app_rows(tmp_path / created['runtime']); assessed = c.assess(created['runtime'], tmp_path)
    assert assessed['applicability']=='current' and assessed['evaluation']['technical_run_complete']
    assert assessed['evaluation']['evaluation_status']=={'overlap':'technically_complete','labels':'complete_with_gaps','conflict':'conflicting'}[variant]
    assert len(after['suppressions']) == len(after['gmail_contact_holds']) == 1
    assert len(after['gmail_mailbox_messages']) == (2 if variant=='conflict' else 1)
    if variant=='labels': assert after['gmail_mailbox_messages'][0]['classification']=='ambiguous'
    if variant=='conflict': assert result['review_hold'] and result['conflicts']==1
    for table in ['send_attempts','gmail_attempts','gmail_authorizations','final_message_reviews','owner_test_reviews','eligibility']:
        assert after[table]==before[table]


def test_expired_cursor_scan_changes_and_catchup(seed, db, tmp_path):
    created = create(seed,tmp_path); reader,service = client(); clock=['100']; lists=[]; histories=[]
    response=reply_resource(db)
    service.handlers[(None,'getProfile')] = lambda _: {'emailAddress':'hello@northwind.example.org','historyId':clock[0]}
    def history(args):
        histories.append(args.copy())
        if args['startHistoryId']==seed[2]['history_id']: clock[0]='200'; error(404)
        assert args['startHistoryId']=='200'
        return page('205',['reply1'],deleted=['gone'])
    def listing(args):
        lists.append(args.copy()); clock[0]='205'  # New mail while the full scan is in progress.
        return {'messages':[{'id':'gone'}],'nextPageToken':'next'} if 'pageToken' not in args else {}
    service.handlers[('history','list')]=history;service.handlers[('messages','list')]=listing
    service.handlers[('messages','get')]=lambda args: error(404) if args['id']=='gone' else response
    result=finish(created,reader,tmp_path)
    assert result['reconciliation_complete'] and result['fallback_scans']==1 and result['missing']==2
    assert result['observed_ranges']==[{'start':'200','end':'205','mode':'catchup'}]
    assert lists[0]=={'userId':'me','maxResults':50,'includeSpamTrash':True}
    assert lists[1]['pageToken']=='next'
    assessed=c.assess(created['runtime'],tmp_path)
    assert assessed['evaluation']['evaluation_status']=='complete_with_gaps'
    assert not assessed['evaluation']['requested_history_interval_observed']
    assert app_rows(tmp_path / created['runtime'])['gmail_contact_holds']
    assert not assessed['coverage_cleared']


@pytest.mark.parametrize('fault', ['history_error','profile_error','malformed','partial','secret_fields','bad_profile','missing'])
def test_errors_partial_evidence_and_bounds(seed, tmp_path, fault):
    created=create(seed,tmp_path);reader,service=client()
    if fault=='history_error': service.handlers[('history','list')]=lambda _:error(503)
    if fault=='profile_error': service.handlers[(None,'getProfile')]=lambda _:error(404)
    if fault=='malformed':service.handlers[('history','list')]=lambda _:{'historyId':'101','history':None}
    if fault=='partial':service.handlers[('history','list')]=lambda _:page('101',['missing'])
    if fault=='secret_fields':service.handlers[('history','list')]=lambda _:{'historyId':'101','access_token':'SECRET-DO-NOT-PERSIST'}
    if fault=='bad_profile':service.handlers[(None,'getProfile')]=lambda _:{'emailAddress':'hello@northwind.example.org'}
    if fault=='missing':
        service.handlers[('history','list')]=lambda _:page('101',['missing'])
        service.handlers[('messages','get')]=lambda _:error(404)
    before=app_rows(tmp_path / created['runtime']);result=finish(created,reader,tmp_path,4 if fault=='partial' else 100)
    expected='exhausted' if fault.endswith('error') else 'incomplete' if fault=='partial' else 'complete' if fault=='missing' else 'blocked'
    assert result['run_state']==expected
    assessed=c.assess(created['runtime'],tmp_path)
    assert assessed['evaluation']['evaluation_status']==('complete_with_gaps' if fault=='missing' else 'invalid' if expected=='blocked' else 'incomplete')
    assert app_rows(tmp_path / created['runtime'])==before
    raw=json.dumps(journal(created, tmp_path))
    assert 'SECRET-DO-NOT-PERSIST' not in raw and 'sensitive mocked transport error' not in raw
    if fault=='profile_error':
        assert result['fallback_scans']==0 and result['missing']==0
        assert len(service.calls)==3
    if fault=='partial':
        assert result['pending_resources']==1 and result['cursor']==seed[2]['history_id']
        service.handlers[('messages','get')]=lambda _:error(404)
        assert finish(created,reader,tmp_path)['reconciliation_complete']


@pytest.mark.parametrize('boundary', ['after_request_persisted','after_response_received','after_response_persisted',
    'before_ingestion','after_ingestion_before_commit','after_ingestion_commit'])
def test_restart_at_each_boundary_preserves_feedback(seed, db, tmp_path, monkeypatch, boundary):
    created=create(seed,tmp_path);reader,service=client();response=reply_resource(db,body='please unsubscribe me')
    service.handlers[('history','list')]=lambda _:page('101',['reply1'])
    service.handlers[('messages','get')]=lambda _:response
    crashed=[]
    def interrupt(name):
        at_message = service.calls and service.calls[-1][:2]==('messages','get')
        if name=='after_request_persisted': at_message=journal(created, tmp_path)[-1]['observation']['request']['method']=='message'
        if name==boundary and at_message and not crashed:
            crashed.append(True);raise RuntimeError('Synthetic boundary interruption')
    monkeypatch.setattr(p,'_boundary',interrupt)
    with pytest.raises(RuntimeError,match='Synthetic boundary'):finish(created,reader,tmp_path)
    before=journal(created, tmp_path)
    monkeypatch.setattr(p,'_boundary',lambda _:None)
    assert finish(created,reader,tmp_path)['reconciliation_complete']
    assert journal(created, tmp_path)[:len(before)]==before
    assert sum(x[:2]==('messages','get') for x in service.calls)==(2 if boundary=='after_response_received' else 1)
    rows=app_rows(tmp_path / created['runtime'])
    assert len(rows['gmail_mailbox_messages'])==len(rows['suppressions'])==len(rows['gmail_contact_holds'])==1
    assessed=c.assess(created['runtime'],tmp_path)
    assert assessed['applicability']=='current' and assessed['evaluation']['technical_run_complete']
    assert not assessed['coverage_cleared']


def test_interrupted_requests_exhaust_and_concurrent_resume_serializes(seed,tmp_path,monkeypatch):
    created=create(seed,tmp_path);reader,service=client()
    def crash(name):
        if name=='after_request_persisted':raise RuntimeError('before request')
    monkeypatch.setattr(p,'_boundary',crash)
    for _ in range(3):
        with pytest.raises(RuntimeError):finish(created,reader,tmp_path)
    monkeypatch.setattr(p,'_boundary',lambda _:None)
    result=finish(created,reader,tmp_path)
    assert result['run_state']=='exhausted' and not service.calls
    assert c.assess(created['runtime'],tmp_path)['evaluation']['evaluation_status']=='incomplete'
    other=create(seed,tmp_path,'concurrent');barrier=Barrier(2)
    def invoke():barrier.wait(timeout=20);return finish(other,reader,tmp_path)
    with ThreadPoolExecutor(2) as pool:
        results=[f.result(timeout=120) for f in [pool.submit(invoke),pool.submit(invoke)]]
    assert all(x['reconciliation_complete'] for x in results) and len(service.calls)==3
    assert c.assess(other['runtime'],tmp_path)['applicability']=='current'


@pytest.mark.parametrize('fault', ['origin','clock','response_hash','identity','classification','missing_receipt','empty_failure'])
def test_corrupt_provider_evidence_fails_closed(seed,db,tmp_path,fault):
    created=create(seed,tmp_path);reader,service=client();response=reply_resource(db)
    service.handlers[('history','list')]=lambda _:page('101',['reply1'])
    service.handlers[('messages','get')]=lambda _:response
    finish(created,reader,tmp_path);c.assess(created['runtime'],tmp_path)
    records=journal(created, tmp_path)
    envelope=next(x['observation']['envelope'] for x in records if x['observation']['kind']=='provider_response')
    if fault=='origin':envelope['binding']={**envelope['binding'],'origin':'authenticated-real'}
    if fault=='clock':envelope['observed_at_ns']=1
    if fault=='response_hash':envelope['response_sha256']='0'*64
    if fault=='identity':
        envelope['payload']['profile']['emailAddress']='wrong@example.test'
        envelope['response_sha256']=digest(envelope['payload'])
    if fault=='empty_failure':
        envelope['payload']['failure']=''
        envelope['response_sha256']=digest(envelope['payload'])
    if fault=='classification':
        event=next(x for x in records if x['observation']['kind']=='provider_applied' and x['observation']['request']['method']=='message')
        event['observation']['result']['classification']='sent'
    with sqlite3.connect(tmp_path / created['runtime']) as conn:
        previous=None
        for record in records:
            record['previous_sha256']=previous;previous=digest(record)
            conn.execute('UPDATE gmail_recovery_steps SET record_json=?,record_sha256=? WHERE sequence=?',
                (json.dumps(record),previous,record['sequence']))
        if fault=='missing_receipt':conn.execute('DELETE FROM gmail_recovery_steps WHERE sequence=2')
    result=c.status(created['runtime'],tmp_path)
    assert not result['sendable'] and (result['applicability']=='invalid' or result['evaluation']['evaluation_status']=='invalid')


@pytest.mark.parametrize('enrolled',['pending','unknown'],indirect=True)
def test_missing_message_never_reopens_uncertain_attempt(seed,ready,tmp_path):
    created=create(seed,tmp_path);reader,service=client()
    service.handlers[('history','list')]=lambda _:page('101',['gone'])
    service.handlers[('messages','get')]=lambda _:error(404)
    before=app_rows(tmp_path / created['runtime']);finish(created,reader,tmp_path)
    assert app_rows(tmp_path / created['runtime'])==before
    engine=make_engine('sqlite:///' + str(tmp_path / created['runtime']))
    try:
        with pytest.raises(ValueError,match='Reconcile'):reserve_attempt(engine,ready[0]['outbox_id'])
    finally:engine.dispose()
    assert c.assess(created['runtime'],tmp_path)['evaluation']['evaluation_status']=='complete_with_gaps'


def test_lost_volatile_response_stays_a_gap_when_mail_disappears(seed,db,tmp_path,monkeypatch):
    created=create(seed,tmp_path);reader,service=client();response=reply_resource(db,body='please unsubscribe me')
    service.handlers[('history','list')]=lambda _:page('101',['reply1'])
    service.handlers[('messages','get')]=lambda _:response
    def crash(name):
        if name=='after_response_received' and service.calls[-1][:2]==('messages','get'):
            raise RuntimeError('lost volatile response')
    monkeypatch.setattr(p,'_boundary',crash)
    with pytest.raises(RuntimeError):finish(created,reader,tmp_path)
    monkeypatch.setattr(p,'_boundary',lambda _:None)
    service.handlers[('messages','get')]=lambda _:error(404)
    result=finish(created,reader,tmp_path)
    assert result['reconciliation_complete'] and result['missing']==1
    assessed=c.assess(created['runtime'],tmp_path)
    codes={x['code'] for x in assessed['evaluation']['findings']}
    assert 'unrecorded_response_possible_after_interruption' in codes
    assert 'unavailable_observations' in codes and not assessed['coverage_cleared']
    assert assessed['evaluation']['evaluation_status']=='complete_with_gaps'


def test_provider_runtime_creation_ownership_and_work_bound(seed,tmp_path,monkeypatch):
    with pytest.raises(ValueError,match='Expected mailbox'):
        r.create_provider(seed[0]['workspace'],seed[1]['source'],'wrong@example.test','wrong',tmp_path)
    assert not (tmp_path/'output/reconciliations/wrong').exists()
    created=create(seed,tmp_path);before=sha(tmp_path / created['runtime'])
    assert create(seed,tmp_path)['reused'] and sha(tmp_path / created['runtime'])==before
    (tmp_path/'alias.db').hardlink_to(tmp_path / created['runtime'])
    with pytest.raises(ValueError,match='Hard-linked'):r.status(created['runtime'],tmp_path)
    (tmp_path/'alias.db').unlink()
    reader,_=client();monkeypatch.setattr(r,'MAX_ACTIONS',6)
    result=finish(created,reader,tmp_path)
    assert result['run_state']=='exhausted' and result['actions']<=7
    assert c.assess(created['runtime'],tmp_path)['evaluation']['evaluation_status']=='incomplete'


@pytest.mark.parametrize('namespace',['gmail-controlled-test','operational'])
def test_real_namespace_cannot_be_promoted_by_a_mock_client(seed,tmp_path,monkeypatch,namespace):
    inventory=r.inventory(seed[0]['workspace'],tmp_path)
    original=e._read;record=original(tmp_path / seed[0]['workspace'])
    for partition in record['partitions']:
        if partition['source']==seed[1]['source']:partition['namespace']=namespace
    monkeypatch.setattr(e,'_read',lambda path: record if Path(path).resolve()==(tmp_path / seed[0]['workspace']).resolve() else original(path))
    monkeypatch.setattr(r,'inventory',lambda *a:inventory)
    with pytest.raises(ValueError,match='Only a mocked'):
        create(seed,tmp_path)
    assert not (tmp_path/'output/reconciliations/provider').exists()


def test_failed_message_ingestion_retains_response_and_cursor(seed,tmp_path):
    created=create(seed,tmp_path);reader,service=client()
    service.handlers[('history','list')]=lambda _:page('101',['broken'])
    resource={'id':'broken','threadId':'thread1','labelIds':['INBOX'],'raw':'!!invalid'}
    service.handlers[('messages','get')]=lambda _:resource
    before=app_rows(tmp_path / created['runtime']);result=finish(created,reader,tmp_path)
    assert result['run_state']=='blocked' and result['pending_resources']==1
    assert result['cursor']==seed[2]['history_id'] and not result['reconciliation_complete']
    records=journal(created, tmp_path)
    received=next(x for x in records if x['observation']['kind']=='provider_response' and
                  x['observation']['envelope']['payload']['exchange']['request']['method']=='message')
    assert received['observation']['envelope']['payload']['exchange']['response']==resource
    applied=records[-1]['observation']
    assert applied['kind']=='provider_applied' and applied['response_receipt']==received['sequence']
    assert applied['result']=={'invalid_evidence':True} and app_rows(tmp_path / created['runtime'])==before
    assert c.assess(created['runtime'],tmp_path)['evaluation']['evaluation_status']=='invalid'
