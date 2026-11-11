"""Synthetic, offline acceptance tests for the one-contact commercial pilot."""
import json
from pathlib import Path
import time

import pytest
from sqlalchemy import select

from app.paths import located, portable
from app import pilot_activation as p, schema as s, enrollment as e, coverage as c, mailbox_access as a
from app.adoption_inventory import sha
from app.db import make_engine, snapshot_sqlite
from test_adoption_recovery import make_case, decide, run, bundle
from test_gmail import db, integration, ready, api, service, draft, approved_package, configured, concept, pilot
from test_mailbox_access import Transport


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    import socket
    def deny(*args,**kwargs): pytest.fail('No network permitted in pilot tests')
    monkeypatch.setattr(socket,'getaddrinfo',deny)
    monkeypatch.setattr(socket,'create_connection',deny)
    monkeypatch.setattr(socket.socket,'connect',deny)


@pytest.fixture
def activation(db, ready, api, service, approved_package, configured, tmp_path, monkeypatch):
    yield build(db, ready, api, service, approved_package, tmp_path, monkeypatch)


def real_layout(case, root):
    """Mirror the saved recovery: proposal and investigation outside the rehearsal tree."""
    spec, file, authorization, proposal = case
    investigation = root/'output/lineage-checks/investigation.json'
    investigation.parent.mkdir(parents=True)
    investigation.write_text(json.dumps({'version':1,'findings':['Synthetic field-writer investigation'],
                                         'operator_decision':None}))
    proposal['inputs']['investigation'] = {'path':portable(investigation, root), 'sha256':sha(investigation)}
    moved = root/'output/lineage-save-review/legacy-recovery-proposal.json'
    moved.parent.mkdir(parents=True)
    moved.write_text(json.dumps(proposal))
    auth = json.loads(authorization.read_text()); auth['proposal_sha256'] = sha(moved)
    authorization.write_text(json.dumps(auth))
    return spec, moved, authorization, proposal


def build(db, ready, api, service, approved_package, tmp_path, monkeypatch, *, layout=None, create=True):
    # Preserve a separate operational source, never initialize a populated DB as Gmail.
    from app.policy import suppress
    suppress(db,'stopped@historical.example.com','Synthetic pre-existing opt-out')
    op = tmp_path/'op.db'
    snapshot_sqlite(db.url.database, op)
    engine = make_engine('sqlite:///'+str(op))
    try:
        with engine.begin() as conn:
            for table in reversed(s.metadata.sorted_tables):
                if table.name.startswith('gmail_'): conn.execute(table.delete())
    finally: engine.dispose()
    from test_gmail import dispatch
    dispatch(db,ready,api,tmp_path)
    wall_clock=time.time
    case = make_case(db, api, service, tmp_path, monkeypatch)
    if layout: case = layout(case, tmp_path)
    monkeypatch.setattr(time,'time',wall_clock)
    report = run(case, decide(case, tmp_path), tmp_path)
    enrolled = e.enroll(bundle(report, tmp_path), sha(bundle(report, tmp_path)), 'enroll', tmp_path)
    source = next(x for x in enrolled['partitions'] if x['namespace']=='mocked-api')
    token = tmp_path/'output/synthetic-pilot-token.json'
    token.write_text(json.dumps({'access_token':'synthetic-pilot-never-real', 'expires_at':time.time()+7200}))
    baseline = a.create(enrolled['workspace'], source['source'], 'hello@northwind.example.org', token, 'baseline', tmp_path)
    from app import mailbox_recovery as r
    request = dict(scope=a.scope(r._manifest(baseline['runtime'], tmp_path)), operations=sorted(a.OPERATIONS),
                   expires_at=int(time.time())+600, max_requests=20, reviewer='Synthetic operator', notes='Fixture',
                   decision='authorized', previous_id=None)
    grant = a.authorize(baseline['runtime'], request, tmp_path)
    transport = Transport()
    a.resume(baseline['runtime'], grant['authorization_id'], execute_read_only=True, max_steps=20,
             root=tmp_path, connection_factory=transport)
    a.authorize(baseline['runtime'], {**request, 'decision':'revoked', 'previous_id':grant['authorization_id']}, tmp_path)
    c.assess(baseline['runtime'], tmp_path)
    protected = {str(x):sha(x) for folder in ['enrollments','reconciliations','adoption-decisions','adoption-rehearsals']
                 for x in (tmp_path/'output'/folder).rglob('*') if x.is_file()}
    spec = dict(version=1, workspace=enrolled['workspace'], source=next(x['source'] for x in enrolled['partitions']
                if x['namespace']=='operational'), baseline=baseline['runtime'],
                lead_id=approved_package[1]['id'], campaign='one-contact-commercial',
                reviewer='Synthetic operator', evidence='Synthetic explicitly requested proposal', target_countries=['US'])
    created = p.create(spec, 'first-pilot', tmp_path) if create else None
    return created, spec, baseline, token, protected


def test_handoff_is_disabled_preserves_sources_and_does_not_reset_history(activation, tmp_path):
    created, spec, baseline, token, protected = activation
    status = p.status(created['database'], tmp_path)
    assert status['enabled'] is False and status['paused'] is True
    assert 'pilot_clearance_missing' in status['blockers']
    assert status['historical_reserved_quota']['mocked-api'] == 1
    assert status['additional_attempt_limit'] == 1
    engine=p.open_context(created['database'],tmp_path)
    try:
        with engine.connect() as conn:
            assert conn.execute(select(s.suppressions.c.reason).where(s.suppressions.c.target=='stopped@historical.example.com')).scalar_one()=='Synthetic pre-existing opt-out'
    finally: engine.dispose()
    assert all(sha(path)==pin for path,pin in protected.items())
    with pytest.raises(ValueError): p.create(spec, 'another-pilot', tmp_path)


def test_no_authority_cannot_reserve_or_enable(activation, tmp_path):
    from app import gmail_delivery as g
    from app.outbox import reserve_attempt
    created, *_ = activation
    engine = p.open_context(created['database'], tmp_path)
    try:
        with engine.connect() as conn: message=conn.execute(select(s.outbox.c.id)).scalar()
        with pytest.raises(ValueError): reserve_attempt(engine, message)
        with pytest.raises(ValueError): g.set_controls(engine, enabled=True, paused=False, root=tmp_path)
        with pytest.raises(ValueError): p.execute(created['database'], 'absent', 'absent', execute_once=True, root=tmp_path)
    finally: engine.dispose()


def test_checkpoint_delta_preserves_baseline_and_counts_identity_gets(activation, tmp_path):
    created, spec, baseline, token, protected = activation
    fresh=p.prepare_read(created['database'],token,'pre-send',tmp_path)
    from app import mailbox_recovery as r
    info=r._manifest(fresh['runtime'],tmp_path)
    assert info['requested_scope']['start_anchor']=='101'
    request=dict(scope=a.scope(info),operations=sorted(a.OPERATIONS),expires_at=int(time.time())+600,
                 max_requests=20,reviewer='Synthetic',notes='One delta invocation',decision='authorized',previous_id=None)
    grant=a.authorize(fresh['runtime'],request,tmp_path)
    transport=Transport()
    transport.handler=lambda path,query: (200,{'emailAddress':'hello@northwind.example.org','historyId':'102'} if path.endswith('/profile') else {'historyId':'102'})
    result=p.read_once(created['database'],fresh['runtime'],grant['authorization_id'],execute_read_only=True,
                       root=tmp_path,connection_factory=transport)
    assert result['reconciliation_complete'] and len(transport.calls)==3
    assert c.status(fresh['runtime'],tmp_path)['applicability']=='current'
    assert all(sha(path)==pin for path,pin in protected.items())
    with pytest.raises(ValueError): p.read_once(created['database'],fresh['runtime'],grant['authorization_id'],
                    execute_read_only=True,root=tmp_path,connection_factory=transport)
    assert len(transport.calls)==3


def prepared_message(activation, package, config, root):
    from app import materialization as m, message_review as reviews
    from test_message_review import decide
    engine=p.open_context(activation[0]['database'],root)
    artifacts=root / activation[0]['artifact_root']
    try:
        result=m.materialize_email(engine,package[0]['package_id'],package[0]['approval_id'],config,
                                    campaign='one-contact-commercial',root=artifacts)
        assert result['created'], result.get('readiness',{}).get('local_blockers')
        return decide(engine,reviews.revision_view(engine,result['outbox_id'],root=artifacts),artifacts)
    finally: engine.dispose()


class PilotTransport(Transport):
    def __call__(self):
        owner=self
        class Connection:
            def request(self,verb,url,body=None,headers=None):
                from urllib.parse import urlsplit,parse_qs
                parsed=urlsplit(url); owner.calls.append((verb,parsed.path))
                if verb=='POST': self.status,self.value=200,{'id':'pilot-message','threadId':'pilot-thread'}
                else: self.status,self.value=owner.handler(parsed.path,parse_qs(parsed.query))
            def getresponse(self): return self
            def read(self,n): return json.dumps(self.value).encode()[:n]
            def close(self): pass
        return Connection()


def fresh_read(activation,root,resource=None):
    from app import mailbox_recovery as r
    path=activation[0]['database']
    fresh=p.prepare_read(path,activation[3],'fresh',root)
    request=dict(scope=a.scope(r._manifest(fresh['runtime'],root)),operations=sorted(a.OPERATIONS),
                 expires_at=int(time.time())+590,max_requests=20,reviewer='Synthetic',notes='One invocation',
                 decision='authorized',previous_id=None)
    grant=a.authorize(fresh['runtime'],request,root)
    transport=PilotTransport()
    def handler(path,query):
        if path.endswith('/profile'): return 200,{'emailAddress':'hello@northwind.example.org','historyId':'102'}
        if resource is not None and path.endswith('/'+resource['id']): return 200,resource
        return 200,{'historyId':'102',**({'history':[{'id':'102','messagesAdded':[{'message':{'id':resource['id']}}]}]} if resource else {})}
    transport.handler=handler
    p.read_once(path,fresh['runtime'],grant['authorization_id'],execute_read_only=True,root=root,connection_factory=transport)
    return fresh,transport


def test_complete_one_attempt_path_and_restart(activation,approved_package,configured,tmp_path):
    import uuid
    message=prepared_message(activation,approved_package,configured,tmp_path)
    path=activation[0]['database']
    exact=dict(outbox_id=message['outbox_id'],revision_id=message['revision_id'],
        revision_sha256=message['revision_sha256'],mime_sha256=message['final_message_sha256'],
        final_approval_id=message['review_record']['id'])
    plan=p.final_plan(path,exact,'Synthetic operator','One new commercial attempt',int(time.time())+590,[],tmp_path)
    assert plan['approved'] is False
    plan['approved']=True  # Synthetic operator decision, before the final read.
    fresh,transport=fresh_read(activation,tmp_path)
    result=p.finalize(path,fresh['runtime'],plan,execute_once=True,root=tmp_path,connection_factory=transport)
    assert result['state']=='accepted'
    assert sum(verb=='POST' for verb,_ in transport.calls)==1
    with pytest.raises(ValueError): p.finalize(path,fresh['runtime'],plan,execute_once=True,root=tmp_path,connection_factory=transport)
    assert sum(verb=='POST' for verb,_ in transport.calls)==1
    status=p.status(path,tmp_path)
    assert status['paused'] and not status['enabled']
    assert all(sha(file)==pin for file,pin in activation[4].items())


@pytest.mark.parametrize('fault',['absent','direct','conflict','unresolved','missing-reference','unaccepted-mailbox-risk'])
def test_residual_review_cannot_dismiss_relevant_or_uncertain_feedback(fault):
    event={'event_id':'synthetic-event','event_sha256':'a'*64}
    ref={'kind':'mailbox_event','event_id':'synthetic-event','sha256':'a'*64}
    scope={'required_limitations':['before_anchor_unassessed'], 'unresolved_feedback':[
        {'event':event,'runtime':'synthetic-runtime','reference':ref,'direct_contact_match':fault=='direct','conflicting':fault=='conflict'}]}
    decision={'event':event,'runtime':'synthetic-runtime','impact':'outside_selected_contact','rationale':'Synthetic explicit exclusion',
              'evidence':[ref],'mailbox_risk_accepted':True}
    if fault=='unresolved': decision['impact']='uncertain'
    if fault=='missing-reference': decision['evidence']=[]
    if fault=='unaccepted-mailbox-risk': decision['mailbox_risk_accepted']=False
    request={'accepted_limitations':scope['required_limitations'],'residual_feedback':[] if fault=='absent' else [decision]}
    with pytest.raises(ValueError): p._acceptance(request,scope)


def test_scoped_residual_acceptance_preserves_original_unresolved_record():
    import copy
    event={'event_id':'retained-22','event_sha256':'b'*64};ref={'kind':'mailbox_event','event_id':'retained-22','sha256':'b'*64}
    scope={'required_limitations':['before_anchor_unassessed'],'unresolved_feedback':[
        {'event':event,'runtime':'retained-synthetic','reference':ref,'direct_contact_match':False,'conflicting':False}]}
    before=copy.deepcopy(scope)
    p._acceptance({'accepted_limitations':scope['required_limitations'],'residual_feedback':[
        {'event':event,'runtime':'retained-synthetic','impact':'outside_selected_contact','rationale':'Operator reviewed mailbox-wide residual',
         'evidence':[ref],'mailbox_risk_accepted':True}]},scope)
    assert scope==before


@pytest.mark.parametrize('classification', ['sent', 'reply', 'opt_out'])
def test_verified_feedback_review_does_not_dismiss_recipient_response(classification, tmp_path, monkeypatch):
    from email.message import EmailMessage
    from app import pilot_evidence, gmail_mailbox
    event={'binding':{'event_id':'retained-synthetic'}, 'reviewable':True,
           'reference':{'kind':'mailbox_event'}, 'conflicting_evidence':False, 'correlation_error':None}
    view={'events':[event], 'effective':[{'event_id':'retained-synthetic', 'applicability':'current',
          'disposition':'verified_correlation', 'correlation':{'classification':classification}}]}
    message=EmailMessage(); message['From']='recipient@example.com'; message['To']='hello@northwind.example.org'
    monkeypatch.setattr(pilot_evidence,'feedback',lambda *args:view)
    monkeypatch.setattr(p,'database',lambda *args:{'rows':{'gmail_mailbox_messages':[
        {'id':'retained-synthetic','resource_json':'{}'}]}})
    monkeypatch.setattr(gmail_mailbox,'raw_message',lambda *args:(b'synthetic',message))
    pending=p._feedback('synthetic-runtime',located({'root':'.','recipient':'recipient@example.com'},tmp_path))
    if classification=='sent':
        assert pending==[]
    else:
        assert len(pending)==1 and pending[0]['direct_contact_match']
        with pytest.raises(ValueError,match='relevant_or_conflicting'):
            p._acceptance({'accepted_limitations':[], 'residual_feedback':[{
                'event':event['binding'],'runtime':'synthetic-runtime'}]},
                {'required_limitations':[], 'unresolved_feedback':pending})


def test_freshness_uses_terminal_checkpoint_acquisition_not_later_resource_time():
    records=[{'observation':{'envelope':{'observed_at_ns':100,
        'payload':{'exchange':{'request':{'method':'history'},'response':{'historyId':'42'}},'failure':None}}}},
        {'observation':{'envelope':{'observed_at_ns':999,
        'payload':{'exchange':{'request':{'method':'message'},'response':{'id':'synthetic'}},'failure':None}}}}]
    assert p.terminal_acquisition(records,'42')==100
    with pytest.raises(ValueError): p.terminal_acquisition(records,'43')
    records[0]['observation']['envelope']['payload']['exchange']['response']['nextPageToken']='unfinished'
    with pytest.raises(ValueError): p.terminal_acquisition(records,'42')


def authorize_ready(activation,message,fresh,root):
    path=activation[0]['database'];scope=p.clearance_scope(path,fresh['runtime'],root)
    request=dict(scope=scope,reviewer='Synthetic',rationale='Synthetic bounded residual acceptance',
                 accepted_limitations=scope['required_limitations'],residual_feedback=[],expires_at=int(time.time())+590,
                 decision='authorized',previous_id=None)
    clearance=p.record_clearance(path,request,root)
    authority=p.authorize_send(path,dict(outbox_id=message['outbox_id'],revision_id=message['revision_id'],
        revision_sha256=message['revision_sha256'],mime_sha256=message['final_message_sha256'],final_approval_id=message['review_record']['id'],
        clearance_id=clearance['clearance_id'],reviewer='Synthetic',notes='One commercial attempt',expires_at=request['expires_at']),root)
    return request,clearance,authority


def test_authority_denials_expiry_stops_tampering_and_revocation(activation,approved_package,configured,tmp_path,monkeypatch):
    import copy
    from app.policy import record_eligibility,suppress
    message=prepared_message(activation,approved_package,configured,tmp_path)
    fresh,transport=fresh_read(activation,tmp_path)
    path=activation[0]['database'];request,clearance,authority=authorize_ready(activation,message,fresh,tmp_path)
    assert p.record_clearance(path,request,tmp_path)=={'clearance_id':clearance['clearance_id'],'reused':True}
    engine=p.open_context(path,tmp_path)
    def gate():
        with engine.connect() as conn:
            msg=conn.execute(select(s.outbox).where(s.outbox.c.id==message['outbox_id'])).mappings().one()
            return p.send_gate(conn,msg,authority['authorization_id'])
    try:
        gate()
        with monkeypatch.context() as m:
            m.setattr(p.time,'time',lambda:request['scope']['poll_observed_at_ns']/1e9+61)
            with pytest.raises(ValueError,match='poll_stale'): gate()
        with monkeypatch.context() as m:
            m.setattr(p.time,'time',lambda:request['expires_at']+1)
            with pytest.raises(ValueError,match='expired'): gate()
        with engine.begin() as conn: conn.execute(s.gmail_control.update().values(last_poll_at=9999999999))
        with pytest.raises(ValueError,match='poll_binding'): gate()
        with engine.begin() as conn: conn.execute(s.gmail_control.update().values(last_poll_at=request['scope']['poll_observed_at_ns']//10**9))
        from app.outbox import reserve_attempt_on_connection
        with engine.begin() as conn:
            with pytest.raises(ValueError,match='explicit_execution'):
                reserve_attempt_on_connection(conn,message['outbox_id'],('held','draft'))
        file=next(x for x in (tmp_path / path).parent.glob('*.authority.json')
                  if json.loads(x.read_bytes())['record']['kind']=='read_prepared')
        old=file.read_bytes()
        assert b'read_prepared' in old
        file.write_bytes(old.replace(b'read_prepared',b'read_tampered'))
        with pytest.raises(ValueError,match='tampered'): gate()
        file.write_bytes(old)
        # A changed acquisition audit invalidates the cache as well as the scope.
        from app import mailbox_recovery as r
        info=r._manifest(fresh['runtime'],tmp_path); index=a.directory(info)/'index.json'; old=index.read_bytes()
        index.write_text('{}')
        with pytest.raises((ValueError,KeyError)): gate()
        index.write_bytes(old)
        suppress(engine,approved_package[1]['email'],'Synthetic new opt-out')
        with pytest.raises(ValueError,match='evidence_changed'): gate()
        with engine.begin() as conn:
            conn.execute(s.suppressions.delete().where(s.suppressions.c.target==approved_package[1]['email']))
        with engine.connect() as conn:
            eligibility=dict(conn.execute(select(s.eligibility).where(s.eligibility.c.lead_id==approved_package[1]['id'])).mappings().one())
        record_eligibility(engine,approved_package[1]['email'],'held','Synthetic new reply stop','Synthetic evidence','Synthetic reviewer')
        with pytest.raises(ValueError,match='evidence_changed'): gate()
        with engine.begin() as conn:
            conn.execute(s.eligibility.update().where(s.eligibility.c.lead_id==approved_package[1]['id']).values(**eligibility))
        import uuid
        unknown=str(uuid.uuid4())
        with engine.begin() as conn:
            conn.execute(s.attempts.insert().values(id=unknown,outbox_id=message['outbox_id'],attempt_number=1,state='unknown',created_at=int(time.time())))
        with pytest.raises(ValueError,match='uncertain_attempt'): gate()
        with engine.begin() as conn: conn.execute(s.attempts.delete().where(s.attempts.c.id==unknown))
        p.revoke_send(path,authority['authorization_id'],'Synthetic','Revocation before execution',tmp_path)
        with pytest.raises(ValueError,match='revoked'): gate()
        revoke={**request,'decision':'revoked','previous_id':clearance['clearance_id']}
        p.record_clearance(path,revoke,tmp_path)
        with pytest.raises(ValueError,match='clearance_revoked'): gate()
        with engine.connect() as conn: bound=p.manifest(conn)
        p.append(bound,p.history(bound),'read_invocation',{'runtime':'unrelated-synthetic-runtime','authorization_id':'synthetic'})
        with pytest.raises(ValueError,match='outside_coverage_chain'):
            p.clearance_scope(path,fresh['runtime'],tmp_path)
        assert sum(verb=='POST' for verb,_ in transport.calls)==0
    finally: engine.dispose()


@pytest.mark.parametrize('outcome',['concurrent','unknown','stop-before-submit'])
def test_single_invocation_races_and_uncertain_outcomes(activation,approved_package,configured,tmp_path,monkeypatch,outcome):
    import uuid
    from app import gmail_delivery as g
    from app.policy import suppress
    message=prepared_message(activation,approved_package,configured,tmp_path)
    fresh,transport=fresh_read(activation,tmp_path)
    path=activation[0]['database'];request,clearance,authority=authorize_ready(activation,message,fresh,tmp_path)
    request_id=str(uuid.uuid4())
    if outcome=='unknown':
        old=transport.__class__.__call__
        def failed(self):
            connection=old(self); original=connection.request
            def attempt(verb,url,body=None,headers=None):
                original(verb,url,body,headers)
                if verb=='POST': raise TimeoutError('synthetic-pilot-never-real must never appear in CLI errors')
            connection.request=attempt
            return connection
        monkeypatch.setattr(transport.__class__,'__call__',failed)
    if outcome=='stop-before-submit':
        start=g._start_submission
        def stopped(engine,identity,api,root):
            suppress(engine,approved_package[1]['email'],'Synthetic stop committed before final submission')
            return start(engine,identity,api,root)
        monkeypatch.setattr(g,'_start_submission',stopped)
    def invoke():
        try: return p.execute(path,authority['authorization_id'],request_id,execute_once=True,root=tmp_path,connection_factory=transport)
        except (ValueError,RuntimeError): return {'state':'blocked'}
    if outcome=='concurrent':
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        barrier=Barrier(2)
        def compete(): barrier.wait(); return invoke()
        with ThreadPoolExecutor(2) as pool: results=list(pool.map(lambda _:compete(),range(2)))
        assert sorted(x['state'] for x in results)==['accepted','blocked']
    else: assert invoke()['state']=='blocked'
    posts=sum(verb=='POST' for verb,_ in transport.calls)
    assert posts==(0 if outcome=='stop-before-submit' else 1)
    # New process/adapter/request cannot restart the spent execution.
    request_id=str(uuid.uuid4())
    assert invoke()['state']=='blocked'
    assert sum(verb=='POST' for verb,_ in transport.calls)==posts
    engine=p.open_context(path,tmp_path)
    try:
        with engine.connect() as conn:
            assert conn.execute(select(s.attempts.c.state).where(s.attempts.c.outbox_id==message['outbox_id'])).scalar_one()==(
                'accepted' if outcome=='concurrent' else 'unknown')
            control=conn.execute(select(s.gmail_control)).mappings().one()
            assert not control['enabled'] and control['paused']
    finally: engine.dispose()


def test_finalization_requires_explicit_approved_plan_and_cli_errors_are_secret_safe(tmp_path,monkeypatch):
    from typer.testing import CliRunner
    from app.cli import app
    from app.gmail_api import GmailAPIError
    with pytest.raises(ValueError): p.finalize('missing','missing',{'approved':False},execute_once=True,root=tmp_path)
    def failed(*args,**kwargs): raise RuntimeError('synthetic-sensitive-token and https://secret.invalid/callback?code=synthetic')
    monkeypatch.setattr(p,'execute',failed)
    result=CliRunner().invoke(app,['pilot-send-once','--database',str(tmp_path/'missing.db'),
        '--authorization-id','synthetic','--request-id','synthetic','--execute-once'])
    assert result.exit_code==1
    assert 'synthetic-sensitive-token' not in result.output and 'callback' not in result.output


@pytest.mark.parametrize('signal',['reply','unrelated-ambiguous'])
def test_new_feedback_and_changed_reviews_invalidate_clearance(activation,db,tmp_path,signal):
    from test_gmail import reply_resource
    from app import feedback_review as f
    resource=reply_resource(db,body='Synthetic please unsubscribe me.' if signal=='reply' else 'Synthetic unrelated notice.',
                            sender=None if signal=='reply' else 'unrelated@notifications.example.com',headers=signal=='reply')
    fresh,transport=fresh_read(activation,tmp_path,resource)
    path=activation[0]['database']
    if signal=='reply':
        assert any('hold' in x.lower() or 'suppress' in x.lower() for x in p.status(path,tmp_path)['blockers'])
        scope=p.clearance_scope(path,fresh['runtime'],tmp_path)
        with pytest.raises(ValueError,match='inherited_stop'):
            p.record_clearance(path,dict(scope=scope,reviewer='Synthetic',rationale='Cannot dismiss stop',
                accepted_limitations=scope['required_limitations'],residual_feedback=[],expires_at=int(time.time())+500,
                decision='authorized',previous_id=None),tmp_path)
    else:
        view=f.inspect_feedback(fresh['runtime'],tmp_path);event=next(x for x in view['events'] if x['reviewable'])
        review=dict(version=1,scope=view['scope'],event=event['binding'],disposition='out_of_scope',reviewer='Synthetic',
                    rationale='Synthetic unrelated notification reviewed individually',evidence=[event['reference']],previous_id=None)
        first=f.record(fresh['runtime'],review,tmp_path);c.assess(fresh['runtime'],tmp_path)
        scope=p.clearance_scope(path,fresh['runtime'],tmp_path)
        assert not scope['unresolved_feedback']
        request=dict(scope=scope,reviewer='Synthetic',rationale='Explicit scoped decision',accepted_limitations=scope['required_limitations'],
                     residual_feedback=[],expires_at=int(time.time())+500,decision='authorized',previous_id=None)
        p.record_clearance(path,request,tmp_path)
        f.record(fresh['runtime'],{**review,'disposition':'unresolved','rationale':'New operator uncertainty','previous_id':first['review_id']},tmp_path)
        assert 'pilot_assessment_not_current' in p.status(path,tmp_path)['blockers']
        c.assess(fresh['runtime'],tmp_path)
        assert 'pilot_clearance_evidence_changed' in p.status(path,tmp_path)['blockers']
        # A later separately authorized check may continue from this assessed
        # checkpoint, preserving the new review and all earlier receipts.
        continued=p.prepare_read(path,activation[3],'next-delta',tmp_path,checkpoint_from=fresh['runtime'])
        from app import mailbox_recovery as r
        assert r._manifest(continued['runtime'],tmp_path)['requested_scope']['start_anchor']=='102'
    assert sum(verb=='POST' for verb,_ in transport.calls)==0


def test_recovery_inputs_bind_exact_files_and_refuse_unowned_or_relocated_reports(tmp_path):
    from app.pilot_evidence import recovery_input
    root=tmp_path.resolve()
    def put(relative,value):
        path=root/relative; path.parent.mkdir(parents=True,exist_ok=True); path.write_text(json.dumps(value))
        return {'path':str(path),'sha256':sha(path)}
    report=put('output/adoption-rehearsals/r1/report.json',{'output_hashes':{'catalog.json':'0'*64}})
    (root/'output/adoption-rehearsals/r1/catalog.json').write_text('{}')
    trees,files=recovery_input('lineage_report',report,root)
    assert trees==[root/'output/adoption-rehearsals/r1'] and root/'output/adoption-rehearsals/r1/catalog.json' in files
    # The saved proposal's supporting investigation: bound as its exact pinned file only.
    investigation=put('output/lineage-checks/investigation.json',{'findings':['Synthetic']})
    assert recovery_input('investigation',investigation,root)==([],[root/'output/lineage-checks/investigation.json'])
    for name,ref in [('lineage_report',put('output/lineage-checks/report.json',{'output_hashes':{}})),
                     ('investigation',put('output/lineage-checks/declares.json',{'output_hashes':{'x.json':'0'*64}})),
                     ('investigation',put('elsewhere/investigation.json',{'findings':[]}))]:
        with pytest.raises(ValueError,match='outside_owned_tree'): recovery_input(name,ref,root)
    with pytest.raises(ValueError,match='recovery_input_changed'):
        recovery_input('investigation',{**investigation,'sha256':'0'*64},root)
    with pytest.raises(ValueError,match='escaped'):
        recovery_input('investigation',{'path':str(root/'output'/'..'/'..'/'escaped.json'),'sha256':'0'*64},root)


def test_requested_test_copy_cites_request_and_cannot_replace_prospect_evidence(db, tmp_path):
    import uuid
    from app import concepts as cc
    from app.normalize import normalize_row
    now=int(time.time())
    def lead(email,website=''):
        data=normalize_row({'company':'Requested pilot test recipient','email':email,'website':website,'country':'US'})
        lead_id=str(uuid.uuid4())
        with db.begin() as conn: conn.execute(s.leads.insert().values(id=lead_id,**data,revision=1,created_at=now,updated_at=now))
        return lead_id
    def spec(lead_id):
        return {'version':3,'template':'requested-test-v1','lead_id':lead_id,'lead_revision':1,
                'source_review':{'reviewer':'Synthetic','limitations':['No company research; recipient-requested test only.']},
                'request':{'statement':'Synthetic recipient request.'}}
    requested=lead('requested@example.net')
    resolved,sources=cc.resolve_sources(db,spec(requested),tmp_path)
    assert resolved['id']==requested and sources==[{'kind':'recipient_request','statement':'Synthetic recipient request.'}]
    researched=lead('owner@researched.example.com','https://researched.example.com')
    with pytest.raises(ValueError,match='researched'): cc.resolve_sources(db,spec(researched),tmp_path)
    for bad in [{**spec(requested),'proposal':{}},{**spec(requested),'version':2},
                {**spec(requested),'request':{'statement':''}},{**spec(requested),'request':{'statement':'x','consent':'invented'}}]:
        with pytest.raises(ValueError): cc.validate_spec(bad)
    # Prospect concepts still require website categories; the variant is import-only.
    with pytest.raises(ValueError):
        cc.validate_spec({**spec(requested),'version':1,'template':'product-enquiry-v1'})
    with pytest.raises(ValueError,match='imported editorial'): cc.generate_preview(db,spec(requested),tmp_path)
    assert not (tmp_path/'output/concepts').exists()


REQUESTED={'email':'requested.tester@example.net','contact_name':'Requested Tester','country':'US',
           'evidence':'Synthetic: the recipient explicitly requested this one test email in the operator conversation.'}


def requested_draft(lead,signature,statement):
    from synthetic_identity import CLOSING, CONTACT_TEXT
    return {'version':1,'signature':signature,
            'source_spec':{'version':3,'template':'requested-test-v1','lead_id':lead['id'],'lead_revision':lead['revision'],
                'source_review':{'reviewer':'Synthetic operator','limitations':['No company research or website evidence; requested test only.']},
                'request':{'statement':statement}},
            'email':{'from':'hello@northwind.example.org','subject':'Northwind requested pilot test: one-time email to your inbox',
                     'body_text':'Hi Requested Tester,\n\nYou asked Northwind to send this one-time test email.'+CLOSING+CONTACT_TEXT+'\n'}}


def test_real_recovery_layout_requested_recipient_prepares_then_submits_once(db, ready, api, service, approved_package,
                                                                              configured, tmp_path, monkeypatch):
    from email import policy as email_policy
    from email.parser import BytesParser
    from app import concepts as cc, message_review as reviews
    from app.adoption_inventory import database
    from test_signature import synthetic_png
    _, base, baseline, token, protected = build(db, ready, api, service, approved_package, tmp_path, monkeypatch,
                                                layout=real_layout, create=False)
    prospect = approved_package[1]
    spec = {**{k:v for k,v in base.items() if k!='lead_id'},'target_countries':[]}
    # Refused before any pilot directory or lifecycle record exists.
    for bad,reason in [({**spec,'lead_id':prospect['id'],'requested_recipient':REQUESTED},'Exact pilot handoff inputs'),
                       ({**spec,'requested_recipient':{**REQUESTED,'email':prospect['email'].upper()}},'existing_lead'),
                       ({**spec,'requested_recipient':{**REQUESTED,'country':'usa'}},'country_invalid'),
                       ({**spec,'requested_recipient':REQUESTED,'target_countries':['US']},'purpose_targeting'),
                       ({**spec,'requested_recipient':{**REQUESTED,'company':'Invented affiliation'}},'requested recipient inputs')]:
        with pytest.raises(ValueError,match=reason): p.create(bad,'first-pilot',tmp_path)
    assert not (tmp_path/'output/pilots/lifecycle').exists() and not list(tmp_path.glob('output/pilots/*/pilot.json'))

    created = p.create({**spec,'requested_recipient':REQUESTED},'first-pilot',tmp_path)
    path, artifacts = created['database'], tmp_path / created['artifact_root']
    record = json.loads(((tmp_path / path).parent/'pilot.json').read_text())['record']
    assert record['recipient_origin']=='requested' and record['spec']['requested_recipient']==REQUESTED
    engine = p.open_context(path,tmp_path)
    try:
        with engine.connect() as conn:
            lead = dict(conn.execute(select(s.leads).where(s.leads.c.email_key==REQUESTED['email'])).mappings().one())
            assert lead['id']==record['lead_id'] and (lead['website'],lead['source_url'],lead['domain'],lead['country'])==('','','','US')
            assert conn.execute(select(s.eligibility.c.decision).where(s.eligibility.c.lead_id==lead['id'])).scalar_one()=='unknown'
            kept = dict(conn.execute(select(s.leads).where(s.leads.c.id==prospect['id'])).mappings().one())
            assert kept['email_key']==prospect['email_key'] and kept['revision']==prospect['revision']
            assert conn.execute(select(s.suppressions.c.reason).where(s.suppressions.c.target=='stopped@historical.example.com')).scalar_one()
            assert json.loads(conn.execute(select(s.gmail_control.c.config_json)).scalar_one())['recipient_allowlist']==[REQUESTED['email']]
    finally: engine.dispose()
    assert all(x['email_key']!=REQUESTED['email'] for x in database(tmp_path / record['source_database'])['rows']['leads'])
    status = p.status(path,tmp_path)
    assert not status['enabled'] and status['paused'] and 'pilot_clearance_missing' in status['blockers']

    png = artifacts/'data/email-signature/synthetic.png'
    png.parent.mkdir(parents=True,exist_ok=True); png.write_bytes(synthetic_png())
    signature = {'path':'data/email-signature/synthetic.png','sha256':sha(png)}
    draft = requested_draft(lead,signature,REQUESTED['evidence'])
    with pytest.raises(ValueError,match='pilot_requested_evidence_mismatch'):
        p.prepare(path,'draft-import',{'draft':requested_draft(lead,signature,'Invented earlier consent'),'previous':None},tmp_path)
    affiliated = {**draft,'source_spec':{**draft['source_spec'],'lead_id':prospect['id'],'lead_revision':prospect['revision']}}
    with pytest.raises(ValueError,match='pilot_contact_outside_scope'):
        p.prepare(path,'draft-import',{'draft':affiliated,'previous':None},tmp_path)
    package = p.prepare(path,'draft-import',{'draft':draft,'previous':None},tmp_path)
    manifest,_ = cc.verify_package(package['package_id'],artifacts)
    assert manifest['lead']['id']==lead['id'] and manifest['review_state']=='pending' and manifest['sendable'] is False
    assert cc.package_status(package['package_id'],artifacts)['reviews']==[]

    p.prepare(path,'eligibility',dict(email=REQUESTED['email'],decision='eligible',reason='Recipient-requested single test',
              evidence=REQUESTED['evidence'],reviewer='Synthetic operator'),tmp_path)
    review = p.prepare(path,'package-review',dict(package_id=package['package_id'],decision='approved',reviewer='Synthetic operator',
                       notes='Synthetic content decision',manifest_sha256=package['manifest_sha256']),tmp_path)
    config = {**configured,'signature':signature,'opt_out_text':'Reply to this email to opt out of further messages.'}
    made = p.prepare(path,'materialize',dict(package_id=package['package_id'],approval_id=review['review_id'],config=config),tmp_path)
    assert made['created'], made.get('readiness',{}).get('local_blockers')
    exported = next(Path(made['private_export']).glob('*.eml'))
    mime = BytesParser(policy=email_policy.default).parsebytes(exported.read_bytes())
    assert mime['To']==REQUESTED['email'] and mime['From']=='hello@northwind.example.org'
    text = mime.get_body(('plain',)).get_content()
    assert config['postal_address'].splitlines()[0] in text and config['opt_out_text'] in text

    engine = p.open_context(path,tmp_path)
    try: view = reviews.revision_view(engine,made['outbox_id'],root=artifacts)
    finally: engine.dispose()
    final = p.prepare(path,'final-review',dict(outbox_id=view['outbox_id'],revision_id=view['revision_id'],
        message_sha256=view['final_message_sha256'],revision_sha256=view['revision_sha256'],decision='approved',
        reviewer='Synthetic operator',notes='Synthetic exact message decision',previous_review_id=None),tmp_path)
    assert final['final_approval_usable']
    inputs = p.review_inputs(path,tmp_path)
    assert inputs['recipient']==REQUESTED['email'] and not any(x['direct_contact_match'] for x in inputs['unresolved_feedback'])
    assert 'pilot_clearance_missing' in p.status(path,tmp_path)['blockers']

    # Beyond preparation: the same context passes every later gate with mocked transport only.
    exact = dict(outbox_id=final['outbox_id'],revision_id=final['revision_id'],revision_sha256=final['revision_sha256'],
                 mime_sha256=final['final_message_sha256'],final_approval_id=final['review_record']['id'])
    plan = p.final_plan(path,exact,'Synthetic operator','Requested single test',int(time.time())+590,[],tmp_path)
    plan['approved'] = True
    fresh,transport = fresh_read((created,spec,baseline,token,protected),tmp_path)
    result = p.finalize(path,fresh['runtime'],plan,execute_once=True,root=tmp_path,connection_factory=transport)
    assert result['state']=='accepted' and sum(verb=='POST' for verb,_ in transport.calls)==1
    engine = p.open_context(path,tmp_path)
    try:
        with engine.connect() as conn:
            assert conn.execute(select(s.outbox.c.lead_id).where(s.outbox.c.id==final['outbox_id'])).scalar_one()==lead['id']
    finally: engine.dispose()
    assert all(sha(file)==pin for file,pin in protected.items())

    # The externally located recovery input stays tamper-evident.
    investigation = tmp_path/'output/lineage-checks/investigation.json'
    before = sha(investigation)
    investigation.write_text(investigation.read_text().replace('Synthetic','Altered'))
    assert sha(investigation)!=before
    with pytest.raises(ValueError,match='pilot_recovery_input_changed'): p.checkpoint(baseline['runtime'],tmp_path)


def test_moved_pilot_enrollment_and_reads_keep_working(activation, tmp_path):
    """The specialist chain (enrollment, mailbox read runtime, coverage, pilot context) survives a folder move."""
    import shutil
    from test_portability import _absolute_references
    created, spec, baseline, token, protected = activation
    before = (p.status(tmp_path / created['database'], tmp_path), e.status(spec['workspace'], tmp_path),
              c.status(baseline['runtime'], tmp_path))
    moved = tmp_path.parent / (tmp_path.name + ' moved') / 'Pilot Project'
    shutil.copytree(tmp_path, moved)
    (tmp_path / 'output').rename(tmp_path / 'output-before-move')  # Nothing may still read the old location.
    after = (p.status(moved / created['database'], moved), e.status(spec['workspace'], moved),
             c.status(baseline['runtime'], moved))
    assert after == before
    assert after[0]['database'] == created['database'] and not Path(created['database']).is_absolute()
    # Application state lives under output/; the test's own input documents at the root are not state.
    assert _absolute_references(moved / 'output', tmp_path) == []
