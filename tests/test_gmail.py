import base64
from concurrent.futures import ThreadPoolExecutor
import copy
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
import hashlib
import json
from pathlib import Path
from threading import Barrier
import time
from types import SimpleNamespace
import uuid

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import event, func, inspect, select, text
from typer.testing import CliRunner

from app.paths import portable
from app import concepts, schema as s, materialization as m, message_review as reviews
from app import gmail_delivery as g, gmail_mailbox as box
from app.gmail_api import GmailAPI, GmailAPIError
from app.gmail_transport import GmailRESTService, PinnedGoogleConnection, RESTError
from app.cli import app
from app.db import make_engine, migrate
from app.importer import import_csv
from app.policy import record_eligibility,suppress
from app.reports import status as report_status,make_report
from test_concepts import concept,pilot,snapshot
from test_materialization import approved_package,configured
from test_message_review import draft,decide
from test_visual_email import fonts,visual_config,visual_draft
from conftest import db as backend_db
from app import gmail_correlation as correlation
from test_signature import signed_config


@pytest.fixture
def db(tmp_path):
    # The controlled Gmail integration intentionally supports dedicated SQLite
    # only. Keep its whole fixture chain there, including in the PostgreSQL job.
    engine = make_engine('sqlite:///' + str(tmp_path / 'gmail-test.db'))
    try:
        migrate(engine)
        yield engine
    finally:
        engine.dispose()


def test_other_backend_or_database_is_rejected_without_writes(backend_db, integration, tmp_path):
    # This separate fixture still selects TEST_DATABASE_URL in the PostgreSQL
    # job, proving the additive schema works and the integration rejects it.
    before = snapshot(backend_db)
    reason = 'dedicated local SQLite' if backend_db.dialect.name == 'postgresql' else 'exact dedicated'
    with pytest.raises(ValueError, match=reason):
        g.initialize_integration(backend_db, integration, tmp_path)
    assert snapshot(backend_db) == before


class ScriptedGmail:
    """Mock Gmail discovery resources; no HTTP, credentials, or authentication."""
    def __init__(self):
        self.calls=[]; self.handlers={}; self.collection=None
    def users(self): self.collection=None; return self
    def messages(self): self.collection='messages'; return self
    def history(self): self.collection='history'; return self
    def request(self,name,kwargs):
        collection=self.collection
        def execute(*,num_retries):
            assert num_retries==0
            self.calls.append((collection,name,copy.deepcopy(kwargs)))
            handler=self.handlers.get((collection,name))
            if handler: return handler(kwargs)
            if name=='getProfile': return {'emailAddress':'hello@northwind.example.org','historyId':'10'}
            if (collection,name)==('messages','send'): return {'id':'provider1','threadId':'thread1'}
            if collection=='history': return {'historyId':'11'}
            if name=='list': return {}
            raise AssertionError('Unscripted mocked Gmail resource')
        return SimpleNamespace(execute=execute)
    def getProfile(self,**kwargs): return self.request('getProfile',kwargs)
    def send(self,**kwargs): return self.request('send',kwargs)
    def list(self,**kwargs): return self.request('list',kwargs)
    def get(self,**kwargs): return self.request('get',kwargs)


@pytest.fixture
def service(): return ScriptedGmail()


@pytest.fixture
def api(service): return GmailAPI(service,enabled=True,mocked=True)


@pytest.fixture(autouse=True)
def integration(db,tmp_path,monkeypatch,request):
    monkeypatch.setenv('SEND_MODE','dry-run')
    config={'version':1,'database':portable(db.url.database,tmp_path),'artifact_root':'.','sender_email':'hello@northwind.example.org',
        'mailbox_email':'hello@northwind.example.org','recipient_allowlist':['contact0@business0.com','contact1@business1.com','contact2@business2.com'],'campaign':'offline-preview',
        'lifetime_limit':3,'window_limit':2,'window_seconds':3600,'poll_max_age_seconds':300,'evidence_kind':'mocked-api'}
    config.update(getattr(request,'param',{}))
    g.initialize_integration(db,config,tmp_path)
    return config


@pytest.fixture
def ready(db,draft,tmp_path,api):
    view=decide(db,draft,tmp_path)
    auth=authorize(db,view,tmp_path)
    g.set_controls(db,enabled=True,paused=False,root=tmp_path)
    assert box.poll_mailbox(db,api,tmp_path)['poll_state']=='complete'
    assert box.poll_mailbox(db,api,tmp_path)['poll_state']=='complete'
    return view,auth


def authorize(db,view,root,**kwargs):
    return g.authorize_test(db,view['outbox_id'],view['revision_id'],view['revision_sha256'],
        view['final_message_sha256'],view['review_record']['id'],'Synthetic test operator','Synthetic controlled-test decision',root=root,**kwargs)


def dispatch(db,ready,api,root,request=None):
    view,auth=ready
    return g.dispatch(db,view['outbox_id'],auth['authorization_id'],request or str(uuid.uuid4()),api,root)


def meta(db):
    with db.connect() as conn: return dict(conn.execute(select(s.gmail_attempts)).mappings().one())


def sent_resource(db,identity='provider1',thread='thread1',**changes):
    record,data=g.attempt_snapshot(meta(db))
    return {'id':identity,'threadId':thread,'labelIds':['SENT'],
        'raw':base64.urlsafe_b64encode(data).decode(),**changes}


def reply_resource(db,body='Thanks for your note.',sender=None,headers=True,thread='thread1',identity='reply1',**extra):
    record,data=g.attempt_snapshot(meta(db)); original=BytesParser(policy=policy.default).parsebytes(data)
    message=EmailMessage(); message['From']=sender or record['recipient']; message['To']='hello@northwind.example.org'; message['Subject']='Re: Synthetic test'
    message['Message-ID']='<'+identity+'@synthetic.example.com>'
    if headers: message['In-Reply-To']=original['Message-ID']; message['References']=original['Message-ID']
    for key,value in extra.items(): message[key]=value
    message.set_content(body)
    return {'id':identity,'threadId':thread,'labelIds':['INBOX'],'raw':base64.urlsafe_b64encode(message.as_bytes()).decode()}


def poll_resource(db,api,service,root,resource,duplicate=False):
    service.handlers[('history','list')]=lambda args: {'historyId':'12','history':[{'id':'12','messagesAdded':[{'message':{'id':resource['id']}}]*(2 if duplicate else 1)}]}
    service.handlers[('messages','get')]=lambda args: resource
    return box.poll_mailbox(db,api,root)


def rewritten_resource(resource, message_id='<provider-assigned@synthetic.example.com>'):
    resource=copy.deepcopy(resource)
    data,message=box.raw_message(resource)
    message.replace_header('Message-ID',message_id)
    message['Received']='by synthetic.example.com; Fri, 23 Oct 2026 20:00:00 +0000'
    message['Date']='Fri, 23 Oct 2026 20:00:00 +0000'
    resource['raw']=base64.urlsafe_b64encode(message.as_bytes(policy=policy.SMTP)).decode()
    return resource


def rewritten_reply(db,body='Test received.\n\nFrom: hello@northwind.example.org\nPlease unsubscribe me',identity='reply1'):
    resource=reply_resource(db,body=body,identity=identity)
    data,message=box.raw_message(resource)
    message.replace_header('In-Reply-To','<provider-assigned@synthetic.example.com>')
    message.replace_header('References','<provider-assigned@synthetic.example.com>')
    resource['raw']=base64.urlsafe_b64encode(message.as_bytes()).decode()
    return resource


def stored_event(db,resource):
    with db.connect() as conn:
        return dict(conn.execute(select(s.gmail_mailbox_messages).where(
            s.gmail_mailbox_messages.c.provider_id==resource['id'])).mappings().one())


@pytest.fixture
def association_case(db,ready,api,service,tmp_path):
    accepted=dispatch(db,ready,api,tmp_path)
    g.set_controls(db,enabled=False,paused=True,root=tmp_path)
    sent=rewritten_resource(sent_resource(db))
    reply=rewritten_reply(db)
    poll_resource(db,api,service,tmp_path,reply)
    poll_resource(db,api,service,tmp_path,sent)
    return accepted,sent,reply


def test_rewritten_id_association_reprocess_preserves_original_and_is_idempotent(db,association_case,api,service,tmp_path):
    accepted,sent,reply=association_case
    original=stored_event(db,reply); before_meta=meta(db)
    assert original['classification']=='ambiguous'
    bound=correlation.associate_sent(db,accepted['attempt_id'],stored_event(db,sent)['id'],api,'operator','verify saved Sent',tmp_path)
    assert bound['created']
    assert not correlation.associate_sent(db,accepted['attempt_id'],stored_event(db,sent)['id'],api,'operator','repeat',tmp_path)['created']
    processed=correlation.reprocess_event(db,original['id'],'operator','automatic reprocess',tmp_path)
    assert processed['created'] and processed['classification']=='reply'
    assert processed['matched_attempt_id']==accepted['attempt_id']
    assert not correlation.reprocess_event(db,original['id'],'operator','repeat',tmp_path)['created']
    poll_resource(db,api,service,tmp_path,reply,True)
    assert stored_event(db,reply)==original and meta(db)==before_meta
    with db.connect() as conn:
        assert len(correlation.classification_history(conn,original))==1
        assert conn.execute(select(func.count()).select_from(s.gmail_contact_holds)).scalar_one()==1
        assert conn.execute(select(func.count()).select_from(s.suppressions)).scalar_one()==0
        assert conn.execute(select(s.attempts.c.state)).scalar_one()=='accepted'
        assert conn.execute(select(s.gmail_control.c.enabled,s.gmail_control.c.paused)).one()==(0,1)
    assert sum(c[1]=='send' for c in service.calls)==1


@pytest.mark.parametrize('change',['mailbox','provider','thread','label','recipient','subject','body','sender','extra_header','duplicate_id','mime_structure'])
def test_association_rejects_mismatched_evidence_without_writes(db,association_case,api,service,tmp_path,change):
    accepted,sent,reply=association_case
    event_row=stored_event(db,sent)
    if change=='mailbox':
        service.handlers[(None,'getProfile')]=lambda _: {'emailAddress':'wrong@synthetic.example.com','historyId':'10'}
    else:
        resource=copy.deepcopy(sent);_,message=box.raw_message(resource)
        if change=='provider': resource['id']='different'
        elif change=='thread': resource['threadId']='different'
        elif change=='label': resource['labelIds']=[]
        elif change=='recipient': message.replace_header('To','outsider@synthetic.example.com')
        elif change=='subject': message.replace_header('Subject','Changed')
        elif change=='sender': message.replace_header('From','wrong@synthetic.example.com')
        elif change=='body':
            part=next(p for p in message.walk() if p.get_content_type()=='text/plain')
            part.set_content('Changed authored content')
        elif change=='extra_header':message['X-Unrecognized-Authored-Header']='changed'
        elif change=='duplicate_id':message._headers.append(('Message-ID','<another@synthetic.example.com>'))
        elif change=='mime_structure':message.set_type('multipart/mixed')
        resource['raw']=base64.urlsafe_b64encode(message.as_bytes()).decode()
        with db.begin() as conn:
            conn.execute(s.gmail_mailbox_messages.update().where(s.gmail_mailbox_messages.c.id==event_row['id']).values(
                provider_id=resource['id'],resource_json=json.dumps(resource),content_sha256=hashlib.sha256(box.raw_message(resource)[0]).hexdigest()))
    before=snapshot(db)
    with pytest.raises((ValueError,KeyError)):
        correlation.associate_sent(db,accepted['attempt_id'],event_row['id'],api,'operator','test mismatch',tmp_path)
    assert snapshot(db)==before


@pytest.mark.parametrize('body,expected',[
    ('Test received.\n> Please unsubscribe me','reply'),
    ('Test received.\n   > unsubscribe','reply'),
    ('Test received.\nFrom: hello@northwind.example.org\nPlease unsubscribe me','reply'),
    ('Test received.\nOn Friday someone wrote:\nunsubscribe','reply'),
    ('Please unsubscribe me\n\nFrom: hello@northwind.example.org\nOriginal text','opt_out'),
    ('Please unsubscribe me.\n\nFrom: hello@northwind.example.org\nOriginal text','opt_out'),
    ('Test received.\nFrom: hello@northwind.example.org\nPlease unsubscribe me.','reply'),
    ('Do not unsubscribe me.\nFrom: hello@northwind.example.org\nPlease unsubscribe me.','reply'),
    ('You said please unsubscribe me.','reply'),
])
def test_association_new_ingestion_quote_and_separate_optout(db,association_case,api,service,tmp_path,body,expected):
    accepted,sent,_=association_case
    correlation.associate_sent(db,accepted['attempt_id'],stored_event(db,sent)['id'],api,'operator','test',tmp_path)
    reply=rewritten_reply(db,body,identity='newreply')
    poll_resource(db,api,service,tmp_path,reply)
    assert stored_event(db,reply)['classification']==expected
    with db.connect() as conn:
        assert conn.execute(select(func.count()).select_from(s.gmail_contact_holds)).scalar_one()==1
        assert conn.execute(select(func.count()).select_from(s.suppressions)).scalar_one()==(1 if expected=='opt_out' else 0)


@pytest.mark.parametrize('change',['no_headers','wrong_parent','multiple_parents','duplicate_parent','wrong_sender'])
def test_association_ambiguous_reply_cannot_match_by_subject_sender_or_thread(db,association_case,api,service,tmp_path,change):
    accepted,sent,_=association_case
    correlation.associate_sent(db,accepted['attempt_id'],stored_event(db,sent)['id'],api,'operator','test',tmp_path)
    reply=rewritten_reply(db,identity='ambiguousreply');_,message=box.raw_message(reply)
    if change=='no_headers':del message['In-Reply-To'];del message['References']
    elif change=='wrong_parent':message.replace_header('In-Reply-To','<different@synthetic.example.com>')
    elif change=='multiple_parents':message.replace_header('In-Reply-To',str(message['In-Reply-To'])+' <different@synthetic.example.com>')
    elif change=='duplicate_parent':message._headers.append(('In-Reply-To',str(message['In-Reply-To'])))
    elif change=='wrong_sender':message.replace_header('From','wrong@synthetic.example.com')
    reply['raw']=base64.urlsafe_b64encode(message.as_bytes()).decode()
    poll_resource(db,api,service,tmp_path,reply)
    event_row=stored_event(db,reply)
    assert event_row['classification']=='ambiguous'
    assert correlation.reprocess_event(db,event_row['id'],'operator','test',tmp_path)['classification']=='ambiguous'
    with db.connect() as conn:
        assert conn.execute(select(func.count()).select_from(s.gmail_contact_holds)).scalar_one()==0


def test_punctuated_optout_upgrades_saved_reply_once_without_weakening_stops(db,association_case,api,service,tmp_path,monkeypatch):
    accepted,sent,normal=association_case
    correlation.associate_sent(db,accepted['attempt_id'],stored_event(db,sent)['id'],api,'operator','test',tmp_path)
    normal_event=stored_event(db,normal)
    correlation.reprocess_event(db,normal_event['id'],'operator','normal receipt',tmp_path)
    resource=rewritten_reply(db,'Please unsubscribe me.\nFrom: hello@northwind.example.org\nOriginal text',identity='punctuated')
    classifier=box._classification
    # Reproduce the earlier classifier's persisted reply and cached audit decision.
    def legacy(*args):
        attempt,kind,reason=classifier(*args)
        return attempt,'reply' if kind=='opt_out' else kind,reason
    with monkeypatch.context() as patch:
        patch.setattr(box,'_classification',legacy)
        patch.setattr(box,'CLASSIFICATION_VERSION',1)
        poll_resource(db,api,service,tmp_path,resource)
        original=stored_event(db,resource)
        assert original['classification']=='reply'
        assert correlation.reprocess_event(db,original['id'],'operator','legacy decision',tmp_path)['classification']=='reply'
    with db.connect() as conn:
        holds=[dict(r) for r in conn.execute(select(s.gmail_contact_holds)).mappings()]
        normal_history=correlation.classification_history(conn,normal_event)
        assert normal_history[-1]['classification']=='reply'
        assert conn.execute(select(func.count()).select_from(s.suppressions)).scalar_one()==0
    result=correlation.reprocess_event(db,original['id'],'operator','updated classifier',tmp_path)
    assert result['created'] and result['classification']=='opt_out'
    assert result['matched_attempt_id']==accepted['attempt_id']
    after=snapshot(db)
    repeat=correlation.reprocess_event(db,original['id'],'operator','repeat',tmp_path)
    assert not repeat['created'] and repeat['reclassification_id']==result['reclassification_id']
    assert snapshot(db)==after and stored_event(db,resource)==original
    with db.connect() as conn:
        assert [r['classification'] for r in correlation.classification_history(conn,original)]==['reply','opt_out']
        assert correlation.classification_history(conn,normal_event)==normal_history
        assert [dict(r) for r in conn.execute(select(s.gmail_contact_holds)).mappings()]==holds
        assert conn.execute(select(func.count()).select_from(s.suppressions)).scalar_one()==1
    # A later classifier may neither downgrade the stop nor rematch its attempt.
    for rematch in (False,True):
        def changed(*args):
            attempt,kind,reason=classifier(*args)
            if rematch:attempt=dict(attempt,attempt_id=str(uuid.uuid4()))
            return attempt,kind if rematch else 'reply',reason
        with monkeypatch.context() as patch:
            patch.setattr(box,'_classification',changed)
            patch.setattr(box,'CLASSIFICATION_VERSION',box.CLASSIFICATION_VERSION + 1)
            with pytest.raises(ValueError):
                correlation.reprocess_event(db,original['id'],'operator','must fail closed',tmp_path)
        assert snapshot(db)==after


def test_association_audit_tampering_and_conflicting_raw_versions_fail_closed(db,association_case,api,tmp_path):
    accepted,sent,reply=association_case
    correlation.associate_sent(db,accepted['attempt_id'],stored_event(db,sent)['id'],api,'operator','test',tmp_path)
    with db.begin() as conn:
        row=dict(conn.execute(select(s.gmail_sent_associations)).mappings().one())
        conn.execute(s.gmail_sent_associations.update().values(sent_message_id='<tampered@example.com>'))
    before=snapshot(db)
    with pytest.raises(ValueError):correlation.reprocess_event(db,stored_event(db,reply)['id'],'operator','test',tmp_path)
    assert snapshot(db)==before
    with db.begin() as conn:
        conn.execute(s.gmail_sent_associations.update().values(sent_message_id=row['sent_message_id']))
        event_row=dict(conn.execute(select(s.gmail_mailbox_messages).where(s.gmail_mailbox_messages.c.provider_id==sent['id'])).mappings().one())
        event_row.update(id=str(uuid.uuid4()),content_sha256='0'*64)
        conn.execute(s.gmail_mailbox_messages.insert().values(**event_row))
    before=snapshot(db)
    with pytest.raises(ValueError):correlation.reprocess_event(db,stored_event(db,reply)['id'],'operator','test',tmp_path)
    assert snapshot(db)==before


def test_reprocessing_side_effect_failure_rolls_back_audit(db,association_case,api,tmp_path,monkeypatch):
    accepted,sent,reply=association_case
    correlation.associate_sent(db,accepted['attempt_id'],stored_event(db,sent)['id'],api,'operator','test',tmp_path)
    before=snapshot(db)
    def fail(*args):raise RuntimeError('synthetic rollback')
    monkeypatch.setattr(box,'_apply_response',fail)
    with pytest.raises(RuntimeError):correlation.reprocess_event(db,stored_event(db,reply)['id'],'operator','test',tmp_path)
    assert snapshot(db)==before


def test_reclassification_history_retains_ambiguous_decision_and_rejects_tampering(db,association_case,api,tmp_path):
    accepted,sent,reply=association_case
    original=stored_event(db,reply)
    first=correlation.reprocess_event(db,original['id'],'operator','before association',tmp_path)
    assert first['classification']=='ambiguous'
    correlation.associate_sent(db,accepted['attempt_id'],stored_event(db,sent)['id'],api,'operator','verify',tmp_path)
    assert correlation.reprocess_event(db,original['id'],'operator','after association',tmp_path)['classification']=='reply'
    with db.connect() as conn:
        assert [r['classification'] for r in correlation.classification_history(conn,original)]==['ambiguous','reply']
    with db.begin() as conn:
        conn.execute(s.gmail_reclassifications.update().where(s.gmail_reclassifications.c.sequence==1).values(classification='opt_out'))
    before=snapshot(db)
    with pytest.raises(ValueError):correlation.reprocess_event(db,original['id'],'operator','tampered',tmp_path)
    assert snapshot(db)==before


def test_visual_association_requires_exact_assets_and_recipients(db,visual_draft,api,service,tmp_path):
    view=decide(db,visual_draft,tmp_path); auth=authorize(db,view,tmp_path)
    g.set_controls(db,enabled=True,paused=False,root=tmp_path)
    box.poll_mailbox(db,api,tmp_path);box.poll_mailbox(db,api,tmp_path)
    accepted=dispatch(db,(view,auth),api,tmp_path)
    g.set_controls(db,enabled=False,paused=True,root=tmp_path)
    sent=rewritten_resource(sent_resource(db));poll_resource(db,api,service,tmp_path,sent)
    event_row=stored_event(db,sent)
    for change in ['asset','cid','cc','attachment']:
        changed=copy.deepcopy(sent);_,msg=box.raw_message(changed)
        image=next(p for p in msg.walk() if p.get_content_type()=='image/png')
        if change=='asset': image.set_payload(base64.b64encode(b'altered image').decode())
        elif change=='cid': image.replace_header('Content-ID','<changed@synthetic.example.com>')
        elif change=='cc': msg['Cc']='outsider@synthetic.example.com'
        elif change=='attachment': image.replace_header('Content-Disposition','attachment; filename="changed.png"')
        changed['raw']=base64.urlsafe_b64encode(msg.as_bytes()).decode()
        with db.begin() as conn:
            conn.execute(s.gmail_mailbox_messages.update().where(s.gmail_mailbox_messages.c.id==event_row['id']).values(
                resource_json=json.dumps(changed),content_sha256=hashlib.sha256(box.raw_message(changed)[0]).hexdigest()))
        before=snapshot(db)
        with pytest.raises(ValueError):correlation.associate_sent(db,accepted['attempt_id'],event_row['id'],api,'operator','mismatch',tmp_path)
        assert snapshot(db)==before
    with db.begin() as conn:
        conn.execute(s.gmail_mailbox_messages.update().where(s.gmail_mailbox_messages.c.id==event_row['id']).values(**event_row))
    assert correlation.associate_sent(db,accepted['attempt_id'],event_row['id'],api,'operator','exact assets',tmp_path)['created']


def test_provider_transfer_encoding_and_text_newlines_are_understood():
    original=EmailMessage();original['From']='hello@northwind.example.org';original['To']='test@synthetic.example.com'
    original['Message-ID']='<original@synthetic.example.com>';original.set_content('same text\nnext line\n',cte='quoted-printable')
    sent=copy.deepcopy(original);sent.replace_header('Message-ID','<changed@synthetic.example.com>')
    sent.set_content('same text\r\nnext line\r\n',cte='base64')
    assert correlation._authored(original)==correlation._authored(sent)
    sent.set_content('changed text',cte='base64')
    assert correlation._authored(original)!=correlation._authored(sent)


def test_correlation_migration_preserves_populated_f_and_refuses_audit_downgrade(db,association_case,api,tmp_path):
    accepted,sent,reply=association_case
    cfg=Config(str(Path(__file__).resolve().parents[1]/'alembic.ini'))
    cfg.set_main_option('script_location',str(Path(__file__).resolve().parents[1]/'migrations'))
    prior={k:v for k,v in snapshot(db).items() if k not in {'gmail_sent_associations','gmail_reclassifications'}}
    with db.begin() as conn:
        cfg.attributes['connection']=conn;command.downgrade(cfg,'f20261023')
    migrate(db)
    assert {k:v for k,v in snapshot(db).items() if k in prior}==prior
    correlation.associate_sent(db,accepted['attempt_id'],stored_event(db,sent)['id'],api,'operator','test',tmp_path)
    correlation.reprocess_event(db,stored_event(db,reply)['id'],'operator','test',tmp_path)
    before=snapshot(db)
    with pytest.raises(ValueError,match='must not be discarded'):
        with db.begin() as conn:
            cfg.attributes['connection']=conn;command.downgrade(cfg,'f20261023')
    assert snapshot(db)==before


def test_reprocess_concurrent_requests_are_idempotent(db,association_case,api,tmp_path):
    accepted,sent,reply=association_case
    correlation.associate_sent(db,accepted['attempt_id'],stored_event(db,sent)['id'],api,'operator','test',tmp_path)
    identity=stored_event(db,reply)['id'];barrier=Barrier(2)
    def work(_):
        barrier.wait(timeout=10)
        return correlation.reprocess_event(db,identity,'operator','test',tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(work,range(2)))
    assert sum(r['created'] for r in results)==1
    assert len({r['reclassification_id'] for r in results})==1


def test_disabled_defaults_and_explicit_configuration(db,integration,api,tmp_path):
    assert not g.status(db,root=tmp_path)['enabled'] and g.status(db,root=tmp_path)['paused']
    with pytest.raises(ValueError,match='disabled'): GmailAPI().profile()
    with pytest.raises(ValueError): GmailAPI(api.service,enabled=True).profile()  # Real path blocked in dry-run.
    with pytest.raises(ValueError,match='existing records'): g.initialize_integration(db,integration,tmp_path)
    for key in integration:
        bad=dict(integration); bad.pop(key)
        with pytest.raises(ValueError): g.validate_config(bad,db,tmp_path)
    with pytest.raises(ValueError): g.validate_config({**integration,'database':str(tmp_path/'data/outreach.db')},db,tmp_path)


@pytest.mark.parametrize('header,value',[('To','outside@synthetic.example.com'),('Cc','outside@synthetic.example.com'),
    ('Bcc','outside@synthetic.example.com'),('Resent-To','outside@synthetic.example.com'),('To','Group:contact0@business0.com;'),
    ('From','outsider@synthetic.example.com'),('Sender','outsider@synthetic.example.com'),('Reply-To','outsider@synthetic.example.com'),
    ('To','contact0+tag@business0.com'),('To','contact0@business0.com, outsider@synthetic.example.com')])
def test_allowlist_bypasses_fail_closed(integration,header,value):
    message=EmailMessage(); message['From']='hello@northwind.example.org'; message['To']='contact0@business0.com'
    if header in message: message.replace_header(header,value)
    else: message[header]=value
    message.set_content('Synthetic only')
    with pytest.raises(ValueError): g.recipients(message.as_bytes(),integration)


def test_all_recipient_headers_checked_even_with_approved_to(integration):
    message=EmailMessage(); message['From']='hello@northwind.example.org'; message['To']='contact0@business0.com'
    message['Cc']='contact0@business0.com'; message['Bcc']='contact0@business0.com'; message.set_content('Synthetic')
    assert g.recipients(message.as_bytes(),integration)
    with pytest.raises(ValueError): g.recipients(message.as_bytes()+b'',{**integration,'recipient_allowlist':[]})
    raw=message.as_bytes().replace(b'To: contact0@business0.com',b'To: contact0@business0.com\nTo: other@synthetic.example.com')
    with pytest.raises(ValueError): g.recipients(raw,integration)


def test_exact_visual_snapshot_pending_before_single_send(db,visual_draft,tmp_path,api,service):
    view=decide(db,visual_draft,tmp_path); auth=authorize(db,view,tmp_path)
    g.set_controls(db,enabled=True,paused=False,root=tmp_path); box.poll_mailbox(db,api,tmp_path); box.poll_mailbox(db,api,tmp_path)
    exported=Path(m.export_draft(db,view['outbox_id'],tmp_path))/'message.eml'
    def send(args):
        with db.connect() as conn:
            assert conn.execute(select(s.attempts.c.state)).scalar_one()=='pending'
        assert base64.urlsafe_b64decode(args['body']['raw'])==exported.read_bytes()
        assert meta(db)['started_at'] is not None
        return {'id':'visual1','threadId':'visualthread'}
    service.handlers[('messages','send')]=send
    response=dispatch(db,(view,auth),api,tmp_path)
    assert response['state']=='accepted' and response['delivery']=='unverified' and response['inbox_placement']=='unavailable'
    assert response['mocked_api'] and response['real_emails_sent']==0
    assert report_status(db)['mocked_api']
    assert 'MOCKED GMAIL API' in Path(make_report(db,tmp_path/'report.html')).read_text()


@pytest.mark.parametrize('mutation',['final','package','test_authorization','eligibility','suppressed','mime','source','paused','disabled','poll_stale'])
def test_current_blockers_prevent_attempt(db,ready,approved_package,concept,api,service,tmp_path,mutation):
    view,auth=ready
    if mutation=='final': decide(db,view,tmp_path,'revoked',view['review_record']['id'])
    elif mutation=='package':
        p=approved_package[0]; concepts.record_review(p['package_id'],'rejected','Synthetic reviewer','Stop',p['manifest_sha256'],tmp_path)
    elif mutation=='test_authorization': authorize(db,view,tmp_path,decision='revoked',previous_id=auth['authorization_id'])
    elif mutation=='eligibility': record_eligibility(db,approved_package[1]['email'],'held','Hold','Synthetic','Reviewer')
    elif mutation=='suppressed': suppress(db,approved_package[1]['email'],'Synthetic stop')
    elif mutation=='mime':
        with db.begin() as conn: conn.execute(s.outbox.update().values(subject='Tampered'))
    elif mutation=='source': (tmp_path / concept[1]['text_path']).write_text('Changed')
    elif mutation in {'paused','disabled'}: g.set_controls(db,enabled=mutation!='disabled',paused=mutation=='paused',root=tmp_path)
    else:
        with db.begin() as conn: conn.execute(s.gmail_control.update().values(last_poll_at=1))
    with pytest.raises(ValueError): dispatch(db,ready,api,tmp_path)
    with db.connect() as conn: assert conn.execute(select(func.count()).select_from(s.attempts)).scalar_one()==0
    assert not any(c[1]=='send' for c in service.calls)


def test_altered_png_blocks_current_approval(db,visual_draft,visual_config,tmp_path,api,service):
    view=decide(db,visual_draft,tmp_path); auth=authorize(db,view,tmp_path)
    g.set_controls(db,enabled=True,paused=False,root=tmp_path); box.poll_mailbox(db,api,tmp_path); box.poll_mailbox(db,api,tmp_path)
    (Path(visual_config[1]['directory'])/'mobile.png').write_bytes(b'Tampered PNG')
    with pytest.raises(ValueError): dispatch(db,(view,auth),api,tmp_path)
    assert not any(c[1]=='send' for c in service.calls)


def test_altered_signature_blocks_dispatch_before_attempt(db,approved_package,signed_config,tmp_path,api,service):
    package=approved_package[0]
    created=m.materialize_email(db,package['package_id'],package['approval_id'],signed_config,root=tmp_path)
    view=decide(db,reviews.revision_view(db,created['outbox_id'],root=tmp_path),tmp_path)
    auth=authorize(db,view,tmp_path)
    g.set_controls(db,enabled=True,paused=False,root=tmp_path)
    box.poll_mailbox(db,api,tmp_path); box.poll_mailbox(db,api,tmp_path)
    (tmp_path/signed_config['signature']['path']).write_bytes(b'Tampered signature')
    with pytest.raises(ValueError): dispatch(db,(view,auth),api,tmp_path)
    with db.connect() as conn:
        assert conn.execute(select(func.count()).select_from(s.attempts)).scalar_one()==0
    assert not any(call[1]=='send' for call in service.calls)


@pytest.mark.parametrize('same',[True,False])
def test_duplicate_concurrent_dispatch_single_attempt(db,ready,api,service,tmp_path,same):
    barrier=Barrier(2); request=str(uuid.uuid4())
    def worker(_):
        barrier.wait(timeout=10)
        try: return dispatch(db,ready,api,tmp_path,request if same else None)
        except ValueError: return {'state':'blocked'}
    with ThreadPoolExecutor(max_workers=2) as pool: rows=list(pool.map(worker,range(2)))
    assert any(r['state']=='accepted' for r in rows)
    with db.connect() as conn: assert conn.execute(select(func.count()).select_from(s.attempts)).scalar_one()==1
    assert sum(c[1]=='send' for c in service.calls)==1
    assert dispatch(db,ready,api,tmp_path,request)['state']=='accepted' if same else True


def test_limits_reservation_rollback_and_no_simulation_evidence(db,ready,api,service,tmp_path):
    with db.begin() as conn:
        row=dict(conn.execute(select(s.gmail_control)).mappings().one()); cfg=json.loads(row['config_json']); cfg['lifetime_limit']=1; cfg['window_limit']=1
        conn.execute(s.gmail_control.update().values(config_json=json.dumps(cfg,sort_keys=True,separators=(',',':')),config_sha256='invalid'))
    with pytest.raises(ValueError): dispatch(db,ready,api,tmp_path)
    with db.connect() as conn: assert conn.execute(select(func.count()).select_from(s.attempts)).scalar_one()==0


@pytest.mark.parametrize('crash',['before_start','during_send','after_provider_acceptance'])
def test_timeout_crash_recovery_and_empty_search_never_retries(db,ready,api,service,tmp_path,monkeypatch,crash):
    if crash=='before_start':
        monkeypatch.setattr(g,'_start_submission',lambda *args: (_ for _ in ()).throw(RuntimeError('Synthetic worker crash')))
    else:
        def send(args):
            if crash=='after_provider_acceptance': service.accepted_raw=args['body']['raw']
            raise TimeoutError('Sensitive provider body must never be logged')
        service.handlers[('messages','send')]=send
    with pytest.raises((RuntimeError,GmailAPIError)): dispatch(db,ready,api,tmp_path)
    identity=meta(db)['attempt_id']; assert g.status(db,identity,tmp_path)['state']=='unknown'
    with pytest.raises(ValueError): dispatch(db,ready,api,tmp_path)
    reconciled=box.reconcile(db,identity,api,'Synthetic operator','Inspected Sent evidence',tmp_path)
    assert reconciled['reconciliation']==('not_submitted' if crash=='before_start' else 'unknown')
    if crash!='before_start': assert reconciled['state']=='unknown'
    with pytest.raises(ValueError): dispatch(db,ready,api,tmp_path)


def test_sent_evidence_requires_unique_full_content_not_message_id_alone(db,ready,api,service,tmp_path):
    def timeout(args): raise TimeoutError()
    service.handlers[('messages','send')]=timeout
    with pytest.raises(GmailAPIError): dispatch(db,ready,api,tmp_path)
    resource=sent_resource(db)
    service.handlers[('messages','list')]=lambda args:{'messages':[{'id':'provider1'}]}
    altered=copy.deepcopy(resource); raw=base64.urlsafe_b64decode(altered['raw']).replace(b'Subject:',b'Subject: Tampered ',1)
    altered['raw']=base64.urlsafe_b64encode(raw).decode()
    service.handlers[('messages','get')]=lambda args:altered
    identity=meta(db)['attempt_id']
    assert box.reconcile(db,identity,api,'Synthetic operator','Wrong bytes',tmp_path)['state']=='unknown'
    service.handlers[('messages','get')]=lambda args:resource
    accepted=box.reconcile(db,identity,api,'Synthetic operator','Exact Sent evidence',tmp_path)
    assert accepted['state']=='accepted' and accepted['delivery']=='unverified'
    assert not box.reconcile(db,identity,api,'Synthetic operator','Exact Sent evidence',tmp_path)['reconciliation_created']


@pytest.mark.parametrize('kind',['reply','opt_out','quoted_footer','thread_only','headers_only','ambiguous','auto_reply'])
def test_mailbox_correlation_stops_and_duplicate_events(db,ready,api,service,tmp_path,pilot,approved_package,configured,kind):
    response=dispatch(db,ready,api,tmp_path)
    resource=reply_resource(db,body='unsubscribe' if kind=='opt_out' else 'A useful reply.\n> unsubscribe' if kind=='quoted_footer' else 'Thanks',
        headers=kind!='thread_only',thread='unknown_thread' if kind=='headers_only' else 'thread1',
        sender='outsider@synthetic.example.com' if kind=='ambiguous' else None,
        **({'Auto-Submitted':'auto-replied'} if kind=='auto_reply' else {}))
    assert poll_resource(db,api,service,tmp_path,resource,True)['poll_state']=='complete'
    assert poll_resource(db,api,service,tmp_path,resource)['poll_state']=='complete'
    with db.connect() as conn:
        event_row=conn.execute(select(s.gmail_mailbox_messages)).mappings().one()
        assert event_row['classification']==('ambiguous' if kind in {'ambiguous','thread_only'} else 'opt_out' if kind=='opt_out' else 'reply')
        assert conn.execute(select(func.count()).select_from(s.gmail_contact_holds)).scalar_one()==(0 if kind in {'ambiguous','thread_only'} else 1)
        assert conn.execute(select(func.count()).select_from(s.suppressions)).scalar_one()==(1 if kind=='opt_out' else 0)
    import_csv(db,pilot)
    p=approved_package[0]
    next_step=m.materialize_email(db,p['package_id'],p['approval_id'],configured,step=1,root=tmp_path)
    if kind not in {'ambiguous','thread_only'}: assert next_step['state']=='blocked'
    if kind=='opt_out':
        later=m.materialize_email(db,p['package_id'],p['approval_id'],configured,campaign='different',root=tmp_path)
        assert later['state']=='blocked'


def test_durable_pagination_cursor_and_expiry_recovery(db,api,service,tmp_path):
    calls=[]
    def list_page(args):
        calls.append(args.get('pageToken'))
        return {'nextPageToken':'page2'} if not args.get('pageToken') else {}
    service.handlers[('messages','list')]=list_page
    first=box.poll_mailbox(db,api,tmp_path,max_pages=1)
    assert first['poll_state']=='incomplete'
    assert box.poll_mailbox(db,api,tmp_path,max_pages=1)['poll_state']=='complete' and calls==[None,'page2']
    with db.connect() as conn:
        row=conn.execute(select(s.gmail_control)).mappings().one(); assert row['history_id']=='10' and row['last_poll_at'] is None
    def expired(args):
        error=RuntimeError(); error.resp=SimpleNamespace(status=404); raise error
    service.handlers[('history','list')]=expired
    assert box.poll_mailbox(db,api,tmp_path)['poll_state']=='cursor_expired'
    with db.connect() as conn: assert conn.execute(select(s.gmail_control.c.history_id)).scalar_one() is None
    service.handlers.pop(('messages','list')); service.handlers.pop(('history','list'))
    assert box.poll_mailbox(db,api,tmp_path)['poll_state']=='complete'
    assert box.poll_mailbox(db,api,tmp_path)['poll_state']=='complete'


def test_history_pagination_preserves_start_cursor_and_retries_failed_page(db,ready,api,service,tmp_path):
    starts=[]; failed=[False]
    def history(args):
        starts.append((args['startHistoryId'],args.get('pageToken')))
        if not args.get('pageToken'): return {'historyId':'15','nextPageToken':'next'}
        if not failed[0]: failed[0]=True; raise TimeoutError()
        return {'historyId':'20'}
    service.handlers[('history','list')]=history
    with pytest.raises(GmailAPIError): box.poll_mailbox(db,api,tmp_path)
    with db.connect() as conn: assert conn.execute(select(s.gmail_control.c.history_id)).scalar_one()=='11'
    assert box.poll_mailbox(db,api,tmp_path)['poll_state']=='complete'
    assert starts==[('11',None),('11','next'),('11','next')]
    with db.connect() as conn: assert conn.execute(select(s.gmail_control.c.history_id)).scalar_one()=='20'


def test_revocation_boundary_before_marker_blocks_after_marker_cannot_retract(db,ready,api,service,tmp_path,monkeypatch):
    view,auth=ready; original=g._start_submission
    def before(*args):
        authorize(db,view,tmp_path,decision='revoked',previous_id=auth['authorization_id'])
        return original(*args)
    monkeypatch.setattr(g,'_start_submission',before)
    response=dispatch(db,ready,api,tmp_path)
    assert response['state']=='failed' and response['result']=='not_submitted' and meta(db)['started_at'] is None
    assert not any(c[1]=='send' for c in service.calls)


def test_revocation_during_api_call_is_recorded_but_does_not_retract(db,ready,api,service,tmp_path):
    view,auth=ready
    def after_marker(args):
        assert meta(db)['started_at'] is not None
        authorize(db,view,tmp_path,decision='revoked',previous_id=auth['authorization_id'])
        decide(db,view,tmp_path,'revoked',view['review_record']['id'])
        return {'id':'provider1','threadId':'thread1'}
    service.handlers[('messages','send')]=after_marker
    assert dispatch(db,ready,api,tmp_path)['state']=='accepted'
    with pytest.raises(ValueError): dispatch(db,ready,api,tmp_path)


def test_api_errors_are_sanitized_and_do_not_replay_send(service):
    api=GmailAPI(service,enabled=True,mocked=True)
    def fail(args): raise RuntimeError('PRIVATE TOKEN OR MAIL CONTENT')
    service.handlers[('messages','send')]=fail
    with pytest.raises(GmailAPIError) as caught: api.submit(b'Synthetic MIME')
    assert 'PRIVATE' not in str(caught.value) and sum(c[1]=='send' for c in service.calls)==1


def test_local_cli_never_opens_environment_db(tmp_path,monkeypatch,integration):
    monkeypatch.setenv('DATABASE_URL','sqlite:///do-not-open.db')
    config={**integration,'database':str(tmp_path/'output/gmail-integrations'/str(uuid.uuid4())/'integration.db')}
    path=tmp_path/'synthetic-config.json'; path.write_text(json.dumps(config))
    create,open_db=g.create_integration,g.open_integration
    monkeypatch.setattr(g,'create_integration',lambda cfg:create(cfg,tmp_path))
    monkeypatch.setattr(g,'open_integration',lambda p:open_db(p,tmp_path))
    status_function=g.status
    def status_for_test(engine,*args,**kwargs):
        if not args and not kwargs: kwargs['root']=tmp_path
        return status_function(engine,*args,**kwargs)
    monkeypatch.setattr(g,'status',status_for_test)
    monkeypatch.chdir(tmp_path)  # Commands run from the project folder, so printed project paths work as typed.
    runner=CliRunner(); initialized=runner.invoke(app,['gmail-init','--config',str(path)])
    assert initialized.exit_code==0,initialized.output
    response=runner.invoke(app,['gmail-status','--database',config['database']])
    assert response.exit_code==0 and not json.loads(response.output)['enabled']
    assert runner.invoke(app,['gmail-status','--database',str(tmp_path/'data/outreach.db')]).exit_code==1


def followup(db,package,configured,root,step):
    created=m.materialize_email(db,package['package_id'],package['approval_id'],configured,step=step,root=root)
    view=decide(db,reviews.revision_view(db,created['outbox_id'],root=root),root)
    return view,authorize(db,view,root)


def test_lifetime_and_rolling_limits_across_existing_slots(db,ready,approved_package,configured,api,service,tmp_path,monkeypatch):
    p=approved_package[0]
    second=followup(db,p,configured,tmp_path,1); third=followup(db,p,configured,tmp_path,2); fourth=followup(db,p,configured,tmp_path,3)
    counter=[0]
    def accepted(args): counter[0]+=1; return {'id':'provider'+str(counter[0]),'threadId':'thread'+str(counter[0])}
    service.handlers[('messages','send')]=accepted
    dispatch(db,ready,api,tmp_path); dispatch(db,second,api,tmp_path)
    with pytest.raises(ValueError,match='limits'): dispatch(db,third,api,tmp_path)
    now=int(time.time())+3601; monkeypatch.setattr(g.time,'time',lambda:now)
    box.poll_mailbox(db,api,tmp_path)
    assert dispatch(db,third,api,tmp_path)['state']=='accepted'
    with pytest.raises(ValueError,match='limits'): dispatch(db,fourth,api,tmp_path)
    assert counter[0]==3


@pytest.mark.parametrize('integration',[{'window_limit':1}],indirect=True)
def test_shared_quota_serializes_concurrent_different_messages(db,ready,approved_package,configured,api,service,tmp_path):
    second=followup(db,approved_package[0],configured,tmp_path,1); barrier=Barrier(2)
    def worker(item):
        barrier.wait(timeout=10)
        try: return dispatch(db,item,api,tmp_path)
        except ValueError: return {'state':'blocked'}
    with ThreadPoolExecutor(max_workers=2) as pool: outcomes=list(pool.map(worker,[ready,second]))
    assert sum(r['state']=='accepted' for r in outcomes)==1
    assert sum(c[1]=='send' for c in service.calls)==1


def test_atomic_reservation_metadata_rollback(db,ready,api,service,tmp_path):
    def fail(conn,cursor,statement,parameters,context,executemany):
        if statement.startswith('INSERT INTO gmail_attempts'): raise RuntimeError('Injected metadata failure')
    event.listen(db,'before_cursor_execute',fail)
    try:
        with pytest.raises(RuntimeError): dispatch(db,ready,api,tmp_path)
    finally: event.remove(db,'before_cursor_execute',fail)
    with db.connect() as conn:
        assert conn.execute(select(func.count()).select_from(s.attempts)).scalar_one()==0
        assert conn.execute(select(s.outbox.c.state)).scalar_one()=='held'
    assert not any(c[1]=='send' for c in service.calls)
    assert dispatch(db,ready,api,tmp_path)['state']=='accepted'


def test_provider_acceptance_then_local_persistence_failure_is_unknown(db,ready,api,service,tmp_path,monkeypatch):
    finish=g.finish
    def fail(conn,identity,state,kind,evidence=None):
        if kind=='api_accepted': raise RuntimeError('Crash after response before commit')
        return finish(conn,identity,state,kind,evidence)
    monkeypatch.setattr(g,'finish',fail)
    with pytest.raises(RuntimeError): dispatch(db,ready,api,tmp_path)
    identity=meta(db)['attempt_id']; assert g.status(db,identity,tmp_path)['state']=='unknown'
    resource=sent_resource(db)
    service.handlers[('messages','list')]=lambda args:{'messages':[{'id':'provider1'}]}
    service.handlers[('messages','get')]=lambda args:resource
    assert box.reconcile(db,identity,api,'Synthetic operator','Exact Sent lookup after crash',tmp_path)['state']=='accepted'
    assert sum(c[1]=='send' for c in service.calls)==1


def test_poll_page_failure_rolls_back_messages_stops_and_cursor(db,ready,api,service,tmp_path,monkeypatch):
    dispatch(db,ready,api,tmp_path)
    resources=[reply_resource(db,identity='reply1'),reply_resource(db,identity='reply2',body='unsubscribe')]
    service.handlers[('history','list')]=lambda args:{'historyId':'15','history':[{'id':'15','messagesAdded':[{'message':{'id':r['id']}} for r in resources]}]}
    service.handlers[('messages','get')]=lambda args:next(r for r in resources if r['id']==args['id'])
    ingest=box.ingest_message
    def fail(conn,row,resource,now):
        if resource['id']=='reply2': raise RuntimeError('Injected event commit failure')
        return ingest(conn,row,resource,now)
    monkeypatch.setattr(box,'ingest_message',fail)
    with pytest.raises(RuntimeError): box.poll_mailbox(db,api,tmp_path)
    with db.connect() as conn:
        assert conn.execute(select(s.gmail_control.c.history_id)).scalar_one()=='11'
        assert conn.execute(select(func.count()).select_from(s.gmail_mailbox_messages)).scalar_one()==0
        assert conn.execute(select(func.count()).select_from(s.gmail_contact_holds)).scalar_one()==0
    monkeypatch.setattr(box,'ingest_message',ingest)
    assert box.poll_mailbox(db,api,tmp_path)['poll_state']=='complete'
    with db.connect() as conn: assert conn.execute(select(func.count()).select_from(s.suppressions)).scalar_one()==1


@pytest.mark.parametrize('method',['dispatch','poll','reconcile'])
def test_authenticated_mailbox_identity_must_match(db,ready,api,service,tmp_path,method):
    response=dispatch(db,ready,api,tmp_path) if method=='reconcile' else None
    service.handlers[(None,'getProfile')]=lambda args:{'emailAddress':'other@synthetic.example.com','historyId':'12'}
    with pytest.raises(ValueError,match='mailbox'):
        if method=='dispatch': dispatch(db,ready,api,tmp_path)
        elif method=='poll': box.poll_mailbox(db,api,tmp_path)
        else: box.reconcile(db,response['attempt_id'],api,'Synthetic operator','Wrong account blocked',tmp_path)


def test_ambiguous_sent_evidence_and_duplicate_provider_payload_hold_for_review(db,ready,api,service,tmp_path):
    dispatch(db,ready,api,tmp_path)
    response=reply_resource(db)
    poll_resource(db,api,service,tmp_path,response)
    changed=reply_resource(db,body='Altered immutable raw body',identity=response['id'])
    poll_resource(db,api,service,tmp_path,changed)
    assert g.status(db,root=tmp_path)['review_hold']
    with db.connect() as conn:
        rows=conn.execute(select(s.gmail_mailbox_messages)).mappings().all()
        assert len(rows)==2 and rows[-1]['classification']=='ambiguous'


def test_separate_evidence_namespace_and_old_authorization_rejected(db,ready,api,service,tmp_path):
    view,auth=ready
    assert authorize(db,view,tmp_path)['authorization_id']==auth['authorization_id']
    revoked=authorize(db,view,tmp_path,decision='revoked',previous_id=auth['authorization_id'])
    new=authorize(db,view,tmp_path,previous_id=revoked['authorization_id'])
    with pytest.raises(ValueError): dispatch(db,ready,api,tmp_path)
    real=GmailAPI(service,enabled=True,mocked=False)
    with pytest.raises(ValueError): dispatch(db,(view,new),real,tmp_path)
    assert not any(c[1]=='send' for c in service.calls)


def test_additive_frozen_migration_preserves_previous_records(tmp_path,csv_file,lead):
    engine=make_engine('sqlite:///'+str(tmp_path/'previous.db'))
    cfg=Config(str(Path(__file__).resolve().parents[1]/'alembic.ini'))
    cfg.set_main_option('script_location',str(Path(__file__).resolve().parents[1]/'migrations'))
    def upgrade(revision):
        with engine.begin() as conn: cfg.attributes['connection']=conn; command.upgrade(cfg,revision)
    try:
        upgrade('e20261023'); import_csv(engine,csv_file([lead]))
        def originals():
            with engine.connect() as conn:
                return {name:conn.execute(text('SELECT * FROM "'+name+'" ORDER BY 1')).all() for name in inspect(conn).get_table_names()
                        if name!='alembic_version' and not name.startswith('gmail_')}
        before=originals(); upgrade('head')
        assert originals()=={**before,'campaign_targeting':[],'recipient_geography':[],'owner_test_reviews':[],
                             'enrollment_state':[],'enrollment_stops':[],'mailer_events':[],'mailer_event_reviews':[],'mailer_approvals':[],'mailer_log':[]}
    finally: engine.dispose()


@pytest.mark.parametrize('response_status',[200,302,401,429,500])
def test_constrained_rest_transport_uses_one_request_no_replay_or_redirect(tmp_path,monkeypatch,response_status):
    token=tmp_path/'synthetic-token.json'
    token.write_text(json.dumps({'access_token':'SYNTHETIC_NOT_A_REAL_TOKEN','expires_at':time.time()+3600}))
    calls=[]
    class Connection:
        def request(self,method,url,body,headers):
            calls.append((method,url,body))
            assert headers['Authorization']=='Bearer SYNTHETIC_NOT_A_REAL_TOKEN'
        def getresponse(self): return SimpleNamespace(status=response_status,read=lambda limit:b'{"id":"sent1","threadId":"thread1"}')
        def close(self): pass
    service=GmailRESTService(token,enabled=True,connection_factory=Connection)
    monkeypatch.setenv('SEND_MODE','gmail-controlled-test')
    api=GmailAPI(service,enabled=True)
    if response_status==200:
        assert api.submit(b'Synthetic reviewed MIME')['id']=='sent1'
        assert base64.urlsafe_b64decode(json.loads(calls[0][2])['raw'])==b'Synthetic reviewed MIME'
    else:
        with pytest.raises(GmailAPIError): api.submit(b'Synthetic reviewed MIME')
    assert len(calls)==1 and calls[0][1]=='/gmail/v1/users/me/messages/send'


def test_real_rest_cannot_run_as_mock_or_read_expired_token(tmp_path,monkeypatch):
    token=tmp_path/'synthetic-token.json'; token.write_text(json.dumps({'access_token':'SYNTHETIC_NOT_A_REAL_TOKEN','expires_at':1}))
    def no_connection(): raise AssertionError('Expired token must not connect')
    service=GmailRESTService(token,enabled=True,connection_factory=no_connection)
    with pytest.raises(RESTError): service.users().getProfile(userId='me').execute(num_retries=0)
    with pytest.raises(ValueError): GmailAPI(service,enabled=True,mocked=True).profile()
    monkeypatch.setenv('SEND_MODE','gmail-controlled-test')
    with pytest.raises(GmailAPIError): GmailAPI(service,enabled=True).profile()


def test_rest_dns_rejects_entire_answer_set_with_private_address(monkeypatch):
    import app.gmail_transport as transport
    connection=PinnedGoogleConnection()
    monkeypatch.setattr(transport.socket,'getaddrinfo',lambda *a,**k:[(None,None,None,None,('8.8.8.8',443)),(None,None,None,None,('127.0.0.1',443))])
    monkeypatch.setattr(transport.socket,'create_connection',lambda *a,**k: (_ for _ in ()).throw(AssertionError('Unsafe DNS must not connect')))
    with pytest.raises(RESTError): connection.connect()


def test_rest_connection_pins_public_peer_and_preserves_google_tls_hostname(monkeypatch):
    import app.gmail_transport as transport
    calls=[]
    connection=PinnedGoogleConnection(); sock=SimpleNamespace(getpeername=lambda:('8.8.8.8',443),close=lambda:None)
    monkeypatch.setattr(transport.socket,'getaddrinfo',lambda *a,**k:[(None,None,None,None,('8.8.8.8',443))])
    monkeypatch.setattr(transport.socket,'create_connection',lambda target,timeout:(calls.append(target) or sock))
    connection._context=SimpleNamespace(wrap_socket=lambda s,server_hostname:(calls.append(server_hostname) or s))
    connection.connect()
    assert calls==[('8.8.8.8',443),'gmail.googleapis.com']


def test_complete_mocked_gmail_flow(db,visual_draft,visual_config,approved_package,api,service,tmp_path,pilot):
    view=decide(db,visual_draft,tmp_path); authorization=authorize(db,view,tmp_path)
    exported=Path(m.export_draft(db,view['outbox_id'],tmp_path))
    g.set_controls(db,enabled=True,paused=False,root=tmp_path)
    initial=box.poll_mailbox(db,api,tmp_path); catchup=box.poll_mailbox(db,api,tmp_path)
    request=str(uuid.uuid4()); accepted=dispatch(db,(view,authorization),api,tmp_path,request)
    duplicate=dispatch(db,(view,authorization),api,tmp_path,request)
    submitted=[call[2]['body']['raw'] for call in service.calls if call[1]=='send']
    assert len(submitted)==1 and base64.urlsafe_b64decode(submitted[0])==(exported/'message.eml').read_bytes()
    reply=poll_resource(db,api,service,tmp_path,reply_resource(db,identity='demo_reply'))
    opted_out=poll_resource(db,api,service,tmp_path,reply_resource(db,body='please unsubscribe me',identity='demo_optout'))
    import_csv(db,pilot)
    package=approved_package[0]
    future=m.materialize_email(db,package['package_id'],package['approval_id'],visual_config[0],step=1,root=tmp_path)
    assert future['state']=='blocked' and accepted['state']=='accepted' and duplicate['state']=='accepted'
    controls=g.set_controls(db,enabled=False,paused=True,root=tmp_path)
    report=g.result({'evidence_kind':'mocked-api'},initial_poll=initial,history_catchup=catchup,
        accepted=accepted,duplicate_dispatch=duplicate,reply_poll=reply,optout_poll=opted_out,
        future_step=future,final_controls=controls,exact_mime_received=True,send_api_calls=len(submitted),
        reviewed_mime_sha256=view['final_message_sha256'],reviewed_export=str(exported))
    (tmp_path/'MOCKED-GMAIL-flow.json').write_text(json.dumps(report,indent=2)+'\n')


@pytest.mark.parametrize('integration',[{'evidence_kind':'gmail-controlled-test'}],indirect=True)
def test_real_namespace_report_never_infers_zero_or_delivery_from_simulation(db,tmp_path):
    state=g.status(db,root=tmp_path)
    assert not state['mocked_api'] and state['real_emails_sent'] is None and state['delivery']=='unverified'
    assert report_status(db)['metrics_scope']=='gmail-controlled-test'
    report=Path(make_report(db,tmp_path/'controlled-report.html')).read_text()
    assert 'Controlled Gmail test' in report and 'Dry run — no emails sent.' not in report and '<b>0</b>Emails sent' not in report


@pytest.mark.parametrize('status,completes',[(404,True),(500,False),(None,False)])
def test_history_message_deleted_before_read_is_recorded_without_losing_other_events(db,ready,api,service,tmp_path,status,completes):
    dispatch(db,ready,api,tmp_path)
    optout=reply_resource(db,identity='reply1',body='unsubscribe')
    service.handlers[('history','list')]=lambda args:{'historyId':'15','history':[{'id':'15','messagesAdded':[
        {'message':{'id':'draft1'}},{'message':{'id':'reply1'}}]}]}
    def get(args):
        if args['id']=='draft1':
            error=RuntimeError(); error.resp=SimpleNamespace(status=status); raise error
        return optout
    service.handlers[('messages','get')]=get
    if not completes:
        # Only a listed-then-deleted message (404) is skipped; any other failure still stops the poll unchanged.
        with pytest.raises(GmailAPIError): box.poll_mailbox(db,api,tmp_path)
        with db.connect() as conn:
            assert conn.execute(select(s.gmail_control.c.history_id)).scalar_one()=='11'
            assert conn.execute(select(func.count()).select_from(s.suppressions)).scalar_one()==0
        return
    outcome=box.poll_mailbox(db,api,tmp_path)
    assert outcome['poll_state']=='complete' and 'draft1' in outcome['deleted_before_read']
    with db.connect() as conn:
        assert conn.execute(select(s.gmail_control.c.history_id)).scalar_one()=='15'
        assert any('draft1' in reason for reason in conn.execute(select(s.gmail_poll_runs.c.reason)).scalars())
        assert conn.execute(select(func.count()).select_from(s.suppressions)).scalar_one()==1  # the opt-out still applies
