import json
from pathlib import Path
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from app import enrollment as e, gmail_delivery as g, schema as s
from app.adoption_inventory import database, sha
from app.adoption_lineage import digest
from app.db import make_engine, snapshot_sqlite
from app.outbox import reserve_attempt
from app.policy import blocked_reasons
from app.gmail_stops import record_stop
from app.gmail_api import GmailAPIError
from app.cli import app
from test_adoption_recovery import case, make_case, decide, run, bundle
from test_gmail import db, integration, ready, api, service, draft, approved_package, configured, concept, pilot, dispatch
from test_gmail_stops import stop_case


@pytest.fixture
def recovered(case, tmp_path):
    decision = decide(case, tmp_path)
    report = run(case, decision, tmp_path)
    path = bundle(report, tmp_path)
    return path, sha(path)


def create(recovered, root, name='enrolled'):
    return e.enroll(*recovered, name, root)


def gmail_partition(result):
    return next(p for p in result['partitions'] if p['namespace'] == 'mocked-api')


def test_enroll_actual_databases_and_reuse(recovered, tmp_path, service):
    original = sha(recovered[0]); calls = list(service.calls)
    result = create(recovered, tmp_path)
    assert result['state'] == 'enrolled-disposable' and not result['sendable']
    assert len(result['partitions']) == 2 and result['retained_sources'] == 3
    assert all((tmp_path / p['database']).is_file() for p in result['partitions'])
    assert any(p['after']['counts']['leads'] for p in result['partitions'])
    assert all(any('coverage unresolved' in b for b in r['blockers']) for r in result['readiness'])
    assert e.status(result['workspace'], tmp_path)['enrollment_id'] == result['enrollment_id']
    assert create(recovered, tmp_path)['reused']
    assert sha(recovered[0]) == original and service.calls == calls


@pytest.mark.parametrize('outcome', ['accepted', 'unknown', 'pending'])
def test_attempts_stops_quota_and_coverage_independent_of_other_gates(db, ready, api, service, stop_case, tmp_path, monkeypatch, outcome):
    g.set_controls(db, enabled=True, paused=False, root=tmp_path)
    if outcome == 'unknown':
        def timeout(_): raise TimeoutError('Synthetic uncertain outcome')
        service.handlers[('messages', 'send')] = timeout
        with pytest.raises(GmailAPIError): dispatch(db, ready, api, tmp_path)
    else:
        dispatch(db, ready, api, tmp_path)
        if outcome == 'pending':
            with db.begin() as conn:
                conn.execute(s.attempts.update().values(state='pending'))
                conn.execute(s.outbox.update().values(state='pending'))
                conn.execute(s.gmail_attempts.update().values(result=None,finished_at=None,provider_message_id=None,
                    provider_thread_id=None,evidence_json=None,evidence_sha256=None))
    g.set_controls(db, enabled=False, paused=True, root=tmp_path)
    record_stop(db, {**stop_case, 'action':'suppress'}, tmp_path)
    with db.begin() as conn: conn.execute(s.gmail_control.update().values(review_hold=1))
    sample = make_case(db, api, service, tmp_path, monkeypatch)
    path = bundle(run(sample, decide(sample,tmp_path), tmp_path), tmp_path)
    result = create((path,sha(path)), tmp_path)
    assert result['reserved_quota_by_namespace'] == {'mocked-api':1}
    assert result['unique_attempts'] == 1
    p = gmail_partition(result); engine = make_engine('sqlite:///' + str(tmp_path / p['database']))
    calls = list(service.calls)
    try:
        with engine.connect() as conn:
            lead = conn.execute(select(s.leads).where(s.leads.c.id == stop_case['lead_id'])).mappings().one()
            blockers = blocked_reasons(conn,lead)
            assert any('Inherited suppression' in b for b in blockers)
            assert any('Inherited global mailbox hold' in b for b in blockers)
            assert any('Inherited operator stop' in b for b in blockers)
        with pytest.raises(ValueError,match='Reconcile'): reserve_attempt(engine,ready[0]['outbox_id'])
        # Change only disposable test controls. Coverage must win over both clocks
        # and flags, before any config/path validation or mocked Gmail call.
        with engine.begin() as conn:
            conn.execute(s.gmail_control.update().values(enabled=1,paused=0,review_hold=0,last_poll_at=int(time.time()),history_id='99999'))
        monkeypatch.setattr(g,'validate_config',lambda *a,**kw: {})
        with pytest.raises(g.GmailBlocked,match='coverage unresolved'): dispatch(engine,ready,api,tmp_path)
        with engine.connect() as conn:
            row = dict(conn.execute(select(s.gmail_control)).mappings().one())
            with pytest.raises(g.GmailBlocked,match='coverage unresolved'):
                g._gate(conn,row,{},None,None,tmp_path)
        with pytest.raises(g.GmailBlocked,match='coverage unresolved'): g._start_submission(engine,'unused',api,tmp_path)
        with pytest.raises(ValueError,match='refuses existing'):
            g.initialize_integration(engine,{},tmp_path)
        assert service.calls == calls
    finally: engine.dispose()


def test_operational_and_historical_stops_are_effective_without_namespace_merging(db,ready,api,service,stop_case,tmp_path,monkeypatch):
    # Operational copy has the same contact but no Gmail identity/history.
    op = tmp_path/'op.db'; snapshot_sqlite(Path(db.url.database),op)
    engine = make_engine('sqlite:///' + str(op))
    try:
        with engine.begin() as conn:
            for table in reversed(s.metadata.sorted_tables):
                if table.name.startswith('gmail_'): conn.execute(table.delete())
            lead = conn.execute(select(s.leads).where(s.leads.c.id == stop_case['lead_id'])).mappings().one()
            conn.execute(s.suppressions.insert().values(id=str(uuid.uuid4()),scope='email',target=lead['email_key'],reason='Operational stop',created_at=1))
    finally: engine.dispose()
    record_stop(db,{**stop_case,'action':'hold'},tmp_path)
    sample=make_case(db,api,service,tmp_path,monkeypatch)
    path=bundle(run(sample,decide(sample,tmp_path),tmp_path), tmp_path); result=create((path,sha(path)),tmp_path)
    mocked=next(x for x in result['readiness'] if x['namespace']=='mocked-api' and x['lead_id']==stop_case['lead_id'])
    operational=next(x for x in result['readiness'] if x['namespace']=='operational' and x['lead_id']==stop_case['lead_id'])
    assert 'Inherited suppression: Operational stop' in mocked['blockers']
    assert any('Inherited reply hold' in b for b in mocked['blockers'])
    assert not any('Inherited reply hold' in b for b in operational['blockers'])
    assert result['reserved_quota_by_namespace']=={}


@pytest.mark.parametrize('fault',['missing_row','missing_table','conditions','bad_hash','missing_registry','missing_complete','missing_partition','stops'])
def test_missing_or_altered_metadata_refuses_dispatch(recovered,tmp_path,api,service,ready,fault):
    result=create(recovered,tmp_path); p=gmail_partition(result); path=(tmp_path / p['database'])
    if fault in {'missing_row','missing_table','conditions','bad_hash'}:
        with sqlite3.connect(path) as conn:
            if fault=='missing_row': conn.execute('DELETE FROM enrollment_state')
            if fault=='missing_table': conn.execute('DROP TABLE enrollment_state')
            if fault=='bad_hash': conn.execute("UPDATE enrollment_state SET record_sha256='bad'")
            if fault=='conditions':
                row=json.loads(conn.execute('SELECT record_json FROM enrollment_state').fetchone()[0]); row['mailbox_coverage']='resolved'
                conn.execute('UPDATE enrollment_state SET record_json=?,record_sha256=?',(json.dumps(row),digest(row)))
    if fault=='missing_registry': (tmp_path / result['workspace']).unlink()
    if fault=='missing_complete': ((tmp_path / result['workspace']).parent.parent/'complete.json').unlink()
    if fault=='missing_partition': (tmp_path / next(x['database'] for x in result['partitions'] if x!=p)).unlink()
    if fault=='stops':
        with sqlite3.connect(tmp_path / result['workspace']) as conn:
            conn.execute("INSERT INTO enrollment_stops VALUES ('bogus','{}')")
    engine=make_engine('sqlite:///'+str(path)); calls=list(service.calls)
    try:
        with pytest.raises(g.GmailBlocked,match='metadata'): dispatch(engine,ready,api,tmp_path)
        with pytest.raises((ValueError,KeyError,OSError)): e.status(result['workspace'],tmp_path)
    finally: engine.dispose()
    assert service.calls==calls


@pytest.mark.parametrize('fault',['bundle','decision','artifact','partition'])
def test_changed_bound_inputs_fail_before_creation(recovered,tmp_path,fault):
    path,pin=recovered; data=json.loads(path.read_bytes())
    if fault=='bundle': path.write_text('{}')
    if fault=='decision': (tmp_path / data['recovery']['decision']['path']).write_text('{}')
    if fault=='artifact': (tmp_path / data['recovery']['artifacts'][0]['copy']).write_bytes(b'corrupt')
    if fault=='partition': (tmp_path / data['partitions'][0]['database']).unlink()
    with pytest.raises((ValueError,KeyError,OSError)): create(recovered,tmp_path)
    assert not (tmp_path/'output/enrollments/enrolled').exists()


@pytest.mark.parametrize('name',['../data','a/b','C:\\data','', 'a'*33])
def test_unsafe_destination_ids_refused(tmp_path,name):
    with pytest.raises(ValueError): create(('missing.json','0'*64),tmp_path,name)


def test_unowned_and_linked_destinations_refused(recovered,tmp_path):
    target=tmp_path/'output/enrollments/enrolled';target.mkdir(parents=True); (target/'unrelated').write_text('preserve')
    with pytest.raises(ValueError,match='Unowned'): create(recovered,tmp_path)
    assert (target/'unrelated').read_text()=='preserve'
    # The existing local-path guard rejects aliases; use a synthetic linked parent
    # without requiring Windows developer mode privileges.
    original=Path.is_symlink
    from unittest.mock import patch
    with patch.object(Path,'is_symlink',lambda self: self==target.parent or original(self)):
        with pytest.raises(ValueError,match='non-linked'): create(recovered,tmp_path,'other')


@pytest.mark.parametrize('stage',['migration','publication'])
def test_interruption_retains_incomplete_pass_and_restarts(recovered,tmp_path,monkeypatch,stage):
    original=e.migrate if stage=='migration' else e.write_json
    def interrupted(*args,**kwargs):
        if stage=='migration' or Path(args[0]).name=='complete.json': raise RuntimeError('Synthetic interruption')
        return original(*args,**kwargs)
    monkeypatch.setattr(e,'migrate' if stage=='migration' else 'write_json',interrupted)
    with pytest.raises(RuntimeError): create(recovered,tmp_path)
    target=tmp_path/'output/enrollments/enrolled'
    assert not (target/'complete.json').exists() and (target/'pass-1').is_dir()
    if stage=='publication':
        with pytest.raises((ValueError,OSError)): e.status(target/'pass-1/workspace.db',tmp_path)
    monkeypatch.setattr(e,'migrate' if stage=='migration' else 'write_json',original)
    result=create(recovered,tmp_path)
    assert (tmp_path / result['workspace']).parent.name=='pass-2'
    assert create(recovered,tmp_path)['reused']


def test_concurrent_enrollment_reuses_one_workspace(recovered,tmp_path):
    start=Barrier(2)
    def invoke(): start.wait(timeout=20); return create(recovered,tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(invoke) for _ in range(2)]
        results=[f.result(timeout=60) for f in futures]
    assert results[0]['enrollment_id']==results[1]['enrollment_id']
    assert sum(x['reused'] for x in results)==1
    assert len(list((tmp_path/'output/enrollments/enrolled').glob('pass-*')))==1


def test_cli_enrollment_and_status(recovered,tmp_path,monkeypatch):
    enroll,status=e.enroll,e.status
    monkeypatch.setattr(e,'enroll',lambda p,h,r:enroll(p,h,r,tmp_path))
    monkeypatch.chdir(tmp_path)  # Commands run from the project folder, so printed project paths work as typed.
    runner=CliRunner(); result=runner.invoke(app,['enrollment-create','--bundle',str(recovered[0]),'--sha256',recovered[1],'--run-id','cli'])
    assert result.exit_code==0,result.output
    workspace=json.loads(result.stdout)['workspace']
    monkeypatch.setattr(e,'status',lambda p:status(p,tmp_path))
    result=runner.invoke(app,['enrollment-status','--workspace',workspace])
    assert result.exit_code==0,result.output
    assert json.loads(result.stdout)['mailbox_coverage']=='unresolved'


def test_new_reservation_is_blocked_by_coverage(recovered,tmp_path):
    result=create(recovered,tmp_path); p=gmail_partition(result)
    engine=make_engine('sqlite:///' + str(tmp_path / p['database']))
    try:
        with engine.begin() as conn:
            message=conn.execute(select(s.outbox)).mappings().first()
            conn.execute(s.outbox.update().where(s.outbox.c.id==message['id']).values(state='ready'))
        with pytest.raises(ValueError,match='coverage unresolved'): reserve_attempt(engine,message['id'])
        with engine.connect() as conn: assert not conn.execute(select(s.attempts)).first()
    finally: engine.dispose()


@pytest.mark.parametrize('fault',['artifact','history','archive','root_coverage','removed_file_index'])
def test_status_detects_enrolled_output_tampering(recovered,tmp_path,fault):
    result=create(recovered,tmp_path)
    workspace=tmp_path / result['workspace']; record=e._read(workspace)
    if fault=='artifact':
        next(p for p in (workspace.parent/'artifacts').rglob('*') if p.is_file()).write_bytes(b'corrupt')
    if fault=='history':
        with sqlite3.connect(tmp_path / gmail_partition(result)['database']) as conn: conn.execute("UPDATE leads SET notes='Conflicting record'")
    if fault=='archive':
        with sqlite3.connect(tmp_path / record['retained_sources'][0]['snapshot']) as conn: conn.execute('CREATE TABLE unexpected (id INTEGER)')
    if fault in {'root_coverage','removed_file_index'}:
        if fault=='root_coverage': record['mailbox_coverage']='resolved'
        else: record['files'].pop(next(iter(record['files'])))
        with sqlite3.connect(workspace) as conn:
            conn.execute('UPDATE enrollment_state SET record_json=?,record_sha256=?',(json.dumps(record),digest(record)))
        seal=workspace.parent.parent/'complete.json'; data=json.loads(seal.read_bytes()); data['record_sha256']=digest(record);seal.write_text(json.dumps(data))
    with pytest.raises((ValueError,KeyError,OSError)): e.status(workspace,tmp_path)
    with pytest.raises((ValueError,KeyError,OSError)): create(recovered,tmp_path)


def test_additive_migration_backup_restore_and_populated_downgrade_refusal(db,tmp_path):
    from alembic import command
    from alembic.config import Config
    from app.db import migrate
    cfg=Config(str(Path(__file__).resolve().parents[1]/'alembic.ini'))
    cfg.set_main_option('script_location',str(Path(__file__).resolve().parents[1]/'migrations'))
    with db.begin() as conn:
        cfg.attributes['connection']=conn; command.downgrade(cfg,'i20261024')
        conn.execute(s.suppressions.insert().values(id=str(uuid.uuid4()),scope='email',target='held@synthetic.example.com',reason='Keep stop',created_at=1))
    before=database(Path(db.url.database)); backup=migrate(db,backup=True)
    assert database(Path(backup))==before
    after=database(Path(db.url.database)); assert after['version']=='l20261026'
    assert e._history(before)==e._history(after)
    migrate(db); assert database(Path(db.url.database))==after
    restored=tmp_path/'restored.db';snapshot_sqlite(backup,restored);assert database(restored)==before
    with db.begin() as conn: e._insert(conn,{**e.CONDITIONS,'synthetic':'durable guard'})
    with pytest.raises(ValueError,match='must not be discarded'):
        with db.begin() as conn:
            cfg.attributes['connection']=conn;command.downgrade(cfg,'i20261024')
    assert database(Path(db.url.database))['rows']['enrollment_state']


def test_historical_owner_configuration_refusal_is_reported_without_repinning(db,integration,approved_package,configured,api,service,tmp_path,monkeypatch):
    from app import campaigns as cp, materialization as m, gmail_mailbox as box
    package,lead=approved_package
    campaign=integration['campaign']
    cp.create_campaign(db,campaign,[],'Synthetic operator','Synthetic owner test',purpose='owner_test',root=tmp_path)
    cp.record_owner_test_review(db,campaign,lead['email'],package['package_id'],package['manifest_sha256'],configured,
        'Synthetic operator','Synthetic explicit ownership permission',True,root=tmp_path)
    m.materialize_email(db,package['package_id'],package['approval_id'],configured,campaign=campaign,root=tmp_path)
    box.poll_mailbox(db,api,tmp_path);box.poll_mailbox(db,api,tmp_path)
    sample=make_case(db,api,service,tmp_path,monkeypatch)
    path=bundle(run(sample,decide(sample,tmp_path),tmp_path), tmp_path);result=create((path,sha(path)),tmp_path)
    readiness=next(r for r in result['readiness'] if r['lead_id']==lead['id'])
    assert e.COVERAGE in readiness['blockers']
    assert any('Enrolled campaign targeting blocked' in b for b in readiness['blockers'])
    row=database(tmp_path / gmail_partition(result)['database'])['rows']['gmail_control'][0]
    assert json.loads(row['config_json'])==integration
    assert create((path,sha(path)),tmp_path)['reused']


@pytest.mark.parametrize('alias',['claim','partition'])
def test_hard_linked_destination_cannot_alias_preserved_files(recovered,tmp_path,alias):
    import os
    if alias=='claim':
        original=tmp_path/'original-empty-artifact';original.write_bytes(b'')
        destination=tmp_path/'output/enrollments/.enrolled.lock';destination.parent.mkdir(parents=True)
        os.link(original,destination)
        before=sha(original)
        with pytest.raises(ValueError,match='Hard-linked'): create(recovered,tmp_path)
        assert sha(original)==before and original.read_bytes()==b''
    else:
        result=create(recovered,tmp_path)
        path=tmp_path / gmail_partition(result)['database']; original=tmp_path/'preserved-copy.db'
        os.link(path,original);before=sha(original)
        with pytest.raises(ValueError,match='Hard-linked'): e.status(result['workspace'],tmp_path)
        with pytest.raises(ValueError,match='Hard-linked'): create(recovered,tmp_path)
        assert sha(original)==before
