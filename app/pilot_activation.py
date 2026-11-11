"""One-contact local pilot authority. Reuses Gmail's outbox and final gates.

The immutable enrollment remains evidence, never a writable sending context.
Decisions are append-only local testimony, not provider-signed evidence.
"""
import json
import copy
import os
from pathlib import Path
import re
import time
import uuid

from sqlalchemy import select, inspect

from app import identity
from app import schema as s, enrollment as e, coverage as c, mailbox_recovery as r
from app.adoption import write_json
from app.adoption_inventory import database, names, rel, sha
from app.adoption_lineage import digest, require
from app.concepts import _json, local_readonly_engine
from app.db import make_engine, migrate, snapshot_sqlite
from app.paths import ROOT, located, project_root_of, root_of, stored_path


def _at(value, root):
    """A stored project-relative path resolved inside the project folder."""
    return e._destination(value, root)
from app.review_lock import local_lock, review_boundary
from app.pilot_evidence import assessment

PREFIX = 'Pilot authority: '
POLICY = {'version': 1, 'max_poll_age_seconds': 60, 'clock': 'local acquisition, not trusted provider time',
          'age_basis': 'terminal history response acquisition; resource processing does not reset age',
          'scope': 'one initial commercial message; no retries or follow-ups'}
_SCOPES = {}
REQUESTED_COMPANY = 'Requested pilot test recipient (no company affiliation)'


def marked(conn):
    path = conn.engine.url.database
    return bool(path and (Path(path).parent/'pilot.json').exists() or path and
                any(x.name=='pilots' and x.parent.name=='output' for x in Path(path).parents))


def _lifecycle(root):
    return e._destination(Path(root)/'output/pilots/lifecycle', Path(root))


def ledger(root):
    """Append-only mailbox lifecycle: which context is open, and how each closed."""
    folder=_lifecycle(root); records=[]
    if not folder.exists(): return records
    for n,path in enumerate(sorted(folder.glob('*.lifecycle.json')),1):
        wrapped=json.loads(e._destination(path,Path(root)).read_bytes()); item=wrapped['record']
        require(path.name==f'{n:06d}.lifecycle.json' and item['sequence']==n and digest(item)==wrapped['sha256']
                and item['previous_sha256']==head(records)['sha256'], 'pilot_lifecycle_tampered')
        records.append(item)
    require(json.loads((folder/'index.json').read_bytes())==head(records), 'pilot_lifecycle_publication_invalid')
    return records


def contexts(records):
    """At most one open context per mailbox; each close names its open context once."""
    state={}
    for item in records:
        if item['kind']=='open':
            require(item['context'] not in state and all(x['close'] for x in state.values()), 'pilot_lifecycle_invalid')
            state[item['context']]={'open':item,'close':None}
        else:
            require(item['kind']=='close' and item['context'] in state and state[item['context']]['close'] is None
                    and item['context_sha256']==state[item['context']]['open']['context_sha256'], 'pilot_lifecycle_invalid')
            state[item['context']]['close']=item
    return state


def _publish(root, records, kind, **fields):
    """Caller holds output/pilots/create.lock; numbered records are never overwritten."""
    folder=_lifecycle(root); folder.mkdir(parents=True,exist_ok=True)
    item={'sequence':len(records)+1,'previous_sha256':head(records)['sha256'],'kind':kind,**fields,'at_ns':time.time_ns()}
    path=folder/f'{item["sequence"]:06d}.lifecycle.json'
    require(not path.exists(), 'pilot_lifecycle_overwrite_refused')
    write_json(path,{'record':item,'sha256':digest(item)})
    write_json(folder/'index.json',head([*records,item]))
    return item


def _active(value):
    entry=contexts(ledger(root_of(value)))[Path(value['database']).parent.name]
    require(entry['close'] is None, 'pilot_context_closed')
    return entry


def manifest(conn):
    path = Path(conn.engine.url.database).resolve()
    # Paths are stored project-relative; the project folder is wherever this context now lives.
    root = project_root_of(path)
    wrapped = json.loads((path.parent/'pilot.json').read_bytes()); value = located(wrapped['record'], root)
    require(digest(value)==wrapped['sha256'] and names(value['root'], root, root) and names(value['database'], path, root)
            and path.name=='operation.db' and path.parent.parent==root/'output/pilots', 'pilot_context_invalid')
    entry = contexts(ledger(root)).get(path.parent.name)
    require(entry is not None and entry['open']['context_sha256']==digest(value)
            and names(entry['open']['database'], path, root), 'pilot_lifecycle_invalid')
    record, _ = e._load(value['workspace'], root)
    require(digest(record)==value['enrollment_sha256'] and e._record(conn)==value['source_enrollment'],
            'pilot_enrollment_changed')
    require(sha(_at(value['source_database'], root))==value['source_sha256'], 'pilot_source_changed')
    control=conn.execute(select(s.gmail_control)).mappings().one()
    config=json.loads(control['config_json'])
    require(digest(config)==control['config_sha256']==value['config_sha256']
            and control['evidence_kind']==value['namespace'],'pilot_configuration_changed')
    validate_config(config,conn.engine,_at(value['artifact_root'], root))
    return value


def open_context(path, root=ROOT):
    path=e._destination(path, Path(root).resolve())
    require(path.is_file(), 'pilot_context_missing')
    engine=make_engine('sqlite:///'+str(path))
    try:
        with engine.connect() as conn:
            value=manifest(conn)
            require(root_of(value)==Path(root).resolve(), 'pilot_root_mismatch')
    except BaseException: engine.dispose(); raise
    return engine


def checkpoint(runtime, root):
    """Admit a complete audited interval; assessment time is never acquisition time."""
    root=Path(root).resolve(); result=assessment(runtime, root)
    require(result['applicability']=='current', 'pilot_assessment_not_current')
    evaluation=result['evaluation']
    require(evaluation['technical_run_complete'] and evaluation['requested_history_interval_observed']
            and not evaluation['technical_gaps'], 'pilot_interval_incomplete')
    info=r._manifest(runtime, root)
    require(info['execution']=='gmail-read-authorized', 'pilot_scoped_provider_evidence_required')
    engine=local_readonly_engine('sqlite:///'+str(_at(runtime, root)))
    try:
        with engine.connect() as conn: records=r._journal(conn)
    finally: engine.dispose()
    state=records[-1]['state']
    require(state['state']=='complete' and not state['pending'] and not state['conflicts'] and
            not state['missing'] and state['scans']==0, 'pilot_continuous_interval_required')
    return {'runtime':rel(runtime, root), 'sha256':sha(_at(runtime, root)), 'manifest_sha256':digest(info),
            'assessment_id':result['assessment_id'], 'binding':result['binding'],
            'checkpoint':state['cursor'], 'start':info['requested_scope']['start_anchor'],
            'namespace':info['scope']['namespace'], 'workspace':info['owner']['workspace'],
            'source':info['scope']['source']}


def requested_lead(request, existing):
    """One explicitly requested recipient for the pilot copy only; never a source prospect."""
    from app.normalize import normalize_row
    require(isinstance(request,dict) and set(request)=={'email','contact_name','country','evidence'}
            and all(isinstance(request[k],str) for k in request), 'Exact requested recipient inputs required.')
    require(request['evidence'].strip() and len(request['evidence'])<=2000, 'pilot_requested_evidence_required')
    # Explicit operator input or deliberately unspecified; never inferred from an address or domain.
    require(request['country']=='' or re.fullmatch('[A-Z]{2}',request['country']), 'pilot_requested_country_invalid')
    data=normalize_row({'company':REQUESTED_COMPANY,'email':request['email'],'contact_name':request['contact_name'],
                        'country':request['country']})
    prior=next((x for x in existing if x['email_key']==data['email_key']),None)
    if prior is None: return {'id':str(uuid.uuid4()),**data,'revision':1},True
    # A successor may address the same requester again; a prospect is never relabelled.
    require(prior['company']==REQUESTED_COMPANY and not (prior['website'] or prior['domain'] or prior['source_url'])
            and prior['country']==data['country'], 'pilot_requested_recipient_is_existing_lead')
    return prior,False


def _closed_context(name, entry, root):
    wrapped=json.loads(e._destination(Path(root)/'output/pilots'/name/'pilot.json',Path(root)).read_bytes())
    prior=wrapped['record']
    prior=located(prior, root)
    require(digest(prior)==wrapped['sha256']==entry['open']['context_sha256']
            and sha(_at(prior['database'], root))==entry['close']['database_sha256'], 'pilot_predecessor_changed')
    history(prior)
    return prior


def _succession(prior, root):
    """Latest complete checkpoint; every earlier observed runtime stays in feedback/stop checks."""
    # Re-evaluated, never copied: reviews/assessments recorded since must be current.
    baseline=checkpoint(prior['baseline']['runtime'],root)
    complete=[*prior['lineage']['complete'],baseline['runtime']]; observed=[*prior['lineage']['observed'],baseline['runtime']]
    for item in history(prior):
        if item['kind']!='read_invocation': continue
        runtime=item['request']['runtime']; observed.append(runtime)
        try: current=checkpoint(runtime,root)
        except (ValueError,OSError,KeyError,TypeError): continue
        complete.append(runtime); baseline=current
    unique=lambda paths:[x for i,x in enumerate(paths) if x not in paths[:i] and x!=baseline['runtime']]
    return baseline,{'complete':unique(complete),'observed':unique(observed)}


def _bind_approval(binding, recipient, state, root):
    if binding is None: return None
    require(isinstance(binding,dict) and set(binding)=={'id','item'} and type(binding['item']) is int,
            'pilot_approval_binding_invalid')
    record=approval(binding['id'],root)
    require(time.time()<record['expires_at'], 'pilot_advance_approval_expired')
    require(0<=binding['item']<len(record['messages']), 'pilot_approval_item_invalid')
    require(record['messages'][binding['item']]['to']==recipient, 'pilot_approval_recipient_mismatch')
    # Each approved message is used once. Only a context that definitively did not
    # submit (cancelled, or failed before submission) releases it.
    for entry in state.values():
        if entry['open'].get('approval')==binding:
            require(entry['close'] is not None and entry['close']['outcome'] in {'cancelled','failed'},
                    'pilot_advance_approval_consumed')
    return binding


def create(spec, run_id, root=ROOT, *, approval=None):
    r._dry(); root=Path(root).resolve()
    fields={'version','campaign','reviewer','evidence','target_countries'}
    require(isinstance(spec,dict) and any(set(spec)==fields|origin|recipient
                for origin in ({'workspace','source','baseline'},{'predecessor'})
                for recipient in ({'lead_id'},{'requested_recipient'})) and spec['version']==1,
            'Exact pilot handoff inputs required.')
    require(re.fullmatch('[a-zA-Z0-9_-]{1,32}',run_id), 'Literal pilot ID required.')
    requested='requested_recipient' in spec
    purpose='requested_test' if requested else 'commercial'
    require(isinstance(spec['target_countries'],list) and (spec['target_countries']==[])==requested,
            'pilot_purpose_targeting_mismatch')
    base=e._destination(root/'output/pilots',root); base.mkdir(parents=True,exist_ok=True)
    # Validation, the one-open-context check and the open record share one lock.
    with local_lock(base/'create.lock',timeout=.5):
        records=ledger(root); state=contexts(records)
        require(all(x['close'] for x in state.values()), 'pilot_active_context_exists')
        # A pilot snapshot would miss the mailer ledger's later stops and attempts.
        require(not (root/'output/mailer/mail.json').exists(), 'pilot_mailer_ledger_exists')
        if 'predecessor' in spec:
            require(records and spec['predecessor']==records[-1]['context'], 'pilot_predecessor_not_latest')
            prior=_closed_context(spec['predecessor'],state[spec['predecessor']],root)
            workspace,source_db,artifact_source=prior['workspace'],prior['database'],prior['artifact_root']
            baseline,lineage=_succession(prior,root)
            predecessor={'context':spec['predecessor'],'context_sha256':digest(prior),
                         'close_sha256':digest(state[spec['predecessor']]['close'])}
        else:
            require(not records, 'pilot_successor_requires_predecessor')
            workspace=spec['workspace']; e.status(workspace,root)
            enrolled,_=e._load(workspace,root)
            source=next(x for x in enrolled['partitions'] if x['source']==spec['source'])
            require(source['namespace']=='operational', 'Select the operational partition, not a spent test scope.')
            baseline=checkpoint(spec['baseline'],root)
            source_db,artifact_source,predecessor=source['database'],enrolled['artifact_root'],None
            lineage={'complete':[],'observed':[]}
        record,_=e._load(workspace,root)
        require(baseline['workspace']==record['workspace'], 'Pilot baseline belongs to another enrollment.')
        original=database(_at(source_db,root))
        if predecessor is None:
            require(not original['rows']['gmail_control'] and not original['rows']['simulation_control'],
                    'Uncontrolled operational source required.')
        used={x['campaign'] for x in [*original['rows'].get('campaign_targeting',[]),*original['rows']['outbox']]}
        require(spec['campaign'] not in used, 'pilot_campaign_already_used')
        if requested: lead,added=requested_lead(spec['requested_recipient'],original['rows']['leads'])
        else: lead,added=next((x for x in original['rows']['leads'] if x['id']==spec['lead_id']),None),False
        require(lead is not None, 'pilot_lead_not_in_operational_source')
        binding=_bind_approval(approval,lead['email_key'],state,root)
        inherited=sorted(x['attempt_id'] for x in original['rows'].get('gmail_attempts',[]))
        folder=e._destination(base/run_id,root); folder.mkdir(exist_ok=False)
        path=folder/'operation.db'; snapshot_sqlite(_at(source_db,root),path)
        artifacts=folder/'artifacts'
        artifact_source=_at(artifact_source,root)
        for item in artifact_source.rglob('*'):
            if item.is_file(): e._copy(item,artifacts/item.relative_to(artifact_source),sha(item))
        engine=make_engine('sqlite:///'+str(path))
        try:
            migrate(engine)
            # The shared lifetime count keeps every inherited attempt; one more is allowed.
            config={'version':2,'purpose':'one-contact-commercial-pilot','database':rel(path,root),'artifact_root':rel(artifacts,root),
                'sender_email':identity.load().sender_email,'mailbox_email':identity.load().sender_email,'recipient_allowlist':[lead['email_key']],
                'campaign':spec['campaign'],'lifetime_limit':len(inherited)+1,'window_limit':1,'window_seconds':600,
                'poll_max_age_seconds':60,'evidence_kind':baseline['namespace']}
            value={'version':1,'root':'.','database':rel(path,root),'artifact_root':rel(artifacts,root),'spec':spec,
                'workspace':record['workspace'],'enrollment_sha256':digest(record),'source_database':rel(source_db,root),
                'source_sha256':sha(_at(source_db,root)),'source_enrollment':e._read(_at(source_db,root)),
                'baseline':baseline,'config_sha256':digest(config),'mailbox':identity.load().sender_email,
                'lead_id':lead['id'],'recipient':lead['email_key'],'recipient_origin':'requested' if requested else 'source',
                'purpose':purpose,'campaign':spec['campaign'],'predecessor':predecessor,'lineage':lineage,
                'inherited_attempts':inherited,'approval':binding,
                'namespace':baseline['namespace'],'historical_reserved_quota':record['catalog']['reserved_quota_by_namespace'],
                'created_at':int(time.time())}
            with engine.begin() as conn:
                if added:
                    # Only the new copy gains this row; source rows and stops stay untouched.
                    now=int(time.time())
                    conn.execute(s.leads.insert().values(**lead,created_at=now,updated_at=now))
                    conn.execute(s.eligibility.insert().values(lead_id=lead['id'],decision='unknown',reason='Not assessed.',
                                                              evidence='',reviewer='',updated_at=now))
                # A predecessor's mailbox review hold is carried forward, never cleared.
                held=conn.execute(select(s.gmail_control.c.review_hold)).scalar()
                conn.execute(s.gmail_control.delete())
                conn.execute(s.gmail_control.insert().values(id=1,integration_id=str(uuid.uuid4()),config_json=_json(config),
                    config_sha256=digest(config),evidence_kind=config['evidence_kind'],enabled=0,paused=1,
                    review_hold=int(bool(held)),last_observed_at=int(time.time()),created_at=int(time.time())))
            from app.campaigns import create_campaign
            create_campaign(engine,spec['campaign'],spec['target_countries'],spec['reviewer'],spec['evidence'],
                            purpose=purpose,root=artifacts,recipient=lead['email_key'] if requested else None)
            write_json(folder/'pilot.json',{'record':value,'sha256':digest(value)})
            write_json(folder/'authority-index.json',head([]))
            _publish(root,records,'open',context=run_id,database=rel(path,root),context_sha256=digest(value),
                     predecessor=predecessor,approval=binding)
        finally: engine.dispose()
    return status(path,root)


def head(records):
    return {'count':len(records),'sha256':digest(records[-1]) if records else None}


def history(value):
    root=root_of(value); folder=_at(value['database'],root).parent; records=[]
    for n,path in enumerate(sorted(folder.glob('*.authority.json')),1):
        wrapped=json.loads(e._destination(path,root).read_bytes()); item=wrapped['record']
        require(path.name==f'{n:06d}.authority.json' and item['sequence']==n and digest(item)==wrapped['sha256']
                and item['previous_sha256']==head(records)['sha256'] and item['context_sha256']==digest(value),
                'pilot_authority_tampered')
        records.append(item)
    require(json.loads((folder/'authority-index.json').read_bytes())==head(records),'pilot_authority_publication_invalid')
    return records


def append(value, records, kind, request):
    folder=_at(value['database'],root_of(value)).parent
    item={'sequence':len(records)+1,'context_sha256':digest(value),'previous_sha256':head(records)['sha256'],
          'kind':kind,'request':request,'at_ns':time.time_ns()}
    path=folder/f'{len(records)+1:06d}.authority.json'
    require(not path.exists(),'pilot_authority_overwrite_refused')
    write_json(path,{'record':item,'sha256':digest(item)})
    write_json(folder/'authority-index.json',head([*records,item]))
    return item


def reasons(conn, lead=None):
    blocks=[]
    try:
        value=manifest(conn)
        if lead is not None and lead['id']!=value['lead_id']: return ['Pilot contact outside approved scope']
        blocks=contact_stops(conn,value)
        validate_clearance(conn, value)
        return blocks
    except (ValueError, OSError, KeyError, TypeError, StopIteration):
        return [*blocks,PREFIX+'pilot_clearance_missing_or_invalid']


def validate_clearance(conn, value):
    records=history(value)
    latest=next((x for x in reversed(records) if x['kind']=='clearance'),None)
    require(latest is not None,'pilot_clearance_missing')
    request=latest['request']
    require(request['decision']=='authorized','pilot_clearance_revoked')
    require(latest['at_ns']/1e9 <= time.time() < request['expires_at'],'pilot_clearance_expired_or_clock_regressed')
    current=_clearance_scope(conn,value,request['scope']['fresh']['runtime'])
    require(current==request['scope'],'pilot_clearance_evidence_changed')
    _acceptance(request,current)
    require(not contact_stops(conn,value),'pilot_inherited_stop')
    return latest


def contact_stops(conn,value):
    """Union retained stops without merging namespaces or repinning old configs."""
    root=root_of(value); record,stops=e._load(value['workspace'],root)
    lead=dict(conn.execute(select(s.leads).where(s.leads.c.id==value['lead_id'])).mappings().one())
    namespaces={'operational',value['namespace']}; problems=[]
    for stop in stops:
        if stop['namespace'] not in namespaces: continue
        if (stop['scope']=='global' or stop['scope']=='email' and stop['target']==lead['email_key'] or
                stop['scope']=='domain' and stop['target'] in {lead['domain'],lead['email_key'].rsplit('@',1)[-1]}):
            problems.append('Inherited '+stop['kind'])
    # Every prepared delta can contain a new stop, including an incomplete run, and
    # so can every runtime a predecessor observed.
    inherited={value['baseline']['runtime'],*value['lineage']['observed']}
    paths=inherited|{x['request']['runtime'] for x in history(value) if x['kind']=='read_prepared'}
    for path in sorted(paths):
        source=database(_at(path,root))['rows']
        if path not in inherited:
            runtime_engine=local_readonly_engine('sqlite:///'+str(_at(path,root)))
            try:
                with runtime_engine.connect() as saved:
                    journal=r._journal(saved)
                    if len(journal)>1 and journal[-1]['state']['state']!='complete':
                        problems.append('Pilot observed read remains incomplete')
            finally: runtime_engine.dispose()
        if any(x['review_hold'] for x in source['gmail_control']): problems.append('Inherited mailbox review hold')
        for held in source['gmail_contact_holds']:
            if held['email_key']==lead['email_key']: problems.append('Reply hold: inherited observed response')
        for stop in source['suppressions']:
            if stop['target'] in {lead['email_key'],lead['domain'],lead['email_key'].rsplit('@',1)[-1]}:
                problems.append('Suppressed: inherited mailbox stop')
    for partition in record['partitions']:
        if partition['namespace'] not in namespaces: continue
        rows=database(_at(partition['database'],root))['rows']
        if any(x['state'] in {'pending','unknown'} for x in rows['send_attempts']): problems.append('Unresolved historical attempt')
    return sorted(set(problems))


def _own_sent(conn):
    """Strict proof that a Sent resource is an accepted attempt from this mailbox's pilot lineage."""
    from app.gmail_correlation import _accepted_resource
    row=conn.execute(select(s.gmail_control)).mappings().one()
    metas={x['provider_message_id']:dict(x) for x in conn.execute(select(s.gmail_attempts).where(
        s.gmail_attempts.c.provider_message_id.is_not(None))).mappings()}
    def match(resource):
        meta=metas.get(resource.get('id'))
        if meta is None: return False
        try: _accepted_resource(conn,row,meta,resource); return True
        except (ValueError,KeyError,TypeError,IndexError): return False
    return match


def _findings(path,root):
    return (assessment(path,root).get('evaluation') or {}).get('findings',[])


def _feedback(runtime,value,own=None):
    from app import feedback_review as f
    from app.gmail_mailbox import raw_message
    from email.utils import getaddresses
    from app.pilot_evidence import feedback
    view=feedback(runtime,root_of(value))
    effective={x['event_id']:x for x in view['effective']}
    rows={x['id']:x for x in database(_at(runtime,root_of(value)))['rows']['gmail_mailbox_messages']}
    unresolved=[]
    for event in view['events']:
        if not event['reviewable']: continue
        reviewed=effective.get(event['binding']['event_id'])
        if reviewed and reviewed['applicability']=='current':
            # Review never creates/releases a stop in the sealed source. A
            # verified inbound response still needs an operational decision;
            # only a verified outbound Sent observation resolves that concern.
            if reviewed['disposition']=='out_of_scope' or (reviewed['disposition']=='verified_correlation'
                    and reviewed['correlation']['classification']=='sent'):
                continue
        resource=json.loads(rows[event['binding']['event_id']]['resource_json'])
        # Like verified Sent correlation: an accepted pilot message observed in Sent.
        if own is not None and own(resource): continue
        raw,message=raw_message(resource)
        addresses=set()
        for part in message.walk():
            headers=[str(v) for key in ['From','To','Cc','Bcc','Reply-To','Original-Recipient','Final-Recipient'] for v in part.get_all(key,[])]
            addresses.update(address.lower() for _,address in getaddresses(headers))
            # DSN fields include an address type before the semicolon.
            addresses.update(x.rsplit(';',1)[-1].strip().lower() for x in headers if ';' in x)
        relevant=value['recipient'] in addresses or any('@' in x and x.rsplit('@',1)[-1]==value['recipient'].rsplit('@',1)[-1] for x in addresses)
        unresolved.append({'event':event['binding'],'runtime':runtime,'reference':event['reference'],
                           'direct_contact_match':relevant,'conflicting':event['conflicting_evidence'] or bool(event['correlation_error'])})
    return unresolved


def _clearance_scope(conn,value,fresh_runtime):
    from app.pilot_evidence import pins
    from app.feedback_review import CLASSIFICATION_VERSION
    root=root_of(value); fresh_runtime=rel(fresh_runtime,root)
    reads=[x for x in history(value) if x['kind'] in {'read_prepared','read_invocation'}]
    read_files={}
    for prepared in (x for x in reads if x['kind']=='read_prepared'):
        path=_at(prepared['request']['runtime'],root)
        files=[path,path.parent.parent/'ready.json',path.parent.parent/'owner.json']
        files.extend(Path(str(path)+suffix) for suffix in ['-wal','-shm','-journal'] if Path(str(path)+suffix).exists())
        read_files[rel(path,root)]={rel(file,root):sha(e._destination(file,root)) for file in files}
    key=(digest(value),fresh_runtime,c.EVALUATOR_VERSION,digest(c.RULES),CLASSIFICATION_VERSION,digest([reads,read_files]),
         pins(fresh_runtime,root))
    if key not in _SCOPES:
        result=_evidence_scope(conn,value,fresh_runtime)
        require(key[-1]==pins(fresh_runtime,root),'pilot_evidence_changed_during_validation')
        if len(_SCOPES)>=16: _SCOPES.clear()
        _SCOPES[key]=copy.deepcopy(result)
    result=copy.deepcopy(_SCOPES[key])
    # Never cache current eligibility, geography, campaign, or local stops.
    result['contact_sha256']=_contact_digest(conn,value)
    return result


def _contact_digest(conn,value):
    from app.campaigns import campaign_policy
    lead=dict(conn.execute(select(s.leads).where(s.leads.c.id==value['lead_id'])).mappings().one())
    campaign=campaign_policy(conn,value['campaign'])
    require(campaign['explicit'] and campaign['purpose']==value['purpose'],'pilot_campaign_purpose_mismatch')
    eligibility=dict(conn.execute(select(s.eligibility).where(s.eligibility.c.lead_id==lead['id'])).mappings().one())
    local_stops={t.name:[dict(x) for x in conn.execute(select(t)).mappings()] for t in [s.suppressions,s.gmail_contact_holds,s.gmail_stop_reviews]}
    geography=[dict(x) for x in conn.execute(select(s.recipient_geography)).mappings()]
    reads=[x for x in history(value) if x['kind'] in {'read_prepared','read_invocation'}]
    return digest([lead,eligibility,campaign,local_stops,geography,reads])


def _evidence_scope(conn,value,fresh_runtime):
    from app import mailbox_access as a
    root=root_of(value); fresh_runtime=rel(fresh_runtime,root)
    baseline=checkpoint(value['baseline']['runtime'],root)
    require(baseline==value['baseline'],'pilot_baseline_changed')
    fresh=checkpoint(fresh_runtime,root); info=r._manifest(fresh_runtime,root)
    chain=_checkpoint_chain(info,value)
    require(fresh['namespace']==value['namespace'],'pilot_freshness_checkpoint_mismatch')
    invoked={x['request']['runtime'] for x in history(value) if x['kind']=='read_invocation'}
    require(invoked <= {*chain,fresh_runtime},'pilot_observed_read_outside_coverage_chain')
    for prepared in (x for x in history(value) if x['kind']=='read_prepared'):
        path=prepared['request']['runtime']
        require(digest(r._manifest(path,root))==prepared['request']['manifest_sha256'],'pilot_prepared_read_changed')
        if path not in {*chain,fresh_runtime}:
            rows=database(_at(path,root))['rows']['gmail_recovery_steps']
            require(len(rows)==1,'pilot_observed_read_outside_coverage_chain')
    audit=a.history(info)
    require(audit and next(x for x in reversed(audit) if x['kind']=='decision')['request']['decision']=='revoked',
            'pilot_read_authority_must_be_revoked')
    # Each bounded run has its own grant and limit. The latest grant observed the terminal
    # checkpoint: all its requests have responses, and its credential is the send credential.
    grants=[x for x in audit if x['kind']=='decision' and x['request']['decision']=='authorized']
    attempts=[x for x in audit if x['kind']=='attempt']; outcomes={x['attempt_sha256']:x for x in audit if x['kind']=='outcome'}
    require(grants and all(sum(y['authorization_id']==digest(g) for y in attempts)<=min(g['request']['max_requests'],20)
                           for g in grants), 'pilot_acquisition_incomplete')
    final=[outcomes.get(digest(x)) for x in attempts if x['authorization_id']==digest(grants[-1])]
    require(final and all(x is not None and x['response_sha256'] is not None for x in final),'pilot_acquisition_incomplete')
    credentials={x.get('credential_sha256') for x in final}
    require(len(credentials)==1 and None not in credentials,'pilot_credential_identity_unbound')
    runtime_engine=local_readonly_engine('sqlite:///'+str(_at(fresh_runtime,root)))
    try:
        with runtime_engine.connect() as saved:
            poll_ns=terminal_acquisition(r._journal(saved),fresh['checkpoint'])
    finally: runtime_engine.dispose()
    # Preserve every original event and review. The delta's inherited events use
    # their baseline reviews; only new resource versions require a new review.
    # Predecessors' complete runtimes stay in scope: a new recipient needs its own decisions.
    seen=set(); feedback=[]; own=_own_sent(conn); paths=[*value['lineage']['complete'],*chain,fresh_runtime]
    for path in paths:
        feedback += [x for x in _feedback(path,value,own) if x['event']['event_sha256'] not in seen]
        seen.update(digest(x) for x in database(_at(path,root))['rows']['gmail_mailbox_messages'])
    limitations=sorted({x['code'] for path in paths for x in _findings(path,root) if x['category']!='technical'})
    return {'version':1,'context_sha256':digest(value),'mailbox':value['mailbox'],'lead_id':value['lead_id'],
            'recipient':value['recipient'],'campaign':value['campaign'],'contact_sha256':_contact_digest(conn,value),
            'baseline':baseline,'fresh':fresh,'acquisition_head':a._head(audit),'poll_observed_at_ns':poll_ns,
            'credential_sha256':next(iter(credentials)),'token_file':info['provider']['service']['token_file'],
            'interval':{'start':baseline['start'],'end':fresh['checkpoint']},'freshness_policy':POLICY,
            'required_limitations':limitations,'unresolved_feedback':feedback}


def terminal_acquisition(records,checkpoint_id):
    """Conservative checkpoint age: later resource/profile reads cannot reset it."""
    times=[]
    for record in records:
        envelope=record['observation'].get('envelope')
        if not envelope: continue
        payload=envelope['payload']; exchange=payload['exchange']; response=exchange.get('response')
        if (payload['failure'] is None and exchange['request']['method']=='history' and isinstance(response,dict)
                and response.get('historyId')==checkpoint_id and not response.get('nextPageToken')):
            times.append(envelope['observed_at_ns'])
    require(times and all(type(x) is int and x>0 for x in times),'pilot_terminal_acquisition_missing')
    return max(times)


def clearance_scope(path,fresh_runtime,root=ROOT):
    engine=open_context(path,root)
    try:
        with engine.connect() as conn: return _clearance_scope(conn,manifest(conn),fresh_runtime)
    finally: engine.dispose()


def _acceptance(request,scope):
    require(request['accepted_limitations']==scope['required_limitations'],'pilot_residual_limitations_not_explicit')
    reviews=request['residual_feedback']
    require(isinstance(reviews,list) and len(reviews)==len(scope['unresolved_feedback']), 'pilot_feedback_decisions_required')
    for event in scope['unresolved_feedback']:
        matches=[x for x in reviews if x.get('event')==event['event'] and x.get('runtime')==event['runtime']]
        require(len(matches)==1 and not event['direct_contact_match'] and not event['conflicting'],
                'pilot_relevant_or_conflicting_feedback_unresolved')
        decision=matches[0]
        require(set(decision)=={'event','runtime','impact','rationale','evidence','mailbox_risk_accepted'}
                and decision['impact']=='outside_selected_contact' and decision['mailbox_risk_accepted'] is True
                and isinstance(decision['rationale'],str) and decision['rationale'].strip()
                and isinstance(decision['evidence'],list) and event['reference'] in decision['evidence'],
                'pilot_scoped_residual_decision_required')


def record_clearance(path,request,root=ROOT):
    if request.get('decision')!='revoked': r._dry()
    engine=open_context(path,root)
    require(set(request)=={'scope','reviewer','rationale','accepted_limitations','residual_feedback','expires_at','decision','previous_id'},
            'Exact clearance inputs required.')
    require(request['decision'] in {'authorized','revoked'} and all(isinstance(request[k],str) and request[k].strip()
            and len(request[k])<=4000 for k in ['reviewer','rationale']), 'Explicit clearance decision required.')
    try:
        with engine.connect() as conn: value=manifest(conn); _active(value)
        with review_boundary(_at(value['artifact_root'],root_of(value))),local_lock(_at(path,root).parent/'authority.lock',timeout=.5),engine.begin() as conn:
            records=history(value); prior=next((x for x in reversed(records) if x['kind']=='clearance'),None)
            repeated=next((x for x in records if x['kind']=='clearance' and x['request']==request),None)
            if repeated: return {'clearance_id':digest(repeated),'reused':True}
            require(request['previous_id']==(digest(prior) if prior else None),'pilot_clearance_predecessor_changed')
            if request['decision']=='authorized':
                require(type(request['expires_at']) is int and time.time()<request['expires_at']<=time.time()+600,'pilot_clearance_expiry_invalid')
                require(request['scope']==_clearance_scope(conn,value,request['scope']['fresh']['runtime']),'pilot_clearance_scope_changed')
                _acceptance(request,request['scope'])
                require(not contact_stops(conn,value),'pilot_inherited_stop')
            else:
                require(prior and prior['request']['decision']=='authorized' and request['scope']==prior['request']['scope'],
                        'pilot_no_clearance_to_revoke')
            item=append(value,records,'clearance',request)
            if request['decision']=='authorized':
                conn.execute(s.gmail_control.update().values(history_id=request['scope']['fresh']['checkpoint'],
                    last_poll_at=request['scope']['poll_observed_at_ns']//10**9))
            return {'clearance_id':digest(item),'reused':False}
    finally: engine.dispose()


def status(path,root=ROOT):
    engine=open_context(path,root)
    try:
        with engine.connect() as conn:
            value=manifest(conn); row=conn.execute(select(s.gmail_control)).mappings().one()
            entry=contexts(ledger(root_of(value)))[Path(value['database']).parent.name]
            blockers=['pilot_context_closed'] if entry['close'] else []
            try: validate_clearance(conn,value)
            except (ValueError,OSError,KeyError,TypeError) as exc: blockers.append(str(exc) if type(exc) is ValueError else 'pilot_evidence_invalid')
            records=history(value)
            authorization=next((x for x in reversed(records) if x['kind']=='send'),None)
            attempts=_context_attempts(conn,value)
            if not authorization: blockers.append('pilot_send_missing')
            elif not blockers:
                try:
                    from app import gmail_delivery as g
                    auth=conn.execute(select(s.gmail_authorizations).where(s.gmail_authorizations.c.id==authorization['request']['authorization_id'])).mappings().one()
                    request=json.loads(auth['record_json'])
                    message=conn.execute(select(s.outbox).where(s.outbox.c.id==request['outbox_id'])).mappings().one()
                    send_gate(conn,message,auth['id'])
                    g.exact_message(conn,message,auth['revision_id'],request['final_approval_id'],_at(value['artifact_root'],root_of(value)))
                except (ValueError,OSError,KeyError,TypeError): blockers.append('pilot_final_message_or_authority_blocked')
            if any(x['kind']=='execution' for x in records): blockers.append('pilot_invocation_spent')
            blockers.extend(contact_stops(conn,value))
            states={x['id']:x['state'] for x in conn.execute(select(s.attempts)).mappings()}
            return {'database':value['database'],'artifact_root':value['artifact_root'],'enabled':bool(row['enabled']),
                'paused':bool(row['paused']),'blockers':blockers,'historical_reserved_quota':value['historical_reserved_quota'],
                'additional_attempt_limit':1,'additional_attempts_reserved':len(attempts),
                'inherited_attempts':len(value['inherited_attempts']),'purpose':value['purpose'],
                'lifecycle':{'context':Path(value['database']).parent.name,'predecessor':value['predecessor'],
                             'state':'closed' if entry['close'] else 'open',
                             'outcome':entry['close']['outcome'] if entry['close'] else None},
                'attempts':[{'attempt_id':x['attempt_id'],'state':states[x['attempt_id']],'result':x['result']} for x in attempts],
                'ready_for_single_invocation':not blockers,'sendable':False,'policy':POLICY}
    finally: engine.dispose()


def validate_config(config,engine,root):
    expected={'version','purpose','database','artifact_root','sender_email','mailbox_email','recipient_allowlist','campaign',
              'lifetime_limit','window_limit','window_seconds','poll_max_age_seconds','evidence_kind'}
    project=project_root_of(engine.url.database)
    require(set(config)==expected and config['purpose']=='one-contact-commercial-pilot'
            and engine.dialect.name=='sqlite' and stored_path(config['database'],project)==Path(engine.url.database).resolve()
            and stored_path(config['artifact_root'],project)==Path(root).resolve()
            and config['sender_email']==config['mailbox_email']==identity.load().sender_email
            and len(config['recipient_allowlist'])==1 and config['window_limit']==1
            and config['window_seconds']==600 and config['poll_max_age_seconds']==60,'pilot_configuration_invalid')
    wrapped=json.loads((Path(engine.url.database).parent/'pilot.json').read_bytes())
    require(digest(wrapped['record'])==wrapped['sha256'] and digest(config)==wrapped['record']['config_sha256']
            and config['lifetime_limit']==len(wrapped['record']['inherited_attempts'])+1,
            'pilot_configuration_changed')
    return config


def authorize_send(path,request,root=ROOT):
    from app import gmail_delivery as g
    from app.message_review import _locked_slot
    require(set(request)=={'outbox_id','revision_id','revision_sha256','mime_sha256','final_approval_id','clearance_id',
                          'reviewer','notes','expires_at'},'Exact new pilot send authorization required.')
    require(all(isinstance(request[k],str) and request[k].strip() and len(request[k])<=2000 for k in ['reviewer','notes'])
            and type(request['expires_at']) is int and time.time()<request['expires_at']<=time.time()+600,
            'pilot_send_authority_invalid')
    engine=open_context(path,root)
    try:
        with engine.connect() as conn: value=manifest(conn); _active(value)
        artifacts=_at(value['artifact_root'],root_of(value))
        with review_boundary(artifacts),local_lock(_at(path,root).parent/'authority.lock',timeout=.5),engine.begin() as conn:
            row,config=g.control(conn,artifacts)
            clearance=validate_clearance(conn,value)
            require(digest(clearance)==request['clearance_id'],'pilot_send_clearance_changed')
            message=_locked_slot(conn,request['outbox_id'])
            require(message['lead_id']==value['lead_id'] and message['campaign']==value['campaign'] and message['step']==0,
                    'pilot_message_outside_scope')
            records=history(value)
            require(not any(x['kind']=='execution' for x in records),'pilot_invocation_spent')
            old=next((x for x in reversed(records) if x['kind']=='send'),None)
            require(old is None,'pilot_send_scope_already_issued')
            view,data=g.exact_message(conn,message,request['revision_id'],request['final_approval_id'],artifacts)
            import hashlib
            require(view['revision_sha256']==request['revision_sha256'] and hashlib.sha256(data).hexdigest()==request['mime_sha256'],
                    'pilot_message_changed')
            g.recipients(data,config)
            require(not conn.execute(select(s.attempts.c.id).where(s.attempts.c.outbox_id==message['id'])).first(),
                    'pilot_existing_attempt_not_reusable')
            identity=str(uuid.uuid4())
            record={**request,'decision':'authorized','previous_id':None,'id':identity,'purpose':'one-contact-commercial-pilot',
                    'config_sha256':row['config_sha256'],'previous_sha256':None,'created_at':int(time.time())}
            require(not g.authorization_history(conn,request['revision_id']),'pilot_old_authority_not_reusable')
            conn.execute(s.gmail_authorizations.insert().values(id=identity,revision_id=request['revision_id'],sequence=1,
                request_key=digest(request),decision='authorized',record_json=_json(record),record_sha256=digest(record),created_at=int(time.time())))
            append(value,records,'send',{'authorization_id':identity,'authorization_sha256':digest(record),'decision':'authorized'})
            return {'authorization_id':identity,'expires_at':request['expires_at']}
    finally: engine.dispose()


def revoke_send(path,authorization_id,reviewer,notes,root=ROOT):
    require(isinstance(reviewer,str) and reviewer.strip() and isinstance(notes,str) and notes.strip(),'Explicit revocation required.')
    engine=open_context(path,root)
    try:
        with engine.connect() as conn: value=manifest(conn)
        with review_boundary(_at(value['artifact_root'],root_of(value))),local_lock(_at(path,root).parent/'authority.lock',timeout=.5):
            records=history(value); previous=next(x for x in reversed(records) if x['kind']=='send')
            require(previous['request']['authorization_id']==authorization_id,'pilot_authority_mismatch')
            if previous['request']['decision']=='revoked': return {'revoked':True,'reused':True}
            append(value,records,'send',{**previous['request'],'decision':'revoked','reviewer':reviewer,'notes':notes})
            return {'revoked':True,'reused':False}
    finally: engine.dispose()


def send_gate(conn,message,auth_id,pending=None):
    value=manifest(conn); _active(value); clearance=validate_clearance(conn,value); records=history(value)
    latest=next((x for x in reversed(records) if x['kind']=='send'),None)
    require(latest and latest['request']['decision']=='authorized' and latest['request']['authorization_id']==auth_id,
            'pilot_send_missing_or_revoked')
    auth=conn.execute(select(s.gmail_authorizations).where(s.gmail_authorizations.c.id==auth_id)).mappings().one()
    request=json.loads(auth['record_json'])
    require(digest(request)==auth['record_sha256']==latest['request']['authorization_sha256'] and
            request['purpose']=='one-contact-commercial-pilot' and request['clearance_id']==digest(clearance) and
            request['outbox_id']==message['id'] and request['created_at']<=time.time()<request['expires_at'],
            'pilot_send_expired_or_changed')
    require(message['lead_id']==value['lead_id'] and message['campaign']==value['campaign'] and message['step']==0,
            'pilot_message_outside_scope')
    scope=clearance['request']['scope']; poll=scope['poll_observed_at_ns']/1e9
    require(0<=time.time()-poll<=60,'pilot_poll_stale_or_clock_regressed')
    row=conn.execute(select(s.gmail_control)).mappings().one()
    require(row['last_poll_at']==int(poll) and row['history_id']==scope['fresh']['checkpoint'],'pilot_poll_binding_changed')
    require(not contact_stops(conn,value),'pilot_inherited_stop')
    unresolved=select(s.attempts.c.id).where(s.attempts.c.state.in_(['pending','unknown']))
    if pending: unresolved=unresolved.where(s.attempts.c.id!=pending)
    require(not conn.execute(unresolved).first(),'pilot_uncertain_attempt')
    require(not row['review_hold'],'pilot_mailbox_review_hold')
    return request,scope


def _context_attempts(conn,value):
    """Attempts reserved by this context; inherited history stays counted but separate."""
    inherited=set(value['inherited_attempts'])
    return [dict(x) for x in conn.execute(select(s.gmail_attempts)).mappings() if x['attempt_id'] not in inherited]


def reservation_gate(conn,message):
    value=manifest(conn); records=history(value)
    latest=next((x for x in reversed(records) if x['kind']=='send'),None)
    require(latest is not None,'pilot_send_missing')
    send_gate(conn,message,latest['request']['authorization_id'])
    execution=next((x for x in records if x['kind']=='execution'),None)
    require(execution is not None and execution['request']['authorization_id']==latest['request']['authorization_id'],
            'pilot_explicit_execution_required')
    require(not conn.execute(select(s.attempts.c.id).where(s.attempts.c.outbox_id==message['id'])).first()
            and not _context_attempts(conn,value), 'pilot_attempt_budget_spent')


from app.gmail_transport import GmailRESTService, PinnedGoogleConnection


class PilotService(GmailRESTService):
    """Exactly one POST using the credential already identity-checked by the read.

    getProfile is a bound receipt lookup, not an unbudgeted hidden GET. The
    credential bytes used for POST must match those used in guarded acquisition.
    """
    def __init__(self,value,scope,authorization_id,request_id,connection_factory):
        self.value,self.scope,self.authorization_id,self.request_id=value,scope,authorization_id,request_id
        self.used=False
        super().__init__(_at(scope['token_file'],root_of(value)),enabled=True,connection_factory=connection_factory)
        self.expected_credential_sha256=scope['credential_sha256']

    def guard(self):
        required='dry-run' if self.value['namespace']=='mocked-api' else 'gmail-pilot'
        require(os.getenv('SEND_MODE','dry-run')==required and self.enabled,'pilot_execution_mode_invalid')
        require((self._connection_factory is PinnedGoogleConnection)==(self.value['namespace']=='gmail-controlled-test'),
                'pilot_transport_origin_mismatch')

    def _execute(self,collection,method,params):
        self.guard()
        if collection is None and method=='getProfile' and params=={'userId':'me'}:
            return {'emailAddress':self.value['mailbox'],'historyId':self.scope['fresh']['checkpoint']}
        require((collection,method)==('messages','send') and not self.used,'pilot_single_submission_only')
        root=root_of(self.value)
        engine=open_context(_at(self.value['database'],root),root)
        try:
            with engine.connect() as conn:
                meta=conn.execute(select(s.gmail_attempts).where(s.gmail_attempts.c.request_id==self.request_id)).mappings().one()
                attempt=conn.execute(select(s.attempts).where(s.attempts.c.id==meta['attempt_id'])).mappings().one()
                message=conn.execute(select(s.outbox).where(s.outbox.c.id==attempt['outbox_id'])).mappings().one()
                require(meta['started_at'] is not None and attempt['state']=='pending','pilot_submission_not_reserved')
                execution=next(x for x in history(self.value) if x['kind']=='execution')
                require(execution['request']=={'authorization_id':self.authorization_id,'request_id':self.request_id},
                        'pilot_execution_binding_changed')
                _,scope=send_gate(conn,message,self.authorization_id,meta['attempt_id'])
                require(scope==self.scope,'pilot_submission_scope_changed')
                from app.gmail_delivery import attempt_snapshot, exact_message
                import base64
                _,data=attempt_snapshot(meta)
                authorized=json.loads(conn.execute(select(s.gmail_authorizations.c.record_json).where(
                    s.gmail_authorizations.c.id==self.authorization_id)).scalar_one())
                _,current=exact_message(conn,message,meta['revision_id'],authorized['final_approval_id'],
                                        _at(self.value['artifact_root'],root),meta['attempt_id'])
                require(current==data,'pilot_final_content_changed')
                require(params=={'userId':'me','body':{'raw':base64.urlsafe_b64encode(data).decode('ascii')}},
                        'pilot_submission_bytes_changed')
            # Durable exclusive claim also survives a restored operational DB.
            with (_at(self.value['database'],root).parent/'submission.claim').open('xb') as handle:
                handle.write(digest({'request_id':self.request_id,'scope':self.scope}).encode()); handle.flush(); os.fsync(handle.fileno())
            self.used=True
            return self._perform(collection,method,params)
        finally: engine.dispose()


def execute(path, authorization_id, request_id, *, execute_once=False,root=ROOT,connection_factory=None):
    from app import gmail_delivery as g
    from app.gmail_api import GmailAPI
    require(execute_once is True,'Explicit one-attempt execution required.')
    uuid.UUID(request_id)
    engine=open_context(path,root)
    try:
        with engine.connect() as conn: value=manifest(conn); _active(value)
        artifacts=_at(value['artifact_root'],root_of(value))
        with local_lock(_at(path,root).parent/'invocation.lock',timeout=.5):
            with review_boundary(artifacts),local_lock(_at(path,root).parent/'authority.lock',timeout=.5),engine.begin() as conn:
                records=history(value)
                require(not any(x['kind']=='execution' for x in records) and not (Path(path).parent/'submission.claim').exists(),
                        'pilot_invocation_spent')
                auth=conn.execute(select(s.gmail_authorizations).where(s.gmail_authorizations.c.id==authorization_id)).mappings().one_or_none()
                require(auth is not None,'pilot_send_missing')
                record=json.loads(auth['record_json'])
                message=conn.execute(select(s.outbox).where(s.outbox.c.id==record['outbox_id'])).mappings().one()
                _,scope=send_gate(conn,message,authorization_id)
                service=PilotService(value,scope,authorization_id,request_id,connection_factory or PinnedGoogleConnection)
                service.guard()
                append(value,records,'execution',{'authorization_id':authorization_id,'request_id':request_id})
                conn.execute(s.gmail_control.update().values(enabled=1,paused=0))
            try:
                return g.dispatch(engine,message['id'],authorization_id,request_id,GmailAPI(service,enabled=True),artifacts)
            finally:
                stop(path,'Execution boundary','One invocation completed or interrupted; no retry.',root)
    finally: engine.dispose()


def _checkpoint_chain(info,value):
    """Explicit bounded succession; no pending-state transplant or implicit poll."""
    chain=[]; seen={info['runtime']}; root=root_of(value)
    while True:
        prior=info['owner'].get('checkpoint')
        require(prior and prior['runtime'] not in seen and len(chain)<20,'pilot_freshness_checkpoint_mismatch')
        require(prior==checkpoint(prior['runtime'],root),'pilot_checkpoint_changed')
        seen.add(prior['runtime']); chain.append(prior['runtime'])
        if prior==value['baseline']: return list(reversed(chain))
        require(any(x['kind']=='read_prepared' and x['request']['runtime']==prior['runtime'] for x in history(value)),
                'pilot_checkpoint_outside_context')
        info=r._manifest(prior['runtime'],root)


def prepare_read(path, token_file, run_id, root=ROOT, *, checkpoint_from=None):
    from app import mailbox_access as a
    engine=open_context(path,root)
    try:
        with engine.connect() as conn: value=manifest(conn); _active(value)
    finally: engine.dispose()
    # The approved baseline's terminal checkpoint is imported, never its authority.
    base=checkpoint(checkpoint_from or value['baseline']['runtime'],root)
    if checkpoint_from is None: require(base==value['baseline'],'pilot_baseline_changed')
    else:
        info=r._manifest(checkpoint_from,Path(root))
        _checkpoint_chain(info,value)
        require(any(x['kind']=='read_prepared' and x['request']['runtime']==base['runtime'] for x in history(value)),
                'pilot_checkpoint_outside_context')
    result=a.create(value['workspace'],base['source'],value['mailbox'],token_file,run_id,root,
                    checkpoint_from=base['runtime'])
    with local_lock(_at(path,root).parent/'authority.lock',timeout=.5):
        records=history(value)
        append(value,records,'read_prepared',{'runtime':result['runtime'],
                'manifest_sha256':digest(r._manifest(result['runtime'],Path(root).resolve()))})
    return result


def stop(path,reviewer,notes,root=ROOT):
    """Safety tightening only, including after an interrupted process."""
    require(isinstance(reviewer,str) and reviewer.strip() and isinstance(notes,str) and notes.strip(),'Explicit stop attribution required.')
    engine=open_context(path,root)
    try:
        with engine.connect() as conn: value=manifest(conn)
        if contexts(ledger(root_of(value)))[Path(value['database']).parent.name]['close']:
            return {'enabled':False,'paused':True,'authority_revoked':True,'closed':True}
        with engine.begin() as conn:
            value=manifest(conn)
            conn.execute(s.gmail_control.update().values(enabled=0,paused=1))
        records=history(value)
        send=next((x for x in reversed(records) if x['kind']=='send'),None)
        if send: revoke_send(path,send['request']['authorization_id'],reviewer,notes,root)
        clearance=next((x for x in reversed(history(value)) if x['kind']=='clearance'),None)
        if clearance and clearance['request']['decision']=='authorized':
            record_clearance(path,{**clearance['request'],'decision':'revoked','previous_id':digest(clearance),
                                   'reviewer':reviewer,'rationale':notes},root)
        return {'enabled':False,'paused':True,'authority_revoked':True}
    finally: engine.dispose()


def read_once(path,runtime,authorization_id,*,execute_read_only=False,root=ROOT,connection_factory=None):
    from app import mailbox_access as a
    from app.gmail_transport import PinnedGoogleConnection
    require(execute_read_only is True,'Explicit read-only execution required.')
    engine=open_context(path,root)
    try:
        with engine.connect() as conn: value=manifest(conn); _active(value)
    finally: engine.dispose()
    runtime=rel(runtime,Path(root).resolve())
    info=r._manifest(runtime,Path(root).resolve())
    _checkpoint_chain(info,value)
    with local_lock(_at(path,root).parent/'authority.lock',timeout=.5):
        records=history(value)
        require(any(x['kind']=='read_prepared' and x['request']=={'runtime':runtime,'manifest_sha256':digest(info)} for x in records),
                'pilot_read_not_prepared')
        # A spent invocation is final unless its runtime is still incomplete: then a new,
        # separately bounded grant continues the same durable progress.
        require(not any(x['kind']=='read_invocation' and x['request']['runtime']==runtime for x in records)
                or _read_state(runtime,root)['state']=='incomplete', 'pilot_read_invocation_spent')
        audit=a.history(info)
        grant=a._grant(info,audit,authorization_id,'profile')
        decision=next(x for x in audit if x['kind']=='decision' and digest(x)==authorization_id)
        request=decision['request']
        require(request['operations']==sorted(a.OPERATIONS) and 1<=request['max_requests']<=20 and
                0<request['expires_at']-time.time()<=600 and request['expires_at']-decision['at_ns']/1e9<=600,
                'pilot_read_bounds_exceeded')
        append(value,records,'read_invocation',{'runtime':runtime,'authorization_id':authorization_id})
    try:
        result=a.resume(runtime,authorization_id,execute_read_only=True,max_steps=20,root=root,
                        connection_factory=connection_factory or PinnedGoogleConnection)
    except ValueError as exc:
        # The per-run budget ended between intents; progress is durable and resumable.
        if str(exc)!='read_request_budget_exhausted': raise
        result=None
    finally:
        audit=a.history(info)
        latest=next(x for x in reversed(audit) if x['kind']=='decision')
        if latest['request']['decision']=='authorized':
            a.authorize(runtime,{**latest['request'],'decision':'revoked','previous_id':digest(latest)},root)
    c.assess(runtime,root)
    return result if result is not None else r.status(runtime,root)


def prepare(path,action,request,root=ROOT):
    """Existing local preparation commands with an explicit operational DB/root."""
    r._dry(); engine=open_context(path,root)
    try:
        with engine.connect() as conn: value=manifest(conn); _active(value)
        artifacts=_at(value['artifact_root'],root_of(value))
        if action=='eligibility':
            from app.policy import record_eligibility
            require(request.get('email')==value['recipient'],'pilot_contact_outside_scope')
            record_eligibility(engine,**request)
            return {'recorded':'eligibility','sending_enabled':False}
        if action=='draft-import':
            from app.concepts import REQUESTED_TEMPLATE
            from app.draft_import import import_draft
            require(set(request)=={'draft','previous'} and isinstance(request['draft'],dict),'Exact draft import inputs required.')
            spec=request['draft'].get('source_spec')
            require(isinstance(spec,dict) and spec.get('lead_id')==value['lead_id'],'pilot_contact_outside_scope')
            requested=value.get('recipient_origin')=='requested'
            # Requested copy cites exactly the request recorded at handoff; a source
            # prospect keeps its website evidence. Neither invents an affiliation.
            require((spec.get('template')==REQUESTED_TEMPLATE)==requested and (not requested or
                    spec.get('request')=={'statement':value['spec']['requested_recipient']['evidence']}),
                    'pilot_requested_evidence_mismatch')
            result=import_draft(engine,request['draft'],root=artifacts,previous=request['previous'])
            return {k:result[k] for k in ['package_id','manifest_sha256','review_state']}
        if action=='package-review':
            from app.concepts import record_review, verify_package
            info,_=verify_package(request['package_id'],artifacts)
            require(info['lead']['id']==value['lead_id'],'pilot_contact_outside_scope')
            result=record_review(**request,root=artifacts)
            return {'package_id':request['package_id'],'review_id':result['reviews'][-1]['review_id']}
        if action=='materialize':
            from app.materialization import materialize_email, export_draft
            result=materialize_email(engine,**request,campaign=value['campaign'],step=0,root=artifacts)
            if result.get('outbox_id'): result['private_export']=str(export_draft(engine,result['outbox_id'],artifacts))
            return result
        if action=='final-review':
            from app.message_review import record_final_review
            result=record_final_review(engine,**request,root=artifacts)
            return {k:result[k] for k in ['outbox_id','revision_id','revision_sha256','final_message_sha256','review_record','final_approval_usable']}
        if action=='stop':
            from app.gmail_stops import record_stop
            return record_stop(engine,request,artifacts)
        raise ValueError('pilot_unknown_preparation_action')
    finally: engine.dispose()


def final_plan(path,message,reviewer,notes,expires_at,residual_feedback,root=ROOT):
    """Draft an exact plan for operator inspection BEFORE acquiring fresh evidence."""
    engine=open_context(path,root)
    try:
        with engine.connect() as conn: value=manifest(conn)
    finally: engine.dispose()
    inputs=review_inputs(path,root)
    return {'version':1,'approved':False,'context_sha256':digest(value),'baseline':value['baseline'],
            'message':message,'reviewer':reviewer,'notes':notes,'expires_at':expires_at,
            'freshness_policy':POLICY,'accepted_limitations':inputs['expected_limitations_if_no_new_feedback'],
            'residual_feedback':residual_feedback,
            'clearance_previous_id':None,'request_id':str(uuid.uuid4())}


def review_inputs(path,root=ROOT):
    engine=open_context(path,root)
    try:
        with engine.connect() as conn:
            value=manifest(conn); own=_own_sent(conn)
            paths=[*value['lineage']['complete'],value['baseline']['runtime']]
            seen=set(); unresolved=[]
            for runtime in paths:
                unresolved += [x for x in _feedback(runtime,value,own) if x['event']['event_sha256'] not in seen]
                seen.update(digest(x) for x in database(_at(runtime,root_of(value)))['rows']['gmail_mailbox_messages'])
    finally: engine.dispose()
    codes={x['code'] for runtime in paths for x in _findings(runtime,Path(root)) if x['category']!='technical'}
    if any(x['classification']=='ambiguous' for runtime in paths
           for x in database(_at(runtime,root_of(value)))['rows']['gmail_mailbox_messages']):
        codes.add('retained_ambiguous_feedback')
    return {'context_sha256':digest(value),'baseline':value['baseline'],'recipient':value['recipient'],
            'campaign':value['campaign'],'unresolved_feedback':unresolved,
            'expected_limitations_if_no_new_feedback':sorted(codes),'freshness_policy':POLICY,'applied':False}


def finalize(path,runtime,plan,*,execute_once=False,root=ROOT,connection_factory=None):
    """Bind an explicit pre-reviewed plan, then invoke the existing sender once.

    No new signal is auto-dismissed. A changed residual set stops for review.
    The approval's absolute expiry is used verbatim, never extended here.
    """
    require(execute_once is True and plan.get('approved') is True,'pilot_explicit_approved_plan_required')
    require(set(plan)=={'version','approved','context_sha256','baseline','message','reviewer','notes','expires_at',
                       'freshness_policy','accepted_limitations','residual_feedback','clearance_previous_id','request_id'}
            and plan['version']==1 and plan['freshness_policy']==POLICY,'pilot_plan_invalid')
    r._dry()
    scope=clearance_scope(path,runtime,root)
    require(scope['context_sha256']==plan['context_sha256'] and scope['baseline']==plan['baseline'],'pilot_plan_changed')
    request=dict(scope=scope,reviewer=plan['reviewer'],rationale=plan['notes'],expires_at=plan['expires_at'],
                 accepted_limitations=plan['accepted_limitations'],residual_feedback=plan['residual_feedback'],
                 decision='authorized',previous_id=plan['clearance_previous_id'])
    clearance=record_clearance(path,request,root)
    authority=authorize_send(path,{**plan['message'],'clearance_id':clearance['clearance_id'],'reviewer':plan['reviewer'],
                 'notes':plan['notes'],'expires_at':plan['expires_at']},root)
    old=os.environ.get('SEND_MODE')
    try:
        os.environ['SEND_MODE']='dry-run' if scope['fresh']['namespace']=='mocked-api' else 'gmail-pilot'
        return execute(path,authority['authorization_id'],plan['request_id'],execute_once=True,root=root,connection_factory=connection_factory)
    finally:
        if old is None: os.environ.pop('SEND_MODE',None)
        else: os.environ['SEND_MODE']=old


APPROVAL_MESSAGE = {'to','from','reply_to','subject','body_text','signature_sha256'}


def _approvals(root):
    return e._destination(Path(root)/'output/pilots/approvals', Path(root))


def approval(identity, root=ROOT):
    require(isinstance(identity,str) and re.fullmatch('[0-9a-f]{64}',identity), 'pilot_approval_id_invalid')
    path=e._destination(_approvals(root)/f'{identity}.json',Path(root))
    require(path.is_file(), 'pilot_approval_missing')
    record=json.loads(path.read_bytes())
    require(digest(record)==identity, 'pilot_approval_tampered')
    return record


def approve_messages(request, root=ROOT):
    """Record an explicit, bounded set of exact messages approved in advance.

    Content approval only. Recipient consent/eligibility, clearance and the
    execute-once send decision remain separate records and checks.
    """
    from app.materialization import _header
    from app.normalize import email_address
    root=Path(root).resolve()
    require(isinstance(request,dict) and set(request)=={'version','reviewer','statement','expires_at','messages'}
            and request['version']==1, 'Exact advance approval inputs required.')
    require(all(isinstance(request[k],str) and request[k].strip() and len(request[k])<=2000 for k in ['reviewer','statement']),
            'pilot_approval_attribution_required')
    require(type(request['expires_at']) is int and time.time()<request['expires_at']<=time.time()+90*86400,
            'pilot_approval_expiry_invalid')
    messages=request['messages']
    require(isinstance(messages,list) and 1<=len(messages)<=10, 'pilot_approval_bounded_set_required')
    for item in messages:
        require(isinstance(item,dict) and set(item)==APPROVAL_MESSAGE, 'Exact approved message fields required.')
        require(isinstance(item['to'],str) and email_address(item['to'])[1]==item['to'] and item['from']==identity.load().sender_email
                and item['reply_to'] in {None,identity.load().sender_email}, 'pilot_approval_identity_invalid')
        _header(item['subject'],180)
        require(isinstance(item['body_text'],str) and item['body_text'].strip() and len(item['body_text'])<=20000,
                'pilot_approval_body_invalid')
        require(item['signature_sha256'] is None or isinstance(item['signature_sha256'],str)
                and re.fullmatch('[0-9a-f]{64}',item['signature_sha256']), 'pilot_approval_signature_invalid')
    require(len({digest(x) for x in messages})==len(messages), 'pilot_approval_duplicate_message')
    approval_id=digest(request); folder=_approvals(root); folder.mkdir(parents=True,exist_ok=True)
    path=folder/f'{approval_id}.json'
    if path.exists():
        require(approval(approval_id,root)==request, 'pilot_approval_conflict')
        return {'approval_id':approval_id,'reused':True}
    write_json(path,request)
    return {'approval_id':approval_id,'reused':False}


def _substance(message):
    """Recipient-visible content. Generated Message-ID, Date, MIME boundaries and the
    HTML rendered from this exact text and signature are not substantive."""
    from app.normalize import email_address
    signature=message.get('signature')
    return {'to':email_address(message['to'])[1],'from':message['from'],'reply_to':message.get('reply_to'),
            'subject':message['subject'],'body_text':message['body_text'],
            'signature_sha256':signature['sha256'] if signature else None}


def _signature(config, artifacts, root):
    """Copy the configured signature into this context only after verifying its pinned hash."""
    from app.signature import load_signature
    target=Path(artifacts)/config['path']
    if not target.exists():
        load_signature(config,root)
        e._copy(e._destination(Path(root)/config['path'],Path(root)),target,config['sha256'])
    load_signature(config,artifacts)


def start(inputs, run_id, root=ROOT):
    """Prepare one context offline: handoff, consent record, content and exact preview.

    Each step keeps its own audit record. An advance approval becomes the package and
    final reviews only when the materialized message matches it exactly.
    """
    from app import concepts as cc
    from app.message_review import load_revisions, revision_view
    r._dry(); root=Path(root).resolve()
    common={'version','recipient','campaign','reviewer','evidence','target_countries','eligibility','message','sender','approval'}
    require(isinstance(inputs,dict) and set(inputs) in (common|{'workspace','source','baseline'},common|{'predecessor'})
            and inputs['version']==1, 'Exact pilot start inputs required.')
    recipient,message,sender,binding=inputs['recipient'],inputs['message'],inputs['sender'],inputs['approval']
    require(isinstance(recipient,dict) and len(recipient)==1 and set(recipient)<={'lead_id','requested'},
            'pilot_recipient_selection_invalid')
    requested='requested' in recipient
    require(isinstance(message,dict) and set(message)==({'subject','body_text'} if requested else {'package_id'}),
            'pilot_message_inputs_invalid')
    require(isinstance(inputs['eligibility'],dict) and set(inputs['eligibility'])=={'reason','evidence'},
            'pilot_eligibility_inputs_invalid')
    require(isinstance(sender,dict) and (not requested or 'signature' in sender), 'pilot_sender_signature_required')
    spec={k:inputs[k] for k in ['workspace','source','baseline','predecessor','campaign','reviewer','evidence','target_countries']
          if k in inputs}
    spec.update(version=1,**({'requested_recipient':recipient['requested']} if requested else {'lead_id':recipient['lead_id']}))
    path=_at(create(spec,run_id,root,approval=binding)['database'],root)
    engine=open_context(path,root)
    try:
        with engine.connect() as conn:
            value=manifest(conn)
            lead=dict(conn.execute(select(s.leads).where(s.leads.c.id==value['lead_id'])).mappings().one())
    finally: engine.dispose()
    artifacts=_at(value['artifact_root'],root)
    if 'signature' in sender: _signature(sender['signature'],artifacts,root)
    prepare(path,'eligibility',{'email':value['recipient'],'decision':'eligible','reason':inputs['eligibility']['reason'],
            'evidence':inputs['eligibility']['evidence'],'reviewer':inputs['reviewer']},root)
    if requested:
        from app.concepts import REQUESTED_TEMPLATE
        draft={'version':1,'signature':sender['signature'],
               'source_spec':{'version':3,'template':REQUESTED_TEMPLATE,'lead_id':lead['id'],'lead_revision':lead['revision'],
                   'source_review':{'reviewer':inputs['reviewer'][:120],
                                    'limitations':['No company research or website evidence; recipient-requested test only.']},
                   'request':{'statement':value['spec']['requested_recipient']['evidence']}},
               'email':{'from':identity.load().sender_email,'subject':message['subject'],'body_text':message['body_text']}}
        package_id=prepare(path,'draft-import',{'draft':draft,'previous':None},root)['package_id']
    else: package_id=message['package_id']
    info,manifest_sha=cc.verify_package(package_id,artifacts)
    require(info['lead']['id']==value['lead_id'], 'pilot_contact_outside_scope')
    preview=json.loads((artifacts/'output/concepts'/package_id/'email-preview.json').read_bytes())
    result={'context':run_id,'database':path,'package_id':package_id,'final_approval':False,'mismatched':[],
            'preview':None,'decisions_required':[]}
    if binding is None:
        # Without advance approval the existing package-review/final-review commands apply.
        result['decisions_required']=['package_review','final_review']
        return {**result,'status':status(path,root)}
    approved=approval(binding['id'],root); item=approved['messages'][binding['item']]
    note=f"Advance approval {binding['id'][:16]} item {binding['item']}"
    if preview['subject']!=item['subject'] or not item['body_text'].startswith(preview['body_text'].rstrip('\n')):
        result['mismatched']=[k for k in ['subject','body_text'] if (preview['subject']!=item['subject'] if k=='subject'
                              else not item['body_text'].startswith(preview['body_text'].rstrip('\n')))]
        result['decisions_required']=['content_outside_advance_approval']
        return {**result,'status':status(path,root)}
    review=prepare(path,'package-review',{'package_id':package_id,'decision':'approved','reviewer':approved['reviewer'][:120],
                   'notes':note+': package subject and text match the approved message.','manifest_sha256':manifest_sha},root)
    made=prepare(path,'materialize',{'package_id':package_id,'approval_id':review['review_id'],'config':sender},root)
    if not made.get('outbox_id'):
        result['decisions_required']=['materialization_blocked: '+', '.join(made.get('readiness',{}).get('local_blockers',[]))]
        return {**result,'status':status(path,root)}
    engine=open_context(path,root)
    try:
        with engine.connect() as conn:
            outbox=conn.execute(select(s.outbox).where(s.outbox.c.id==made['outbox_id'])).mappings().one()
            materialized=load_revisions(conn,outbox,artifacts)[-1]['message']
        view=revision_view(engine,made['outbox_id'],root=artifacts)
    finally: engine.dispose()
    actual=_substance(materialized)
    result['mismatched']=[k for k in sorted(APPROVAL_MESSAGE) if actual[k]!=item[k]]
    if materialized.get('image_mode')!='text_only' or materialized.get('assets'): result['mismatched'].append('images')
    eml=next(Path(made['private_export']).glob('*.eml'),None) if made.get('private_export') else None
    result['preview']={'eml':str(eml) if eml else None,'subject':materialized['subject'],'body_text':materialized['body_text']}
    if result['mismatched']:
        result['decisions_required']=['content_outside_advance_approval']
        return {**result,'status':status(path,root)}
    final=prepare(path,'final-review',{'outbox_id':view['outbox_id'],'revision_id':view['revision_id'],
        'message_sha256':view['final_message_sha256'],'revision_sha256':view['revision_sha256'],'decision':'approved',
        'reviewer':approved['reviewer'][:255],'previous_review_id':None,
        'notes':note+': recipient, sender, subject, body, footer and signature matched exactly; generated MIME metadata excluded.'},root)
    require(final['final_approval_usable'], 'pilot_final_approval_unusable')
    with local_lock(_at(path,root).parent/'authority.lock',timeout=.5):
        append(value,history(value),'prepared',{'outbox_id':final['outbox_id'],'revision_id':final['revision_id'],
               'revision_sha256':final['revision_sha256'],'mime_sha256':final['final_message_sha256'],
               'final_approval_id':final['review_record']['id'],'approval':binding})
    inputs_needed=review_inputs(path,root)['unresolved_feedback']
    result.update(final_approval=True,status=status(path,root),
        residual_template=[{'event':x['event'],'runtime':x['runtime'],'impact':'outside_selected_contact','rationale':'',
                            'evidence':[x['reference']],'mailbox_risk_accepted':False}
                           for x in inputs_needed if not x['direct_contact_match'] and not x['conflicting']],
        blocking_feedback=[x['reference'] for x in inputs_needed if x['direct_contact_match'] or x['conflicting']])
    return result


def _same_event(decision, event):
    return isinstance(decision,dict) and decision.get('event')==event['event'] and decision.get('runtime')==event['runtime']


# Approved, recipient-scoped dispositions for routine provider notifications.
SECURITY_SENDERS = {'accounts.google.com'}
SECURITY_SUBJECT = re.compile(r'security|sign[- ]?in|password|verif|suspicious|access|2-step|recovery', re.I)


def _rules_folder(root):
    return e._destination(Path(root)/'output/pilots/rules', Path(root))


def approve_rules(request, root=ROOT):
    """Record operator-approved notification rules, scoped to one recipient.

    A rule matches only an authenticated (DKIM pass, exact domain) inbox notification
    from that exact sender domain with no reply headers, not to/from the recipient.
    Security senders and security-like subjects never match; they always need a decision.
    """
    from app.normalize import email_address
    root=Path(root).resolve()
    require(isinstance(request,dict) and set(request)=={'version','reviewer','statement','expires_at','recipient','rules'}
            and request['version']==1, 'Exact rule approval inputs required.')
    require(all(isinstance(request[k],str) and request[k].strip() and len(request[k])<=2000 for k in ['reviewer','statement']),
            'pilot_rule_attribution_required')
    require(type(request['expires_at']) is int and time.time()<request['expires_at']<=time.time()+90*86400,
            'pilot_rule_expiry_invalid')
    require(isinstance(request['recipient'],str) and email_address(request['recipient'])[1]==request['recipient'],
            'pilot_rule_recipient_invalid')
    rules=request['rules']
    require(isinstance(rules,list) and 1<=len(rules)<=10, 'pilot_rule_bounded_set_required')
    for rule in rules:
        require(isinstance(rule,dict) and set(rule)=={'name','sender_domain'} and isinstance(rule['name'],str)
                and rule['name'].strip() and isinstance(rule['sender_domain'],str)
                and re.fullmatch(r'[a-z0-9-]+(\.[a-z0-9-]+)+',rule['sender_domain']), 'Exact rule fields required.')
        require(rule['sender_domain'] not in SECURITY_SENDERS|{identity.load().domain,request['recipient'].rsplit('@',1)[-1]},
                'pilot_rule_domain_not_permitted')
    rule_set_id=digest(request); folder=_rules_folder(root); folder.mkdir(parents=True,exist_ok=True)
    path=folder/f'{rule_set_id}.json'
    if path.exists(): return {'rule_set_id':rule_set_id,'reused':True}
    write_json(path,request)
    return {'rule_set_id':rule_set_id,'reused':False}


def _rule_sets(recipient, root):
    folder=_rules_folder(root); found=[]
    if not folder.exists(): return found
    for path in sorted(folder.glob('*.json')):
        record=json.loads(e._destination(path,Path(root)).read_bytes())
        require(digest(record)==path.stem, 'pilot_rule_set_tampered')
        if record['recipient']==recipient and time.time()<record['expires_at']: found.append((path.stem,record))
    return found


def _rule_decision(event, rule_sets, root):
    """Apply an approved rule only when every recorded condition holds."""
    from email.utils import getaddresses
    from app.gmail_mailbox import raw_message
    if event['direct_contact_match'] or event['conflicting'] or not rule_sets: return None
    row=next(x for x in database(_at(event['runtime'],root))['rows']['gmail_mailbox_messages'] if x['id']==event['event']['event_id'])
    resource=json.loads(row['resource_json']); labels=resource.get('labelIds',[])
    _,message=raw_message(resource)
    senders=[a.lower() for _,a in getaddresses(message.get_all('From',[]))]
    if len(senders)!=1 or 'SENT' in labels or 'INBOX' not in labels or message.get('In-Reply-To') or message.get('References'):
        return None
    domain=senders[0].rsplit('@',1)[-1]
    if domain in SECURITY_SENDERS or SECURITY_SUBJECT.search(str(message.get('Subject',''))): return None
    signed={x.lower() for value in message.get_all('Authentication-Results',[])
            for x in re.findall(r'dkim=pass[^;]*?header\.[di]=@?([A-Za-z0-9.-]+)',str(value))}
    for identity,record in rule_sets:
        rule=next((x for x in record['rules'] if x['sender_domain']==domain),None)
        if rule and domain in signed:
            return {'event':event['event'],'runtime':event['runtime'],'impact':'outside_selected_contact',
                    'rationale':f"Approved rule {identity[:16]} '{rule['name']}': DKIM-authenticated {domain} inbox "
                                'notification without reply headers, not to or from the recipient.',
                    'evidence':[event['reference']],'mailbox_risk_accepted':True}
    return None


def _decision_valid(decision, event):
    return (_same_event(decision,event) and set(decision)=={'event','runtime','impact','rationale','evidence','mailbox_risk_accepted'}
            and decision['impact']=='outside_selected_contact' and decision['mailbox_risk_accepted'] is True
            and isinstance(decision['rationale'],str) and decision['rationale'].strip() and len(decision['rationale'])<=4000
            and isinstance(decision['evidence'],list) and event['reference'] in decision['evidence']
            and not event['direct_contact_match'] and not event['conflicting'])


def _known_unresolved(path, root):
    """Unresolved events across inherited, baseline and this context's completed reads."""
    engine=open_context(path,root)
    try:
        with engine.connect() as conn:
            value=manifest(conn); own=_own_sent(conn)
            paths=[*value['lineage']['complete'],value['baseline']['runtime']]
            for item in history(value):
                runtime=item['request']['runtime'] if item['kind']=='read_invocation' else None
                if runtime is None or runtime in paths: continue
                try: checkpoint(runtime,root); paths.append(runtime)
                except (ValueError,OSError,KeyError,TypeError): pass
            seen=set(); unresolved=[]
            for runtime in paths:
                unresolved += [x for x in _feedback(runtime,value,own) if x['event']['event_sha256'] not in seen]
                seen.update(digest(x) for x in database(_at(runtime,root_of(value)))['rows']['gmail_mailbox_messages'])
            return unresolved
    finally: engine.dispose()


def record_residual(path, decisions, reviewer, root=ROOT, *, unresolved=None):
    """Persist accepted per-event decisions in this context (append-only).

    Scope: this context's recipient and the exact event binding/runtime. Entries not
    explicitly accepted, or for events that are not currently unresolved, are ignored.
    """
    require(isinstance(reviewer,str) and reviewer.strip() and isinstance(decisions,list), 'pilot_residual_inputs_invalid')
    engine=open_context(path,root)
    try:
        with engine.connect() as conn: value=manifest(conn); _active(value)
    finally: engine.dispose()
    events=unresolved if unresolved is not None else _known_unresolved(path,root)
    with local_lock(_at(path,root).parent/'authority.lock',timeout=.5):
        records=history(value)
        known=[d for x in records if x['kind']=='residual' for d in x['request']['decisions']]
        new={}
        for x in events:
            match=next((d for d in decisions if _decision_valid(d,x)),None)
            if match is not None and not any(_same_event(k,x) for k in known): new[(x['event']['event_id'],x['runtime'])]=match
        new=list(new.values())
        if new: append(value,records,'residual',{'decisions':new,'reviewer':reviewer})
    return {'recorded':len(new),'already_recorded':len(known)}


def _residual(value, scope, provided, root):
    """Accepted decisions in this context, explicit inputs, identical earlier decisions for
    this same recipient and exact event, and matching approved rules. Nothing is inferred."""
    require(isinstance(provided,list), 'pilot_residual_inputs_invalid')
    decisions=[x for x in provided if isinstance(x,dict) and x.get('mailbox_risk_accepted') is True]
    decisions += [d for x in history(value) if x['kind']=='residual' for d in x['request']['decisions']]
    for name,entry in contexts(ledger(root)).items():
        if entry['close'] is None: continue
        prior=_closed_context(name,entry,root)
        if prior['recipient']!=value['recipient']: continue
        for item in history(prior):
            if item['kind']=='residual': decisions += item['request']['decisions']
            elif item['kind']=='clearance' and item['request']['decision']=='authorized':
                decisions += item['request']['residual_feedback']
    rule_sets=_rule_sets(value['recipient'],root); result=[]
    for event in scope['unresolved_feedback']:
        match=next((d for d in decisions if _decision_valid(d,event)),None) or _rule_decision(event,rule_sets,root)
        if match is not None: result.append(match)
    return result


def _read_state(runtime, root):
    engine=local_readonly_engine('sqlite:///'+str(_at(runtime,Path(root).resolve())))
    try:
        with engine.connect() as conn: return r._journal(conn)[-1]['state']
    finally: engine.dispose()


def _progress(runtime, root):
    from app import mailbox_access as a
    state=_read_state(runtime,root); audit=a.history(r._manifest(runtime,Path(root).resolve()))
    return {'state':state['state'],'stage':state['stage'],'cursor':state['cursor'],'target_history_id':state['history_high'],
            'pending_resources':len(state['pending']),
            'saved_messages':len(database(_at(runtime,Path(root).resolve()))['rows']['gmail_mailbox_messages']),
            'requests_used':sum(x['kind']=='attempt' for x in audit),
            'bounded_runs':sum(x['kind']=='decision' and x['request']['decision']=='authorized' for x in audit),
            'gaps':state['gaps']}


def _token_ready(token_file, root):
    import math
    path=e._destination(token_file,Path(root))
    try: token=json.loads(path.read_bytes()) if path.is_file() and path.stat().st_size<=16384 else None
    except ValueError: token=None
    access=token.get('access_token') if isinstance(token,dict) else None
    expires=token.get('expires_at') if isinstance(token,dict) else None
    require(isinstance(access,str) and 10<=len(access)<=8192 and type(expires) in {int,float} and math.isfinite(expires)
            and expires>time.time()+300, 'pilot_token_missing_or_expiring')


def run(path, token_file, reviewer, notes, residual=None, *, execute_once=False, root=ROOT, connection_factory=None):
    """One supervised invocation: one bounded read step, exact gates, at most one submission.

    The explicit --execute-once invocation is the operator's decision for this read and
    this already approved message. A backlog continues across invocations; nothing is
    retried, and any stop before submission leaves the context open.
    """
    from app.adoption_inventory import invocation_memo
    # Every gate still runs; unchanged evidence is not re-walked inside the 60-second window.
    with invocation_memo():
        return _run(path,token_file,reviewer,notes,residual,execute_once=execute_once,root=root,
                    connection_factory=connection_factory)


def _run(path, token_file, reviewer, notes, residual, *, execute_once, root, connection_factory):
    from app import mailbox_access as a, gmail_delivery as g
    require(execute_once is True, 'Explicit one-attempt execution required.')
    require(all(isinstance(x,str) and x.strip() and len(x)<=2000 for x in [reviewer,notes]), 'Explicit attribution required.')
    root=Path(root).resolve(); engine=open_context(path,root)
    try:
        with engine.connect() as conn:
            value=manifest(conn); _active(value); records=history(value)
            prepared=next((x for x in reversed(records) if x['kind']=='prepared'),None)
            require(prepared is not None, 'pilot_message_not_prepared')
            require(not any(x['kind']=='execution' for x in records), 'pilot_invocation_spent')
            _,config=g.control(conn,_at(value['artifact_root'],root))
            reserved=conn.execute(select(s.gmail_attempts.c.reserved_at)).scalars().all()
            # Checked before any mailbox request; inherited limits are never reset.
            require(len(reserved)<config['lifetime_limit'], 'pilot_attempt_budget_spent')
            require(sum(x>time.time()-config['window_seconds'] for x in reserved)<config['window_limit'], 'pilot_rate_window_active')
    finally: engine.dispose()
    if value['approval']:
        require(time.time()<approval(value['approval']['id'],root)['expires_at'], 'pilot_advance_approval_expired')
    # A missing, malformed or nearly expired token would spend read budget on requests that
    # cannot succeed. Checked locally without printing it, before any read is prepared.
    _token_ready(token_file,root)
    # Validate the baseline and inherited evidence before the time-sensitive mailbox check.
    checkpoint(value['baseline']['runtime'],root); review_inputs(path,root)
    invoked=[x['request']['runtime'] for x in records if x['kind']=='read_invocation']
    latest=invoked[-1] if invoked else None
    state=_read_state(latest,root)['state'] if latest else None
    if state in {'blocked','exhausted'}:
        return {'state':'read_blocked','sent':False,'runtime':latest,'progress':_progress(latest,root),
                'next':'A blocked or exhausted read cannot be continued and nothing was submitted. Inspect progress.gaps, fix the cause, '
                        'then close this context (pilot-close) and start a successor (pilot-start with predecessor); '
                        'approvals released by cancellation and recorded decisions carry over.'}
    if state=='incomplete': runtime=latest  # Continue the same durable progress; never restart.
    else:
        previous=None
        for item in invoked:
            try: checkpoint(item,root); previous=item
            except (ValueError,OSError,KeyError,TypeError): pass
        name=Path(value['database']).parent.name
        runtime=prepare_read(path,token_file,f"{name}-read{sum(x['kind']=='read_prepared' for x in records)+1}",root,
                             checkpoint_from=previous)['runtime']
    info=r._manifest(runtime,root)
    grants=[x for x in a.history(info) if x['kind']=='decision']
    grant=a.authorize(runtime,dict(scope=a.scope(info),operations=sorted(a.OPERATIONS),expires_at=int(time.time())+600,
        max_requests=20,reviewer=reviewer,notes='Execute-once pre-send read: '+notes,decision='authorized',
        previous_id=digest(grants[-1]) if grants else None),root)
    read=read_once(path,runtime,grant['authorization_id'],execute_read_only=True,root=root,connection_factory=connection_factory)
    if not read.get('reconciliation_complete'):
        progress=_progress(runtime,root)
        if progress['state']!='incomplete':
            return {'state':'read_blocked','sent':False,'runtime':runtime,'progress':progress,
                    'next':'A blocked or exhausted read cannot be continued and nothing was submitted. Inspect progress.gaps, fix the cause, '
                        'then close this context (pilot-close) and start a successor (pilot-start with predecessor); '
                        'approvals released by cancellation and recorded decisions carry over.'}
        return {'state':'read_incomplete','sent':False,'runtime':runtime,'progress':progress,
                'next':'Run the same pilot-run command again; it continues this runtime under a new bounded grant.'}
    scope=clearance_scope(path,runtime,root)
    record_residual(path,residual or [],reviewer,root,unresolved=scope['unresolved_feedback'])
    decisions=_residual(value,scope,[],root)
    missing=[x for x in scope['unresolved_feedback'] if not any(_same_event(d,x) for d in decisions)]
    if missing:
        return {'state':'decisions_required','runtime':runtime,'sent':False,
                'unresolved_feedback':[{k:x[k] for k in ['event','runtime','reference','direct_contact_match','conflicting']}
                                       for x in missing],
                'next':'Record decisions with pilot-decide (or --residual), then run again.'}
    if time.time()-scope['poll_observed_at_ns']/1e9>50:
        return {'state':'fresh_check_required','runtime':runtime,'sent':False,'covered_through':scope['fresh']['checkpoint'],
                'next':'Run again: the next read covers only mail after this complete checkpoint.'}
    prior=next((x for x in reversed(history(value)) if x['kind']=='clearance'),None)
    plan={'version':1,'approved':True,'context_sha256':scope['context_sha256'],'baseline':scope['baseline'],
          'message':{k:prepared['request'][k] for k in ['outbox_id','revision_id','revision_sha256','mime_sha256','final_approval_id']},
          'reviewer':reviewer,'notes':notes,'expires_at':int(time.time())+590,'freshness_policy':POLICY,
          'accepted_limitations':scope['required_limitations'],'residual_feedback':decisions,
          'clearance_previous_id':digest(prior) if prior else None,'request_id':str(uuid.uuid4())}
    try: result=finalize(path,runtime,plan,execute_once=True,root=root,connection_factory=connection_factory)
    except (ValueError,RuntimeError):
        if any(x['state'] in {'pending','unknown'} for x in status(path,root)['attempts']):
            return {'state':'unknown','sent':'unknown',
                    'next':'Do not run again. Resolve from evidence with pilot-resolve; no automatic retry.'}
        raise
    if result.get('state') in {'accepted','failed'}:
        result={**result,'closed':close(path,reviewer,f"Closed after definitive {result['state']} outcome: {notes}",root)}
    return result


def close(path, reviewer, notes, root=ROOT):
    """Close by the recorded outcome. An unresolved attempt keeps the context open."""
    require(all(isinstance(x,str) and x.strip() and len(x)<=2000 for x in [reviewer,notes]), 'Explicit attribution required.')
    root=Path(root).resolve(); engine=open_context(path,root)
    try:
        with engine.connect() as conn: value=manifest(conn)
    finally: engine.dispose()
    folder=_at(value['database'],root).parent
    with local_lock(root/'output/pilots/create.lock',timeout=5),local_lock(folder/'invocation.lock',timeout=.5):
        records=ledger(root)
        require(contexts(records)[folder.name]['close'] is None, 'pilot_context_closed')
        stop(path,reviewer,notes,root)
        engine=open_context(path,root)
        try:
            with engine.connect() as conn:
                attempts=[{**x,'state':conn.execute(select(s.attempts.c.state).where(s.attempts.c.id==x['attempt_id'])).scalar_one()}
                          for x in _context_attempts(conn,value)]
        finally: engine.dispose()
        if not attempts:
            # The exclusive claim precedes the only POST and follows the reservation.
            require(not (folder/'submission.claim').exists(), 'pilot_submission_claim_without_attempt')
            outcome,attempt='cancelled',None
        else:
            require(len(attempts)==1 and attempts[0]['state'] in {'accepted','failed'},
                    'pilot_unknown_attempt_requires_resolution')
            outcome,attempt=attempts[0]['state'],{k:attempts[0][k] for k in ['attempt_id','state','result']}
        item=_publish(root,records,'close',context=folder.name,context_sha256=digest(value),outcome=outcome,attempt=attempt,
                      authority=head(history(value)),database_sha256=sha(path),reviewer=reviewer,notes=notes)
    return {'context':folder.name,'outcome':outcome,'close_sha256':digest(item)}


def resolve(path, reviewer, notes, root=ROOT, *, runtime=None):
    """Resolve this context's unknown attempt from evidence, never by assertion or retry."""
    from email import policy as email_policy
    from email.parser import BytesParser
    from app import gmail_delivery as g
    from app.gmail_correlation import _authored
    from app.gmail_mailbox import raw_message
    require(all(isinstance(x,str) and x.strip() and len(x)<=2000 for x in [reviewer,notes]), 'Explicit attribution required.')
    root=Path(root).resolve(); engine=open_context(path,root)
    try:
        with engine.connect() as conn: value=manifest(conn); _active(value)
        folder=_at(value['database'],root).parent
        with local_lock(folder/'invocation.lock',timeout=.5),local_lock(folder/'authority.lock',timeout=.5),engine.begin() as conn:
            g.control(conn,_at(value['artifact_root'],root))
            unresolved=[x for x in _context_attempts(conn,value) if conn.execute(select(s.attempts.c.state).where(
                s.attempts.c.id==x['attempt_id'])).scalar_one() in {'pending','unknown'}]
            require(len(unresolved)==1, 'pilot_no_unresolved_attempt')
            meta=unresolved[0]; _,data=g.attempt_snapshot(meta)
            if not (folder/'submission.claim').exists():
                # The exclusive claim is written immediately before the only POST.
                decision,evidence='not_submitted',None
                g.finish(conn,meta['attempt_id'],'failed','reconciled_not_submitted')
            else:
                require(runtime is not None, 'pilot_sent_evidence_required')
                runtime=rel(runtime,root)
                require(any(x['kind']=='read_invocation' and x['request']['runtime']==runtime
                            for x in history(value)), 'pilot_resolution_read_outside_context')
                checkpoint(runtime,root)
                original=BytesParser(policy=email_policy.default).parsebytes(data); expected=_authored(original)
                # Exclude messages already proven for other attempts and anything older than
                # this reservation, so an identical earlier message can never be mistaken for it.
                known={x['provider_message_id'] for x in conn.execute(select(s.gmail_attempts)).mappings()}
                floor=(meta['reserved_at']-300)*1000; matches={}
                for row in database(_at(runtime,root))['rows']['gmail_mailbox_messages']:
                    resource=json.loads(row['resource_json'])
                    if ('SENT' not in resource.get('labelIds',[]) or resource['id'] in known
                            or int(resource.get('internalDate',0))<floor): continue
                    try: same=_authored(raw_message(resource)[1],added_date=original.get('Date') is None)==expected
                    except (ValueError,KeyError,TypeError): same=False
                    if same: matches[resource['id']]=resource
                require(len(matches)==1, 'pilot_unknown_attempt_unresolved')
                found=next(iter(matches.values()))
                decision,evidence='accepted',{'id':found['id'],'threadId':found['threadId'],'runtime':runtime}
                g.finish(conn,meta['attempt_id'],'accepted','reconciled_accepted',{'id':found['id'],'threadId':found['threadId']})
            append(value,history(value),'resolution',{'attempt_id':meta['attempt_id'],'decision':decision,'evidence':evidence,
                                                     'reviewer':reviewer,'notes':notes})
    finally: engine.dispose()
    return {'attempt_id':meta['attempt_id'],'decision':decision}
