"""Automatic campaigns: lead -> website evidence -> brief -> mockups -> email -> package -> pictures -> review batch ->
authorization -> paced sending -> mailbox polling, without per-item human approval.

The authorization source is an explicit, versioned CAMPAIGN AUTOMATION POLICY that an operator writes and starts in the
dashboard (who enabled it, the statement, the leads, the sender, the offer and the limits). Every automated decision is
recorded through the existing services under the policy's own actor name ("Automatic campaign policy <campaign> v<n>"),
never as a person's review: the mockup selection, the package review, the final message review, the Gmail
authorization and the mailer approval all name the policy and its record hash.

Nothing here bypasses a send gate: eligibility, suppressions, reply/opt-out/bounce holds, duplicate contact, campaign
targeting, quotas, pacing, poll freshness and uncertain-attempt reconciliation are the existing checks in
app/mailer.py, app/policy.py and app/gmail_delivery.py, run again at every send. Cosmetic visual notes never block;
technical problems do: the lead is skipped with the reason after the configured number of design runs, and other leads
continue. A temporary AI provider failure (app/ai_provider.TRANSIENT_CODES) is a shared, persisted cooldown with bounded
backoff, never a lead's attempt; finished briefs and designs are reused when a step runs again. An unavailable mockup
renderer (Docker engine or image) is likewise a shared, persisted wait with bounded backoff (renderer_state): readiness
is checked before a design is requested, and a design that arrived while Docker disappeared is saved in its revision
and rendered again later through the 'render' stage without a new model request. A local daily AI limit (estimated
daily cost, daily run count, request cap) makes the campaign wait until the limit admits a run again, with the limiting
configuration field and the next allowed time, never a lead's attempt. A lead whose website gives no usable page
continues on its imported contact record when that says enough (app/lead_facts.py), or is skipped with a recoverable
"needs evidence" reason. An uncertain send is reconciled from Sent evidence (read only) and never blindly resent.

State lives in output/automation/automation.db (dashboard runtime state, like output/dashboard/jobs.db; never the
mailer ledger). Each step runs as a dashboard job (lanes, logs, cancellation, idempotency keys) and records its outcome
here, so a restarted dashboard continues from the last completed step.

Preparation modes (the policy's 'mode'; MODES). 'ai_mockups' is the chain above. 'template_email' prepares each email
from the campaign's activated template (app/email_templates.py) and the stored contact record only
(app/personalization.py): check -> template -> package -> batch -> authorize -> send. It needs no AI model, key,
budget or cooldown, no capture browser, no renderer, no brief, mockup or website visit; an unavailable AI provider or
Docker never blocks it. Both modes share the same package, materialization, authorization, mailer, suppression, reply
handling and audit records. A template problem is a campaign-wide wait (kind 'template'), never a contact skip; a
contact that lacks a field the template requires is a recoverable 'needs template data' skip without an attempt.
Templates are immutable versions; a version is used only once activated by a new policy version, which re-prepares
unsent messages of an earlier version (their authorizations are revoked; delivery history is never touched).
Each contact row carries an epoch: a conversion or re-preparation increments it, and a step started under an earlier
epoch (a job queued or running before) changes nothing when it finishes.
"""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading
import time

VERSION = 2  # policy records: version 2 adds 'mode' and, for template email-only campaigns, 'template'
MODES = {'template_email': 'Template email only', 'ai_mockups': 'AI-assisted email and mockups'}
LEGACY_MODE = 'ai_mockups'  # policies saved before preparation modes existed
LIMITS = {  # name: (low, high, default)
    'max_design_runs': (1, 3, 2),          # mockup runs per lead (each run: a design + at most one correction)
    'max_text_runs': (1, 3, 2),            # brief / email runs per lead
    # Automatic sends per campaign per 24 hours; 0 = no additional campaign count cap (mailbox pacing, the mailbox's
    # own daily setting and Gmail's limits still apply).
    'daily_sends': (0, 500, 20),
    'min_interval_seconds': (10, 86400, 600),   # at least this long between this campaign's sends (mailbox pacing too)
    'poll_interval_seconds': (10, 7200, 900),   # mailbox reading for replies, opt-outs and bounces (shared mailbox)
    'authorization_days': (1, 30, 7),      # how long an automatic authorization stays usable
    'monitor_days': (1, 365, 30),          # mailbox reading for replies and opt-outs after the last send
    'preparation_slots': (1, 3, 2),        # contacts prepared at the same time (one AI request, one browser at a time)
}
AI_STAGES = ('check', 'evidence', 'brief', 'mockups', 'select', 'email', 'package', 'raster', 'batch', 'authorize')
TEMPLATE_STAGES = ('check', 'template', 'package', 'batch', 'authorize')
STAGES = AI_STAGES + ('template',)
MODE_STAGES = {'ai_mockups': AI_STAGES, 'template_email': TEMPLATE_STAGES}
TERMINAL = ('sent', 'skipped', 'failed', 'stopped')
TEMPLATE_WAIT = ('Campaign template problem (fix or activate the template on the Automatic campaigns page; no contact '
                 'attempt is used): ')
NEEDS_DATA = 'needs template data: '
CONVERSION_NEEDED = ('Prepared under the other preparation mode: run the conversion (python -m app automation-convert '
                     '<campaign> --operator NAME, preview then --execute) while the campaign is paused.')
# Each preparation step runs in the lane of the resource it uses, so one contact's website capture or picture
# rendering overlaps another contact's AI request; the lanes keep one AI request and one capture browser at a time.
STAGE_KIND = {'check': 'auto_finish', 'evidence': 'auto_capture', 'brief': 'auto_prepare', 'mockups': 'auto_prepare',
              'email': 'auto_prepare', 'select': 'auto_finish', 'package': 'auto_finish', 'raster': 'auto_render',
              'batch': 'auto_finish', 'authorize': 'auto_finish', 'template': 'auto_finish'}
# Why a ready message is waiting, in plain words (the binding constraint of send_schedule).
SEND_WAIT = {'campaign_spacing': 'seconds between sends of this campaign',
             'campaign_daily': 'this campaign\'s sends per 24 hours',
             'mailbox_window': 'the mailbox pacing window (all campaigns)',
             'mailbox_daily': 'the mailbox daily limit (all campaigns)',
             'provider_backoff': 'Gmail asked to wait, or a temporary Gmail error is backing off',
             'mailer_paused': 'the mailer is paused (resume it to send)',
             'mailbox_attention': 'the Gmail check needs attention (see the message above)'}
BACKOFF_BASE, BACKOFF_MAX = 60, 3600   # temporary Gmail errors: 60 s, doubling, at most an hour (Retry-After wins)
# A mailbox read that fails for a reason no automatic retry can fix (the signed-in account is not the sending
# address, Gmail rejected the sign-in or the request, a ledger/connection mismatch): the campaigns that wanted the read
# show it as "needs attention" (run waiting_kind MAILBOX_KIND) and no read or send is scheduled for them until the
# operator corrects it and presses Check Gmail again (check_mailbox) or Resume. Every other read failure is temporary:
# the shared bounded backoff above, and after MAILBOX_ATTENTION_FAILURES failures in a row the campaign also shows it
# as needing attention while the retries go on.
MAILBOX_KIND = 'mailbox'
MAILBOX_ATTENTION = 'Gmail check needs attention: '
MAILBOX_ATTENTION_STATUSES = frozenset({400, 401})
MAILBOX_ATTENTION_FAILURES = 5
# Temporary AI provider problems (HTTP 503 "high demand", unreachable, timeout, rate limit): a workspace-wide
# cooldown, 30 s doubling to an hour with ±25% jitter (Retry-After wins), shared by every campaign and contact, so
# one outage costs no contact an attempt. Availability retries are counted apart from design/text attempts.
AI_BACKOFF_BASE, AI_BACKOFF_MAX, AI_JITTER = 30, 3600, 0.25
# A provider's own Retry-After is honoured even when it is longer than the backoff ceiling (a daily quota can ask for
# many hours); only an implausible value is bounded, to two days. A daily quota without any retry information waits
# the full backoff ceiling at once instead of probing the exhausted quota every 30 seconds.
AI_RETRY_AFTER_MAX = 2 * 86400
MODEL_STAGES = ('brief', 'mockups', 'email')
PROVIDER_WAIT = 'AI provider temporarily unavailable'
CONFIG_BLOCK = ('AI configuration problem (fix config/ai.json in the project folder or the API key variable; Setup '
                '→ AI concept generation shows the current problem; no contact attempt is used): ')
CONFIG_CODES = ('ai_config_invalid', 'ai_config_obsolete')
CONFIG_WAIT_SECONDS = 900
REFRESH_MIN_AGE = 60   # a 'config' or 'limit' wait is re-evaluated early only after it has stood this long
# Kinds of a campaign-wide wait (runs.waiting_kind). 'config' (a local configuration problem: the file, the SDK, the
# key variable) and 'limit' are re-evaluated by refresh_waits: once the configuration loads and the limit admits a
# run, the wait ends without waiting for its recorded deadline. 'access' (the provider refused the key, project or
# model) cannot be re-checked locally without a request, so it keeps its full wait: one request per wait, never a
# tight retry loop.
WAIT_KINDS = ('config', 'access', 'limit', 'busy', 'capture', 'infrastructure', 'breaker', 'template')
LOCAL_CONFIG_CODES = ('ai_config_invalid', 'ai_config_obsolete', 'ai_not_configured', 'ai_not_ready', 'ai_sdk_missing',
                      'ai_credentials_missing', 'ai_cost_limit', 'ai_call_limit', 'ai_budget')
# Repeated identical failures of unknown kind at one stage across different contacts look campaign-wide (for example
# an unrecognised provider or tooling error): after this many contacts in a row (with no success of that stage in
# between) the campaign waits instead of spending more attempts, so one shared fault never sweeps through the list
# marking every contact skipped. Two, because at most `preparation_slots` (default 2) contacts are prepared at once:
# a larger number would let both prepared contacts use up their attempts before the breaker could trip.
BREAKER_CONTACTS = 2
BREAKER_WAIT = 900
# The isolated mockup renderer (Docker engine or the outreach-render image) unavailable: a workspace-wide wait with
# bounded backoff (60 s doubling to 15 minutes), shared by every campaign and contact, never a design attempt. A
# design that arrived meanwhile is saved and rendered again later without a new model request.
RENDER_BACKOFF_BASE, RENDER_BACKOFF_MAX = 60, 900
RENDERER_WAIT = 'Mockup renderer unavailable'
# Local daily limits (estimated daily cost, daily run count, request cap): the campaign waits until the limit
# admits a run again (bounded to an hour between checks), never a contact's attempt.
LIMIT_WAIT = 'AI daily limit reached (no contact attempt is used): '
LIMIT_WAIT_MAX = 3600
LOCAL_ATTEMPTS = 3       # non-model steps (capture, package, pictures, batch, authorization) are retried this often
MAX_LEADS = 500
EVIDENCE_PAGES = 4
TICK_SECONDS = 5
AUTOMATIC_CAPTURE_PAGES = None  # homepage and its linked about/contact/service pages


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode('utf-8')).hexdigest()


# ---------------------------------------------------------------- store
class Store:
    """The automation's own SQLite file. All writes are short transactions; readers see committed state only."""

    def __init__(self, root):
        self.path = Path(root) / 'output' / 'automation' / 'automation.db'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self.connect() as conn:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS policies (campaign TEXT NOT NULL, version INTEGER NOT NULL, record TEXT NOT NULL,
                sha256 TEXT NOT NULL, created_at REAL NOT NULL, PRIMARY KEY (campaign, version));
            CREATE TABLE IF NOT EXISTS runs (campaign TEXT PRIMARY KEY, version INTEGER NOT NULL, state TEXT NOT NULL,
                reason TEXT, waiting TEXT, waiting_until REAL, last_send_at REAL, last_poll_at REAL,
                started_by TEXT, updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS leads (campaign TEXT NOT NULL, lead_id TEXT NOT NULL, position INTEGER NOT NULL,
                company TEXT, email TEXT, stage TEXT NOT NULL, status TEXT NOT NULL, attempts TEXT NOT NULL,
                job_id TEXT, data TEXT NOT NULL, reason TEXT, updated_at REAL NOT NULL, PRIMARY KEY (campaign, lead_id));
            CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, campaign TEXT NOT NULL,
                lead_id TEXT, at REAL NOT NULL, level TEXT NOT NULL, text TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS sends (attempt_id TEXT PRIMARY KEY, campaign TEXT NOT NULL, lead_id TEXT,
                state TEXT NOT NULL, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS mailbox_state (id INTEGER PRIMARY KEY CHECK (id = 1), backoff_until REAL,
                failures INTEGER NOT NULL DEFAULT 0, reason TEXT, updated_at REAL);
            CREATE TABLE IF NOT EXISTS provider_state (id INTEGER PRIMARY KEY CHECK (id = 1), backoff_until REAL,
                failures INTEGER NOT NULL DEFAULT 0, reason TEXT, since REAL, updated_at REAL);
            CREATE TABLE IF NOT EXISTS renderer_state (id INTEGER PRIMARY KEY CHECK (id = 1), backoff_until REAL,
                failures INTEGER NOT NULL DEFAULT 0, reason TEXT, since REAL, updated_at REAL);
            CREATE TABLE IF NOT EXISTS failure_streak (id INTEGER PRIMARY KEY AUTOINCREMENT, campaign TEXT NOT NULL,
                stage TEXT NOT NULL, lead_id TEXT NOT NULL, signature TEXT NOT NULL, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS templates (campaign TEXT NOT NULL, version INTEGER NOT NULL, record TEXT NOT NULL,
                sha256 TEXT NOT NULL, created_at REAL NOT NULL, PRIMARY KEY (campaign, version));
            CREATE TABLE IF NOT EXISTS campaign_sources (campaign TEXT PRIMARY KEY, upload_id TEXT UNIQUE,
                request_key TEXT UNIQUE, filename TEXT, sha256 TEXT, batch_id TEXT, lead_ids TEXT NOT NULL,
                state TEXT NOT NULL, created_by TEXT, created_at REAL NOT NULL, counts TEXT);
            CREATE TABLE IF NOT EXISTS deleted_campaigns (campaign TEXT PRIMARY KEY, state TEXT NOT NULL,
                reason TEXT, requested_by TEXT, requested_at REAL NOT NULL, finished_at REAL, plan TEXT, report TEXT);
            """)
            columns = {r[1] for r in conn.execute('PRAGMA table_info(runs)')}
            for column, kind in (('next_send_at', 'REAL'), ('next_send_reason', 'TEXT'), ('waiting_kind', 'TEXT')):
                if column not in columns:  # additive: older automation files gain the column, values untouched
                    conn.execute(f'ALTER TABLE runs ADD COLUMN {column} {kind}')
            if 'epoch' not in {r[1] for r in conn.execute('PRAGMA table_info(leads)')}:
                conn.execute('ALTER TABLE leads ADD COLUMN epoch INTEGER NOT NULL DEFAULT 0')

    @contextmanager
    def connect(self):
        with self._lock:
            conn = sqlite3.connect(self.path, timeout=30)
            conn.row_factory = sqlite3.Row
            try:
                with conn:
                    yield conn
            finally:
                conn.close()

    def event(self, campaign, text, level='info', lead_id=None):
        with self.connect() as conn:
            conn.execute('INSERT INTO events (campaign, lead_id, at, level, text) VALUES (?,?,?,?,?)',
                         (campaign, lead_id, time.time(), level, str(text)[:2000]))

    def policy(self, campaign, version=None):
        with self.connect() as conn:
            row = conn.execute('SELECT * FROM policies WHERE campaign=? ' + ('AND version=? ' if version else '')
                               + 'ORDER BY version DESC LIMIT 1', (campaign, version) if version else (campaign,)).fetchone()
        if row is None:
            return None
        if sha(row['record']) != row['sha256']:
            raise ValueError(f'automation_policy_integrity: the stored policy of {campaign} changed on disk.')
        return {**json.loads(row['record']), 'sha256': row['sha256']}

    def run(self, campaign):
        with self.connect() as conn:
            row = conn.execute('SELECT * FROM runs WHERE campaign=?', (campaign,)).fetchone()
        return dict(row) if row else None

    def set_run(self, campaign, **values):
        values['updated_at'] = time.time()
        with self.connect() as conn:
            keys = ', '.join(f'{k}=?' for k in values)
            conn.execute(f'UPDATE runs SET {keys} WHERE campaign=?', (*values.values(), campaign))

    def leads(self, campaign):
        with self.connect() as conn:
            rows = conn.execute('SELECT * FROM leads WHERE campaign=? ORDER BY position', (campaign,)).fetchall()
        return [{**dict(r), 'attempts': json.loads(r['attempts']), 'data': json.loads(r['data'])} for r in rows]

    def lead(self, campaign, lead_id):
        return next((x for x in self.leads(campaign) if x['lead_id'] == lead_id), None)

    def update_lead(self, campaign, lead_id, expect_epoch=None, **values):
        """Change one contact row; with expect_epoch only while its epoch is unchanged (a step that started before a
        conversion or re-preparation writes nothing). Returns whether the row changed."""
        for key in ('attempts', 'data'):
            if key in values:
                values[key] = _json(values[key])
        values['updated_at'] = time.time()
        with self.connect() as conn:
            keys = ', '.join(f'{k}=?' for k in values)
            where = 'campaign=? AND lead_id=?' + (' AND epoch=?' if expect_epoch is not None else '')
            cursor = conn.execute(f'UPDATE leads SET {keys} WHERE {where}', (*values.values(), campaign, lead_id,
                                                                            *(() if expect_epoch is None else
                                                                              (expect_epoch,))))
            return cursor.rowcount > 0

    # Campaign templates (app/email_templates.py): immutable versions; a policy version activates one by hash.
    def template(self, campaign, version):
        with self.connect() as conn:
            row = conn.execute('SELECT * FROM templates WHERE campaign=? AND version=?', (campaign, version)).fetchone()
        if row is None:
            return None
        if sha(row['record']) != row['sha256']:
            raise ValueError(f'automation_template_integrity: template v{version} of {campaign} changed on disk.')
        return {**json.loads(row['record']), 'sha256': row['sha256']}

    def templates(self, campaign, strict=True):
        """Every saved version; strict=False reports a version that fails its integrity check instead of raising."""
        with self.connect() as conn:
            versions = [r[0] for r in conn.execute('SELECT version FROM templates WHERE campaign=? ORDER BY version',
                                                   (campaign,))]
        found = []
        for version in versions:
            try:
                found.append(self.template(campaign, version))
            except ValueError as exc:
                if strict:
                    raise
                found.append({'version': version, 'integrity': 'failed', 'error': str(exc)})
        return found

    def events(self, campaign, limit=80):
        with self.connect() as conn:
            rows = conn.execute('SELECT * FROM events WHERE campaign=? ORDER BY id DESC LIMIT ?', (campaign, limit)).fetchall()
        return [dict(r) for r in rows]

    def campaigns(self):
        """Campaigns with a policy, without those being deleted (app/campaign_flow.py): the scheduler, the pages and
        every other caller ignore a campaign from the moment its deletion is requested."""
        with self.connect() as conn:
            return [r[0] for r in conn.execute(
                'SELECT DISTINCT campaign FROM policies WHERE campaign NOT IN (SELECT campaign FROM deleted_campaigns) '
                'ORDER BY campaign').fetchall()]

    # Campaigns created from an uploaded CSV (app/campaign_flow.py): the file, its import batch and the members.
    def source(self, campaign):
        with self.connect() as conn:
            row = conn.execute('SELECT * FROM campaign_sources WHERE campaign=?', (campaign,)).fetchone()
        return None if row is None else {**dict(row), 'lead_ids': json.loads(row['lead_ids']),
                                         'counts': json.loads(row['counts'] or '{}')}

    def sources(self):
        with self.connect() as conn:
            rows = conn.execute('SELECT * FROM campaign_sources WHERE campaign NOT IN (SELECT campaign FROM '
                                'deleted_campaigns) ORDER BY created_at').fetchall()
        return [{**dict(r), 'lead_ids': json.loads(r['lead_ids']), 'counts': json.loads(r['counts'] or '{}')}
                for r in rows]

    # Campaign deletion: a tombstone from the request on, so no step, send or schedule acts for the campaign again.
    def tombstone(self, campaign):
        with self.connect() as conn:
            row = conn.execute('SELECT * FROM deleted_campaigns WHERE campaign=?', (campaign,)).fetchone()
        return None if row is None else {**dict(row), 'plan': json.loads(row['plan'] or 'null'),
                                         'report': json.loads(row['report'] or 'null')}

    def tombstones(self, states=None):
        with self.connect() as conn:
            rows = conn.execute('SELECT campaign FROM deleted_campaigns ORDER BY requested_at').fetchall()
        found = [self.tombstone(r[0]) for r in rows]
        return [x for x in found if states is None or x['state'] in states]

    def deleted(self, campaign):
        """Whether the campaign is being deleted or was deleted (its steps, sends and reads do nothing)."""
        with self.connect() as conn:
            return conn.execute('SELECT 1 FROM deleted_campaigns WHERE campaign=?', (campaign,)).fetchone() is not None

    # Mailbox-wide provider backoff, shared by every campaign that uses the mailbox.
    def mailbox_state(self):
        with self.connect() as conn:
            row = conn.execute('SELECT * FROM mailbox_state WHERE id=1').fetchone()
        return dict(row) if row else {'backoff_until': None, 'failures': 0, 'reason': None, 'updated_at': None}

    def provider_error(self, exc, operation, now=None, reason=None):
        """Record a temporary Gmail failure: wait Retry-After when Gmail sent one, else 60 s doubling up to an hour.
        Returns the time sending and reading may continue. `reason` replaces the generated text (a local wait)."""
        now = now or time.time()
        failures = (self.mailbox_state()['failures'] or 0) + 1
        retry = getattr(exc, 'retry_after', None)
        delay = retry if isinstance(retry, int) and retry >= 0 else min(BACKOFF_MAX, BACKOFF_BASE * 2 ** (failures - 1))
        until = now + max(10, delay)
        status_ = getattr(exc, 'status', None)
        reason = reason or (f'Gmail {operation} failed' + (f' (HTTP {status_})' if status_ else '')
                            + (f'; Gmail asked to wait {retry} s' if isinstance(retry, int)
                               else f'; backing off {round(until - now)} s'))
        with self.connect() as conn:
            conn.execute('INSERT INTO mailbox_state (id, backoff_until, failures, reason, updated_at) VALUES (1,?,?,?,?) '
                         'ON CONFLICT(id) DO UPDATE SET backoff_until=excluded.backoff_until, failures=excluded.failures, '
                         'reason=excluded.reason, updated_at=excluded.updated_at', (until, failures, reason, now))
        return until, reason

    def provider_ok(self):
        with self.connect() as conn:
            conn.execute('UPDATE mailbox_state SET backoff_until=NULL, failures=0, reason=NULL, updated_at=? WHERE id=1',
                         (time.time(),))

    # Workspace-wide AI provider cooldown (every campaign and contact share it); persisted, so a restart keeps it.
    def ai_state(self):
        with self.connect() as conn:
            row = conn.execute('SELECT * FROM provider_state WHERE id=1').fetchone()
        state = dict(row) if row else {'backoff_until': None, 'failures': 0, 'reason': None, 'since': None,
                                       'updated_at': None}
        state['active'] = bool(state['backoff_until'] and state['backoff_until'] > time.time())
        return state

    def ai_error(self, reason, retry_after=None, now=None):
        """Record a temporary AI provider failure: wait Retry-After when the provider sent one (honoured even beyond
        the backoff ceiling, bounded only to AI_RETRY_AFTER_MAX), else 30 s doubling to an hour with jitter. Returns
        (time model steps may continue, reason)."""
        now = now or time.time()
        state = self.ai_state()
        failures = (state['failures'] or 0) + 1
        if isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool) and retry_after >= 0:
            delay = min(AI_RETRY_AFTER_MAX, retry_after)
        else:
            base = min(AI_BACKOFF_MAX, AI_BACKOFF_BASE * 2 ** (failures - 1))
            delay = min(AI_BACKOFF_MAX, base * (1 + AI_JITTER * (2 * _jitter() - 1)))
        until = now + max(10, delay)
        text = f'{PROVIDER_WAIT}: {str(reason)[:300]}'
        with self.connect() as conn:
            conn.execute('INSERT INTO provider_state (id, backoff_until, failures, reason, since, updated_at) '
                         'VALUES (1,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET backoff_until=excluded.backoff_until, '
                         'failures=excluded.failures, reason=excluded.reason, since=COALESCE(provider_state.since, '
                         'excluded.since), updated_at=excluded.updated_at',
                         (until, failures, text, state['since'] or now, now))
        return until, text

    def ai_ok(self):
        if self.ai_state()['failures']:
            with self.connect() as conn:
                conn.execute('UPDATE provider_state SET backoff_until=NULL, failures=0, reason=NULL, since=NULL, '
                             'updated_at=? WHERE id=1', (time.time(),))

    # Workspace-wide wait for the isolated mockup renderer (Docker engine or image), persisted like the AI cooldown.
    def renderer_state(self):
        with self.connect() as conn:
            row = conn.execute('SELECT * FROM renderer_state WHERE id=1').fetchone()
        state = dict(row) if row else {'backoff_until': None, 'failures': 0, 'reason': None, 'since': None,
                                       'updated_at': None}
        state['active'] = bool(state['backoff_until'] and state['backoff_until'] > time.time())
        return state

    def renderer_error(self, reason, now=None):
        """Record that the renderer was unavailable: wait 60 s doubling to 15 minutes (bounded; no jitter needed,
        the probe is local). Returns (time mockup steps may continue, reason)."""
        now = now or time.time()
        state = self.renderer_state()
        failures = (state['failures'] or 0) + 1
        until = now + min(RENDER_BACKOFF_MAX, RENDER_BACKOFF_BASE * 2 ** (failures - 1))
        text = f'{RENDERER_WAIT}: {str(reason)[:400]}'
        with self.connect() as conn:
            conn.execute('INSERT INTO renderer_state (id, backoff_until, failures, reason, since, updated_at) '
                         'VALUES (1,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET backoff_until=excluded.backoff_until, '
                         'failures=excluded.failures, reason=excluded.reason, since=COALESCE(renderer_state.since, '
                         'excluded.since), updated_at=excluded.updated_at',
                         (until, failures, text, state['since'] or now, now))
        return until, text

    def renderer_ok(self):
        if self.renderer_state()['failures']:
            with self.connect() as conn:
                conn.execute('UPDATE renderer_state SET backoff_until=NULL, failures=0, reason=NULL, since=NULL, '
                             'updated_at=? WHERE id=1', (time.time(),))

    # Unknown failures per campaign and stage, cleared when that stage succeeds for any contact: the breaker that
    # stops one shared fault from spending every contact's attempts (BREAKER_CONTACTS).
    def note_failure(self, campaign, stage, lead_id, signature):
        """Record one unclassified failure; returns how many different contacts in a row (newest first, this stage)
        failed with this same signature."""
        with self.connect() as conn:
            conn.execute('INSERT INTO failure_streak (campaign, stage, lead_id, signature, at) VALUES (?,?,?,?,?)',
                         (campaign, stage, lead_id, signature, time.time()))
            rows = conn.execute('SELECT lead_id, signature FROM failure_streak WHERE campaign=? AND stage=? '
                                'ORDER BY id DESC LIMIT 50', (campaign, stage)).fetchall()
        contacts = set()
        for row in rows:
            if row['signature'] != signature:
                break
            contacts.add(row['lead_id'])
        return len(contacts)

    def clear_failures(self, campaign, stage):
        with self.connect() as conn:
            conn.execute('DELETE FROM failure_streak WHERE campaign=? AND stage=?', (campaign, stage))


def _jitter():
    """A uniform value in [0, 1) for the backoff jitter (replaced in tests)."""
    import random
    return random.random()


# ---------------------------------------------------------------- policy
def actor(policy):
    return f'Automatic campaign policy {policy["campaign"]} v{policy["version"]}'[:120]


def _text(value, name, low, high):
    if not isinstance(value, str) or not low <= len(value.strip()) <= high:
        raise ValueError(f'automation_policy_invalid: {name} needs {low}-{high} characters.')
    return value.strip()


def mode(policy):
    """The preparation mode of a policy record ('ai_mockups' for records saved before modes existed)."""
    return (policy or {}).get('mode') or LEGACY_MODE


def stages_for(policy):
    return MODE_STAGES[mode(policy)]


def _optional_text(value, name, low, high):
    if value in (None, ''):
        return None
    return _text(value, name, low, high)


def save_template(store, campaign, body, operator, note=None):
    """Validate and append a new immutable template version for a campaign (app/email_templates.py). Saving never
    activates it: a campaign uses a version only after a new policy version names it (activate / save_policy)."""
    from app import email_templates, identity
    campaign = _text(campaign, 'campaign', 1, 120)
    operator = _text(operator, 'your name', 2, 120)
    note = _optional_text(note, 'the note', 2, 500)
    normalized, warnings = email_templates.validate({k: (body or {}).get(k) for k in ('subject', 'body', 'variants')},
                                                    identity.load())
    with store.connect() as conn:
        row = conn.execute('SELECT version, sha256 FROM templates WHERE campaign=? ORDER BY version DESC LIMIT 1',
                           (campaign,)).fetchone()
        version = (row['version'] + 1) if row else 1
        record = {'syntax': email_templates.SYNTAX, 'campaign': campaign, 'version': version, **normalized,
                  'saved_by': operator, 'note': note, 'created_at': int(time.time()),
                  'previous_sha256': row['sha256'] if row else None}
        data = _json(record)
        conn.execute('INSERT INTO templates (campaign, version, record, sha256, created_at) VALUES (?,?,?,?,?)',
                     (campaign, version, data, sha(data), time.time()))
    store.event(campaign, f'Template v{version} saved by {operator} (not active until activated under the policy); '
                          f'sha256 {sha(data)[:12]}.')
    return {**store.template(campaign, version), 'warnings': warnings}


def template_check(store, ledger, campaign, record, lead_ids, finished=()):
    """Render a template for each listed contact that is not finished (read only): [{lead_id, company, missing,
    problems}] for the contacts it cannot prepare, plus the variant counts. Raises TemplateInvalid for the text."""
    from app import email_templates, identity, personalization
    from app.dashboard_views import reading
    from app.dashboard_workflow import lead_row
    me = identity.load()
    email_templates.validate(record, me)
    failing, variants = [], {}
    with reading(ledger) as (conn, _):
        for lead_id in lead_ids:
            if lead_id in finished:
                continue
            row = lead_row(conn, lead_id)
            out = email_templates.render(record, personalization.facts(conn, row)['values'], me, row['industry'])
            variants[out['variant']] = variants.get(out['variant'], 0) + 1
            if out['missing'] or out['problems']:
                failing.append({'lead_id': lead_id, 'company': row['company'], 'missing': out['missing'],
                                'problems': out['problems']})
    return failing, variants


def _finished_ids(store, campaign):
    return {x['lead_id'] for x in store.leads(campaign) if x['status'] in ('sent', 'stopped')}


def preview_template(store, ledger, campaign, *, version=None, body=None, lead_ids=None, limit=8):
    """Personalized previews for actual campaign contacts (read only; nothing is saved, prepared or sent).

    body: an unsaved draft {subject, body, variants}; version: a saved version; neither: the activated template.
    Returns the template, its warnings, how many contacts each variant serves, the contacts it cannot prepare and
    up to `limit` representative previews (one per variant and per available/missing name and location), each with
    the exact plain text a recipient would get (closing, contacts and footer of the policy's sender included)."""
    from app import email_templates, identity, personalization, signature as sig
    from app.dashboard_views import reading, sender_file
    from app.dashboard_workflow import lead_row
    me = identity.load()
    policy = store.policy(campaign)
    warnings = []
    if body is not None:
        record, warnings = email_templates.validate(body, me)
        record = {**record, 'version': None}
    else:
        number = version or ((policy or {}).get('template') or {}).get('version')
        record = store.template(campaign, number) if number else None
        if record is None:
            raise ValueError('automation_template_missing: save a template for this campaign first.')
        normalized, warnings = email_templates.validate(record, me)
        record = {**normalized, 'version': record['version'], 'sha256': record['sha256']}
    ids = list(lead_ids or (policy or {}).get('lead_ids') or [])
    finished = _finished_ids(store, campaign)
    footer = ''
    if policy:
        try:
            sender = json.loads(sender_file(store.path.parents[2], policy['sender']).read_text(encoding='utf-8'))
            footer = sender['postal_address'] + '\n' + sender['opt_out_text'] + '\n'
        except (KeyError, OSError, ValueError):
            footer = ''
    samples, seen, failing, variants = [], set(), [], {}
    with reading(ledger) as (conn, _):
        for lead_id in ids:
            row = lead_row(conn, lead_id)
            found = personalization.facts(conn, row)
            out = email_templates.render(record, found['values'], me, row['industry'])
            if lead_id not in finished:
                variants[out['variant']] = variants.get(out['variant'], 0) + 1
            if out['missing'] or out['problems']:
                failing.append({'lead_id': lead_id, 'company': row['company'], 'missing': out['missing'],
                                'problems': out['problems']})
                continue
            key = (out['variant'], bool(found['values']['first_name']), bool(found['values']['location']))
            if key in seen or len(samples) >= limit:
                continue
            seen.add(key)
            samples.append({'lead_id': lead_id, 'company': row['company'], 'email': row['email_key'],
                            'industry': row['industry'], 'variant': out['variant'], 'subject': out['subject'],
                            'body': out['body'], 'inputs': out['inputs'],
                            'origins': {k: found['origins'].get(k) for k in out['inputs']},
                            'plain_text': out['body'] + sig.ending() + ('\n' + footer if footer else '')})
    return {'campaign': campaign, 'template': record, 'warnings': warnings, 'contacts': len(ids),
            'finished': len(finished & set(ids)), 'variants': variants, 'failing': failing, 'samples': samples,
            'syntax': email_templates.describe(), 'emails_sent': 0}


def save_policy(store, ledger, root, body, active_countries):
    """Validate and append a new policy version (never edits an earlier one). Does not start anything.

    body['mode'] chooses the preparation mode (MODES; default: the previous version's mode, or 'ai_mockups'). The
    template email-only mode needs an activated template version (body['template_version'], default the previous
    one) that prepares every unfinished selected contact; it needs no AI configuration, font or offer text. A new
    template version or a mode change re-prepares unsent template messages of an earlier version (restage)."""
    from app import ai_provider, dashboard_workflow as flow, email_templates
    from app.campaigns import campaign_policy
    from app.dashboard_views import reading, sender_file
    campaign = _text(body.get('campaign'), 'campaign', 1, 120)
    if body.get('confirm_campaign') != campaign:
        raise ValueError('automation_policy_unconfirmed: type the campaign name to confirm the automatic mode.')
    enabled_by = _text(body.get('enabled_by'), 'the name of the person enabling it', 2, 120)
    statement = _text(body.get('statement'), 'the authorization statement', 20, 1000)
    previous = store.policy(campaign)
    chosen = body.get('mode') or mode(previous) if previous else (body.get('mode') or LEGACY_MODE)
    if chosen not in MODES:
        raise ValueError('automation_policy_invalid: choose the preparation mode: ' + ', '.join(
            f'{k} ({v})' for k, v in MODES.items()) + '.')
    templated = chosen == 'template_email'
    if templated:
        offer = _optional_text(body.get('offer'), 'the offer (what to propose)', 20, 2000) or (previous or {}).get('offer')
    else:
        offer = _text(body.get('offer'), 'the offer (what to propose)', 20, 2000)
    try:
        sender = json.loads(sender_file(root, body.get('sender') or '').read_text(encoding='utf-8'))
    except (KeyError, OSError, ValueError):
        raise ValueError('automation_policy_invalid: choose a sender configuration.') from None
    if sender.get('image_mode', 'text_only') != 'text_only' or 'raster_bundle_id' in sender:
        raise ValueError('automation_policy_invalid: choose an ordinary sender configuration (each message embeds its '
                         'own package pictures automatically).')
    fonts = {f['id'] for f in flow.fonts()}
    font = (body.get('font') or next((f['id'] for f in flow.fonts()), None)) if not templated else body.get('font')
    if not templated and font not in fonts:
        raise ValueError('automation_policy_invalid: choose a font installed on this computer for the pictures.')
    if templated and font is not None and font not in fonts:
        font = None  # pictures are not made in template email-only mode; the font is kept only when installed
    if not templated:
        config = ai_provider.load_config(root)
        if config is None or config.get('mockup_renderer') != 'html':
            raise ValueError('automation_policy_invalid: AI generation with HTML mockups must be configured (Setup).')
    limits = {}
    for key, (low, high, default) in LIMITS.items():
        value = (body.get('limits') or {}).get(key, default)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f'automation_policy_invalid: {key} is a whole number from {low} to {high}'
                             + (' (0 = no additional campaign daily cap)' if key == 'daily_sends' else '') + '.')
        limits[key] = value
    lead_ids = body.get('lead_ids')
    if not isinstance(lead_ids, list) or not 1 <= len(lead_ids) <= MAX_LEADS or len(set(lead_ids)) != len(lead_ids):
        raise ValueError(f'automation_policy_invalid: choose 1-{MAX_LEADS} contacts.')
    with reading(ledger) as (conn, _):
        targeting = campaign_policy(conn, campaign)
        if not targeting['explicit'] or targeting['purpose'] != 'commercial':
            raise ValueError('automation_policy_invalid: register the campaign (commercial, with its target '
                             'countries) on the Campaigns page first.')
        leads = {}
        for lead_id in lead_ids:
            row = flow.lead_row(conn, lead_id)
            leads[lead_id] = {'company': row['company'], 'email': row['email_key']}
    template = None
    if templated:
        number = body.get('template_version') or ((previous or {}).get('template') or {}).get('version')
        if type(number) is not int:
            raise ValueError('automation_policy_invalid: choose a saved template version to activate (template '
                             'email-only mode).')
        record = store.template(campaign, number)
        if record is None:
            raise ValueError(f'automation_policy_invalid: template v{number} of {campaign} does not exist.')
        try:
            failing, _ = template_check(store, ledger, campaign, record, lead_ids, _finished_ids(store, campaign))
        except email_templates.TemplateInvalid as exc:
            raise ValueError(f'automation_template_invalid: template v{number}: {exc}') from None
        if failing:
            fields = sorted({f for x in failing for f in x['missing']})
            raise ValueError(f'automation_template_incomplete: template v{number} cannot prepare {len(failing)} '
                             'unfinished contact(s) of this campaign'
                             + (f'; they lack {", ".join(fields)} (wrap those variables in [[ ... ]] or give an '
                                'alternative, for example [[Hi {{first_name}},||Hello {{company}} team,]])' if fields
                                else '') + ': ' + '; '.join(
                                    f'{x["company"]}: ' + ', '.join(x['missing'] + x['problems'])
                                    for x in failing[:8]) + ('' if len(failing) <= 8 else ' ...'))
        template = {'version': number, 'sha256': record['sha256']}
    version = (previous['version'] + 1) if previous else 1
    record = {'version': version, 'policy_version': VERSION, 'campaign': campaign, 'enabled_by': enabled_by,
              'statement': statement, 'offer': offer, 'sender': body['sender'], 'font': font, 'limits': limits,
              'lead_ids': lead_ids, 'created_at': int(time.time()), 'mode': chosen,
              'previous_sha256': previous['sha256'] if previous else None,
              'scope': ('Automatic decisions for this campaign only: '
                        + ('preparation of each email from the activated campaign template and the stored contact '
                           'record, content review and send authorization of each message'
                           if templated else 'mockup selection, content review and send authorization of each message')
                        + ', recorded under this policy. Every send gate still applies.')}
    if template:
        record['template'] = template
    data = _json(record)
    with store.connect() as conn:
        conn.execute('INSERT INTO policies (campaign, version, record, sha256, created_at) VALUES (?,?,?,?,?)',
                     (campaign, version, data, sha(data), time.time()))
        if conn.execute('SELECT 1 FROM runs WHERE campaign=?', (campaign,)).fetchone() is None:
            conn.execute('INSERT INTO runs (campaign, version, state, updated_at) VALUES (?,?,?,?)',
                         (campaign, version, 'stopped', time.time()))
        else:
            conn.execute('UPDATE runs SET version=?, updated_at=? WHERE campaign=?', (version, time.time(), campaign))
        known = {r[0] for r in conn.execute('SELECT lead_id FROM leads WHERE campaign=?', (campaign,)).fetchall()}
        position = conn.execute('SELECT COALESCE(MAX(position), 0) FROM leads WHERE campaign=?', (campaign,)).fetchone()[0]
        for lead_id in lead_ids:
            if lead_id in known:
                continue
            position += 1
            conn.execute('INSERT INTO leads (campaign, lead_id, position, company, email, stage, status, attempts, data, '
                         'updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)',
                         (campaign, lead_id, position, leads[lead_id]['company'], leads[lead_id]['email'], 'check',
                          'pending', '{}', '{}', time.time()))
    store.event(campaign, f'Policy v{version} saved by {enabled_by} ({len(lead_ids)} contact(s); {MODES[chosen]}'
                + (f', template v{template["version"]}' if template else '') + f'); sha256 {sha(data)[:12]}.')
    saved = store.policy(campaign)
    if previous and (mode(previous) != chosen or (previous.get('template') or {}) != (template or {})):
        restage(store, ledger, campaign, saved, enabled_by)
    return saved


def activate(store, ledger, root, campaign, operator, *, mode_name, active_countries, template_version=None,
             sender=None, limits=None, confirm=None, offer=None):
    """A new policy version that changes only the preparation mode, the activated template, the sender, the offer
    (what AI-assisted proposals propose) and/or limits of an existing campaign (everything else is carried over).
    The campaign must not be running; nothing starts. A new sender re-prepares the unsent template emails, so each
    one carries the new signature and footer (restage)."""
    previous = store.policy(campaign)
    if previous is None:
        raise ValueError('automation_policy_missing: no automatic campaign with that name.')
    if store.deleted(campaign):
        raise ValueError('automation_campaign_deleted: this campaign is being deleted.')
    if (store.run(campaign) or {}).get('state') == 'running':
        raise ValueError('automation_activate_running: pause the campaign first; the preparation mode and template '
                         'change only while it does not run.')
    body = {k: previous.get(k) for k in ('campaign', 'statement', 'offer', 'sender', 'font', 'lead_ids')}
    body.update(confirm_campaign=confirm, enabled_by=operator, mode=mode_name,
                limits={**previous['limits'], **(limits or {})}, template_version=template_version)
    if sender:
        body['sender'] = sender
    if offer:
        body['offer'] = offer
    saved = save_policy(store, ledger, root, body, active_countries)
    if saved['sender'] != previous['sender'] and mode(saved) == 'template_email':
        restage(store, ledger, campaign, saved, operator, reason=f'the signature changed (sender file {saved["sender"]})')
    return saved


def revoke_authorization(ledger, outbox_id, operator, notes):
    """Revoke the current send authorization of one never-attempted message (gmail_delivery.authorize_test with
    decision 'revoked', the supported versioning record), so the mailer can no longer send it. Delivery history is
    never touched: a message with any attempt, or one whose stored revision cannot be verified (it cannot be sent
    either), is left as it is. Returns whether an authorization was revoked."""
    from sqlalchemy import select
    from app import gmail_delivery as g, mailer, schema as s
    from app.message_review import load_revisions
    engine, root = mailer.open_ledger(ledger)
    try:
        with engine.connect() as conn:
            message = conn.execute(select(s.outbox).where(s.outbox.c.id == outbox_id)).mappings().one_or_none()
            if message is None or conn.execute(select(s.attempts.c.id).where(
                    s.attempts.c.outbox_id == outbox_id)).first() is not None:
                return False
            try:
                revision = load_revisions(conn, dict(message), root)[-1]['revision']
            except (ValueError, OSError, KeyError, TypeError):
                return False
            history = g.authorization_history(conn, revision['id'])
        if not history or history[-1]['decision'] != 'authorized':
            return False
        record = json.loads(history[-1]['record_json'])
        g.authorize_test(engine, outbox_id, record['revision_id'], record['revision_sha256'], record['mime_sha256'],
                         record['final_approval_id'], operator[:255], notes[:2000], decision='revoked',
                         previous_id=history[-1]['id'], root=root)
        return True
    finally:
        engine.dispose()


AI_KEYS = ('generation_id', 'brief_revision', 'mockup_revision', 'mockup_attempt_revision', 'email_revision',
           'pending_design_revision', 'problems', 'evidence_ids', 'evidence_kind', 'site_images', 'website_standing',
           'bundle_id', 'bundle_sha256', 'provider_wait', 'renderer_wait')
PREPARED_KEYS = ('package_id', 'batch_file', 'outbox_id')


def _reset_data(data, target, note):
    """A contact's data for a fresh preparation in `target` mode: earlier preparation keys are kept under a history
    key (files and records stay where they are), the prepared message keys are cleared (its slot is replaced on the
    next authorization), and the change is noted."""
    data = dict(data)
    kept = {k: data.pop(k) for k in AI_KEYS + PREPARED_KEYS + ('template', 'mode') if k in data}
    if kept:
        data.setdefault('earlier_preparations', []).append({'at': int(time.time()), 'note': note, 'data': kept})
        data['earlier_preparations'] = data['earlier_preparations'][-5:]
    if kept.get('outbox_id'):
        data['previous_outbox_id'] = kept['outbox_id']
    return data


def restage(store, ledger, campaign, policy, operator, reason=None):
    """After a new template version or mode is activated: contacts of this campaign that were prepared in template
    mode under an earlier template (or mode) and are not sent go back to the template step with a new epoch; the
    send authorization of their unsent message is revoked. Contacts of the other mode are left for the conversion
    (automation-convert); sent, uncertain and stopped contacts are never touched. Returns the restaged ids.

    reason (the signature or business identity changed): every template-mode contact whose email was already
    prepared (it has a package or message) and is not sent is prepared again the same way, whatever its template
    version, so no unsent email keeps the earlier signature, contacts or footer."""
    current = (policy.get('template') or {}).get('version')
    done = []
    for lead in store.leads(campaign):
        data = lead['data']
        if lead['status'] not in ('pending', 'active', 'ready') or data.get('mode') != 'template_email':
            continue
        if mode(policy) != 'template_email':
            continue  # leaving template mode: the conversion moves these contacts (automation-convert)
        if reason is not None:
            if not any(data.get(k) for k in PREPARED_KEYS):
                continue  # not prepared beyond its text yet: the next steps use the new signature anyway
        elif (data.get('template') or {}).get('version') == current:
            continue
        why = reason or f'template v{current} was activated'
        revoked = bool(data.get('outbox_id')) and revoke_authorization(
            ledger, data['outbox_id'], actor(policy), f'Prepared again by {operator}: {why}; this unsent message is '
                                                      'never sent.')
        fresh = _reset_data(data, 'template_email', why[:200])
        with store.connect() as conn:
            conn.execute('UPDATE leads SET stage=?, status=?, attempts=?, data=?, reason=?, job_id=NULL, '
                         'epoch=epoch+1, updated_at=? WHERE campaign=? AND lead_id=?',
                         ('template', 'pending', '{}', _json(fresh),
                          f'Prepared again: {why}'
                          + (' (the earlier send authorization was revoked)' if revoked else '') + '.',
                          time.time(), campaign, lead['lead_id']))
        store.event(campaign, f'{lead["company"]}: prepared again ({why})'
                    + (' (earlier authorization revoked; never sent)' if revoked else '') + '.', 'info', lead['lead_id'])
        done.append(lead['lead_id'])
    return done


# ---------------------------------------------------------------- one preparation step
class Skip(Exception):
    """The lead cannot continue (unresolved technical problem or a send gate); other leads go on."""


class Wait(Exception):
    """A campaign-wide condition (configuration, a local limit, a lock, capture or other infrastructure): the step is
    retried later and no attempt is counted. `kind` (WAIT_KINDS) lets refresh_waits end a 'config' or 'limit' wait
    as soon as its condition is gone instead of at its recorded deadline."""

    def __init__(self, reason, seconds=3600, kind=None):
        super().__init__(reason)
        self.seconds = seconds
        self.kind = kind


class ProviderWait(Exception):
    """The AI provider is temporarily unavailable (ai_provider.TRANSIENT_CODES): a workspace-wide cooldown; the
    contact keeps its stage and its attempts, and tries again when the cooldown ends."""

    def __init__(self, reason, retry_after=None):
        super().__init__(reason)
        self.retry_after = retry_after


class RendererWait(Exception):
    """The isolated mockup renderer (Docker engine or image) is unavailable: a workspace-wide wait with bounded
    backoff; the contact keeps its stage and attempts. `data` carries what to keep in the contact's record, for
    example the revision number of a design that arrived and is saved for rendering later (no new model request)."""

    def __init__(self, reason, data=None):
        super().__init__(reason)
        self.data = data or {}


class NeedsEvidence(Exception):
    """No usable website page and the imported record says too little: a specific, recoverable skip reason."""


class NeedsData(Exception):
    """The activated template needs a field this contact's record lacks (or its rendering is unusable for this
    contact): a specific, recoverable skip without an attempt; other contacts go on."""


class Restage(Exception):
    """The contact's prepared work belongs to an earlier template version: it goes back to `stage` (no attempt)."""

    def __init__(self, stage, reason):
        super().__init__(reason)
        self.stage = stage


def prepare(services, store, campaign, lead_id, log, expect_stage=None, expect_epoch=None):
    """Run the lead's next step and record the outcome. Never raises for a lead-level failure.

    expect_stage / expect_epoch: what the scheduler saw when it queued the job. A job queued before a conversion,
    re-preparation or another step (an older epoch or stage) does nothing; every write of the step is also bound to
    the epoch it started with, so a step that was already running when the contact was converted changes nothing."""
    if store.deleted(campaign):  # deletion requested: a job queued or started before it does nothing
        log(f'Campaign {campaign} is being deleted; nothing done.')
        return {'stage': None, 'status': 'campaign_deleted'}
    policy = store.policy(campaign)
    lead = store.lead(campaign, lead_id)
    if lead is None or lead['status'] in TERMINAL + ('ready',):
        return {'stage': lead and lead['stage'], 'status': lead and lead['status']}
    stage = lead['stage']
    epoch = lead.get('epoch') or 0
    if (expect_stage is not None and expect_stage != stage) or (expect_epoch is not None and expect_epoch != epoch):
        log(f'Stale job: queued for step {expect_stage} (epoch {expect_epoch}); the contact is now at {stage} '
            f'(epoch {epoch}). Nothing done.')
        return {'stage': stage, 'status': 'stale_job'}
    if stage not in stages_for(policy):
        if lead['reason'] != CONVERSION_NEEDED:
            store.update_lead(campaign, lead_id, expect_epoch=epoch, status='pending', reason=CONVERSION_NEEDED)
        return {'stage': stage, 'status': 'needs_conversion', 'reason': CONVERSION_NEEDED}

    def write(**values):
        return store.update_lead(campaign, lead_id, expect_epoch=epoch, **values)

    attempts = dict(lead['attempts'])
    used = attempts.get(stage, 0)
    limit = (policy['limits']['max_design_runs'] if stage == 'mockups' else
             policy['limits']['max_text_runs'] if stage in ('brief', 'email') else LOCAL_ATTEMPTS)
    if stage in MODEL_STAGES:
        # A job queued before the shared AI provider cooldown began makes no request while it runs.
        provider = store.ai_state()
        if provider['active']:
            if not lead['data'].get('provider_wait'):
                write(status='pending', reason=f'{PROVIDER_WAIT}; this {stage} step waits for the shared cooldown '
                                               f'(next try {_clock(provider["backoff_until"])}; no attempt used).')
            return {'stage': stage, 'status': 'provider_wait', 'retry_at': provider['backoff_until']}
    if stage == 'mockups':
        # A job queued before the shared renderer wait began neither requests nor renders while it runs.
        renderer = store.renderer_state()
        if renderer['active']:
            if not lead['data'].get('renderer_wait'):
                write(status='pending', reason=f'{RENDERER_WAIT}; this mockups step waits for the shared renderer '
                                               f'check (next try {_clock(renderer["backoff_until"])}; no attempt used).')
            return {'stage': stage, 'status': 'renderer_wait', 'retry_at': renderer['backoff_until']}
    if not write(status='active'):
        return {'stage': stage, 'status': 'stale_job'}
    lead['epoch'] = epoch
    try:
        data, next_stage, note = STEP[stage](services, store, policy, lead, log)
    except Wait as wait:
        write(status='pending', reason=str(wait))
        store.set_run(campaign, waiting=str(wait)[:1000], waiting_until=time.time() + wait.seconds,
                      waiting_kind=wait.kind)
        store.event(campaign, f'Waiting: {wait}', 'warning', lead_id)
        return {'stage': stage, 'status': 'waiting', 'reason': str(wait)}
    except Restage as again:
        if write(stage=again.stage, status='pending', attempts={}, reason=str(again)[:2000],
                 data=_reset_data(lead['data'], mode(policy), str(again)[:200])):
            store.event(campaign, f'{lead["company"]}: {again} (back to the {again.stage} step; no attempt used).',
                        'info', lead_id)
        return {'stage': stage, 'status': 'restaged', 'next': again.stage, 'reason': str(again)}
    except ProviderWait as wait:
        # Not this contact's problem and not an attempt: the shared cooldown decides when model steps continue;
        # finished stages (captures, briefs, designs) stay in the contact's data and are reused on the next try.
        until, text = store.ai_error(str(wait), wait.retry_after)
        waits = lead['data'].get('provider_waits', 0) + 1
        data = {**lead['data'], 'provider_waits': waits,
                'provider_wait': {'at': time.time(), 'until': until, 'stage': stage, 'error': str(wait)[:300]}}
        reason = (f'{PROVIDER_WAIT}; this {stage} step is tried again at {_clock(until)} (availability retry {waits}; '
                  f'{stage} attempts used: {used} of {limit}). {str(wait)[:300]}')
        write(status='pending', data=data, reason=reason[:2000])
        store.event(campaign, f'{lead["company"]}: {stage} waits for the AI provider (next try {_clock(until)}; '
                              f'no attempt used) - {str(wait)[:200]}', 'warning', lead_id)
        return {'stage': stage, 'status': 'provider_wait', 'retry_at': until, 'reason': str(wait)}
    except RendererWait as wait:
        # Infrastructure, not this contact and not an attempt: the shared renderer wait decides when mockup steps
        # continue; a design that already arrived is saved (pending_design_revision) and rendered later without a
        # new model request.
        until, text = store.renderer_error(str(wait))
        waits = lead['data'].get('renderer_waits', 0) + 1
        data = {**lead['data'], **wait.data, 'renderer_waits': waits,
                'renderer_wait': {'at': time.time(), 'until': until, 'stage': stage, 'error': str(wait)[:300]}}
        saved = data.get('pending_design_revision')
        reason = (f'{RENDERER_WAIT}; this {stage} step is tried again at {_clock(until)} (renderer retry {waits}; '
                  f'{stage} attempts used: {used} of {limit}; '
                  + (f'the received design of revision {saved} is saved and will be rendered without a new model '
                     'request' if saved else 'no design was requested')
                  + f'). {str(wait)[:300]}')
        write(status='pending', data=data, reason=reason[:2000])
        store.event(campaign, f'{lead["company"]}: {stage} waits for the mockup renderer (next try {_clock(until)}; '
                              'no attempt used' + (f'; design of revision {saved} saved' if saved else '')
                              + f') - {str(wait)[:200]}', 'warning', lead_id)
        return {'stage': stage, 'status': 'renderer_wait', 'retry_at': until, 'reason': str(wait)}
    except NeedsEvidence as needs:
        write(status='skipped', reason=f'needs evidence: {needs}'[:2000])
        store.event(campaign, f'{lead["company"]}: skipped at {stage} - needs evidence: {needs}', 'warning', lead_id)
        return {'stage': stage, 'status': 'skipped', 'reason': f'needs evidence: {needs}'}
    except NeedsData as needs:
        write(status='skipped', reason=f'{NEEDS_DATA}{needs}'[:2000])
        store.event(campaign, f'{lead["company"]}: skipped at {stage} - {NEEDS_DATA}{needs} (no attempt used; '
                              'recoverable)', 'warning', lead_id)
        return {'stage': stage, 'status': 'skipped', 'reason': f'{NEEDS_DATA}{needs}'}
    except Skip as skip:
        write(status='skipped', reason=str(skip)[:2000])
        store.event(campaign, f'{lead["company"]}: skipped at {stage} - {skip}', 'warning', lead_id)
        return {'stage': stage, 'status': 'skipped', 'reason': str(skip)}
    except Exception as exc:  # noqa: BLE001 - recorded per lead; other leads continue
        from app.dashboard_jobs import describe_error
        reason = describe_error(exc)
        signature = failure_signature(exc, reason)
        if signature is not None and store.note_failure(campaign, stage, lead_id, signature) >= BREAKER_CONTACTS:
            # The same unrecognised failure for several different contacts in a row at this step: a shared fault,
            # not these businesses. The campaign waits (this contact keeps its attempts) instead of sweeping on.
            text = (f'The same failure at the {stage} step for {BREAKER_CONTACTS} different contacts in a row looks '
                    f'campaign-wide, so preparation waits instead of using more attempts (checked again at '
                    f'{_when(time.time() + BREAKER_WAIT)}; no attempt used for this contact): {reason[:400]}')
            write(status='pending', reason=text[:2000])
            store.set_run(campaign, waiting=text[:1000], waiting_until=time.time() + BREAKER_WAIT,
                          waiting_kind='breaker')
            store.event(campaign, f'Waiting: {text}', 'error', lead_id)
            return {'stage': stage, 'status': 'waiting', 'reason': text}
        attempts[stage] = used + 1
        if attempts[stage] >= limit:
            # Model steps: an unresolved technical problem skips the lead; other steps are local failures.
            final = 'skipped' if stage in ('brief', 'mockups', 'email') else 'failed'
            text = f'{stage}: unresolved after {attempts[stage]} attempt(s) - {reason}'
            write(status=final, attempts=attempts, reason=text[:2000])
            store.event(campaign, f'{lead["company"]}: {final} - {text}', 'error', lead_id)
            return {'stage': stage, 'status': final, 'reason': reason}
        write(status='pending', attempts=attempts, reason=f'{stage}: {reason}'[:2000])
        store.event(campaign, f'{lead["company"]}: {stage} attempt {attempts[stage]} of {limit} failed - {reason}',
                    'warning', lead_id)
        return {'stage': stage, 'status': 'retry', 'reason': reason}
    merged = {**lead['data'], **data}
    for key in ('provider_wait', 'renderer_wait'):
        merged.pop(key, None)
    if stage == 'mockups':
        merged.pop('pending_design_revision', None)  # rendered now: nothing is left to render later
    status = 'ready' if next_stage == 'send' else 'pending'
    if not write(stage=next_stage, status=status, data=merged, reason=None):
        # Converted or prepared again while this step ran: its result belongs to the earlier preparation.
        store.event(campaign, f'{lead["company"]}: the result of the {stage} step was discarded (the contact was '
                              'converted or prepared again while it ran).', 'warning', lead_id)
        return {'stage': stage, 'status': 'stale_job'}
    store.set_run(campaign, waiting=None, waiting_until=None, waiting_kind=None)
    store.clear_failures(campaign, stage)
    store.event(campaign, f'{lead["company"]}: {note}', 'info', lead_id)
    return {'stage': stage, 'next': next_stage, 'status': status}


def _blockers(services, policy, lead_id):
    from app import mailer
    from app.dashboard_views import reading
    from app.dashboard_workflow import lead_row
    from app.policy import blocked_reasons
    with reading(services.ledger) as (conn, _):
        row = lead_row(conn, lead_id)
        reasons = blocked_reasons(conn, row, services.active_countries, campaign=policy['campaign'])
        reasons += mailer._contacted(conn, row, policy['campaign'])
        reasons += [r for r in mailer.reasons(conn, row) if r not in reasons]  # unreviewed mailbox events, stops
    return reasons


RESERVED_DOMAINS = ('example.com', 'example.net', 'example.org')
RESERVED_SUFFIXES = ('.example.com', '.example.net', '.example.org', '.test', '.example', '.invalid', '.localhost')
RESERVED_STOP = ('Reserved example or test address (RFC 2606/6761): a demonstration contact, never a real recipient; '
                 'nothing is prepared or sent')


def reserved_address(email):
    domain = (email or '').rsplit('@', 1)[-1].casefold()
    return domain in RESERVED_DOMAINS or domain.endswith(RESERVED_SUFFIXES)


def step_check(services, store, policy, lead, log):
    reasons = _blockers(services, policy, lead['lead_id'])
    if mode(policy) == 'template_email' and reserved_address(lead['email']):
        # The AI path stops such contacts at their (reserved) website; the template path has no website step.
        reasons.append(RESERVED_STOP)
    if reasons:
        raise Skip('; '.join(reasons))
    following = 'template' if mode(policy) == 'template_email' else 'evidence'
    return {}, following, 'checks passed: valid email address, no do-not-contact record, not contacted before'


def _active_template(store, policy):
    """The policy's activated template record, or a campaign-wide Wait (kind 'template') naming the problem."""
    from app import email_templates, identity
    ref = policy.get('template') or {}
    if type(ref.get('version')) is not int:
        raise Wait(TEMPLATE_WAIT + 'no template version is activated for this campaign.', CONFIG_WAIT_SECONDS,
                   'template')
    try:
        record = store.template(policy['campaign'], ref['version'])
    except ValueError as exc:
        raise Wait(TEMPLATE_WAIT + str(exc), CONFIG_WAIT_SECONDS, 'template') from None
    if record is None or record['sha256'] != ref.get('sha256'):
        raise Wait(TEMPLATE_WAIT + f'template v{ref["version"]} is missing or differs from the activated one.',
                   CONFIG_WAIT_SECONDS, 'template')
    try:
        email_templates.validate(record, identity.load())
    except (email_templates.TemplateInvalid, identity.IdentityMissing) as exc:
        raise Wait(TEMPLATE_WAIT + f'template v{ref["version"]}: {exc}', CONFIG_WAIT_SECONDS, 'template') from None
    return record


def step_template(services, store, policy, lead, log):
    """Template email-only preparation: the activated template rendered from the stored contact record. No model,
    website, capture, renderer or picture is used. A field the template requires and this contact lacks is a
    recoverable 'needs template data' skip; a template problem waits campaign-wide."""
    from app import email_templates, identity, personalization
    from app.dashboard_views import reading
    from app.dashboard_workflow import lead_row
    record = _active_template(store, policy)
    me = identity.load()
    with reading(services.ledger) as (conn, _):
        row = lead_row(conn, lead['lead_id'])
        found = personalization.facts(conn, row)
    out = email_templates.render(record, found['values'], me, row['industry'])
    if out['missing']:
        raise NeedsData(f'template v{record["version"]} uses ' + ', '.join('{{' + m + '}}' for m in out['missing'])
                        + ' outside [[ ... ]] and this contact has no value for it. Give the template an alternative '
                          '(for example [[Hi {{first_name}},||Hello {{company}} team,]]) and activate it, or add the '
                          'value to the contact CSV and import it again; then requeue the contact.')
    if out['problems']:
        raise NeedsData(f'template v{record["version"]} gives this contact an unusable email ('
                        + '; '.join(out['problems']) + '). Adjust the template and activate it, then requeue.')
    data = {'mode': 'template_email',
            'template': {'version': record['version'], 'sha256': record['sha256'], 'variant': out['variant'],
                         'subject': out['subject'], 'body': out['body'], 'inputs': out['inputs'],
                         'inputs_sha256': out['inputs_sha256'], 'origins': {k: found['origins'].get(k)
                                                                            for k in out['inputs']},
                         'sender': out['sender'], 'lead_revision': row['revision'], 'rendered_at': int(time.time())}}
    used = ', '.join(out['used']) or 'company'
    return data, 'package', (f'email prepared from template v{record["version"]} ({out["variant"]} text; contact '
                             f'fields used: {used}); no website, AI or mockup involved')


def _template_current(policy, lead):
    """Restage when the contact's prepared email belongs to another template version than the activated one."""
    prepared = lead['data'].get('template') or {}
    active = policy.get('template') or {}
    if lead['data'].get('mode') != 'template_email' or prepared.get('version') != active.get('version') \
            or prepared.get('sha256') != active.get('sha256'):
        raise Restage('template', f'Prepared again: the email was made from template v{prepared.get("version")}, '
                                  f'the campaign now uses template v{active.get("version")}')


def _website_rows(ledger, lead_id):
    """The contact's row, the latest capture of its current revision and that capture's evidence rows (read only)."""
    from sqlalchemy import select
    from app import schema as s
    from app.dashboard_views import reading
    from app.dashboard_workflow import lead_row
    with reading(ledger) as (conn, _):
        row = lead_row(conn, lead_id)
        capture = conn.execute(select(s.captures).where(s.captures.c.lead_id == row['id'],
                                                        s.captures.c.lead_revision == row['revision'])
                               .order_by(s.captures.c.created_at.desc())).mappings().first()
        rows = [dict(r) for r in conn.execute(select(s.evidence).where(s.evidence.c.capture_id == capture['id']))
                .mappings()] if capture else []
    return row, (dict(capture) if capture else None), rows


def step_evidence(services, store, policy, lead, log):
    """Website evidence, or the imported contact record when no page of the business's own website is usable.

    The website's standing is recorded in every case (lead_facts.website_standing): own pages read, another site,
    a placeholder, inaccessible now, not captured, or no address recorded. Only readable pages on the recorded
    website count as the business's own evidence. A capture that fails is never proof that no website exists."""
    from app import dashboard_workflow as flow, lead_facts
    row, capture, rows = _website_rows(services.ledger, lead['lead_id'])
    refusal = None
    if row['website'] and (capture is None or capture['status'] in ('timeout', 'error')):
        # No capture of this revision yet, or one the capture queue may still retry (its own bounded retries).
        from app.capture_runtime import RuntimeUnavailable
        log(f'{lead["company"]}: capturing the website (isolated capture browser).')
        try:
            services.capture(lead['lead_id'], policy['campaign'], log)
        except RuntimeUnavailable as exc:
            # The capture browser itself is unavailable (Docker stopped, image missing, the daily capture check
            # expired): a campaign-wide condition, not this business's problem, so every contact waits for it.
            raise Wait('Website capture is unavailable: '
                       + str(exc).replace('`python -m app capture-doctor --verify`', 'the capture check (Setup)'),
                       900, 'capture') from None
        except ValueError as exc:
            text = flow.explain_capture(str(exc))
            if any(x in text for x in CAPTURE_DOWN):
                raise Wait('Website capture is unavailable: ' + text, 900, 'capture') from None
            refusal = text  # about this website (reserved address, robots, DNS ...): recorded, never proof of anything
        row, capture, rows = _website_rows(services.ledger, lead['lead_id'])
    standing = lead_facts.website_standing(row, capture, rows, refusal)
    chosen, seen = [], set()
    usable = {r['id']: r for r in rows if r['id'] in standing['usable']}
    for page in sorted(usable.values(), key=lambda r: (-r['captured_at'], r['source_url'])):
        url = page['final_url'] or page['source_url']
        if url in seen:
            continue
        seen.add(url)
        chosen.append(page['id'])
        if len(chosen) == EVIDENCE_PAGES:
            break
    record = {'website_standing': {'state': standing['state'], 'detail': standing['detail'][:600]}}
    if not chosen:
        # No page of the business's own website is usable: the imported record (industry, research notes, published
        # source) carries the proposal when it says enough; otherwise a specific, recoverable "needs evidence" skip.
        facts = lead_facts.assess(row)
        if not facts['sufficient']:
            raise NeedsEvidence(f'{standing["detail"]}; the imported contact record lacks {" and ".join(facts["missing"])}'
                                '. Add them to the contact CSV, import it again and requeue the contact.')
        log(f'{lead["company"]}: no usable website page ({standing["state"]}); using the imported contact record '
            f'({", ".join(facts["fields"])}) as evidence.')
        return ({**record, 'evidence_ids': [lead_facts.record_id(row)], 'evidence_kind': lead_facts.KIND,
                 'site_images': []}, 'brief',
                f'no usable website page ({standing["detail"]}); the imported contact record '
                f'({", ".join(facts["fields"])}) is the evidence, clearly labelled as such; no website picture')
    # A few of the business's own pictures from these pages (optional: none found never stops the contact).
    used = [usable[i] for i in chosen]
    try:
        found = services.site_images(lead['lead_id'], [{'url': p['final_url'] or p['source_url'],
                                                        'evidence_id': p['id']} for p in used], log)
    except Exception as exc:  # noqa: BLE001 - pictures are optional
        found = {'assets': [], 'note': f'website pictures unavailable ({type(exc).__name__})'}
    pictures = [{k: a[k] for k in ('asset_id', 'label', 'named', 'image_url', 'page_url')} for a in found['assets']]
    return ({**record, 'evidence_ids': chosen, 'evidence_kind': 'website', 'site_images': pictures}, 'brief',
            f'{len(chosen)} captured page(s) of the business\'s own website used as evidence; {found["note"]}')


def _generate(services, store, policy, lead, params, log):
    """One recorded AI run under the policy's actor. A raised error and a failed result returned by the run are
    classified by the same table (ai_wait): configuration and credentials block the campaign, local limits and locks
    wait, temporary provider problems and the provider's own quotas are a shared cooldown; none of them is an
    attempt. Anything else (invalid content after its correction, evidence problems, unknown errors) is an attempt."""
    from app import ai_mockups
    params = {'lead_id': lead['lead_id'], 'operator': actor(policy), 'asset_ids': None, 'reference_asset_ids': None,
              'update_brief': False, 'evidence_ids': None, 'solution': None, 'change_request': None, **params}
    try:
        result = services.generate(params, log)
    except ValueError as exc:
        wait = ai_wait(services, str(exc), getattr(exc, 'retry_after', None))
        if wait is not None:
            raise wait from None
        raise
    if result['status'] == 'failed':
        wait = ai_wait(services, result.get('error') or '', result.get('retry_after'), result.get('calls'))
        if wait is not None:
            raise wait
    if result['status'] == 'complete':
        store.ai_ok()
    return result, ai_mockups


def ai_wait(services, text, retry_after=None, calls=None):
    """The campaign-wide wait an AI error text calls for, or None when it is this contact's own failure (an attempt).
    One classification (ai_provider.error_class) serves raised errors, returned results and wrapped texts.

    calls: requests the failed run made (None when the error was raised before a run started). The per-run budget
    ('budget': call limit; cost limit on tier "paid") refusing the first call is a configuration problem of every
    contact; after a call it means the design needed more than one run may use, an ordinary attempt."""
    from app import ai_provider
    code, kind = ai_provider.error_class(text)
    if kind == 'config' or (kind == 'budget' and not calls):
        # Blocks the whole campaign (Waiting and the Readiness row), never a contact's attempt. A local problem ends
        # as soon as the corrected configuration loads (refresh_waits); a refusal by the provider (key, project,
        # model) waits its full time, because only another request can tell whether it is resolved.
        return Wait(CONFIG_BLOCK + str(text)[:400], CONFIG_WAIT_SECONDS,
                    'config' if code in LOCAL_CONFIG_CODES or code is None else 'access')
    if kind in ('limit', 'busy'):
        return _limit_wait(services, text)
    if kind == 'provider_wait':
        retry = retry_after if isinstance(retry_after, int) and not isinstance(retry_after, bool) else \
            ai_provider.retry_hint(text)
        if retry is None and code == 'ai_quota_daily':
            retry = AI_BACKOFF_MAX  # an exhausted daily quota without reset information: hourly, never every 30 s
        return ProviderWait(str(text)[:600], retry)
    return None


# Failure texts that belong to the contact's own content or evidence: the normal bounded correction workflow, never
# the campaign-wide breaker.
CONTENT_FAILURES = ('technical problems remain', 'not authorized', 'the message is blocked')


def failure_signature(exc, reason):
    """A stable signature of an unclassified failure for the campaign-wide breaker, or None for a contact's own
    content or evidence problem (ordinary attempts, never a reason to stop the campaign)."""
    from app import ai_provider
    text = str(reason or '')
    stripped = re.sub(r'^(?:brief|mockups|email|render): ', '', text)
    if stripped.startswith(CONTENT_FAILURES):
        return None
    code, kind = ai_provider.error_class(text)
    if kind in ('content', 'evidence', 'budget'):
        return None
    if code:
        return code
    normal = re.sub(r'[0-9a-f]{8,}|\d+', '#', stripped)[:120]
    return f'{type(exc).__name__}:{normal}'


LIMIT_FIELDS = {'ai_daily_cost_limit': 'limits.max_cost_usd_per_day (config/ai.json; tier "paid" only)',
                'ai_daily_limit': 'limits.max_runs_per_day (config/ai.json)',
                'ai_request_cap': 'the workspace request cap (ai-request-cap; raise it explicitly or wait)',
                'ai_request_cap_busy': 'the request counter lock (another request is being counted)',
                'ai_run_ledger_busy': 'the run ledger lock (another run is being registered)',
                'ai_budget': 'the AI budget limits (config/ai.json)'}


def _limit_wait(services, text):
    """A campaign-wide wait for a local AI limit: names the limiting field and, for the daily limits, the next time
    a run is allowed (from the run ledger, unrounded); bounded to LIMIT_WAIT_MAX between checks, 60 s for a busy
    lock. The accounting is the application's estimate, never a billed amount."""
    from app import ai_provider
    code, kind = ai_provider.error_class(text)
    seconds, summary = LIMIT_WAIT_MAX, None
    if code in ('ai_daily_cost_limit', 'ai_daily_limit'):
        detail = daily_limits(services.root)
        if detail and detail['blocked']:
            summary = detail['sentence']  # field, unrounded accounting, next allowed time, estimate note
            if detail['next_allowed_at']:
                seconds = max(60, min(LIMIT_WAIT_MAX, detail['next_allowed_at'] - time.time()))
    elif kind == 'busy':
        seconds = 60
    message = LIMIT_WAIT + (summary or (LIMIT_FIELDS.get(code, code) + f'; checked again at {_when(time.time() + seconds)}. '
                                        + str(text)[:500]))
    return Wait(message[:1000], seconds, 'busy' if kind == 'busy' else 'limit')


def daily_limits(root):
    """The local daily AI limit accounting (ai_mockups.daily_usage_detail) as the Readiness row and recovery show
    it, or None when config/ai.json is missing or invalid (those are reported by the AI readiness itself)."""
    from app import ai_mockups, ai_provider
    try:
        config = ai_provider.load_config(root)
    except ValueError:
        return None
    if config is None:
        return None
    detail = ai_mockups.daily_usage_detail(root, config)
    return {**{k: detail[k] for k in ('runs', 'estimated_usd', 'open_reservations', 'open_reserved_usd',
                                      'next_run_reservation_usd', 'projected_usd', 'limits', 'blocked', 'binding',
                                      'next_allowed_at', 'window_from', 'free_tier', 'tier', 'money_enforced')},
            # 'summary' is the tier's rule in plain words (free: no local monetary budget; daily runs unlimited when
            # max_runs_per_day is 0); 'sentence' explains a refusal and exists only while a limit binds.
            'summary': ai_mockups.budget_summary(detail),
            'sentence': ai_mockups.usage_sentence(detail, _when) if detail['blocked'] else None}


def ai_config_problem(root):
    """The configuration problem that blocks AI generation (invalid or missing config/ai.json, including a missing
    or unknown tier), or None. Credentials are reported by ai_provider.status and the AI readiness row."""
    from app import ai_provider
    try:
        return None if ai_provider.load_config(root) else 'config/ai.json does not exist (copy config/ai.example.json)'
    except ValueError as exc:
        return str(exc)


def legacy_wait_kind(run):
    """The kind of a campaign-wide wait recorded before runs.waiting_kind existed, from its fixed wording."""
    text = (run or {}).get('waiting') or ''
    if text.startswith(LIMIT_WAIT):
        return 'limit'
    if text.startswith(('AI configuration problem', 'AI generation is not ready')):
        return 'config'
    return None


def refresh_waits(store, root, campaign, ai_ready=None, now=None):
    """End a recorded 'config' or 'limit' wait whose condition is gone, instead of keeping the campaign waiting until
    its recorded deadline (for example a free-tier campaign that waited for the earlier USD limit, or a corrected
    config/ai.json). Only the campaign's waiting fields and the reasons it wrote on waiting contacts change: the
    run state (a pause stays a pause), the AI provider cooldown, the renderer wait, attempts and finished work are
    untouched. ai_ready() -> (ready, problem) checks credentials the way the generation service does (None: config
    only). A wait younger than REFRESH_MIN_AGE is left alone, so a refusal that the local accounting cannot confirm
    (for example a limit reported by another component) is retried at most once a minute, never in a tight loop.
    Returns the ended wait text, or None."""
    from app import ai_mockups
    run = store.run(campaign)
    if not run or not run.get('waiting'):
        return None
    now = now or time.time()
    if now - (run.get('updated_at') or 0) < REFRESH_MIN_AGE:
        return None
    kind = run.get('waiting_kind') or legacy_wait_kind(run)
    if kind not in ('config', 'limit', 'template'):
        return None
    if kind == 'template':
        try:
            _active_template(store, store.policy(campaign))
        except Wait:
            return None
        return _end_wait(store, campaign, run, now, 'the activated template is valid again')
    if ai_config_problem(root):
        return None
    if kind == 'config' and ai_ready is not None and not ai_ready()[0]:
        return None
    if kind == 'limit':
        detail = daily_limits(root)
        cap = ai_mockups.request_cap(root)
        if detail is None or detail['blocked'] or (cap['limit'] is not None and cap['used'] >= cap['limit']):
            return None
    return _end_wait(store, campaign, run, now, 'the configuration is valid again' if kind == 'config' else
                     'the local AI limits admit a run again')


def _end_wait(store, campaign, run, now, why):
    old = run['waiting']
    store.set_run(campaign, waiting=None, waiting_until=None, waiting_kind=None)
    note = ('The earlier campaign-wide wait no longer applies with the current configuration and limits; this step '
            'runs again when the campaign runs (no attempt was used).')
    with store.connect() as conn:
        conn.execute("UPDATE leads SET reason=?, updated_at=? WHERE campaign=? AND status='pending' AND reason IS NOT NULL "
                     'AND (substr(reason, 1, 40)=substr(?, 1, 40) OR reason LIKE ? OR reason LIKE ? OR reason LIKE ?)',
                     (note, now, campaign, old, LIMIT_WAIT + '%', 'AI configuration problem%', TEMPLATE_WAIT[:30] + '%'))
    store.event(campaign, f'Wait ended: {why} (re-evaluated; the campaign stays {run["state"]}). Earlier wait: '
                          f'{old[:300]}')
    return old


def _reusable(services, lead, key, stage, needs=None):
    """A finished revision of this contact recorded in its data (stage and lead revision still current), or None:
    a contact that returns to a step after a wait, a restart or a requeue never repeats finished model work."""
    from app import ai_mockups
    data = lead['data']
    number = data.get(key)
    if not data.get('generation_id') or type(number) is not int:
        return None
    try:
        revision = ai_mockups.load_revision(services.root, data['generation_id'], number)
    except (OSError, ValueError, KeyError):
        return None
    manifest = revision['manifest']
    from app.dashboard_views import reading
    from app.dashboard_workflow import lead_row
    with reading(services.ledger) as (conn, _):
        current = lead_row(conn, lead['lead_id'])['revision']
    if manifest['lead']['id'] != lead['lead_id'] or manifest['lead']['revision'] != current:
        return None
    if manifest['stage'] != stage or manifest['status'] != 'complete' or (needs and not needs(revision)):
        return None
    return revision


def step_brief(services, store, policy, lead, log):
    data = lead['data']
    kept = _reusable(services, lead, 'brief_revision', 'brief',
                     lambda r: r['brief'] is not None and r['request'].get('evidence_ids') == data['evidence_ids'])
    if kept is not None:
        return ({'generation_id': data['generation_id'], 'brief_revision': data['brief_revision']}, 'mockups',
                f'brief reused (revision {data["brief_revision"]}, written earlier; no new request)')
    result, _ = _generate(services, store, policy, lead, {'stage': 'brief', 'evidence_ids': data['evidence_ids'],
                                                          'solution': policy['offer'],
                                                          'generation_id': data.get('generation_id')}, log)
    if result['status'] != 'complete':
        raise ValueError(f'brief: {result.get("error") or result["status"]}')
    return ({'generation_id': result['generation_id'], 'brief_revision': result['revision']}, 'mockups',
            f'brief written (concept {result["generation_id"][:8]}, revision {result["revision"]})')


def step_mockups(services, store, policy, lead, log):
    from app import ai_mockups as mocks
    data = lead['data']
    kept = _reusable(services, lead, 'mockup_revision', 'mockups',
                     lambda r: not mocks.selection_blockers(services.root, services.ledger, r))
    if kept is not None:
        return ({'mockup_revision': data['mockup_revision'], 'problems': []}, 'select',
                f'mockups reused (revision {data["mockup_revision"]}, passed the technical checks earlier; no new request)')
    # A design that arrived earlier but was never rendered (the renderer was unavailable) is rendered again through
    # the 'render' stage: no new model request, no daily-limit reservation, no attempt for the outage.
    saved = _saved_design(services, lead)
    # Readiness first: an unavailable engine or image is a shared wait, found before anything is requested.
    status = services.renderer_status()
    if not status.get('available'):
        raise RendererWait(status.get('reason') or status.get('state') or 'the isolated renderer is not available',
                           {'pending_design_revision': saved} if saved else None)
    if saved is not None:
        log(f'{lead["company"]}: rendering the saved design of revision {saved} again (no new model request).')
        result, ai_mockups = _generate(services, store, policy, lead, {'stage': 'render', 'generation_id':
                                                                      data['generation_id'], 'parent_revision': saved},
                                       log)
        how = f'saved design of revision {saved} rendered again without a new model request; '
    else:
        previous = data.get('mockup_attempt_revision')
        params = {'stage': 'mockups', 'generation_id': data['generation_id'],
                  'parent_revision': previous or data['brief_revision'],
                  # The business's own pictures (validated, re-encoded, lead-scoped), the same for desktop and mobile.
                  'asset_ids': [a['asset_id'] for a in data.get('site_images') or []] or None}
        if previous:
            params['change_request'] = ('Fix the technical problems listed by the automatic checks of the previous '
                                        'revision; keep the design otherwise: ' + '; '.join(data.get('problems', []))[:1500])
        result, ai_mockups = _generate(services, store, policy, lead, params, log)
        how = ''
    if result.get('render_pending'):
        # Docker disappeared between the readiness check and the render: the design is saved in that revision and
        # waits for the renderer; neither an attempt nor a correction.
        raise RendererWait(result['render_pending'], {'pending_design_revision': result['revision']})
    store.renderer_ok()
    revision = ai_mockups.load_revision(services.root, result['generation_id'], result['revision'])
    blockers = ai_mockups.selection_blockers(services.root, services.ledger, revision) \
        if result['status'] == 'complete' else [('ai', result.get('error') or result['status'])]
    if blockers:
        # A genuine design problem (the checks of a rendered design): the normal correction workflow and its limit.
        problems = (revision.get('checks') or {}).get('problems') or [b[1] for b in blockers]
        data_update = {'mockup_attempt_revision': result['revision'], 'problems': problems[:12]}
        lead['data'].update(data_update)
        lead['data'].pop('pending_design_revision', None)
        store.update_lead(policy['campaign'], lead['lead_id'], data=lead['data'])
        raise ValueError('technical problems remain: ' + '; '.join(problems[:4]))
    notes = len(ai_mockups.visual_notes(revision))
    return ({'mockup_revision': result['revision'], 'problems': []}, 'select',
            f'{how}mockups passed the technical checks (revision {result["revision"]}; {notes} visual note(s), not '
            'blocking in automatic mode)')


def _saved_design(services, lead):
    """The newest revision of this contact's concept that holds a received but unrendered design (status
    needs_attention with ai_mockups.RENDER_PENDING, desktop and mobile HTML present) for the current lead revision
    and the same evidence, and that was not rendered again since: it is rendered through the 'render' stage without
    a new model request. The contact's own hint (pending_design_revision) is tried first, then every revision of the
    concept, so a design saved by an earlier run or before a restart is found; a revision never needs to be
    'complete' to be reused this way."""
    from app import ai_mockups
    from app.dashboard_views import reading
    from app.dashboard_workflow import lead_row
    data = lead['data']
    generation = data.get('generation_id')
    if not generation:
        return None
    hint = data.get('pending_design_revision')
    numbers = ([hint] if type(hint) is int else []) + ai_mockups.saved_designs(services.root, generation)
    if not numbers:
        return None
    manifests = ai_mockups.revision_manifests(services.root, generation)
    rendered = {m.get('parent_revision') for m in manifests.values()
                if m.get('stage') == 'render' and not ai_mockups.render_pending(m)}
    floor = max(data.get('mockup_revision') or 0, data.get('brief_revision') or 0)
    with reading(services.ledger) as (conn, _):
        current = lead_row(conn, lead['lead_id'])['revision']
    seen = set()
    for number in numbers:
        if number in seen or number in rendered or number < floor:
            continue
        seen.add(number)
        try:
            revision = ai_mockups.load_revision(services.root, generation, number)
        except (OSError, ValueError, KeyError):
            continue
        manifest, design = revision['manifest'], revision.get('design') or {}
        if (not ai_mockups.render_pending(manifest) or manifest['lead']['id'] != lead['lead_id']
                or manifest['lead']['revision'] != current or 'desktop_html' not in design
                or 'mobile_html' not in design or revision['request'].get('evidence_ids') != data.get('evidence_ids')):
            continue
        return number
    return None


def step_select(services, store, policy, lead, log):
    from app import ai_mockups
    data = lead['data']
    revision = ai_mockups.load_revision(services.root, data['generation_id'], data['mockup_revision'])
    status = ai_mockups.check_status(revision)
    current = ai_mockups.approval_summary(services.root, data['generation_id'])
    if not (current and current['revision'] == data['mockup_revision']):
        ai_mockups.record_approval(
            services.root, services.ledger, data['generation_id'], data['mockup_revision'], 'approve', actor(policy),
            f'Automatic selection under campaign automation policy {policy["campaign"]} v{policy["version"]} '
            f'(sha256 {policy["sha256"][:16]}), enabled by {policy["enabled_by"]}. No person reviewed this revision; '
            'its visual notes are acknowledged by the policy (cosmetic notes do not block automatic mode).',
            revision['manifest_sha256'], status['visual_notes_sha256'])
    return {}, 'email', f'mockup revision {data["mockup_revision"]} selected automatically under the policy'


def step_email(services, store, policy, lead, log):
    data = lead['data']
    kept = _reusable(services, lead, 'email_revision', 'email',
                     lambda r: (r.get('email') or {}).get('mockup_revision') == data['mockup_revision'])
    if kept is not None:
        return ({'email_revision': data['email_revision']}, 'package',
                f'email text reused (revision {data["email_revision"]}, written earlier; no new request)')
    result, _ = _generate(services, store, policy, lead, {'stage': 'email', 'generation_id': data['generation_id'],
                                                          'parent_revision': data['mockup_revision']}, log)
    if result['status'] != 'complete':
        raise ValueError(f'email: {result.get("error") or result["status"]}')
    return {'email_revision': result['revision']}, 'package', f'email text written (revision {result["revision"]})'


def _template_package(services, store, policy, lead, log):
    """An editorial package (draft_import) of the rendered template email: the spec names the template version and
    the contact-field snapshot (concepts.CAMPAIGN_TEMPLATE), which materialization checks against the current
    contact record again. The closing, contacts and signature come from the configured identity and sender."""
    from app import attribution, concepts, identity, mailer, signature as sig
    from app.dashboard_views import reading, sender_file
    from app.dashboard_workflow import lead_row, prospect_fields
    _template_current(policy, lead)
    prepared = lead['data']['template']
    with reading(services.ledger) as (conn, _):
        row = lead_row(conn, lead['lead_id'])
    if row['revision'] != prepared['lead_revision']:
        raise Restage('template', 'Prepared again: the contact record changed since its email was prepared')
    spec = {'version': 4, 'template': concepts.CAMPAIGN_TEMPLATE, 'lead_id': lead['lead_id'],
            'lead_revision': row['revision'],
            'source_review': {'reviewer': actor(policy), 'limitations': [
                f'Template email-only campaign: rendered from campaign template v{prepared["version"]} under policy '
                f'{policy["campaign"]} v{policy["version"]} from stored contact-record fields only. No website was '
                'visited, no research, brief or mockup was used, and no person reviewed this message.']},
            'personalization': {'campaign': policy['campaign'], 'template_version': prepared['version'],
                                'template_sha256': prepared['sha256'], 'variant': prepared['variant'],
                                'inputs': prepared['inputs'], 'inputs_sha256': prepared['inputs_sha256']}}
    sender = json.loads(sender_file(services.root, policy['sender']).read_text(encoding='utf-8'))
    draft = {'version': 1, 'source_spec': spec,
             'email': {'from': identity.load().sender_email, 'subject': prepared['subject'],
                       'body_text': prepared['body'].rstrip() + sig.ending()}}
    if 'signature' in sender:
        draft['signature'] = sender['signature']
    attribution.check(prospect_fields(draft))
    result = mailer.import_draft(services.ledger, draft)
    return {'package_id': result['package_id']}, 'batch', (f'email package {result["package_id"][:8]} created '
                                                           f'(template v{prepared["version"]}, no pictures)')


def step_package(services, store, policy, lead, log):
    from app import ai_mockups, dashboard_workflow as flow, mailer
    from app.concepts import local_readonly_engine
    if mode(policy) == 'template_email':
        return _template_package(services, store, policy, lead, log)
    data = lead['data']
    handed = ai_mockups.email_mockups(services.root, services.ledger, data['generation_id'], data['mockup_revision'],
                                      data['email_revision'])
    values = {'lead_id': lead['lead_id'], 'sender': policy['sender'], 'reviewer': actor(policy),
              'limitations': [f'Automatic campaign: checked by the automated checks only, under policy '
                              f'{policy["campaign"]} v{policy["version"]}; no person reviewed this message.'],
              **handed['source'], 'subject': handed['draft']['subject'], 'body': handed['draft']['body'],
              'mockups': {**handed['mockups'], 'ai_concept': {'generation_id': data['generation_id'],
                                                              'revision': data['mockup_revision']}}}
    engine = local_readonly_engine('sqlite:///' + str(services.ledger))
    try:
        with engine.connect() as conn:
            draft = flow.compose_draft(services.root, conn, values, ledger=services.ledger)
    finally:
        engine.dispose()
    result = mailer.import_draft(services.ledger, draft)
    return {'package_id': result['package_id']}, 'raster', f'email package {result["package_id"][:8]} created'


def step_raster(services, store, policy, lead, log):
    from app import dashboard_workflow as flow
    from app.raster import RendererUnavailable, export_rasters
    try:
        result = export_rasters(lead['data']['package_id'], flow.font_paths(policy['font']), 2, root=services.root)
    except RendererUnavailable as exc:
        # The offline picture renderer itself cannot start: infrastructure shared by every contact, never this
        # message's problem or an attempt.
        raise Wait(f'Email picture renderer unavailable (no contact attempt is used): {str(exc)[:400]}', 900,
                   'infrastructure') from None
    return ({'bundle_id': result['bundle_id'], 'bundle_sha256': result['manifest_sha256']}, 'batch',
            f'pictures rendered (bundle {result["bundle_id"][:8]})')


def step_batch(services, store, policy, lead, log):
    from app import mailer
    from app.dashboard_views import sender_file
    data = lead['data']
    config = json.loads(sender_file(services.root, policy['sender']).read_text(encoding='utf-8'))
    templated = mode(policy) == 'template_email'
    if templated:
        _template_current(policy, lead)
    # Template emails carry no pictures: the ordinary text-only sender configuration renders them as they are.
    rasters = None if templated else {data['package_id']: {'raster_bundle_id': data['bundle_id'],
                                                           'raster_manifest_sha256': data['bundle_sha256']}}
    result = mailer.render(services.ledger, policy['campaign'], config, [data['package_id']], None, rasters)
    blockers = [b for m in result['messages'] for b in m['blockers']]
    if blockers:
        raise Skip('the message is blocked: ' + '; '.join(blockers))
    return ({'batch_file': Path(result['batch_file']).relative_to(services.root).as_posix()}, 'authorize',
            'message rendered for the batch; no blocking issues')


def _replace_slot(services, policy, lead, batch):
    """The campaign's one message slot for this contact may hold an earlier, never-attempted message (prepared in the
    other mode or from an earlier template): revoke its send authorization and replace it in place with the new
    package through the supported revision workflow (message_review.revise_draft), keeping its history. A slot with
    any attempt is never touched (the checks stop the contact instead)."""
    from sqlalchemy import select
    from app import mailer, schema as s
    from app.concepts import package_status, record_review
    from app.message_review import load_revisions, revise_draft
    package_id = lead['data']['package_id']
    item = next(x for x in batch['messages'] if x['package_id'] == package_id)
    engine, root = mailer.open_ledger(services.ledger)
    try:
        with engine.connect() as conn:
            slot = conn.execute(select(s.outbox).where(s.outbox.c.lead_id == lead['lead_id'], s.outbox.c.campaign ==
                                                       policy['campaign'], s.outbox.c.step == 0)).mappings().one_or_none()
            if slot is None or conn.execute(select(s.attempts.c.id).where(
                    s.attempts.c.outbox_id == slot['id'])).first() is not None:
                return None
            current = load_revisions(conn, dict(slot), root)[-1]
        if current['materialization']['package_id'] == package_id:
            return None
    finally:
        engine.dispose()
    notes = (f'Replaced by package {package_id[:8]} under {actor(policy)}: the earlier unsent message of this slot '
             'was prepared in another preparation mode or from an earlier template and is never sent.')
    revoke_authorization(services.ledger, slot['id'], actor(policy), notes)
    reviews = package_status(package_id, root)['reviews']
    latest = reviews[-1] if reviews else None
    review = (latest['review_id'] if latest and latest['decision'] == 'approved'
              and latest['manifest_sha256'] == item['manifest_sha256'] else
              record_review(package_id, 'approved', actor(policy), notes, item['manifest_sha256'], root)['reviews'][-1]
              ['review_id'])
    engine, root = mailer.open_ledger(services.ledger)
    try:
        revise_draft(engine, slot['id'], current['revision']['id'], current['revision']['revision_sha256'], package_id,
                     review, mailer.message_config(batch['sender_config'], item.get('raster')), actor(policy), notes,
                     root=root)
    finally:
        engine.dispose()
    return slot['id']


def step_authorize(services, store, policy, lead, log):
    from app import mailer
    if mode(policy) == 'template_email':
        _template_current(policy, lead)
    batch = json.loads((Path(services.root) / lead['data']['batch_file']).read_text(encoding='utf-8'))
    replaced = _replace_slot(services, policy, lead, batch)
    if replaced:
        log(f'{lead["company"]}: the earlier unsent message {replaced[:8]} was replaced in its slot (its authorization '
            'revoked); it is never sent.')
    result = mailer.approve(services.ledger, batch, actor(policy),
                            f'Automatic authorization under campaign automation policy {policy["campaign"]} '
                            f'v{policy["version"]} (sha256 {policy["sha256"][:16]}), enabled by {policy["enabled_by"]}: '
                            f'{policy["statement"]}'[:1000], None, policy['limits']['authorization_days'])
    item = result['results'][0]
    if item['result'] not in ('approved', 'already_approved'):
        raise Skip(f'not authorized: {item["result"]}' + (' - ' + '; '.join(item.get('blockers', []))
                                                            if item.get('blockers') else ''))
    return ({'outbox_id': item.get('outbox_id')}, 'send',
            'authorized under the policy; waiting for its paced send slot')


STEP = {'check': step_check, 'evidence': step_evidence, 'brief': step_brief, 'mockups': step_mockups,
        'select': step_select, 'email': step_email, 'package': step_package, 'raster': step_raster,
        'batch': step_batch, 'authorize': step_authorize, 'template': step_template}


# ---------------------------------------------------------------- sending and mailbox
def send_one(services, store, campaign, log, sleep=time.sleep):
    """One paced submission through mailer.send (every gate re-checked); records the outcome per lead."""
    from app import mailer
    from app.gmail_api import GmailAPIError
    policy = store.policy(campaign)
    run = store.run(campaign)
    if store.deleted(campaign):
        log(f'Campaign {campaign} is being deleted; nothing submitted.')
        return {'submissions': 0, 'results': [], 'stopped': ['campaign_deleted']}
    if not run or run['state'] != 'running':  # paused or stopped since the job was queued: nothing is submitted
        log(f'Campaign {campaign} is {run and run["state"]}; nothing submitted.')
        return {'submissions': 0, 'results': [], 'stopped': ['campaign_not_running']}
    revoked, chosen = _guard(services, store, campaign, policy)
    if revoked:
        log(f'{len(revoked)} unsent message(s) of this campaign no longer match what the automation prepared; their '
            'send authorization was revoked before sending.')
    started = time.time()
    try:
        # Only the message the guard just checked may go (expect); anything else stops without a submission.
        result = mailer.send(services.ledger, campaign, limit=1, execute=True, api=services.api(True),
                             operator=actor(policy), sleep=sleep, expect=chosen or '')
    except Exception as exc:
        if isinstance(exc, GmailAPIError):
            until, reason = store.provider_error(exc, 'mailbox read before sending')
            store.event(campaign, f'{reason}; sending and mailbox reading wait until {_clock(until)}.', 'warning')
        # The run stopped inside a submission (crash, lost connection): whatever it reserved is settled by
        # reconciliation from Sent evidence before anything else is sent. Only a real attempt moves the spacing clock.
        if _attempted_since(services, campaign, started):
            store.set_run(campaign, last_send_at=time.time())
        mark_uncertain(services, store, campaign)
        raise
    now = time.time()
    # The campaign spacing counts from the submission itself (its ledger reservation), not from the end of this
    # job, so the time spent recording the outcome is never added to the next interval.
    now = _submitted_at(services, [x['attempt_id'] for x in result.get('results', [])], now)
    if result.get('results'):
        store.set_run(campaign, last_send_at=now)
        if not result.get('stopped') and ((store.run(campaign) or {}).get('waiting') or '').startswith('Sending waits: '):
            store.set_run(campaign, waiting=None)  # an earlier refusal no longer applies: this submission went through
    if any(x.get('provider_status') == 429 or (x.get('provider_status') or 0) >= 500 for x in result.get('results', [])):
        failed = next(x for x in result['results'] if x.get('provider_status'))
        # Gmail's own Retry-After (when it sent one) decides the wait; otherwise the bounded backoff.
        until, reason = store.provider_error(GmailAPIError(failed['provider_status'], failed.get('retry_after')), 'send')
        store.event(campaign, f'{reason}; the next send waits until {_clock(until)}.', 'warning')
    elif any(x['state'] == 'accepted' for x in result.get('results', [])):
        store.provider_ok()
    if any('unresolved_attempts' in x for x in result.get('stopped') or []):
        mark_uncertain(services, store, campaign)
    if not result.get('results') and 'nothing_ready' in (result.get('stopped') or []):
        renewed, held = _settle_unsendable(services.ledger, store, campaign)
        if held and not renewed and not chosen:
            store.set_run(campaign, waiting=f'Sending waits: {len(held)} ready message(s) are held by the mailer '
                                            '(see each contact\'s reason); nothing else is ready to send.')
    leads = {x['email']: x for x in store.leads(campaign)}
    for item in result.get('results', []):
        lead = leads.get(item['to'])
        with store.connect() as conn:
            conn.execute('INSERT OR REPLACE INTO sends (attempt_id, campaign, lead_id, state, at) VALUES (?,?,?,?,?)',
                         (item['attempt_id'], campaign, lead and lead['lead_id'], item['state'], now))
        if lead is None:
            store.event(campaign, f'Sent a message of this campaign not prepared by the automation: {item}', 'warning')
            continue
        if item['state'] == 'accepted':
            store.update_lead(campaign, lead['lead_id'], stage='sent', status='sent', reason=None)
            store.event(campaign, f'{lead["company"]}: accepted by Gmail (not proof of inbox delivery).', 'info',
                        lead['lead_id'])
        elif item['state'] == 'unknown':
            store.update_lead(campaign, lead['lead_id'], status='uncertain',
                              reason='Send outcome uncertain: reconciled from Sent evidence before anything else.')
            store.event(campaign, f'{lead["company"]}: send outcome uncertain; sending waits for reconciliation '
                                  '(never resent blindly).', 'error', lead['lead_id'])
        else:
            store.update_lead(campaign, lead['lead_id'], reason=f'Send attempt {item["state"]}'
                              + (f' (HTTP {item["provider_status"]})' if item.get('provider_status') else ''))
            store.event(campaign, f'{lead["company"]}: send attempt {item["state"]}.', 'warning', lead['lead_id'])
    stopped = [x for x in (result.get('stopped') or []) if x not in ('nothing_ready',)]
    if stopped:
        store.set_run(campaign, waiting='Sending waits: ' + '; '.join(stopped)[:400])
        if any('paused' in x or 'stopped_after' in x for x in stopped):
            store.event(campaign, 'Sending stopped: ' + '; '.join(stopped), 'error')
    log(f'Send step: {len(result.get("results", []))} submission(s); stopped: {result.get("stopped")}')
    return result


def _submitted_at(services, attempt_ids, now):
    """When the given attempts were reserved, on this module's clock (`now` when none is known). The ledger records
    whole seconds on its own clock, so the age is measured on that clock, at the same whole-second resolution as the
    mailbox pacing window."""
    from sqlalchemy import func, select
    from app import mailer, schema as s
    from app.dashboard_views import reading
    if not attempt_ids:
        return now
    try:
        with reading(services.ledger) as (conn, _):
            reserved = conn.execute(select(func.max(s.gmail_attempts.c.reserved_at)).where(
                s.gmail_attempts.c.attempt_id.in_(attempt_ids))).scalar()
    except (OSError, ValueError):
        return now
    if reserved is None:
        return now
    age = mailer.time.time() - reserved
    return now - max(0.0, min(age, 3600))


def guard_queue(services, store, campaign, policy):
    return _guard(services, store, campaign, policy)[0]


def _guard(services, store, campaign, policy):
    """Before a send: the message the mailer would send next must be the one the automation prepared for a ready
    contact (and, in template email-only mode, from the activated template). A ready message of a contact that was
    converted, prepared again or is no longer ready - for example an older mockup email or one with the earlier
    signature - gets its send authorization revoked here, so it can never go out; the walk continues until the next
    message is a current one. Messages of recipients the automation does not manage are left as they are. Returns
    (the revoked outbox ids, the outbox id of the message the mailer may send now or None)."""
    from app import mailer
    from app.dashboard_views import reading
    leads = {x['email']: x for x in store.leads(campaign)}
    active = (policy.get('template') or {}).get('version')
    revoked, chosen = [], None
    # Walk the ready messages in the mailer's own order and stop at the first one the mailer may send as it is: that
    # is the message this send submits. Later ready messages are checked the same way before their own turn, so the
    # cost of a send does not grow with the number of prepared messages waiting behind it.
    with reading(services.ledger) as (conn, root):
        items = mailer._queue_items(conn, campaign, root)
        for item in items:
            if item['status'] != 'ready':
                continue
            lead = leads.get(item['to'])
            if lead is None:
                chosen = item['outbox_id']
                break  # not managed by the automation: left as it is (the mailer's next message)
            data = lead['data']
            stale = (lead['status'] != 'ready' or data.get('outbox_id') != item['outbox_id']
                     or (mode(policy) == 'template_email' and (data.get('mode') != 'template_email'
                                                               or (data.get('template') or {}).get('version') != active))
                     or (mode(policy) != 'template_email' and data.get('mode') == 'template_email'))
            if not stale:
                chosen = item['outbox_id']
                break
            revoked.append((item['outbox_id'], lead))
    done = []
    for outbox_id, lead in revoked:
        if revoke_authorization(services.ledger, outbox_id, actor(policy),
                                'Not the message the automation prepared for this contact now (converted, '
                                'prepared again or no longer ready); never sent.'):
            done.append(outbox_id)
            store.event(campaign, f'{lead["company"]}: an unsent message that no longer matches its preparation had '
                                  'its send authorization revoked before sending (never sent).', 'warning',
                        lead['lead_id'])
    return done, chosen


def _clock(at):
    return time.strftime('%H:%M:%S', time.localtime(at)) if hasattr(time, 'strftime') else f'{at:.0f}'


def _when(at):
    """A time that may be on another day (the next allowed run under a daily limit): date and time."""
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(at)) if hasattr(time, 'strftime') else f'{at:.0f}'


def _attempted_since(services, campaign, since):
    """Whether the ledger holds a send attempt of this campaign reserved at or after `since` (read only)."""
    from sqlalchemy import select
    from app import schema as s
    from app.dashboard_views import reading
    with reading(services.ledger) as (conn, _):
        return conn.execute(select(s.gmail_attempts.c.attempt_id).select_from(
            s.gmail_attempts.join(s.attempts, s.attempts.c.id == s.gmail_attempts.c.attempt_id)
            .join(s.outbox, s.outbox.c.id == s.attempts.c.outbox_id)).where(
            s.outbox.c.campaign == campaign, s.gmail_attempts.c.reserved_at >= int(since) - 1)).first() is not None


def reauthorize_stale(ledger, store, campaign):
    return _settle_unsendable(ledger, store, campaign)[0]


def _settle_unsendable(ledger, store, campaign):
    """When the mailer finds nothing to send although contacts are ready here: ready contacts whose send
    authorization expired or was made under earlier mailbox pacing go back to the authorization step, so the policy
    authorizes them again (every check runs again; nothing is resent). A ready contact whose message the mailer holds
    (a mailbox event to review, a suppression) shows the mailer's own reason; it stays ready and goes when the hold is
    cleared. Returns (renewed lead ids, held lead ids)."""
    from app import mailer
    from app.dashboard_views import reading
    with reading(ledger) as (conn, root):
        queue = {x['outbox_id']: x for x in mailer._queue(conn, campaign, root)}
    renewed, held = [], []
    for lead in store.leads(campaign):
        item = queue.get(lead['data'].get('outbox_id') or '')
        if lead['status'] != 'ready' or not item:
            continue
        if item['status'] in ('approval_expired', 'approval_invalid'):
            store.update_lead(campaign, lead['lead_id'], stage='authorize', status='pending',
                              reason=f'Send authorization renewed: {item["status"].replace("_", " ")}.')
            store.event(campaign, f'{lead["company"]}: send authorization is {item["status"].replace("_", " ")} '
                                  '(expired, or mailbox pacing changed); authorizing again under the policy.',
                        'warning', lead['lead_id'])
            renewed.append(lead['lead_id'])
        elif item['status'] in ('held', 'suppressed', 'unverifiable'):
            reason = (f'{HELD_BY_MAILER}{item["status"]} - '
                      + '; '.join(item.get('reasons') or [])[:600])
            if lead['reason'] != reason:
                store.update_lead(campaign, lead['lead_id'], reason=reason)
                store.event(campaign, f'{lead["company"]}: {reason}', 'warning', lead['lead_id'])
            held.append(lead['lead_id'])
    return renewed, held


def mark_uncertain(services, store, campaign):
    """Leads whose message has a pending or unknown send attempt: they wait for reconciliation."""
    from sqlalchemy import select
    from app import schema as s
    from app.dashboard_views import reading
    with reading(services.ledger) as (conn, _):
        open_ = set(conn.execute(select(s.outbox.c.recipient).select_from(
            s.attempts.join(s.outbox, s.attempts.c.outbox_id == s.outbox.c.id)).where(
            s.outbox.c.campaign == campaign, s.attempts.c.state.in_(['pending', 'unknown']))).scalars())
    for lead in store.leads(campaign):
        if lead['email'] in open_ and lead['status'] != 'uncertain':
            store.update_lead(campaign, lead['lead_id'], status='uncertain',
                              reason='Send outcome uncertain: reconciled from Sent evidence before anything else.')
            store.event(campaign, f'{lead["company"]}: send outcome uncertain; waiting for reconciliation '
                                  '(never resent blindly).', 'error', lead['lead_id'])


def mailbox_problem(exc):
    """The campaign-page text for a mailbox read that needs the operator: what happened and what to correct."""
    status_ = getattr(exc, 'status', None)
    detail = str(exc)
    if 'Authenticated mailbox differs' in detail:
        text = ('the Gmail account that is signed in is not the sending address of your business settings. Connect '
                'Gmail with the sending account (Settings → Gmail connection; or correct the sending address)')
    elif 'namespaces cannot be mixed' in detail:
        text = ('this workspace\'s mailer and the Gmail connection are of different kinds (a test ledger with a real '
                'mailbox, or the reverse). Use the Gmail connection that belongs to this installation')
    elif status_ == 401:
        text = 'Gmail did not accept the sign-in (HTTP 401). Reconnect Gmail under Settings → Gmail connection'
    elif status_ == 400:
        text = ('Gmail refused the mailbox request (HTTP 400). Check the Gmail connection under Settings; reconnect '
                'it if needed')
    else:
        text = f'the mailbox check was refused: {detail[:240].rstrip(".")}. Correct the cause shown here'
    return f'{MAILBOX_ATTENTION}{text}, then press Check Gmail again. Nothing was sent; no contact lost an attempt.'


def mailbox_attention(store, campaigns, exc):
    text = mailbox_problem(exc)
    for campaign in campaigns:
        store.set_run(campaign, waiting=text, waiting_until=None, waiting_kind=MAILBOX_KIND)
        store.event(campaign, text, 'error')
    return text


def check_mailbox(store, operator):
    """After the operator corrected a mailbox problem: every campaign that waits for it may read again (the next tick
    schedules a new read; contacts, attempts and progress are unchanged). Returns the campaigns released."""
    operator = _text(operator, 'your name', 2, 120)
    released = []
    for campaign in store.campaigns():
        run = store.run(campaign) or {}
        if run.get('waiting_kind') == MAILBOX_KIND:
            store.set_run(campaign, waiting=None, waiting_until=None, waiting_kind=None)
            store.event(campaign, f'{operator} asked to check Gmail again after correcting the mailbox problem.')
            released.append(campaign)
    return released


def mailbox(services, store, campaigns, log):
    """Read the mailbox once for every campaign that uses it (replies, opt-outs, bounces), reconcile uncertain attempts
    from Sent evidence (read only), then report each lead's stop state. Never sends."""
    from sqlalchemy import select
    from app import mailer, schema as s
    from app.dashboard_views import reading
    from app.gmail_api import GmailAPIError
    campaigns = [campaigns] if isinstance(campaigns, str) else list(dict.fromkeys(campaigns))
    # A campaign deleted after this read was queued is left out; the read itself still serves the mailbox (replies,
    # opt-outs, bounces and uncertain attempts are recorded in the ledger whatever campaign they belong to).
    campaigns = [c for c in campaigns if not store.deleted(c) and store.policy(c) is not None]
    api = services.api(False)
    try:
        result = mailer.poll(services.ledger, api)
    except GmailAPIError as exc:
        if exc.status in MAILBOX_ATTENTION_STATUSES:
            mailbox_attention(store, campaigns, exc)  # an automatic retry cannot fix it
            raise
        until, reason = store.provider_error(exc, 'mailbox read')
        for campaign in campaigns:
            store.event(campaign, f'{reason}; reading and sending wait until {_clock(until)}.', 'warning')
        raise
    except ValueError as exc:
        # A refusal by the mailer's own checks (for example the signed-in account is not the sending address): the
        # identity and ledger checks stay as they are; the campaign shows what to correct and is not retried blindly.
        mailbox_attention(store, campaigns, exc)
        raise
    store.provider_ok()
    now = time.time()
    for campaign in campaigns:
        store.set_run(campaign, last_poll_at=now)
    with reading(services.ledger) as (conn, _):
        open_attempts = conn.execute(select(s.attempts.c.id, s.outbox.c.campaign).select_from(
            s.attempts.join(s.outbox, s.outbox.c.id == s.attempts.c.outbox_id)).where(
            s.attempts.c.state.in_(['pending', 'unknown']))).all()
    reconciled = []
    for attempt, owner in open_attempts:
        campaign = owner if owner in campaigns else campaigns[0] if campaigns else None
        reviewer = actor(store.policy(campaign)) if campaign else 'Automatic mailbox check'
        outcome = mailer.reconcile(services.ledger, attempt, services.api(False), reviewer,
                                   'Automatic reconciliation from Sent evidence (read only; never resends).')
        reconciled.append({'attempt_id': attempt, **{k: outcome.get(k) for k in ('decision', 'state', 'result')}})
        if campaign:
            store.event(campaign, f'Reconciled attempt {attempt[:8]}: '
                                  f'{outcome.get("state") or outcome.get("decision")}.', 'warning')
    for campaign in campaigns:
        _apply_stops(services, store, campaign)
    log(f'Mailbox read for {", ".join(campaigns)}: coverage {result["coverage"]}, new events {result["new_events"]}; '
        f'{len(reconciled)} attempt(s) reconciled.')
    return {'poll': {k: result[k] for k in ('coverage', 'new_events', 'poll_state')}, 'reconciled': reconciled,
            'campaigns': campaigns}


def _apply_stops(services, store, campaign):
    """Each lead's reply/opt-out state and the outcome of a reconciled uncertain attempt (read from the ledger)."""
    from sqlalchemy import select
    from app import schema as s
    from app.dashboard_views import reading
    with reading(services.ledger) as (conn, _):
        holds = {r['email_key']: r['reason'] for r in conn.execute(
            select(s.gmail_contact_holds.c.email_key, s.gmail_contact_holds.c.reason)).mappings()} \
            if hasattr(s, 'gmail_contact_holds') else {}
        suppressed = set(conn.execute(select(s.suppressions.c.target).where(s.suppressions.c.scope == 'email')).scalars())
        states = {r['recipient']: r['state'] for r in conn.execute(
            select(s.outbox.c.recipient, s.outbox.c.state).where(s.outbox.c.campaign == campaign)).mappings()}
    for lead in store.leads(campaign):
        email = lead['email']
        stop = ('opted out' if email in suppressed else
                f'replied or held ({holds[email]})' if email in holds else None)
        data = dict(lead['data'])
        if lead['status'] == 'uncertain' and states.get(email) == 'accepted':
            store.update_lead(campaign, lead['lead_id'], stage='sent', status='sent', reason='Accepted (reconciled).')
        elif lead['status'] == 'uncertain' and states.get(email) in ('failed', 'held', 'draft'):
            store.update_lead(campaign, lead['lead_id'], status='ready', reason='Reconciled: never submitted.')
        if stop and data.get('mailbox') != stop:
            data['mailbox'] = stop
            if lead['status'] in ('sent',):
                store.update_lead(campaign, lead['lead_id'], data=data)
            else:
                store.update_lead(campaign, lead['lead_id'], status='stopped', data=data,
                                  reason=f'Stopped before sending: {stop}.')
            store.event(campaign, f'{lead["company"]}: {stop}; no further automatic contact.', 'warning',
                        lead['lead_id'])


# ---------------------------------------------------------------- control and scheduling
def start(store, ledger, campaign, operator, resume_mailer=False):
    from app import mailer
    policy = store.policy(campaign)
    if policy is None:
        raise ValueError('automation_policy_missing: save the campaign policy first.')
    if store.deleted(campaign):
        raise ValueError('automation_campaign_deleted: this campaign is being deleted and cannot start.')
    operator = _text(operator, 'your name', 2, 120)
    if resume_mailer:
        mailer.resume(ledger, operator, f'Automatic campaign {campaign} started (policy v{policy["version"]}).')
    store.set_run(campaign, state='running', reason=None, started_by=operator, waiting=None, waiting_until=None,
                  waiting_kind=None, version=policy['version'])
    store.event(campaign, f'Started by {operator} under policy v{policy["version"]}'
                + (' (mailer resumed)' if resume_mailer else '') + '.')
    return status(store, campaign)


def pause(store, campaign, operator, reason=None):
    operator = _text(operator, 'your name', 2, 120)
    store.set_run(campaign, state='paused', reason=(reason or f'Paused by {operator}.')[:500])
    store.event(campaign, f'Paused by {operator}' + (f': {reason}' if reason else '') + '.', 'warning')
    return status(store, campaign)


def counts(leads):
    out = {k: 0 for k in ('pending', 'preparing', 'ready', 'sent', 'skipped', 'failed', 'stopped', 'uncertain',
                          'replied', 'opted_out', 'provider_wait', 'renderer_wait', 'saved_designs', 'needs_evidence',
                          'imported_record', 'needs_template_data', 'needs_conversion', 'template_prepared')}
    for lead in leads:
        status_ = lead['status']
        key = 'preparing' if status_ == 'active' or (status_ == 'pending' and lead['stage'] != 'check') else status_
        out[key] = out.get(key, 0) + 1
        if status_ == 'pending' and lead['data'].get('provider_wait'):
            out['provider_wait'] += 1
        if status_ == 'pending' and lead['data'].get('renderer_wait'):
            out['renderer_wait'] += 1
        if status_ in ('pending', 'active') and lead['data'].get('pending_design_revision'):
            out['saved_designs'] += 1
        if status_ == 'skipped' and (lead['reason'] or '').startswith('needs evidence:'):
            out['needs_evidence'] += 1
        if status_ == 'skipped' and (lead['reason'] or '').startswith(NEEDS_DATA):
            out['needs_template_data'] += 1
        if status_ in ('pending', 'active') and lead['reason'] == CONVERSION_NEEDED:
            out['needs_conversion'] += 1
        if lead['data'].get('mode') == 'template_email' and status_ not in ('skipped', 'failed'):
            out['template_prepared'] += 1
        if lead['data'].get('evidence_kind') == 'imported_record':
            out['imported_record'] += 1
        mailbox_state = lead['data'].get('mailbox') or ''
        if mailbox_state.startswith('opted out'):
            out['opted_out'] += 1
        elif mailbox_state.startswith('replied'):
            out['replied'] += 1
    return out


def sends_today(store, campaign):
    with store.connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM sends WHERE campaign=? AND state IN ('accepted','pending','unknown') "
                            'AND at > ?', (campaign, time.time() - 86400)).fetchone()[0]


def status(store, campaign):
    policy = store.policy(campaign)
    leads = store.leads(campaign)
    active = (policy or {}).get('template') or {}
    templates = store.templates(campaign, strict=False)
    return {'campaign': campaign, 'policy': policy, 'run': store.run(campaign), 'counts': counts(leads),
            'mode': mode(policy), 'mode_label': MODES[mode(policy)], 'stages': list(stages_for(policy)),
            'template': next((t for t in templates if t['version'] == active.get('version')), None),
            'templates': [{k: t.get(k) for k in ('version', 'sha256', 'saved_by', 'note', 'created_at')}
                          for t in templates],
            'daily_cap': {'campaign': (policy or {}).get('limits', {}).get('daily_sends'),
                          'unlimited': (policy or {}).get('limits', {}).get('daily_sends') == 0},
            'sends_last_24h': sends_today(store, campaign), 'leads': leads, 'events': store.events(campaign),
            'ai_provider': store.ai_state(), 'renderer': store.renderer_state(),
            # Contacts skipped under the earlier rule only for a missing assessment (requeue_unassessed).
            'unassessed_skips': sum(1 for x in leads if x['status'] == 'skipped'
                                    and (x['reason'] or '').startswith(UNASSESSED_PREFIX))}


def _note_send(store, campaign, run, at, reason):
    """Record why the next send waits (shown on the campaign card); written only when it changes."""
    if (run.get('next_send_at'), run.get('next_send_reason')) != (at, reason):
        store.set_run(campaign, next_send_at=at, next_send_reason=reason)


def send_schedule(store, campaign, policy, mailbox=None, now=None):
    """When this campaign may submit its next message, and which constraint decides it.

    The time is the latest of: the previous submission of this campaign plus its spacing; its sends per 24 hours;
    the mailbox-wide pacing window and daily limit (all campaigns, from the ledger: mailbox['next_allowed_at']);
    a provider backoff (Retry-After or a temporary error); a paused mailer blocks without a time. When preparation
    finished after that time, the message goes at once: no extra interval is added."""
    now = now if now is not None else time.time()
    limits = policy['limits']
    mailbox = mailbox or {}
    with store.connect() as conn:
        last = conn.execute('SELECT MAX(at) FROM sends WHERE campaign=?', (campaign,)).fetchone()[0]
        recent = [r[0] for r in conn.execute("SELECT at FROM sends WHERE campaign=? AND state IN ('accepted','pending',"
                                             "'unknown') AND at > ? ORDER BY at DESC", (campaign, now - 86400))]
    run = store.run(campaign) or {}
    last = max(filter(None, [last, run.get('last_send_at') if last is None else None]), default=None)
    candidates = [(now, None)]
    if last:
        candidates.append((last + limits['min_interval_seconds'], 'campaign_spacing'))
    if limits['daily_sends'] and len(recent) >= limits['daily_sends']:  # 0: no additional campaign daily cap
        candidates.append((recent[limits['daily_sends'] - 1] + 86400, 'campaign_daily'))
    if mailbox.get('next_allowed_at'):
        candidates.append((mailbox['next_allowed_at'], mailbox.get('binding') or 'mailbox_window'))
    if mailbox.get('backoff_until') and mailbox['backoff_until'] > now:
        candidates.append((mailbox['backoff_until'], 'provider_backoff'))
    at, reason = max(candidates, key=lambda c: c[0])
    if mailbox.get('paused'):
        at, reason = None, 'mailer_paused'
    return {'at': at, 'reason': reason, 'due': at is not None and at <= now, 'last_send_at': last,
            'sends_last_24h': len(recent)}


HELD_BY_MAILER = 'Not sent: the mailer reports this message as '
PRESEND_LEAD = 15    # a mailbox read due before a send starts at most this many seconds before the send slot
PRESEND_MARGIN = 5   # time allowed between the slot and the mailer's freshness gate (job start, checks)


def presend_lead(mailbox):
    """Seconds before a send slot at which the mailbox is read for it (None: the freshness limit is unknown)."""
    max_age = ((mailbox or {}).get('limits') or {}).get('poll_max_age_seconds')
    return min(PRESEND_LEAD, max_age / 2) if max_age else None


def presend_read_due(mailbox, at, now):
    """Whether the shared mailbox should be read now for a send at `at`: the slot is near and the latest complete
    read (the ledger's, by anyone) would be older than the mailer's poll_max_age_seconds when the send reaches its
    freshness gate. The read then overlaps the pacing wait instead of being added after it."""
    lead = presend_lead(mailbox)
    if at is None or lead is None or now < at - lead:
        return False
    last = mailbox.get('last_poll_at')
    return not last or at + PRESEND_MARGIN - last > mailbox['limits']['poll_max_age_seconds']


def plan(store, campaign, now, jobs, enable_sending, gmail_ready, mailbox=None):
    """The jobs the scheduler would submit now for one running campaign: [(kind, params, key)].

    Preparation, sending and mailbox reading are scheduled independently: up to `preparation_slots` contacts are
    prepared while finished messages wait for their send time; a send is submitted only when send_schedule allows it
    (from the previous submission, never from a refusal); mailbox reading follows its own interval, measured from
    the latest read of the shared mailbox (`mailbox['last_poll_at']`), and never delays preparation or sending."""
    run = store.run(campaign)
    if not run or run['state'] != 'running':
        return []
    mailbox = mailbox or {}
    policy = store.policy(campaign)
    limits = {**{k: v[2] for k, v in LIMITS.items()}, **policy['limits']}
    leads = store.leads(campaign)
    wanted = []
    backoff = mailbox.get('backoff_until') or 0
    shared_poll = max(filter(None, [run['last_poll_at'], mailbox.get('last_poll_at')]), default=None)
    blocked = run.get('waiting_kind') == MAILBOX_KIND  # a mailbox problem the operator must correct first
    if not run['last_poll_at'] and blocked:
        return []  # nothing is read, prepared or sent until Check Gmail again or Resume
    if gmail_ready and not run['last_poll_at'] and backoff <= now and (
            not shared_poll or now - shared_poll >= limits['poll_interval_seconds']):
        # A started campaign first reads the mailbox, so the checks see current replies, opt-outs and events. The key
        # changes with every recorded backoff (a temporary failure) and with every change of the run (Resume, Check
        # Gmail again), so a failed first read is followed by a new read, never by the same failed job again.
        return [('auto_mailbox', {'campaign': campaign},
                 'auto-mail-' + sha(f'{campaign}|first|{run["updated_at"]}' + (f'|{backoff:.0f}' if backoff else ''))[:40])]
    busy = {x['lead_id'] for x in leads if x['job_id'] and jobs.get(x['job_id'], {}).get('state') in ('queued', 'running')}
    # Preparation: a bounded number of contacts at once, each with at most one step queued or running. While the AI
    # provider cooldown runs, model steps wait (shared, so no contact spends an attempt); every other step goes on.
    provider = store.ai_state()
    provider_until = provider['backoff_until'] if provider['backoff_until'] and provider['backoff_until'] > now else None
    # While the shared renderer wait runs, no mockup step of any contact is scheduled (no cycling through contacts
    # to probe Docker); the first mockup step after it checks readiness again before anything is requested.
    renderer = store.renderer_state()
    renderer_until = renderer['backoff_until'] if renderer['backoff_until'] and renderer['backoff_until'] > now else None
    if not (run['waiting_until'] and run['waiting_until'] > now):
        stages = stages_for(policy)
        started = sum(1 for x in leads if x['status'] in ('pending', 'active') and x['stage'] in stages
                      and (x['stage'] != 'check' or x['lead_id'] in busy))
        for lead in leads:
            if lead['status'] not in ('pending', 'active') or lead['lead_id'] in busy:
                continue
            if lead['stage'] not in stages:
                continue  # prepared under the other mode: waits for the conversion (automation-convert)
            if provider_until and lead['stage'] in MODEL_STAGES:
                continue
            if renderer_until and lead['stage'] == 'mockups':
                continue
            if lead['stage'] == 'check':
                if started >= limits['preparation_slots']:
                    continue
                started += 1
            attempt = sum(lead['attempts'].values())
            epoch = lead.get('epoch') or 0
            key = 'auto-prep-' + sha(f'{campaign}|{lead["lead_id"]}|{lead["stage"]}|{attempt}|'
                                     f'{lead["job_id"]}' + (f'|{epoch}' if epoch else ''))[:40]
            wanted.append((STAGE_KIND[lead['stage']],
                           {'campaign': campaign, 'lead_id': lead['lead_id'], 'stage': lead['stage'], 'epoch': epoch},
                           key))
    uncertain = any(x['status'] == 'uncertain' for x in leads)
    ready = any(x['status'] == 'ready' for x in leads)
    mailbox_key = 'auto-mail-' + sha(f'{campaign}|{now // 60:.0f}|{shared_poll}')[:40]
    if uncertain:
        # Settle it from Sent evidence (read only) now, then again every few minutes while it stays unknown; no
        # send is scheduled meanwhile (the mailer refuses one anyway while any attempt is unresolved).
        since = max(x['updated_at'] for x in leads if x['status'] == 'uncertain')
        due = (not shared_poll or shared_poll <= since  # first settlement: at once
               or now - shared_poll >= min(300, limits['poll_interval_seconds']))
        if gmail_ready and due and backoff <= now and not blocked:
            wanted.append(('auto_mailbox', {'campaign': campaign}, mailbox_key))
        _note_send(store, campaign, run, None, 'an uncertain send is being settled first')
        return wanted
    if ready:
        schedule = send_schedule(store, campaign, policy, mailbox, now)
        if blocked:
            _note_send(store, campaign, run, None, 'mailbox_attention')
        elif not enable_sending or not gmail_ready:
            _note_send(store, campaign, run, None, 'sending is locked in this dashboard process' if not enable_sending
                       else 'Gmail is not signed in')
        elif schedule['due']:
            _note_send(store, campaign, run, None, None)
            wanted.append(('auto_send', {'campaign': campaign},
                           'auto-send-' + sha(f'{campaign}|{schedule["last_send_at"]}|{schedule["sends_last_24h"]}|'
                                              f'{now // 60:.0f}')[:40]))
        else:
            _note_send(store, campaign, run, schedule['at'], schedule['reason'])
            sendable = any(x['status'] == 'ready' and not (x['reason'] or '').startswith(HELD_BY_MAILER)
                           for x in leads)
            if sendable and presend_read_due(mailbox, schedule['at'], now) and backoff <= now:
                # The mailer needs a recent mailbox read (poll_max_age_seconds) right before every submission. Reading
                # shortly before the slot - while the pacing wait runs - lets the send go at its slot instead of
                # reading first and adding the read time to every interval. One read per slot (idempotency key).
                wanted.append(('auto_mailbox', {'campaign': campaign},
                               'auto-mail-' + sha(f'{campaign}|presend|{schedule["at"]:.0f}')[:40]))
    else:
        _note_send(store, campaign, run, None, None)
    active = monitoring(policy, run, leads, now)
    mailbox_due = not shared_poll or now - shared_poll >= limits['poll_interval_seconds']
    if gmail_ready and backoff <= now and mailbox_due and active and not blocked and any(
            x['status'] in ('sent', 'ready') for x in leads):
        wanted.append(('auto_mailbox', {'campaign': campaign}, mailbox_key))
    if not wanted and not active:
        reason, text = completion(run, leads)
        store.set_run(campaign, state='completed', reason=reason, next_send_at=None, next_send_reason=None)
        store.event(campaign, text)
    return wanted


def completion(run, leads):
    """(run reason, event text) for a finished campaign. A campaign that sent nothing never mentions a monitoring
    period after a last send: it says that every contact was skipped or stopped before sending."""
    sent = sum(1 for x in leads if x['status'] == 'sent')
    if not sent and not run.get('last_send_at'):
        left = counts(leads)
        parts = ', '.join(f'{left[k]} {k}' for k in ('skipped', 'failed', 'stopped') if left[k])
        return (f'Finished without sending: no message was sent ({parts or "no contact"}). '
                'See each contact\'s reason below.',
                f'Completed without sending: every contact ended before a message was sent ({parts or "no contact"}).')
    return (f'Finished: {sent} message(s) sent; every contact is finished and the reply monitoring period after the '
            'last send has ended.',
            'Completed: no contact left to prepare or send, and reply monitoring after the last send ended.')


def monitoring(policy, run, leads, now):
    """Whether the campaign still has work: a contact not finished, or replies and opt-outs to watch for until
    monitor_days after the last send (the scheduler keeps reading the mailbox until then)."""
    if any(x['status'] not in TERMINAL for x in leads):
        return True
    days = policy['limits'].get('monitor_days', LIMITS['monitor_days'][2])
    return bool(run['last_send_at']) and now - run['last_send_at'] < days * 86400


# Skip reasons that the earlier contact rule wrote when a contact had no individual eligibility record. Since the
# default rule (app/policy.contact_standing) a valid email address is enough, so these are no longer a stop.
UNASSESSED_REASONS = ('Not assessed.', 'Lead changed; reassessment required.')
UNASSESSED_PREFIX = 'Eligibility unknown: '
# Why a contact was skipped, for the report and for recovery. Only the recoverable kinds can be requeued, and only
# when every current check passes again.
SKIP_KINDS = {
    'unassessed': ('Earlier contact rule: no separate eligibility assessment (no longer required)', True),
    'capture_unavailable': ('Temporary infrastructure: the website capture browser was unavailable (Docker or its '
                            'daily capture check)', True),
    'website_too_large': ('Application limit, since raised: the website page was larger than the capture accepted',
                          True),
    'provider_temporary': ('Temporary provider problem (AI service overloaded or unavailable)', True),
    'renderer_unavailable': ('Temporary infrastructure: the isolated mockup renderer (Docker engine or its image) was '
                             'unavailable; a received design is kept and rendered again without a new model request',
                             True),
    'daily_limit': ('Local AI limit reached while the contact was prepared (estimated daily cost, daily run count or '
                    'the request cap); the campaign now waits for the limit instead of skipping', True),
    'config_invalid': ('AI configuration or credentials were not usable when the contact was prepared (config/ai.json, '
                       'the API key or the key\'s project); recoverable once the configuration is valid again', True),
    'website_unusable': ('Website not captured or unreadable (blocked, timed out, placeholder, another site or no '
                         'readable page); the imported contact record can now carry the proposal', True),
    'needs_evidence': ('Needs evidence: no usable website page and the imported contact record lacks the industry or '
                       'research notes (add them to the CSV, import again, then requeue)', True),
    'template_data': ('Needs template data: the activated template requires a field this contact lacks (give the '
                      'template an alternative and activate it, or import the value; then requeue)', True),
    'demo_contact': ('Demonstration or invalid contact (reserved example/test domain)', False),
    'design_problem': ('Generated mockups or text kept failing the technical checks', False),
    'contact_stop': ('Genuine stop: do-not-contact, opt-out, hold, targeting or an earlier send', False),
    'other': ('Other reason (see the recorded text)', False),
}
# Skip kinds whose last design request never reached the model or was never rendered: at requeue their failed
# revision is dropped as correction context (finished work stays).
CONTEXT_FREE_KINDS = ('provider_temporary', 'config_invalid', 'renderer_unavailable', 'daily_limit')
CAPTURE_DOWN = ('Capture verification is stale', 'External capture is disabled', 'Docker is unavailable',
                'Docker operation failed', 'Capture image is stale', 'Website capture is unavailable')


NOT_REQUIRED = ('AI model and API key', 'AI budgets, daily AI limits and the provider cooldown', 'website capture',
                'mockup renderer (Docker)', 'brief, mockups and pictures')


def readiness(store, root, renderer=None, mode_name=LEGACY_MODE, campaign=None):
    """The shared conditions a prepared or requeued contact waits for right now (read only, never raises): the
    isolated mockup renderer, the active renderer and AI provider waits, the local daily AI limits (unrounded
    accounting with the next allowed time) and the website capture check. `blockers` lists each in plain words.

    In template email-only mode none of those is used: they are reported as not required, and the only shared
    condition is a usable activated template."""
    if mode_name == 'template_email':
        out = {'mode': mode_name, 'not_required': list(NOT_REQUIRED), 'blockers': []}
        if campaign is not None:
            try:
                record = _active_template(store, store.policy(campaign))
                out['template'] = {'version': record['version'], 'sha256': record['sha256']}
            except Wait as wait:
                out['blockers'].append(str(wait))
            except ValueError as exc:
                out['blockers'].append(TEMPLATE_WAIT + str(exc)[:300])
        return out
    out = {'renderer': None, 'renderer_wait': store.renderer_state(), 'ai_provider': store.ai_state(),
           'ai_limits': None, 'ai_config': None, 'request_cap': None, 'capture': None, 'blockers': []}
    # A missing, invalid or tier-less config/ai.json is a clear block of every model step (never read as free).
    out['ai_config'] = ai_config_problem(root)
    if out['ai_config']:
        out['blockers'].append('AI configuration: ' + out['ai_config'][:300])
    try:
        from app import ai_mockups
        cap = ai_mockups.request_cap(root)
        out['request_cap'] = {'limit': cap['limit'], 'used': cap['used']}
        if cap['limit'] is not None and cap['used'] >= cap['limit']:
            out['blockers'].append(f'AI request cap: {cap["used"]} of {cap["limit"]} provider requests of this '
                                   'workspace are used (raising it is an explicit decision: ai-request-cap --set)')
    except (OSError, ValueError) as exc:
        out['blockers'].append('AI request cap could not be read: ' + str(exc)[:300])
    try:
        from app import mockup_render
        status_ = (renderer or mockup_render.DockerRenderer()).status()
    except Exception as exc:  # noqa: BLE001 - a diagnostic never fails the report
        status_ = {'available': False, 'state': 'unknown', 'reason': f'{type(exc).__name__}: {str(exc)[:300]}'}
    out['renderer'] = {k: status_[k] for k in ('available', 'state', 'reason', 'action', 'image', 'engine', 'detail')
                       if k in status_}
    if not status_.get('available'):
        out['blockers'].append('mockup renderer: ' + str(status_.get('reason') or status_.get('state')))
    if out['renderer_wait']['active']:
        out['blockers'].append(f'renderer wait until {_clock(out["renderer_wait"]["backoff_until"])}: '
                               f'{out["renderer_wait"]["reason"]}')
    if out['ai_provider']['active']:
        out['blockers'].append(f'AI provider cooldown until {_clock(out["ai_provider"]["backoff_until"])}: '
                               f'{out["ai_provider"]["reason"]}')
    try:
        out['ai_limits'] = daily_limits(root)
        if out['ai_limits'] and out['ai_limits']['blocked']:
            out['blockers'].append('AI daily limit: ' + out['ai_limits']['sentence'])
    except (OSError, ValueError) as exc:
        out['blockers'].append('AI limits could not be read: ' + str(exc)[:300])
    try:
        from app.capture_runtime import require_verified_runtime
        require_verified_runtime()
        out['capture'] = {'available': True}
    except ValueError as exc:
        out['capture'] = {'available': False, 'reason': str(exc)[:400]}
        out['blockers'].append('website capture: ' + str(exc)[:300])
    return out
SIZE_ERRORS = {'response_size_limit', 'response_too_large'}


def classify_skip(conn, lead, row):
    """(kind, label, recoverable) of one skipped contact, from its recorded reason and the ledger (read only)."""
    from sqlalchemy import select
    from app import schema as s
    from app.capture_net import CaptureBlocked, checked_url
    reason = lead['reason'] or ''
    kind = 'other'
    reserved = False
    if row is not None:
        try:
            checked_url(row['website']) if row['website'] else None
        except CaptureBlocked as exc:
            reserved = str(exc) == 'reserved_hostname'
        reserved = reserved or reserved_address(row['email_key'])
    from app import ai_mockups, ai_provider, lead_facts
    model_step = reason.startswith(('brief:', 'mockups:', 'email:'))
    # The same table that decides waits during a run (ai_provider.error_class) classifies recorded skip reasons, so
    # every code of a kind is recognised (ai_daily_cost_limit as well as ai_daily_limit, credentials as well as an
    # invalid file).
    _, error_kind = ai_provider.error_class(reason) if model_step else (None, None)
    if reason.startswith(UNASSESSED_PREFIX):
        kind = 'unassessed'
    elif reason.startswith(NEEDS_DATA):
        kind = 'template_data'
    elif reserved:
        kind = 'demo_contact'
    elif model_step and ai_mockups.RENDER_PENDING in reason:
        # Before CAPTURE_DOWN: the renderer's text also says "Docker operation failed", which is not a capture.
        kind = 'renderer_unavailable'
    elif error_kind in ('limit', 'busy'):
        kind = 'daily_limit'
    elif error_kind == 'config':
        kind = 'config_invalid'
    elif error_kind == 'provider_wait':
        kind = 'provider_temporary'
    elif any(x in reason for x in CAPTURE_DOWN):
        kind = 'capture_unavailable'
    elif reason.startswith('needs evidence:'):
        kind = 'needs_evidence'
    elif reason.startswith(('website capture refused or failed', 'no usable website evidence')):
        # Skipped under the earlier rule (a website page was required). The imported record can now carry the
        # proposal when it says enough; a page larger than an earlier capture limit is captured again.
        kind = 'website_unusable' if row is not None and lead_facts.assess(row)['sufficient'] else 'needs_evidence'
        if row is not None and reason.startswith('no usable website evidence'):
            latest = conn.execute(select(s.captures.c.id).where(s.captures.c.lead_id == row['id'])
                                  .order_by(s.captures.c.created_at.desc())).scalar()
            errors = {e for e in conn.execute(select(s.evidence.c.error).where(s.evidence.c.capture_id == latest))
                      .scalars()} if latest else set()
            if errors and errors <= SIZE_ERRORS:
                kind = 'website_too_large'
    elif reason.startswith(('brief:', 'mockups:', 'email:')):
        kind = ('provider_temporary'
                if any(code in reason for code in ai_provider.TRANSIENT_CODES)
                or any(x in reason.lower() for x in ('503', 'overload', 'unavailable', 'timeout', 'timed out',
                                                     'deadline', 'high demand'))
                else 'design_problem')
    elif reason.startswith(('Suppressed', 'Eligibility held', 'Reply hold', 'Already contacted', 'Country',
                            'Email address', 'the message is blocked', 'not authorized')):
        kind = 'contact_stop'
    label, recoverable = SKIP_KINDS[kind]
    return kind, label, recoverable


def skip_report(store, ledger, campaign):
    """Every skipped contact of a campaign with its recorded reason and classification (read only)."""
    from sqlalchemy import select
    from app import schema as s
    from app.dashboard_views import reading
    found = []
    with reading(ledger) as (conn, _):
        for lead in store.leads(campaign):
            if lead['status'] != 'skipped':
                continue
            row = conn.execute(select(s.leads).where(s.leads.c.id == lead['lead_id'])).mappings().one_or_none()
            kind, label, recoverable = classify_skip(conn, lead, row)
            found.append({'lead_id': lead['lead_id'], 'company': lead['company'], 'stage': lead['stage'],
                          'reason': lead['reason'], 'kind': kind, 'label': label, 'recoverable': recoverable,
                          'requeued_before': len(lead['data'].get('requeued', []))})
    return found


def requeue_unassessed(store, ledger, campaign, operator, active_countries=frozenset({'US'}), *, execute=False,
                       now=None):
    """Requeue contacts skipped ONLY because no individual eligibility record existed (the earlier rule)."""
    return requeue_skipped(store, ledger, campaign, operator, active_countries, kinds=('unassessed',), execute=execute,
                           now=now)


def requeue_skipped(store, ledger, campaign, operator, active_countries=frozenset({'US'}), *, kinds=None,
                    execute=False, now=None, renderer=None):
    """Requeue skipped contacts whose skip kind (classify_skip) is recoverable and chosen in `kinds` (default: every
    recoverable kind), provided every current check passes now. They restart at the first check, so the ledger,
    stops and targeting are checked again before anything else. Nothing else changes: the selection, the policy,
    other contacts, the history (earlier events stay; each requeue is a new event and is recorded in the contact's
    data) and the campaign's pause/stop state; a completed campaign becomes stopped, so nothing runs until a person
    presses Start. A contact with any send attempt (accepted, pending or unknown) is never requeued. Idempotent: a
    requeued contact is no longer skipped. execute=False only reports. The automation database is backed up (SQLite
    backup API) before the first change."""
    from sqlalchemy import select
    from app import lead_facts, mailer, schema as s
    from app.dashboard_views import reading
    from app.dashboard_workflow import lead_row
    from app.policy import blocked_reasons
    recoverable_kinds = {k for k, (_, ok) in SKIP_KINDS.items() if ok}
    kinds = set(kinds) if kinds else recoverable_kinds
    if not kinds <= recoverable_kinds:
        raise ValueError('automation_requeue_kind_invalid: only ' + ', '.join(sorted(recoverable_kinds))
                         + ' can be requeued.')
    policy = store.policy(campaign)
    if policy is None:
        raise ValueError('automation_policy_missing: no automatic campaign with that name.')
    operator = _text(operator, 'your name', 2, 120)
    run = store.run(campaign) or {}
    if run.get('state') == 'running':
        raise ValueError('automation_requeue_running: pause the campaign first; contacts are only requeued while it '
                         'does not run.')
    selected = set(policy['lead_ids'])
    # Contacts skipped under an invalid AI configuration are requeued only once config/ai.json is valid again.
    try:
        from app import ai_provider
        config_problem = None if ai_provider.load_config(store.path.parents[2]) else 'config/ai.json does not exist'
    except ValueError as exc:
        config_problem = str(exc)
    with store.connect() as conn:
        sent_before = {r[0] for r in conn.execute('SELECT lead_id FROM sends WHERE campaign=? AND lead_id IS NOT NULL',
                                                  (campaign,))}
    requeue, kept = [], []
    with reading(ledger) as (conn, _):
        for lead in store.leads(campaign):
            old = lead['reason'] or ''
            if lead['status'] != 'skipped':
                continue
            row = conn.execute(select(s.leads).where(s.leads.c.id == lead['lead_id'])).mappings().one_or_none()
            kind, label, _ = classify_skip(conn, lead, row)
            item = {'lead_id': lead['lead_id'], 'company': lead['company'], 'skip_reason': old, 'kind': kind,
                    'label': label}
            if kind not in kinds:
                kept.append({**item, 'blockers': [f'not requeued: {label}']})
                continue
            known = None
            if kind == 'unassessed':
                decision = row and conn.execute(select(s.eligibility).where(
                    s.eligibility.c.lead_id == row['id'])).mappings().one_or_none()
                known = {UNASSESSED_PREFIX + r for r in UNASSESSED_REASONS}
                if decision and decision['decision'] == 'unknown':
                    known.add(UNASSESSED_PREFIX + decision['reason'])
            attempts_ = [] if row is None else conn.execute(select(s.attempts.c.state).select_from(
                s.attempts.join(s.outbox, s.attempts.c.outbox_id == s.outbox.c.id)).where(
                s.outbox.c.lead_id == row['id'], s.attempts.c.state.in_(['accepted', 'pending', 'unknown']))).scalars().all()
            if attempts_ or lead['lead_id'] in sent_before or lead['data'].get('outbox_id'):
                why = ['a send attempt exists for this contact (accepted or unresolved); it is never requeued']
            elif (lead['lead_id'] not in selected or row is None
                  or (kind == 'unassessed' and (lead['stage'] != 'check' or old not in known))):
                why = ['the skip had another reason than the recoverable one']
            elif kind == 'needs_evidence' and not lead_facts.assess(row)['sufficient']:
                facts = lead_facts.assess(row)
                why = ['still needs evidence: the imported contact record lacks ' + ' and '.join(facts['missing'])
                       + '; add them to the contact CSV and import it again first']
            elif kind == 'config_invalid' and config_problem:
                why = ['the AI configuration is still invalid: ' + config_problem[:300]]
            elif kind == 'template_data' and _template_data_problem(store, policy, conn, row):
                why = [_template_data_problem(store, policy, conn, row)]
            else:
                row = lead_row(conn, lead['lead_id'])
                why = blocked_reasons(conn, row, active_countries, campaign=campaign)
                why += [r for r in mailer._contacted(conn, row, campaign) if r not in why]
                why += [r for r in mailer.reasons(conn, row) if r not in why]
            (kept if why else requeue).append({**item, 'blockers': why} if why else item)
    result = {'campaign': campaign, 'execute': execute, 'kinds': sorted(kinds), 'requeued': requeue,
              'not_requeued': kept, 'run_state_before': run.get('state'), 'run_state': run.get('state'),
              'backup': None, 'emails_sent': 0,
              # What a requeued contact would wait for right now (read only): renderer, local AI limits, capture.
              'readiness': readiness(store, store.path.parents[2], renderer, mode(policy), campaign)}
    if not execute or not requeue:
        return result
    import datetime
    import uuid
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    backup = store.path.parent / 'backups' / f'automation-{stamp}-{uuid.uuid4().hex[:6]}-before-requeue.db'
    backup.parent.mkdir(parents=True, exist_ok=True)
    source, target = sqlite3.connect(store.path, timeout=30), sqlite3.connect(backup)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    result['backup'] = str(backup)
    now = now or time.time()
    done = []
    with store.connect() as conn:
        state = conn.execute('SELECT state FROM runs WHERE campaign=?', (campaign,)).fetchone()[0]
        if state == 'running':  # started meanwhile: change nothing
            raise ValueError('automation_requeue_running: the campaign was started meanwhile; nothing was changed.')
        for item in requeue:
            row = conn.execute('SELECT data FROM leads WHERE campaign=? AND lead_id=? AND status=? AND reason=?',
                               (campaign, item['lead_id'], 'skipped', item['skip_reason'])).fetchone()
            if row is None:
                continue  # changed since the check: left as it is
            data = json.loads(row['data'])
            if item['kind'] in CONTEXT_FREE_KINDS:
                # The last request never reached the model, or the design was never rendered: the failed revision
                # is no correction context. Finished work (evidence, brief, a passing design, a received but
                # unrendered design) stays in the data and is reused by the steps.
                attempt = data.get('mockup_attempt_revision')
                for key in ('mockup_attempt_revision', 'problems', 'provider_wait', 'renderer_wait'):
                    data.pop(key, None)
                if item['kind'] == 'renderer_unavailable' and type(attempt) is int:
                    data['pending_design_revision'] = attempt  # the saved design; verified before it is rendered
            rule = ('valid email address is enough (no separate eligibility assessment)' if item['kind'] == 'unassessed'
                    else item['label'])
            data['requeued'] = [*data.get('requeued', []), {'at': int(now), 'by': operator, 'from_status': 'skipped',
                                                             'from_reason': item['skip_reason'], 'kind': item['kind'],
                                                             'rule': rule}]
            note = ('Requeued: skipped earlier only because no separate eligibility assessment existed; a valid email '
                    'address is now enough and every other check passed at requeue time.' if item['kind'] == 'unassessed'
                    else f'Requeued ({item["label"]}); every check runs again from the start.')
            conn.execute('UPDATE leads SET stage=?, status=?, attempts=?, data=?, reason=?, updated_at=? '
                         'WHERE campaign=? AND lead_id=?',
                         ('check', 'pending', '{}', _json(data), note[:2000], now, campaign, item['lead_id']))
            conn.execute('INSERT INTO events (campaign, lead_id, at, level, text) VALUES (?,?,?,?,?)',
                         (campaign, item['lead_id'], now, 'info',
                          (f'{item["company"]}: requeued by {operator}. The earlier skip ("{item["skip_reason"]}") '
                           + ('came only from a missing eligibility assessment, which is no longer required for a valid '
                              'email address' if item['kind'] == 'unassessed' else f'was classified as: {item["label"]}')
                           + '; the checks run again when the campaign is started.')[:2000]))
            done.append(item)
        if done:
            new_state = 'stopped' if state == 'completed' else state  # a pause stays a pause
            conn.execute('UPDATE runs SET state=?, reason=?, waiting=NULL, waiting_until=NULL, updated_at=? '
                         'WHERE campaign=?',
                         (new_state, f'{len(done)} contact(s) requeued; press Start to continue.'
                          if new_state == 'stopped' else run.get('reason'), now, campaign))
            conn.execute('INSERT INTO events (campaign, lead_id, at, level, text) VALUES (?,?,?,?,?)',
                         (campaign, None, now, 'info',
                          f'{len(done)} contact(s) requeued by {operator} (backup {backup.name}); '
                          f'{len(kept)} left as they were. Campaign {new_state}: nothing runs until Start.'))
            result['run_state'] = new_state
    result['requeued'] = done
    return result


def _template_data_problem(store, policy, conn, row):
    """Why a 'needs template data' contact still cannot be prepared with the activated template, or None."""
    from app import email_templates, identity, personalization
    if mode(policy) != 'template_email':
        return None
    try:
        record = _active_template(store, policy)
    except Wait as wait:
        return str(wait)
    out = email_templates.render(record, personalization.facts(conn, row)['values'], identity.load(), row['industry'])
    if out['missing'] or out['problems']:
        return ('still cannot be prepared with the activated template: '
                + ', '.join(['missing ' + m for m in out['missing']] + out['problems']))
    return None


# ---------------------------------------------------------------- preparation-mode conversion
# Skip kinds whose obstacle belongs only to the AI-assisted path (website evidence, model steps, mockups, renderer,
# AI limits or configuration): the template email-only path does not have that obstacle.
AI_ONLY_SKIPS = ('design_problem', 'provider_temporary', 'renderer_unavailable', 'daily_limit', 'config_invalid',
                 'capture_unavailable', 'website_too_large', 'website_unusable', 'needs_evidence')
AI_ONLY_STAGES = ('evidence', 'brief', 'mockups', 'select', 'email', 'raster')


def _on_path(lead, target):
    """Whether an unfinished contact's current stage and prepared work belong to the target mode."""
    if lead['stage'] == 'check':
        return True
    templated = lead['data'].get('mode') == 'template_email'
    if target == 'template_email':
        return templated and lead['stage'] in TEMPLATE_STAGES + ('send',)
    return not templated and lead['stage'] in AI_STAGES + ('send',)


def conversion_plan(store, ledger, campaign, active_countries=frozenset({'US'})):
    """Read only: which contacts of the campaign move to the policy's preparation mode, and why the others stay.

    Converted (only when every current check passes): contacts waiting, working or ready at a step of the other
    mode; contacts skipped or failed ONLY because of a step the target mode does not have (for the template email-only
    mode: website evidence, briefs, mockups, the renderer, AI configuration, limits or availability). Protected and
    never changed: sent, uncertain, stopped (reply, opt-out, hold) and every contact with a send attempt or send
    record. Kept with their reason: genuine stops and other skips (do-not-contact, suppression, targeting, an earlier
    send, a demonstration address, an unknown reason). Contacts already on the target path need nothing."""
    from sqlalchemy import select
    from app import mailer, schema as s
    from app.dashboard_views import reading
    from app.dashboard_workflow import lead_row
    from app.policy import blocked_reasons
    policy = store.policy(campaign)
    if policy is None:
        raise ValueError('automation_policy_missing: no automatic campaign with that name.')
    target = mode(policy)
    with store.connect() as conn:
        sent_before = {r[0] for r in conn.execute('SELECT lead_id FROM sends WHERE campaign=? AND lead_id IS NOT NULL',
                                                  (campaign,))}
    groups = {k: [] for k in ('convert', 'on_path', 'protected', 'kept', 'blocked')}
    with reading(ledger) as (conn, _):
        for lead in store.leads(campaign):
            item = {'lead_id': lead['lead_id'], 'company': lead['company'], 'stage': lead['stage'],
                    'status': lead['status'], 'reason': lead['reason']}
            row = conn.execute(select(s.leads).where(s.leads.c.id == lead['lead_id'])).mappings().one_or_none()
            attempted = row is not None and conn.execute(select(s.attempts.c.id).select_from(
                s.attempts.join(s.outbox, s.attempts.c.outbox_id == s.outbox.c.id)).where(
                s.outbox.c.lead_id == row['id'], s.attempts.c.state.in_(['accepted', 'pending', 'unknown']))).first()
            if lead['status'] in ('sent', 'uncertain', 'stopped') or attempted or lead['lead_id'] in sent_before:
                why = (f'{lead["status"]} in this campaign: never changed' if lead['status'] in ('sent', 'uncertain', 'stopped')
                       else 'a send attempt exists for this address (this or another campaign): never changed; the '
                            'duplicate-contact check stops it before any message is prepared')
                groups['protected'].append({**item, 'why': why})
                continue
            if row is None:
                groups['kept'].append({**item, 'why': 'the contact record no longer exists'})
                continue
            if lead['status'] in ('pending', 'active', 'ready'):
                if _on_path(lead, target):
                    groups['on_path'].append(item)
                    continue
                why = f'was at the {lead["stage"]} step of the other preparation mode'
            elif lead['status'] == 'skipped':
                kind, label, _ = classify_skip(conn, lead, row)
                item['kind'] = kind
                if target == 'template_email':
                    fits = kind in AI_ONLY_SKIPS and (kind != 'design_problem' or lead['stage'] in AI_ONLY_STAGES)
                else:
                    fits = kind == 'template_data'
                if not fits:
                    groups['kept'].append({**item, 'why': f'skipped for a reason this mode also has: {label}'})
                    continue
                why = f'skipped only for a step this mode does not have: {label}'
            elif lead['status'] == 'failed':
                if target == 'template_email':
                    needless = lead['stage'] in AI_ONLY_STAGES or (
                        lead['stage'] == 'package' and lead['data'].get('mode') != 'template_email')
                else:
                    needless = lead['stage'] == 'template'
                if not needless:
                    groups['kept'].append({**item, 'why': f'failed at the {lead["stage"]} step, which this mode also '
                                                          'uses'})
                    continue
                why = f'failed at the {lead["stage"]} step, which this mode does not use'
            else:
                groups['kept'].append({**item, 'why': f'state {lead["status"]}'})
                continue
            current = lead_row(conn, lead['lead_id'])
            blockers = blocked_reasons(conn, current, active_countries, campaign=campaign)
            blockers += [r for r in mailer._contacted(conn, current, campaign) if r not in blockers]
            blockers += [r for r in mailer.reasons(conn, current) if r not in blockers]
            if blockers:
                groups['blocked'].append({**item, 'why': why, 'blockers': blockers})
            else:
                groups['convert'].append({**item, 'why': why, 'outbox_id': lead['data'].get('outbox_id')})
    return {'campaign': campaign, 'target_mode': target, 'target_label': MODES[target],
            'policy_version': policy['version'], 'counts': {k: len(v) for k, v in groups.items()}, **groups}


def _backup_sqlite(path, folder, label):
    import datetime
    import uuid
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    target = Path(folder) / f'{Path(path).stem}-{stamp}-{uuid.uuid4().hex[:6]}-{label}.db'
    target.parent.mkdir(parents=True, exist_ok=True)
    source, copy = sqlite3.connect(path, timeout=30), sqlite3.connect(target)
    try:
        source.backup(copy)
    finally:
        copy.close()
        source.close()
    return str(target)


def convert(store, ledger, campaign, operator, active_countries=frozenset({'US'}), *, execute=False, now=None):
    """Move the contacts conversion_plan lists as 'convert' to the policy's preparation mode. execute=False only
    reports (the preview). With execute=True: the campaign must not be running (a pause stays a pause; a completed
    campaign becomes stopped, so nothing runs until Start), the automation database and the mailer ledger are backed
    up first, the send authorization of any unsent message of a converted contact is revoked (it can never be sent;
    its slot is replaced when the contact's new message is authorized), and each converted contact restarts at the
    first check with a new epoch, no attempts, and its earlier preparation kept in its data as history (briefs,
    designs, packages and messages stay on disk and in the ledger). Never sends; never changes campaign membership."""
    operator = _text(operator, 'your name', 2, 120)
    run = store.run(campaign) or {}
    if run.get('state') == 'running':
        raise ValueError('automation_convert_running: pause the campaign first; contacts are only converted while it '
                         'does not run.')
    plan_ = conversion_plan(store, ledger, campaign, active_countries)
    result = {**plan_, 'execute': execute, 'run_state': run.get('state'), 'backups': [], 'revoked': [],
              'converted': [], 'emails_sent': 0}
    if not execute or not plan_['convert']:
        return result
    folder = store.path.parent / 'backups'
    result['backups'] = [_backup_sqlite(store.path, folder, 'before-convert'),
                         _backup_sqlite(ledger, folder, 'before-convert')]
    policy = store.policy(campaign)
    target = plan_['target_mode']
    now = now or time.time()
    for item in plan_['convert']:
        with store.connect() as conn:
            if conn.execute('SELECT state FROM runs WHERE campaign=?', (campaign,)).fetchone()[0] == 'running':
                raise ValueError('automation_convert_running: the campaign was started meanwhile; the remaining '
                                 'contacts were not changed.')
        if item.get('outbox_id') and revoke_authorization(
                ledger, item['outbox_id'], operator, f'Contact converted to {MODES[target]} by {operator}; this unsent '
                                                     'message of the earlier preparation is never sent.'):
            result['revoked'].append(item['outbox_id'])
        with store.connect() as conn:
            row = conn.execute('SELECT data FROM leads WHERE campaign=? AND lead_id=? AND stage=? AND status=?',
                               (campaign, item['lead_id'], item['stage'], item['status'])).fetchone()
            if row is None:
                continue  # changed since the plan: left as it is
            data = _reset_data(json.loads(row['data']), target, f'converted to {MODES[target]}')
            data['conversions'] = [*data.get('conversions', []), {
                'at': int(now), 'by': operator, 'to_mode': target, 'policy_version': policy['version'],
                'from_stage': item['stage'], 'from_status': item['status'], 'from_reason': item['reason'],
                'why': item['why']}]
            note = (f'Converted to {MODES[target]} ({item["why"]}); every check runs again from the start when the '
                    'campaign runs.')
            conn.execute('UPDATE leads SET stage=?, status=?, attempts=?, data=?, reason=?, job_id=NULL, '
                         'epoch=epoch+1, updated_at=? WHERE campaign=? AND lead_id=?',
                         ('check', 'pending', '{}', _json(data), note[:2000], now, campaign, item['lead_id']))
            conn.execute('INSERT INTO events (campaign, lead_id, at, level, text) VALUES (?,?,?,?,?)',
                         (campaign, item['lead_id'], now, 'info',
                          f'{item["company"]}: converted to {MODES[target]} by {operator} (was {item["stage"]}/'
                          f'{item["status"]}: {item["why"]}).'[:2000]))
        result['converted'].append(item)
    with store.connect() as conn:
        state = conn.execute('SELECT state FROM runs WHERE campaign=?', (campaign,)).fetchone()[0]
        new_state = 'stopped' if state == 'completed' else state
        conn.execute('UPDATE runs SET state=?, waiting=NULL, waiting_until=NULL, waiting_kind=NULL, updated_at=? '
                     'WHERE campaign=?', (new_state, now, campaign))
        conn.execute('INSERT INTO events (campaign, lead_id, at, level, text) VALUES (?,?,?,?,?)',
                     (campaign, None, now, 'info',
                      f'{len(result["converted"])} contact(s) converted to {MODES[target]} by {operator}; '
                      f'{len(result["revoked"])} unsent authorization(s) revoked; backups '
                      f'{", ".join(Path(b).name for b in result["backups"])}. Campaign {new_state}: nothing runs '
                      'until Start.'))
    result['run_state'] = new_state
    return result


ATTEMPT_EVENT = re.compile(r'^.*?: (?P<stage>' + '|'.join(STAGES) + r') attempt (?P<n>\d+) of (?P<m>\d+) failed - '
                           r'(?P<reason>.*)$', re.S)
RESET_EVENT = re.compile(r': requeued by |: attempts restored by ')


def misattributed(reason):
    """Why a recorded failed attempt was not the contact's own problem (a label), or None for a genuine one (invalid
    content after its correction, evidence, an unknown error). Read only; uses the same classification as the run."""
    from app import ai_mockups, ai_provider
    code, kind = ai_provider.error_class(reason)
    if ai_mockups.RENDER_PENDING in reason:
        return 'the mockup renderer (Docker) was unavailable; the received design was saved'
    if kind in ('limit', 'busy'):
        return f'a local AI limit or lock ({code})'
    if kind == 'config':
        return f'AI configuration or credentials ({code})'
    if kind == 'provider_wait':
        return f'temporary AI provider availability ({code})'
    if any(x in reason for x in CAPTURE_DOWN) or 'picture renderer unavailable' in reason \
            or 'raster renderer unavailable' in reason.lower():
        return 'capture or picture-rendering infrastructure was unavailable'
    return None


def attempt_report(store, campaign):
    """Attempts of unfinished contacts that were spent by failures that were not the contact's own (classified by
    misattributed): read only. Considers only the attempts that count now at the contact's current stage (after its
    last requeue or restoration), and never a contact that is sent, uncertain, ready, skipped, failed or stopped, or
    that has any send record."""
    with store.connect() as conn:
        rows = conn.execute('SELECT lead_id, text, at FROM events WHERE campaign=? AND lead_id IS NOT NULL ORDER BY id',
                            (campaign,)).fetchall()
        sent = {r[0] for r in conn.execute('SELECT lead_id FROM sends WHERE campaign=? AND lead_id IS NOT NULL',
                                           (campaign,))}
    events = {}
    for row in rows:
        events.setdefault(row['lead_id'], []).append(row)
    found = []
    for lead in store.leads(campaign):
        stage = lead['stage']
        used = lead['attempts'].get(stage, 0)
        if (not used or lead['status'] not in ('pending', 'active') or lead['lead_id'] in sent
                or lead['data'].get('outbox_id')):
            continue
        history = events.get(lead['lead_id'], [])
        start = max((i for i, e in enumerate(history) if RESET_EVENT.search(e['text'])), default=-1) + 1
        failures = [m for m in (ATTEMPT_EVENT.match(e['text']) for e in history[start:]) if m and m['stage'] == stage]
        counted = failures[-used:]
        wrong = [{'attempt': int(m['n']), 'reason': m['reason'][:400], 'why': misattributed(m['reason'])}
                 for m in counted if misattributed(m['reason'])]
        if wrong:
            found.append({'lead_id': lead['lead_id'], 'company': lead['company'], 'stage': stage, 'status':
                          lead['status'], 'attempts': lead['attempts'], 'restore': len(wrong), 'misattributed': wrong})
    return found


def restore_attempts(store, campaign, operator, *, execute=False, now=None):
    """Give back the attempts attempt_report lists (and only those): the contact keeps its stage, its finished work and
    every other attempt. Requires the campaign not to be running; the pause or stop state never changes; the
    automation database is backed up first. execute=False only previews. Never sends."""
    operator = _text(operator, 'your name', 2, 120)
    run = store.run(campaign) or {}
    if store.policy(campaign) is None:
        raise ValueError('automation_policy_missing: no automatic campaign with that name.')
    if run.get('state') == 'running':
        raise ValueError('automation_restore_running: pause the campaign first; attempts are only restored while it '
                         'does not run.')
    found = attempt_report(store, campaign)
    result = {'campaign': campaign, 'execute': execute, 'restore': found, 'run_state': run.get('state'),
              'backup': None, 'emails_sent': 0}
    if not execute or not found:
        return result
    import datetime
    import uuid
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    backup = store.path.parent / 'backups' / f'automation-{stamp}-{uuid.uuid4().hex[:6]}-before-attempt-restore.db'
    backup.parent.mkdir(parents=True, exist_ok=True)
    source, target = sqlite3.connect(store.path, timeout=30), sqlite3.connect(backup)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    result['backup'] = str(backup)
    now = now or time.time()
    done = []
    with store.connect() as conn:
        if conn.execute('SELECT state FROM runs WHERE campaign=?', (campaign,)).fetchone()[0] == 'running':
            raise ValueError('automation_restore_running: the campaign was started meanwhile; nothing was changed.')
        for item in found:
            row = conn.execute("SELECT attempts, data FROM leads WHERE campaign=? AND lead_id=? AND stage=? AND "
                               "status IN ('pending','active')", (campaign, item['lead_id'], item['stage'])).fetchone()
            if row is None or _json(json.loads(row['attempts'])) != _json(item['attempts']):
                continue  # changed since the report: left as it is
            attempts = dict(item['attempts'])
            attempts[item['stage']] = max(0, attempts[item['stage']] - item['restore'])
            if not attempts[item['stage']]:
                attempts.pop(item['stage'])
            data = json.loads(row['data'])
            data['attempts_restored'] = [*data.get('attempts_restored', []), {
                'at': int(now), 'by': operator, 'stage': item['stage'], 'count': item['restore'],
                'reasons': [w['why'] for w in item['misattributed']]}]
            conn.execute('UPDATE leads SET attempts=?, data=?, updated_at=? WHERE campaign=? AND lead_id=?',
                         (_json(attempts), _json(data), now, campaign, item['lead_id']))
            conn.execute('INSERT INTO events (campaign, lead_id, at, level, text) VALUES (?,?,?,?,?)',
                         (campaign, item['lead_id'], now, 'info',
                          (f'{item["company"]}: attempts restored by {operator}: {item["restore"]} {item["stage"]} '
                           'attempt(s) had been spent by ' + '; '.join(w['why'] for w in item['misattributed'])
                           + ' (not the contact\'s own problem); stage and finished work unchanged.')[:2000]))
            done.append(item)
        if done:
            conn.execute('INSERT INTO events (campaign, lead_id, at, level, text) VALUES (?,?,?,?,?)',
                         (campaign, None, now, 'info', f'Attempts restored for {len(done)} contact(s) by {operator} '
                          f'(backup {backup.name}); campaign stays {run.get("state")}.'))
    result['restore'] = done
    return result


def recover(store, jobs):
    """After a restart: a lead whose step job was interrupted continues with that step (counted as an attempt for
    model steps, which may have sent a request before stopping)."""
    recovered = []
    for campaign in store.campaigns():
        for lead in store.leads(campaign):
            job = jobs.get(lead['job_id']) if lead['job_id'] else None
            if lead['status'] == 'active' and (job is None or job.get('state') in ('interrupted', 'failed', 'cancelled')):
                attempts = dict(lead['attempts'])
                if lead['stage'] in MODEL_STAGES and not (lead['stage'] == 'mockups'
                                                          and lead['data'].get('pending_design_revision')):
                    # It may have sent a request before stopping; a saved design is only rendered, never requested.
                    attempts[lead['stage']] = attempts.get(lead['stage'], 0) + 1
                store.update_lead(campaign, lead['lead_id'], status='pending', attempts=attempts,
                                  reason='The dashboard stopped during this step; it continues from the same step.')
                store.event(campaign, f'{lead["company"]}: step {lead["stage"]} was interrupted by a restart; '
                                      'continuing from that step.', 'warning', lead['lead_id'])
                recovered.append((campaign, lead['lead_id']))
    return recovered
