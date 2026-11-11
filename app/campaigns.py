"""Campaign geography and scoped owner-test evidence, separate from sending approval."""
import json
import re
import time
import uuid

from sqlalchemy import inspect, select

from app import schema as s
from app.concepts import _hash, _json, _text, package_status, verify_package
from app.normalize import COUNTRIES, email_address
from app.paths import ROOT
from app.review_lock import synchronized_review

DEFAULT_COUNTRIES = frozenset({'US'})  # Initial pilot/default, not a platform restriction.


def country_code(value, *, allow_unknown=False):
    if not isinstance(value, str):
        raise ValueError('Country must be a two-letter code, or empty when unknown.')
    value = value.strip().upper()
    value = COUNTRIES.get(value, value)
    if allow_unknown and value == '':
        return ''
    if not re.fullmatch(r'[A-Z]{2}', value):
        raise ValueError('Use an explicit two-letter country code; no wildcard countries.')
    return value


def normalize_targets(values):
    if not isinstance(values, (list, tuple, set, frozenset)) or not values:
        raise ValueError('Commercial campaigns require a nonempty country list.')
    return sorted({country_code(value) for value in values})


def _require(conn, table):
    if not inspect(conn).has_table(table.name):
        raise ValueError('Campaign schema missing; migrate only an explicitly selected database.')


def campaign_policy(conn, campaign=None, fallback_countries=DEFAULT_COUNTRIES):
    if campaign is not None:
        _text(campaign, 255)
    row = None
    if campaign is not None and inspect(conn).has_table(s.campaign_targeting.name):
        row = conn.execute(select(s.campaign_targeting).where(s.campaign_targeting.c.campaign == campaign)).mappings().one_or_none()
    if row is None:
        # Named, previously unconfigured campaigns keep the historical US default.
        return {'version':1, 'campaign':campaign, 'purpose':'commercial',
                'target_countries':normalize_targets(DEFAULT_COUNTRIES if campaign is not None else fallback_countries),
                'explicit':False}
    record = json.loads(row['record_json'])
    if (_hash(_json(record)) != row['record_sha256'] or record['campaign'] != campaign
            or record['created_at'] != row['created_at'] or record['version'] != 1
            or record['purpose'] not in {'commercial','owner_test','requested_test'}
            or (record['purpose'] == 'requested_test') != ('recipient' in record)):
        raise ValueError('Campaign targeting integrity failed.')
    if record['purpose'] == 'commercial':
        if normalize_targets(record['target_countries']) != record['target_countries']:
            raise ValueError('Campaign countries are not canonical.')
    elif record['target_countries'] != []:
        raise ValueError('Owner and requested tests have no commercial country target.')
    return {**record, 'record_sha256':row['record_sha256'], 'explicit':True}


@synchronized_review
def create_campaign(engine, campaign, target_countries, reviewer, evidence,
                    purpose='commercial', root=ROOT, recipient=None):
    _text(campaign,255); _text(reviewer,255); _text(evidence,4000)
    if purpose not in {'commercial','owner_test','requested_test'}:
        raise ValueError('Choose commercial, owner_test or requested_test campaign purpose.')
    countries = normalize_targets(target_countries) if purpose == 'commercial' else []
    if purpose != 'commercial' and target_countries != []:
        raise ValueError('Owner and requested tests must not specify commercial target countries.')
    # A requested test is bound to the one recipient who asked for it.
    if (purpose == 'requested_test') != (recipient is not None):
        raise ValueError('A requested-test campaign names exactly its requesting recipient.')
    extra = {'recipient': email_address(recipient)[1]} if recipient is not None else {}
    with engine.begin() as conn:
        _require(conn,s.campaign_targeting)
        old = campaign_policy(conn,campaign)
        if old['explicit']:
            if ((old['purpose'],old['target_countries'],old['reviewer'],old['evidence'],old.get('recipient'))
                    != (purpose,countries,reviewer,evidence,extra.get('recipient'))):
                raise ValueError('Campaign targeting is immutable; existing campaigns cannot be repurposed.')
            return old
        if conn.execute(select(s.outbox.c.id).where(s.outbox.c.campaign == campaign)).first():
            raise ValueError('Existing message history retains its default campaign; cannot retrofit targeting.')
        if purpose == 'owner_test':
            from app.gmail_delivery import control
            controls,config = control(conn,root)
            if controls['enabled'] or not controls['paused'] or config['campaign'] != campaign:
                raise ValueError('Owner tests require the matching disabled/paused dedicated integration.')
        record = dict(version=1,campaign=campaign,purpose=purpose,target_countries=countries,
                      reviewer=reviewer,evidence=evidence,created_at=int(time.time()),**extra)
        conn.execute(s.campaign_targeting.insert().values(campaign=campaign,record_json=_json(record),
                     record_sha256=_hash(_json(record)),created_at=record['created_at']))
        return campaign_policy(conn,campaign)


def _history(conn, table, conditions):
    if not inspect(conn).has_table(table.name):
        return []
    rows = conn.execute(select(table).where(*conditions).order_by(table.c.sequence)).mappings().all()
    records, previous = [], None
    for sequence,row in enumerate(rows,1):
        record = json.loads(row['record_json'])
        if (row['sequence'] != sequence or record['sequence'] != sequence
                or record['id'] != row['id'] or record['lead_id'] != row['lead_id']
                or record['created_at'] != row['created_at'] or record['previous_sha256'] != previous
                or _hash(_json(record)) != row['record_sha256']
                or ('campaign' in row and record['campaign'] != row['campaign'])):
            raise ValueError('Recipient scope audit integrity failed.')
        records.append({**record,'record_sha256':row['record_sha256']})
        previous = row['record_sha256']
    return records


def _append(conn, table, record, history):
    record = {**record, 'id':str(uuid.uuid4()), 'sequence':len(history)+1,
              'previous_sha256':history[-1]['record_sha256'] if history else None, 'created_at':int(time.time())}
    digest = _hash(_json(record))
    columns = {k:record[k] for k in ('id','lead_id','sequence','created_at')}
    if 'campaign' in table.c:
        columns['campaign'] = record['campaign']
    conn.execute(table.insert().values(**columns,record_json=_json(record),record_sha256=digest))
    return {**record,'record_sha256':digest}


def effective_geography(conn, lead):
    history = _history(conn,s.recipient_geography,[s.recipient_geography.c.lead_id == lead['id']])
    if not history:
        return {'country':country_code(lead['country'],allow_unknown=True),'review_id':None,'record_sha256':None}
    latest = history[-1]
    # A prior explicit correction is never silently lost through a CSV reimport.
    if latest['recipient'] != lead['email_key']:
        raise ValueError('Geography record recipient identity changed; review required.')
    return {'country':country_code(latest['country'],allow_unknown=True),
            'review_id':latest['id'],'record_sha256':latest['record_sha256']}


@synchronized_review
def record_geography(engine, recipient, country, reviewer, evidence, previous_id=None, root=ROOT):
    _,key = email_address(recipient)
    country = country_code(country,allow_unknown=True)
    _text(reviewer,255); _text(evidence,4000)
    with engine.begin() as conn:
        _require(conn,s.recipient_geography)
        lead = conn.execute(select(s.leads).where(s.leads.c.email_key == key).with_for_update()).mappings().one()
        history = _history(conn,s.recipient_geography,[s.recipient_geography.c.lead_id == lead['id']])
        if (history[-1]['id'] if history else None) != previous_id:
            raise ValueError('Geography review changed; inspect its latest record.')
        return _append(conn,s.recipient_geography,dict(lead_id=lead['id'],recipient=key,country=country,
                       reviewer=reviewer,evidence=evidence,source_lead_revision=lead['revision'],
                       imported_country=lead['country']),history)


@synchronized_review
def record_owner_test_review(engine, campaign, recipient, package_id, package_manifest_sha256,
                             sender_config, reviewer, ownership_evidence, noncommercial,
                             decision='authorized', previous_id=None, root=ROOT):
    _text(reviewer,255); _text(ownership_evidence,4000)
    if noncommercial is not True or decision not in {'authorized','revoked'}:
        raise ValueError('Explicit noncommercial attestation and authorization/revocation are required.')
    _,key = email_address(recipient)
    with engine.begin() as conn:
        _require(conn,s.owner_test_reviews)
        policy = campaign_policy(conn,campaign)
        if policy['purpose'] != 'owner_test' or not policy['explicit']:
            raise ValueError('Owner permission requires an explicit owner_test campaign.')
        from app.gmail_delivery import control
        controls,config = control(conn,root)
        if config['campaign'] != campaign or key not in config['recipient_allowlist']:
            raise ValueError('Owner recipient/campaign is outside the dedicated exact allowlist.')
        lead = conn.execute(select(s.leads).where(s.leads.c.email_key == key).with_for_update()).mappings().one()
        history = _history(conn,s.owner_test_reviews,[s.owner_test_reviews.c.campaign == campaign,
                                                     s.owner_test_reviews.c.lead_id == lead['id']])
        if (history[-1]['id'] if history else None) != previous_id:
            raise ValueError('Owner-test review changed; inspect its latest record.')
        if decision == 'authorized':
            if controls['enabled'] or not controls['paused']:
                raise ValueError('New owner-test consent requires disabled/paused controls.')
            manifest,digest = verify_package(package_id,root)
            status = package_status(package_id,root)
            if (digest != package_manifest_sha256 or manifest['lead']['id'] != lead['id']
                    or manifest['lead']['revision'] != lead['revision'] or not status['reviews']
                    or status['reviews'][-1]['decision'] != 'approved'):
                raise ValueError('Owner test requires the exact currently approved package for this lead.')
            from app.materialization import _sender_config
            normalized,problems = _sender_config(sender_config)
            if problems:
                raise ValueError('Invalid owner-test sender configuration.')
            binding = dict(package_id=package_id,package_manifest_sha256=digest,
                           sender_configuration_sha256=_hash(_json(normalized)))
        else:
            if not history or history[-1]['decision'] != 'authorized':
                raise ValueError('Revoke the current owner-test authorization only.')
            binding = {k:history[-1][k] for k in ('package_id','package_manifest_sha256','sender_configuration_sha256')}
        return _append(conn,s.owner_test_reviews,dict(campaign=campaign,lead_id=lead['id'],recipient=key,
            lead_revision=lead['revision'],integration_id=controls['integration_id'],
            integration_config_sha256=controls['config_sha256'],campaign_sha256=policy['record_sha256'],
            **binding,reviewer=reviewer,ownership_evidence=ownership_evidence,noncommercial=True,decision=decision),history)


def targeting_context(conn, lead, campaign=None, fallback_countries=DEFAULT_COUNTRIES,
                      package_id=None, package_manifest_sha256=None, sender_configuration_sha256=None, root=ROOT):
    policy = campaign_policy(conn,campaign,fallback_countries)
    geography = effective_geography(conn,lead)
    blockers,owner = [], None
    if policy['purpose'] == 'commercial':
        if not geography['country']:
            blockers.append('Country is missing; do not infer it from an address or phone.')
        elif geography['country'] not in policy['target_countries']:
            blockers.append('Country is outside the campaign target countries.')
    elif policy['purpose'] == 'requested_test':
        # Country is neither required nor inferred; the request binds one recipient,
        # who must not be a researched prospect relabelled as a requested test.
        if lead['email_key'] != policy['recipient'] or lead['website'] or lead['domain'] or lead['source_url']:
            blockers.append('Requested-test campaign is bound to a different, unresearched requesting recipient.')
    else:
        history = _history(conn,s.owner_test_reviews,[s.owner_test_reviews.c.campaign == campaign,
                                                     s.owner_test_reviews.c.lead_id == lead['id']])
        if history:
            candidate = history[-1]
            from app.gmail_delivery import control
            controls,config = control(conn,root)
            bindings = dict(recipient=lead['email_key'],lead_revision=lead['revision'],
                integration_id=controls['integration_id'],integration_config_sha256=controls['config_sha256'],
                campaign_sha256=policy['record_sha256'],package_id=package_id,
                package_manifest_sha256=package_manifest_sha256,sender_configuration_sha256=sender_configuration_sha256)
            if (candidate['decision'] == 'authorized' and candidate['noncommercial'] is True
                    and all(candidate.get(k) == value for k,value in bindings.items())
                    and config['campaign'] == campaign and lead['email_key'] in config['recipient_allowlist']):
                owner = candidate
        if owner is None:
            blockers.append('Owner-test authorization is missing, revoked or does not match this exact content/recipient.')
    return {'policy':policy,'geography':geography,'owner_test':owner,'blockers':blockers}
