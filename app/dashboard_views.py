"""Read models for the local dashboard, built from the existing services and ledger records.

Everything here only reads, through read-only SQLite connections, so a view cannot write and takes no write lock.
Summary views (overview, campaign list, outbox) call ``mailer.status`` / the mailer queue with verify=False: the
RECORDED state of each message (attempts, authorization and approval records, pacing settings, stops), without
rebuilding every stored message, so a page costs milliseconds per message instead of 0.1-0.2 s. The campaign page,
a message's own page and the dry-run plan (``mailer.send`` without execution, as ``mail-send`` without
``--execute``) verify the exact content, and so does every send before it submits.
Nothing invents a metric: counts come from stored records, and Gmail API
acceptance is never reported as inbox delivery.
"""
import base64
import contextlib
from email import policy as email_policy
from email.parser import BytesParser
import hashlib
import json
from pathlib import Path
import re
import time

from sqlalchemy import func, select

from app import identity, mailer, schema as s
from app.adoption_lineage import digest
from app.concepts import local_readonly_engine
from app.paths import capture_artifact

DELIVERY_NOTE = 'Accepted by the Gmail API means Gmail took the message for sending. Inbox delivery is not observed.'
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
REVIEW_FOLDER = re.compile(r'[A-Za-z0-9._-]{1,200}')
SECRET_KEY = re.compile(r'token|secret|password|passphrase|credential|refresh|client_id|private', re.I)

# ---------------------------------------------------------------- explanations
# What each state means and the next step, so the dashboard never shows a bare code.
MESSAGE_STATES = {
    'ready': ('Ready', 'All per-message gates pass now. Mailbox-wide gates (pause, fresh poll, limits) are checked '
              'again immediately before each submission.', None),
    'pending_approval': ('Needs approval', 'There is no current mailer approval for the exact stored revision.',
                         'Render a review batch for this campaign, read it, then approve the exact messages.'),
    'approval_expired': ('Approval expired', 'The recorded approval passed its expiry date and is never used.',
                         'Render the batch again and record a new approval.'),
    'approval_invalid': ('Approval no longer valid', 'The approved content, package, eligibility or evidence changed '
                         'after approval.', 'Render the batch again, review the new content and approve it.'),
    'suppressed': ('Suppressed', 'A suppression (opt-out or operator stop) covers this recipient. Suppressions are '
                   'never released by imports, approvals or campaign changes.', None),
    'held': ('Held', 'A recipient-scoped stop applies (reply hold, delivery-failure hold, eligibility, targeting, '
             'earlier contact or a related mailbox event).', 'Read the reasons below. A related mailbox event can be '
             'reviewed on the Inbox page; other holds are not released from the dashboard.'),
    'unverifiable': ('Unverifiable', 'The stored draft or its artifacts failed integrity verification; it is never '
                     'sendable.', 'Inspect the private export and the package; prepare a new package if needed.'),
    'accepted_by_gmail_api': ('Accepted by Gmail API', DELIVERY_NOTE, None),
    'failed': ('Failed', 'The provider refused the last attempt definitively, or the attempt never started.',
               'Only refusals with HTTP 401/403/429 and attempts proven never submitted may be attempted again in a '
               'later send run; HTTP 400 ends this message.'),
    'unknown': ('Outcome unknown', 'A submission may have reached Gmail. It is never resent automatically.',
                'Reconcile the attempt from Sent evidence (Gmail read) before any further sending.'),
}

GLOBAL_BLOCKERS = [
    ('paused', 'Sending is paused at mailbox scope.', 'Resume the mailer explicitly when every other gate is clear.'),
    ('mailbox_review_hold', 'A mailbox review hold stops all sending.', 'Inspect the hold with the CLI; the dashboard '
     'never clears it.'),
    ('unresolved_attempts', 'A pending or unknown attempt exists. Nothing is sent until it is settled.',
     'Reconcile each listed attempt from Sent evidence.'),
]

COVERAGE = {
    'fresh': ('Fresh', 'The mailbox was read within the configured poll age.'),
    'stale': ('Stale', 'The last complete read is older than the configured poll age; a send run reads the mailbox '
              'first.'),
    'not_polled': ('Not read yet', 'No complete mailbox read is recorded; a send run reads the mailbox first.'),
    'incomplete': ('Incomplete', 'A mailbox read is still marked running; run Sync inbox again. Sending stays '
                   'blocked until it completes.'),
}

ERRORS = {
    'mailer_ledger_missing': 'No mailer ledger exists here. Create it with mail-init (see SETUP_AND_USAGE.md).',
    'mailer_campaign_not_registered': 'Register the campaign (purpose and target countries) before rendering.',
    'mailer_packages_required': 'Choose at least one package; each package appears once.',
    'mailer_duplicate_recipient_in_batch': 'Two packages address the same recipient; keep one per recipient.',
    'mailer_attestation_requires_attribution': 'A consent attestation needs the name of the person attesting.',
    'mailer_selection_outside_batch': 'A selected recipient is not part of this batch.',
    'mailer_limit_invalid': 'The send limit must be between 1 and 500.',
    'mailer_start_in_dry_run_required': 'The dashboard process must run with SEND_MODE=dry-run.',
    'mailer_sender_identity_invalid': 'The ledger belongs to a different sender than config/business.json.',
}


def explain_error(message):
    code = re.match(r'[a-z][a-z0-9_]+', message or '')
    hint = ERRORS.get(code.group(0)) if code else None
    return {'message': message, 'hint': hint}


def explain_global(blockers):
    explained = []
    for text in blockers:
        for prefix, meaning, action in GLOBAL_BLOCKERS:
            if text.startswith(prefix):
                explained.append({'code': prefix, 'text': text, 'meaning': meaning, 'action': action})
                break
        else:
            explained.append({'code': 'other', 'text': text, 'meaning': text, 'action': None})
    return explained


RECORDED_READY = ('Approved, and no recorded gate stops it (approval, pacing settings, suppressions, holds, mailbox '
                  'events, earlier contact). The exact stored content is verified again immediately before it is sent; '
                  "open the message to verify it now. Mailbox-wide gates (pause, fresh poll, limits) are checked before "
                  'each submission.')


def explain_message(item):
    label, meaning, action = MESSAGE_STATES.get(item.get('status'), (item.get('status'), '', None))
    if item.get('recorded') and item.get('status') == 'ready':
        meaning = RECORDED_READY
    return {**item, 'label': label, 'meaning': meaning, 'action': action}


# ---------------------------------------------------------------- access
def project_root(path):
    return mailer._root_of(path)


@contextlib.contextmanager
def reading(path):
    """The verified ledger through the existing read-only engine (no writes are possible)."""
    path = Path(path).resolve()
    root = mailer._root_of(path)
    if not path.is_file() or not (path.parent / 'mail.json').is_file():
        raise ValueError('mailer_ledger_missing')
    mailer.manifest(path)
    engine = local_readonly_engine('sqlite:///' + str(path))
    try:
        with engine.connect() as conn:
            yield conn, root
    finally:
        engine.dispose()


def redact(value, key=''):
    if SECRET_KEY.search(key):
        return '[redacted]' if value not in (None, '') else value
    if isinstance(value, dict):
        return {k: redact(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, key) for v in value]
    return value


# ---------------------------------------------------------------- overview and campaigns
def overview(path):
    status = mailer.status(path, verify=False)
    with reading(path) as (conn, root):
        totals = {
            'leads': conn.execute(select(func.count()).select_from(s.leads)).scalar_one(),
            'outbox': dict(conn.execute(select(s.outbox.c.state, func.count()).group_by(s.outbox.c.state)).all()),
            'attempts': dict(conn.execute(select(s.attempts.c.state, func.count()).group_by(s.attempts.c.state)).all()),
            'captures': conn.execute(select(func.count()).select_from(s.captures)).scalar_one(),
            'campaigns': conn.execute(select(func.count()).select_from(s.campaign_targeting)).scalar_one(),
            'eligibility': dict(conn.execute(select(s.eligibility.c.decision, func.count())
                                             .group_by(s.eligibility.c.decision)).all()),
        }
        log = [{'kind': r['kind'], 'detail': json.loads(r['detail_json']), 'created_at': r['created_at']}
               for r in conn.execute(select(s.mailer_log).order_by(s.mailer_log.c.created_at.desc()).limit(15)).mappings()]
    coverage = status['mailbox']['coverage']
    return {**status, 'global_blockers_explained': explain_global(status['global_blockers']),
            'coverage_explained': dict(zip(('label', 'meaning'), COVERAGE.get(coverage, (coverage, '')))),
            'totals': totals, 'recent_log': log, 'delivery_note': DELIVERY_NOTE, 'queue_check': 'recorded'}


def targeting(conn):
    records = []
    for row in conn.execute(select(s.campaign_targeting).order_by(s.campaign_targeting.c.created_at)).mappings():
        record = json.loads(row['record_json'])
        records.append({**record, 'record_sha256': row['record_sha256']})
    return records


def campaigns(path):
    with reading(path) as (conn, root):
        records = targeting(conn)
        counts = {}
        for name, state, count in conn.execute(select(s.outbox.c.campaign, s.outbox.c.state, func.count())
                                               .group_by(s.outbox.c.campaign, s.outbox.c.state)).all():
            counts.setdefault(name, {})[state] = count
    known = {r['campaign'] for r in records}
    result = []
    for record in records:
        summary = mailer.status(path, record['campaign'], verify=False)['campaigns'][record['campaign']]
        result.append({'campaign': record['campaign'], 'purpose': record['purpose'],
                       'target_countries': record['target_countries'], 'recipient': record.get('recipient'),
                       'reviewer': record['reviewer'], 'created_at': record['created_at'], 'registered': True,
                       'queue_counts': summary['counts'], 'ready': summary['remaining'],
                       'outbox_states': counts.get(record['campaign'], {})})
    # Historical messages without a registered campaign stay visible; they cannot be rendered or sent here.
    for name in sorted(set(counts) - known):
        result.append({'campaign': name, 'purpose': None, 'target_countries': [], 'registered': False,
                       'queue_counts': {}, 'ready': 0, 'outbox_states': counts[name]})
    return result


def campaign(path, name):
    with reading(path) as (conn, root):
        record = next((r for r in targeting(conn) if r['campaign'] == name), None)
    # The page that inspects one campaign shows each message VERIFIED (as the dry-run plan and the mailer see it), in
    # one pass: it used to verify every message twice (mailer.status, then the dry-run plan).
    summary = mailer.mailbox_status(path)
    with mailer.reading_ledger(path) as (conn, root):
        queue = [explain_message(x) for x in mailer._queue(conn, name, root)]
    counts = {}
    for item in queue:
        counts[item['status']] = counts.get(item['status'], 0) + 1
    return {'campaign': name, 'targeting': record, 'registered': record is not None,
            'sendable_purpose': bool(record) and record['purpose'] in {'commercial', 'requested_test'},
            'counts': counts, 'queue': queue, 'queue_check': 'verified',
            'global_blockers': explain_global(summary['global_blockers']), 'quota': summary['quota'],
            'limits': summary['limits'], 'paused': summary['paused'],
            'mailbox_coverage': summary['mailbox']['coverage'],
            'batches': [b for b in batches(path) if b['campaign'] == name], 'delivery_note': DELIVERY_NOTE}


def dry_run(path, name, limit):
    plan = mailer.send(path, name, limit=limit, execute=False)
    return {**plan, 'queue': [explain_message(x) for x in plan['queue']],
            'global_blockers_explained': explain_global(plan['global_blockers'])}


# ---------------------------------------------------------------- outbox and exact messages
ATTEMPT_DISPLAY = {'accepted': 'Accepted by Gmail API (not confirmed inbox delivery)', 'failed': 'Failed',
                   'pending': 'Pending (unresolved)', 'unknown': 'Unknown (may have been submitted; reconcile)'}

def _attempts(conn, outbox_id):
    rows = conn.execute(select(s.attempts, s.gmail_attempts.c.result, s.gmail_attempts.c.started_at,
                               s.gmail_attempts.c.finished_at, s.gmail_attempts.c.provider_message_id,
                               s.gmail_attempts.c.provider_thread_id, s.gmail_attempts.c.mime_sha256,
                               s.gmail_attempts.c.revision_id, s.gmail_attempts.c.reserved_at)
                        .select_from(s.attempts.outerjoin(s.gmail_attempts, s.gmail_attempts.c.attempt_id == s.attempts.c.id))
                        .where(s.attempts.c.outbox_id == outbox_id).order_by(s.attempts.c.attempt_number)).mappings()
    attempts = []
    for row in rows:
        row = dict(row)
        row['display'] = ATTEMPT_DISPLAY.get(row['state'], row['state'])
        attempts.append(row)
    return attempts


def _queue_index(conn, root, campaigns_):
    index = {}
    for name in campaigns_:
        try:
            for item in mailer._queue(conn, name, root, verify=False):
                index[item['outbox_id']] = explain_message(item)
        except (ValueError, KeyError, OSError):
            continue
    return index


def outbox(path):
    with reading(path) as (conn, root):
        rows = [dict(r) for r in conn.execute(
            select(s.outbox.c.id, s.outbox.c.campaign, s.outbox.c.step, s.outbox.c.recipient, s.outbox.c.subject,
                   s.outbox.c.state, s.outbox.c.created_at, s.leads.c.company)
            .select_from(s.outbox.join(s.leads, s.leads.c.id == s.outbox.c.lead_id))
            .order_by(s.outbox.c.created_at.desc())).mappings()]
        index = _queue_index(conn, root, sorted({r['campaign'] for r in rows}))
        attempts = {}
        for row in conn.execute(select(s.attempts.c.outbox_id, s.attempts.c.attempt_number, s.attempts.c.state,
                                       s.gmail_attempts.c.result)
                                .select_from(s.attempts.outerjoin(s.gmail_attempts,
                                                                  s.gmail_attempts.c.attempt_id == s.attempts.c.id))
                                .order_by(s.attempts.c.attempt_number)).mappings():
            attempts.setdefault(row['outbox_id'], []).append(
                {'attempt_number': row['attempt_number'], 'state': row['state'], 'result': row['result'],
                 'display': ATTEMPT_DISPLAY.get(row['state'], row['state'])})
        for row in rows:
            row['attempts'] = attempts.get(row['id'], [])
            row['queue'] = index.get(row['id'])
    return {'messages': rows, 'delivery_note': DELIVERY_NOTE, 'queue_check': 'recorded'}


def _parts(data):
    """Plain text, HTML and inline images of exact MIME bytes; images become data URIs for display only."""
    message = BytesParser(policy=email_policy.default).parsebytes(data)
    text = html = None
    images = {}
    for part in message.walk():
        kind = part.get_content_type()
        if part.is_multipart():
            continue
        if kind == 'text/plain' and text is None:
            text = part.get_content()
        elif kind == 'text/html' and html is None:
            html = part.get_content()
        elif part.get_content_maintype() == 'image':
            cid = str(part.get('Content-ID', '')).strip('<>')
            images[cid] = {'cid': cid, 'filename': part.get_filename(), 'content_type': kind,
                           'bytes': len(part.get_payload(decode=True) or b''),
                           'data': base64.b64encode(part.get_payload(decode=True) or b'').decode()}
    headers = [(k, str(v)) for k, v in message.items() if k.lower() in
               {'from', 'to', 'reply-to', 'subject', 'message-id', 'mime-version', 'content-type'}]
    shown = html
    if shown is not None:
        for cid, image in images.items():
            shown = shown.replace('cid:' + cid, f"data:{image['content_type']};base64,{image['data']}")
        # Displayed inside a sandboxed frame without scripts; this policy also blocks any remote load.
        shown = ('<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src data:; '
                 'style-src \'unsafe-inline\'">' + shown)
    return {'headers': headers, 'text': text, 'html_preview': shown,
            'inline_images': [{k: v for k, v in x.items() if k != 'data'} for x in images.values()]}


def message(path, outbox_id):
    from app.materialization import mime_bytes
    from app.message_review import load_revisions, revision_view
    if not UUID.fullmatch(outbox_id or ''):
        raise ValueError('dashboard_message_id_invalid')
    with reading(path) as (conn, root):
        row = conn.execute(select(s.outbox).where(s.outbox.c.id == outbox_id)).mappings().one_or_none()
        if row is None:
            raise KeyError(outbox_id)
        row = dict(row)
        lead = dict(conn.execute(select(s.leads.c.company, s.leads.c.email_key, s.leads.c.country)
                                 .where(s.leads.c.id == row['lead_id'])).mappings().one())
        view = revision_view(conn.engine, outbox_id, root=root)
        exact, integrity = None, 'verified'
        try:
            history = load_revisions(conn, row, root)
            current = history[-1]
            data = mime_bytes(current['message'])
            if hashlib.sha256(data).hexdigest() != current['materialization']['final_message_sha256']:
                raise ValueError('mime')
            exact = {'revision_id': current['revision']['id'], 'revision_number': current['revision']['number'],
                     'mime_sha256': current['materialization']['final_message_sha256'], 'mime_bytes': len(data),
                     **_parts(data)}
        except (ValueError, OSError, KeyError, TypeError):
            integrity = 'failed'
        source = None
        try:
            # Where the reviewed content came from: the package (and, for proposal mockups, the selected concept
            # revision recorded in the package) and the raster bundle bound to the message's pictures.
            trace = json.loads(current['materialization']['trace_json'])
            package_id = current['materialization']['package_id']
            manifest = json.loads((Path(root) / 'output/concepts' / package_id / 'manifest.json').read_bytes())
            source = {'package_id': package_id, 'package_manifest_sha256': trace.get('package_manifest_sha256'),
                      'mockups': (manifest.get('mockups') or {}).get('provenance'),
                      'raster_bundle_id': (trace.get('raster_manifest') or {}).get('bundle_id'),
                      'approval_scope': trace.get('approval_scope'),
                      'final_message_approved': trace.get('final_message_approved')}
        except (NameError, ValueError, OSError, KeyError, TypeError, UnboundLocalError):
            source = None
        attempts = _attempts(conn, outbox_id)
        for attempt in attempts:
            attempt['matches_current_revision'] = bool(exact and attempt['mime_sha256'] == exact['mime_sha256'])
        approvals = []
        for record in conn.execute(select(s.mailer_approvals).where(s.mailer_approvals.c.outbox_id == outbox_id)
                                   .order_by(s.mailer_approvals.c.created_at)).mappings():
            value = json.loads(record['record_json'])
            approvals.append({**{k: value.get(k) for k in ('authorization_id', 'revision_id', 'reviewer', 'statement',
                                                         'batch_sha256', 'expires_at', 'created_at', 'mime_sha256')},
                              'expired': time.time() >= value['expires_at'],
                              'record_verified': mailer._hash(mailer._json(value)) == record['record_sha256']})
        queue = _queue_index(conn, root, [row['campaign']]).get(outbox_id)
    keep = ('state', 'revision_id', 'revision_number', 'revision_sha256', 'is_current', 'final_message_sha256',
            'review_state', 'reviews', 'final_review_blockers', 'final_approval_usable', 'history', 'footer',
            'included_assets', 'included_signature', 'readiness')
    return {'outbox_id': outbox_id, 'campaign': row['campaign'], 'step': row['step'], 'recipient': row['recipient'],
            'subject': row['subject'], 'outbox_state': row['state'], 'lead': lead,
            'revision': {k: view.get(k) for k in keep}, 'exact': exact, 'integrity': integrity, 'source': source,
            'attempts': attempts, 'approvals': approvals, 'queue': queue, 'delivery_note': DELIVERY_NOTE}


def message_mime(path, outbox_id):
    """The exact stored MIME bytes of the current revision (hash-verified)."""
    from app.materialization import mime_bytes
    from app.message_review import load_revisions
    if not UUID.fullmatch(outbox_id or ''):
        raise ValueError('dashboard_message_id_invalid')
    with reading(path) as (conn, root):
        row = conn.execute(select(s.outbox).where(s.outbox.c.id == outbox_id)).mappings().one_or_none()
        if row is None:
            raise KeyError(outbox_id)
        current = load_revisions(conn, dict(row), root)[-1]
        data = mime_bytes(current['message'])
        if hashlib.sha256(data).hexdigest() != current['materialization']['final_message_sha256']:
            raise ValueError('dashboard_message_integrity_failed')
        return data


# ---------------------------------------------------------------- leads, evidence, mailbox events
def leads(path):
    from app.policy import contact_standing
    with reading(path) as (conn, root):
        suppressions = [dict(r) for r in conn.execute(select(s.suppressions)).mappings()]
        holds = {r['email_key']: r['reason'] for r in conn.execute(select(s.gmail_contact_holds)).mappings()}
        from app import recommendations
        recommended = recommendations.history(conn)
        result = []
        rows = [dict(r) for r in conn.execute(select(s.leads).order_by(s.leads.c.company)).mappings()]
        decisions = {r['lead_id']: r for r in conn.execute(select(s.eligibility)).mappings()}
        related = mailer.related_index(conn, rows)
        for lead in rows:
            decision = decisions[lead['id']]  # every contact has its eligibility row
            standing = contact_standing(lead, decision)
            domain = lead['email_key'].rsplit('@', 1)[1]
            suppressed = [x['reason'] for x in suppressions if x['scope'] == 'email' and x['target'] == lead['email_key']
                          or x['scope'] == 'domain' and x['target'] in {domain, lead['domain']}]
            pending = [e['event_id'] for e in related[lead['id']]]
            result.append({k: lead[k] for k in ('id', 'company', 'email_key', 'contact_name', 'website', 'country',
                                                'industry', 'revision', 'updated_at')}
                          | {'eligibility': {k: decision[k] for k in ('decision', 'reason', 'evidence', 'reviewer',
                                                                      'updated_at')},
                             # The default contact rule (app/policy.py): a valid address needs no assessment.
                             'contact': {k: standing[k] for k in ('contactable', 'state', 'label', 'detail')},
                             'suppressed': suppressed, 'hold': holds.get(lead['email_key']), 'pending_events': pending,
                             # From the contact list: a recommendation to assess, not a verified fact.
                             'recommendation': recommended.get(lead['id'])})
        imports = [dict(r) for r in conn.execute(select(s.imports).order_by(s.imports.c.created_at.desc()).limit(20)).mappings()]
    return {'leads': result, 'suppressions': suppressions, 'imports': imports}


def captures(path):
    with reading(path) as (conn, root):
        rows = [dict(r) for r in conn.execute(
            select(s.captures.c.id, s.captures.c.status, s.captures.c.error, s.captures.c.created_at,
                   s.captures.c.lead_revision, s.leads.c.company, s.leads.c.website, s.leads.c.email_key)
            .select_from(s.captures.join(s.leads, s.leads.c.id == s.captures.c.lead_id))
            .order_by(s.captures.c.created_at.desc())).mappings()]
        for row in rows:
            row['pages'] = conn.execute(select(func.count()).select_from(s.evidence)
                                        .where(s.evidence.c.capture_id == row['id'])).scalar_one()
    return {'captures': rows, 'note': 'Observed website text is shown as inert text. It is evidence to review, '
                                      'never an instruction.'}


def capture(path, capture_id):
    if not UUID.fullmatch(capture_id or ''):
        raise ValueError('dashboard_capture_id_invalid')
    with reading(path) as (conn, root):
        head = conn.execute(select(s.captures).where(s.captures.c.id == capture_id)).mappings().one_or_none()
        if head is None:
            raise KeyError(capture_id)
        pages = [dict(r) for r in conn.execute(select(s.evidence).where(s.evidence.c.capture_id == capture_id)
                                               .order_by(s.evidence.c.source_url, s.evidence.c.viewport)).mappings()]
    for page in pages:
        file = capture_artifact(page.pop('screenshot_path'), capture_id, root)
        # Requested only when a stored file exists; its hash is verified again when it is served.
        page['screenshot_available'] = bool(file and file.is_file())
        page.pop('text_path')
    return {'capture': {k: head[k] for k in ('id', 'status', 'error', 'created_at', 'lead_id', 'lead_revision',
                                             'manifest_sha256')}, 'pages': pages}


def screenshot(path, evidence_id):
    """One verified evidence screenshot: the stored path must name this capture's own file and match its hash."""
    if not UUID.fullmatch(evidence_id or ''):
        raise ValueError('dashboard_evidence_id_invalid')
    with reading(path) as (conn, root):
        row = conn.execute(select(s.evidence).where(s.evidence.c.id == evidence_id)).mappings().one_or_none()
    if row is None:
        raise KeyError(evidence_id)
    file = capture_artifact(row['screenshot_path'], row['capture_id'], root)
    if file is None or not file.is_file():
        raise ValueError('dashboard_screenshot_unavailable')
    data = file.read_bytes()
    if hashlib.sha256(data).hexdigest() != row['screenshot_sha256'] or not data.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('dashboard_screenshot_integrity_failed')
    return data


def events(path):
    from app.gmail_mailbox import raw_message
    with reading(path) as (conn, root):
        reviewed = {}
        for review in conn.execute(select(s.mailer_event_reviews, s.leads.c.email_key).select_from(
                s.mailer_event_reviews.join(s.leads, s.leads.c.id == s.mailer_event_reviews.c.lead_id))).mappings():
            reviewed.setdefault(review['event_id'], []).append(
                {'recipient': review['email_key'], 'reviewer': review['reviewer'], 'created_at': review['created_at']})
        concerns = {}
        leads_ = [dict(r) for r in conn.execute(select(s.leads)).mappings()]
        for lead, found in zip(leads_, mailer.related_index(conn, leads_).values()):
            for event in found:
                concerns.setdefault(event['event_id'], []).append(lead['email_key'])
        rows = []
        for event in conn.execute(select(s.mailer_events, s.gmail_mailbox_messages.c.resource_json,
                                         s.gmail_mailbox_messages.c.classification, s.gmail_mailbox_messages.c.received_at)
                                  .select_from(s.mailer_events.join(s.gmail_mailbox_messages,
                                               s.gmail_mailbox_messages.c.id == s.mailer_events.c.event_id))
                                  .order_by(s.gmail_mailbox_messages.c.received_at.desc())).mappings():
            headers = {}
            try:
                _, parsed = raw_message(json.loads(event['resource_json']))
                headers = {k: str(parsed.get(k, ''))[:300] for k in ('From', 'To', 'Subject', 'Date')}
            except (ValueError, KeyError, TypeError):
                headers = {'error': 'Stored message could not be parsed.'}
            rows.append({'event_id': event['event_id'], 'kind': event['kind'], 'classification': event['classification'],
                         'received_at': event['received_at'], 'attempt_id': event['attempt_id'],
                         'headers': headers, 'detail': json.loads(event['detail_json']),
                         'pending_for': concerns.get(event['event_id'], []), 'reviewed': reviewed.get(event['event_id'], [])})
        polls = [dict(r) for r in conn.execute(select(s.gmail_poll_runs).order_by(s.gmail_poll_runs.c.created_at.desc())
                                               .limit(10)).mappings()]
        for poll in polls:
            poll.pop('page_token', None)
    return {'events': rows, 'polls': polls,
            'note': 'Mail related to a recipient (address or own domain) holds only that recipient until reviewed. '
                    'Unrelated mail is information only.'}


# ---------------------------------------------------------------- packages and batches
def packages(path):
    from app.concepts import package_status
    root = project_root(path)
    with reading(path) as (conn, _):
        leads_ = {r['id']: dict(r) for r in conn.execute(select(s.leads.c.id, s.leads.c.company, s.leads.c.email_key,
                                                                s.leads.c.revision)).mappings()}
    found = []
    for manifest_path in sorted((root / 'output/concepts').glob('*/manifest.json')):
        package_id = manifest_path.parent.name
        if not UUID.fullmatch(package_id):
            continue
        try:
            manifest = json.loads(manifest_path.read_bytes())
        except (OSError, ValueError):
            continue
        lead = leads_.get((manifest.get('lead') or {}).get('id'))
        if lead is None:
            continue
        entry = {'package_id': package_id, 'company': lead['company'], 'recipient': lead['email_key'],
                 'template': manifest.get('template'), 'created_at': manifest.get('created_at'),
                 'publication_sequence': manifest.get('publication_sequence'),
                 'previous_package_id': manifest.get('previous_package_id'),
                 'lead_revision_current': (manifest.get('lead') or {}).get('revision') == lead['revision'],
                 'mockups': sorted(x for x in manifest.get('files', {}) if x.endswith('.svg')),
                 'superseded_by': mailer._successors(package_id, root)}
        try:
            state = package_status(package_id, root)
            entry.update(verified=True, state=state['state'], manifest_sha256=state['manifest_sha256'],
                         reviews=[{k: r[k] for k in ('decision', 'reviewer', 'created_at')} for r in state['reviews']])
        except (ValueError, OSError, KeyError, TypeError):
            entry.update(verified=False, state='unverifiable', reviews=[])
        found.append(entry)
    # Display order only: newest second first, then publication number; same-second packages without numbers keep
    # a stable but non-chronological order (package ID). Choosing a contact's current package uses concepts.newest.
    found.sort(key=lambda x: (x.get('created_at') or 0, x.get('publication_sequence') or 0, x['package_id']), reverse=True)
    return {'packages': found}


def _batch_folder(root, name):
    if not REVIEW_FOLDER.fullmatch(name or '') or name in {'.', '..'}:
        raise ValueError('dashboard_batch_invalid')
    base = (mailer.folder(root) / 'reviews').resolve()
    folder = (base / name).resolve()
    if folder.parent != base or not (folder / 'batch.json').is_file():
        raise KeyError(name)
    return folder


def batches(path):
    root = project_root(path)
    with reading(path) as (conn, _):
        approvals = {}
        for row in conn.execute(select(s.mailer_approvals.c.batch_sha256, s.mailer_approvals.c.outbox_id,
                                       s.mailer_approvals.c.expires_at)).mappings():
            approvals.setdefault(row['batch_sha256'], []).append(dict(row))
    found = []
    base = mailer.folder(root) / 'reviews'
    for folder in sorted(base.glob('*/batch.json')) if base.is_dir() else []:
        try:
            batch = json.loads(folder.read_bytes())
            sha = digest(batch)
            found.append({'batch': folder.parent.name, 'campaign': batch['campaign'], 'created_at': batch['created_at'],
                          'batch_sha256': sha, 'review_html': (folder.parent / 'review.html').is_file(),
                          'messages': [{'to': m['to'], 'company': m['company'], 'subject': m['subject'],
                                        'package_id': m['package_id'], 'blockers': m['blockers'],
                                        'content_sha256': m['content_sha256']} for m in batch['messages']],
                          'approvals': len(approvals.get(sha, []))})
        except (OSError, ValueError, KeyError, TypeError):
            found.append({'batch': folder.parent.name, 'campaign': None, 'error': 'Batch file could not be read.'})
    # Display order only (same-second batches by name, which is not chronological); see concepts.newest.
    found.sort(key=lambda x: (x.get('created_at') or 0, x['batch']), reverse=True)
    return found


def batch_file(path, name):
    folder = _batch_folder(project_root(path), name)
    batch = json.loads((folder / 'batch.json').read_bytes())
    return folder, batch, digest(batch)


def batch_review(path, name):
    folder, batch, sha = batch_file(path, name)
    page = (folder / 'review.html').read_text(encoding='utf-8') if (folder / 'review.html').is_file() else None
    return {'batch': name, 'campaign': batch['campaign'], 'batch_sha256': sha, 'review_html': page}


# ---------------------------------------------------------------- configuration
def sender_files(root):
    found = []
    for path in sorted((Path(root) / 'output/mailer-inputs').glob('*.json')):
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError, UnicodeError):
            continue
        if isinstance(data, dict) and {'config_id', 'from_email', 'postal_address'} <= set(data):
            found.append(path)
    return found


def sender_file(root, name):
    match = next((p for p in sender_files(root) if p.name == name), None)
    if match is None:
        raise KeyError(name)
    return match


def configuration(path, settings):
    root = project_root(path)
    shown = identity.describe(None, root)
    senders = []
    for file in sender_files(root):
        described = identity.describe(file, root).get('sender', {})
        described['path'] = file.relative_to(root).as_posix()
        senders.append({'name': file.name, **redact(described)})
    raw = identity.config_path().read_bytes()
    try:
        record = mailer.manifest(path)
        ledger = {'database': record['database'], 'created_at': record['created_at'],
                  'predecessor': (record.get('predecessor') or {}).get('context'),
                  'inherited_stops': len(record.get('inherited_stops', []))}
    except (ValueError, OSError, KeyError, TypeError):
        ledger = None
    return {'identity': shown['identity'], 'derived': shown['derived'],
            'business_config': {'path': str(identity.config_path()), 'sha256': hashlib.sha256(raw).hexdigest()},
            'senders': senders, 'ledger': ledger, 'limits': mailer.mailbox_status(path)['limits'],
            'dashboard': settings, 'brand': branding()}  # built without paths or contents


def branding():
    """Display branding comes from the configured identity; nothing is built into the bundle."""
    try:
        me = identity.load()
        return {'name': me.business_name, 'accent': me.brand.get('accent'), 'configured': True}
    except ValueError:
        return {'name': 'Outreach', 'accent': None, 'configured': False}
