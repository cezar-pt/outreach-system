"""Campaign mailer: one shared mailbox ledger for ordinary batch sending.

Reuses the CSV importer, immutable packages, exact final review, the Gmail
outbox/attempt coordinator and mailbox polling. Unlike the one-contact pilot,
it serves many explicitly approved recipients under configured rolling limits,
and decides relevance per recipient: a saved mailbox event blocks only the
recipients it concerns. Unrelated mail remains stored and reported as
information. Nothing is submitted unless ``send(..., execute=True)`` is called
with an explicit adapter; ``SEND_MODE`` alone never opens Gmail.
"""
import contextlib
from email import policy as email_policy
from email.parser import BytesParser, HeaderParser
import html
import json
import math
import os
from pathlib import Path
import re
import time
import uuid

from sqlalchemy import func, select

from app import identity
from app import schema as s
from app.adoption import write_json
from app.adoption_inventory import database, sha
from app.adoption_lineage import digest, require
from app.concepts import _hash, _json, _text
from app.db import make_engine, migrate, snapshot_sqlite
from app.gmail_transport import GmailRESTService, RESTError
from app.normalize import email_address
from app.paths import ROOT, portable, stored_path
from app.review_lock import local_lock

PURPOSE = 'campaign-mailer'
# daily_limit 0 = no local daily count cap (the pacing window, Gmail's own limits and its refusals still apply).
LIMITS = {'daily_limit': (0, 500), 'window_limit': (1, 50), 'window_seconds': (60, 86400), 'poll_max_age_seconds': (30, 300)}
CONFIG_KEYS = {'version', 'purpose', 'database', 'artifact_root', 'sender_email', 'mailbox_email', 'evidence_kind', *LIMITS}
# Shared public mailbox providers: only an exact address can relate an event to such a lead.
FREEMAIL = frozenset({'gmail.com', 'googlemail.com', 'outlook.com', 'hotmail.com', 'live.com', 'msn.com', 'yahoo.com',
                      'icloud.com', 'me.com', 'aol.com', 'proton.me', 'protonmail.com', 'gmx.com', 'mail.com'})
# The provider answered with a definite refusal: nothing was accepted.
REJECTED = {400, 401, 403, 429}
# Authorization, restriction or rate refusals stop the whole mailbox until an operator resumes.
ACCOUNT_STOP = {401, 403, 429}
# reconciled_not_submitted: mail-reconcile proved the start marker was never committed, so nothing reached Gmail.
RETRYABLE = {'not_submitted', 'reconciled_not_submitted', 'provider_rejected_401', 'provider_rejected_403', 'provider_rejected_429'}
RELATED_KINDS = ('reply', 'opt_out', 'bounce', 'delivery_report', 'message')
EMAIL = re.compile(r'[a-z0-9._%+\-]{1,64}@[a-z0-9\-]{1,63}(?:\.[a-z0-9\-]{1,63})*\.[a-z]{2,24}')
DOMAIN = re.compile(r'(?<![a-z0-9\-@.])(?:[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}(?![a-z0-9\-])')
MESSAGE_ID = re.compile(r'<[^<>\s]{1,250}>')


def folder(root=ROOT):
    return Path(root).resolve() / 'output/mailer'


def default_database(root=ROOT):
    return folder(root) / 'mail.db'


def _root_of(path):
    path = Path(path).resolve()
    require(path.name == 'mail.db' and path.parent.name == 'mailer' and path.parent.parent.name == 'output',
            'mailer_database_path_invalid')
    return path.parents[2]


def _path(conn):
    if conn.dialect.name != 'sqlite':
        return None
    value = conn.engine.url.database or next(
        (row[2] for row in conn.exec_driver_sql('PRAGMA database_list') if row[1] == 'main'), None)
    return Path(value).resolve() if value else None


def marked(conn):
    path = _path(conn)
    return bool(path and path.name == 'mail.db' and (path.parent / 'mail.json').is_file())


def manifest(path):
    path = Path(path).resolve()
    wrapped = json.loads((path.parent / 'mail.json').read_bytes())
    value = wrapped['record']
    # New ledgers store project-relative paths, so the ledger keeps working after the whole folder is moved.
    # Ledgers created before that store an absolute path; it must still name exactly this ledger.
    require(digest(value) == wrapped['sha256'] and isinstance(value.get('database'), str)
            and stored_path(value['database'], _root_of(path)) == path, 'mailer_manifest_invalid')
    return value


def validate_config(config, engine, root):
    require(isinstance(config, dict) and set(config) == CONFIG_KEYS and config['version'] == 3
            and config['purpose'] == PURPOSE, 'mailer_configuration_invalid')
    require(config['sender_email'] == config['mailbox_email'] == identity.load().sender_email,
            'mailer_sender_identity_invalid: the ledger was created for a different sender than config/business.json')
    require(config['evidence_kind'] in {'mocked-api', 'gmail-controlled-test'}, 'mailer_evidence_namespace_invalid')
    for key, (low, high) in LIMITS.items():
        require(type(config[key]) is int and low <= config[key] <= high, 'mailer_limits_out_of_bounds')
    # '.' for new ledgers; older ledgers recorded this project's absolute root, which must still match.
    require(engine.dialect.name == 'sqlite' and isinstance(config['artifact_root'], str)
            and (config['artifact_root'] == '.' or stored_path(config['artifact_root'], root) == Path(root).resolve()),
            'mailer_root_mismatch')
    path = stored_path(config['database'], root)
    require(_root_of(path) == Path(root).resolve(), 'mailer_root_mismatch')
    if engine.url.database:
        require(Path(engine.url.database).resolve() == path, 'mailer_database_mismatch')
    require(manifest(path)['config_sha256'] == _hash(_json(config)), 'mailer_configuration_changed')
    return config


def open_ledger(path=None, root=None):
    path = Path(path or default_database(root or ROOT)).resolve()
    root = _root_of(path)
    require(path.is_file() and (path.parent / 'mail.json').is_file(), 'mailer_ledger_missing')
    manifest(path)
    engine = make_engine('sqlite:///' + str(path))
    try:
        from app.gmail_delivery import control
        with engine.connect() as conn:
            control(conn, root)
    except BaseException:
        engine.dispose()
        raise
    return engine, root


@contextlib.contextmanager
def reading_ledger(path=None, root=None):
    """A verified, READ-ONLY connection for status reads (pages, mail-status, pacing): the same manifest and
    configuration integrity checks as open_ledger, but on a read-only SQLite connection whose reads take no write lock.
    open_ledger's connections begin with BEGIN IMMEDIATE (the ledger's write lock) and keep it until they close, so a
    long status read made the sender, a mailbox read and every other page wait for it. Yields (conn, root)."""
    from app.concepts import local_readonly_engine
    from app.gmail_delivery import control
    path = Path(path or default_database(root or ROOT)).resolve()
    root = _root_of(path)
    require(path.is_file() and (path.parent / 'mail.json').is_file(), 'mailer_ledger_missing')
    manifest(path)
    engine = local_readonly_engine('sqlite:///' + str(path))
    try:
        with engine.connect() as conn:
            control(conn, root)
            yield conn, root
    finally:
        engine.dispose()


def _domains(lead):
    values = {lead['email_key'].rsplit('@', 1)[-1], (lead.get('domain') or '').lower()}
    # The operator's own domain never relates mail to a lead.
    return {d for d in values if d and d not in FREEMAIL and d != identity.load().domain}


def _matches(tokens, lead, domains=None):
    domains = _domains(lead) if domains is None else domains
    return lead['email_key'] in tokens or any(t == d or t.endswith('.' + d) for t in tokens for d in domains)


def _related_events(conn):
    """The saved mail that can relate to a lead, each with its parsed address/domain tokens (read once)."""
    return [(dict(event), set(json.loads(event['tokens_json'])))
            for event in conn.execute(select(s.mailer_events).where(s.mailer_events.c.kind.in_(RELATED_KINDS))).mappings()]


def _unreviewed_matches(events, lead, reviewed):
    domains = _domains(lead)  # once per lead (it reads the business identity), not once per saved message
    return [event for event, tokens in events if event['event_id'] not in reviewed and _matches(tokens, lead, domains)]


def related(conn, lead):
    """Unreviewed saved mail with a concrete address/domain connection to this lead."""
    reviewed = set(conn.execute(select(s.mailer_event_reviews.c.event_id).where(
        s.mailer_event_reviews.c.lead_id == lead['id'])).scalars())
    return _unreviewed_matches(_related_events(conn), lead, reviewed)


def related_index(conn, leads):
    """related() for many leads at once (pages listing every contact): the saved mail and the reviews are read once
    instead of once per lead; the matching rule is the same. Returns {lead id: [events]}."""
    events = _related_events(conn)
    reviewed = {}
    for event_id, lead_id in conn.execute(select(s.mailer_event_reviews.c.event_id, s.mailer_event_reviews.c.lead_id)):
        reviewed.setdefault(lead_id, set()).add(event_id)
    return {lead['id']: _unreviewed_matches(events, lead, reviewed.get(lead['id'], set())) for lead in leads}


def reasons(conn, lead=None):
    """Mailer counterpart of enrollment reasons: integrity plus recipient-scoped stops."""
    try:
        value = manifest(_path(conn))
    except (ValueError, OSError, KeyError, TypeError):
        return ['Mailer ledger manifest invalid; sending prohibited.']
    if lead is None:
        return []
    blocks = []
    for stop in value['inherited_stops']:
        if (stop['scope'] == 'global' or stop['scope'] == 'email' and stop['target'] == lead['email_key']
                or stop['scope'] == 'domain' and stop['target'] in _domains(lead) | {lead['email_key'].rsplit('@', 1)[-1]}):
            blocks.append('Inherited ' + stop['kind'] + ': ' + stop['reason'])
    for event in related(conn, lead):
        blocks.append(f"Mailbox event {event['event_id']} ({event['kind']}) concerns this recipient; "
                      'review it with mail-review-event before sending.')
    return blocks


def _log(conn, kind, detail):
    conn.execute(s.mailer_log.insert().values(id=str(uuid.uuid4()), kind=kind, detail_json=_json(detail),
                                              created_at=int(time.time())))


# ---------------------------------------------------------------- creation

def create(spec, root=ROOT):
    """Create the single mailer ledger from the latest closed pilot context (or empty).

    The predecessor database is snapshotted read-only; its leads, eligibility,
    stops, attempts and verified mailbox checkpoint carry forward. Saved mailbox
    events from its observed reads are copied (originals untouched) so relevance
    can be evaluated for every future recipient.
    """
    from app import enrollment as e, pilot_activation as pa
    root = Path(root).resolve()
    require(isinstance(spec, dict) and set(spec) == {'version', 'evidence_kind', *LIMITS} and spec['version'] == 1,
            'mailer_init_inputs_invalid')
    base = folder(root); path = base / 'mail.db'
    with local_lock(root / 'output/pilots/create.lock', timeout=.5):
        require(not (base / 'mail.json').exists() and not path.exists(), 'mailer_ledger_exists')
        records = pa.ledger(root); state = pa.contexts(records)
        require(all(x['close'] for x in state.values()), 'mailer_pilot_context_open')
        provenance = {'predecessor': None, 'workspace': None, 'inherited_stops': [], 'checkpoint': None,
                      'source_database': None, 'source_sha256': None, 'runtimes': []}
        base.mkdir(parents=True, exist_ok=True)
        try:
            if records:
                name = records[-1]['context']
                prior = pa._closed_context(name, state[name], root)
                require(spec['evidence_kind'] == prior['namespace'], 'mailer_evidence_namespace_mismatch')
                baseline, lineage = pa._succession(prior, root)
                runtimes = list(dict.fromkeys([*lineage['complete'], *lineage['observed'], baseline['runtime']]))
                _, stops = e._load(prior['workspace'], root)
                here = lambda value: portable(stored_path(value, root), root)
                source = stored_path(prior['database'], root)
                provenance.update(
                    predecessor={'context': name, 'context_sha256': digest(prior), 'close_sha256': digest(state[name]['close'])},
                    workspace=here(prior['workspace']), source_database=here(prior['database']), source_sha256=sha(source),
                    inherited_stops=[{k: x[k] for k in ('namespace', 'scope', 'target', 'kind', 'reason')} for x in stops
                                     if x['namespace'] in {'operational', prior['namespace']}],
                    checkpoint={'runtime': here(baseline['runtime']), 'start': baseline['start'], 'history_id': baseline['checkpoint']},
                    runtimes=[{'path': here(x), 'sha256': sha(stored_path(x, root))} for x in runtimes])
                snapshot_sqlite(source, path)
            else:
                with path.open('xb'):
                    pass
            engine = make_engine('sqlite:///' + str(path))
            try:
                migrate(engine)
                config = {'version': 3, 'purpose': PURPOSE, 'database': portable(path, root), 'artifact_root': '.',
                          'sender_email': identity.load().sender_email, 'mailbox_email': identity.load().sender_email,
                          'evidence_kind': spec['evidence_kind'], **{k: spec[k] for k in LIMITS}}
                for key, (low, high) in LIMITS.items():
                    require(type(config[key]) is int and low <= config[key] <= high, 'mailer_limits_out_of_bounds')
                require(config['evidence_kind'] in {'mocked-api', 'gmail-controlled-test'}, 'mailer_evidence_namespace_invalid')
                now = int(time.time())
                with engine.begin() as conn:
                    held = conn.execute(select(s.gmail_control.c.review_hold)).scalar()
                    conn.execute(s.gmail_control.delete())
                    conn.execute(s.gmail_control.insert().values(
                        id=1, integration_id=str(uuid.uuid4()), config_json=_json(config), config_sha256=_hash(_json(config)),
                        evidence_kind=config['evidence_kind'], enabled=0, paused=1, review_hold=int(bool(held)),
                        last_observed_at=now, history_id=(provenance['checkpoint'] or {}).get('history_id'),
                        last_poll_at=None, created_at=now))
                    copied = _copy_events(conn, [x['path'] for x in provenance['runtimes']], root)
                value = {'version': 1, 'root': '.', 'database': portable(path, root), 'config_sha256': _hash(_json(config)),
                         **provenance, 'copied_events': copied, 'created_at': now}
                write_json(base / 'mail.json', {'record': value, 'sha256': digest(value)})
                with engine.begin() as conn:
                    _log(conn, 'init', {'predecessor': provenance['predecessor'], 'copied_events': len(copied)})
                scan(engine, root)
            finally:
                engine.dispose()
        except BaseException:
            # A run that failed before publishing mail.json leaves no ledger behind, so a rerun is safe.
            if not (base / 'mail.json').exists():
                for leftover in (path, path.with_name(path.name + '-wal'), path.with_name(path.name + '-shm')):
                    leftover.unlink(missing_ok=True)
            raise
    return status(path)


def _copy_events(conn, runtimes, root=ROOT):
    """Copy saved events from sealed read runtimes; the runtimes themselves are only read."""
    copied = []
    known_attempts = set(conn.execute(select(s.gmail_attempts.c.attempt_id)).scalars())
    for runtime in runtimes:
        for row in database(stored_path(runtime, root))['rows']['gmail_mailbox_messages']:
            exists = conn.execute(select(s.gmail_mailbox_messages.c.id).where(
                s.gmail_mailbox_messages.c.provider_id == row['provider_id'],
                s.gmail_mailbox_messages.c.content_sha256 == row['content_sha256'])).first()
            if exists:
                continue
            identity = row['id']
            if conn.execute(select(s.gmail_mailbox_messages.c.id).where(s.gmail_mailbox_messages.c.id == identity)).first():
                identity = str(uuid.uuid4())
            conn.execute(s.gmail_mailbox_messages.insert().values(
                id=identity, provider_id=row['provider_id'], content_sha256=row['content_sha256'],
                resource_json=row['resource_json'], classification=row['classification'], reason=row['reason'],
                matched_attempt_id=row['matched_attempt_id'] if row['matched_attempt_id'] in known_attempts else None,
                received_at=row['received_at']))
            copied.append({'event_id': identity, 'runtime': runtime, 'original_id': row['id'], 'row_sha256': digest(row)})
    return copied


# ---------------------------------------------------------------- relevance

def _tokens(message):
    texts = []
    for part in message.walk():
        texts.extend(f'{k}: {v}' for k, v in part.items())
        if part.is_multipart():
            continue
        try:
            data = part.get_payload(decode=True)
            if isinstance(data, bytes) and part.get_content_maintype() in {'text', 'message'}:
                texts.append(data[:200000].decode(part.get_content_charset() or 'utf-8', 'replace'))
        except (LookupError, ValueError, TypeError):
            continue
    text = '\n'.join(texts).lower()[:2000000]
    emails = set(EMAIL.findall(text))
    domains = set(DOMAIN.findall(text)) | {x.rsplit('@', 1)[1] for x in emails}
    return sorted(emails | domains)[:20000]


def _recipient(value):
    value = str(value).rsplit(';', 1)[-1].strip().strip('<>').lower()
    try:
        return email_address(value)[1]
    except ValueError:
        return value[:320]


def _dsn(message):
    """Structured delivery-status fields; never a free-text bounce guess."""
    if message.get_content_type() != 'multipart/report' or str(message.get_param('report-type', '')).lower() != 'delivery-status':
        return None
    refs = set(MESSAGE_ID.findall(str(message.get('In-Reply-To', '')) + ' ' + str(message.get('References', ''))))
    recipients = []
    for part in message.walk():
        kind = part.get_content_type()
        if kind == 'message/delivery-status':
            for block in part.get_payload():
                final = block.get('Final-Recipient') or block.get('Original-Recipient')
                if final:
                    recipients.append({'recipient': _recipient(final), 'action': str(block.get('Action', '')).strip().lower(),
                                       'status': str(block.get('Status', '')).strip()[:20],
                                       'diagnostic': str(block.get('Diagnostic-Code', '')).strip()[:300]})
        elif kind == 'message/rfc822':
            for inner in part.get_payload():
                refs.update(MESSAGE_ID.findall(str(inner.get('Message-ID', ''))))
        elif kind == 'text/rfc822-headers':
            headers = HeaderParser(policy=email_policy.default).parsestr(part.get_content())
            refs.update(MESSAGE_ID.findall(str(headers.get('Message-ID', ''))))
    return {'recipients': recipients, 'refs': sorted(refs)}


def _attempt_index(conn):
    from app.gmail_delivery import attempt_snapshot
    index = {}
    associated = {}
    try:
        from app.gmail_correlation import verified_associations
        row = conn.execute(select(s.gmail_control)).mappings().one()
        associated = {x['attempt_id']: x['sent_message_id'] for x in verified_associations(conn, row)}
    except (ValueError, KeyError, TypeError):
        associated = {}
    for meta in conn.execute(select(s.gmail_attempts).where(s.gmail_attempts.c.started_at.is_not(None))).mappings():
        record, data = attempt_snapshot(meta)
        original = BytesParser(policy=email_policy.default).parsebytes(data)
        entry = {'attempt_id': meta['attempt_id'], 'recipient': email_address(record['recipient'])[1], 'lead_id': record['lead_id']}
        for value in {str(original['Message-ID']), associated.get(meta['attempt_id'])} - {None}:
            index.setdefault(value, []).append(entry)
    return index


def _hold(conn, key, lead_id, event_id, reason):
    if conn.execute(select(s.gmail_contact_holds.c.email_key).where(s.gmail_contact_holds.c.email_key == key)).first() is None:
        conn.execute(s.gmail_contact_holds.insert().values(email_key=key, lead_id=lead_id, event_id=event_id,
                                                           reason=reason, created_at=int(time.time())))
    conn.execute(s.outbox.update().where(s.outbox.c.lead_id == lead_id, s.outbox.c.state.in_(['draft', 'ready', 'failed']))
                 .values(state='held'))


def scan(engine, root=ROOT):
    """Record recipient relevance for every saved event once; apply delivery-failure holds."""
    from app.gmail_delivery import attempt_snapshot, control
    from app.gmail_mailbox import raw_message
    counts = {}
    with engine.begin() as conn:
        control(conn, root)
        known = set(conn.execute(select(s.mailer_events.c.event_id)).scalars())
        events = [dict(x) for x in conn.execute(select(s.gmail_mailbox_messages).order_by(
            s.gmail_mailbox_messages.c.received_at, s.gmail_mailbox_messages.c.id)).mappings() if x['id'] not in known]
        index = _attempt_index(conn) if events else {}
        for event in events:
            try:
                _, message = raw_message(json.loads(event['resource_json']))
            except (ValueError, KeyError, TypeError):
                message = None
            tokens = _tokens(message) if message is not None else []
            detail = {'classification': event['classification']}
            kind, attempt, lead = 'message', event['matched_attempt_id'], None
            if attempt and event['classification'] in {'sent', 'reply', 'opt_out'}:
                kind = 'own_sent' if event['classification'] == 'sent' else event['classification']
                meta = conn.execute(select(s.gmail_attempts).where(s.gmail_attempts.c.attempt_id == attempt)).mappings().one()
                lead = attempt_snapshot(meta)[0]['lead_id']
            else:
                attempt = None
                report = _dsn(message) if message is not None else None
                if report is not None:
                    kind = 'delivery_report'; detail['dsn'] = report['recipients']; detail['refs'] = report['refs']
                    failed = {x['recipient'] for x in report['recipients'] if x['action'] == 'failed'}
                    matches = {x['attempt_id']: x for ref in report['refs'] for x in index.get(ref, []) if x['recipient'] in failed}
                    if len(matches) == 1:
                        match = next(iter(matches.values()))
                        kind, attempt, lead = 'bounce', match['attempt_id'], match['lead_id']
                        status = next(x['status'] for x in report['recipients'] if x['recipient'] == match['recipient'])
                        _hold(conn, match['recipient'], lead, event['id'],
                              f'Delivery failure reported (status {status}) for attempt {attempt}: this recipient was '
                              'rejected for that attempt. Review before any further send; not a permanent-invalidity finding.')
            conn.execute(s.mailer_events.insert().values(event_id=event['id'], kind=kind, attempt_id=attempt, lead_id=lead,
                tokens_json=_json(tokens), detail_json=_json(detail), created_at=int(time.time())))
            counts[kind] = counts.get(kind, 0) + 1
    return counts


def review_event(path, event_id, lead_email, reviewer, notes):
    """Record a human review that one related event does not stop one recipient.

    Never releases a reply hold, opt-out suppression or delivery-failure hold;
    those remain separate stops.
    """
    _text(reviewer, 255); _text(notes, 2000)
    engine, root = open_ledger(path)
    try:
        with engine.begin() as conn:
            key = email_address(lead_email)[1]
            lead = conn.execute(select(s.leads).where(s.leads.c.email_key == key)).mappings().one_or_none()
            require(lead is not None, 'mailer_lead_missing')
            event = next((x for x in related(conn, dict(lead)) if x['event_id'] == event_id), None)
            require(event is not None, 'mailer_event_not_pending_for_lead')
            identity = str(uuid.uuid4())
            conn.execute(s.mailer_event_reviews.insert().values(id=identity, event_id=event_id, lead_id=lead['id'],
                         reviewer=reviewer, notes=notes, created_at=int(time.time())))
            _log(conn, 'event_reviewed', {'event_id': event_id, 'lead_id': lead['id'], 'reviewer': reviewer})
        return {'review_id': identity, 'event_id': event_id, 'recipient': key,
                'note': 'Other stops (reply holds, opt-outs, delivery-failure holds) are unchanged.'}
    finally:
        engine.dispose()


# ---------------------------------------------------------------- import

def import_leads(path, csv_path, *, mapping=None, delimiter=',', attestation=None, attested_by=None):
    """Existing importer into the ledger; optionally record the operator's consent attestation."""
    from app.importer import import_csv
    from app.policy import record_eligibility
    require((attestation is None) == (attested_by is None), 'mailer_attestation_requires_attribution')
    engine, root = open_ledger(path)
    try:
        result = import_csv(engine, Path(csv_path), mapping, delimiter)
        with engine.connect() as conn:
            batch = conn.execute(select(s.imports).where(s.imports.c.id == result['batch_id'])).mappings().one()
            rows = [dict(x) for x in conn.execute(select(s.import_rows).where(
                s.import_rows.c.batch_id == result['batch_id']).order_by(s.import_rows.c.row_number)).mappings()]
        result['errors'] = [{'row': x['row_number'], 'error': x['error']} for x in rows if x['status'] == 'error']
        recorded, kept = [], []
        if attestation is not None:
            _text(attestation, 1000); _text(attested_by, 255)
            day = time.strftime('%Y-%m-%d', time.gmtime())
            for row in rows:
                if row['status'] == 'error':
                    continue
                with engine.connect() as conn:
                    lead = conn.execute(select(s.leads).where(s.leads.c.id == row['lead_id'])).mappings().one()
                    decision = conn.execute(select(s.eligibility.c.decision).where(
                        s.eligibility.c.lead_id == lead['id'])).scalar_one()
                if decision != 'unknown':
                    kept.append({'email': lead['email_key'], 'decision': decision})
                    continue
                evidence = (f'Attestation by {attested_by}, recorded {day} (recording date, not the consent date): '
                            f'"{attestation}" Applies to contacts in {Path(csv_path).name} (sha256 {batch["sha256"]}), '
                            f'row {row["row_number"]}. '
                            'When and how consent was obtained is not recorded here; not independently verified.')
                record_eligibility(engine, lead['email_key'], 'eligible',
                                   'Consent attested by the operator for contacts in the imported CSV.', evidence, attested_by)
                recorded.append(lead['email_key'])
        result.update(eligibility_recorded=recorded, eligibility_unchanged=kept, emails_sent=0)
        return result
    finally:
        engine.dispose()


def import_draft(path, draft, previous=None):
    """Existing editorial import, reading the ledger's leads and evidence (read-only)."""
    from app.concepts import local_readonly_engine
    from app.draft_import import import_draft as run
    path = Path(path or default_database()).resolve()
    root = _root_of(path)
    manifest(path)
    engine = local_readonly_engine('sqlite:///' + str(path))
    try:
        return run(engine, draft, root=root, previous=previous)
    finally:
        engine.dispose()


# ---------------------------------------------------------------- render and approve

def final_body(text, config):
    """The materializer's exact text rule (verified again after materialization)."""
    if 'signature' in config:
        from app.signature import with_contacts
        return with_contacts(text) + '\n' + config['postal_address'] + '\n' + config['opt_out_text'] + '\n'
    return text.rstrip('\n') + '\n\n' + config['postal_address'] + '\n' + config['opt_out_text'] + '\n'


SUBSTANCE = ('to', 'from', 'reply_to', 'subject', 'body_text', 'mockup_intro', 'image_mode', 'assets', 'signature_sha256')


def _substance(message):
    # Included images are part of what is reviewed and approved, not only the text.
    from app.visual_email import asset_metadata
    signature = message.get('signature')
    return {'to': email_address(message['to'])[1], 'from': message['from'], 'reply_to': message.get('reply_to'),
            'subject': message['subject'], 'body_text': message['body_text'], 'mockup_intro': message.get('mockup_intro'),
            'image_mode': message.get('image_mode', 'text_only'), 'assets': asset_metadata(message.get('assets', [])),
            'signature_sha256': signature['sha256'] if signature else None}


def _mockups(config, package_id, manifest_sha, root):
    """Exactly the inline images the materializer attaches: a raster bundle made from this package's own mockups."""
    if config.get('image_mode') != 'visual':
        return []
    from app.raster import load_bundle
    return load_bundle(config['raster_bundle_id'], config['raster_manifest_sha256'], package_id, manifest_sha, root)[1]


def message_config(config, raster):
    """The sender configuration for one message: a package's own raster bundle switches it to inline images."""
    if raster is None:
        return config
    require(isinstance(raster, dict) and set(raster) == {'raster_bundle_id', 'raster_manifest_sha256'}
            and all(isinstance(v, str) for v in raster.values()), 'mailer_raster_invalid')
    return {**config, 'image_mode': 'visual', **raster}


def _successors(package_id, root):
    """Newer packages that name this one as their previous version (the package supersession link)."""
    found = []
    for path in sorted((Path(root) / 'output/concepts').glob('*/manifest.json')):
        try:
            other = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        if isinstance(other, dict) and other.get('previous_package_id') == package_id:
            found.append(path.parent.name)
    return found


def _other_mockups(lead_id, package_id, root):
    """Packages for the same lead that hold mockups this message does not include."""
    found = []
    for path in sorted((Path(root) / 'output/concepts').glob('*/manifest.json')):
        try:
            other = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        if (isinstance(other, dict) and (other.get('lead') or {}).get('id') == lead_id and path.parent.name != package_id
                and any((path.parent / name).is_file() for name in ('desktop.svg', 'concept.svg'))):
            found.append(path.parent.name)
    return found


def _sendable_campaign(policy):
    """Registered commercial campaigns, or a requested test bound to the one recipient who asked for it."""
    return policy['explicit'] and policy['purpose'] in {'commercial', 'requested_test'}


def _contacted(conn, lead, campaign=None):
    from app.campaigns import campaign_policy
    policy = campaign_policy(conn, campaign) if campaign is not None else None
    if policy and policy['explicit'] and policy['purpose'] == 'requested_test' and policy['recipient'] == lead['email_key']:
        # The recipient asked for this message; targeting binds the campaign to this unresearched recipient alone.
        return []
    rows = conn.execute(select(s.outbox.c.campaign, s.attempts.c.state).select_from(
        s.attempts.join(s.outbox, s.attempts.c.outbox_id == s.outbox.c.id)).where(
        s.outbox.c.recipient == lead['email_key'], s.attempts.c.state.in_(['accepted', 'pending', 'unknown']))).all()
    return [f'Already contacted in campaign {c} (attempt {state}); never resent automatically.'
            for c, state in rows if c != campaign]


def _entry(conn, campaign, config, package_id, root):
    from app.concepts import package_status, verify_package
    from app.materialization import email_readiness
    from app.policy import blocked_reasons
    manifest_, manifest_sha = verify_package(package_id, root)
    preview = json.loads((Path(root) / 'output/concepts' / package_id / 'email-preview.json').read_bytes())
    lead = dict(conn.execute(select(s.leads).where(s.leads.c.id == manifest_['lead']['id'])).mappings().one())
    blockers = []
    try:
        mockups = _mockups(config, package_id, manifest_sha, root)
    except (ValueError, OSError, KeyError, TypeError):
        mockups = []
        blockers.append("Visual mode needs a raster bundle made from this package's own mockups; none matches.")
    message = {'to': lead['email_key'], 'from': config['from_email'], 'reply_to': config.get('reply_to'),
               'subject': preview['subject'], 'body_text': final_body(preview['body_text'], config),
               'signature': config.get('signature'), 'image_mode': config.get('image_mode', 'text_only'), 'assets': mockups}
    from app.signature import signed_layout
    intro = (manifest_.get('mockups') or {}).get('intro')
    if intro and mockups and (config.get('signature') or signed_layout(preview['body_text'])):
        message['mockup_intro'] = intro  # HTML part only, as the materializer adds it.
    visuals = json.loads((Path(root) / 'output/concepts' / package_id / 'config.json').read_bytes()).get('visuals', {}) \
        if (Path(root) / 'output/concepts' / package_id / 'config.json').is_file() else {}
    if manifest_.get('template') == 'editorial-visual-v1' and config.get('image_mode') != 'visual':
        blockers.append("This package's mockups are part of its approved content; render it with its raster bundle "
                        "(mail-render --raster) so they are sent.")
    successors = _successors(package_id, root)
    if successors:
        blockers.append('Superseded by newer package ' + ', '.join(successors) + '; review that version instead.')
    entry = {'lead_id': lead['id'], 'company': lead['company'], 'package_id': package_id,
             'manifest_sha256': manifest_sha, **_substance(message),
             'package_mockups': sorted(x for x in manifest_['files'] if x in {'desktop.svg', 'mobile.svg', 'concept.svg'}),
             'package_email_inclusion': visuals.get('email_inclusion'),
             'mockup_description': (manifest_.get('mockups') or {}).get('description'),
             'mockups_elsewhere': _other_mockups(lead['id'], package_id, root)}
    entry['content_sha256'] = _hash(_json({k: entry[k] for k in ('package_id', 'manifest_sha256', *SUBSTANCE)}))
    entry['_mockup_data'] = mockups
    if manifest_['lead'].get('revision') != lead['revision']:
        blockers.append('Lead changed since this package was made; prepare a new package.')
    reviews = package_status(package_id, root)['reviews']
    if reviews and reviews[-1]['decision'] != 'approved':
        blockers.append(f"Package review decision is {reviews[-1]['decision']}.")
    blockers += blocked_reasons(conn, lead, campaign=campaign, root=root)
    blockers += _contacted(conn, lead, campaign)
    entry['blockers'] = list(dict.fromkeys(blockers))
    return entry


def _sender(config, root):
    from app.materialization import _sender_config
    from app.signature import load_signature
    _, issues = _sender_config(config)
    require(not issues, 'mailer_sender_configuration_invalid: ' + ', '.join(issues))
    return load_signature(config['signature'], root) if 'signature' in config else None


def _html(body_text, mockups, signature, image_mode, intro=None):
    """The materializer's HTML part for these exact images (see materialization._message)."""
    from app.signature import signed_html, signed_layout
    from app.visual_email import addressed_sections, visual_html
    if signature is not None or signed_layout(body_text):
        return signed_html(body_text, mockups, signature, intro)
    if image_mode == 'visual':
        return visual_html(body_text, mockups)
    return '<!doctype html><html lang="en"><head><meta charset="utf-8"></head><body>' + ''.join(
        addressed_sections(body_text)) + '</body></html>'


def render(path, campaign, config, package_ids, output=None, rasters=None):
    """One private review artifact plus the exact batch file that approval binds.

    rasters maps a package id to its own raster bundle ({raster_bundle_id, raster_manifest_sha256});
    those messages carry the package's mockups as inline images, the rest follow the sender configuration.
    """
    from app.campaigns import campaign_policy
    from app.concepts import CSP
    link = identity.load().website
    require(isinstance(package_ids, list) and package_ids and len(set(package_ids)) == len(package_ids), 'mailer_packages_required')
    rasters = rasters or {}
    require(isinstance(rasters, dict) and set(rasters) <= set(package_ids), 'mailer_raster_for_unlisted_package')
    engine, root = open_ledger(path)
    try:
        signature = _sender(config, root)
        for package_id in rasters:
            _sender(message_config(config, rasters[package_id]), root)
        with engine.connect() as conn:
            policy = campaign_policy(conn, campaign)
            require(_sendable_campaign(policy), 'mailer_campaign_not_registered')
            entries = []
            for package_id in package_ids:
                entry = _entry(conn, campaign, message_config(config, rasters.get(package_id)), package_id, root)
                entries.append({**entry, 'raster': rasters.get(package_id)})
        require(len({x['to'] for x in entries}) == len(entries), 'mailer_duplicate_recipient_in_batch')
    finally:
        engine.dispose()
    data = {x['package_id']: x.pop('_mockup_data') for x in entries}
    batch = {'version': 1, 'campaign': campaign, 'created_at': int(time.time()), 'sender_config': config, 'messages': entries}
    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    target = Path(output) if output else folder(root) / 'reviews' / f'{campaign}-{stamp}-{uuid.uuid4().hex[:6]}'
    target.mkdir(parents=True, exist_ok=False)
    write_json(target / 'batch.json', batch)
    e = lambda value: html.escape(str(value), quote=True)
    inline = 'inline image in the HTML part (Content-ID {}); not a file attachment and not a web link'
    blocks = []
    for number, x in enumerate(entries, 1):
        mockups = data[x['package_id']]
        rendered = _html(x['body_text'], mockups, signature, x['image_mode'], x['mockup_intro'])
        for asset in mockups + ([signature] if signature is not None else []):
            rendered = rendered.replace('cid:' + asset['cid'], 'data:image/png;base64,' + asset['data_base64'])
        assets = [f'<li>Mockup {e(a["filename"])} ({a["width"]}x{a["height"]}, {a["bytes"]} bytes, sha256 {e(a["sha256"])}): '
                  f'{e(inline.format(a["cid"]))}. Alt text: {e(a["alt"])}</li>' for a in x['assets']]
        if x['assets'] and x['raster']:
            assets.insert(0, f'<li>Mockups from this package (raster bundle {e(x["raster"]["raster_bundle_id"])})'
                             + (f': {e(x["mockup_description"])}' if x['mockup_description'] else '') + '</li>')
        if not x['assets']:
            assets.append('<li><b>Mockup: none.</b> ' + (
                f'This package contains no mockup (its visuals setting is email_inclusion={e(x["package_email_inclusion"])}), '
                'so no mockup is sent.' if not x['package_mockups'] else
                'This package has mockups, but the sender configuration is text-only, so none is sent.') + '</li>')
        if signature is not None:
            assets.append(f'<li>Signature banner {e(signature["filename"])} ({signature["width"]}x{signature["height"]}, '
                          f'sha256 {e(signature["sha256"])}): {e(inline.format(signature["cid"]))}; the banner links to '
                          f'{e(link)}.</li>')
        if x['mockup_intro']:
            assets.append(f'<li>HTML part only, directly above the mockups: "{e(x["mockup_intro"])}". '
                          'The plain-text part does not mention the mockups.</li>')
        assets.append('<li>Plain-text part: text only, no images. No other attachments.</li>')
        if x['mockups_elsewhere']:
            assets.append('<li>Not included: other packages for this lead hold mockups ('
                          + ', '.join(e(p) for p in x['mockups_elsewhere']) + '); they are not part of this message.</li>')
        issues = ''.join(f'<li>{e(b)}</li>' for b in x['blockers']) or '<li>None found</li>'
        blocks.append(f'<section><h2>{number}. {e(x["company"])}</h2><p><b>To:</b> {e(x["to"])}<br><b>From:</b> {e(x["from"])}'
                      f'<br><b>Reply-To:</b> {e(x["reply_to"] or "(none)")}<br><b>Subject:</b> {e(x["subject"])}</p>'
                      f'<p><b>Blocking issues:</b></p><ul>{issues}</ul>'
                      f'<p><b>Images and attachments the recipient receives:</b></p><ul>{"".join(assets)}</ul>'
                      f'<p><b>Exact plain text (including footer):</b></p><pre>{e(x["body_text"])}</pre>'
                      f'<p><b>HTML part as sent (inline images shown in place):</b></p><div class="mail">{rendered}</div>'
                      f'<p class="meta">Package {e(x["package_id"])} · content {e(x["content_sha256"])} '
                      '(binds text, image mode, every included image and the signature)</p></section>')
    page = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="{CSP}">'
            f'<title>Batch review: {e(campaign)}</title><style>body{{font-family:sans-serif;max-width:900px;margin:auto;padding:16px}}'
            'pre{white-space:pre-wrap;background:#f6f6f6;padding:12px}.mail{border:1px solid #ccc;padding:12px}.meta{color:#666;font-size:12px}'
            f'section{{border-top:2px solid #333;margin-top:24px}}</style></head><body><h1>Batch review: {e(campaign)}</h1>'
            f'<p>{len(entries)} message(s); {sum(not x["blockers"] for x in entries)} without blocking issues. Approval is recorded only '
            'with mail-approve and binds this exact text and these exact images. Sending requires a separate explicit mail-send --execute run within '
            'configured limits.</p>' + ''.join(blocks) + '</body></html>')
    (target / 'review.html').write_text(page, encoding='utf-8')
    return {'review_html': str(target / 'review.html'), 'batch_file': str(target / 'batch.json'), 'batch_sha256': digest(batch),
            'messages': [{'to': x['to'], 'company': x['company'], 'blockers': x['blockers']} for x in entries], 'emails_sent': 0}


def _selected(batch, recipients):
    require(isinstance(batch, dict) and batch.get('version') == 1 and isinstance(batch.get('messages'), list), 'mailer_batch_invalid')
    entries = batch['messages']
    if recipients is not None:
        wanted = {email_address(x)[1] for x in recipients}
        require(wanted <= {x['to'] for x in entries}, 'mailer_selection_outside_batch')
        entries = [x for x in entries if x['to'] in wanted]
    return entries


def _materialize_reviewed(engine, root, batch, item, reviewer, notes):
    """The reviewed message of one batch entry as an immutable outbox message (state held): re-check that nothing
    changed since review and nothing blocks it, record the package content review, materialize, and verify that the
    stored message is exactly what was reviewed. Returns (outcome, revision view or None when it stopped)."""
    from app.concepts import package_status, record_review
    from app.materialization import materialize_email
    from app.message_review import load_revisions, revision_view
    campaign = batch['campaign']
    config = message_config(batch['sender_config'], item.get('raster'))
    with engine.connect() as conn:
        current = _entry(conn, campaign, config, item['package_id'], root)
    if any(current[k] != item.get(k) for k in ('content_sha256', 'manifest_sha256', *SUBSTANCE)):
        return {'to': item['to'], 'result': 'changed_since_review', 'note': 'Render and review again.'}, None
    if current['blockers']:
        return {'to': item['to'], 'result': 'blocked', 'blockers': current['blockers']}, None
    reviews = package_status(item['package_id'], root)['reviews']
    latest = reviews[-1] if reviews else None
    if latest and latest['decision'] == 'approved' and latest['manifest_sha256'] == item['manifest_sha256']:
        package_review = latest['review_id']
    else:
        package_review = record_review(item['package_id'], 'approved', reviewer, notes, item['manifest_sha256'], root)['reviews'][-1]['review_id']
    made = materialize_email(engine, item['package_id'], package_review, config, campaign, 0, root)
    if not made.get('outbox_id'):
        return {'to': item['to'], 'result': 'blocked', 'blockers': made.get('readiness', {}).get('local_blockers', [])}, None
    outbox = made['outbox_id']
    view = revision_view(engine, outbox, root=root)
    with engine.connect() as conn:
        message = conn.execute(select(s.outbox).where(s.outbox.c.id == outbox)).mappings().one()
        actual = _substance(load_revisions(conn, message, root)[-1]['message'])
    if any(actual[k] != item.get(k) for k in SUBSTANCE):
        return {'to': item['to'], 'result': 'materialized_content_differs', 'outbox_id': outbox}, None
    return {'to': item['to'], 'outbox_id': outbox, 'created': made['created'], 'state': made['state'],
            'revision_id': view['revision_id'], 'final_message_sha256': view['final_message_sha256']}, view


def prepare_held(path, batch, reviewer, statement, recipients=None):
    """Turn reviewed batch messages into held outbox messages WITHOUT approving them for sending: the package content
    review is recorded and the exact message bytes are materialized and verified (state held), but no final-message
    approval, no send authorization and no mailer approval record is written. Sending them later still needs
    approve() (mail-approve) and every send gate. Repeating it returns the same messages."""
    _text(reviewer, 120); _text(statement, 1500)
    entries = _selected(batch, recipients)
    engine, root = open_ledger(path)
    results = []
    try:
        _sender(batch['sender_config'], root)
        notes = (f'Batch {digest(batch)[:16]} content reviewed by {reviewer} to prepare held messages (not an '
                 f'approval to send): {statement}')[:1000]
        for item in entries:
            made, view = _materialize_reviewed(engine, root, batch, item, reviewer, notes)
            if view is not None:
                made['result'] = 'held' if made['created'] else 'already_held'
                with engine.begin() as conn:
                    _log(conn, 'held_prepared', {'outbox_id': made['outbox_id'], 'to': item['to'],
                                                 'batch_sha256': digest(batch)})
            results.append(made)
    finally:
        engine.dispose()
    return {'batch_sha256': digest(batch), 'campaign': batch['campaign'], 'results': results,
            'held': sum(x['result'] in {'held', 'already_held'} for x in results), 'approved_to_send': 0,
            'emails_sent': 0}


def approve(path, batch, reviewer, statement, recipients=None, expires_days=30):
    """Record an explicitly given approval for selected exact messages of a reviewed batch."""
    from app import gmail_delivery as g
    from app.message_review import record_final_review, revision_view
    _text(reviewer, 120); _text(statement, 1500)
    require(type(expires_days) is int and 1 <= expires_days <= 90, 'mailer_approval_expiry_invalid')
    entries = _selected(batch, recipients)
    batch_sha = digest(batch)
    campaign, config = batch['campaign'], batch['sender_config']
    engine, root = open_ledger(path)
    results = []
    try:
        _sender(config, root)
        notes = f'Batch {batch_sha[:16]} approved by {reviewer}: {statement}'[:1000]
        for item in entries:
            made, view = _materialize_reviewed(engine, root, batch, item, reviewer, notes)
            if view is None:
                results.append(made); continue
            outbox = made['outbox_id']
            last = view['reviews'][-1] if view['reviews'] else None
            usable = last is not None and last['decision'] == 'approved' and revision_view(
                engine, outbox, view['revision_id'], last['id'], root=root)['final_approval_usable']
            final_id = last['id'] if usable else record_final_review(
                engine, outbox, view['revision_id'], view['final_message_sha256'], view['revision_sha256'], 'approved',
                reviewer, notes, previous_review_id=last['id'] if last else None, root=root)['review_record']['id']
            with engine.connect() as conn:
                prior = g.authorization_history(conn, view['revision_id'])
                current = _approval(conn, prior[-1]['id'], outbox) if prior and prior[-1]['decision'] == 'authorized' else None
                same_config = current is not None and _authorization_current(conn, prior[-1])
            if (current is not None and current['final_approval_id'] == final_id and time.time() < current['expires_at']
                    and same_config):
                # Reuse the valid recorded approval for identical content under the same mailbox configuration.
                authorization = current['authorization_id']
            else:
                authorization = g.authorize_test(engine, outbox, view['revision_id'], view['revision_sha256'],
                    view['final_message_sha256'], final_id, reviewer, notes,
                    previous_id=prior[-1]['id'] if prior else None, root=root)['authorization_id']
            with engine.begin() as conn:
                existing = conn.execute(select(s.mailer_approvals).where(
                    s.mailer_approvals.c.authorization_id == authorization)).mappings().one_or_none()
                if existing is None:
                    now = int(time.time())
                    record = {'authorization_id': authorization, 'outbox_id': outbox, 'revision_id': view['revision_id'],
                              'revision_sha256': view['revision_sha256'], 'mime_sha256': view['final_message_sha256'],
                              'final_approval_id': final_id, 'batch_sha256': batch_sha, 'reviewer': reviewer,
                              'statement': statement, 'to': item['to'], 'subject': item['subject'],
                              'expires_at': now + expires_days * 86400, 'created_at': now}
                    conn.execute(s.mailer_approvals.insert().values(
                        authorization_id=authorization, outbox_id=outbox, batch_sha256=batch_sha, reviewer=reviewer,
                        record_json=_json(record), record_sha256=_hash(_json(record)),
                        expires_at=record['expires_at'], created_at=now))
                    _log(conn, 'approved', {'outbox_id': outbox, 'to': item['to'], 'batch_sha256': batch_sha})
            results.append({'to': item['to'], 'result': 'approved' if existing is None else 'already_approved',
                            'outbox_id': outbox, 'authorization_id': authorization})
    finally:
        engine.dispose()
    return {'batch_sha256': batch_sha, 'campaign': campaign, 'results': results,
            'approved': sum(x['result'] in {'approved', 'already_approved'} for x in results), 'emails_sent': 0}


# ---------------------------------------------------------------- gates and queue

def _approval(conn, auth_id, outbox_id):
    row = conn.execute(select(s.mailer_approvals).where(s.mailer_approvals.c.authorization_id == auth_id)).mappings().one_or_none()
    if row is None or row['outbox_id'] != outbox_id:
        return None
    record = json.loads(row['record_json'])
    require(_hash(_json(record)) == row['record_sha256'] and record['authorization_id'] == auth_id, 'mailer_approval_tampered')
    return record


def send_gate(conn, message, auth_id, root):
    """Mailer-specific checks inside the existing coordinator's final gate."""
    from app.campaigns import campaign_policy
    from app.policy import blocked_reasons
    record = _approval(conn, auth_id, message['id'])
    require(record is not None and time.time() < record['expires_at'], 'mailer_approval_missing_or_expired')
    policy = campaign_policy(conn, message['campaign'])
    require(_sendable_campaign(policy), 'mailer_campaign_not_registered')
    lead = dict(conn.execute(select(s.leads).where(s.leads.c.id == message['lead_id'])).mappings().one())
    blocks = blocked_reasons(conn, lead, campaign=message['campaign'], root=root) + _contacted(conn, lead, message['campaign'])
    require(not blocks, 'mailer_recipient_blocked')


def retryable(conn, outbox_id):
    """Only attempts the provider definitively refused (or that never started) may be followed by another."""
    rows = conn.execute(select(s.attempts.c.state, s.gmail_attempts.c.result).select_from(
        s.attempts.outerjoin(s.gmail_attempts, s.gmail_attempts.c.attempt_id == s.attempts.c.id)).where(
        s.attempts.c.outbox_id == outbox_id)).all()
    return bool(rows) and all(state == 'failed' and result in RETRYABLE for state, result in rows)


def _queue(conn, campaign, root, verify=True):
    """Every first-step message of the campaign with its send status (each one fully verified unless verify=False;
    see _queue_items)."""
    return list(_queue_items(conn, campaign, root, verify))


def next_ready(conn, campaign, root):
    """The message the mailer sends next (the first 'ready' one in queue order), or None. Messages are verified one
    by one and the scan stops at the first sendable message, so the cost of a send no longer grows with the number of
    prepared messages waiting behind it; every check of that message is the same as in the full queue."""
    return next((x for x in _queue_items(conn, campaign, root) if x['status'] == 'ready'), None)


def _queue_items(conn, campaign, root, verify=True):
    """Each message's send status in queue order.

    verify=True (every send, the dry-run plan, mail-status, a message's own page) re-verifies each message completely:
    the whole revision history and stored content (the exact MIME message rebuilt and hashed) and the final review
    against the current package, signature, eligibility and targeting; about 0.1-0.2 s per message.
    verify=False (summary pages only) reports the RECORDED state: attempts, the current revision pointer, the send
    authorization and its approval record (integrity, expiry, pacing settings), suppressions, holds, mailbox events and
    earlier contact, without rebuilding any message. Its items carry recorded=True; a 'ready' there means every recorded
    gate passes, and the send path still verifies the exact content before submitting (it never uses this result)."""
    from app import gmail_delivery as g
    from app.message_review import load_revisions
    from app.policy import blocked_reasons
    now = time.time()
    # The rows are read first: no read cursor (and its SQLite lock) stays open while each message is verified, so
    # writers such as a mailbox read or an authorization are not kept waiting behind a long scan.
    messages = conn.execute(select(s.outbox).where(s.outbox.c.campaign == campaign, s.outbox.c.step == 0)
                            .order_by(s.outbox.c.created_at, s.outbox.c.recipient)).mappings().all()
    for message in messages:
        message = dict(message)
        item = {'outbox_id': message['id'], 'to': message['recipient'], 'reasons': []}
        if not verify:
            item['recorded'] = True
        attempts = conn.execute(select(s.attempts.c.state, s.gmail_attempts.c.result).select_from(
            s.attempts.outerjoin(s.gmail_attempts, s.gmail_attempts.c.attempt_id == s.attempts.c.id)).where(
            s.attempts.c.outbox_id == message['id']).order_by(s.attempts.c.attempt_number)).all()
        if attempts and not retryable(conn, message['id']):
            state, result = attempts[-1]
            item['status'] = {'accepted': 'accepted_by_gmail_api', 'failed': 'failed'}.get(state, 'unknown')
            item['result'] = result
            yield item; continue
        history = None
        try:
            if verify:
                history = load_revisions(conn, message, root)
                revision = history[-1]['revision']
            else:
                head = conn.execute(select(s.email_revision_heads.c.revision_id).where(
                    s.email_revision_heads.c.outbox_id == message['id'])).scalar_one_or_none()
                require(head is not None, 'message revision pointer missing')
                revision = {'id': head}
        except (ValueError, OSError, KeyError):
            item.update(status='unverifiable', reasons=['Stored draft or its artifacts could not be verified; not sendable.'])
            yield item; continue
        auths = g.authorization_history(conn, revision['id'])
        auth = auths[-1] if auths and auths[-1]['decision'] == 'authorized' else None
        record = _approval(conn, auth['id'], message['id']) if auth else None
        if record is None:
            item['status'] = 'pending_approval'; yield item; continue
        if now >= record['expires_at']:
            item['status'] = 'approval_expired'; yield item; continue
        if not _authorization_current(conn, auth):
            item['status'] = 'approval_invalid'
            item['reasons'] = ['The mailbox pacing settings changed after this approval; approve the message again.']
            yield item; continue
        lead = dict(conn.execute(select(s.leads).where(s.leads.c.id == message['lead_id'])).mappings().one())
        blocks = blocked_reasons(conn, lead, campaign=campaign, root=root) + _contacted(conn, lead, campaign)
        if blocks:
            suppressed = any(x.startswith(('Suppressed', 'Inherited suppression')) for x in blocks)
            item['status'] = 'suppressed' if suppressed else 'held'
            item['reasons'] = blocks; yield item; continue
        try:
            if verify:
                g.exact_message(conn, message, revision['id'], record['final_approval_id'], root, history=history)
        except ValueError:
            item['status'] = 'approval_invalid'
            item['reasons'] = ['Approved content, package, eligibility or evidence changed; render and approve again.']
            yield item; continue
        item.update(status='ready', authorization_id=auth['id'], retry_after_refusal=bool(attempts))
        yield item


def _global(conn, config):
    row = conn.execute(select(s.gmail_control)).mappings().one()
    blocks = []
    if row['paused']:
        reason = conn.execute(select(s.mailer_log.c.detail_json).where(s.mailer_log.c.kind == 'paused')
                              .order_by(s.mailer_log.c.created_at.desc())).scalar()
        blocks.append('paused' + (': ' + json.loads(reason).get('reason', '') if reason else ''))
    if row['review_hold']:
        blocks.append('mailbox_review_hold')
    unresolved = conn.execute(select(s.attempts.c.id).where(s.attempts.c.state.in_(['pending', 'unknown']))).scalars().all()
    if unresolved:
        blocks.append('unresolved_attempts: ' + ', '.join(unresolved) + ' (reconcile with mail-reconcile; never resent automatically)')
    now = int(time.time())
    daily = conn.execute(select(func.count()).select_from(s.gmail_attempts).where(s.gmail_attempts.c.reserved_at > now - 86400)).scalar_one()
    window = conn.execute(select(func.count()).select_from(s.gmail_attempts).where(
        s.gmail_attempts.c.reserved_at > now - config['window_seconds'])).scalar_one()
    # daily_limit 0: no local daily count cap; daily_remaining is then None (unlimited), never 0.
    return row, blocks, {'daily_remaining': max(0, config['daily_limit'] - daily) if config['daily_limit'] else None,
                         'daily_unlimited': not config['daily_limit'], 'sent_last_24h': daily,
                         'window_remaining': max(0, config['window_limit'] - window)}


def _poll_state(conn, row, config):
    running = conn.execute(select(s.gmail_poll_runs.c.id).where(s.gmail_poll_runs.c.state == 'running')).first()
    if row['last_poll_at'] is None or running:
        return 'incomplete' if running else 'not_polled'
    return 'fresh' if time.time() - row['last_poll_at'] <= config['poll_max_age_seconds'] else 'stale'


# ---------------------------------------------------------------- execution

class MailerService(GmailRESTService):
    """The existing single-request REST transport, opened only inside an explicit mailer run."""
    MODE = 'gmail-mailer'

    def __init__(self, token_file, *, allow_send=False, **kwargs):
        super().__init__(token_file, enabled=True, **kwargs)
        self.allow_send = allow_send

    def guard(self):
        if os.getenv('SEND_MODE', 'dry-run') != self.MODE or not self.enabled:
            raise ValueError('Mailer Gmail access exists only inside an explicit --execute run.')

    def _execute(self, collection, method, params):
        self.guard()
        if (collection, method) == ('messages', 'send') and not self.allow_send:
            raise RESTError()
        return self._perform(collection, method, params)


def gmail_api(token_file, *, allow_send):
    from app.gmail_api import GmailAPI
    return GmailAPI(MailerService(token_file, allow_send=allow_send), enabled=True)


@contextlib.contextmanager
def _execution(config):
    old = os.environ.get('SEND_MODE')
    require(old in {None, 'dry-run'}, 'mailer_start_in_dry_run_required')
    os.environ['SEND_MODE'] = 'dry-run' if config['evidence_kind'] == 'mocked-api' else MailerService.MODE
    try:
        yield
    finally:
        if old is None:
            os.environ.pop('SEND_MODE', None)
        else:
            os.environ['SEND_MODE'] = old


def _poll(engine, api, root, rounds=3):
    """Bounded mailbox read (existing poller), then recipient relevance. Never sends."""
    from app.gmail_mailbox import poll_mailbox
    from app.gmail_delivery import control
    outcome = None
    for _ in range(rounds):
        outcome = poll_mailbox(engine, api, root, max_pages=20)
        with engine.connect() as conn:
            row, config = control(conn, root)
            if _poll_state(conn, row, config) == 'fresh':
                break
    counts = scan(engine, root)
    with engine.begin() as conn:
        row, config = control(conn, root)
        state = _poll_state(conn, row, config)
        _log(conn, 'poll', {'poll_state': outcome['poll_state'], 'coverage': state, 'new_events': counts})
    return {'poll_state': outcome['poll_state'], 'coverage': state, 'history_id': row['history_id'], 'new_events': counts}


def poll(path, api):
    engine, root = open_ledger(path)
    try:
        from app.gmail_delivery import control
        with engine.connect() as conn:
            _, config = control(conn, root)
        with _execution(config):
            result = _poll(engine, api, root)
        if result['coverage'] != 'fresh':
            result['next'] = 'Mailbox reconciliation is incomplete; run mail-poll again. Sending stays blocked until it completes.'
        return {**result, 'emails_sent': 0}
    finally:
        engine.dispose()


def _set_enabled(engine, enabled, root):
    from app.gmail_delivery import control
    with engine.begin() as conn:
        control(conn, root)
        conn.execute(s.gmail_control.update().where(s.gmail_control.c.id == 1).values(enabled=int(enabled)))


def send(path, campaign, *, limit=1, execute=False, api=None, operator=None, sleep=time.sleep, expect=None):
    """Dry-run plan by default. With execute=True: poll, gate and submit at most `limit` messages.

    expect: the outbox id the caller checked just before (automatic campaigns); when the next ready message is a
    different one (or the caller found none), nothing is submitted and the run stops with 'queue_changed'."""
    from app import gmail_delivery as g
    from app.gmail_api import GmailAPIError
    require(type(limit) is int and 1 <= limit <= 500, 'mailer_limit_invalid')
    engine, root = open_ledger(path)
    try:
        with engine.connect() as conn:
            _, config = g.control(conn, root)
            row, blocks, quota = _global(conn, config)
            coverage = _poll_state(conn, row, config)
        if not execute:
            with engine.connect() as conn:
                queue = _queue(conn, campaign, root)
            ready = [x for x in queue if x['status'] == 'ready']
            budget = limit if quota['daily_remaining'] is None else min(limit, quota['daily_remaining'])
            return {'mode': 'dry-run', 'campaign': campaign, 'submissions': 0, 'gmail_requests': 0,
                    'global_blockers': blocks, 'mailbox_coverage': coverage, 'quota': quota,
                    'would_poll_first': coverage != 'fresh',
                    'would_send': [x['to'] for x in ready[:budget]] if not blocks else [],
                    'queue': queue, 'note': 'Dry run: no Gmail access, no token read, no database change.'}
        require(api is not None and isinstance(operator, str) and operator.strip(), 'mailer_explicit_execution_required')
        results, stop = [], None
        interval = math.ceil(config['window_seconds'] / config['window_limit'])
        with _execution(config):
            for number in range(limit):
                with engine.connect() as conn:
                    row, blocks, quota = _global(conn, config)
                    coverage = _poll_state(conn, row, config)
                if blocks:
                    stop = blocks; break
                if quota['daily_remaining'] is not None and not quota['daily_remaining']:
                    stop = ['daily_limit_reached']; break
                if coverage != 'fresh':
                    # A read can only add stops, never make a message sendable: with nothing ready, Gmail is not read.
                    with engine.connect() as conn:
                        if next_ready(conn, campaign, root) is None:
                            stop = ['nothing_ready']; break
                    read = _poll(engine, api, root)
                    if read['coverage'] != 'fresh':
                        stop = ['mailbox_reconciliation_incomplete: ' + read['poll_state']]; break
                with engine.connect() as conn:
                    item = next_ready(conn, campaign, root)
                if item is None:
                    stop = ['nothing_ready']; break
                if expect is not None and item['outbox_id'] != expect:
                    stop = ['queue_changed: the next ready message is not the one checked before this run; '
                            'nothing was submitted']; break
                _set_enabled(engine, True, root)
                try:
                    outcome = g.dispatch(engine, item['outbox_id'], item['authorization_id'], str(uuid.uuid4()), api, root)
                except GmailAPIError as exc:
                    with engine.connect() as conn:
                        latest = conn.execute(select(s.attempts.c.id, s.attempts.c.state).where(
                            s.attempts.c.outbox_id == item['outbox_id']).order_by(s.attempts.c.attempt_number.desc())).first()
                    outcome = {'attempt_id': latest[0], 'state': latest[1], 'provider_status': exc.status,
                               **({'retry_after': exc.retry_after} if type(exc.retry_after) is int else {})}
                except g.GmailBlocked as exc:
                    stop = ['gate_refused: ' + str(exc)]; break
                finally:
                    _set_enabled(engine, False, root)
                results.append({'to': item['to'], 'attempt_id': outcome['attempt_id'], 'state': outcome['state'],
                                **({'provider_status': outcome['provider_status']} if 'provider_status' in outcome else {}),
                                **({'retry_after': outcome['retry_after']} if 'retry_after' in outcome else {})})
                with engine.begin() as conn:
                    _log(conn, 'attempt', {'operator': operator, **results[-1]})
                    if outcome.get('provider_status') in ACCOUNT_STOP:
                        _log(conn, 'paused', {'reason': f"Gmail refused with HTTP {outcome['provider_status']}; "
                                              'check authorization, sending limits or account restrictions before resuming.'})
                if outcome['state'] == 'unknown' or outcome.get('provider_status') in ACCOUNT_STOP:
                    stop = ['stopped_after_' + outcome['state']]; break
                if number + 1 < limit:  # a one-message run (automatic campaigns) never scans the queue again
                    with engine.connect() as conn:
                        more = next_ready(conn, campaign, root) is not None
                    if more:
                        sleep(interval)
    finally:
        engine.dispose()
    summary = {k: sum(x['state'] == k for x in results) for k in ('accepted', 'failed', 'unknown')}
    return {'mode': 'execute', 'campaign': campaign, 'submissions': len(results), 'results': results, 'outcomes': summary,
            'stopped': stop, 'delivery': 'Accepted by the Gmail API is not confirmed Inbox delivery.'}


def reconcile(path, attempt_id, api, operator, notes):
    """Existing Sent search for one unresolved attempt; never resubmits."""
    from app.gmail_delivery import control
    from app.gmail_mailbox import reconcile as run
    engine, root = open_ledger(path)
    try:
        with engine.connect() as conn:
            _, config = control(conn, root)
        with _execution(config):
            result = run(engine, attempt_id, api, operator, notes, root)
        scan(engine, root)
        return {**result, 'emails_sent': 0}
    finally:
        engine.dispose()


def pause(path, reason, operator):
    from app.gmail_delivery import control
    _text(reason, 1000); _text(operator, 255)
    engine, root = open_ledger(path)
    try:
        with engine.begin() as conn:
            control(conn, root)
            conn.execute(s.gmail_control.update().where(s.gmail_control.c.id == 1).values(paused=1, enabled=0))
            _log(conn, 'paused', {'reason': reason, 'operator': operator})
        return status(path)
    finally:
        engine.dispose()


def suppress(path, target, reason, operator, scope='email'):
    """Persistent ledger suppression (the existing policy rule); only ever stops contact, never releases one."""
    from app.normalize import public_url
    from app.policy import suppress as add
    _text(reason, 2000); _text(operator, 255)
    require(scope in {'email', 'domain'}, 'mailer_suppression_scope_invalid')
    key = email_address(target)[1] if scope == 'email' else public_url(target)[1]
    require(bool(key), 'mailer_suppression_target_invalid')
    engine, root = open_ledger(path)
    try:
        add(engine, target, reason, scope)
        with engine.begin() as conn:
            _log(conn, 'suppressed', {'scope': scope, 'target': key, 'reason': reason, 'operator': operator})
        return {'suppressed': True, 'scope': scope, 'target': key, 'emails_sent': 0,
                'note': 'Suppressions survive imports, approvals and campaign changes; nothing here removes one.'}
    finally:
        engine.dispose()


def resume(path, operator, notes):
    from app.gmail_delivery import control
    _text(operator, 255); _text(notes, 1000)
    engine, root = open_ledger(path)
    try:
        with engine.begin() as conn:
            control(conn, root)
            conn.execute(s.gmail_control.update().where(s.gmail_control.c.id == 1).values(paused=0))
            _log(conn, 'resumed', {'operator': operator, 'notes': notes})
        return status(path)
    finally:
        engine.dispose()


# ---------------------------------------------------------------- mailbox pacing
PACING_HELP = {
    'daily_limit': 'Messages this mailbox may submit in any 24 hours, across all campaigns; 0 = no local daily count '
                   'cap (the pacing window and Gmail\'s own limits still apply).',
    'window_limit': 'Messages allowed inside one pacing window, across all campaigns.',
    'window_seconds': 'Length of the pacing window; together with the count it sets the closest spacing.',
    'poll_max_age_seconds': 'How recent the last mailbox read must be before a send (a stale view is read first).',
}


def mailbox_status(path=None):
    """The mailbox-wide part of status() (paused, blockers, limits, quota, read coverage) without verifying any
    campaign's messages: the Automatic campaigns page refreshes every few seconds and needs only this."""
    from app.gmail_delivery import control
    with reading_ledger(path) as (conn, root):
        row, config = control(conn, root)
        _, blocks, quota = _global(conn, config)
        coverage = _poll_state(conn, row, config)
    return {'paused': bool(row['paused']), 'enabled': bool(row['enabled']), 'global_blockers': blocks,
            'mailbox': {'coverage': coverage, 'history_id': row['history_id'],
                        'last_poll_age_seconds': int(time.time() - row['last_poll_at']) if row['last_poll_at'] else None},
            'limits': {k: config[k] for k in LIMITS}, 'quota': quota, 'emails_sent': 0}


def pacing(path=None):
    """The mailbox-wide pacing in force, how much of it is used now, and when the next submission is allowed by it."""
    from app.gmail_delivery import control
    with reading_ledger(path) as (conn, root):
        row, config = control(conn, root)
        return pacing_state(conn, row, config)


def pacing_state(conn, row, config, now=None):
    now = now or time.time()
    reserved = sorted(conn.execute(select(s.gmail_attempts.c.reserved_at).where(
        s.gmail_attempts.c.reserved_at > now - 86400)).scalars(), reverse=True)
    in_window = [x for x in reserved if x > now - config['window_seconds']]
    allowed, binding = now, None
    if len(in_window) >= config['window_limit']:
        allowed, binding = reserved[config['window_limit'] - 1] + config['window_seconds'], 'mailbox_window'
    if config['daily_limit'] and len(reserved) >= config['daily_limit'] \
            and reserved[config['daily_limit'] - 1] + 86400 > allowed:
        allowed, binding = reserved[config['daily_limit'] - 1] + 86400, 'mailbox_daily'
    return {'limits': {k: config[k] for k in LIMITS}, 'bounds': {k: {'min': v[0], 'max': v[1]} for k, v in LIMITS.items()},
            'help': PACING_HELP, 'spacing_seconds': math.ceil(config['window_seconds'] / config['window_limit']),
            'daily_unlimited': not config['daily_limit'],
            'sent_last_24h': len(reserved), 'sent_in_window': len(in_window),
            'next_allowed_at': allowed if binding else None, 'binding': binding,
            'last_poll_at': row['last_poll_at'], 'paused': bool(row['paused']), 'config_sha256': row['config_sha256']}


def set_limits(path, values, operator, reason):
    """Change the mailbox-wide pacing (the four values of LIMITS) as a new, logged configuration. Under the mailbox's
    operation lock, never while an attempt is pending or unknown. The configuration hash changes, so a send approval
    recorded under the previous values is no longer usable (each message is approved again; automatic campaigns
    re-authorize under their policy). Sends nothing; provider limits still apply on top of these values."""
    from app import gmail_delivery as g
    _text(operator, 255); _text(reason, 1000)
    require(isinstance(values, dict) and values and set(values) <= set(LIMITS), 'mailer_limits_invalid')
    for key, value in values.items():
        low, high = LIMITS[key]
        require(type(value) is int and low <= value <= high,
                f'mailer_limits_out_of_bounds: {key} is a whole number from {low} to {high}')
    engine, root = open_ledger(path)
    try:
        manifest_path = Path(engine.url.database).resolve().parent / 'mail.json'
        with g.operation(engine, root):
            original = manifest_path.read_bytes()
            try:
                with engine.begin() as conn:
                    row, config = g.control(conn, root)
                    require(conn.execute(select(s.attempts.c.id).where(s.attempts.c.state.in_(['pending', 'unknown'])))
                            .first() is None, 'mailer_limits_unresolved_attempts: reconcile the open attempt first')
                    changed = {k: v for k, v in values.items() if config[k] != v}
                    if not changed:
                        return {'changed': False, **pacing_state(conn, row, config)}
                    new = {**config, **changed}
                    new_sha, now = _hash(_json(new)), int(time.time())
                    wrapped = json.loads(original)
                    record = wrapped['record']
                    require(digest(record) == wrapped['sha256'] and record['config_sha256'] == row['config_sha256'],
                            'mailer_manifest_invalid')
                    record = {**record, 'config_sha256': new_sha,
                              'config_history': [*record.get('config_history', []),
                                                 {'from': row['config_sha256'], 'to': new_sha, 'changed': changed,
                                                  'by': operator, 'reason': reason, 'at': now}]}
                    conn.execute(s.gmail_control.update().where(s.gmail_control.c.id == 1).values(
                        config_json=_json(new), config_sha256=new_sha))
                    _log(conn, 'limits_changed', {'operator': operator, 'reason': reason, 'from_sha256': row['config_sha256'],
                                                  'to_sha256': new_sha, 'before': {k: config[k] for k in changed},
                                                  'after': changed})
                    write_json(manifest_path, {'record': record, 'sha256': digest(record)})
            except BaseException:
                if manifest_path.read_bytes() != original:
                    write_json(manifest_path, json.loads(original))  # the database change did not commit
                raise
        with engine.connect() as conn:
            row, config = g.control(conn, root)
            state = pacing_state(conn, row, config)
            campaigns = sorted(x['campaign'] for x in (json.loads(r) for r in conn.execute(
                select(s.campaign_targeting.c.record_json)).scalars()) if x.get('purpose') == 'commercial')
            stale = sum(item['status'] == 'approval_invalid' for name in campaigns for item in _queue(conn, name, root))
        return {'changed': True, 'changed_values': changed, 'approvals_to_renew': stale, **state, 'emails_sent': 0}
    finally:
        engine.dispose()


def _authorization_current(conn, auth):
    """Whether a recorded send authorization was made under the mailbox configuration in force now."""
    record = json.loads(auth['record_json'])
    current = conn.execute(select(s.gmail_control.c.config_sha256)).scalar_one()
    return record.get('config_sha256') == current


# ---------------------------------------------------------------- status

def status(path=None, campaign=None, verify=True):
    """Mailbox-wide state and each campaign's queue. verify=False: the recorded queue state for summary pages (see
    _queue_items); mail-status and every send path verify each message."""
    from app.campaigns import campaign_policy
    from app.gmail_delivery import control
    with reading_ledger(path) as (conn, root):
        row, config = control(conn, root)
        _, blocks, quota = _global(conn, config)
        # Registered commercial campaigns only; inherited pilot test campaigns stay in their own records.
        campaigns = [campaign] if campaign else sorted(
            x['campaign'] for x in (json.loads(r) for r in conn.execute(select(s.campaign_targeting.c.record_json)).scalars())
            if x.get('purpose') == 'commercial')
        report = {}
        for name in campaigns:
            # Stored registration, so callers verify a campaign instead of assuming it from local files.
            policy = campaign_policy(conn, name)
            queue = _queue(conn, name, root, verify)
            counts = {}
            for item in queue:
                counts[item['status']] = counts.get(item['status'], 0) + 1
            report[name] = {'registered': policy['explicit'],
                            'configuration': {k: policy[k] for k in ('purpose', 'target_countries', 'reviewer',
                                                                     'evidence', 'record_sha256')}
                            if policy['explicit'] else None,
                            'counts': counts, 'remaining': counts.get('ready', 0),
                            'messages': [{k: x[k] for k in ('to', 'status', 'reasons', 'result') if k in x} for x in queue]}
        events = {}
        for kind, count in conn.execute(select(s.mailer_events.c.kind, func.count()).group_by(s.mailer_events.c.kind)):
            events[kind] = count
        leads = {x['id']: dict(x) for x in conn.execute(select(s.leads)).mappings()}
        targets = [leads[x] for x in set(conn.execute(select(s.outbox.c.lead_id).where(
            s.outbox.c.campaign.in_(campaigns))).scalars()) if x in leads]
        related_ids = {e['event_id'] for found in related_index(conn, targets).values() for e in found}
        informational = sum(x not in related_ids for x in conn.execute(select(s.mailer_events.c.event_id).where(
            s.mailer_events.c.kind.in_(['message', 'delivery_report']))).scalars())
        stops = {'suppressions': conn.execute(select(func.count()).select_from(s.suppressions)).scalar_one(),
                 'contact_holds': conn.execute(select(func.count()).select_from(s.gmail_contact_holds)).scalar_one()}
        coverage = _poll_state(conn, row, config)
    return {'ledger': str(stored_path(config['database'], root)), 'paused': bool(row['paused']), 'enabled': bool(row['enabled']),
            'global_blockers': blocks, 'mailbox': {'coverage': coverage, 'history_id': row['history_id'],
            'last_poll_age_seconds': int(time.time() - row['last_poll_at']) if row['last_poll_at'] else None},
            'limits': {k: config[k] for k in LIMITS}, 'quota': quota, 'campaigns': report,
            'mailbox_events': {'by_kind': events, 'related_pending_review': len(related_ids),
                               'informational_unrelated': informational},
            'stops': stops, 'delivery': 'Gmail API acceptance only; Inbox placement is not observed.', 'emails_sent': 0}
