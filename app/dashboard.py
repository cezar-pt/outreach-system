"""Local web dashboard: a JSON API over the existing mailer services plus the built React bundle.

Started with ``python -m app dashboard``. It listens on 127.0.0.1 only, prints a
private sign-in link, and protects every API call with a session cookie
(HttpOnly, SameSite=Strict), a Host check (DNS rebinding), an Origin check and a
CSRF header on every change. The browser never receives credentials, token file
contents or arbitrary file access, and cannot run commands: each action maps to
one existing application service (the same functions the ``mail-*`` CLI calls).

Sending stays locked unless the process was started with ``--enable-sending``;
even then the mailer's pause, approvals, suppressions, fresh-poll, limits and
unresolved-attempt gates decide every submission. Starting the dashboard never
resumes the mailer.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
from urllib.parse import parse_qs, unquote, urlsplit
import uuid
import webbrowser

from app import dashboard_views as views, dashboard_workflow as flow, identity, mailer
from app.dashboard_jobs import JobCancelled, JobRefused, JobRunner, Kind
from app.paths import ROOT

STATIC = ROOT / 'dashboard' / 'dist'
JSON_LIMIT = 1024 * 1024
UPLOAD_LIMIT = 50 * 1024 * 1024
SESSION_IDLE = 12 * 3600
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "frame-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; "
       "frame-ancestors 'none'")
SAFE_NAME = re.compile(r'[^A-Za-z0-9._-]+')
# Raw (non-JSON) request bodies, each with its own file rules in the matching service.
RAW_UPLOADS = {'/api/uploads': UPLOAD_LIMIT, '/api/mockups': 512 * 1024, '/api/signatures': 2 * 1024 * 1024,
               '/api/ai/assets': 12_000_000}
# Content-identity changes in config/business.json alter what new messages say (closing, contacts, alt text).
CONTENT_FIELDS = {'business_name', 'website', 'sender_name', 'phone', 'sign_off', 'signature_text', 'subject_template',
                  'show_phone'}


class Refused(Exception):
    """A request the dashboard declines with an explained HTTP status."""
    def __init__(self, status, message, hint=None):
        super().__init__(message)
        self.status, self.message, self.hint = status, message, hint


def _text(value, name, maximum=2000):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum \
            or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise Refused(400, f'{name} is required (one value of at most {maximum} characters, no control characters).')
    return value.strip()


def _id_list(value, limit, what):
    """An optional list of stored picture IDs (at most `limit`), or None."""
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > limit             or not all(isinstance(a, str) and re.fullmatch(r'[0-9a-f]{32}', a) for a in value):
        raise Refused(400, f'Choose at most {limit} {what}.')
    return value


def _optional(value, name, maximum=2000):
    return None if value in (None, '') else _text(value, name, maximum)


class SharedReads:
    """Identical page reads share one computation. A browser abandons a read when the operator leaves the page, but the
    server cannot stop a read it has started; without this, quick back-and-forth navigation queued many copies of the
    same summary, and the page the operator ended on waited behind all of them. A read that arrives while the same one
    is being computed waits for that answer (begun at most one computation earlier). Display reads only: no change and
    no send gate goes through here."""

    def __init__(self):
        self._lock = threading.Lock()
        self._running = {}

    def get(self, key, compute):
        with self._lock:
            entry = self._running.get(key)
            owner = entry is None
            if owner:
                entry = self._running[key] = {'done': threading.Event(), 'value': None, 'error': None}
        if not owner:
            entry['done'].wait()
            if entry['error'] is not None:
                raise entry['error']
            return entry['value']
        try:
            entry['value'] = compute()
            return entry['value']
        except Exception as exc:
            entry['error'] = exc
            raise
        finally:
            with self._lock:
                self._running.pop(key, None)
            entry['done'].set()


class Dashboard:
    def __init__(self, ledger, *, port=8765, enable_sending=False, api_factory=None, demo=False,
                 static_dir=STATIC, login_token=None, debug=False, signin_command=None, probe_capture=True,
                 ai_provider_factory=None, ai_renderer=None, scheduler_interval=None, gmail_access=None):
        from app.campaigns import DEFAULT_COUNTRIES
        from app.config import Settings
        self.ledger = Path(ledger).resolve()
        self.root = mailer._root_of(self.ledger)
        if not self.ledger.is_file():
            raise ValueError('mailer_ledger_missing: create the ledger with mail-init first (SETUP_AND_USAGE.md).')
        mailer.manifest(self.ledger)
        # demo: False, True (synthetic demo data) or a short note describing what the demo workspace contains.
        self.port, self.enable_sending, self.demo, self.debug = port, bool(enable_sending), demo, debug
        self.static_dir = Path(static_dir)
        self.state_dir = self.root / 'output' / 'dashboard'
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.login_token = login_token or secrets.token_urlsafe(32)
        self.sessions = {}
        self.failed_logins = []
        self._session_lock = threading.Lock()
        self._settings_lock = threading.Lock()
        self.api_factory = api_factory or self._gmail_api
        # Fixed helper argv (tests substitute a stand-in); never built from request data.
        self.signin_command = signin_command
        self.probe_capture = probe_capture
        # Builds the model adapter from config/ai.json (tests substitute a stand-in with fixed answers).
        self.ai_provider_factory = ai_provider_factory
        # The isolated HTML mockup renderer (tests substitute a stand-in; default: the network-less container).
        self.ai_renderer = ai_renderer
        # Its readiness for the Automatic campaigns page, probed in the background (see _renderer_readiness).
        self._renderer_lock, self._renderer_state, self._renderer_probe = threading.Lock(), None, None
        self.shared = SharedReads()  # page summaries requested again while one is computed share its answer
        try:
            # Read once at start: mailer sends change SEND_MODE inside their own run.
            self.active_countries = Settings.load().active_countries
        except ValueError:
            self.active_countries = DEFAULT_COUNTRIES
        # One ledger writer at a time; captures, local rendering, AI generation, Gmail sign-in and Gmail requests
        # (sends, mailbox reads, reconciliation) each have their own lane, so a long AI request or capture never
        # delays a send or a reply check. A finished job wakes the automatic scheduler at once.
        self._scheduler_wake = threading.Event()
        self.runner = JobRunner(self.state_dir / 'jobs.db', self.kinds(), workers=6,
                                lanes={'ledger': 1, 'capture': 1, 'local': 1, 'signin': 1, 'ai': 1, 'gmail': 1},
                                on_finish=lambda job_id: self._scheduler_wake.set())
        self.httpd = None
        # Automatic campaigns: their own state file; a scheduler thread submits their steps as ordinary jobs.
        from app import automation
        self.automation = automation.Store(self.root)
        self._scheduler = None
        self._next_due = None  # when the next paced send becomes due (the scheduler wakes for it)
        self._scheduler_stop = threading.Event()
        self.scheduler_interval = scheduler_interval  # seconds between automation ticks; 0 = no thread (tests)
        # Persistent Gmail access (refresh credential in the OS store); tests and the demo inject a stand-in.
        from app.gmail_access import GmailAccess
        self.gmail_access = gmail_access or GmailAccess(self.root)
        self._scheduler_lock = None

    # ------------------------------------------------------------ settings (paths only; never token contents)
    @property
    def settings_path(self):
        return self.state_dir / 'settings.json'

    def settings(self):
        try:
            data = json.loads(self.settings_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            data = {}
        return {'token_file': data.get('token_file'), 'operator': data.get('operator'),
                'oauth_client_file': data.get('oauth_client_file'), 'oauth_python': data.get('oauth_python'),
                # The sender file (signature and footer) new campaigns use, chosen on the Signature page.
                'signature_sender': data.get('signature_sender')}

    def settings_view(self):
        value = self.settings()
        token = value['token_file']
        state = next((t for t in flow.token_files(self.root) if token and t['name'] == Path(token).name
                      and Path(token).parent.resolve() == (self.root / 'output' / 'credentials').resolve()), None)
        return {'gmail_token_file': {'configured': bool(token), 'exists': bool(token) and Path(token).is_file(),
                                     'name': Path(token).name if token else None,
                                     'expires_at': state['expires_at'] if state else None,
                                     'state': state['state'] if state else ('custom' if token else None)},
                'operator': value['operator'], 'sending_unlocked': self.enable_sending, 'demo': self.demo}

    def save_settings(self, body):
        with self._settings_lock:
            value = self.settings()
            if 'token_file' in body:
                token = _optional(body['token_file'], 'Gmail token file path', 1000)
                if token is not None:
                    token_path = Path(token)
                    if not token_path.is_absolute():
                        token_path = (self.root / token_path).resolve()
                    if not token_path.is_file():
                        raise Refused(400, 'The Gmail token file does not exist at that path.',
                                      'Create it with scripts/gmail_readonly_oauth.py (SETUP_AND_USAGE.md, Step 3).')
                    token = str(token_path)
                value['token_file'] = token
            if 'operator' in body:
                value['operator'] = _optional(body['operator'], 'Operator name', 255)
            if 'signature_sender' in body:
                name = _optional(body['signature_sender'], 'Signature', 200)
                if name is not None:
                    views.sender_file(self.root, name)  # KeyError (404) for an unknown sender file
                value['signature_sender'] = name
            # Existing sign-in files kept outside the project: stored as paths, checked by structure only.
            for key, check in (('oauth_client_file', flow.check_oauth_client), ('oauth_python', flow.check_oauth_python)):
                if key in body:
                    path = _optional(body[key], 'Path', 1000)
                    value[key] = check(path) if path is not None else None
            temporary = self.settings_path.with_suffix('.tmp')
            temporary.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')
            os.replace(temporary, self.settings_path)
        return self.settings_view()

    def _gmail_api(self, allow_send):
        if self.gmail_access.configured():
            return mailer.gmail_api(self.gmail_access.token_path, allow_send=allow_send)
        token = self.settings()['token_file']
        if not token or not Path(token).is_file():
            raise ValueError('dashboard_token_file_missing: set the Gmail token file path in Settings first.')
        return mailer.gmail_api(Path(token), allow_send=allow_send)

    # ------------------------------------------------------------ jobs: each runs one existing service
    def kinds(self):
        ledger = lambda: self.ledger

        def import_csv(context, p):
            folder = self.state_dir / 'uploads' / p['upload_id']
            path = folder / p['filename']
            context.log(f"Importing {p['filename']} into the ledger" + (' with a consent attestation' if p.get('attestation') else '') + '.')
            result = mailer.import_leads(ledger(), path, mapping=p.get('mapping'), delimiter=p.get('delimiter', ','),
                                         attestation=p.get('attestation'), attested_by=p.get('attested_by'))
            context.log(f"Rows: {result['rows']}; inserted {result['inserted']}; updated {result['updated']}; "
                        f"duplicate {result['duplicate']}; errors {len(result['errors'])}; "
                        f"eligibility recorded {len(result['eligibility_recorded'])}.")
            for error in result['errors'][:50]:
                context.log(f"Row {error['row']}: {error['error']}", 'warning')
            if result['errors']:
                result['__failure__'] = f"{len(result['errors'])} row(s) were not imported; the other rows were."
            return result

        def import_draft(context, p):
            context.log('Importing the editorial draft against the ledger leads and evidence (read-only).')
            result = mailer.import_draft(ledger(), p['draft'], p.get('previous'))
            context.log(f"Package {result.get('package_id')} created; it needs review before approval.")
            return result

        def render(context, p):
            config = json.loads(views.sender_file(self.root, p['sender']).read_text(encoding='utf-8'))
            rasters = {}
            for package_id, value in (p.get('rasters') or {}).items():
                bundle, _, manifest_sha = value.partition(':')
                rasters[package_id] = {'raster_bundle_id': bundle, 'raster_manifest_sha256': manifest_sha}
            context.log(f"Rendering {len(p['packages'])} package(s) for campaign {p['campaign']}.")
            result = mailer.render(ledger(), p['campaign'], config, p['packages'], None, rasters)
            for item in result['messages']:
                context.log(f"{item['to']}: " + ('no blocking issues' if not item['blockers'] else
                                                 'blocked - ' + '; '.join(item['blockers'])),
                            'info' if not item['blockers'] else 'warning')
            result['batch'] = Path(result['batch_file']).parent.name
            for key in ('review_html', 'batch_file'):
                result[key] = Path(result[key]).relative_to(self.root).as_posix()
            return result

        def approve(context, p):
            folder, batch, sha = views.batch_file(ledger(), p['batch'])
            if sha != p['expected_sha256']:
                raise ValueError('dashboard_batch_changed: the batch file differs from the version you reviewed.')
            context.log(f"Recording approval by {p['reviewer']} for " +
                        ('all messages' if p['recipients'] is None else ', '.join(p['recipients'])) + '.')
            result = mailer.approve(ledger(), batch, p['reviewer'], p['statement'], p['recipients'], p['expires_days'])
            for item in result['results']:
                context.log(f"{item['to']}: {item['result']}" + (' - ' + '; '.join(item.get('blockers', []))
                                                                 if item.get('blockers') else ''),
                            'info' if item['result'] in {'approved', 'already_approved'} else 'warning')
            if any(x['result'] not in {'approved', 'already_approved'} for x in result['results']):
                result['__failure__'] = 'Some selected messages were not approved; see the log.'
            return result

        def hold(context, p):
            folder, batch, sha = views.batch_file(ledger(), p['batch'])
            if sha != p['expected_sha256']:
                raise ValueError('dashboard_batch_changed: the batch file differs from the version you reviewed.')
            context.log(f"Preparing held messages (content review by {p['reviewer']}; no approval to send) for "
                        + ('all messages' if p['recipients'] is None else ', '.join(p['recipients'])) + '.')
            result = mailer.prepare_held(ledger(), batch, p['reviewer'], p['statement'], p['recipients'])
            for item in result['results']:
                context.log(f"{item['to']}: {item['result']}" + (' - ' + '; '.join(item.get('blockers', []))
                                                                 if item.get('blockers') else '')
                            + (f" (outbox {item['outbox_id']})" if item.get('outbox_id') else ''),
                            'info' if item['result'] in {'held', 'already_held'} else 'warning')
            if any(x['result'] not in {'held', 'already_held'} for x in result['results']):
                result['__failure__'] = 'Some selected messages were not prepared; see the log.'
            return result

        def poll(context, p):
            context.log('Reading the mailbox (Gmail read only).')
            result = mailer.poll(ledger(), self.api_factory(False))
            context.log(f"Poll state {result['poll_state']}; coverage {result['coverage']}; new events {result['new_events']}.")
            if result['coverage'] != 'fresh':
                result['__failure__'] = result.get('next') or 'Mailbox reconciliation is incomplete.'
            return result

        def reconcile(context, p):
            context.log(f"Reconciling attempt {p['attempt_id']} from Sent evidence (Gmail read only; never resends).")
            result = mailer.reconcile(ledger(), p['attempt_id'], self.api_factory(False), p['operator'], p['notes'])
            context.log('Result: ' + json.dumps({k: v for k, v in result.items() if k in ('decision', 'state', 'result')}))
            return result

        def send(context, p):
            started = int(time.time())

            def sleep(seconds):
                deadline = time.monotonic() + seconds
                context.log(f'Waiting {seconds} s before the next submission (configured pacing).')
                while time.monotonic() < deadline:
                    context.check()
                    time.sleep(min(.5, max(0, deadline - time.monotonic())))
                context.check()

            context.log(f"Send run for {p['campaign']} by {p['operator']}, at most {p['limit']} message(s).")
            try:
                result = mailer.send(ledger(), p['campaign'], limit=p['limit'], execute=True,
                                     api=self.api_factory(True), operator=p['operator'], sleep=sleep)
            finally:
                self._copy_ledger_log(context, started)
            if result['stopped'] and any(x not in {'nothing_ready', 'daily_limit_reached'} for x in result['stopped']):
                result['__failure__'] = 'Stopped: ' + '; '.join(result['stopped'])
            return result

        def capture_doctor(context, p):
            from app.capture_runtime import verify_runtime
            context.log('Checking the isolated capture browser against built-in test pages (no external site).')
            result = verify_runtime()
            context.log('Capture runtime verified; captures are allowed for the next 24 hours.')
            return {k: v for k, v in result.items() if k in ('verified', 'image', 'created_at', 'fixtures')}

        def capture(context, p):
            folder = self.state_dir / 'captures' / context.job_id
            captured = []
            for lead_id in p['lead_ids']:
                context.check()  # a safe stop point between businesses; a running capture finishes first
                try:
                    result = flow.capture_lead(self.ledger, folder, lead_id, p['campaign'], p.get('pages'),
                                               p.get('refresh', False), self.active_countries, context.log)
                except ValueError as exc:
                    raise ValueError(flow.explain_capture(str(exc))) from None
                if not result['captures']:
                    context.log(f"{result['company']}: nothing new to capture (already captured with these settings).")
                for item in result['captures']:
                    context.log(f"{item['company']}: {item['status']}. {flow.CAPTURE_STATUS.get(item['status'], '')}",
                                'info' if item['status'] == 'success' else 'warning')
                    captured.append({**item, 'lead_id': lead_id, 'explanation': flow.CAPTURE_STATUS.get(item['status'])})
            outcome = {'captures': captured, 'emails_sent': 0}
            failed = [x for x in captured if x['status'] != 'success']
            if failed:
                outcome['__failure__'] = f'{len(failed)} capture(s) did not succeed; see each explanation in the log.'
            return outcome

        def generate_concept(context, p):
            from app.concepts import generate_preview, local_readonly_engine
            context.log('Generating the product-enquiry concept from the cited evidence (deterministic template; no AI).')
            engine = local_readonly_engine('sqlite:///' + str(self.ledger))
            try:
                result = generate_preview(engine, p['spec'], root=self.root, previous=p.get('previous'))
            finally:
                engine.dispose()
            context.log(f"Package {result.get('package_id')} is {result.get('state')}.",
                        'info' if result.get('state') not in {'failed', 'incomplete'} else 'warning')
            if result.get('state') in {'failed', 'incomplete'}:
                result['__failure__'] = ('The concept could not be generated from the cited evidence '
                                         f"({result.get('error_code', result.get('state'))}). Check that every quote is "
                                         'exact and comes from a current HTTP 200 page.')
            return result

        def render_mockups(context, p):
            from app.raster import export_rasters
            paths = flow.font_paths(p['font'])
            context.log(f"Rendering the package mockups to PNG at scale {p['scale']} with the {p['font']} font.")
            result = export_rasters(p['package_id'], paths, p['scale'], root=self.root)
            result.pop('directory', None)
            context.log(f"Bundle {result['bundle_id']} with {len(result['assets'])} picture(s).")
            return result

        def gmail_signin(context, p):
            helper = flow.oauth_helper(self.root, self.settings())
            mode = '--authorize-mailer-offline' if p.get('offline') else '--authorize-mailer'
            command = self.signin_command or [str(helper['python']), '-B', str(helper['script']), mode]
            if self.signin_command is None and not all(helper[k].is_file() for k in ('python', 'script', 'client')):
                raise ValueError('dashboard_signin_unavailable: see Setup → Gmail connection for the missing parts.')
            env = {k: v for k, v in os.environ.items() if k not in {'DATABASE_URL', 'SEND_MODE', 'OUTREACH_OAUTH_CLIENT'}}
            if helper['client_configured']:
                env['OUTREACH_OAUTH_CLIENT'] = str(helper['client'])  # the existing client, read in place
            context.log('Starting the Gmail sign-in helper. Your browser opens Google consent; finish within five minutes.')
            process = subprocess.Popen(command, cwd=self.root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace',
                                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            lines = []
            reader = threading.Thread(target=lambda: lines.extend(process.stdout), daemon=True)
            reader.start()
            deadline = time.monotonic() + 330
            try:
                while process.poll() is None:
                    if context.cancelled() or time.monotonic() > deadline:
                        process.terminate()
                        process.wait(10)
                        raise JobCancelled() if context.cancelled() else ValueError('dashboard_signin_timeout')
                    time.sleep(.5)
            finally:
                reader.join(5)
            for line in lines:
                # The helper prints only fixed guidance, file names and expiry; drop anything token-like anyway.
                text = line.rstrip()
                if text and not re.search(r'token"|access_token|[A-Za-z0-9_\-]{40,}', text):
                    context.log(text)
            if process.returncode != 0:
                raise ValueError('dashboard_signin_failed: no token was created; see the helper messages above.')
            newest = flow.token_files(self.root)
            return {'token': newest[0]['name'] if newest else None,
                    'note': 'Select the new token in Setup. It is never shown and expires in about an hour.'}

        def ai_concept(context, p):
            from app import ai_mockups, ai_provider
            config = ai_provider.load_config(self.root)
            if config is None:
                raise ValueError('ai_not_configured: copy config/ai.example.json to config/ai.json (Setup).')
            provider = (self.ai_provider_factory or ai_provider.provider_for)(config)
            limits = config['limits']
            pictures = ai_mockups.pictures_enabled(config)
            if config.get('mockup_renderer') == 'html':
                context.log('Mockups: the model writes the screens as HTML/CSS; they are sanitised and rendered in the '
                            'isolated container (no network, no JavaScript), checked automatically, and corrected at '
                            'most once with the rendered screenshots. Passing the checks is not an approval.')
            context.log(f"AI generation with {config['provider']} ({config['tier']} tier): text and layouts "
                        f"{config['text_model']} (thinking {config['thinking_level']}, at most "
                        f"{limits['max_output_tokens']} output tokens per call), "
                        + (f"pictures {config['image_model']}" if pictures else 'no picture generation (designs are '
                           'rendered locally)')
                        + f"; limits: {limits['max_model_calls_per_run']} calls, "
                        + (f"an estimated ${limits['max_cost_usd_per_run']:.2f} per run and "
                           f"${limits['max_cost_usd_per_day']:.2f} a day (tier \"paid\")" if config['money_enforced']
                           else 'no local monetary budget (free tier; paid-price equivalents are recorded as '
                                'information only)')
                        + f", {limits['request_timeout_seconds']} s per call; one request per call (no SDK retries or "
                        "continuations) and no other model. Nothing is sent or approved by this job.")
            try:
                return ai_mockups.run_generation(self.ledger, self.root, p, provider, config, context.log,
                                                 context.cancelled, operator=p.get('operator'),
                                                 renderer=self.ai_renderer)
            except ai_mockups.RunCancelled:
                raise JobCancelled() from None

        def auto_step(context, p):
            from app import automation
            store = self.automation
            store.update_lead(p['campaign'], p['lead_id'], job_id=context.job_id)
            context.log(f"Automatic campaign {p['campaign']}: step {p['stage']} for contact {p['lead_id'][:8]}.")
            # The stage and epoch the scheduler saw: a job queued before a conversion or re-preparation does nothing.
            result = automation.prepare(_AutoServices(self, context), store, p['campaign'], p['lead_id'], context.log,
                                        expect_stage=p.get('stage'), expect_epoch=p.get('epoch'))
            context.log(f"Outcome: {result.get('status')}" + (f" - {result['reason']}" if result.get('reason') else '')
                        + (f" (next: {result['next']})" if result.get('next') else ''))
            return result

        def auto_send(context, p):
            from app import automation

            def sleep(seconds):
                deadline = time.monotonic() + seconds
                while time.monotonic() < deadline:
                    context.check()
                    time.sleep(min(.5, max(0, deadline - time.monotonic())))

            if not self.enable_sending:
                raise ValueError('dashboard_sending_locked: start the dashboard with --enable-sending to send.')
            self._require_token_margin()
            started = int(time.time())
            try:
                return automation.send_one(_AutoServices(self, context), self.automation, p['campaign'], context.log,
                                           sleep)
            finally:
                self._copy_ledger_log(context, started)

        def auto_mailbox(context, p):
            from app import automation
            from app.gmail_api import GmailAPIError
            try:
                self._require_token_margin()
            except ValueError:
                # The sign-in is renewed first: a short, bounded wait (a new read follows it; nothing was read or sent).
                self.automation.provider_error(GmailAPIError(None, 60), 'mailbox read',
                                               reason='Waiting for the Gmail sign-in to be renewed; trying again in 60 s')
                raise
            # One read of the shared mailbox serves every campaign named (older queued jobs name one campaign).
            return automation.mailbox(_AutoServices(self, context), self.automation, p.get('campaigns') or [p['campaign']],
                                      context.log)

        def create_campaign(context, p):
            from app import campaign_flow
            return campaign_flow.create(self.automation, self.ledger, self.root, self.state_dir,
                                        upload_id=p['upload_id'], name=p['campaign'], operator=p['operator'],
                                        active_countries=self.active_countries, mapping=p.get('mapping'),
                                        delimiter=p.get('delimiter', ','), template_from=p.get('template_from'),
                                        request_key=p.get('request_key'), settings=self.settings(), log=context.log)

        def delete_campaign(context, p):
            from app import campaign_flow
            campaign = p['campaign']
            own = lambda job: job['id'] != context.job_id and (
                (job['params'] or {}).get('campaign') == campaign
                or campaign in ((job['params'] or {}).get('campaigns') or []))

            def active_jobs():
                for job in self.runner.list(200, state='queued'):  # nothing new starts for a campaign being deleted
                    if own(job):
                        self.runner.cancel(job['id'])
                return [j for j in self.runner.list(200, state='running') if own(j)]

            return campaign_flow.run_deletion(self.automation, self.ledger, self.root, self.state_dir, campaign,
                                              active_jobs=active_jobs, log=context.log, check=context.check)

        gmail = lambda p: 'mailbox'
        # One step at a time per contact; different contacts of a campaign may be prepared at the same time.
        auto = lambda p: 'auto:' + p['campaign'] + ':' + p.get('lead_id', '')
        return [Kind('auto_prepare', auto_step, lane='ai', scope=auto, group='auto', restartable=False),
                Kind('auto_capture', auto_step, lane='capture', scope=auto, group='auto', restartable=False),
                Kind('auto_render', auto_step, lane='local', scope=auto, group='auto', restartable=False),
                Kind('auto_finish', auto_step, lane='ledger', scope=auto, group='auto', restartable=False),
                Kind('auto_send', auto_send, lane='gmail', scope=gmail, group='gmail', cancel_running=True,
                     restartable=False),
                Kind('auto_mailbox', auto_mailbox, lane='gmail', scope=gmail, group='gmail', restartable=False),
                Kind('capture_doctor', capture_doctor, lane='capture', scope=lambda p: 'runtime', group='capture'),
                Kind('capture', capture, lane='capture', scope=lambda p: 'runtime', group='capture', cancel_running=True),
                Kind('generate_concept', generate_concept, lane='local', scope=lambda p: 'concept:' + p['spec']['lead_id']),
                Kind('raster', render_mockups, lane='local', scope=lambda p: 'raster:' + p['package_id']),
                # A new run costs money: it is never restarted from the jobs list, only started again from its page.
                Kind('ai_concept', ai_concept, lane='ai', scope=lambda p: 'ai:' + p['lead_id'], cancel_running=True,
                     restartable=False),
                Kind('gmail_signin', gmail_signin, lane='signin', scope=lambda p: 'signin', cancel_running=True),
                Kind('import_csv', import_csv, scope=lambda p: 'upload:' + p['upload_id']),
                # Creating a campaign imports its upload: the same scope as an import of that upload.
                Kind('create_campaign', create_campaign, scope=lambda p: 'upload:' + p['upload_id'], group='import_csv',
                     restartable=False),
                Kind('delete_campaign', delete_campaign, scope=lambda p: 'delete:' + p['campaign'], restartable=False),
                Kind('import_draft', import_draft, scope=lambda p: 'draft:' + mailer._hash(mailer._json(p['draft']))),
                Kind('render_batch', render, scope=lambda p: 'render:' + p['campaign']),
                Kind('approve_batch', approve, scope=lambda p: 'batch:' + p['batch']),
                Kind('hold_batch', hold, scope=lambda p: 'batch:' + p['batch']),
                Kind('poll_inbox', poll, lane='gmail', scope=gmail, group='gmail'),
                Kind('reconcile_attempt', reconcile, lane='gmail', scope=gmail, group='gmail'),
                Kind('send', send, lane='gmail', scope=gmail, group='gmail', cancel_running=True, restartable=False)]

    def _copy_ledger_log(self, context, since):
        """Copy the mailer's own run log (attempt outcomes, pauses) into the job log."""
        from sqlalchemy import select
        from app import schema as s
        try:
            with views.reading(self.ledger) as (conn, _):
                for row in conn.execute(select(s.mailer_log).where(s.mailer_log.c.created_at >= since)
                                        .order_by(s.mailer_log.c.created_at)).mappings():
                    context.log(f"Ledger log: {row['kind']} {row['detail_json']}")
        except (ValueError, OSError):
            context.log('The ledger log could not be read; inspect mail-status.', 'warning')

    # ------------------------------------------------------------ sessions
    def login(self, token):
        now = time.time()
        with self._session_lock:
            self.failed_logins = [t for t in self.failed_logins if now - t < 60]
            if len(self.failed_logins) >= 10:
                raise Refused(429, 'Too many failed sign-in attempts; wait a minute.')
            if not isinstance(token, str) or not hmac.compare_digest(token.encode(), self.login_token.encode()):
                self.failed_logins.append(now)
                raise Refused(401, 'Sign-in link not valid for this dashboard process.',
                              'Use the link printed when the dashboard started.')
            session, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            self.sessions[session] = {'csrf': csrf, 'last': now}
        return session, csrf

    def session(self, cookie):
        if not cookie:
            return None
        now = time.time()
        with self._session_lock:
            value = self.sessions.get(cookie)
            if value is None or now - value['last'] > SESSION_IDLE:
                self.sessions.pop(cookie, None)
                return None
            value['last'] = now
            return value

    @property
    def cookie_name(self):
        return f'outreach_dashboard_{self.port}'

    def origins(self):
        return {f'http://127.0.0.1:{self.port}', f'http://localhost:{self.port}'}

    # ------------------------------------------------------------ serving
    def make_server(self):
        handler = type('Handler', (Handler,), {'dashboard': self})
        self.httpd = ThreadingHTTPServer(('127.0.0.1', self.port), handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.runner.start()
        self.start_scheduler()
        return self.httpd

    # ------------------------------------------------------------ automatic campaigns
    def start_scheduler(self, interval=None):
        """Take the workspace's scheduler lock, recover interrupted automatic steps, then tick every few seconds. A
        tick only submits ordinary jobs. Without the lock (another dashboard process of this workspace holds it) no
        scheduler runs here, so two processes never schedule the same campaign."""
        from app import automation, instance
        if self._scheduler_lock is None:
            lock = instance.scheduler_lock(self.root)
            if not lock.acquire():
                return False
            self._scheduler_lock = lock
        automation.recover(self.automation, {j['id']: j for j in self.runner.list(500)})
        if self._scheduler is not None or self.scheduler_interval == 0:
            return True

        def loop():
            while not self._scheduler_stop.is_set():
                interval = self.scheduler_interval or automation.TICK_SECONDS
                due = self._next_due - time.time() if self._next_due else interval
                self._scheduler_wake.wait(max(.2, min(interval, due)))
                self._scheduler_wake.clear()
                if self._scheduler_stop.is_set():
                    break
                try:
                    self.automation_tick()
                except Exception as exc:  # noqa: BLE001 - the scheduler keeps running; the reason is shown per campaign
                    for campaign in self.automation.campaigns():
                        self.automation.event(campaign, f'Scheduler error: {type(exc).__name__}: {str(exc)[:300]}',
                                              'error')

        self._scheduler = threading.Thread(target=loop, name='automation-scheduler', daemon=True)
        self._scheduler.start()
        return True

    def scheduler_state(self):
        if self._scheduler_lock is None:
            return {'running': False, 'reason': 'Another dashboard process of this workspace runs the scheduler, or '
                                                'it has not started.'}
        return {'running': True, 'thread': self._scheduler is not None, 'pid': os.getpid()}

    def _require_token_margin(self):
        """Refuse automatic Gmail work when the token could expire during it: the transport would fail the request
        and a send would be recorded as uncertain. Nothing is sent and the next tick tries again after a refresh."""
        from app.gmail_access import OPERATION_MARGIN
        if self.gmail_access.configured() and not self.gmail_access.valid_for(OPERATION_MARGIN):
            raise ValueError('gmail_token_expiring: the Gmail access token is not valid long enough; it is renewed '
                             'first (nothing was sent).')
        if not self.gmail_access.configured() and self.api_factory == self._gmail_api:
            token = self.settings()['token_file']
            try:
                expires = json.loads(Path(token).read_bytes()).get('expires_at') if token else None
            except (OSError, ValueError, AttributeError):
                expires = None
            if type(expires) not in (int, float) or expires - time.time() < OPERATION_MARGIN:
                raise ValueError('gmail_token_expiring: the Gmail sign-in expires too soon for automatic work; sign '
                                 'in again or connect persistent access (nothing was sent).')

    def gmail_ready(self, refresh=True):
        """(ready, reason): a usable Gmail token for automatic polling and sending. Persistent access is renewed here
        (never inside a send) when it nears expiry. Otherwise, when the selected short-lived token is about to expire
        and a newer valid token from the sign-in helper exists, that one is selected."""
        from app.gmail_access import OPERATION_MARGIN
        if self.gmail_access.configured():
            if refresh:
                return self.gmail_access.ensure()
            return self.gmail_access.valid_for(OPERATION_MARGIN), None
        if self.api_factory != self._gmail_api:
            return True, None
        tokens = [t for t in flow.token_files(self.root)
                  if t['state'] == 'valid' and t['expires_at'] - 300 > time.time()]
        tokens.sort(key=lambda t: t['expires_at'], reverse=True)
        current = self.settings()['token_file']
        name = Path(current).name if current else None
        if any(t['name'] == name for t in tokens):
            return True, None
        if tokens:
            self.save_settings({'token_file': str(self.root / 'output' / 'credentials' / tokens[0]['name'])})
            for campaign in self.automation.campaigns():
                self.automation.event(campaign, f'Using the newer Gmail sign-in {tokens[0]["name"]}.')
            return True, None
        return False, ('Gmail sign-in needed: the token is missing or expires within 5 minutes '
                       '(Automatic campaigns: Sign in to Gmail).')

    def gmail_display(self):
        """(connected, reason) as the pages show the Gmail connection. With persistent access the connection is what
        counts: its short-lived token is renewed right before any Gmail work (gmail_ready, never inside a send), so a
        token that lapsed while every campaign was paused is not a connection problem. Display only; the scheduler and
        every Gmail job still check gmail_ready themselves."""
        if self.gmail_access.configured():
            state = self.gmail_access.status()
            if state.get('state') == 'reconnect_required':
                return False, 'Gmail must be reconnected: ' + (state.get('reason') or 'the access is no longer valid') + '.'
            return True, None
        return self.gmail_ready(refresh=False)

    def ai_ready(self):
        """(ready, problem) of AI generation as the generation service checks it: the stand-in provider of a demo or
        test is ready; otherwise the configuration, the SDK and the key (ai_provider.status). Never returns the key."""
        from app import ai_provider
        if self.ai_provider_factory is not None:
            return True, ''
        state = ai_provider.status(self.root)
        return state['ready'], ' '.join(state['problems'])

    def automation_tick(self, now=None):
        """Submit the jobs each running automatic campaign needs now. Idempotency keys and job scopes prevent
        duplicates (a tick that races another one gets the existing job back)."""
        from app import automation
        from app.dashboard_jobs import JobRefused
        now = now or time.time()
        if self._scheduler_lock is None:
            return []  # only the process holding the workspace's scheduler lock schedules
        for tomb in self.automation.tombstones(('deleting',)):
            # A deletion interrupted by a restart, or waiting for a running step, continues (at most once a minute).
            try:
                self.runner.submit('delete_campaign', {'campaign': tomb['campaign']}, operator='automation',
                                   idempotency_key='delete-resume-' + automation.sha(
                                       f'{tomb["campaign"]}|{tomb["requested_at"]}|{now // 60:.0f}')[:40])
            except JobRefused:
                pass  # its deletion job is queued or running
        for campaign in self.automation.campaigns():
            # A configuration or local-limit wait whose condition is gone ends now, not at its recorded deadline;
            # paused campaigns stay paused and the provider cooldown and renderer wait are untouched.
            run = self.automation.run(campaign) or {}
            if run.get('waiting') and (run.get('waiting_kind') or automation.legacy_wait_kind(run)) in ('config', 'limit',
                                                                                                         'template'):
                try:
                    automation.refresh_waits(self.automation, self.root, campaign, self.ai_ready, now)
                except (OSError, ValueError) as exc:
                    self.automation.event(campaign, f'Wait re-evaluation failed: {str(exc)[:300]}', 'warning')
        running = [c for c in self.automation.campaigns() if (self.automation.run(c) or {}).get('state') == 'running']
        if not running:
            self._next_due = None
            return []
        jobs = {j['id']: j for j in self.runner.list(500)}
        ready, reason = self.gmail_ready()
        mailbox = self.mailbox_state()
        submitted, readers, read_key, due = [], [], None, []
        for campaign in running:
            run = self.automation.run(campaign)
            if not ready and reason != run.get('waiting'):
                # A missing Gmail connection replaces an earlier mailbox problem; reconnecting then reads again.
                self.automation.set_run(campaign, waiting=reason, **(
                    {'waiting_kind': None} if run.get('waiting_kind') == automation.MAILBOX_KIND else {}))
            for kind, params, key in automation.plan(self.automation, campaign, now, jobs, self.enable_sending, ready,
                                                     mailbox):
                if kind == 'auto_mailbox':  # one read of the shared mailbox for every campaign that wants one
                    readers.append(campaign)
                    read_key = read_key or key
                    continue
                try:
                    job = self.runner.submit(kind, params, idempotency_key=key, operator='automation')
                except JobRefused:
                    continue
                if params.get('lead_id'):
                    self.automation.update_lead(campaign, params['lead_id'], job_id=job['id'])
                submitted.append(job)
            next_send = (self.automation.run(campaign) or {}).get('next_send_at')
            if next_send:
                due.append(next_send)
                lead = automation.presend_lead(mailbox)  # wake for the mailbox read that precedes the send slot
                if lead and next_send - lead > now:
                    due.append(next_send - lead)
        if readers:
            try:
                submitted.append(self.runner.submit('auto_mailbox', {'campaigns': sorted(set(running))},
                                                    idempotency_key=read_key, operator='automation'))
            except JobRefused:
                pass  # a send or read of the same mailbox is running; the read follows on a later tick
        self._next_due = min(due) if due else None
        return submitted

    def mailbox_state(self):
        """The shared mailbox as the scheduler needs it (read only): pacing in force and when it next allows a send,
        the latest read of the mailbox by anyone, whether the mailer is paused, and any provider backoff."""
        try:
            state = mailer.pacing(self.ledger)
        except (ValueError, OSError) as exc:
            return {'error': str(exc)[:300], 'paused': True}
        backoff = self.automation.mailbox_state()
        return {**state, 'backoff_until': backoff['backoff_until'], 'backoff_reason': backoff['reason'],
                'backoff_failures': backoff['failures'] or 0}

    def automation_view(self):
        from app import ai_mockups, automation, mailer
        ready, reason = self.gmail_ready(refresh=False)
        try:
            # Mailbox-wide state only: verifying every prepared message here (mailer.status) on each 5-second
            # refresh competed with the sender for the ledger and the interpreter.
            state = mailer.mailbox_status(self.ledger)
            mailer_state = {'paused': state.get('paused'), 'blockers': state.get('global_blockers'),
                            'limits': state.get('limits'), 'quota': state.get('quota')}
        except (ValueError, OSError) as exc:
            mailer_state = {'error': str(exc)[:300]}
        campaigns = [automation.status(self.automation, c) for c in self.automation.campaigns()]
        pacing = self.mailbox_state()
        for item in campaigns:  # every skip with its classification (recoverable ones can be requeued)
            try:
                item['skips'] = automation.skip_report(self.automation, self.ledger, item['campaign'])
            except (ValueError, OSError) as exc:
                item['skips'] = [{'error': str(exc)[:300]}]
        for item in campaigns:  # what this campaign's preparation mode needs (template email-only: no AI or renderer)
            if item['mode'] == 'template_email':
                item['readiness'] = automation.readiness(self.automation, self.root, None, item['mode'], item['campaign'])
        for item in campaigns:  # when the next message may go, and which limit decides it
            if item['policy'] and any(x['status'] == 'ready' for x in item['leads']):
                item['send_schedule'] = automation.send_schedule(self.automation, item['campaign'], item['policy'],
                                                                 pacing)
        from app import recommendations
        with views.reading(self.ledger) as (conn, _):
            known = recommendations.history(conn)
        wanted = {lead['lead_id'] for c in campaigns for lead in c['leads']}
        return {'campaigns': campaigns,
                'recommendations': {k: {x: v[x] for x in ('suggested_packages', 'mockup_type')}
                                    for k, v in known.items() if k in wanted},
                'readiness': {'sending_unlocked': self.enable_sending, 'gmail_ready': ready, 'gmail_reason': reason,
                              'gmail_access': self.gmail_access.status(), 'scheduler': self.scheduler_state(),
                              'ai': (flow.ai_status(self.root) if self.ai_provider_factory is None else
                                     {'ready': True, 'problems': [], 'note': 'stand-in provider (demo or test)'}),
                              'request_cap': ai_mockups.request_cap(self.root),
                              # Shared AI provider cooldown after temporary failures (503, unreachable, timeout):
                              # model steps of every campaign wait until backoff_until; no contact is skipped for it.
                              'ai_provider': self.automation.ai_state(),
                              # The isolated mockup renderer (cached readiness with the identity probe) and the
                              # shared renderer wait; the local daily AI limits with unrounded accounting.
                              'renderer': self._renderer_readiness(),
                              'renderer_wait': self.automation.renderer_state(),
                              'ai_limits': automation.daily_limits(self.root),
                              'mailer': mailer_state, 'pacing': pacing},
                'send_wait': automation.SEND_WAIT,
                'modes': automation.MODES, 'not_required': list(automation.NOT_REQUIRED),
                'limits': {k: {'min': v[0], 'max': v[1], 'default': v[2]} for k, v in automation.LIMITS.items()},
                'fonts': [{'id': f['id'], 'family': f['family']} for f in flow.fonts()]}

    RENDERER_MAX_AGE = 60

    def _renderer_readiness(self):
        """The mockup renderer's readiness as the Automatic campaigns page shows it (never raises). The page never waits
        for Docker: the probe (docker version, image identity, a no-render container start) can take seconds, so it runs
        in a background thread; the last result is returned at once, one older than a minute is refreshed behind it, and
        only the very first request waits a moment for it. Display only: every mockup render checks the renderer
        itself."""
        with self._renderer_lock:
            known = self._renderer_state
            if (known is None or time.monotonic() - known[0] >= self.RENDERER_MAX_AGE) and (
                    self._renderer_probe is None or not self._renderer_probe.is_alive()):
                self._renderer_probe = threading.Thread(target=self._probe_renderer, name='renderer-probe', daemon=True)
                self._renderer_probe.start()
            probe = self._renderer_probe
        if known is None:
            probe.join(1.5)
            known = self._renderer_state
        if known is None:
            return {'available': False, 'state': 'checking',
                    'reason': 'Checking the mockup renderer (Docker) in the background; this page refreshes by itself.'}
        return {k: known[1][k] for k in ('available', 'state', 'reason', 'action', 'image', 'engine', 'detail', 'probed')
                if k in known[1]}

    def _probe_renderer(self):
        from app import mockup_render
        try:
            state = mockup_render.renderer_status(self.ai_renderer, max_age=0)
        except Exception as exc:  # noqa: BLE001 - a diagnostic never fails the page
            state = {'available': False, 'state': 'unknown', 'reason': f'{type(exc).__name__}: {str(exc)[:300]}'}
        self._renderer_state = (time.monotonic(), state)

    def link(self):
        return f'http://127.0.0.1:{self.port}/login#token={self.login_token}'

    def serve(self, open_browser=False, background=False):
        """Run until stopped. One process per workspace: a second start is refused. background=True (the launcher)
        records the instance outside the project folder and stops gracefully when the launcher asks."""
        from app import instance
        lock = instance.scheduler_lock(self.root)
        if not lock.acquire():
            raise ValueError('dashboard_already_running: a dashboard for this workspace is already running (see the '
                             'launcher Status); a second one would run a second scheduler.')
        self._scheduler_lock = lock
        self.make_server()
        if background:
            folder = instance.write_instance(self.root, {'pid': os.getpid(), 'port': self.port,
                                                         'url': f'http://127.0.0.1:{self.port}', 'login': self.link(),
                                                         'enable_sending': self.enable_sending,
                                                         'ledger': str(self.ledger)})

            def watch():
                while not self._scheduler_stop.wait(1):
                    if instance.stop_requested(self.root):
                        self.graceful_stop()
                        return

            threading.Thread(target=watch, name='launcher-stop-watch', daemon=True).start()
            print(f'Background dashboard for {self.ledger} on http://127.0.0.1:{self.port} (instance record in '
                  f'{folder}).', flush=True)
        else:
            print(f'Dashboard for {self.ledger} on http://127.0.0.1:{self.port}', flush=True)
            print('Sign in with this private link (valid while this process runs):', flush=True)
            print('  ' + self.link(), flush=True)
        print('Sending is ' + ('UNLOCKED for explicit send runs (every mailer gate still applies).'
                               if self.enable_sending else 'locked (start with --enable-sending to allow send runs).'),
              flush=True)
        if not self.static_dir.joinpath('index.html').is_file():
            print('The browser bundle is missing: run "npm ci" and "npm run build" in dashboard/.', flush=True)
        if open_browser:
            webbrowser.open(self.link())
        try:
            self.httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown()
            if background:
                instance.clear_instance(self.root, os.getpid())

    def graceful_stop(self, timeout=150):
        """Stop scheduling, end a send at its pacing wait (never mid-submission), let running jobs finish, then stop
        the server. Campaign states, pauses and progress stay as they are."""
        self._scheduler_stop.set()
        self._scheduler_wake.set()
        for job in self.runner.list(200, state='queued'):
            if job['kind'].startswith('auto_'):
                self.runner.cancel(job['id'])
        for job in self.runner.list(200, state='running'):
            if job['kind'] == 'auto_send':
                self.runner.cancel(job['id'])
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and self.runner.list(50, state='running'):
            time.sleep(.5)
        threading.Thread(target=self.httpd.shutdown, daemon=True).start()

    def shutdown(self):
        self._scheduler_stop.set()
        self._scheduler_wake.set()
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
        self.runner.stop()
        if self._scheduler_lock is not None:
            self._scheduler_lock.release()
            self._scheduler_lock = None

    # ------------------------------------------------------------ API
    def route(self, method, path, query, body, raw):
        parts = [unquote(p) for p in path.strip('/').split('/')[1:]]  # drop "api"
        ledger = self.ledger
        match parts:
            case ['overview'] if method == 'GET':
                return {**self.shared.get('overview', lambda: views.overview(ledger)), 'session': self.settings_view()}
            case ['automation'] if method == 'GET':
                return self.shared.get('automation', self.automation_view)
            case ['automation'] if method == 'POST':
                from app import automation
                return automation.save_policy(self.automation, ledger, self.root, body, self.active_countries)
            case ['automation', campaign, 'start'] if method == 'POST':
                from app import automation
                if body.get('resume_mailer') not in (None, True, False):
                    raise Refused(400, 'resume_mailer is yes or no.')
                result = automation.start(self.automation, ledger, campaign, self._operator(body),
                                          bool(body.get('resume_mailer')))
                self._scheduler_wake.set()  # preparation starts now, not at the next tick
                return result
            # ---- the everyday workflow: CSV uploads -> campaigns -> signature (app/campaign_flow.py)
            case ['uploads', upload_id, 'preview'] if method == 'POST':
                from app import campaign_flow
                return campaign_flow.preview(ledger, campaign_flow.upload_path(self.state_dir, upload_id),
                                             mapping=self._mapping(body), delimiter=self._delimiter(body),
                                             active_countries=self.active_countries)
            case ['mail-campaigns'] if method == 'GET':
                return self.shared.get('mail-campaigns', self.mail_campaigns)
            case ['mail-campaigns'] if method == 'POST':
                return self.create_mail_campaign(body)
            case ['mail-campaigns', campaign] if method == 'GET':
                from app import campaign_flow
                ready, reason = self.gmail_display()
                mailbox = self.mailbox_state()
                page = campaign_flow.detail(self.automation, ledger, self.root, campaign, mailbox,
                                            self.enable_sending, ready, self.settings())
                page['connection'] = {'sending_unlocked': self.enable_sending, 'gmail': {'ready': ready, 'reason': reason}}
                if mailbox.get('paused'):  # the reason the whole mailbox is paused (only read when it is)
                    try:
                        page['mailbox'] = {'paused': True,
                                           'blockers': mailer.mailbox_status(ledger).get('global_blockers') or []}
                    except (ValueError, OSError) as exc:
                        page['mailbox'] = {'paused': True, 'blockers': [str(exc)[:300]]}
                return page
            case ['mail-campaigns', campaign, 'recipients'] if method == 'GET':
                from app import campaign_flow
                return campaign_flow.recipients(self.automation, ledger, campaign)
            case ['mail-campaigns', campaign, 'email'] if method == 'POST':
                from app import campaign_flow, email_templates
                try:
                    return campaign_flow.save_email(self.automation, ledger, self.root, campaign,
                                                    {k: body.get(k) for k in ('subject', 'body', 'variants', 'note')},
                                                    self._operator(body), self.active_countries, self.settings())
                except email_templates.TemplateInvalid as exc:
                    raise Refused(400, f'The email text cannot be used yet: {exc}') from None
            case ['mail-campaigns', campaign, 'preview'] if method == 'POST':
                from app import automation, campaign_flow, email_templates
                draft = body.get('template')
                if not isinstance(draft, dict):
                    raise Refused(400, 'template is an object with subject, body and variants.')
                source = self.automation.source(campaign)
                ids = None if self.automation.policy(campaign) else (source or {}).get('lead_ids')
                try:
                    return automation.preview_template(self.automation, ledger, campaign, body=draft, lead_ids=ids,
                                                       limit=6)
                except email_templates.TemplateInvalid as exc:
                    raise Refused(400, f'The email text cannot be used yet: {exc}') from None
            case ['mail-campaigns', campaign, 'deletion'] if method == 'GET':
                from app import campaign_flow
                return campaign_flow.deletion_plan(self.automation, ledger, self.root, campaign)
            case ['mail-campaigns', campaign, 'delete'] if method == 'POST':
                return self.delete_mail_campaign(campaign, body)
            case ['mail-campaigns', campaign, 'keep'] if method == 'POST':
                from app import campaign_flow
                campaign_flow.cancel_deletion(self.automation, campaign)
                return {'campaign': campaign, 'kept': True}
            case ['mail-campaigns', campaign, 'check-sends'] if method == 'POST':
                return self.check_uncertain(campaign, body)
            case ['mail-campaigns', campaign, 'check-mailbox'] if method == 'POST':
                # After the operator corrected a mailbox problem: the next tick schedules a new read (progress kept).
                from app import automation
                released = automation.check_mailbox(self.automation, self._operator(body))
                self._scheduler_wake.set()
                return {'campaign': campaign, 'released': released}
            case ['signature'] if method == 'GET':
                from app import campaign_flow
                return campaign_flow.signature_view(self.root, self.automation, self.settings())
            case ['signature'] if method == 'POST':
                return self.save_signature(body)
            case ['settings', 'overview'] if method == 'GET':
                return self.settings_overview()
            case ['mailer', 'pacing'] if method == 'GET':
                return self.mailbox_state()
            case ['mailer', 'pacing'] if method == 'POST':
                # Mailbox-wide pacing for every campaign; a send approval made under the old values is renewed.
                if body.get('confirm') is not True:
                    raise Refused(400, 'Confirm the change: approvals of unsent messages must be renewed after it.')
                values = body.get('values')
                if not isinstance(values, dict):
                    raise Refused(400, 'values is an object of pacing settings.')
                result = mailer.set_limits(ledger, values, self._operator(body),
                                           _text(body.get('reason'), 'Reason', 1000))
                if result.get('changed'):
                    from app import automation
                    for name in self.automation.campaigns():
                        automation.reauthorize_stale(ledger, self.automation, name)
                return result
            case ['automation', campaign, 'requeue'] if method == 'POST':
                from app import automation
                if body.get('execute') not in (True, False):
                    raise Refused(400, 'execute is yes or no.')
                kinds = body.get('kinds')
                if kinds is not None and (not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds)):
                    raise Refused(400, 'kinds is a list of skip kinds.')
                return automation.requeue_skipped(self.automation, ledger, campaign, self._operator(body),
                                                  self.active_countries, kinds=kinds, execute=body['execute'],
                                                  renderer=self.ai_renderer)
            case ['automation', campaign, 'templates'] if method == 'GET':
                from app import automation, email_templates
                me = identity.load()
                return {'campaign': campaign, 'versions': self.automation.templates(campaign),
                        'active': ((self.automation.policy(campaign) or {}).get('template') or {}).get('version'),
                        'starter': email_templates.generic_starter(me), 'syntax': email_templates.describe()}
            case ['automation', campaign, 'templates'] if method == 'POST':
                from app import automation, email_templates
                try:
                    return automation.save_template(self.automation, campaign, body, body.get('operator'),
                                                    body.get('note'))
                except email_templates.TemplateInvalid as exc:
                    raise Refused(400, f'Template not saved: {exc}') from None
            case ['automation', campaign, 'templates', 'preview'] if method == 'POST':
                from app import automation, email_templates
                draft = body.get('template')
                version = body.get('version')
                if draft is not None and not isinstance(draft, dict):
                    raise Refused(400, 'template is an object with subject, body and variants.')
                if version is not None and type(version) is not int:
                    raise Refused(400, 'version is a whole number.')
                limit = body.get('limit', 8)
                if type(limit) is not int or not 1 <= limit <= 20:
                    raise Refused(400, 'limit is a whole number from 1 to 20.')
                chosen = body.get('lead_ids')  # a campaign without a policy yet: the contacts to preview
                if chosen is not None and (not isinstance(chosen, list) or len(chosen) > automation.MAX_LEADS
                                           or not all(isinstance(x, str) for x in chosen)):
                    raise Refused(400, 'lead_ids is a list of contact ids.')
                try:
                    return automation.preview_template(self.automation, ledger, campaign, version=version, body=draft,
                                                       lead_ids=chosen, limit=limit)
                except email_templates.TemplateInvalid as exc:
                    raise Refused(400, f'Template cannot be used: {exc}') from None
            case ['automation', campaign, 'activate'] if method == 'POST':
                from app import automation
                mode_name = body.get('mode')
                if mode_name not in automation.MODES:
                    raise Refused(400, 'mode is template_email or ai_mockups.')
                version = body.get('template_version')
                if version is not None and type(version) is not int:
                    raise Refused(400, 'template_version is a whole number.')
                limits = body.get('limits')
                if limits is not None and (not isinstance(limits, dict) or not set(limits) <= set(automation.LIMITS)):
                    raise Refused(400, 'limits names campaign limits only.')
                return automation.activate(self.automation, ledger, self.root, campaign, self._operator(body),
                                           mode_name=mode_name, active_countries=self.active_countries,
                                           template_version=version, sender=body.get('sender') or None, limits=limits,
                                           confirm=body.get('confirm_campaign'),
                                           offer=_optional(body.get('offer'), 'What to propose', 2000))
            case ['automation', campaign, 'convert'] if method == 'POST':
                from app import automation
                if body.get('execute') not in (True, False):
                    raise Refused(400, 'execute is yes or no.')
                if body['execute']:
                    return automation.convert(self.automation, ledger, campaign, self._operator(body),
                                              self.active_countries, execute=True)
                return automation.conversion_plan(self.automation, ledger, campaign, self.active_countries)
            case ['automation', campaign, 'pause'] if method == 'POST':
                return self.pause_campaign(campaign, body)
            case ['campaigns'] if method == 'GET':
                return {'campaigns': self.shared.get('campaigns', lambda: views.campaigns(ledger))}
            case ['campaigns'] if method == 'POST':
                return self.register_campaign(body)
            case ['campaigns', name] if method == 'GET':
                return views.campaign(ledger, _text(name, 'Campaign', 255))
            case ['campaigns', name, 'dry-run'] if method == 'POST':
                return views.dry_run(ledger, _text(name, 'Campaign', 255), self._limit(body))
            case ['campaigns', name, 'send'] if method == 'POST':
                return self.start_send(_text(name, 'Campaign', 255), body)
            case ['outbox'] if method == 'GET':
                return self.shared.get('outbox', lambda: views.outbox(ledger))
            case ['outbox', identity_] if method == 'GET':
                return views.message(ledger, identity_)
            case ['leads'] if method == 'GET':
                return self.shared.get('leads', lambda: views.leads(ledger))
            case ['suppressions'] if method == 'POST':
                return mailer.suppress(ledger, _text(body.get('target'), 'Address or domain', 320),
                                       _text(body.get('reason'), 'Reason'), _text(body.get('operator'), 'Operator', 255),
                                       body.get('scope', 'email'))
            case ['uploads'] if method == 'PUT':
                return self.store_upload(query, raw)
            case ['imports'] if method == 'POST':
                return self.start_import(body)
            case ['evidence'] if method == 'GET':
                listed = views.captures(ledger)
                for row in listed['captures']:
                    row['explanation'] = flow.CAPTURE_STATUS.get(row['status'])
                return listed
            case ['evidence', capture_id] if method == 'GET':
                return views.capture(ledger, capture_id)
            case ['inbox'] if method == 'GET':
                return views.events(ledger)
            case ['inbox', 'sync'] if method == 'POST':
                self._confirmed(body, 'Sync reads the Gmail mailbox')
                return self._submit('poll_inbox', {}, body)
            case ['inbox', 'review'] if method == 'POST':
                return mailer.review_event(ledger, _text(body.get('event_id'), 'Event', 64),
                                           _text(body.get('recipient'), 'Recipient', 320),
                                           _text(body.get('reviewer'), 'Reviewer', 255), _text(body.get('notes'), 'Notes'))
            case ['packages'] if method == 'GET':
                return views.packages(ledger)
            case ['drafts'] if method == 'POST':
                return self.start_draft(body)
            case ['batches'] if method == 'GET':
                return {'batches': views.batches(ledger)}
            case ['batches'] if method == 'POST':
                return self.start_render(body)
            case ['batches', name, 'review'] if method == 'GET':
                return views.batch_review(ledger, name)
            case ['batches', name, 'approve'] if method == 'POST':
                return self.start_approve(name, body)
            case ['batches', name, 'hold'] if method == 'POST':
                return self.start_hold(name, body)
            case ['mailer', 'pause'] if method == 'POST':
                return mailer.pause(ledger, _text(body.get('reason'), 'Reason', 1000), _text(body.get('operator'), 'Operator', 255))
            case ['mailer', 'resume'] if method == 'POST':
                self._confirmed(body, 'Resuming allows later explicit send runs')
                return mailer.resume(ledger, _text(body.get('operator'), 'Operator', 255), _text(body.get('notes'), 'Notes', 1000))
            case ['attempts', attempt_id, 'reconcile'] if method == 'POST':
                if not views.UUID.fullmatch(attempt_id):
                    raise Refused(400, 'Attempt identifier is not valid.')
                self._confirmed(body, 'Reconciliation reads the Gmail mailbox')
                return self._submit('reconcile_attempt', {'attempt_id': attempt_id,
                                                          'operator': _text(body.get('operator'), 'Operator', 255),
                                                          'notes': _text(body.get('notes'), 'Notes')}, body)
            case ['campaigns', name, 'workflow'] if method == 'GET':
                return flow.campaign_workflow(ledger, _text(name, 'Campaign', 255), self)
            case ['leads', lead_id, 'evidence'] if method == 'GET':
                return flow.lead_evidence(ledger, lead_id)
            case ['leads', lead_id, 'eligibility'] if method == 'POST':
                return self.record_eligibility(lead_id, body)
            # ---- setup and recovery
            case ['setup'] if method == 'GET':
                return flow.setup_status(ledger, self.root, self.settings_view(), probe_capture=self.probe_capture,
                                         oauth=self.settings())
            case ['setup', 'token'] if method == 'POST':
                path = flow.token_path(self.root, body.get('name'))
                return self.save_settings({'token_file': str(path)})
            case ['setup', 'signin'] if method == 'POST':
                self._confirmed(body, 'Sign-in opens Google consent in your browser')
                if body.get('offline') not in (None, True, False):
                    raise Refused(400, 'offline is yes or no.')
                return self._submit('gmail_signin', {'offline': True} if body.get('offline') else {}, body)
            case ['gmail', 'access'] if method == 'GET':
                return self.gmail_access.status()
            case ['gmail', 'access', 'disconnect'] if method == 'POST':
                self._confirmed(body, 'Disconnecting removes the stored Gmail refresh credential')
                self.gmail_access.disconnect()
                return self.gmail_access.status()
            # ---- website capture
            case ['capture', 'status'] if method == 'GET':
                return flow.capture_status() if self.probe_capture else {'docker': False, 'probe': 'disabled'}
            case ['capture', 'check'] if method == 'POST':
                return self._submit('capture_doctor', {}, body)
            case ['captures'] if method == 'POST':
                return self.start_capture(body)
            # ---- concepts, mockups, pictures
            case ['concepts'] if method == 'POST':
                return self.start_concept(body)
            case ['mockups'] if method == 'GET':
                return {'mockups': flow.mockups(self.root)}
            case ['mockups'] if method == 'PUT':
                return flow.store_mockup(self.root, (query.get('filename') or ['mockup'])[0], raw)
            case ['packages', package_id] if method == 'GET':
                if not views.UUID.fullmatch(package_id):
                    raise Refused(400, 'Package identifier is not valid.')
                return flow.packages_for(self.root, package_id)
            case ['packages', package_id, 'pictures'] if method == 'POST':
                return self.start_raster(package_id, body)
            case ['bundles'] if method == 'GET':
                return {'bundles': flow.bundles(self.root), 'fonts': flow.renderer_status()['fonts']}
            case ['drafts', 'compose'] if method == 'POST':
                return self.compose(body)
            # ---- AI concepts (generation never sends; approval only makes a concept selectable in the composer)
            case ['ai', 'status'] if method == 'GET':
                return self.ai_status()
            case ['ai', 'assets'] if method == 'GET':
                from app import ai_html
                lead_id = (query.get('lead_id') or [None])[0]
                if lead_id is not None and not views.UUID.fullmatch(lead_id):
                    raise Refused(400, 'Choose a contact.')
                found = ai_html.list_assets(self.root, lead_id, (query.get('q') or [''])[0][:120],
                                            (query.get('other') or ['0'])[0] == '1')
                offset = max(0, int((query.get('offset') or ['0'])[0]))
                limit = max(1, min(48, int((query.get('limit') or ['12'])[0])))
                return {'assets': found[offset:offset + limit], 'total': len(found), 'offset': offset, 'limit': limit,
                        'max_embedded': ai_html.MAX_ASSETS, 'max_reference': ai_html.MAX_REFERENCE_ASSETS}
            case ['ai', 'assets'] if method == 'PUT':
                from app import ai_html
                lead_id = (query.get('lead_id') or [None])[0]
                if lead_id is not None and not views.UUID.fullmatch(lead_id):
                    raise Refused(400, 'Choose a contact.')
                return ai_html.add_asset(self.root, raw, (query.get('label') or [''])[0], (query.get('source') or [''])[0],
                                         (query.get('private') or ['1'])[0] != '0', lead_id)
            case ['ai', 'identity'] if method == 'POST':
                return self.save_ai_identity(body)
            case ['ai', 'briefs'] if method == 'POST':
                return self.save_brief(None, None, body)
            case ['ai', 'concepts', generation, revision, 'brief'] if method == 'POST':
                return self.save_brief(generation, revision, body)
            case ['ai', 'concepts'] if method == 'GET':
                from app import ai_mockups
                lead = (query.get('lead_id') or [None])[0]
                return {'concepts': ai_mockups.generations(self.root, lead), 'status': flow.ai_status(self.root)}
            case ['ai', 'concepts'] if method == 'POST':
                return self.start_ai_concept(body)
            case ['ai', 'approved'] if method == 'GET':
                from app import ai_mockups
                return {'approved': ai_mockups.approved_concepts(self.root, ledger, (query.get('lead_id') or [None])[0])}
            case ['ai', 'concepts', generation, revision] if method == 'GET':
                return self.ai_revision(generation, revision)
            case ['ai', 'concepts', generation, revision, 'approval'] if method == 'POST':
                from app import ai_mockups
                action = body.get('action')
                if action not in {'approve', 'revoke'}:
                    raise Refused(400, 'Choose approve or revoke.')
                acknowledged = body.get('acknowledged_visual_notes')
                if acknowledged is not None and not (isinstance(acknowledged, str) and len(acknowledged) == 64):
                    raise Refused(400, 'The visual-notes acknowledgment is not valid; reload the revision.')
                return ai_mockups.record_approval(self.root, ledger, generation, self._revision(revision), action,
                                                  _text(body.get('operator'), 'Operator', 120),
                                                  _optional(body.get('note'), 'Note', 1000), body.get('manifest_sha256'),
                                                  acknowledged)
            case ['ai', 'concepts', generation, revision, 'email'] if method == 'POST':
                from app import ai_mockups
                chosen = body.get('email_revision')
                if chosen is not None and type(chosen) is not int:
                    raise Refused(400, 'The email draft revision is not valid.')
                return ai_mockups.email_mockups(self.root, ledger, generation, self._revision(revision), chosen)
            # ---- senders
            case ['senders'] if method == 'GET':
                return self.senders()
            case ['senders'] if method == 'POST':
                return flow.create_sender(self.root, self._sender_values(body))
            case ['senders', 'preview'] if method == 'POST':
                config = flow.sender_config(self.root, self._sender_values(body))
                return {'config': config, 'preview': flow.sender_preview(self.root, config)}
            case ['signatures'] if method == 'GET':
                return {'signatures': flow.signatures(self.root)}
            case ['signatures'] if method == 'PUT':
                return flow.store_signature(self.root, (query.get('filename') or ['signature'])[0], raw)
            case ['jobs'] if method == 'GET':
                jobs = self.runner.list(int(query.get('limit', ['100'])[0]), query.get('state', [None])[0],
                                        query.get('kind', [None])[0])
                return {'jobs': [{**j, 'recovery': flow.job_recovery(j)} for j in jobs]}
            case ['jobs', job_id] if method == 'GET':
                job = self.runner.get(job_id)
                return {**job, 'recovery': flow.job_recovery(job),
                        'logs': self.runner.logs(job_id, int(query.get('after', ['0'])[0]))}
            case ['jobs', job_id, 'cancel'] if method == 'POST':
                return self.runner.cancel(job_id)
            case ['jobs', job_id, 'retry'] if method == 'POST':
                return self.runner.retry(job_id, idempotency_key=body.get('idempotency_key'),
                                         operator=self.settings()['operator'])
            case ['config'] if method == 'GET':
                return views.configuration(ledger, self.settings_view())
            case ['config', 'business'] if method == 'PUT':
                return self.save_business(body)
            case ['config', 'dashboard'] if method == 'PUT':
                return self.save_settings(body)
        raise Refused(404, 'Unknown dashboard API endpoint.')

    @staticmethod
    def _confirmed(body, action):
        if body.get('confirm') is not True:
            raise Refused(400, f'{action}; confirm it explicitly.')

    @staticmethod
    def _limit(body):
        limit = body.get('limit', 1)
        if type(limit) is not int or not 1 <= limit <= 500:
            raise Refused(400, 'The send limit must be a whole number from 1 to 500.')
        return limit

    def _submit(self, kind, params, body):
        return self.runner.submit(kind, params, idempotency_key=body.get('idempotency_key'),
                                  operator=body.get('operator') or self.settings()['operator'])

    # ------------------------------------------------------------ the everyday workflow (app/campaign_flow.py)
    def _operator(self, body):
        """The name recorded with a campaign action: the request's, else the one saved under Settings."""
        value = body.get('operator') or self.settings()['operator']
        if not isinstance(value, str) or not 2 <= len(value.strip()) <= 120:
            raise Refused(400, 'Enter your name once under Settings; it is recorded with campaign actions.')
        return value.strip()

    @staticmethod
    def _mapping(body):
        mapping = body.get('mapping') or None
        if mapping is not None and (not isinstance(mapping, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in mapping.items())):
            raise Refused(400, 'The column choices must name a field for each chosen column.')
        return mapping

    @staticmethod
    def _delimiter(body):
        delimiter = body.get('delimiter', ',')
        if delimiter not in (',', ';', '\t', '|'):
            raise Refused(400, 'The separator is a comma, semicolon, tab or vertical bar.')
        return delimiter

    def _campaign_jobs(self, campaign, states=('queued',)):
        found = []
        for job in self.runner.list(200):
            params = job['params'] or {}
            if job['state'] in states and job['kind'] != 'delete_campaign' and (
                    params.get('campaign') == campaign or campaign in (params.get('campaigns') or [])):
                found.append(job)
        return found

    def pause_campaign(self, campaign, body):
        from app import automation
        result = automation.pause(self.automation, campaign, self._operator(body),
                                  _optional(body.get('reason'), 'Reason', 500))
        for job in self.runner.list(200):  # queued steps of this campaign do not start after a pause
            if job['kind'].startswith('auto_') and job['params'].get('campaign') == campaign and (
                    job['state'] == 'queued' or (job['state'] == 'running' and job['kind'] == 'auto_send')):
                self.runner.cancel(job['id'])  # a send stops at its pacing wait, never mid-submission
        return result

    def mail_campaigns(self):
        """The campaign list (recorded state only: summaries never verify messages; every send verifies its own)."""
        from app import campaign_flow
        ready, reason = self.gmail_display()
        mailbox = self.mailbox_state()
        access = self.gmail_access.status()
        return {'campaigns': campaign_flow.campaign_list(self.automation, mailbox, self.enable_sending, ready),
                'template_choices': campaign_flow.template_choices(self.automation),
                'sending_unlocked': self.enable_sending,
                'gmail': {'ready': ready, 'reason': reason, 'reconnect': access.get('state') == 'reconnect_required'},
                'mailer_paused': bool(mailbox.get('paused'))}

    def create_mail_campaign(self, body):
        from app import campaign_flow
        upload_id = body.get('upload_id')
        campaign_flow.upload_path(self.state_dir, upload_id)
        name = campaign_flow._name(body.get('campaign'))
        template_from = _optional(body.get('template_from'), 'Email to start from', 255)
        key = body.get('idempotency_key')
        if not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{32}', key):
            raise Refused(400, 'Reload the page and press Create campaign again.')
        existing = self.runner.find(key, 'create_campaign')
        if existing is not None:  # a repeated click: the job of the first click
            return existing
        return self.runner.submit('create_campaign', {
            'upload_id': upload_id, 'campaign': name, 'operator': self._operator(body),
            'mapping': self._mapping(body), 'delimiter': self._delimiter(body), 'template_from': template_from,
            'request_key': key}, idempotency_key=key, operator=self._operator(body))

    def delete_mail_campaign(self, campaign, body):
        from app import campaign_flow
        if body.get('confirm') != campaign:
            raise Refused(400, 'Confirm the deletion of this campaign by its name.')
        operator = self._operator(body)
        tomb = campaign_flow.request_deletion(self.automation, self.ledger, campaign, operator)
        for job in self._campaign_jobs(campaign, ('queued',)) + [
                j for j in self._campaign_jobs(campaign, ('running',)) if j['kind'] == 'auto_send']:
            self.runner.cancel(job['id'])  # a send stops at its pacing wait, never mid-submission
        key = body.get('idempotency_key') or 'delete-' + campaign + '-' + str(int(tomb['requested_at']))
        try:
            job = self.runner.submit('delete_campaign', {'campaign': campaign}, idempotency_key=key, operator=operator)
        except JobRefused:
            job = None  # its deletion job is already queued or running
        return {'campaign': campaign, 'state': tomb['state'], 'job': job}

    def check_uncertain(self, campaign, body):
        """Reconcile this campaign's uncertain sends from Gmail's Sent folder (read only; never resends)."""
        from app import campaign_flow
        operator = self._operator(body)
        with mailer.reading_ledger(self.ledger) as (conn, _):
            open_ = campaign_flow._uncertain(conn, campaign)
        jobs = []
        for attempt in open_:
            try:
                jobs.append(self.runner.submit('reconcile_attempt', {
                    'attempt_id': attempt['id'], 'operator': operator,
                    'notes': f'Checked from the campaign page of {campaign} (read only; never resends).'},
                    operator=operator))
            except JobRefused as exc:
                raise Refused(409, 'Another mailbox task is running; try again in a minute.', str(exc)) from None
        return {'campaign': campaign, 'checking': len(jobs), 'jobs': jobs}

    def save_signature(self, body):
        """The Signature page: business identity fields (config/business.json, with the existing validation, backup
        and atomic replace) and the footer/banner (a NEW sender file; files are never edited). Unsent prepared emails
        of every email campaign are prepared again with the new signature; sent emails stay as they were."""
        from app import campaign_flow
        operator = self._operator(body)
        running = [c for c in self.automation.campaigns() if (self.automation.run(c) or {}).get('state') == 'running']
        if running:
            raise Refused(409, 'Pause the running campaign(s) first: ' + ', '.join(running) + '. Unsent emails are '
                               'then prepared again with the new signature.')
        result = {'identity_changed': [], 'sender': None, 'campaigns': [], 'prepared_again': {}}
        values = body.get('identity')
        if values is not None:
            if not isinstance(values, dict) or set(values) - set(campaign_flow.IDENTITY_FIELDS) - {'show_phone'}:
                raise Refused(400, 'Provide the signature fields.')
            raw = json.loads(identity.config_path().read_text(encoding='utf-8'))
            merged = {**raw, **{k: v for k, v in values.items() if k != 'show_phone'}}
            if 'show_phone' in values:
                if values['show_phone'] not in (True, False):
                    raise Refused(400, 'Phone visibility is yes or no.')
                merged['show_phone'] = values['show_phone']
            # An absent optional field and an empty one are the same; an absent show_phone means shown.
            norm = lambda k, v: (v is not False) if k == 'show_phone' else (v if v not in (None, '') else '')
            changed = sorted(k for k in set(raw) | set(merged)
                             if k != 'version' and norm(k, raw.get(k)) != norm(k, merged.get(k)))
            if changed:
                self.save_business({'expected_sha256': body.get('expected_sha256'), 'values': merged,
                                    'acknowledge_reapproval': True})
                result['identity_changed'] = changed
                if CONTENT_FIELDS & set(changed):
                    result['prepared_again'] = campaign_flow.restage_all(
                        self.automation, self.ledger, operator, 'the signature (business identity) changed')
        footer = body.get('footer')
        if footer is not None:
            view = campaign_flow.signature_view(self.root, self.automation, self.settings())
            wanted = campaign_flow.sender_changes(view['sender'], footer)
            if wanted is not None:
                created = campaign_flow.new_sender(self.root, wanted)
                self.save_settings({'signature_sender': created['name']})
                result['sender'] = created['name']
                result['campaigns'] = campaign_flow.apply_sender(self.automation, self.ledger, self.root,
                                                                 created['name'], operator, self.active_countries)
        return {**result, 'signature': campaign_flow.signature_view(self.root, self.automation, self.settings())}

    def settings_overview(self):
        """The Settings page: connection, sending lock, mailbox pacing and recent problems (no Docker, AI or Gmail
        request is made for it)."""
        ready, reason = self.gmail_display()
        try:
            state = mailer.mailbox_status(self.ledger)
            mailer_state = {'paused': state.get('paused'), 'blockers': state.get('global_blockers') or []}
        except (ValueError, OSError) as exc:
            mailer_state = {'error': str(exc)[:300], 'paused': True, 'blockers': []}
        problems = [{'id': j['id'], 'kind': j['kind'], 'state': j['state'], 'error': j.get('error'),
                     'finished_at': j.get('finished_at'), 'recovery': flow.job_recovery(j)}
                    for j in self.runner.list(100) if j['state'] in ('failed', 'interrupted')][:8]
        return {'operator': self.settings()['operator'], 'sending_unlocked': self.enable_sending, 'demo': self.demo,
                'gmail': {'ready': ready, 'reason': reason, 'access': self.gmail_access.status()},
                'pacing': self.mailbox_state(), 'mailer': mailer_state, 'scheduler': self.scheduler_state(),
                'problems': problems}

    # ------------------------------------------------------------ actions
    def register_campaign(self, body):
        from app.campaigns import create_campaign
        purpose = body.get('purpose', 'commercial')
        if purpose not in {'commercial', 'requested_test'}:
            raise Refused(400, 'Register commercial or requested_test campaigns here; owner tests use the CLI.')
        countries = body.get('target_countries', [])
        if not isinstance(countries, list) or not all(isinstance(x, str) for x in countries):
            raise Refused(400, 'Target countries must be a list of country codes.')
        engine, root = mailer.open_ledger(self.ledger)
        try:
            policy = create_campaign(engine, _text(body.get('campaign'), 'Campaign', 255), countries,
                                     _text(body.get('reviewer'), 'Reviewer', 255), _text(body.get('evidence'), 'Evidence', 4000),
                                     purpose=purpose, root=root,
                                     recipient=_optional(body.get('recipient'), 'Recipient', 320))
        finally:
            engine.dispose()
        return {'campaign': policy['campaign'], 'purpose': policy['purpose'],
                'target_countries': policy['target_countries'], 'registered': policy['explicit'],
                'note': 'Registration records purpose and targeting. It grants no eligibility or permission to email.'}

    def store_upload(self, query, raw):
        name = (query.get('filename') or [''])[0]
        safe = SAFE_NAME.sub('_', Path(name).name)[:120]
        if not safe.lower().endswith('.csv') or safe.startswith('.'):
            raise Refused(400, 'Upload a .csv file.')
        if not raw:
            raise Refused(400, 'The uploaded file is empty.')
        upload_id = str(uuid.uuid4())
        folder = self.state_dir / 'uploads' / upload_id
        folder.mkdir(parents=True)
        with (folder / safe).open('xb') as handle:
            handle.write(raw)
        return {'upload_id': upload_id, 'filename': safe, 'bytes': len(raw)}

    def start_import(self, body):
        upload_id = body.get('upload_id', '')
        if not views.UUID.fullmatch(upload_id or ''):
            raise Refused(400, 'Upload the CSV file first.')
        folder = self.state_dir / 'uploads' / upload_id
        files = [p.name for p in folder.glob('*.csv')] if folder.is_dir() else []
        if len(files) != 1:
            raise Refused(404, 'Uploaded file not found; upload it again.')
        delimiter = body.get('delimiter', ',')
        if not isinstance(delimiter, str) or len(delimiter) != 1:
            raise Refused(400, 'The delimiter must be one character.')
        mapping = body.get('mapping')
        if mapping is not None and (not isinstance(mapping, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in mapping.items())):
            raise Refused(400, 'The column mapping must map source headers to field names.')
        attestation = _optional(body.get('attestation'), 'Consent attestation', 1000)
        attested_by = _optional(body.get('attested_by'), 'Attested by', 255)
        if (attestation is None) != (attested_by is None):
            raise Refused(400, 'A consent attestation needs the name of the person attesting, and the reverse.')
        return self._submit('import_csv', {'upload_id': upload_id, 'filename': files[0], 'delimiter': delimiter,
                                           'mapping': mapping, 'attestation': attestation, 'attested_by': attested_by}, body)

    def start_draft(self, body):
        draft = body.get('draft')
        if not isinstance(draft, dict):
            raise Refused(400, 'Provide the draft as a JSON object (format in docs/DRAFT_IMPORT.md).')
        previous = _optional(body.get('previous'), 'Previous package', 64)
        if previous is not None and not views.UUID.fullmatch(previous):
            raise Refused(400, 'The previous package identifier is not valid.')
        return self._submit('import_draft', {'draft': draft, 'previous': previous}, body)

    def start_render(self, body):
        campaign = _text(body.get('campaign'), 'Campaign', 255)
        sender = _text(body.get('sender'), 'Sender configuration', 200)
        views.sender_file(self.root, sender)
        packages = body.get('packages')
        if not isinstance(packages, list) or not packages or not all(isinstance(x, str) and views.UUID.fullmatch(x)
                                                                     for x in packages):
            raise Refused(400, 'Choose at least one package.')
        rasters = body.get('rasters') or {}
        if not isinstance(rasters, dict) or not all(
                k in packages and isinstance(v, str) and re.fullmatch(r'[0-9a-f-]{36}:[0-9a-f]{64}', v)
                for k, v in rasters.items()):
            raise Refused(400, 'Raster bundles are BUNDLE_ID:MANIFEST_SHA256 for listed packages only.')
        return self._submit('render_batch', {'campaign': campaign, 'sender': sender, 'packages': packages,
                                             'rasters': rasters}, body)

    def start_approve(self, name, body):
        _, batch, sha = views.batch_file(self.ledger, name)
        expected = body.get('expected_sha256')
        if expected != sha:
            raise Refused(409, 'This batch changed since you opened it; reload and review it again.')
        recipients = body.get('recipients')
        if recipients is not None and (not isinstance(recipients, list) or not recipients
                                       or not all(isinstance(x, str) for x in recipients)):
            raise Refused(400, 'Select one or more recipients, or approve all messages.')
        expires = body.get('expires_days', 30)
        if type(expires) is not int or not 1 <= expires <= 90:
            raise Refused(400, 'Approval expiry must be 1 to 90 days.')
        return self._submit('approve_batch', {'batch': name, 'expected_sha256': sha, 'recipients': recipients,
                                              'reviewer': _text(body.get('reviewer'), 'Reviewer', 120),
                                              'statement': _text(body.get('statement'), 'Approval statement', 1500),
                                              'expires_days': expires}, body)

    def start_hold(self, name, body):
        """Materialize reviewed messages as held outbox messages (no final approval, no send authorization)."""
        _, batch, sha = views.batch_file(self.ledger, name)
        if body.get('expected_sha256') != sha:
            raise Refused(409, 'This batch changed since you opened it; reload and review it again.')
        recipients = body.get('recipients')
        if recipients is not None and (not isinstance(recipients, list) or not recipients
                                       or not all(isinstance(x, str) for x in recipients)):
            raise Refused(400, 'Select one or more recipients, or prepare all messages.')
        return self._submit('hold_batch', {'batch': name, 'expected_sha256': sha, 'recipients': recipients,
                                           'reviewer': _text(body.get('reviewer'), 'Reviewer', 120),
                                           'statement': _text(body.get('statement'), 'Review note', 1500)}, body)

    def start_send(self, campaign, body):
        if not self.enable_sending:
            raise Refused(403, 'Sending is locked in this dashboard session.',
                          'Restart the dashboard with --enable-sending to allow explicit send runs. The mailer pause '
                          'and every send gate still apply.')
        # A repeated click returns the job it already started, before the plan (which that job changes) is rechecked.
        existing = self.runner.find(body.get('idempotency_key'), 'send')
        if existing is not None:
            return existing
        limit = self._limit(body)
        operator = _text(body.get('operator'), 'Operator', 255)
        if body.get('confirm_campaign') != campaign:
            raise Refused(400, 'Type the campaign name exactly to confirm this send run.')
        plan = views.dry_run(self.ledger, campaign, limit)
        if plan['global_blockers']:
            raise Refused(409, 'Sending is blocked: ' + '; '.join(plan['global_blockers']),
                          'Clear the mailbox-wide blockers shown on the campaign page first.')
        if body.get('expected_recipients') != plan['would_send'] or not plan['would_send']:
            raise Refused(409, 'The send plan changed since you reviewed it (or nothing is ready). Review the new '
                               'dry-run plan before sending.')
        return self._submit('send', {'campaign': campaign, 'limit': limit, 'operator': operator}, body)

    def record_eligibility(self, lead_id, body):
        """The record-eligibility service on the ledger: an audited human decision, never a send permission by itself."""
        from app.policy import record_eligibility
        decision = body.get('decision')
        if decision not in {'eligible', 'held'}:
            raise Refused(400, 'Choose eligible or held.')
        engine, _ = mailer.open_ledger(self.ledger)
        try:
            with engine.connect() as conn:
                lead = flow.lead_row(conn, lead_id)
            record_eligibility(engine, lead['email_key'], decision, _text(body.get('reason'), 'Reason', 2000),
                               _text(body.get('evidence'), 'Evidence', 4000), _text(body.get('reviewer'), 'Reviewer', 255))
        finally:
            engine.dispose()
        return {'lead_id': lead_id, 'decision': decision, 'emails_sent': 0,
                'note': 'Recorded as an audit decision. Suppressions, holds and approvals still apply.'}

    def start_capture(self, body):
        campaign = _text(body.get('campaign'), 'Campaign', 255)
        leads = body.get('lead_ids')
        if not isinstance(leads, list) or not 1 <= len(leads) <= 3 or len(set(leads)) != len(leads) \
                or not all(isinstance(x, str) and views.UUID.fullmatch(x) for x in leads):
            raise Refused(400, 'Choose one to three contacts to capture.')
        pages = body.get('pages') or None
        if pages is not None:
            if len(leads) != 1:
                raise Refused(400, 'Named pages can be captured for one contact at a time.')
            if not isinstance(pages, list) or not 1 <= len(pages) <= 3 or not all(isinstance(x, str) and len(x) <= 2000
                                                                                  for x in pages):
                raise Refused(400, 'Give one to three page addresses on the contact\'s own website.')
            pages = [x.strip() for x in pages if x.strip()]
        if type(body.get('refresh', False)) is not bool:
            raise Refused(400, 'Refresh is yes or no.')
        return self._submit('capture', {'campaign': campaign, 'lead_ids': leads, 'pages': pages,
                                        'refresh': body.get('refresh', False)}, body)

    def start_concept(self, body):
        from app.concepts import local_readonly_engine
        values = body.get('values')
        if not isinstance(values, dict):
            raise Refused(400, 'Provide the concept fields.')
        previous = _optional(body.get('previous'), 'Previous package', 64)
        if previous is not None and not views.UUID.fullmatch(previous):
            raise Refused(400, 'The previous package identifier is not valid.')
        engine = local_readonly_engine('sqlite:///' + str(self.ledger))
        try:
            with engine.connect() as conn:
                spec = flow.concept_spec(conn, values)
        finally:
            engine.dispose()
        return self._submit('generate_concept', {'spec': spec, 'previous': previous}, body)

    def start_raster(self, package_id, body):
        if not views.UUID.fullmatch(package_id):
            raise Refused(400, 'Package identifier is not valid.')
        scale = body.get('scale', 1)
        if scale not in (1, 2) or type(scale) is not int:
            raise Refused(400, 'Scale is 1 (desktop/mobile pair) or 2 (sharper single phone picture).')
        flow.font_paths(body.get('font'))
        flow.packages_for(self.root, package_id)  # verified package with mockups
        return self._submit('raster', {'package_id': package_id, 'font': body['font'], 'scale': scale}, body)

    @staticmethod
    def _revision(value):
        if not re.fullmatch(r'[0-9]{1,3}', value or ''):
            raise Refused(400, 'Revision number is not valid.')
        return int(value)

    def ai_revision(self, generation, revision):
        from app import ai_mockups, ai_provider
        number = self._revision(revision)
        record = ai_mockups.load_revision(self.root, generation, number, images=True)
        design = record.get('design') or {}
        return {'generation_id': generation, 'revision': number, 'manifest': record['manifest'],
                'manifest_sha256': record['manifest_sha256'], 'request': record['request'], 'brief': record['brief'],
                'images': ai_mockups.revision_files(record['manifest']),
                'design': {'renderer': 'html', 'concept': design.get('concept'), 'notes': design.get('notes'),
                           'alt': design.get('alt'), 'demo_data': design.get('demo_data')}
                if 'desktop_html' in design else None,
                'checks': record['checks'], 'svgs': record['svgs'], 'pngs': record.get('pngs', {}),
                'email': record['email'],
                'provenance': {**{k: record['provenance'].get(k) for k in ('provider', 'tier', 'model_requested',
                                                                           'models_served',
                                                                           'image_model_requested', 'effort', 'cost_usd',
                                                                           'prompt_version', 'capabilities')},
                               'cost_note': record['provenance'].get('cost_note', ai_provider.COST_NOTE)},
                'calls': [{k: c.get(k) for k in ('purpose', 'outcome', 'model_requested', 'model_served', 'capability',
                                                 'usage', 'cost_usd', 'cost_basis', 'worst_case_usd',
                                                 'input_tokens_estimated', 'error', 'stop_reason')}
                          for c in record['provenance']['calls']],
                'approval': ai_mockups.approval_state(self.root, self.ledger, generation, number),
                # Server-side truth for the page: the check state under the current rules and whether selection is
                # possible now (the same list the approval writer enforces).
                'check_status': ai_mockups.check_status(record),
                'selection': self._selection(record)}

    def _selection(self, record):
        from app import ai_mockups
        if record['manifest']['stage'] not in ('mockups', 'render'):
            return {'selectable': False, 'blockers': [], 'acknowledgment_required': False}
        blockers = ai_mockups.selection_blockers(self.root, self.ledger, record)
        # Selectable = no technical blocker; visual notes then need the reviewer's acknowledgment (enforced by
        # record_approval with the same notes hash).
        return {'selectable': not blockers, 'blockers': [reason for _, reason in blockers],
                'acknowledgment_required': not blockers and bool(ai_mockups.visual_notes(record))}

    def start_ai_concept(self, body):
        from app import ai_provider
        state = ai_provider.status(self.root)
        if not state['configured']:
            raise Refused(409, 'AI generation is not configured.', ' '.join(state['problems']))
        if self.ai_provider_factory is None and not state['ready']:
            raise Refused(409, 'AI generation is not ready.', ' '.join(state['problems']))
        stage = body.get('stage')
        if stage not in {'brief', 'mockups', 'email', 'render'}:
            raise Refused(400, 'Choose to write a brief, design the mockups, render them again or write the email.')
        from app import ai_mockups
        cap = ai_mockups.request_cap(self.root)
        if stage != 'render' and cap['limit'] is not None and cap['used'] >= cap['limit']:
            raise Refused(409, f'The request cap of this workspace is reached ({cap["used"]} of {cap["limit"]}).',
                          'Edit the brief, render again or use saved revisions; raising the cap is an explicit '
                          'decision (ai-request-cap --set).')
        lead = body.get('lead_id')
        if not isinstance(lead, str) or not views.UUID.fullmatch(lead):
            raise Refused(400, 'Choose a contact.')
        generation = body.get('generation_id') or None
        parent = body.get('parent_revision')
        if generation is not None and not views.UUID.fullmatch(generation):
            raise Refused(400, 'The concept identifier is not valid.')
        if parent is not None and (type(parent) is not int or generation is None):
            raise Refused(400, 'An earlier revision needs its concept and a revision number.')
        evidence = body.get('evidence_ids')
        if stage == 'email' and parent is None:
            raise Refused(400, 'Write the email from a complete mockup revision.')
        if stage == 'render' and parent is None:
            raise Refused(400, 'Render again from a revision that has a design.')
        from app import ai_html
        assets = body.get('asset_ids')
        references = body.get('reference_asset_ids')
        for value, limit, what in ((assets, ai_html.MAX_ASSETS, 'pictures in the screens'),
                                   (references, ai_html.MAX_REFERENCE_ASSETS, 'reference pictures')):
            if value is not None and (not isinstance(value, list) or len(value) > limit
                                      or not all(isinstance(a, str) and re.fullmatch(r'[0-9a-f]{32}', a) for a in value)):
                raise Refused(400, f'Choose at most {limit} {what} (you chose '
                                   f'{len(value) if isinstance(value, list) else "an invalid list"}).')
        if parent is None and (not isinstance(evidence, list) or not evidence):
            raise Refused(400, 'Choose the captured pages the proposal relies on.')
        if type(body.get('update_brief', False)) is not bool:
            raise Refused(400, 'update_brief is yes or no.')
        params = {'stage': stage, 'lead_id': lead, 'generation_id': generation, 'parent_revision': parent,
                  'evidence_ids': evidence if evidence else None,
                  'solution': _optional(body.get('solution'), 'Proposed solution', 2000),
                  'change_request': _optional(body.get('change_request'), 'Requested change', 2000),
                  'update_brief': body.get('update_brief', False), 'asset_ids': assets,
                  'reference_asset_ids': references,
                  'operator': body.get('operator') or self.settings()['operator']}
        if params['solution'] is None and parent is None:
            raise Refused(400, 'Describe the proposed solution.')
        return self._submit('ai_concept', params, body)

    def ai_status(self):
        from app import ai_provider, mockup_render
        state = flow.ai_status(self.root)
        try:
            config = ai_provider.load_config(self.root)
        except ValueError:
            config = None
        mode = config.get('mockup_renderer') if config else None
        renderer = None
        if mode == 'html':
            renderer = {'mode': 'html', **mockup_render.renderer_status(self.ai_renderer)}
        elif mode:
            renderer = {'mode': mode, 'available': True}
        from app import ai_mockups
        cap = ai_mockups.request_cap(self.root)
        return {**state, 'renderer': renderer, 'request_cap': {'limit': cap['limit'], 'used': cap['used']},
                'validator': mockup_render.VALIDATOR, 'identity': self.ai_identity()}

    def ai_identity(self):
        """How the AI-assisted mode describes this business (config/business.json positioning and email language)."""
        try:
            path = identity.config_path()
            raw = json.loads(path.read_text(encoding='utf-8'))
            state = identity.positioning_state(self.root)
        except (OSError, ValueError) as exc:
            return {'problem': str(exc)[:300]}
        return {'positioning': raw.get('positioning') or '', 'email_language': raw.get('email_language') or '',
                'state': state, 'built_in': identity.DEFAULT_POSITIONING if state == 'legacy' else None,
                'default_language': identity.DEFAULT_EMAIL_LANGUAGE, 'config_sha256': mailer.sha(path)}

    def save_ai_identity(self, body):
        """Positioning and email language of the AI-assisted mode, saved with the identity file's own validation,
        expected-version check and backup (save_business); an empty value removes the field."""
        values = json.loads(identity.config_path().read_text(encoding='utf-8'))
        for key in ('positioning', 'email_language'):
            if key not in body:
                continue
            value = body[key]
            if value is not None and not isinstance(value, str):
                raise Refused(400, f'{key} is text.')
            value = (value or '').strip()
            if value:
                values[key] = value
            else:
                values.pop(key, None)
        self.save_business({'expected_sha256': body.get('expected_sha256'), 'values': values})
        return self.ai_identity()

    def save_brief(self, generation, revision, body):
        from app import ai_mockups, ai_provider
        if generation is not None and not views.UUID.fullmatch(generation):
            raise Refused(400, 'The concept identifier is not valid.')
        if not isinstance(body.get('brief'), dict):
            raise Refused(400, 'The brief must be a JSON object.')
        params = {'lead_id': body.get('lead_id'), 'generation_id': generation,
                  'parent_revision': self._revision(revision) if revision is not None else None,
                  'evidence_ids': body.get('evidence_ids') or None, 'brief': body['brief'],
                  'asset_ids': _id_list(body.get('asset_ids'), 3, 'pictures in the screens'),
                  'reference_asset_ids': _id_list(body.get('reference_asset_ids'), 2, 'reference pictures'),
                  'solution': _optional(body.get('solution'), 'Proposed solution', 2000)}
        if generation is not None and params['lead_id'] is None:
            params['lead_id'] = ai_mockups.load_revision(self.root, generation, params['parent_revision'])['manifest']['lead']['id']
        if not isinstance(params['lead_id'], str) or not views.UUID.fullmatch(params['lead_id']):
            raise Refused(400, 'Choose a contact.')
        try:
            config = ai_provider.load_config(self.root)
        except ValueError:
            config = None
        return ai_mockups.save_brief(self.ledger, self.root, params, _text(body.get('operator'), 'Operator', 120), config)

    def compose(self, body):
        from app.concepts import local_readonly_engine
        values = body.get('values')
        if not isinstance(values, dict):
            raise Refused(400, 'Provide the email fields.')
        previous = _optional(body.get('previous'), 'Previous package', 64)
        if previous is not None and not views.UUID.fullmatch(previous):
            raise Refused(400, 'The previous package identifier is not valid.')
        engine = local_readonly_engine('sqlite:///' + str(self.ledger))
        try:
            with engine.connect() as conn:
                draft = flow.compose_draft(self.root, conn, values, ledger=self.ledger)
        finally:
            engine.dispose()
        return self._submit('import_draft', {'draft': draft, 'previous': previous}, body)

    def senders(self):
        found = []
        for path in views.sender_files(self.root):
            config = json.loads(path.read_text(encoding='utf-8'))
            entry = {'name': path.name, 'config_id': config.get('config_id'), 'reply_to': config.get('reply_to'),
                     'postal_address': config.get('postal_address'), 'opt_out_text': config.get('opt_out_text'),
                     'image_mode': config.get('image_mode'),
                     'signature': Path((config.get('signature') or {}).get('path', '')).name or None}
            try:
                checked = flow.sender_config(self.root, {k: entry[k] for k in ('config_id', 'reply_to', 'postal_address',
                                                                               'opt_out_text', 'signature')})
                entry.update(valid=True, preview=flow.sender_preview(self.root, checked), problem=None)
            except (ValueError, OSError, KeyError) as exc:
                entry.update(valid=False, preview=None, problem=views.explain_error(str(exc))['message'])
            found.append(entry)
        return {'senders': found, 'signatures': flow.signatures(self.root),
                'note': 'Sender files are never edited here. A change is a new sender file: messages already '
                        'previewed or approved stay bound to the file they were made with.'}

    @staticmethod
    def _sender_values(body):
        values = body.get('values')
        if not isinstance(values, dict):
            raise Refused(400, 'Provide the sender fields.')
        return {k: values.get(k) for k in flow.SENDER_FIELDS}

    def save_business(self, body):
        """Validated identity edit with an expected-version check, a private backup and an atomic replace."""
        path = identity.config_path()
        current = path.read_bytes()
        if body.get('expected_sha256') != mailer.sha(path):
            raise Refused(409, 'config/business.json changed since you opened it; reload before editing.')
        values = body.get('values')
        if not isinstance(values, dict):
            raise Refused(400, 'Provide the identity fields.')
        data = {k: v for k, v in values.items() if k in identity.FIELDS | identity.OPTIONAL and v not in (None, '')
                or k == 'phone'}
        data['version'] = 1
        if data.get('sender_email') != identity.load().sender_email:
            raise Refused(409, 'The sender email cannot be changed here: the mailer ledger and every stored message '
                               'are bound to the configured sender.',
                          'A different sender needs its own installation and ledger (SETUP_AND_USAGE.md).')
        before = json.loads(current)
        changed = sorted(k for k in CONTENT_FIELDS if before.get(k) != data.get(k))
        waiting = flow.approved_unsent(self.ledger) if changed else 0
        if waiting and body.get('acknowledge_reapproval') is not True:
            raise Refused(409, f'{waiting} approved message(s) have not been sent yet, and this edit changes '
                               f'{", ".join(changed)}. Stored messages are never rewritten: messages whose signature or '
                               'contact text no longer matches stop as unverifiable until you render and approve them again.',
                          'Confirm that you accept re-rendering and re-approving those messages, or cancel the edit.')
        temporary = path.with_name(path.name + '.dashboard-' + uuid.uuid4().hex + '.tmp')
        temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        try:
            stat = temporary.stat()
            identity._parse(str(temporary), stat.st_mtime_ns, stat.st_size)
            history = self.state_dir / 'config-history'
            history.mkdir(parents=True, exist_ok=True)
            backup = history / (time.strftime('business-%Y%m%dT%H%M%SZ-', time.gmtime()) + uuid.uuid4().hex[:6] + '.json')
            with backup.open('xb') as handle:
                handle.write(current)
            os.replace(temporary, path)
        except ValueError as exc:
            raise Refused(400, str(exc)) from None
        finally:
            temporary.unlink(missing_ok=True)
        return views.configuration(self.ledger, self.settings_view())


# Fixed types: the Windows registry can map .js to text/plain, which a nosniff module script refuses.
TYPES = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8',
         '.svg': 'image/svg+xml', '.json': 'application/json; charset=utf-8'}


class _AutoServices:
    """What an automatic step may use: the ledger, the project root, website capture, a recorded AI run (request cap,
    configuration and readiness checked as on the AI page) and the Gmail API through the dashboard's own factory."""

    def __init__(self, dashboard, context):
        self.dashboard, self.context = dashboard, context
        self.ledger, self.root, self.active_countries = dashboard.ledger, dashboard.root, dashboard.active_countries

    def capture(self, lead_id, campaign, log):
        folder = self.dashboard.state_dir / 'captures' / self.context.job_id
        return flow.capture_lead(self.ledger, folder, lead_id, campaign, None, False, self.active_countries, log)

    def site_images(self, lead_id, pages, log):
        """The business's own pictures from its captured pages (app/site_images.py), read through the capture broker.
        With a stand-in AI provider (tests, the demo) nothing is read from the network unless a broker is injected."""
        from app import site_images
        broker = getattr(self.dashboard, 'site_image_broker', None)
        if broker is None and self.dashboard.ai_provider_factory is not None:
            return {'assets': [], 'note': 'website pictures are not read in demo or test mode'}
        with views.reading(self.ledger) as (conn, _):
            lead = flow.lead_row(conn, lead_id)
        return site_images.collect(self.root, {'id': lead_id, 'company': lead['company'], 'website': lead['website']},
                                   pages, broker_factory=broker, log=log)

    def generate(self, params, log):
        from app import ai_mockups, ai_provider
        config = ai_provider.load_config(self.root)
        if config is None:
            raise ValueError('ai_not_configured: config/ai.json does not exist; copy config/ai.example.json to '
                             'config/ai.json (Setup → AI concept generation shows the status).')
        ready, problem = self.dashboard.ai_ready()
        if not ready:
            raise ValueError('ai_not_ready: AI generation is not ready - ' + problem[:300])
        cap = ai_mockups.request_cap(self.root)
        if cap['limit'] is not None and cap['used'] >= cap['limit']:
            raise ValueError(f'ai_request_cap: {cap["used"]} of {cap["limit"]} provider requests used in this '
                             'workspace; raise the cap or wait.')
        provider = (self.dashboard.ai_provider_factory or ai_provider.provider_for)(config)
        return ai_mockups.run_generation(self.ledger, self.root, params, provider, config, log, self.context.cancelled,
                                         operator=params['operator'], renderer=self.dashboard.ai_renderer)

    def renderer_status(self):
        """Readiness of the isolated mockup renderer the step would use (the injected stand-in, or Docker through the
        same pinned context and stripped environment as every render): engine, image, no identity probe."""
        from app import mockup_render
        renderer = self.dashboard.ai_renderer or mockup_render.DockerRenderer()
        try:
            return renderer.status()
        except Exception as exc:  # noqa: BLE001 - an unreadable renderer is "not available", with the reason
            return {'available': False, 'state': 'unknown', 'reason': f'{type(exc).__name__}: {str(exc)[:300]}'}

    def api(self, allow_send):
        return self.dashboard.api_factory(allow_send)


class Handler(BaseHTTPRequestHandler):
    dashboard = None
    server_version = 'OutreachDashboard'
    sys_version = ''
    protocol_version = 'HTTP/1.1'

    def handle(self):
        try:
            super().handle()
        except ConnectionError:
            # The browser closed a kept-alive connection (it abandons the read of a page that was left) while this
            # thread waited for its next request: nothing was lost and there is nothing to answer.
            pass

    def log_message(self, format, *args):
        if self.dashboard.debug:
            sys.stderr.write('%s - %s\n' % (self.log_date_time_string(), format % args))

    # ---------------------------------------------------------- responses
    def _headers(self, status, content_type, length, extra=None):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(length))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Cross-Origin-Opener-Policy', 'same-origin')
        self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def send_json(self, status, value, extra=None):
        data = json.dumps(value, ensure_ascii=False, default=str).encode('utf-8')
        self._headers(status, 'application/json; charset=utf-8', len(data), {'Cache-Control': 'no-store', **(extra or {})})
        if self.command != 'HEAD':
            self.wfile.write(data)

    def send_bytes(self, status, data, content_type, extra=None):
        self._headers(status, content_type, len(data), extra)
        if self.command != 'HEAD':
            self.wfile.write(data)

    def refuse(self, status, message, hint=None):
        self.send_json(status, {'error': message, 'hint': hint})

    # ---------------------------------------------------------- checks
    def host_ok(self):
        return self.headers.get('Host', '') in {f'127.0.0.1:{self.dashboard.port}', f'localhost:{self.dashboard.port}'}

    def origin_ok(self):
        origin = self.headers.get('Origin')
        if origin is None:
            referer = self.headers.get('Referer')
            origin = '{0.scheme}://{0.netloc}'.format(urlsplit(referer)) if referer else None
        site = self.headers.get('Sec-Fetch-Site')
        return origin in self.dashboard.origins() and site in (None, 'same-origin')

    def cookie(self):
        for part in self.headers.get('Cookie', '').split(';'):
            name, _, value = part.strip().partition('=')
            if name == self.dashboard.cookie_name:
                return value
        return None

    def read_body(self, limit):
        length = self.headers.get('Content-Length')
        if length is None or not length.isdigit():
            if self.command in {'POST', 'PUT', 'DELETE'}:
                raise Refused(411, 'A Content-Length header is required.')
            return b''
        if int(length) > limit:
            raise Refused(413, 'The request is too large.')
        return self.rfile.read(int(length))

    # ---------------------------------------------------------- methods
    def do_GET(self):
        self.handle_request()

    def do_HEAD(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request()

    def do_PUT(self):
        self.handle_request()

    def do_DELETE(self):
        self.handle_request()

    def handle_request(self):
        dashboard = self.dashboard
        try:
            if not self.host_ok():
                # A foreign Host header is how DNS rebinding reaches a loopback server.
                return self.refuse(421, 'This dashboard answers only to 127.0.0.1 or localhost on its own port.')
            url = urlsplit(self.path)
            if not url.path.startswith('/api/'):
                if self.command not in {'GET', 'HEAD'}:
                    return self.refuse(405, 'Method not allowed.')
                return self.static(url.path)
            changing = self.command not in {'GET', 'HEAD'}
            if changing and not self.origin_ok():
                return self.refuse(403, 'Cross-site request refused (Origin check).')
            raw = self.read_body(RAW_UPLOADS.get(url.path, JSON_LIMIT)) if changing else b''
            body = {}
            if changing and url.path not in RAW_UPLOADS:
                try:
                    body = json.loads(raw or b'{}')
                except ValueError:
                    raise Refused(400, 'The request body is not valid JSON.') from None
                if not isinstance(body, dict):
                    raise Refused(400, 'The request body must be a JSON object.')
            if url.path == '/api/session':
                return self.session_endpoint(body)
            session = dashboard.session(self.cookie())
            if session is None:
                return self.refuse(401, 'Sign in with the link printed when the dashboard started.')
            if changing and not hmac.compare_digest(self.headers.get('X-CSRF-Token', '').encode(), session['csrf'].encode()):
                return self.refuse(403, 'Missing or invalid CSRF token; reload the page.')
            query = parse_qs(url.query)
            if url.path.startswith('/api/evidence/screenshot/') and self.command == 'GET':
                data = views.screenshot(dashboard.ledger, url.path.rsplit('/', 1)[1])
                return self.send_bytes(200, data, 'image/png', {'Cache-Control': 'no-store',
                                                                'Content-Security-Policy': "default-src 'none'"})
            ai_image = re.fullmatch(r'/api/ai/concepts/([0-9a-f-]{36})/([0-9]{1,3})/images/([a-z0-9-]{1,40})\.png', url.path)
            ai_asset = re.fullmatch(r'/api/ai/assets/([0-9a-f]{32})/preview\.png', url.path)
            if (ai_image or ai_asset) and self.command == 'GET':
                from app import ai_html, ai_mockups
                data = (ai_mockups.revision_image(dashboard.root, ai_image[1], int(ai_image[2]), ai_image[3]) if ai_image
                        else ai_html.load_asset(dashboard.root, ai_asset[1], preview=True)[1])
                return self.send_bytes(200, data, 'image/png', {'Cache-Control': 'no-store',
                                                                'Content-Security-Policy': "default-src 'none'"})
            picture = re.fullmatch(r'/api/(mockups|signatures)/([A-Za-z0-9._-]{1,160})', url.path)
            bundle = re.fullmatch(r'/api/bundles/([0-9a-f-]{36})/([a-z]+\.png)', url.path)
            if (picture or bundle) and self.command == 'GET':
                # Validated pictures only (allowlisted SVG elements, verified PNG hashes), never other files.
                if picture and picture[1] == 'mockups':
                    data, kind = flow.mockup_bytes(dashboard.root, picture[2]), 'image/svg+xml'
                elif picture:
                    data, kind = flow.signature_bytes(dashboard.root, picture[2]), 'image/png'
                else:
                    data, kind = flow.bundle_png(dashboard.root, bundle[1], bundle[2]), 'image/png'
                return self.send_bytes(200, data, kind, {'Cache-Control': 'no-store',
                                                         'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'"})
            if re.fullmatch(r'/api/outbox/[0-9a-f-]{36}/mime', url.path) and self.command == 'GET':
                outbox_id = url.path.split('/')[3]
                data = views.message_mime(dashboard.ledger, outbox_id)
                if parse_qs(url.query).get('download') == ['eml']:
                    # The same verified bytes as a .eml file to open in a mail program (a download, never rendered).
                    return self.send_bytes(200, data, 'message/rfc822',
                                           {'Cache-Control': 'no-store', 'Content-Security-Policy': "default-src 'none'",
                                            'Content-Disposition': f'attachment; filename="message-{outbox_id[:8]}.eml"'})
                # Plain text so the browser shows the exact bytes and never renders them.
                return self.send_bytes(200, data, 'text/plain; charset=utf-8',
                                       {'Cache-Control': 'no-store', 'Content-Security-Policy': "default-src 'none'",
                                        'Content-Disposition': 'inline; filename="message.eml.txt"'})
            result = dashboard.route(self.command, url.path, query, body, raw)
            # 202 Accepted only for the request that created a job; the same job returned again (a duplicate click
            # with the same request key, or a GET) is 200, whatever state the job has reached meanwhile.
            status = 202 if isinstance(result, dict) and result.get('job_created') is True else 200
            return self.send_json(status, result)
        except Refused as exc:
            return self.refuse(exc.status, exc.message, exc.hint)
        except JobRefused as exc:
            return self.send_json(409, {'error': str(exc), **{k: v for k, v in views.explain_error(str(exc)).items()
                                                              if k == 'hint'}})
        except KeyError:
            return self.refuse(404, 'Not found.')
        except ValueError as exc:
            # The same text the CLI prints for a stopped mailer operation (fixed codes, no provider payloads).
            explained = views.explain_error(str(exc))
            return self.send_json(400, {'error': explained['message'], 'hint': explained['hint']})
        except ConnectionError:  # the browser left (BrokenPipe, ConnectionReset, ConnectionAborted): nothing to answer
            return None
        except Exception as exc:  # noqa: BLE001 - never return exception payloads to the browser
            if dashboard.debug:
                traceback.print_exc()
            else:
                sys.stderr.write(f'Dashboard error on {self.command} {urlsplit(self.path).path}: {type(exc).__name__}\n')
            return self.refuse(500, f'The operation stopped ({type(exc).__name__}). Inspect mail-status; nothing was '
                                    'retried automatically.')

    def session_endpoint(self, body):
        dashboard = self.dashboard
        if self.command == 'GET':
            session = dashboard.session(self.cookie())
            return self.send_json(200, {'authenticated': session is not None,
                                        'csrf': session['csrf'] if session else None,
                                        'brand': views.branding(), 'demo': dashboard.demo,
                                        'sending_unlocked': dashboard.enable_sending,
                                        'operator': dashboard.settings()['operator'] if session else None})
        if self.command == 'POST':
            session, csrf = dashboard.login(body.get('token'))
            cookie = f'{dashboard.cookie_name}={session}; HttpOnly; SameSite=Strict; Path=/'
            return self.send_json(200, {'authenticated': True, 'csrf': csrf, 'brand': views.branding(),
                                        'demo': dashboard.demo, 'sending_unlocked': dashboard.enable_sending,
                                        'operator': dashboard.settings()['operator']},
                                  {'Set-Cookie': cookie})
        if self.command == 'DELETE':
            with dashboard._session_lock:
                dashboard.sessions.pop(self.cookie() or '', None)
            return self.send_json(200, {'authenticated': False},
                                  {'Set-Cookie': f'{dashboard.cookie_name}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0'})
        return self.refuse(405, 'Method not allowed.')

    def static(self, path):
        base = self.dashboard.static_dir.resolve()
        index = base / 'index.html'
        if not index.is_file():
            page = ('<!doctype html><meta charset="utf-8"><title>Dashboard bundle missing</title>'
                    '<p>The dashboard browser bundle is not built. Run <code>npm ci</code> and '
                    '<code>npm run build</code> in the <code>dashboard</code> folder, then reload.</p>').encode()
            return self.send_bytes(503, page, 'text/html; charset=utf-8', {'Content-Security-Policy': CSP})
        target = index
        relative = unquote(path).lstrip('/')
        if relative.startswith('assets/') or relative in {'favicon.svg'}:
            candidate = (base / relative).resolve()
            if not candidate.is_relative_to(base) or not candidate.is_file():
                return self.refuse(404, 'Not found.')
            target = candidate
        data = target.read_bytes()
        kind = TYPES.get(target.suffix.lower(), 'application/octet-stream')
        cache = 'public, max-age=31536000, immutable' if target != index else 'no-store'
        return self.send_bytes(200, data, kind, {'Content-Security-Policy': CSP, 'Cache-Control': cache})
