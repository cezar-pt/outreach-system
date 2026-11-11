"""Read-only Gmail polling and conservative evidence reconciliation. No content execution."""
import base64
from email import policy
from email.parser import BytesParser
import hashlib
import json
import re
import time
import uuid

from sqlalchemy import select

from app import schema as s
from app.concepts import _hash, _json, _text
from app.gmail_api import GmailAPIError, provider_id, history_id
from app.gmail_delivery import (control, operation, assert_api, verify_account, clock, attempt_snapshot,
                                finish, result, status, GmailBlocked)
from app.message_review import _locked_slot
from app.normalize import email_address
from app.paths import ROOT
from app.policy import suppress_on_connection
from app.raster import MAX_MESSAGE_BYTES

CLASSIFICATION_VERSION = 3


def raw_message(resource):
    provider_id(resource.get('id')); provider_id(resource.get('threadId'))
    encoded=resource.get('raw')
    if not isinstance(encoded,str) or len(encoded)>(MAX_MESSAGE_BYTES+2)//3*4:
        raise ValueError('Missing/oversized raw Gmail message.')
    data=base64.b64decode(encoded+'='*(-len(encoded)%4),altchars=b'-_',validate=True)
    if len(data)>MAX_MESSAGE_BYTES: raise ValueError('Oversized raw Gmail message.')
    return data,BytesParser(policy=policy.default).parsebytes(data)


def fingerprint(message):
    """Authored content identity; ignores transit/DKIM headers and MIME boundaries."""
    if message.defects: raise ValueError('Defective MIME cannot establish submission.')
    headers={}
    for key in ['From','To','Cc','Bcc','Reply-To','Subject','Message-ID']:
        if len(message.get_all(key,[]))>1: raise ValueError('Duplicate reviewed headers.')
        value=message.get(key)
        if key in {'From','To','Cc','Bcc','Reply-To'}:
            if value and value.defects: raise ValueError('Invalid address headers.')
            headers[key]=[email_address(a.addr_spec)[1] for a in value.addresses] if value else []
        else: headers[key]=str(value) if value else None
    parts=[]
    for part in message.walk():
        if part.defects: raise ValueError('Invalid MIME part.')
        if part.is_multipart(): continue
        data=part.get_payload(decode=True)
        if not isinstance(data,bytes): raise ValueError('Invalid MIME payload.')
        if part.get_content_maintype()=='text': data=data.replace(b'\r\n',b'\n')
        parts.append([part.get_content_type(),part.get_content_charset(),str(part.get('Content-ID','')),
                      part.get_filename(),part.get_content_disposition(),hashlib.sha256(data).hexdigest()])
    return _hash(_json({'headers':headers,'parts':parts}))


def _sent_match(resource,data,record,expected):
    _,message=raw_message(resource)
    original=BytesParser(policy=policy.default).parsebytes(expected)
    return ('SENT' in resource.get('labelIds',[]) and
            message.get('Message-ID')==original.get('Message-ID') and fingerprint(message)==fingerprint(original))


def _classification(conn,resource,data,message):
    if message.defects or any(len(message.get_all(k,[]))>1 for k in ['From','To','Subject','Message-ID','In-Reply-To','References']):
        return None,'ambiguous','Malformed/duplicate mailbox headers'
    metas=conn.execute(select(s.gmail_attempts)).mappings().all()
    from app.gmail_correlation import verified_associations
    row = conn.execute(select(s.gmail_control).where(s.gmail_control.c.id == 1)).mappings().one()
    associations = {r['attempt_id']: r['sent_message_id'] for r in verified_associations(conn, row)}
    candidates=[]
    if 'SENT' in resource.get('labelIds',[]):
        from app.gmail_correlation import verified_sent_matches
        candidates = verified_sent_matches(conn, row, resource)
        if len(candidates)==1: return dict(candidates[0]),'sent','Verified accepted provider identity and authored-content evidence'
        return None,'ambiguous','Sent message has no unique exact attempt match'
    sender=message.get('From')
    if not sender or sender.defects or len(sender.addresses)!=1 or any(g.display_name is not None for g in sender.groups):
        return None,'ambiguous','Ambiguous sender'
    sender_key=email_address(sender.addresses[0].addr_spec)[1]
    parent = str(message.get('In-Reply-To', '')).strip()
    if parent and not re.fullmatch(r'<[^<>\s]{1,250}>', parent):
        return None,'ambiguous','Malformed or multiple reply parents'
    refs = [parent] if parent else re.findall(r'<[^<>\s]{1,250}>',str(message.get('References','')))
    for meta in metas:
        record,expected=attempt_snapshot(meta)
        original=BytesParser(policy=policy.default).parsebytes(expected)
        if (meta['started_at'] is not None and sender_key==email_address(record['recipient'])[1]
                and ({str(original['Message-ID']), associations.get(meta['attempt_id'])} & set(refs))):
            candidates.append(meta)
    if len(candidates)!=1: return None,'ambiguous','No unique sender plus verified reply-header correlation'
    # Classify only a small explicit standalone phrase in the new plaintext portion.
    # Quoted footer text must never be mistaken for an opt-out. No model or interpreter.
    automated=(str(message.get('Auto-Submitted','no')).lower()!='no'
               or str(message.get('Precedence','')).lower() in {'bulk','auto_reply','list'})
    body=message.get_body(preferencelist=('plain',))
    try:
        text=body.get_content() if body else ''
    except (UnicodeError,LookupError): text=''
    fresh=[]
    for line in text[:32000].splitlines():
        stripped = line.strip()
        if (stripped.startswith('>') or re.match(r'(?i)^on .{1,500}wrote:$',stripped)
                or re.match(r'(?i)^from:\s', stripped) or stripped=='--'): break
        if line.strip(): fresh.append(line.strip().lower())
    explicit=not automated and any(line.removesuffix('.') in {'unsubscribe','please unsubscribe me','stop emailing me','do not email me again','remove me from your list'} for line in fresh)
    return dict(candidates[0]),'opt_out' if explicit else 'reply','Automated/ambiguous replies also hold outreach' if automated else 'Correlated inbound response'


def ingest_message(conn,row,resource,now):
    data,message=raw_message(resource)
    content_hash=hashlib.sha256(data).hexdigest()
    old=conn.execute(select(s.gmail_mailbox_messages).where(s.gmail_mailbox_messages.c.provider_id==resource['id'])).mappings().all()
    if any(r['content_sha256']==content_hash for r in old): return 'duplicate'
    identity=str(uuid.uuid4())
    if old:
        meta,kind,reason=None,'ambiguous','Provider ID reused with different raw content; manual review required'
        conn.execute(s.gmail_control.update().where(s.gmail_control.c.id==1).values(review_hold=1))
    else:
        try: meta,kind,reason=_classification(conn,resource,data,message)
        except (ValueError,KeyError,TypeError): meta,kind,reason=None,'ambiguous','Mailbox correlation could not be verified'
    conn.execute(s.gmail_mailbox_messages.insert().values(id=identity,provider_id=resource['id'],content_sha256=content_hash,
        resource_json=_json(resource),matched_attempt_id=meta['attempt_id'] if meta else None,
        classification=kind,reason=reason,received_at=now))
    _apply_response(conn, identity, meta, kind, now)
    return kind


def _apply_response(conn, identity, meta, kind, now):
    """Shared atomic side effects for initial ingestion and audited reprocessing."""
    if meta and kind in {'reply','opt_out'}:
        record,_=attempt_snapshot(meta); _locked_slot(conn,record['outbox_id'])
        key=email_address(record['recipient'])[1]
        if conn.execute(select(s.gmail_contact_holds.c.email_key).where(s.gmail_contact_holds.c.email_key==key)).first() is None:
            conn.execute(s.gmail_contact_holds.insert().values(email_key=key,lead_id=record['lead_id'],event_id=identity,
                reason='Gmail response received; automated outreach held',created_at=now))
        conn.execute(s.outbox.update().where(s.outbox.c.lead_id==record['lead_id'],s.outbox.c.state.in_(['held','draft','ready','failed'])).values(state='held'))
        if kind=='opt_out' and not conn.execute(select(s.suppressions.c.id).where(
                s.suppressions.c.scope=='email', s.suppressions.c.target==key)).first():
            suppress_on_connection(conn,key,'Explicit Gmail reply opt-out; preserve across imports')


def _page_token(page):
    value=page.get('nextPageToken')
    if value is not None and (not isinstance(value,str) or not 1<=len(value)<=4096): raise ValueError('Invalid Gmail page token.')
    return value


def poll_mailbox(engine,api,root=ROOT,max_pages=5):
    if type(max_pages) is not int or not 1<=max_pages<=20: raise ValueError('Bound poll pages to 1–20 per invocation.')
    with operation(engine,root):
        with engine.begin() as conn:
            row,config=control(conn,root); assert_api(row,api)
            run=conn.execute(select(s.gmail_poll_runs).where(s.gmail_poll_runs.c.state=='running')).mappings().one_or_none()
        profile=verify_account(api,config)
        if run is None:
            if row['history_id'] is None:
                start=history_id(profile.get('historyId')); mode='full'
            else: start=row['history_id']; mode='history'
            run=dict(id=str(uuid.uuid4()),mode=mode,start_history_id=start,page_token=None,state='running',pages=0,
                reason='',created_at=int(time.time()),updated_at=int(time.time()))
            with engine.begin() as conn:
                control(conn,root); conn.execute(s.gmail_poll_runs.insert().values(**run))
        run=dict(run)
        for _ in range(max_pages):
            try:
                page=api.messages(run['page_token']) if run['mode']=='full' else api.history(run['start_history_id'],run['page_token'])
            except GmailAPIError as exc:
                if exc.status==404 and run['mode']=='history':
                    with engine.begin() as conn:
                        control(conn,root)
                        conn.execute(s.gmail_poll_runs.update().where(s.gmail_poll_runs.c.id==run['id']).values(state='expired',reason='Cursor expired; full recovery required'))
                        conn.execute(s.gmail_control.update().where(s.gmail_control.c.id==1).values(history_id=None,last_poll_at=None))
                    return result(row,poll_state='cursor_expired',recovery='Run poll again for full sync; sends blocked')
                raise
            identities=set()
            if run['mode']=='full':
                messages=page.get('messages',[])
                if not isinstance(messages,list) or len(messages)>50: raise ValueError('Invalid bounded message page.')
                identities.update(provider_id(m['id']) for m in messages)
                final_cursor=run['start_history_id']
            else:
                events=page.get('history',[])
                if not isinstance(events,list) or len(events)>50: raise ValueError('Invalid bounded history page.')
                for event in events:
                    # Include added messages and label changes so a later Sent label is observed.
                    for group in ['messagesAdded','labelsAdded','labelsRemoved']:
                        records=event.get(group,[])
                        if not isinstance(records,list) or len(records)>100: raise ValueError('Invalid history records.')
                        identities.update(provider_id(r['message']['id']) for r in records)
                    identities.update(provider_id(m['id']) for m in event.get('messages',[]))
                final_cursor=history_id(page.get('historyId'))
            if len(identities)>100: raise ValueError('Gmail page expands beyond the resource bound.')
            resources,deleted=[],[]
            for identity in sorted(identities):
                try:
                    resource=api.message(identity)
                except GmailAPIError as exc:
                    # History listed it, then it was deleted (for example an autosaved draft). Nothing remains
                    # to read by any path; record it rather than blocking every later poll. Other errors stay fatal.
                    if exc.status==404 and run['mode']=='history':
                        deleted.append(identity); continue
                    raise
                if resource.get('id')!=identity: raise ValueError('Gmail GET identity mismatch.')
                raw_message(resource); resources.append(resource)
            if deleted:
                run['reason']=(run['reason']+' ' if run['reason'] else 'Deleted before read (HTTP 404): ')+' '.join(deleted)
            token=_page_token(page)
            if token and token==run['page_token']: raise ValueError('Repeated Gmail pagination token.')
            with engine.begin() as conn:
                row,_=control(conn,root); now=clock(conn,row)
                for resource in resources: ingest_message(conn,row,resource,now)
                run.update(page_token=token,pages=run['pages']+1,updated_at=now,state='running' if token else 'complete')
                conn.execute(s.gmail_poll_runs.update().where(s.gmail_poll_runs.c.id==run['id']).values(
                    page_token=token,pages=run['pages'],updated_at=now,state=run['state'],reason=run['reason']))
                if not token:
                    # Full scan starts from a profile checkpoint; catch up its history before dispatch.
                    conn.execute(s.gmail_control.update().where(s.gmail_control.c.id==1).values(
                        history_id=final_cursor,last_poll_at=now if run['mode']=='history' else None))
            if not token: return result(row,poll_state='complete',pages=run['pages'],
                                        **({'deleted_before_read':run['reason']} if run['reason'] else {}))
        return result(row,poll_state='incomplete',pages=run['pages'],resume_required=True)


def reconcile(engine,identity,api,reviewer,notes,root=ROOT):
    _text(reviewer,255); _text(notes,2000)
    with operation(engine,root):
        with engine.begin() as conn:
            row,config=control(conn,root); assert_api(row,api)
            meta=dict(conn.execute(select(s.gmail_attempts).where(s.gmail_attempts.c.attempt_id==identity)).mappings().one())
            record,expected=attempt_snapshot(meta); _locked_slot(conn,record['outbox_id'])
        verify_account(api,config)
        original=BytesParser(policy=policy.default).parsebytes(expected)
        msgid=str(original['Message-ID'])
        if not re.fullmatch(r'<[A-Za-z0-9_.@-]{1,250}>',msgid): raise GmailBlocked('Unsafe reconciliation Message-ID.')
        matches=[]; seen=set(); token=None; pages=0
        if meta['started_at'] is not None:
            while True:
                page=api.messages(token,query='in:sent rfc822msgid:'+msgid)
                messages=page.get('messages',[])
                if not isinstance(messages,list) or len(messages)>50: raise ValueError('Invalid bounded Sent page.')
                for item in messages:
                    candidate=api.message(provider_id(item['id']))
                    if candidate.get('id')!=item['id']: raise ValueError('Sent evidence identity mismatch.')
                    data,_=raw_message(candidate)
                    if _sent_match(candidate,data,record,expected): matches.append(candidate)
                next_token=_page_token(page); pages+=1
                if next_token is None: break
                if next_token in seen or pages>=5: raise GmailBlocked('Incomplete Sent search; reconciliation remains held.')
                seen.add(next_token); token=next_token
        unique={m['id']:m for m in matches}
        decision='not_submitted' if meta['started_at'] is None else 'accepted' if len(unique)==1 else 'unknown'
        evidence={'matching_ids':sorted(unique),'searched_pages':pages,'snapshot_sha256':meta['snapshot_sha256'],
                  'matched_resource_hashes':{k:_hash(_json(v)) for k,v in unique.items()}}
        key=_hash(_json({'attempt_id':identity,'reviewer':reviewer,'notes':notes,'decision':decision,'evidence':evidence}))
        with engine.begin() as conn:
            row,_=control(conn,root); _locked_slot(conn,record['outbox_id'])
            existing=conn.execute(select(s.gmail_reconciliations.c.id).where(s.gmail_reconciliations.c.request_key==key)).first()
            if not existing:
                conn.execute(s.gmail_reconciliations.insert().values(id=str(uuid.uuid4()),attempt_id=identity,request_key=key,
                    reviewer=reviewer,notes=notes,decision=decision,evidence_json=_json(evidence),created_at=clock(conn,row)))
                for resource in unique.values(): ingest_message(conn,row,resource,int(time.time()))
                accepted=next(iter(unique.values())) if decision=='accepted' else None
                finish(conn,identity,'failed' if decision=='not_submitted' else decision,'reconciled_'+decision,
                    {'id':accepted['id'],'threadId':accepted['threadId']} if accepted else None)
        return {**status(engine,identity,root=root),'reconciliation':decision,'reconciliation_created':not bool(existing)}
