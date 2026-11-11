import copy
import json
from pathlib import Path
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from urllib.parse import urlsplit, parse_qs

import pytest
from sqlalchemy import select

from app import mailbox_access as a, mailbox_recovery as r, mailbox_provider as p, coverage as c, enrollment as e, schema as s
from app.adoption_lineage import digest
from app.adoption_inventory import sha
from app.db import make_engine
from app.gmail_api import GmailAPI
from app.gmail_transport import PinnedGoogleConnection
from app.outbox import reserve_attempt
from app.policy import blocked_reasons
from test_mailbox_provider import offline, spare, seed, enrolled, db, integration, ready, api, service, draft, approved_package, configured, concept, pilot, dispatch, reply_resource, app_rows, journal


class Transport:
    """Actual REST/read adapter with synthetic token and injected HTTP connection."""
    def __init__(self):
        self.calls = []; self.handler = self.clean
    def clean(self, path, query):
        if path.endswith('/profile'): return 200, {'emailAddress': 'hello@northwind.example.org', 'historyId': '100'}
        return 200, {'historyId': '101'}
    def __call__(self):
        transport = self
        class Connection:
            def request(self, verb, url, body=None, headers=None):
                assert verb == 'GET' and body is None
                assert headers['Authorization'].startswith('Bearer synthetic-')
                parsed = urlsplit(url); transport.calls.append((parsed.path, parse_qs(parsed.query)))
                self.status, self.value = transport.handler(*transport.calls[-1])
            def getresponse(self): return self
            def read(self, n): return json.dumps(self.value).encode()[:n]
            def close(self): pass
        return Connection()


@pytest.fixture
def scoped(seed, tmp_path):
    token = tmp_path/'output'/'synthetic-token.json'
    token.write_text(json.dumps({'access_token': 'synthetic-token-never-real', 'expires_at': time.time()+7200}))
    created = a.create(seed[0]['workspace'], seed[1]['source'], 'hello@northwind.example.org', token, 'read-new', tmp_path)
    manifest = r._manifest(created['runtime'], tmp_path)
    request = {'scope': a.scope(manifest), 'operations': sorted(a.OPERATIONS), 'expires_at': int(time.time())+3600,
               'max_requests': 100, 'reviewer': 'Synthetic operator', 'notes': 'Mocked transport only',
               'decision': 'authorized', 'previous_id': None}
    return created, request, Transport(), token


def grant(scoped, tmp_path, **changes):
    request = {**scoped[1], **changes}
    result = a.authorize(scoped[0]['runtime'], request, tmp_path)
    return result['authorization_id'], request


def run(scoped, identity, tmp_path, **kwargs):
    return a.resume(scoped[0]['runtime'], identity, execute_read_only=True, max_steps=100,
                    root=tmp_path, connection_factory=scoped[2], **kwargs)


def revoke(scoped, identity, request, tmp_path):
    return a.authorize(scoped[0]['runtime'], {**request, 'decision':'revoked', 'previous_id':identity}, tmp_path)


def test_scoped_rest_to_assessment_and_guards(scoped, spare, ready, tmp_path):
    created, request, transport, token = scoped
    before = app_rows(tmp_path / created['runtime']); identity, _ = grant(scoped, tmp_path)
    first = c.assess(created['runtime'], tmp_path)
    done = run(scoped, identity, tmp_path)
    assert done['reconciliation_complete'] and done['mocked'] and not done['coverage_cleared']
    assert len(transport.calls) == 3 and a.status(created['runtime'], tmp_path)['attempted_requests'] == 3
    assert c.status(created['runtime'], tmp_path)['applicability'] == 'outdated'
    assessed = c.assess(created['runtime'], tmp_path)
    assert assessed['evaluation']['evaluation_status'] == 'technically_complete'
    assert assessed['evaluation']['evidence_origin'] == 'mocked-api'
    assert not assessed['evaluation']['real_mailbox_coverage_verified']
    assert assessed['assessment_id'] != first['assessment_id']
    run(scoped, identity, tmp_path)
    assert len(transport.calls) == 3 and app_rows(tmp_path / created['runtime']) == before
    engine = make_engine('sqlite:///' + str(tmp_path / created['runtime']))
    try:
        with engine.connect() as conn:
            assert e.COVERAGE in blocked_reasons(conn, conn.execute(select(s.leads)).mappings().first(), root=tmp_path)
        with pytest.raises(ValueError, match='coverage unresolved'): reserve_attempt(engine, spare)
        with pytest.raises(Exception, match='coverage unresolved'): dispatch(engine, ready, None, tmp_path)
    finally: engine.dispose()
    assert 'synthetic-token-never-real' not in json.dumps(journal(created, tmp_path))
    revoke(scoped, identity, request, tmp_path)
    assert c.status(created['runtime'], tmp_path)['applicability'] == 'outdated'


@pytest.mark.parametrize('fault', ['absent','expired','revoked','mailbox','runtime','service','operation','explicit_boundary','real_factory'])
def test_rejection_before_credentials_or_network(scoped, tmp_path, monkeypatch, fault):
    created, request, transport, token = scoped
    if fault in {'mailbox','runtime','service'}:
        request = copy.deepcopy(request)
        if fault == 'service': request['scope']['service']['host'] = 'example.test'
        else: request['scope'][fault] = 'wrong'
        with pytest.raises(ValueError, match='binding'): a.authorize(created['runtime'], request, tmp_path)
        assert not transport.calls
        return
    identity = 'absent'
    if fault != 'absent': identity, request = grant(scoped, tmp_path, operations=['profile'] if fault=='operation' else request['operations'])
    if fault=='revoked': revoke(scoped, identity, request, tmp_path)
    if fault=='expired': monkeypatch.setattr(a.time, 'time_ns', lambda: (request['expires_at']+1)*10**9)
    read = Path.read_bytes
    def guarded(path):
        if path == token: pytest.fail('Unauthorized credential read')
        return read(path)
    if fault != 'operation': monkeypatch.setattr(Path, 'read_bytes', guarded)
    if fault == 'explicit_boundary':
        with pytest.raises(ValueError): a.resume(created['runtime'], identity, root=tmp_path, connection_factory=transport)
    elif fault == 'real_factory':
        with pytest.raises(ValueError, match='origin'): a.resume(created['runtime'], identity, execute_read_only=True, root=tmp_path)
    elif fault == 'operation':
        with pytest.raises(ValueError,match='operation_disallowed'):run(scoped, identity, tmp_path)
        assert len(transport.calls)==1 and transport.calls[0][0].endswith('/profile')
        assert a.status(created['runtime'],tmp_path)['last_denial']=='read_operation_disallowed'
    else:
        with pytest.raises(ValueError, match='read_authorization'): run(scoped, identity, tmp_path)
        assert a.status(created['runtime'],tmp_path)['last_denial']
    if fault != 'operation': assert not transport.calls


@pytest.mark.parametrize('change', ['revoke','expire'])
def test_stop_between_profile_and_resource(scoped, tmp_path, monkeypatch, change):
    identity, request = grant(scoped, tmp_path); transport=scoped[2]
    def handler(path, query):
        if len(transport.calls)==2:
            if change=='revoke': revoke(scoped, identity, request, tmp_path)
            else: monkeypatch.setattr(a.time, 'time_ns', lambda: (request['expires_at']+1)*10**9)
        return transport.clean(path, query)
    transport.handler=handler
    done=run(scoped, identity, tmp_path)
    assert done['run_state']=='blocked' and len(transport.calls)==2
    assert c.assess(scoped[0]['runtime'],tmp_path)['evaluation']['evaluation_status']=='invalid'


@pytest.mark.parametrize('mode', ['retry','pages','fallback'])
def test_durable_budget_across_work_and_restart(scoped, tmp_path, mode):
    identity, request=grant(scoped,tmp_path,max_requests=3);transport=scoped[2]
    def handler(path, query):
        if path.endswith('/history'):
            if mode=='retry': return 503, {}
            if mode=='fallback': return 404, {}
            return 200, {'historyId':'101','nextPageToken':'next'}
        return transport.clean(path,query)
    transport.handler=handler
    with pytest.raises(ValueError,match='budget'):run(scoped,identity,tmp_path)
    assert len(transport.calls)==3
    for _ in range(2):
        with pytest.raises(ValueError,match='budget'):run(scoped,identity,tmp_path)
    assert len(transport.calls)==3 and a.status(scoped[0]['runtime'],tmp_path)['attempted_requests']==3
    with pytest.raises(ValueError):grant(scoped,tmp_path,max_requests=10,previous_id=identity)
    assert c.assess(scoped[0]['runtime'],tmp_path)['evaluation']['evaluation_status']=='incomplete'


def test_reserved_request_crash_does_not_refund_or_skip(scoped, tmp_path, monkeypatch):
    identity,_=grant(scoped,tmp_path,max_requests=4)
    class Crash(BaseException): pass
    def crash(name):
        if name=='after_attempt_persisted':raise Crash()
    monkeypatch.setattr(a,'_boundary',crash)
    with pytest.raises(Crash):run(scoped,identity,tmp_path)
    assert not scoped[2].calls and a.status(scoped[0]['runtime'],tmp_path)['attempted_requests']==1
    monkeypatch.setattr(a,'_boundary',lambda _:None)
    result=run(scoped,identity,tmp_path)
    assert result['reconciliation_complete'] and len(scoped[2].calls)==3
    assert a.status(scoped[0]['runtime'],tmp_path)['attempted_requests']==4
    assert 'unrecorded_response_possible_after_interruption' in result['residual_gaps']


@pytest.mark.parametrize('fault', ['wrong_account','malformed','partial','missing','conflict'])
def test_provider_findings_and_history_preservation(scoped, db, tmp_path, fault):
    identity,_=grant(scoped,tmp_path); transport=scoped[2]; resource=reply_resource(db,body='please unsubscribe me')
    seen=[]
    def handler(path,query):
        if path.endswith('/profile'):
            return 200, {'emailAddress':'wrong@example.test' if fault=='wrong_account' else 'hello@northwind.example.org','historyId':'100'}
        if path.endswith('/history'):
            seen.append(True)
            if fault=='malformed': return 200, {'historyId':'not-numeric'}
            response={'historyId':'101','history':[{'id':'101','messages':[{'id':'reply1'}]}]}
            if fault=='conflict' and len(seen)==1:response['nextPageToken']='next'
            return 200,response
        if fault=='missing':return 404,{}
        if fault=='partial':return 200,{'id':'reply1','threadId':'t'}
        return 200, resource if len(seen)==1 else reply_resource(db,body='different evidence')
    transport.handler=handler;before=app_rows(tmp_path / scoped[0]['runtime'])
    done=run(scoped,identity,tmp_path); assessed=c.assess(scoped[0]['runtime'],tmp_path)
    expected='conflicting' if fault=='conflict' else 'complete_with_gaps' if fault=='missing' else 'invalid'
    assert assessed['evaluation']['evaluation_status']==expected and not assessed['coverage_cleared']
    after=app_rows(tmp_path / scoped[0]['runtime'])
    for table in ('send_attempts','gmail_attempts','gmail_authorizations','final_message_reviews','owner_test_reviews','eligibility'):
        assert before[table]==after[table]
    if fault=='wrong_account':assert len(transport.calls)==1
    if fault=='conflict':assert len(after['gmail_mailbox_messages'])==2 and done['review_hold']


@pytest.mark.parametrize('fault',['origin','receipt','payload','authorization','acquisition_time'])
def test_copied_or_relabelled_admission_is_invalid(scoped,tmp_path,fault):
    identity,_=grant(scoped,tmp_path);run(scoped,identity,tmp_path)
    c.assess(scoped[0]['runtime'],tmp_path);records=journal(scoped[0], tmp_path)
    envelope=next(x['observation']['envelope'] for x in records if x['observation']['kind']=='provider_response')
    if fault=='origin':envelope['access']['origin']='provider-observed'
    if fault=='receipt':envelope['access']['receipts']=['0'*64]
    if fault=='authorization':envelope['access']['authorization_id']='0'*64
    if fault=='acquisition_time':
        envelope['profile_observed_at_ns']=envelope['observed_at_ns']=envelope['started_at_ns']
    if fault=='payload':
        envelope['payload']['profile']['historyId']='999';envelope['response_sha256']=digest(envelope['payload'])
    with sqlite3.connect(tmp_path / scoped[0]['runtime']) as conn:
        previous=None
        for record in records:
            record['previous_sha256']=previous;previous=digest(record)
            conn.execute('UPDATE gmail_recovery_steps SET record_json=?, record_sha256=? WHERE sequence=?',
                         (json.dumps(record),previous,record['sequence']))
    assert c.status(scoped[0]['runtime'],tmp_path)['evaluation']['evaluation_status']=='invalid'
    with pytest.raises((ValueError,KeyError)):run(scoped,identity,tmp_path)


def test_concurrent_grant_and_execution_share_budget(scoped,tmp_path):
    barrier=Barrier(2)
    def authorize():barrier.wait(timeout=20);return grant(scoped,tmp_path,max_requests=3)[0]
    with ThreadPoolExecutor(2) as pool:
        identities=[f.result(timeout=120) for f in [pool.submit(authorize),pool.submit(authorize)]]
    assert identities[0]==identities[1]
    barrier=Barrier(2)
    def execute():barrier.wait(timeout=20);return run(scoped,identities[0],tmp_path)
    with ThreadPoolExecutor(2) as pool:
        results=[f.result(timeout=120) for f in [pool.submit(execute),pool.submit(execute)]]
    assert all(x['reconciliation_complete'] for x in results)
    assert len(scoped[2].calls)==3


def test_full_scan_catchup_and_repeated_optout(scoped,db,tmp_path):
    identity,_=grant(scoped,tmp_path,max_requests=14);transport=scoped[2];clock=['100']
    resource=reply_resource(db,body='please unsubscribe me')
    def handler(path,query):
        if path.endswith('/profile'):return 200,{'emailAddress':'hello@northwind.example.org','historyId':clock[0]}
        if path.endswith('/history'):
            if query['startHistoryId']!=['200']:clock[0]='200';return 404,{}
            return 200,{'historyId':'205','history':[{'id':'205','messages':[{'id':'reply1'}]}]}
        if path.endswith('/messages'):
            clock[0]='205'
            return (200,{}) if 'pageToken' in query else (200,{'messages':[{'id':'reply1'}],'nextPageToken':'next'})
        return 200,resource
    transport.handler=handler
    done=run(scoped,identity,tmp_path)
    assert done['reconciliation_complete'] and done['fallback_scans']==1 and done['duplicates']==1
    assert len(transport.calls)==14 and a.status(scoped[0]['runtime'],tmp_path)['attempted_requests']==14
    rows=app_rows(tmp_path / scoped[0]['runtime'])
    assert len(rows['suppressions'])==len(rows['gmail_contact_holds'])==len(rows['gmail_mailbox_messages'])==1
    assessed=c.assess(scoped[0]['runtime'],tmp_path)
    assert assessed['evaluation']['technical_run_complete'] and not assessed['evaluation']['requested_history_interval_observed']
    assert any(x['code']=='full_scan_historical_limit' for x in assessed['evaluation']['findings'])


def test_revocation_after_reservation_prevents_token_read(scoped,tmp_path,monkeypatch):
    identity,request=grant(scoped,tmp_path)
    def boundary(name):
        if name=='after_attempt_persisted':revoke(scoped,identity,request,tmp_path)
    monkeypatch.setattr(a,'_boundary',boundary)
    original=Path.read_bytes
    def read(path):
        if path==scoped[3]:pytest.fail('Revoked reservation accessed token')
        return original(path)
    monkeypatch.setattr(Path,'read_bytes',read)
    assert run(scoped,identity,tmp_path)['run_state']=='blocked'
    assert not scoped[2].calls and a.status(scoped[0]['runtime'],tmp_path)['attempted_requests']==1


def test_interrupted_authorization_publication_reuses_record(scoped,tmp_path,monkeypatch):
    def crash(name):
        if name=='before_access_publication':raise RuntimeError('audit publication interruption')
    monkeypatch.setattr(a,'_boundary',crash)
    with pytest.raises(RuntimeError):grant(scoped,tmp_path)
    folder=a.directory(r._manifest(scoped[0]['runtime'],tmp_path));record=next(folder.glob('*.record.json'))
    before=sha(record)
    monkeypatch.setattr(a,'_boundary',lambda _:None)
    identity,_=grant(scoped,tmp_path)
    assert sha(record)==before and len(list(folder.glob('*.record.json')))==1
    assert run(scoped,identity,tmp_path)['reconciliation_complete']


def test_revoked_grant_still_drains_already_durable_feedback(scoped,db,tmp_path,monkeypatch):
    identity,request=grant(scoped,tmp_path);transport=scoped[2]
    resource=reply_resource(db,body='please unsubscribe me')
    def handler(path,query):
        if path.endswith('/history'):return 200,{'historyId':'101','history':[{'id':'101','messages':[{'id':'reply1'}]}]}
        if '/messages/' in path:return 200,resource
        return transport.clean(path,query)
    transport.handler=handler
    def crash(name):
        if name=='after_response_persisted' and '/messages/' in transport.calls[-1][0]:
            revoke(scoped,identity,request,tmp_path);raise RuntimeError('durable response')
    monkeypatch.setattr(p,'_boundary',crash)
    with pytest.raises(RuntimeError):run(scoped,identity,tmp_path)
    before_calls=list(transport.calls);monkeypatch.setattr(p,'_boundary',lambda _:None)
    assert run(scoped,identity,tmp_path)['reconciliation_complete']
    assert transport.calls==before_calls
    assert len(app_rows(tmp_path / scoped[0]['runtime'])['suppressions'])==1
    assert c.assess(scoped[0]['runtime'],tmp_path)['evaluation']['technical_run_complete']


@pytest.mark.parametrize('enrolled',['pending','unknown'],indirect=True)
def test_missing_provider_message_preserves_uncertain_attempts(scoped,ready,tmp_path):
    identity,_=grant(scoped,tmp_path);transport=scoped[2]
    def handler(path,query):
        if path.endswith('/history'):return 200,{'historyId':'101','history':[{'id':'101','messages':[{'id':'gone'}]}]}
        if '/messages/' in path:return 404,{}
        return transport.clean(path,query)
    transport.handler=handler;before=app_rows(tmp_path / scoped[0]['runtime'])
    run(scoped,identity,tmp_path)
    assert app_rows(tmp_path / scoped[0]['runtime'])==before
    engine=make_engine('sqlite:///' + str(tmp_path / scoped[0]['runtime']))
    try:
        with pytest.raises(ValueError,match='Reconcile'):reserve_attempt(engine,ready[0]['outbox_id'])
    finally:engine.dispose()


def test_lower_adapter_requires_intent_and_never_submits(scoped,tmp_path):
    identity,_=grant(scoped,tmp_path)
    manifest=r._manifest(scoped[0]['runtime'],tmp_path)
    service=a.ReadService(manifest,identity,scoped[2]);api=GmailAPI(service,enabled=True)
    assert api.evidence_kind=='mocked-api'  # A real-adapter flag never promotes injected transport.
    with pytest.raises(Exception):api.profile()
    with pytest.raises(Exception):api.submit(b'synthetic message')
    assert not scoped[2].calls and a.status(scoped[0]['runtime'],tmp_path)['attempted_requests']==0


def test_synthetic_connection_cannot_enter_provider_namespace(scoped,tmp_path):
    manifest=copy.deepcopy(r._manifest(scoped[0]['runtime'],tmp_path))
    manifest['scope']['namespace']=manifest['source_enrollment']['partition']['namespace']='gmail-controlled-test'
    provider=a.provider_binding(manifest['scope'],manifest['provider']['service'])
    manifest['provider']=manifest['owner']['provider']=provider
    with pytest.raises(ValueError,match='origin'):a.ReadService(manifest,'absent',scoped[2]).guard()
    assert not scoped[2].calls


def test_cli_records_scope_but_requires_execution_boundary(scoped,tmp_path,monkeypatch):
    import app.cli as cli
    from typer.testing import CliRunner
    original=cli._recovery_result
    monkeypatch.setattr(cli,'_recovery_result',lambda fn,*args,**kw:original(fn,*args,**kw,root=tmp_path))
    monkeypatch.chdir(tmp_path)  # Commands run from the project folder, so printed project paths work as typed.
    runner=CliRunner();runtime=scoped[0]['runtime']
    result=runner.invoke(cli.app,['mailbox-read-status','--runtime',runtime])
    assert result.exit_code==0 and json.loads(result.output)['decision']=='absent'
    review=tmp_path/'read-review.json';review.write_text(json.dumps(scoped[1]))
    result=runner.invoke(cli.app,['mailbox-read-authorize','--runtime',runtime,'--review',str(review)])
    assert result.exit_code==0,result.output
    identity=json.loads(result.output)['authorization_id']
    result=runner.invoke(cli.app,['mailbox-read-run','--runtime',runtime,'--authorization-id',identity])
    assert result.exit_code==1 and not scoped[2].calls


def test_clock_rollback_does_not_reactivate_expired_grant(scoped,tmp_path,monkeypatch):
    identity,request=grant(scoped,tmp_path)
    monkeypatch.setattr(a.time,'time_ns',lambda:(request['expires_at']+1)*10**9)
    with pytest.raises(ValueError,match='expired'):run(scoped,identity,tmp_path)
    monkeypatch.setattr(a.time,'time_ns',lambda:(request['expires_at']-1)*10**9)
    for _ in range(2):
        with pytest.raises(ValueError,match='clock_regressed'):run(scoped,identity,tmp_path)
    assert not scoped[2].calls and not a.status(scoped[0]['runtime'],tmp_path)['request_gate_open']


def test_retry_exhaustion_never_resets_read_budget(scoped,tmp_path):
    identity,_=grant(scoped,tmp_path,max_requests=7);transport=scoped[2]
    transport.handler=lambda path,query:(503,{}) if path.endswith('/history') else transport.clean(path,query)
    result=run(scoped,identity,tmp_path)
    assert result['run_state']=='exhausted' and result['retry_count']==3
    assert len(transport.calls)==7 and a.status(scoped[0]['runtime'],tmp_path)['attempted_requests']==7
    run(scoped,identity,tmp_path)
    assert len(transport.calls)==7


def test_grant_from_another_runtime_never_reads_credentials(scoped,seed,tmp_path,monkeypatch):
    identity,_=grant(scoped,tmp_path)
    other=a.create(seed[0]['workspace'],seed[1]['source'],'hello@northwind.example.org',scoped[3],'read-other',tmp_path)
    original=Path.read_bytes
    def read(path):
        if path==scoped[3]:pytest.fail('Wrong-runtime grant accessed credentials')
        return original(path)
    monkeypatch.setattr(Path,'read_bytes',read)
    with pytest.raises(ValueError,match='authorization'):
        a.resume(other['runtime'],identity,execute_read_only=True,root=tmp_path,connection_factory=scoped[2])
    assert not scoped[2].calls


def test_linked_or_corrupt_access_metadata_fails_closed(scoped,tmp_path):
    identity,_=grant(scoped,tmp_path);manifest=r._manifest(scoped[0]['runtime'],tmp_path)
    folder=a.directory(manifest);owner=folder/'owner.json';alias=tmp_path/'alias.json'
    alias.hardlink_to(owner)
    with pytest.raises(ValueError,match='Hard-linked'):run(scoped,identity,tmp_path)
    alias.unlink()
    (folder/'index.json').write_text('{}')
    with pytest.raises((ValueError,KeyError)):run(scoped,identity,tmp_path)
    assert not scoped[2].calls and c.status(scoped[0]['runtime'],tmp_path)['applicability']=='invalid'
