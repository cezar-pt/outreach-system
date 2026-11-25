"""Controlled-test coordinator using the existing outbox and attempt ledger."""
import base64
from email import policy
from email.parser import BytesParser
import hashlib
import json
import os
from pathlib import Path
import time
import uuid

from sqlalchemy import func, inspect, select

from app import identity
from app import schema as s
from app.concepts import _hash, _json, _text, _uuid
from app.db import make_engine, migrate
from app.materialization import mime_bytes
from app.message_review import _locked_slot, _view, load_revisions
from app.normalize import email_address
from app.outbox import reserve_attempt_on_connection, record_outcome_on_connection
from app.paths import ROOT, stored_path
from app.raster import MAX_MESSAGE_BYTES
from app.review_lock import local_lock, review_boundary


class GmailBlocked(ValueError):
    pass


def result(control=None, **values):
    mocked = control is None or control['evidence_kind'] == 'mocked-api'
    return {**values, 'provider':'gmail-api', 'evidence_kind':control['evidence_kind'] if control else 'mocked-api',
        'mocked_api':mocked, 'real_emails_sent':0 if mocked else None,
        'delivery':'unverified', 'inbox_placement':'unavailable', 'sendable':False, 'delivery_ready':False}


def validate_config(config, engine, root=ROOT):
    if isinstance(config,dict) and config.get('version')==2:
        from app.pilot_activation import validate_config as validate_pilot
        return validate_pilot(config,engine,root)
    if isinstance(config,dict) and config.get('version')==3:
        from app.mailer import validate_config as validate_mailer
        return validate_mailer(config,engine,root)
    keys = {'version','database','artifact_root','sender_email','mailbox_email','recipient_allowlist','campaign',
            'lifetime_limit','window_limit','window_seconds','poll_max_age_seconds','evidence_kind'}
    if not isinstance(config, dict) or set(config) != keys or config['version'] != 1:
        raise ValueError('Complete explicit Gmail controlled-test configuration is required.')
    sender = identity.load().sender_email
    if config['sender_email'] != sender or config['mailbox_email'] != sender:
        raise ValueError(f'Gmail scope requires the configured sender {sender} as the authorized mailbox and sender.')
    if config['evidence_kind'] not in {'mocked-api','gmail-controlled-test'}:
        raise ValueError('Choose an explicit separate Gmail evidence namespace.')
    allow = config['recipient_allowlist']
    if not isinstance(allow,list) or not 1 <= len(allow) <= 5 or len(set(allow)) != len(allow):
        raise ValueError('Provide 1–5 distinct exact test addresses; no wildcard/domain rules.')
    for address in allow:
        if not isinstance(address,str) or email_address(address)[1] != address or any(c in address for c in '\r\n,<>*'):
            raise ValueError('Allowlist entries must be normalized literal addresses.')
    for key, low, high in [('lifetime_limit',1,10),('window_limit',1,5),('window_seconds',60,86400),('poll_max_age_seconds',30,300)]:
        if type(config[key]) is not int or not low <= config[key] <= high:
            raise ValueError('Gmail controlled-test limits are missing or outside bounds.')
    _text(config['campaign'],255)
    # Project-relative ('.' and output/...) or absolute paths inside this project folder.
    try:
        same_root = stored_path(config['artifact_root'],root) == Path(root).resolve()
    except ValueError:
        same_root = False
    if not same_root:
        raise ValueError('Gmail artifact/review root must match its immutable configuration.')
    if engine.dialect.name != 'sqlite' or not engine.url.database:
        raise ValueError('This bounded integration supports a dedicated local SQLite database only.')
    path = stored_path(config['database'],root)
    if path != Path(engine.url.database).resolve() or path in {(Path(root)/'data/outreach.db').resolve(),(ROOT/'data/outreach.db').resolve()}:
        raise ValueError('Gmail requires its exact dedicated integration database, distinct from the working database.')
    return config


def initialize_integration(engine, config, root=ROOT):
    validate_config(config,engine,root)
    with engine.begin() as conn:
        if not inspect(conn).has_table('gmail_control'):
            raise ValueError('Gmail schema missing; initialize only a new dedicated integration database.')
        if any(conn.execute(select(func.count()).select_from(t)).scalar_one() for t in s.metadata.sorted_tables):
            raise ValueError('Gmail initialization refuses existing records, including simulation evidence.')
        now = int(time.time())
        conn.execute(s.gmail_control.insert().values(id=1,integration_id=str(uuid.uuid4()),config_json=_json(config),
            config_sha256=_hash(_json(config)),evidence_kind=config['evidence_kind'],enabled=0,paused=1,review_hold=0,
            last_observed_at=now,created_at=now))
    return result({'evidence_kind':config['evidence_kind']},enabled=False,paused=True)


def create_integration(config, root=ROOT):
    # A new, exclusive path is required. Never migrate a configured existing DB.
    path = stored_path(config['database'],root)
    base = (Path(root)/'output/gmail-integrations').resolve()
    if path.name != 'integration.db' or path.parent.parent != base:
        raise ValueError('Use output/gmail-integrations/<uuid>/integration.db for the dedicated DB.')
    _uuid(path.parent.name)
    if path.exists(): raise ValueError('Integration database already exists; no implicit migration.')
    path.parent.mkdir(parents=True,exist_ok=False)
    with path.open('xb'): pass
    engine = make_engine('sqlite:///'+str(path))
    try:
        validate_config(config,engine,root); migrate(engine)
        return {**initialize_integration(engine,config,root),'database':str(path)}
    finally: engine.dispose()


def open_integration(path,root=ROOT):
    path=Path(path).resolve(); base=(Path(root)/'output/gmail-integrations').resolve()
    if path.name!='integration.db' or path.parent.parent!=base or not path.is_file():
        raise ValueError('Select an existing output/gmail-integrations/<uuid>/integration.db only.')
    _uuid(path.parent.name)
    engine=make_engine('sqlite:///'+str(path))
    try:
        with engine.connect() as conn: control(conn,root)
    except BaseException:
        engine.dispose(); raise
    return engine


def control(conn, root=ROOT):
    if not inspect(conn).has_table('gmail_control'):
        raise ValueError('Gmail integration schema/marker missing; no implicit migration.')
    row = conn.execute(select(s.gmail_control).where(s.gmail_control.c.id==1).with_for_update()).mappings().one_or_none()
    if row is None: raise ValueError('An explicitly initialized dedicated Gmail database is required.')
    row = dict(row); config = json.loads(row['config_json'])
    if _hash(_json(config)) != row['config_sha256'] or config['evidence_kind'] != row['evidence_kind']:
        raise ValueError('Gmail configuration integrity failed.')
    validate_config(config,conn.engine,root)
    if conn.execute(select(s.simulation_control)).first():
        raise ValueError('Simulation records cannot be used as Gmail integration evidence.')
    return row,config


def operation(engine, root=ROOT):
    with engine.connect() as conn: row,_ = control(conn,root)
    return local_lock(Path(engine.url.database).resolve().parent/('.gmail-operation-'+row['integration_id']+'.lock'),timeout=.5)


def set_controls(engine, *, enabled=False, paused=True, root=ROOT):
    if type(enabled) is not bool or type(paused) is not bool: raise ValueError('Explicit boolean controls required.')
    with review_boundary(root), engine.begin() as conn:
        row,config = control(conn,root)
        if config.get('version')==2 and (enabled or not paused):
            raise GmailBlocked('Pilot controls can only open within the one-attempt execution boundary.')
        if config.get('version')==3 and enabled:
            raise GmailBlocked('Mailer sending opens only inside an explicit mail-send --execute run.')
        if enabled and row['evidence_kind'] != 'mocked-api' and os.getenv('SEND_MODE','dry-run') != 'gmail-controlled-test':
            raise GmailBlocked('Real integration remains disabled in SEND_MODE=dry-run.')
        conn.execute(s.gmail_control.update().where(s.gmail_control.c.id==1).values(enabled=int(enabled),paused=int(paused)))
    return result(row,enabled=enabled,paused=paused)


def clock(conn,row):
    now=max(int(time.time()),row['last_observed_at'])
    conn.execute(s.gmail_control.update().where(s.gmail_control.c.id==1).values(last_observed_at=now))
    return now


def assert_api(row,api):
    if json.loads(row['config_json']).get('version')==2:
        from app.pilot_activation import PilotService
        if type(api.service) is not PilotService or api.service.value['config_sha256']!=row['config_sha256']:
            raise GmailBlocked('Pilot requires its exact one-attempt adapter.')
    if row['evidence_kind'] != api.evidence_kind: raise GmailBlocked('Gmail mocked/real evidence namespaces cannot be mixed.')
    api.guard()


def verify_account(api,config):
    profile=api.profile()
    if profile.get('emailAddress')!=config['mailbox_email']:
        raise GmailBlocked('Authenticated mailbox differs from the authorized configured identity.')
    return profile


def recipients(data,config,allowed=None):
    if not data or len(data)>MAX_MESSAGE_BYTES: raise GmailBlocked('Invalid bounded MIME.')
    message=BytesParser(policy=policy.default).parsebytes(data)
    if message.defects or any(key.lower().startswith('resent-') for key in message.keys()):
        raise GmailBlocked('Malformed or resent MIME headers are not permitted.')
    for key in ['From','To','Cc','Bcc','Reply-To','Sender']:
        headers=message.get_all(key,[])
        if len(headers)>1 or any(h.defects for h in headers): raise GmailBlocked('Ambiguous address headers.')
        addresses=[a for h in headers for a in h.addresses]
        if any(g.display_name is not None for h in headers for g in h.groups):
            raise GmailBlocked('Recipient groups are not permitted.')
        values=[email_address(a.addr_spec)[1] for a in addresses]
        if key in {'From','Sender','Reply-To'} and (key=='From' and len(values)!=1 or any(v!=identity.load().sender_email for v in values)):
            raise GmailBlocked('Unauthorized sender/reply identity.')
        allow=config['recipient_allowlist'] if allowed is None else allowed
        if key in {'To','Cc','Bcc'} and (key=='To' and not values or any(v not in allow for v in values)):
            raise GmailBlocked('A To/CC/BCC recipient is outside the exact allowlist.')
    return message


def exact_message(conn,message,revision_id,final_id,root,pending=None,history=None):
    # history: the message's revision history load_revisions just verified on this connection (the mailer queue passes
    # it instead of verifying the same history twice); None loads and verifies it here.
    history=load_revisions(conn,message,root) if history is None else history
    view=_view(conn,message,history,revision_id,final_id,root,check_attempt_history=False,ignored_attempt_id=pending)
    if not view['final_approval_usable'] or not view['is_current']:
        raise GmailBlocked('Current exact approval/package/contact/evidence is blocked.')
    data=mime_bytes(history[-1]['message'])
    return view,data


def authorization_history(conn,revision):
    rows=[dict(r) for r in conn.execute(select(s.gmail_authorizations).where(
        s.gmail_authorizations.c.revision_id==revision).order_by(s.gmail_authorizations.c.sequence)).mappings()]
    previous=None
    for sequence,row in enumerate(rows,1):
        record=json.loads(row['record_json'])
        if (_hash(_json(record))!=row['record_sha256'] or record['previous_sha256']!=previous
                or row['sequence']!=sequence or record['decision']!=row['decision'] or record['id']!=row['id']):
            raise GmailBlocked('Gmail test authorization history integrity failed.')
        previous=row['record_sha256']
    return rows


def authorize_test(engine,outbox_id,revision_id,revision_sha256,mime_sha256,final_approval_id,
                   reviewer,notes,*,decision='authorized',previous_id=None,root=ROOT):
    _text(reviewer,255); _text(notes,2000)
    if decision not in {'authorized','revoked'}: raise ValueError('Explicit test authorization/revocation required.')
    request=dict(outbox_id=outbox_id,revision_id=revision_id,revision_sha256=revision_sha256,
        mime_sha256=mime_sha256,final_approval_id=final_approval_id,reviewer=reviewer,notes=notes,
        decision=decision,previous_id=previous_id)
    key=_hash(_json(request))
    with review_boundary(root), engine.begin() as conn:
        row,config=control(conn,root); message=_locked_slot(conn,outbox_id)
        if config.get('version')==2: raise GmailBlocked('Commercial pilot requires a separate new one-attempt authorization.')
        history=load_revisions(conn,message,root)
        current=history[-1]
        if (current['revision']['id']!=revision_id or current['revision']['revision_sha256']!=revision_sha256
                or current['materialization']['final_message_sha256']!=mime_sha256):
            raise GmailBlocked('Test authorization requires the exact current revision and MIME hashes.')
        records=authorization_history(conn,revision_id)
        prior=next((r for r in records if r['request_key']==key),None)
        if prior: return result(row,authorization_id=prior['id'],created=False,decision=prior['decision'])
        if (records[-1]['id'] if records else None)!=previous_id: raise GmailBlocked('Test authorization changed; inspect latest decision.')
        if decision=='authorized':
            _,data=exact_message(conn,message,revision_id,final_approval_id,root)
            recipients(data,config,_allowed(config,message))
            if config.get('version')!=3 and message['campaign']!=config['campaign']:
                raise GmailBlocked('Campaign outside controlled-test configuration.')
        identity=str(uuid.uuid4()); now=clock(conn,row)
        record={**request,'id':identity,'config_sha256':row['config_sha256'],
            'previous_sha256':records[-1]['record_sha256'] if records else None,'created_at':now}
        conn.execute(s.gmail_authorizations.insert().values(id=identity,revision_id=revision_id,sequence=len(records)+1,
            request_key=key,decision=decision,record_json=_json(record),record_sha256=_hash(_json(record)),created_at=now))
    return result(row,authorization_id=identity,created=True,decision=decision)


def _allowed(config,message):
    # A mailer message may address exactly its own outbox recipient, never Cc/Bcc others.
    return [email_address(message['recipient'])[1]] if config.get('version')==3 else None


def _gate(conn,row,config,message,auth_id,root,pending=None):
    from app.enrollment import reasons
    enrollment_blocks = reasons(conn)
    if enrollment_blocks: raise GmailBlocked('; '.join(enrollment_blocks))
    if config.get('version')==2:
        from app.pilot_activation import send_gate
        try: send_gate(conn,message,auth_id,pending)
        except ValueError as exc: raise GmailBlocked(str(exc)) from None
    mailer=config.get('version')==3
    if mailer:
        from app.mailer import send_gate as mailer_gate, retryable
        try: mailer_gate(conn,message,auth_id,root)
        except ValueError as exc: raise GmailBlocked(str(exc)) from None
    now=clock(conn,row)
    if not row['enabled'] or row['paused'] or row['review_hold']: raise GmailBlocked('Gmail disabled, paused or held for manual review.')
    if (row['history_id'] is None or row['last_poll_at'] is None or now-row['last_poll_at']>config['poll_max_age_seconds']
            or conn.execute(select(s.gmail_poll_runs.c.id).where(s.gmail_poll_runs.c.state=='running')).first()):
        raise GmailBlocked('Mailbox must have a fresh complete poll before dispatch.')
    unresolved=select(s.attempts.c.id).where(s.attempts.c.state.in_(['pending','unknown']))
    if pending: unresolved=unresolved.where(s.attempts.c.id!=pending)
    if conn.execute(unresolved).first(): raise GmailBlocked('Unresolved attempts require explicit reconciliation first.')
    # Mailer: a message the provider definitively refused may be attempted again; nothing ambiguous may.
    again=mailer and not pending and retryable(conn,message['id'])
    states={'pending'} if pending else {'held','draft','failed'} if again else {'held','draft'}
    if (not mailer and message['campaign']!=config['campaign']) or message['state'] not in states:
        raise GmailBlocked('Message/campaign is outside the controlled dispatch state.')
    if not pending and not again and conn.execute(select(s.attempts.c.id).where(s.attempts.c.outbox_id==message['id'])).first():
        raise GmailBlocked('Existing attempt history is not automatically retryable.')
    auth=conn.execute(select(s.gmail_authorizations).where(s.gmail_authorizations.c.id==auth_id)).mappings().one()
    records=authorization_history(conn,auth['revision_id'])
    if records[-1]['id']!=auth_id or auth['decision']!='authorized': raise GmailBlocked('Test-send authorization is stale or revoked.')
    record=json.loads(auth['record_json'])
    if record['outbox_id']!=message['id'] or record['config_sha256']!=row['config_sha256']: raise GmailBlocked('Test authorization/configuration mismatch.')
    view,data=exact_message(conn,message,auth['revision_id'],record['final_approval_id'],root,pending)
    if view['revision_sha256']!=record['revision_sha256'] or hashlib.sha256(data).hexdigest()!=record['mime_sha256']:
        raise GmailBlocked('Reviewed immutable byte snapshot changed.')
    recipients(data,config,_allowed(config,message))
    used=conn.execute(select(func.count()).select_from(s.gmail_attempts)).scalar_one()
    recent=conn.execute(select(func.count()).select_from(s.gmail_attempts).where(s.gmail_attempts.c.reserved_at>now-config['window_seconds'])).scalar_one()
    extra=0 if pending else 1
    if mailer:
        daily=conn.execute(select(func.count()).select_from(s.gmail_attempts).where(s.gmail_attempts.c.reserved_at>now-86400)).scalar_one()
        # daily_limit 0: no local daily count cap (the window pacing below and Gmail's own limits still apply).
        if (config['daily_limit'] and daily+extra>config['daily_limit']) or recent+extra>config['window_limit']:
            raise GmailBlocked('Configured mailer sending limits reached; continue in a later run.')
    elif used+extra>config['lifetime_limit'] or recent+extra>config['window_limit']: raise GmailBlocked('Shared controlled-test limits exhausted.')
    return data,view,now


def attempt_snapshot(meta):
    record=json.loads(meta['snapshot_json'])
    if _hash(_json(record))!=meta['snapshot_sha256']: raise GmailBlocked('Attempt snapshot integrity failed.')
    encoded=record['mime_base64']
    if len(encoded)>(MAX_MESSAGE_BYTES+2)//3*4: raise GmailBlocked('Oversized attempt snapshot.')
    data=base64.b64decode(encoded,validate=True)
    if hashlib.sha256(data).hexdigest()!=meta['mime_sha256'] or record['attempt_id']!=meta['attempt_id']:
        raise GmailBlocked('Attempt MIME snapshot integrity failed.')
    if any(record[key]!=meta[key] for key in ['authorization_id','revision_id','request_id']):
        raise GmailBlocked('Attempt metadata differs from the sealed snapshot.')
    return record,data


def finish(conn,identity,state,kind,evidence=None):
    meta=conn.execute(select(s.gmail_attempts).where(s.gmail_attempts.c.attempt_id==identity)).mappings().one()
    current=conn.execute(select(s.attempts.c.state).where(s.attempts.c.id==identity)).scalar_one()
    if current in {'accepted','failed'}: return
    values={'result':kind,'finished_at':max(int(time.time()),meta['reserved_at'],meta['started_at'] or 0)}
    reference=None
    if evidence is not None:
        reference=evidence['id']; values.update(provider_message_id=reference,provider_thread_id=evidence['threadId'],
            evidence_json=_json(evidence),evidence_sha256=_hash(_json(evidence)))
    record_outcome_on_connection(conn,identity,state,reference)
    conn.execute(s.gmail_attempts.update().where(s.gmail_attempts.c.attempt_id==identity).values(**values))


def dispatch(engine,outbox_id,authorization_id,request_id,api,root=ROOT):
    from app.enrollment import reasons
    with engine.connect() as conn:
        enrollment_blocks = reasons(conn)
        if enrollment_blocks: raise GmailBlocked('; '.join(enrollment_blocks))
    _uuid(request_id)
    request_hash=_hash(_json({'outbox_id':outbox_id,'authorization_id':authorization_id}))
    with operation(engine,root):
        with engine.connect() as conn:
            row,config=control(conn,root); assert_api(row,api)
        verify_account(api,config)
        with review_boundary(root), engine.begin() as conn:
            row,config=control(conn,root); assert_api(row,api)
            old=conn.execute(select(s.gmail_attempts).where(s.gmail_attempts.c.request_id==request_id)).mappings().one_or_none()
            if old:
                if old['request_sha256']!=request_hash: raise GmailBlocked('Request ID reused for different dispatch.')
                attempt_snapshot(old)
                return status(engine,old['attempt_id'],root=root,connection=conn)
            message=_locked_slot(conn,outbox_id)
            data,view,now=_gate(conn,row,config,message,authorization_id,root)
            identity=reserve_attempt_on_connection(conn,outbox_id,('held','draft','failed') if config.get('version')==3 else ('held','draft'))
            record={'attempt_id':identity,'outbox_id':outbox_id,'authorization_id':authorization_id,'request_id':request_id,'recipient':message['recipient'],
                'lead_id':message['lead_id'],'revision_id':view['revision_id'],'revision_sha256':view['revision_sha256'],
                'final_approval_id':view['requested_final_approval_id'],'mime_base64':base64.b64encode(data).decode('ascii')}
            conn.execute(s.gmail_attempts.insert().values(attempt_id=identity,request_id=request_id,request_sha256=request_hash,
                authorization_id=authorization_id,revision_id=view['revision_id'],mime_sha256=hashlib.sha256(data).hexdigest(),
                snapshot_json=_json(record),snapshot_sha256=_hash(_json(record)),reserved_at=now))
        try:
            _start_submission(engine,identity,api,root)
        except BaseException as exc:
            # Never log exception strings, API bodies, tokens, or mailbox content.
            from app.gmail_api import GmailAPIError
            with engine.begin() as conn:
                _,config=control(conn,root)
                code=exc.status if isinstance(exc,GmailAPIError) else None
                if config.get('version')==3 and code in {400,401,403,429}:
                    # Gmail answered with a definite refusal, so nothing was accepted.
                    finish(conn,identity,'failed','provider_rejected_'+str(code))
                    if code in {401,403,429}:
                        conn.execute(s.gmail_control.update().where(s.gmail_control.c.id==1).values(paused=1,enabled=0))
                else: finish(conn,identity,'unknown','submission_interrupted')
            raise
        return status(engine,identity,root=root)


def _start_submission(engine,identity,api,root):
    from app.enrollment import reasons
    with engine.connect() as conn:
        enrollment_blocks = reasons(conn)
        if enrollment_blocks: raise GmailBlocked('; '.join(enrollment_blocks))
    # Lock order: operation lock -> shared review lock -> control -> lead -> outbox.
    # Commit the immutable byte snapshot/start marker BEFORE releasing reviews and calling Gmail.
    with review_boundary(root), engine.begin() as conn:
        row,config=control(conn,root); assert_api(row,api)
        meta=conn.execute(select(s.gmail_attempts).where(s.gmail_attempts.c.attempt_id==identity)).mappings().one()
        record,data=attempt_snapshot(meta); message=_locked_slot(conn,record['outbox_id'])
        try:
            current,_,now=_gate(conn,row,config,message,meta['authorization_id'],root,identity)
            attempt_state=conn.execute(select(s.attempts.c.state).where(s.attempts.c.id==identity)).scalar_one()
            if current!=data or meta['started_at'] is not None or attempt_state!='pending': raise GmailBlocked('Submission snapshot/state changed.')
            if now-meta['reserved_at']>=config['window_seconds']: raise GmailBlocked('Reservation expired before submission.')
        except GmailBlocked:
            finish(conn,identity,'failed','not_submitted'); return
        conn.execute(s.gmail_attempts.update().where(s.gmail_attempts.c.attempt_id==identity).values(started_at=now))
    # Revocation after the committed start marker cannot retract this call.
    evidence=api.submit(data)
    with engine.begin() as conn:
        control(conn,root); _locked_slot(conn,record['outbox_id'])
        finish(conn,identity,'accepted','api_accepted',evidence)


def status(engine,identity=None,root=ROOT,connection=None):
    if connection is None:
        with engine.connect() as conn: return status(engine,identity,root,conn)
    row,_=control(connection,root)
    if identity is None: return result(row,enabled=bool(row['enabled']),paused=bool(row['paused']),history_ready=row['history_id'] is not None,review_hold=bool(row['review_hold']))
    meta=connection.execute(select(s.gmail_attempts).where(s.gmail_attempts.c.attempt_id==identity)).mappings().one()
    attempt_snapshot(meta)
    state=connection.execute(select(s.attempts.c.state).where(s.attempts.c.id==identity)).scalar_one()
    return result(row,attempt_id=identity,state=state,started_at=meta['started_at'],result=meta['result'],
        provider_message_id=meta['provider_message_id'],provider_thread_id=meta['provider_thread_id'])
