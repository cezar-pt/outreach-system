"""The everyday dashboard workflow: CSV upload -> campaign -> email template -> Start, the signature, and deletion.

This module only arranges existing services; it adds no contact store, scheduler or mailer.

Upload. An uploaded CSV is read with the importer's own column rule and row validation (app/importer.py) WITHOUT
writing anything: the preview counts usable rows, rows repeated in the file, invalid rows (with a plain reason) and rows
that existing records would stop (an earlier send in any campaign, an opt-out, suppression or reply hold, a recorded
do-not-contact decision, a country outside the campaign's countries, a reserved example address). Those counts are
information, never a guarantee: every check runs again at the campaign's first step and before every send.

Create. Creating the campaign imports that file into the ledger (app/mailer.import_leads), registers the campaign
(commercial, the installation's active countries) and makes exactly the rows of THAT import its members - never other
contacts already in the database. A row that matches an existing contact belongs to the new campaign; its earlier sends,
opt-outs and other stops still apply at the check step. A campaign source record (automation store, table
campaign_sources) binds the upload, the import batch and the members; one upload creates at most one campaign and a
repeated request (same request key) returns the same result.

Template and Start. The email text is saved as an immutable template version and activated as a new policy version
(the campaign-level authorization; no per-email approval), exactly as on the CLI. Start runs the existing automatic
template email-only chain: check -> template -> package -> batch -> authorize -> paced send.

Delete. A deletion request puts a tombstone in the automation store first: from then on no step, send or schedule
acts for the campaign (automation.Store.deleted). The cleanup waits for the campaign's running steps, refuses while a
send outcome is uncertain (it must be reconciled from Gmail's Sent folder first), and then removes, idempotently:
the campaign's unsent prepared messages (outbox rows WITHOUT any send attempt, with their revisions, reviews and
authorizations), the contact records that nothing else needs (no message left in any campaign, not a member of another
campaign, no reply/opt-out hold, recorded decision, geography correction or website evidence), the unsent packages and
review batches no remaining record references, the uploaded CSV, and the campaign's automation records. It keeps every
send attempt and the message it sent (previous-send protection and audit), suppressions, holds and other stop records,
the campaign registration (the name stays reserved) and a log entry with counts only. Emails already sent cannot be
unsent.
"""
import csv
import hashlib
import json
from pathlib import Path
import re
import shutil
import time

from app import automation

NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
SAMPLE_ROWS = 5
LISTED_PROBLEMS = 60
FIELD_LABELS = {'company': 'Business name', 'email': 'Email', 'contact_name': 'Contact name', 'industry': 'Industry',
                'website': 'Website', 'country': 'Country', 'city': 'City', 'state': 'State', 'phone': 'Phone',
                'opening_line': 'Opening line', 'notes': 'Notes (never quoted in emails)', 'source_url': 'Source URL',
                'timezone': 'Time zone', 'suggested_packages': 'Suggested packages', 'mockup_type': 'Mockup type'}
ROW_PROBLEMS = {  # importer messages -> plain words
    'Company is required.': 'No business name.',
    'Email address is missing.': 'No email address.',
    'Email address has invalid syntax.': 'The email address is not valid.',
    'Row has a different number of fields from the header.': 'The row has a different number of columns than the '
                                                              'first row (a missing or extra comma).',
    'Field is too long or contains control characters.': 'A value is too long or contains hidden control characters.',
    'Use an ISO two-letter country code, USA, Canada, or Denmark.': 'The country is not a two-letter code such as US.',
    'Timezone must be an IANA timezone name.': 'The time zone is not a name such as America/New_York.',
}
STOP_KINDS = {
    'contacted': 'Already emailed in an earlier campaign (never emailed again automatically)',
    'stopped': 'Opted out, replied, bounced, suppressed or marked do not contact',
    'country': "Country missing or outside the campaign's countries",
    'example': 'Example or test address (never a real recipient)',
    'other': 'Another check stops this contact',
}
STATUS_LABEL = {'draft': 'Draft', 'running': 'Running', 'paused': 'Paused', 'completed': 'Completed',
                'attention': 'Needs attention', 'deleting': 'Being deleted'}
RECIPIENT_LABEL = {'waiting': 'Waiting', 'pending': 'Preparing', 'active': 'Preparing', 'ready': 'Ready to send',
                   'sent': 'Sent', 'skipped': 'Skipped', 'failed': 'Failed', 'stopped': 'Stopped (reply or opt-out)',
                   'uncertain': 'Checking the send outcome', 'not_started': 'Not started'}


def _plain(exc):
    text = str(exc)
    for known, plain in ROW_PROBLEMS.items():
        if text.startswith(known):
            return plain
    if text.startswith(('Invalid URL', 'URL must be', 'Use a public website', 'Website hostname', 'Invalid website')):
        return 'The website address is not a public web address (it can also be left empty).'
    return text


def _stop_kind(reason):
    if reason.startswith('Already contacted'):
        return 'contacted'
    if reason.startswith(('Suppressed', 'Reply hold', 'Eligibility held', 'Inherited', 'Mailbox event')):
        return 'stopped'
    if reason.startswith(('Country is missing', 'Country is outside')):
        return 'country'
    if reason.startswith('Reserved example'):
        return 'example'
    return 'other'


def _name(value):
    if not isinstance(value, str) or not NAME.fullmatch(value.strip()):
        raise ValueError('campaign_name_invalid: use 1-64 letters, digits, dots, dashes or underscores for the campaign '
                         'name (no spaces), for example ohio-plumbers-dec.')
    return value.strip()


def _operator(value):
    if not isinstance(value, str) or not 2 <= len(value.strip()) <= 120:
        raise ValueError('operator_missing: enter your name once under Settings (it is recorded with campaign actions).')
    return value.strip()


# ---------------------------------------------------------------- upload preview (read only)
def upload_path(state_dir, upload_id):
    """The one CSV of an upload folder, validated to stay inside output/dashboard/uploads."""
    base = (Path(state_dir) / 'uploads').resolve()
    if not isinstance(upload_id, str) or not UUID.fullmatch(upload_id):
        raise ValueError('upload_missing: upload the CSV file again.')
    folder = (base / upload_id).resolve()
    files = sorted(folder.glob('*.csv')) if folder.parent == base and folder.is_dir() else []
    if len(files) != 1:
        raise ValueError('upload_missing: the uploaded file is no longer there; upload it again.')
    return files[0]


def _new_contact_stops(conn, data, stops):
    """The stops that apply to an address the ledger has no contact record for yet (read only)."""
    from sqlalchemy import and_, or_, select
    from app import schema as s
    key, domain = data['email_key'], data['email_key'].rsplit('@', 1)[1]
    reasons = []
    suppressed = conn.execute(select(s.suppressions.c.reason).where(or_(
        and_(s.suppressions.c.scope == 'email', s.suppressions.c.target == key),
        and_(s.suppressions.c.scope == 'domain', s.suppressions.c.target.in_([d for d in (domain, data['domain'])
                                                                            if d]))))).scalars().all()
    reasons += ['Suppressed: ' + r for r in suppressed]
    for table in (s.gmail_contact_holds, s.simulation_contact_holds):
        held = conn.execute(select(table.c.reason).where(table.c.email_key == key)).scalar_one_or_none()
        if held:
            reasons.append('Reply hold: ' + held)
    rows = conn.execute(select(s.outbox.c.campaign, s.attempts.c.state).select_from(
        s.attempts.join(s.outbox, s.attempts.c.outbox_id == s.outbox.c.id)).where(
        s.outbox.c.recipient == key, s.attempts.c.state.in_(['accepted', 'pending', 'unknown']))).all()
    reasons += [f'Already contacted in campaign {c} (attempt {state}); never resent automatically.' for c, state in rows]
    for stop in stops:
        if (stop['scope'] == 'global' or stop['scope'] == 'email' and stop['target'] == key
                or stop['scope'] == 'domain' and stop['target'] in {domain, data['domain']}):
            reasons.append('Inherited ' + stop['kind'] + ': ' + stop['reason'])
    return reasons


def preview(ledger, csv_path, *, mapping=None, delimiter=',', active_countries=frozenset({'US'}),
            sample=SAMPLE_ROWS):
    """What creating a campaign from this file would do, without writing anything. Counts are information only."""
    from sqlalchemy import select
    from app import importer, mailer, schema as s
    from app.campaigns import normalize_targets
    from app.policy import blocked_reasons
    csv_path = Path(csv_path)
    base = {'filename': csv_path.name, 'fields': FIELD_LABELS, 'limit': automation.MAX_LEADS,
            'countries': normalize_targets(active_countries), 'counts': None}
    try:
        raw, reader = importer.read_csv(csv_path, delimiter)
        headers = list(reader.fieldnames)
        columns = importer.recognize_columns(headers, mapping, require=False)
    except UnicodeDecodeError:
        return {**base, 'problem': 'The file is not UTF-8 text. Save it from your spreadsheet as "CSV UTF-8" and '
                                   'upload it again.'}
    except (ValueError, csv.Error) as exc:
        text = str(exc)
        if 'unique header' in text:
            text = 'Two columns in the first row have the same name; rename one of them and upload the file again.'
        elif text.startswith('More than one column maps to'):
            text = (f'Two columns were matched to the same field ({text.rsplit(" ", 1)[-1].rstrip(".")}); choose a '
                    'different column for one of them.')
        elif 'Column mapping' in text:
            text = 'The column choices do not fit this file; choose the columns again.'
        return {**base, 'problem': text}
    base.update(sha256=hashlib.sha256(raw).hexdigest(), headers=headers,
                columns=[{'header': h, 'field': columns.get(h)} for h in headers],
                missing=[f for f in ('company', 'email') if f not in columns.values()])
    if base['missing']:
        return {**base, 'needs_mapping': True}
    parsed, invalid, duplicates, first = [], [], [], {}
    try:
        for number, original in enumerate(reader, start=2):
            try:
                data, _, curated = importer.parse_row(original, columns)
            except ValueError as exc:
                invalid.append({'row': number, 'problem': _plain(exc),
                                'email': str(original.get(next((h for h, f in columns.items() if f == 'email'), ''))
                                             or '')[:120]})
                continue
            if data['email_key'] in first:
                duplicates.append({'row': number, 'email': data['email_key'], 'first_row': first[data['email_key']]})
                continue
            first[data['email_key']] = number
            parsed.append((number, data, curated or {}))
    except csv.Error as exc:
        return {**base, 'problem': f'The file cannot be read as CSV ({exc}); check it in your spreadsheet and save it '
                                   'again as CSV.'}
    blocked, by_kind, known = [], {k: 0 for k in STOP_KINDS}, 0
    with mailer.reading_ledger(ledger) as (conn, _):
        stops = mailer.manifest(ledger)['inherited_stops']
        for number, data, _ in parsed:
            existing = conn.execute(select(s.leads).where(s.leads.c.email_key == data['email_key'])).mappings().first()
            if existing is not None:
                known += 1
                lead = dict(existing)
                try:
                    reasons = blocked_reasons(conn, lead, active_countries)
                except ValueError as exc:
                    reasons = [str(exc)]
                reasons += mailer._contacted(conn, lead, None)
                reasons += [r for r in mailer.reasons(conn, lead) if r not in reasons]
            else:
                reasons = _new_contact_stops(conn, data, stops)
                if not data['country']:
                    reasons.append('Country is missing; do not infer it from an address or phone.')
                elif data['country'] not in base['countries']:
                    reasons.append('Country is outside the campaign target countries.')
            if automation.reserved_address(data['email_key']):
                reasons.append(automation.RESERVED_STOP)
            if reasons:
                kinds = sorted({_stop_kind(r) for r in reasons})
                for kind in kinds:
                    by_kind[kind] += 1
                blocked.append({'row': number, 'company': data['company'], 'email': data['email_key'],
                                'kinds': kinds, 'reasons': reasons[:3]})
    members = len(parsed)
    samples = [{'row': n, 'company': d['company'], 'email': d['email_key'], 'contact_name': d['contact_name'],
                'industry': d['industry'], 'location': ', '.join(x for x in (c.get('city'), c.get('state')) if x)
                or d['country']} for n, d, c in parsed[:sample]]
    return {**base, 'needs_mapping': False, 'sample': samples,
            'counts': {'rows': members + len(invalid) + len(duplicates), 'members': members, 'new': members - known,
                       'known': known, 'invalid': len(invalid), 'duplicates': len(duplicates), 'blocked': len(blocked),
                       'usable': members - len(blocked), 'over_limit': max(0, members - automation.MAX_LEADS)},
            'blocked_by_kind': {k: {'count': v, 'label': STOP_KINDS[k]} for k, v in by_kind.items() if v},
            'invalid': invalid[:LISTED_PROBLEMS], 'duplicates': duplicates[:LISTED_PROBLEMS],
            'blocked': blocked[:LISTED_PROBLEMS]}


# ---------------------------------------------------------------- defaults for a new campaign
def _template_policies(store):
    found = []
    for name in store.campaigns():
        policy = store.policy(name)
        if policy and automation.mode(policy) == 'template_email':
            found.append(policy)
    return sorted(found, key=lambda p: p.get('created_at') or 0)


def current_sender(root, store, settings=None):
    """The signature (sender file) new campaigns use: the one chosen on the Signature page, else the one the most
    recent email campaign uses, else the newest valid text-only sender file. None when none exists."""
    from app.dashboard_views import sender_file, sender_files
    chosen = (settings or {}).get('signature_sender')
    candidates = [chosen] + [p['sender'] for p in reversed(_template_policies(store))]
    for name in candidates:
        if name:
            try:
                sender_file(root, name)
                return name
            except KeyError:
                continue
    usable = []
    for path in sender_files(root):
        try:
            config = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if config.get('image_mode', 'text_only') == 'text_only' and 'raster_bundle_id' not in config:
            usable.append((path.stat().st_mtime, path.name))
    return max(usable)[1] if usable else None


EMAIL_SEND_INTERVAL = 60  # seconds between a new email campaign's sends when no earlier email campaign sets them


def default_limits(store):
    """The limits of the most recent email campaign (this installation's own settings, which the operator changes on
    the campaign page), else the defaults with EMAIL_SEND_INTERVAL between sends. Saved policies never change here."""
    policies = _template_policies(store)
    base = {**{k: v[2] for k, v in automation.LIMITS.items()}, 'min_interval_seconds': EMAIL_SEND_INTERVAL}
    return {**base, **(policies[-1]['limits'] if policies else {})}


def template_choices(store):
    """Earlier campaigns whose email text a new campaign can start from (latest saved version of each)."""
    found = []
    for name in store.campaigns():
        versions = store.templates(name, strict=False)
        usable = [v for v in versions if v.get('integrity') != 'failed']
        if usable:
            active = ((store.policy(name) or {}).get('template') or {}).get('version')
            chosen = next((v for v in usable if v['version'] == active), usable[-1])
            found.append({'campaign': name, 'version': chosen['version'], 'subject': chosen.get('subject'),
                          'created_at': chosen.get('created_at')})
    return sorted(found, key=lambda x: x['created_at'] or 0, reverse=True)


def _statement(source):
    return (f'I authorize sending this campaign\'s email to the {len(source["lead_ids"])} contact(s) uploaded from '
            f'{source["filename"]}, within the campaign limits. Every send check still applies.')[:1000]


def _save_policy(store, ledger, root, campaign, operator, template_version, active_countries, settings=None):
    """The first policy version of a campaign created from an upload (its members, signature and limits)."""
    source = store.source(campaign)
    sender = current_sender(root, store, settings)
    if sender is None:
        raise ValueError('signature_missing: set up the signature (footer with your postal address) on the Signature '
                         'page first.')
    return automation.save_policy(store, ledger, root, {
        'campaign': campaign, 'confirm_campaign': campaign, 'enabled_by': operator, 'statement': _statement(source),
        'sender': sender, 'mode': 'template_email', 'template_version': template_version,
        'lead_ids': source['lead_ids'], 'limits': default_limits(store)}, active_countries)


# ---------------------------------------------------------------- create a campaign from an upload
def _reserved(store, ledger, name):
    from sqlalchemy import select
    from app import mailer, schema as s
    if store.policy(name) is not None or store.source(name) is not None or store.tombstone(name) is not None:
        return True
    with mailer.reading_ledger(ledger) as (conn, _):
        return (conn.execute(select(s.campaign_targeting.c.campaign).where(
            s.campaign_targeting.c.campaign == name)).first() is not None
            or conn.execute(select(s.outbox.c.id).where(s.outbox.c.campaign == name)).first() is not None)


def create(store, ledger, root, state_dir, *, upload_id, name, operator, active_countries, mapping=None,
           delimiter=',', template_from=None, request_key=None, settings=None, log=lambda *_: None):
    """Create a campaign from one uploaded CSV (see the module documentation). Safe to repeat: the same upload and
    name continue or return the earlier result; an upload already used for another campaign is refused."""
    from sqlalchemy import select
    from app import mailer, schema as s
    from app.campaigns import create_campaign, normalize_targets
    name, operator = _name(name), _operator(operator)
    path = upload_path(state_dir, upload_id)
    with store.connect() as conn:
        row = conn.execute('SELECT campaign, state FROM campaign_sources WHERE upload_id=?', (upload_id,)).fetchone()
    if row is not None and row['campaign'] != name:
        raise ValueError(f'upload_used: this file was already used for campaign {row["campaign"]}; open it under '
                         'Campaigns, or upload the file again to make another campaign from it.')
    if row is not None and row['state'] == 'ready':
        return {**summary_of(store, name), 'deduplicated': True}
    if row is None and _reserved(store, ledger, name):
        raise ValueError(f'campaign_name_taken: a campaign named {name} exists or existed (deleted campaign names stay '
                         'reserved); choose another name.')
    checked = preview(ledger, path, mapping=mapping, delimiter=delimiter, active_countries=active_countries)
    if checked.get('problem') or checked.get('needs_mapping'):
        raise ValueError('upload_unusable: ' + (checked.get('problem') or 'choose which columns hold the business '
                                                                         'name and the email address.'))
    if checked['counts']['members'] == 0:
        raise ValueError('upload_empty: no row of this file has a business name and a valid email address.')
    if checked['counts']['over_limit']:
        raise ValueError(f'upload_too_large: a campaign holds at most {automation.MAX_LEADS} contacts and this file has '
                         f'{checked["counts"]["members"]}; split it into smaller files.')
    if row is None:
        with store.connect() as conn:
            conn.execute('INSERT INTO campaign_sources (campaign, upload_id, request_key, filename, sha256, lead_ids, '
                         'state, created_by, created_at, counts) VALUES (?,?,?,?,?,?,?,?,?,?)',
                         (name, upload_id, request_key, path.name, checked['sha256'], '[]', 'creating', operator,
                          time.time(), json.dumps(checked['counts'])))
        store.event(name, f'Campaign created by {operator} from the uploaded file {path.name}.')
    engine, ledger_root = mailer.open_ledger(ledger)
    try:
        create_campaign(engine, name, normalize_targets(active_countries), operator,
                        f'Created in the dashboard from the uploaded file {path.name} (sha256 {checked["sha256"]}).',
                        purpose='commercial', root=ledger_root)
    finally:
        engine.dispose()
    source = store.source(name)
    batch = source['batch_id']
    if not batch:
        log(f'Importing {path.name} into the contact records.')
        result = mailer.import_leads(ledger, path, mapping=mapping, delimiter=delimiter)
        batch = result['batch_id']
        with store.connect() as conn:
            conn.execute('UPDATE campaign_sources SET batch_id=? WHERE campaign=?', (batch, name))
        log(f"Rows {result['rows']}: {result['inserted']} new, {result['updated']} updated, {result['duplicate']} "
            f"unchanged, {len(result['errors'])} not imported.")
    with mailer.reading_ledger(ledger) as (conn, _):
        ids = conn.execute(select(s.import_rows.c.lead_id).where(
            s.import_rows.c.batch_id == batch, s.import_rows.c.status != 'error',
            s.import_rows.c.lead_id.is_not(None)).order_by(s.import_rows.c.row_number)).scalars().all()
    members = list(dict.fromkeys(ids))  # this upload's rows only, each contact once, in file order
    with store.connect() as conn:
        conn.execute("UPDATE campaign_sources SET lead_ids=?, state='draft' WHERE campaign=?",
                     (json.dumps(members), name))
    note = None
    if template_from and not store.templates(name):
        chosen = next((x for x in template_choices(store) if x['campaign'] == template_from), None)
        if chosen is None:
            note = f'No email text was copied: campaign {template_from} has no saved email.'
        else:
            record = store.template(template_from, chosen['version'])
            try:
                automation.save_template(store, name, {k: record.get(k) for k in ('subject', 'body', 'variants')},
                                         operator, f'Copied from {template_from} v{chosen["version"]}.')
            except ValueError as exc:
                note = f'The copied email text needs changes before it can be used: {exc}'
    versions = store.templates(name, strict=False)
    if versions and store.policy(name) is None:
        try:
            _save_policy(store, ledger, root, name, operator, versions[-1]['version'], active_countries, settings)
        except ValueError as exc:
            note = str(exc)
    with store.connect() as conn:
        conn.execute("UPDATE campaign_sources SET state='ready' WHERE campaign=?", (name,))
    log(f'Campaign {name}: {len(members)} contact(s) from this upload.' + (f' {note}' if note else ''))
    return {**summary_of(store, name), 'note': note}


# ---------------------------------------------------------------- the email text
def save_email(store, ledger, root, campaign, body, operator, active_countries, settings=None):
    """Save the email text as a new template version and activate it for the campaign (a new policy version: the
    campaign-level approval). Unsent emails prepared from an earlier version are prepared again (restage)."""
    operator = _operator(operator)
    if store.deleted(campaign):
        raise ValueError('campaign_deleted: this campaign is being deleted.')
    if store.policy(campaign) is None and store.source(campaign) is None:
        raise KeyError(campaign)
    if (store.run(campaign) or {}).get('state') == 'running':
        raise ValueError('campaign_running: pause the campaign to change its email; unsent emails are then prepared '
                         'again from the new text.')
    policy = store.policy(campaign)
    if policy is not None and automation.mode(policy) != 'template_email':
        raise ValueError('campaign_ai_mode: this campaign writes its emails with the AI-assisted mode; switch it to '
                         'template email under Advanced first.')
    saved = automation.save_template(store, campaign, body, operator, (body or {}).get('note'))
    try:
        if policy is None:
            _save_policy(store, ledger, root, campaign, operator, saved['version'], active_countries, settings)
        else:
            automation.activate(store, ledger, root, campaign, operator, mode_name='template_email',
                                active_countries=active_countries, template_version=saved['version'], confirm=campaign)
    except ValueError as exc:
        raise ValueError(f'{exc} (The text was saved as version {saved["version"]} but is not in use yet.)') from None
    return {'version': saved['version'], 'warnings': saved.get('warnings') or []}


# ---------------------------------------------------------------- list, detail and recipients (recorded state only)
def _counts(store, campaign):
    with store.connect() as conn:
        rows = conn.execute('SELECT status, stage, COUNT(*) n FROM leads WHERE campaign=? GROUP BY status, stage',
                            (campaign,)).fetchall()
    out = {'total': 0, 'preparing': 0, 'ready': 0, 'sent': 0, 'skipped': 0, 'uncertain': 0, 'waiting': 0}
    for row in rows:
        out['total'] += row['n']
        status = row['status']
        if status in ('pending', 'active'):
            out['waiting' if status == 'pending' and row['stage'] == 'check' else 'preparing'] += row['n']
        elif status in ('skipped', 'failed', 'stopped'):
            out['skipped'] += row['n']
        elif status in out:
            out[status] += row['n']
    out['preparing'] += out.pop('waiting')
    return out


def _clock(at):
    return time.strftime('%H:%M:%S', time.localtime(at)) if at else None


def summary_of(store, campaign, mailbox=None, enable_sending=True, gmail_ready=True):
    """One campaign as the list shows it: status, counts and the next send time or what it waits for. Recorded state
    only (no message is verified here); the sender checks every gate again at the moment of each send."""
    policy, source, run = store.policy(campaign), store.source(campaign), store.run(campaign) or {}
    mailbox = mailbox or {}
    counts = _counts(store, campaign) if policy else {'total': len(source['lead_ids']) if source else 0,
                                                      'preparing': 0, 'ready': 0, 'sent': 0, 'skipped': 0,
                                                      'uncertain': 0}
    state = run.get('state')
    started = bool(run.get('started_by'))
    status = ('running' if state == 'running' else 'paused' if state == 'paused' else
              'completed' if state == 'completed' else 'draft')
    waiting, attention, next_send, attention_kind = None, None, None, None
    backoff_until = mailbox.get('backoff_until') or 0
    gmail_wait = (f'Waiting for Gmail: {mailbox.get("backoff_reason") or "a temporary Gmail problem"}; the next try is '
                  f'at {_clock(backoff_until)}.') if backoff_until > time.time() else None
    if policy is None:
        waiting = 'Write the email for this campaign, then press Start.'
    elif status == 'draft':
        waiting = 'Ready to start: check the email preview, then press Start.' if not started else run.get('reason')
    elif status == 'running':
        if counts['uncertain']:
            attention = ('A send outcome is uncertain: it is checked against Gmail\'s Sent folder before anything else '
                         'is sent (never resent blindly).')
        elif not enable_sending:
            attention = ('Sending is locked in this dashboard session. Restart the dashboard with sending enabled '
                         '(launcher: Stop, then Start).')
        elif not gmail_ready:
            attention = 'Gmail is not connected. Reconnect it under Settings.'
        elif mailbox.get('paused'):
            attention = 'Sending is paused for the mailbox. Press Resume sending on the campaign page to continue.'
        elif run.get('waiting_kind') == automation.MAILBOX_KIND and run.get('waiting'):
            attention, attention_kind = run['waiting'], automation.MAILBOX_KIND
        elif gmail_wait and (mailbox.get('backoff_failures') or 0) >= automation.MAILBOX_ATTENTION_FAILURES:
            # Retries go on with the bounded backoff; after several failures in a row the operator should know.
            attention = (f'{gmail_wait} Gmail has failed {mailbox["backoff_failures"]} times in a row; check the '
                         'internet connection and the Gmail connection under Settings. Retries continue.')
        elif run.get('waiting') and (run.get('waiting_kind') in ('template', 'config')
                                     or run['waiting'].startswith('Sending waits: ')):
            attention = run['waiting']
        if counts['ready']:
            next_send = run.get('next_send_at')
            reason = run.get('next_send_reason')
            waiting = (f'Next email at {_clock(next_send)} ({automation.SEND_WAIT.get(reason, reason)})' if next_send
                       else 'Next email goes within seconds' if not reason
                       else f'Sending waits: {automation.SEND_WAIT.get(reason, reason)}')
        elif counts['preparing'] and gmail_wait and not run.get('last_poll_at'):
            waiting = gmail_wait + ' Preparation starts after the first mailbox check.'
        elif counts['preparing'] and attention_kind:
            waiting = 'Waiting for the Gmail check (see the message above) before preparing emails.'
        elif counts['preparing']:
            waiting = 'Preparing emails; each one is sent as soon as it is ready and its send slot comes.'
        else:
            waiting = run.get('waiting') or 'Finishing: reading the mailbox for replies.'
    else:
        waiting = run.get('reason')
    if status == 'running' and attention:
        status = 'attention'
    return {'campaign': campaign, 'status': status, 'status_label': STATUS_LABEL[status], 'counts': counts,
            'next_send_at': next_send, 'waiting': waiting, 'attention': attention, 'attention_kind': attention_kind,
            'mode': automation.mode(policy) if policy else 'template_email',
            'mode_label': automation.MODES[automation.mode(policy) if policy else 'template_email'],
            'created_at': (source or {}).get('created_at') or (policy or {}).get('created_at'),
            'updated_at': run.get('updated_at') or (source or {}).get('created_at'), 'started': started,
            'run_state': state, 'has_policy': policy is not None}


def campaign_list(store, mailbox=None, enable_sending=True, gmail_ready=True):
    names = store.campaigns()
    names += [x['campaign'] for x in store.sources() if x['campaign'] not in names]
    items = [summary_of(store, n, mailbox, enable_sending, gmail_ready) for n in names]
    for tomb in store.tombstones(('deleting', 'blocked')):
        items.append({'campaign': tomb['campaign'], 'status': 'deleting', 'status_label': STATUS_LABEL['deleting'],
                      'counts': None, 'waiting': tomb['reason'] or 'Removing the campaign data.',
                      'attention': tomb['reason'] if tomb['state'] == 'blocked' else None,
                      'updated_at': tomb['requested_at'], 'created_at': tomb['requested_at']})
    items.sort(key=lambda x: (x['status'] not in ('running', 'attention', 'deleting'), -(x['updated_at'] or 0)))
    return items


def _template_record(store, campaign):
    policy = store.policy(campaign)
    versions = store.templates(campaign, strict=False)
    active = ((policy or {}).get('template') or {}).get('version')
    current = next((v for v in versions if v['version'] == active), None)
    latest = next((v for v in reversed(versions) if v.get('integrity') != 'failed'), None)
    return current, latest, versions


def detail(store, ledger, root, campaign, mailbox=None, enable_sending=True, gmail_ready=True, settings=None):
    """The campaign page: summary, email text, signature, recent sends and problems (recorded state; no message is
    verified for this page)."""
    from app import dashboard_workflow as flow, email_templates, identity
    from app.dashboard_views import sender_file
    tomb = store.tombstone(campaign)
    if tomb is not None:
        return {'campaign': campaign, 'deleting': {k: tomb[k] for k in ('state', 'reason', 'requested_at',
                                                                         'finished_at', 'report')}}
    policy, source = store.policy(campaign), store.source(campaign)
    if policy is None and source is None:
        raise KeyError(campaign)
    current, latest, versions = _template_record(store, campaign)
    shown = current or latest
    sender_name = (policy or {}).get('sender') or current_sender(root, store, settings)
    signature = None
    if sender_name:
        try:
            config = json.loads(sender_file(root, sender_name).read_text(encoding='utf-8'))
            signature = {'sender': sender_name, 'banner': Path((config.get('signature') or {}).get('path', '')).name
                         or None, 'preview': flow.sender_preview(root, config)['body_text']}
        except (KeyError, OSError, ValueError) as exc:
            signature = {'sender': sender_name, 'problem': str(exc)[:300]}
    with store.connect() as conn:
        sends = [dict(r) for r in conn.execute(
            'SELECT s.at, s.state, l.company, l.email, l.data FROM sends s LEFT JOIN leads l ON l.campaign=s.campaign '
            'AND l.lead_id=s.lead_id WHERE s.campaign=? ORDER BY s.at DESC LIMIT 12', (campaign,)).fetchall()]
        skipped = [dict(r) for r in conn.execute(
            "SELECT reason, COUNT(*) n FROM leads WHERE campaign=? AND status IN ('skipped','failed','stopped') "
            'GROUP BY reason ORDER BY n DESC LIMIT 12', (campaign,)).fetchall()]
    recent = [{'at': x['at'], 'state': x['state'], 'company': x['company'], 'email': x['email'],
               'outbox_id': json.loads(x['data'] or '{}').get('outbox_id')} for x in sends]
    problems = [e for e in store.events(campaign, 60) if e['level'] in ('warning', 'error')][:8]
    item = automation.status(store, campaign) if policy else None
    advanced = None
    if item is not None:
        advanced = {k: item[k] for k in ('campaign', 'mode', 'mode_label', 'template', 'templates', 'daily_cap', 'run')}
        advanced['policy'] = {k: policy.get(k) for k in ('version', 'sender', 'limits', 'enabled_by', 'offer')}
        if item['mode'] == 'template_email':
            advanced['readiness'] = automation.readiness(store, root, None, item['mode'], campaign)
    return {**summary_of(store, campaign, mailbox, enable_sending, gmail_ready),
            'email': {'subject': (shown or {}).get('subject'), 'body': (shown or {}).get('body'),
                      'variants': (shown or {}).get('variants') or [], 'version': (shown or {}).get('version'),
                      'active': bool(current), 'saved_by': (shown or {}).get('saved_by'),
                      'created_at': (shown or {}).get('created_at')} if shown else None,
            'starter': None if shown else email_templates.generic_starter(identity.load()),
            'versions': len(versions), 'syntax': email_templates.describe(),
            'choices': [x for x in template_choices(store) if x['campaign'] != campaign],
            'signature': signature, 'recent_sends': recent,
            'skipped': [{'reason': (x['reason'] or 'No reason recorded.')[:300], 'count': x['n']} for x in skipped],
            'recoverable': sum(x['n'] for x in skipped if (x['reason'] or '').startswith(automation.NEEDS_DATA)),
            'problems': [{'at': e['at'], 'level': e['level'], 'text': e['text'][:400]} for e in problems],
            'source': {k: source.get(k) for k in ('filename', 'created_at', 'created_by', 'counts')} if source else None,
            'policy': {'version': policy['version'], 'sender': policy['sender'], 'limits': policy['limits'],
                       'enabled_by': policy['enabled_by']} if policy else None,
            'lead_ids': None if policy else (source or {}).get('lead_ids'), 'advanced': advanced,
            'send_schedule': automation.send_schedule(store, campaign, policy, mailbox)
            if policy and summary_of(store, campaign)['counts']['ready'] else None}


def recipients(store, ledger, campaign):
    """Every member with its outcome (recorded state), for the collapsible list on the campaign page."""
    from sqlalchemy import select
    from app import mailer, schema as s
    if store.policy(campaign) is not None:
        rows = []
        for lead in store.leads(campaign):
            key = 'waiting' if lead['status'] == 'pending' and lead['stage'] == 'check' else lead['status']
            rows.append({'lead_id': lead['lead_id'], 'company': lead['company'], 'email': lead['email'],
                         'status': lead['status'], 'label': RECIPIENT_LABEL.get(key, key), 'stage': lead['stage'],
                         'reason': (lead['reason'] or '')[:400], 'updated_at': lead['updated_at'],
                         'outbox_id': lead['data'].get('outbox_id') if lead['status'] in ('sent', 'uncertain') else None})
        return {'campaign': campaign, 'recipients': rows}
    source = store.source(campaign)
    if source is None:
        raise KeyError(campaign)
    with mailer.reading_ledger(ledger) as (conn, _):
        found = {r['id']: r for r in conn.execute(select(s.leads.c.id, s.leads.c.company, s.leads.c.email_key).where(
            s.leads.c.id.in_(source['lead_ids']))).mappings()}
    return {'campaign': campaign, 'recipients': [
        {'lead_id': x, 'company': found[x]['company'], 'email': found[x]['email_key'], 'status': 'not_started',
         'label': RECIPIENT_LABEL['not_started'], 'stage': None, 'reason': '', 'updated_at': None, 'outbox_id': None}
        for x in source['lead_ids'] if x in found]}


# ---------------------------------------------------------------- signature
IDENTITY_FIELDS = ('business_name', 'sender_name', 'sender_email', 'website', 'phone', 'sign_off', 'signature_text')
SENDER_FIELDS = ('postal_address', 'opt_out_text', 'reply_to', 'banner')


def signature_view(root, store, settings=None):
    from app import dashboard_workflow as flow, identity, mailer
    from app.dashboard_views import sender_file
    me = identity.load()
    raw = json.loads(identity.config_path().read_text(encoding='utf-8'))
    name = current_sender(root, store, settings)
    sender, problem = None, None
    if name:
        try:
            config = json.loads(sender_file(root, name).read_text(encoding='utf-8'))
            sender = {'name': name, 'postal_address': config.get('postal_address'),
                      'opt_out_text': config.get('opt_out_text'), 'reply_to': config.get('reply_to'),
                      'banner': Path((config.get('signature') or {}).get('path', '')).name or None,
                      'preview': flow.sender_preview(root, config)['body_text']}
        except (KeyError, OSError, ValueError) as exc:
            problem = str(exc)[:300]
    uses = {}
    for campaign in store.campaigns():
        policy = store.policy(campaign)
        uses.setdefault(policy['sender'], []).append(campaign)
    running = [c for c in store.campaigns() if (store.run(c) or {}).get('state') == 'running']
    return {'identity': {k: raw.get(k, '') for k in IDENTITY_FIELDS}, 'show_phone': me.show_phone,
            'closing': me.closing, 'contact_text': me.contact_text, 'alt': me.alt, 'website': me.website,
            'config_sha256': mailer.sha(identity.config_path()), 'sender': sender, 'problem': problem,
            'banners': [b for b in flow.signatures(root) if b.get('path')], 'campaigns_by_sender': uses,
            'running': running}


def sender_changes(current, values):
    """The sender-file fields the form changes (None when it changes none)."""
    if not isinstance(values, dict) or set(values) - set(SENDER_FIELDS):
        raise ValueError('signature_fields_invalid')
    wanted = {k: (values.get(k) or None) if k in ('reply_to', 'banner') else values.get(k) for k in SENDER_FIELDS}
    known = {k: (current or {}).get(k) for k in SENDER_FIELDS}
    return None if current and wanted == known else wanted


def new_sender(root, values):
    """A new sender file (sender files are created, never edited) named after the moment of the change."""
    from app import dashboard_workflow as flow
    stamp = time.strftime('%Y%m%d-%H%M%S')
    return flow.create_sender(root, {'config_id': f'signature-{stamp}', 'reply_to': values.get('reply_to'),
                                     'postal_address': values.get('postal_address'),
                                     'opt_out_text': values.get('opt_out_text'), 'signature': values.get('banner')})


def apply_sender(store, ledger, root, sender, operator, active_countries):
    """Every email campaign (policy in template mode, not deleted) uses the new signature from now on: a new policy
    version names it and unsent prepared emails are prepared again (automation.activate -> restage)."""
    changed = []
    for campaign in store.campaigns():
        policy = store.policy(campaign)
        if automation.mode(policy) != 'template_email' or policy['sender'] == sender:
            continue
        automation.activate(store, ledger, root, campaign, operator, mode_name='template_email',
                            active_countries=active_countries, sender=sender, confirm=campaign)
        changed.append(campaign)
    return changed


def restage_all(store, ledger, operator, reason):
    """After a business-identity change that alters email text: unsent prepared template emails of every campaign
    are prepared again (their authorizations revoked), so none keeps the earlier closing or contacts."""
    done = {}
    for campaign in store.campaigns():
        policy = store.policy(campaign)
        if automation.mode(policy) == 'template_email':
            done[campaign] = len(automation.restage(store, ledger, campaign, policy, operator, reason=reason))
    return done


# ---------------------------------------------------------------- deletion
RETAINED = ('Each email already sent stays recorded with its send attempt, so the same address is never emailed '
            'again automatically, even if you upload it again.',
            'Opt-outs, suppressions, reply and bounce holds and recorded do-not-contact decisions stay in force.',
            'A contact record that another campaign, a sent email or a stop record still needs is kept.',
            'The campaign name stays reserved, and a log entry records the deletion (counts only, no contact data).')


def _uncertain(conn, campaign):
    from sqlalchemy import select
    from app import schema as s
    return [dict(r) for r in conn.execute(select(s.attempts.c.id, s.attempts.c.state, s.outbox.c.recipient).select_from(
        s.attempts.join(s.outbox, s.attempts.c.outbox_id == s.outbox.c.id)).where(
        s.outbox.c.campaign == campaign, s.attempts.c.state.in_(['pending', 'unknown']))).mappings()]


def _other_members(store, campaign):
    members = set()
    with store.connect() as conn:
        members |= {r[0] for r in conn.execute('SELECT DISTINCT lead_id FROM leads WHERE campaign != ? AND campaign NOT '
                                               'IN (SELECT campaign FROM deleted_campaigns)', (campaign,))}
    for source in store.sources():
        if source['campaign'] != campaign:
            members |= set(source['lead_ids'])
    return members


def _members(store, campaign):
    ids = [x['lead_id'] for x in store.leads(campaign)]
    source = store.source(campaign)
    return list(dict.fromkeys(ids + ((source or {}).get('lead_ids') or [])))


def _keep_reason(conn, lead_id, remaining_outbox, others):
    """Why a contact record must stay after the campaign's unsent messages are removed (None: it can be removed)."""
    from sqlalchemy import inspect, select
    from app import schema as s
    if lead_id in remaining_outbox:
        return 'sent'
    if lead_id in others:
        return 'other_campaign'
    tables = inspect(conn)
    for table in (s.gmail_contact_holds, s.simulation_contact_holds, s.gmail_stop_reviews, s.mailer_event_reviews):
        if tables.has_table(table.name) and conn.execute(select(table.c.lead_id).where(
                table.c.lead_id == lead_id)).first() is not None:
            return 'stop'
    if tables.has_table(s.enrollment_stops.name) and conn.execute(select(s.enrollment_stops.c.id).where(
            s.enrollment_stops.c.record_json.contains(lead_id))).first() is not None:
        return 'stop'
    if conn.execute(select(s.mailer_events.c.event_id).where(s.mailer_events.c.lead_id == lead_id)).first() is not None:
        return 'stop'
    decision = conn.execute(select(s.eligibility.c.decision).where(s.eligibility.c.lead_id == lead_id)).scalar()
    if decision not in (None, 'unknown'):
        return 'decision'
    for table in (s.recipient_geography, s.owner_test_reviews):
        if conn.execute(select(table.c.id).where(table.c.lead_id == lead_id)).first() is not None:
            return 'decision'
    if conn.execute(select(s.captures.c.id).where(s.captures.c.lead_id == lead_id)).first() is not None \
            or conn.execute(select(s.jobs.c.id).where(s.jobs.c.lead_id == lead_id,
                                                      s.jobs.c.stage == 'website_capture')).first() is not None:
        return 'evidence'
    return None


KEEP_LABEL = {'sent': 'emailed (the sent email and its delivery record stay)', 'other_campaign': 'in another campaign',
              'stop': 'reply, opt-out or mailbox hold on record', 'decision': 'recorded decision or correction',
              'evidence': 'website evidence on record (AI-assisted research)'}


def _unsent_outbox(conn, campaign):
    from sqlalchemy import select
    from app import schema as s
    attempted = select(s.attempts.c.outbox_id)
    rows = conn.execute(select(s.outbox.c.id, s.outbox.c.lead_id).where(
        s.outbox.c.campaign == campaign, s.outbox.c.id.not_in(attempted))).mappings().all()
    found = []
    for row in rows:
        revisions = conn.execute(select(s.email_revisions.c.id).where(
            s.email_revisions.c.outbox_id == row['id'])).scalars().all()
        if revisions and conn.execute(select(s.simulation_attempts.c.attempt_id).where(
                s.simulation_attempts.c.revision_id.in_(revisions))).first() is not None:
            continue  # a simulated delivery record exists: kept as history
        found.append({'id': row['id'], 'lead_id': row['lead_id'], 'revisions': revisions})
    return found


def deletion_plan(store, ledger, root, campaign):
    """What deleting the campaign removes and keeps (read only; shown before the owner confirms)."""
    from sqlalchemy import func, select
    from app import mailer, schema as s
    if store.policy(campaign) is None and store.source(campaign) is None and store.tombstone(campaign) is None:
        raise KeyError(campaign)
    members = _members(store, campaign)
    others = _other_members(store, campaign)
    with mailer.reading_ledger(ledger) as (conn, _):
        uncertain = _uncertain(conn, campaign)
        unsent = _unsent_outbox(conn, campaign)
        removed_outbox = {x['id'] for x in unsent}
        sent = conn.execute(select(func.count()).select_from(s.attempts.join(s.outbox, s.attempts.c.outbox_id ==
                                                                             s.outbox.c.id)).where(
            s.outbox.c.campaign == campaign, s.attempts.c.state == 'accepted')).scalar()
        candidates = list(dict.fromkeys(members + [x['lead_id'] for x in unsent]))
        remaining = {r[0] for r in conn.execute(select(s.outbox.c.lead_id, s.outbox.c.id).where(
            s.outbox.c.lead_id.in_(candidates))).all() if r[1] not in removed_outbox} if candidates else set()
        kept = {}
        removable = 0
        for lead_id in candidates:
            why = _keep_reason(conn, lead_id, remaining, others)
            if why is None:
                removable += 1
            else:
                kept[why] = kept.get(why, 0) + 1
    source = store.source(campaign)
    run = store.run(campaign) or {}
    blockers = []
    if uncertain:
        blockers.append(f'{len(uncertain)} send(s) of this campaign have an uncertain outcome. Check them first '
                        '(the check reads Gmail\'s Sent folder and never resends); deletion is possible once they are '
                        'settled.')
    return {'campaign': campaign, 'running': run.get('state') == 'running', 'members': len(members),
            'sent': sent, 'unsent_messages': len(unsent), 'contacts_removed': removable,
            'contacts_kept': [{'reason': KEEP_LABEL[k], 'count': v} for k, v in kept.items()],
            'upload_file': bool(source and source.get('upload_id')),
            'uncertain': [{'attempt_id': x['id'], 'state': x['state']} for x in uncertain],
            'blockers': blockers, 'retained': list(RETAINED),
            'removed': ['the campaign, its email text versions, settings and activity history',
                        f'{len(unsent)} prepared email(s) that were never sent (they can no longer be sent)',
                        f'{removable} contact record(s) that nothing else needs (name, email, details from the file)',
                        'the uploaded CSV file' if source and source.get('upload_id') else
                        'no uploaded file is recorded for this campaign (it was created before uploads were kept '
                        'per campaign)',
                        'review files and email packages of the unsent emails']}


def request_deletion(store, ledger, campaign, operator):
    """Record the deletion request (tombstone) and pause the campaign. Refused while a send outcome is uncertain."""
    from app import mailer
    operator = _operator(operator)
    tomb = store.tombstone(campaign)
    if tomb is not None and tomb['state'] == 'deleted':
        raise KeyError(campaign)
    if store.policy(campaign) is None and store.source(campaign) is None:
        raise KeyError(campaign)
    with mailer.reading_ledger(ledger) as (conn, _):
        uncertain = _uncertain(conn, campaign)
    if uncertain:
        raise ValueError(f'campaign_delete_uncertain: {len(uncertain)} send(s) of this campaign have an uncertain '
                         'outcome. Press "Check uncertain sends" (it reads Gmail\'s Sent folder and never resends), '
                         'then delete again.')
    with store.connect() as conn:
        conn.execute('INSERT INTO deleted_campaigns (campaign, state, reason, requested_by, requested_at) VALUES '
                     "(?, 'deleting', NULL, ?, ?) ON CONFLICT(campaign) DO UPDATE SET state='deleting', reason=NULL",
                     (campaign, operator, time.time()))
        conn.execute("UPDATE runs SET state='paused', reason=?, updated_at=? WHERE campaign=? AND state='running'",
                     (f'Paused for deletion by {operator}.', time.time(), campaign))
    store.event(campaign, f'Deletion requested by {operator}; the campaign is paused and no new step starts.', 'warning')
    return store.tombstone(campaign)


def cancel_deletion(store, campaign):
    """Keep the campaign after all (only before its cleanup started): it stays paused."""
    tomb = store.tombstone(campaign)
    if tomb is None or tomb['state'] == 'deleted':
        raise KeyError(campaign)
    if tomb['plan'] is not None:
        raise ValueError('campaign_delete_started: the cleanup has started; it finishes by itself.')
    with store.connect() as conn:
        conn.execute('DELETE FROM deleted_campaigns WHERE campaign=? AND plan IS NULL', (campaign,))
    store.event(campaign, 'Deletion cancelled; the campaign stays paused.', 'warning')


def _package_refs(conn, store, campaign, packages):
    """Which of these packages a remaining record still names: a ledger message (materialization or revision) or a
    contact of another campaign. (A package named as another package's previous version is checked by the caller.)"""
    from sqlalchemy import select
    from app import schema as s
    if not packages:
        return set()
    used = set(conn.execute(select(s.email_materializations.c.package_id).where(
        s.email_materializations.c.package_id.in_(packages))).scalars())
    for text in conn.execute(select(s.email_revisions.c.materialization_json)).scalars():
        used |= {p for p in packages if p in text}
    with store.connect() as store_conn:
        for (text,) in store_conn.execute('SELECT data FROM leads WHERE campaign != ?', (campaign,)).fetchall():
            used |= {p for p in packages if p in text}
    return used


def _batch_folders(root, campaign, data_items):
    base = (Path(root) / 'output' / 'mailer' / 'reviews').resolve()
    found = set()
    for data in data_items:
        for value in [data.get('batch_file')] + [(x.get('data') or {}).get('batch_file')
                                                 for x in data.get('earlier_preparations') or []]:
            if not isinstance(value, str) or not value:
                continue
            folder = (Path(root) / value).resolve().parent
            if folder.parent == base and folder.name.startswith(campaign + '-'):
                found.add(folder)
    return found


def run_deletion(store, ledger, root, state_dir, campaign, *, active_jobs, log=lambda *_: None, check=lambda: None,
                 wait_seconds=120, sleep=time.sleep):
    """Carry out a requested deletion (see the module documentation). Idempotent: an interrupted run continues from
    the recorded plan; each phase removes only what is still there."""
    from sqlalchemy import select
    from app import mailer, schema as s
    tomb = store.tombstone(campaign)
    if tomb is None:
        raise ValueError('campaign_delete_not_requested: request the deletion first.')
    if tomb['state'] == 'deleted':
        return tomb['report']
    deadline = time.monotonic() + wait_seconds
    while True:
        busy = active_jobs()
        if not busy:
            break
        if time.monotonic() > deadline:
            raise ValueError(f'campaign_delete_waiting: {len(busy)} step(s) of this campaign are still running; the '
                             'deletion continues automatically once they finish.')
        check()
        sleep(.5)
    with mailer.reading_ledger(ledger) as (conn, _):
        uncertain = _uncertain(conn, campaign)
    if uncertain:
        reason = (f'Deletion waits: {len(uncertain)} send(s) have an uncertain outcome; check them first (Gmail\'s Sent '
                  'folder is read; nothing is resent).')
        with store.connect() as conn:
            conn.execute("UPDATE deleted_campaigns SET state='blocked', reason=? WHERE campaign=?", (reason, campaign))
        raise ValueError('campaign_delete_uncertain: ' + reason)
    plan = tomb['plan']
    if plan is None:
        leads = store.leads(campaign)
        datas = [x['data'] for x in leads]
        packages = set()
        for data in datas:
            packages |= {data.get('package_id')} | {(x.get('data') or {}).get('package_id')
                                                    for x in data.get('earlier_preparations') or []}
        source = store.source(campaign)
        plan = {'members': _members(store, campaign), 'packages': sorted(p for p in packages if p),
                'batches': sorted(str(p) for p in _batch_folders(root, campaign, datas)),
                'upload_id': (source or {}).get('upload_id'), 'created_at': time.time()}
        with store.connect() as conn:
            conn.execute('UPDATE deleted_campaigns SET plan=? WHERE campaign=?', (json.dumps(plan), campaign))
    log(f'Deleting campaign {campaign}: {len(plan["members"])} member(s).')
    report = {'messages_removed': 0, 'contacts_removed': 0, 'contacts_kept': {}, 'packages_removed': 0,
              'batches_removed': 0, 'upload_removed': False}
    # 1. Ledger: unsent messages (no send attempt) and contact records nothing else needs, in one transaction.
    others = _other_members(store, campaign)
    engine, _ = mailer.open_ledger(ledger)
    try:
        with engine.begin() as conn:
            unsent = _unsent_outbox(conn, campaign)
            ids = [x['id'] for x in unsent]
            revisions = [r for x in unsent for r in x['revisions']]
            for row in conn.execute(select(s.email_materializations.c.package_id).where(
                    s.email_materializations.c.outbox_id.in_(ids))).scalars() if ids else []:
                plan['packages'] = sorted(set(plan['packages']) | {row})
            if ids:
                conn.execute(s.mailer_approvals.delete().where(s.mailer_approvals.c.outbox_id.in_(ids)))
                if revisions:
                    conn.execute(s.gmail_authorizations.delete().where(s.gmail_authorizations.c.revision_id.in_(revisions)))
                    conn.execute(s.final_message_reviews.delete().where(
                        s.final_message_reviews.c.revision_id.in_(revisions)))
                conn.execute(s.email_revision_heads.delete().where(s.email_revision_heads.c.outbox_id.in_(ids)))
                conn.exec_driver_sql('PRAGMA defer_foreign_keys=ON')  # revision lineage rows go together
                conn.execute(s.email_revisions.delete().where(s.email_revisions.c.outbox_id.in_(ids)))
                conn.execute(s.email_materializations.delete().where(s.email_materializations.c.outbox_id.in_(ids)))
                conn.execute(s.outbox.delete().where(s.outbox.c.id.in_(ids)))
            report['messages_removed'] = len(ids)
            candidates = list(dict.fromkeys(plan['members'] + [x['lead_id'] for x in unsent]))
            remaining = set(conn.execute(select(s.outbox.c.lead_id).where(
                s.outbox.c.lead_id.in_(candidates))).scalars()) if candidates else set()
            existing = set(conn.execute(select(s.leads.c.id).where(s.leads.c.id.in_(candidates))).scalars()) \
                if candidates else set()
            for lead_id in candidates:
                if lead_id not in existing:
                    continue
                why = _keep_reason(conn, lead_id, remaining, others)
                if why is not None:
                    report['contacts_kept'][why] = report['contacts_kept'].get(why, 0) + 1
                    continue
                conn.execute(s.import_rows.delete().where(s.import_rows.c.lead_id == lead_id))
                conn.execute(s.jobs.delete().where(s.jobs.c.lead_id == lead_id, s.jobs.c.stage == 'profile_preview'))
                conn.execute(s.eligibility.delete().where(s.eligibility.c.lead_id == lead_id))
                conn.execute(s.leads.delete().where(s.leads.c.id == lead_id))
                report['contacts_removed'] += 1
            mailer._log(conn, 'campaign_deleted', {'campaign': campaign, 'by': tomb['requested_by'],
                                                   **{k: report[k] for k in ('messages_removed', 'contacts_removed')},
                                                   'contacts_kept': report['contacts_kept']})
    finally:
        engine.dispose()
    with store.connect() as conn:
        conn.execute('UPDATE deleted_campaigns SET plan=? WHERE campaign=?', (json.dumps(plan), campaign))
    log(f'Ledger: {report["messages_removed"]} unsent message(s) and {report["contacts_removed"]} contact record(s) '
        f'removed; kept {report["contacts_kept"] or "none"}.')
    # 2. Files: packages and review batches no remaining record names, and the uploaded CSV (paths validated).
    concepts = (Path(root) / 'output' / 'concepts').resolve()
    candidates = {p for p in plan['packages'] if UUID.fullmatch(p or '')}
    with mailer.reading_ledger(ledger) as (conn, _):
        used = _package_refs(conn, store, campaign, candidates)
    # A package that another (kept) package names as its previous version is kept too.
    for manifest in concepts.glob('*/manifest.json') if candidates and concepts.is_dir() else []:
        try:
            previous = json.loads(manifest.read_bytes()).get('previous_package_id')
        except (OSError, ValueError):
            continue
        if previous in candidates and manifest.parent.name not in candidates:
            used.add(previous)
    removed_packages = set()
    for package in sorted(candidates - used):
        folder = (concepts / package).resolve()
        if folder.parent == concepts and folder.is_dir():
            shutil.rmtree(folder)
            report['packages_removed'] += 1
        removed_packages.add(package)
    reviews = (Path(root) / 'output' / 'mailer' / 'reviews').resolve()
    for value in plan['batches']:
        folder = Path(value).resolve()
        if folder.parent != reviews or not folder.name.startswith(campaign + '-') or not folder.is_dir():
            continue
        try:
            batch = json.loads((folder / 'batch.json').read_bytes())
            named = {m.get('package_id') for m in batch.get('messages') or []}
        except (OSError, ValueError, AttributeError):
            continue
        if named and named <= removed_packages:
            shutil.rmtree(folder)
            report['batches_removed'] += 1
    if plan['upload_id']:
        base = (Path(state_dir) / 'uploads').resolve()
        folder = (base / plan['upload_id']).resolve()
        if UUID.fullmatch(plan['upload_id']) and folder.parent == base and folder.is_dir():
            shutil.rmtree(folder)
            report['upload_removed'] = True
    log(f'Files: {report["packages_removed"]} package(s), {report["batches_removed"]} review batch(es) removed; '
        f'uploaded file removed: {report["upload_removed"]}.')
    # 3. The campaign's automation records; the tombstone keeps counts only (no contact data).
    with store.connect() as conn:
        for table in ('policies', 'runs', 'leads', 'events', 'sends', 'templates', 'failure_streak', 'campaign_sources'):
            conn.execute(f'DELETE FROM {table} WHERE campaign=?', (campaign,))
        conn.execute("UPDATE deleted_campaigns SET state='deleted', reason=NULL, finished_at=?, plan=NULL, report=? "
                     'WHERE campaign=?', (time.time(), json.dumps(report), campaign))
    log(f'Campaign {campaign} deleted.')
    return report
