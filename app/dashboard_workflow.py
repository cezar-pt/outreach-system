"""Dashboard workflow helpers: setup status, capture, concepts, mockups, senders and the campaign path.

Every action here prepares the inputs the CLI takes from files and then calls the same
application service (capture, concepts, raster, draft import, mailer). Nothing here sends
email, opens Gmail, changes a stored message or records an approval. Uploaded files are
validated with the existing rules and written under new content-addressed names; an
existing file is never replaced.
"""
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import time

from sqlalchemy import func, select

from app import attribution, identity, mailer, raster, schema as s, signature as sig
from app.concepts import newest
from app.paths import ROOT

UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
SLUG = re.compile(r'[^a-z0-9]+')
TOKEN_NAME = re.compile(r'mailer-[0-9]{8}T[0-9]{6}Z\.json')
# Font pairs offered for mockup rendering: (id, regular file, bold file). Only files that exist are listed;
# the browser chooses an id, never a path.
FONT_PAIRS = (('arial', 'arial.ttf', 'arialbd.ttf'), ('segoe-ui', 'segoeui.ttf', 'segoeuib.ttf'),
              ('calibri', 'calibri.ttf', 'calibrib.ttf'), ('verdana', 'verdana.ttf', 'verdanab.ttf'),
              ('dejavu-sans', 'DejaVuSans.ttf', 'DejaVuSans-Bold.ttf'))
FONT_FOLDERS = (Path(os.environ.get('WINDIR', r'C:\Windows')) / 'Fonts', Path('/usr/share/fonts/truetype/dejavu'),
                Path('/Library/Fonts'))


def slug(value, maximum=40):
    return SLUG.sub('-', str(value).lower()).strip('-')[:maximum] or 'file'


def _relative(path, root):
    return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()


def _write_new(path, data):
    """Content-addressed file: reuse an identical existing file, never replace a different one."""
    path = Path(path)
    if path.exists():
        if path.read_bytes() != data:
            raise ValueError('dashboard_file_exists: a different file already has this name; nothing was replaced.')
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('xb') as handle:
        handle.write(data)
    return True


# ---------------------------------------------------------------- setup status
def _item(key, title, state, summary, details=(), actions=()):
    return {'key': key, 'title': title, 'state': state, 'summary': summary, 'details': list(details),
            'actions': list(actions)}


def token_files(root):
    """Mailer token files by name and expiry only. The access token itself is never read into a response."""
    folder = Path(root) / 'output' / 'credentials'
    found = []
    for path in sorted(folder.glob('mailer-*.json')) if folder.is_dir() else []:
        if not TOKEN_NAME.fullmatch(path.name) or path.is_symlink():
            continue
        entry = {'name': path.name, 'expires_at': None, 'state': 'unreadable'}
        try:
            if path.stat().st_size <= 65536:
                expires = json.loads(path.read_bytes()).get('expires_at')
                # The sign-in helper writes Unix seconds as a number (often with a fraction).
                if type(expires) in (int, float) and math.isfinite(expires):
                    entry.update(expires_at=int(expires), state='valid' if expires - 30 > time.time() else 'expired')
        except (OSError, ValueError, AttributeError):
            pass
        found.append(entry)
    return sorted(found, key=lambda x: x['name'], reverse=True)


def token_path(root, name):
    if not isinstance(name, str) or not TOKEN_NAME.fullmatch(name):
        raise ValueError('dashboard_token_name_invalid: choose a token file from the list.')
    path = Path(root) / 'output' / 'credentials' / name
    if not path.is_file() or path.is_symlink():
        raise KeyError(name)
    return path


def oauth_helper(root, settings=None):
    """The fixed, existing Gmail sign-in helper, its separate environment and the OAuth client file.

    Defaults are the project's .venv-oauth and config/google-oauth-client.json. An installation
    that keeps them elsewhere names them once in the dashboard settings (paths only), so existing
    files are reused in place; the client path reaches the helper as OUTREACH_OAUTH_CLIENT.
    """
    root, settings = Path(root), settings or {}
    folder = 'Scripts' if os.name == 'nt' else 'bin'
    python = root / '.venv-oauth' / folder / ('python.exe' if os.name == 'nt' else 'python')
    client = root / 'config' / 'google-oauth-client.json'
    return {'python': Path(settings['oauth_python']) if settings.get('oauth_python') else python,
            'script': root / 'scripts' / 'gmail_readonly_oauth.py',
            'client': Path(settings['oauth_client_file']) if settings.get('oauth_client_file') else client,
            'python_configured': bool(settings.get('oauth_python')),
            'client_configured': bool(settings.get('oauth_client_file'))}


def check_oauth_client(value):
    """An existing Google "Desktop app" client file, checked by structure only; nothing is returned or copied."""
    path = Path(value)
    if not path.is_absolute() or not path.is_file() or path.stat().st_size > 65536:
        raise ValueError('dashboard_oauth_client_invalid: give the absolute path of an existing OAuth client file.')
    try:
        installed = json.loads(path.read_bytes()).get('installed')
    except (ValueError, AttributeError, UnicodeError):
        installed = None
    if not isinstance(installed, dict) or not all(isinstance(installed.get(k), str) and installed[k]
                                                  for k in ('client_id', 'client_secret')):
        raise ValueError('dashboard_oauth_client_invalid: that file is not a Google "Desktop app" OAuth client file.')
    return str(path)


def check_oauth_python(value):
    """The interpreter of an existing environment that has the pinned OAuth libraries installed."""
    path = Path(value)
    if not path.is_absolute() or not path.is_file() or path.name.lower() not in {'python.exe', 'python', 'python3'}:
        raise ValueError('dashboard_oauth_python_invalid: give the absolute path of the sign-in environment\'s python.')
    venv = path.parent.parent
    packages = [venv / 'Lib' / 'site-packages'] + sorted(venv.glob('lib/python3*/site-packages'))
    if not any((folder / 'google_auth_oauthlib').is_dir() for folder in packages):
        raise ValueError('dashboard_oauth_python_invalid: that environment does not have the OAuth libraries '
                         '(requirements-oauth.lock.txt) installed.')
    return str(path)


def capture_status():
    from app.capture_runtime import IMAGE, PROOF, RuntimeUnavailable, image_identity, require_verified_runtime
    status = {'docker': bool(shutil.which('docker')), 'image': IMAGE, 'image_present': False, 'verified': False,
              'verified_at': None, 'problem': None}
    if not status['docker']:
        status['problem'] = 'Docker is not installed or not on PATH.'
        return status
    try:
        image_identity()
        status['image_present'] = True
    except RuntimeUnavailable:
        status['problem'] = f'Docker is not running, or the capture image {IMAGE} has not been built.'
        return status
    try:
        status['verified_at'] = json.loads(PROOF.read_text(encoding='utf-8')).get('created_at') if PROOF.is_file() else None
    except (OSError, ValueError):
        status['verified_at'] = None
    try:
        require_verified_runtime()
        status['verified'] = True
    except RuntimeUnavailable as exc:
        status['problem'] = str(exc).replace('`python -m app capture-doctor --verify`', 'the capture check')
    return status


def renderer_status():
    import importlib.util
    installed = importlib.util.find_spec('resvg_py') is not None
    return {'installed': installed, 'fonts': [{'id': f['id'], 'family': f['family']} for f in fonts()]}


def fonts():
    found = []
    for identity_, regular, bold in FONT_PAIRS:
        for folder in FONT_FOLDERS:
            first, second = folder / regular, folder / bold
            if first.is_file():
                try:
                    family = raster.font_info(first)['family']
                    paths = [first] + ([second] if second.is_file() and raster.font_info(second)['family'] == family else [])
                except (ValueError, OSError):
                    continue
                found.append({'id': identity_, 'family': family, 'paths': paths})
                break
    return found


def font_paths(choice):
    match = next((f for f in fonts() if f['id'] == choice), None)
    if match is None:
        raise ValueError('dashboard_font_unavailable: choose one of the fonts installed on this computer.')
    return match['paths']


def setup_status(ledger, root, dashboard_settings, *, probe_capture=True, oauth=None):
    """Each prerequisite with a state (ok / attention / missing) and the action that resolves it."""
    root = Path(root)
    items = []
    env, notes = [], []
    if os.environ.get('SEND_MODE', 'dry-run') != 'dry-run':
        env.append('SEND_MODE is set to a value other than dry-run. The mailer never needs it; unset it and restart.')
    if os.environ.get('DATABASE_URL'):
        notes.append('DATABASE_URL is set (scheme ' + os.environ['DATABASE_URL'].split(':', 1)[0] +
                     '). The dashboard always works on the mailer ledger; the value is not shown.')
    items.append(_item('environment', 'Python environment', 'attention' if env else 'ok',
                       f'Python {sys.version.split()[0]}' + (' in a virtual environment' if sys.prefix != sys.base_prefix
                                                             else ' (not a virtual environment)'), env + notes))
    try:
        record = mailer.manifest(ledger)
        state = mailer.mailbox_status(ledger)  # mailbox-wide state only; no message is verified for this page
        coverage = state['mailbox'].get('coverage')
        items.append(_item('ledger', 'Mailer ledger', 'ok',
                           f"{_relative(ledger, root)} · created {time.strftime('%Y-%m-%d', time.gmtime(record['created_at']))}",
                           [('Sending is paused' + ''.join(f" ({b.split(':', 1)[1].strip()})" for b in state['global_blockers']
                                                           if b.startswith('paused:')) + '. Resume it explicitly from a campaign.')
                            if state['paused'] else 'Sending is not paused; every send gate still applies.',
                            f'Mailbox check: {coverage}.']))
    except (ValueError, OSError, KeyError) as exc:
        items.append(_item('ledger', 'Mailer ledger', 'missing', 'The mailer ledger could not be opened.', [str(exc)],
                           ['Create the ledger once (SETUP_AND_USAGE.md, Step 2: Configure).']))
    try:
        me = identity.load()
        items.append(_item('identity', 'Business identity', 'ok', f'{me.business_name} · {me.sender_email}',
                           ['Edit it under Settings → Business identity.']))
    except ValueError as exc:
        items.append(_item('identity', 'Business identity', 'missing', 'config/business.json is missing or invalid.',
                           [str(exc)], ['Copy config/business.example.json to config/business.json and fill it in.']))
    from app.dashboard_views import sender_files
    senders = sender_files(root)
    items.append(_item('sender', 'Sender configuration', 'ok' if senders else 'missing',
                       f'{len(senders)} sender file(s)' if senders else 'No sender configuration yet.',
                       [], [] if senders else ['Create one under Senders.']))
    if probe_capture:
        capture = capture_status()
        state = 'ok' if capture['verified'] else 'missing' if not capture['image_present'] else 'attention'
        actions = []
        if not capture['docker'] or not capture['image_present']:
            actions.append('Install Docker Desktop, start it, then build the image once: '
                           f"docker --context default build --pull -t {capture['image']} .\\capture-runtime")
        elif not capture['verified']:
            actions.append('Run the capture check (Evidence → Check capture runtime). It stays valid for 24 hours.')
        items.append(_item('capture', 'Website capture', state,
                           'Verified for the next captures.' if capture['verified'] else capture['problem'] or '',
                           [f"Last verification: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(capture['verified_at']))}"]
                           if capture['verified_at'] else [], actions))
    renderer = renderer_status()
    items.append(_item('renderer', 'Mockup renderer', 'ok' if renderer['installed'] and renderer['fonts'] else 'missing',
                       ('Installed' if renderer['installed'] else 'Not installed') + f"; {len(renderer['fonts'])} usable font(s).",
                       [', '.join(f['family'] for f in renderer['fonts'])] if renderer['fonts'] else [],
                       [] if renderer['installed'] else
                       ['Install it once: .\\.venv\\Scripts\\python.exe -m pip install -r requirements-raster.lock.txt']))
    ai = ai_status(root)
    items.append(_item('ai', 'AI concept generation', 'ok' if ai['ready'] else 'attention' if ai['configured'] else 'missing',
                       (f"{ai['provider']} · {ai['tier']} tier · text {ai['text_model']} (thinking "
                        f"{ai['thinking_level']}) · pictures "
                        f"{ai['image_model'] if ai['image_model'] and ai['tier'] == 'paid' else 'off (rendered locally)'}"
                        if ai['configured']
                        else 'Not configured (optional). Template concepts and your own mockups still work.'),
                       [f"API key variable {ai['credential_variable']}: "
                        + (f"set ({ai['credential_source']})" if ai['credential_present'] else 'not set')
                        + ' (the value is never shown).',
                        f"Limits: {ai['limits']['max_model_calls_per_run']} calls per run; "
                        + (f"{ai['limits']['max_runs_per_day']} runs a day" if ai['limits']['max_runs_per_day']
                           else 'local daily runs unlimited (max_runs_per_day 0; provider quotas still apply)')
                        + (f"; an estimated ${ai['limits']['max_cost_usd_per_run']:.2f} per run and "
                           f"${ai['limits']['max_cost_usd_per_day']:.2f} a day (tier \"paid\")."
                           if ai['money_enforced'] else
                           '. Free tier — no local monetary budget enforced.'),
                        ai['budget_note'] or ai['cost_note']]
                       if ai['configured'] else [], ai['problems']))
    helper = oauth_helper(root, oauth)
    tokens = token_files(root)
    chosen = dashboard_settings.get('gmail_token_file') or {}
    where = lambda configured, path, default: (f'present at {path} (configured)' if configured and path.is_file() else
                                               'present' if path.is_file() else
                                               f'missing at {path}' if configured else f'missing ({default})')
    details = [f"Sign-in helper environment: {where(helper['python_configured'], helper['python'], '.venv-oauth')}.",
               f"Google OAuth client file: {where(helper['client_configured'], helper['client'], 'config/google-oauth-client.json')}.",
               f"Token files: {len(tokens)} ({sum(t['state'] == 'valid' for t in tokens)} not expired)."]
    if chosen.get('name'):
        details.append(f"Selected token: {chosen['name']}.")
    actions = []
    if not helper['python'].is_file():
        actions.append('Create the sign-in environment once: python -m venv .venv-oauth, then '
                       '.\\.venv-oauth\\Scripts\\python.exe -m pip install -r requirements-oauth.lock.txt '
                       '(or name an existing one below).')
    if not helper['client'].is_file():
        actions.append('Save your Google "Desktop app" OAuth client file as config/google-oauth-client.json '
                       '(SETUP_AND_USAGE.md, Connect Gmail), or name an existing client file below.')
    usable = any(t['state'] == 'valid' and t['name'] == chosen.get('name') for t in tokens)
    if not actions and not usable:
        actions.append('When you next need Gmail (inbox sync, reconciliation or a send run), sign in (Setup → Sign in to '
                       'Gmail) and select the new token. Tokens last about one hour and are never refreshed.')
    items.append(_item('gmail', 'Gmail connection', 'ok' if usable else 'missing' if actions[:1] and not helper['client'].is_file()
                       else 'attention', 'A current token is selected.' if usable else 'No current token is selected.',
                       details, actions))
    return {'items': items, 'tokens': tokens, 'fonts': [{'id': f['id'], 'family': f['family']} for f in fonts()],
            'signin_available': helper['python'].is_file() and helper['client'].is_file() and helper['script'].is_file(),
            'oauth': {'python': str(helper['python']) if helper['python_configured'] else None,
                      'client_file': str(helper['client']) if helper['client_configured'] else None},
            'ai_generation': ai_status(root),
            'note': 'Status is read from this computer. Credentials and token contents are never shown.'}


def ai_status(root):
    from app import ai_provider
    return ai_provider.status(root)


# ---------------------------------------------------------------- capture
def lead_row(conn, lead_id):
    if not UUID.fullmatch(lead_id or ''):
        raise ValueError('dashboard_lead_invalid')
    lead = conn.execute(select(s.leads).where(s.leads.c.id == lead_id)).mappings().one_or_none()
    if lead is None:
        raise KeyError(lead_id)
    return dict(lead)


def pilot_csv(lead, path):
    """The one-row capture CSV the CLI would take, written from the stored contact (values unchanged)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(['company', 'email', 'website', 'country', 'contact_name', 'industry'])
        writer.writerow([lead['company'], lead['email_key'], lead['website'] or '', lead['country'] or '',
                         lead.get('contact_name') or '', lead.get('industry') or ''])
    return path


def capture_lead(ledger, folder, lead_id, campaign, pages, refresh, active_countries, log):
    """queue-captures + run-captures for one contact, exactly as the CLI does with a one-row CSV."""
    from app.capture import enqueue_captures, run_captures
    engine, root = mailer.open_ledger(ledger)
    try:
        with engine.connect() as conn:
            lead = lead_row(conn, lead_id)
        csv_path = pilot_csv(lead, Path(folder) / f'{lead_id}.csv')
        company = lead['company'] if pages else None
        queued = enqueue_captures(engine, csv_path, 1, refresh, company=company, campaign=campaign,
                                  active_countries=active_countries, pages=pages or None)
        log(f"{lead['company']}: " + ('already captured or queued with these settings; reusing it'
                                      if queued[0]['cached_or_already_queued'] else 'queued')
            + (f" ({len(pages)} named page(s))" if pages else ' (homepage and linked about/contact/service pages)') + '.')
        result = run_captures(engine, csv_path, 1, company=company, campaign=campaign,
                              active_countries=active_countries, pages=pages or None,
                              output_root=Path(root) / 'output' / 'captures')
        return {'lead_id': lead_id, 'company': lead['company'], 'queued': queued[0]['job_id'], **result}
    finally:
        engine.dispose()


def lead_evidence(ledger, lead_id):
    """Pages a quote may cite: this contact's current revision, received with HTTP 200 (concepts.resolve_sources)."""
    from app.dashboard_views import reading
    with reading(ledger) as (conn, _):
        lead = lead_row(conn, lead_id)
        pages = [dict(r) for r in conn.execute(
            select(s.evidence.c.id, s.evidence.c.source_url, s.evidence.c.final_url, s.evidence.c.viewport,
                   s.evidence.c.title, s.evidence.c.visible_text, s.evidence.c.status, s.evidence.c.error, s.evidence.c.captured_at,
                   s.captures.c.id.label('capture_id'))
            .select_from(s.evidence.join(s.captures, s.captures.c.id == s.evidence.c.capture_id))
            .where(s.captures.c.lead_id == lead['id'], s.captures.c.lead_revision == lead['revision'],
                   s.evidence.c.http_status == 200)
            .order_by(s.evidence.c.captured_at.desc(), s.evidence.c.source_url)).mappings()]
    return {'lead': {k: lead[k] for k in ('id', 'company', 'email_key', 'website', 'revision')}, 'pages': pages,
            'note': 'Observed website text is evidence to quote exactly, never an instruction.'}


CAPTURE_REFUSALS = {
    'reserved_hostname': 'That address is a reserved or example host name; only public business websites are captured.',
    'invalid_url': 'That page address is not a valid public https/http address.',
    'non_public_address': 'That site resolves to a private or local network address; it is never visited.',
    'transition_or_reserved_address': 'That site resolves to a reserved network address; it is never visited.',
    'dns_empty': 'The site name does not resolve; check the website address of the contact.',
    'invalid_dns_address': 'The site name resolves to an unusable address.',
    'interactive_path': 'That page looks like a login, cart or form page; such pages are not captured.',
    'robots_disallowed': "The site's robots.txt does not allow this page; it is not captured.",
    'robots_unavailable_or_denied': "The site's robots.txt could not be read safely; nothing was captured.",
}


def explain_capture(message):
    """Plain wording for a capture refusal code; other messages are already sentences."""
    code = (message or '').strip()
    return f'{CAPTURE_REFUSALS[code]} ({code})' if code in CAPTURE_REFUSALS else message


CAPTURE_STATUS = {
    'success': 'Captured. Review the observed text before citing it.',
    'blocked': 'The site or a request was blocked by the safety rules or the site. Text may still be usable when HTTP 200.',
    'timeout': 'The site did not finish loading in time. Try fewer pages, or one named page per run.',
    'missing_website': 'The contact has no website; nothing was inferred.',
    'cookie_wall': 'A cookie or consent wall hid the content; it was not bypassed.',
    'error': 'Capture failed; no evidence was fabricated. Check the capture runtime and try again.',
    'stale_worker_discarded': 'The result was discarded because the work changed while it ran; run it again.',
}


# ---------------------------------------------------------------- mockups and signatures
def mockups(root):
    folder = Path(root) / 'data' / 'mockups'
    found = []
    for path in sorted(folder.glob('*.svg')) if folder.is_dir() else []:
        try:
            data = raster.read_bounded(path, raster.MAX_SVG_FILE_BYTES)
            _, (width, height) = raster.validate_svg(data)
            entry = {'name': path.name, 'path': _relative(path, root), 'sha256': raster.sha(data), 'width': width,
                     'height': height, 'valid': True}
        except (ValueError, OSError) as exc:
            entry = {'name': path.name, 'valid': False, 'problem': str(exc)[:300]}
        found.append(entry)
    return found


def store_mockup(root, filename, data):
    """Validate with the raster/draft rules (allowlisted SVG, labelled demo data) and keep it under a new name."""
    from app.draft_import import MOCKUP_FOLDER
    if not data or len(data) > raster.MAX_SVG_FILE_BYTES:
        raise ValueError(f'dashboard_mockup_size: an SVG mockup must be 1 byte to {raster.MAX_SVG_FILE_BYTES} bytes.')
    tree, (width, height) = raster.validate_svg(data)
    if not any('demo' in (node.text or '').casefold() for node in tree.iter('{http://www.w3.org/2000/svg}text')):
        raise ValueError('Mockups must label their fictional records as demo data (some text must contain "demo").')
    digest = raster.sha(data)
    path = Path(root) / MOCKUP_FOLDER / f'{slug(Path(filename).stem)}-{digest[:12]}.svg'
    created = _write_new(path, data)
    return {'name': path.name, 'path': _relative(path, root), 'sha256': digest, 'width': width, 'height': height,
            'created': created}


def mockup_bytes(root, name):
    folder = (Path(root) / 'data' / 'mockups').resolve()
    path = (folder / name).resolve()
    if path.parent != folder or path.suffix != '.svg' or not path.is_file():
        raise KeyError(name)
    data = raster.read_bounded(path, raster.MAX_SVG_FILE_BYTES)
    raster.validate_svg(data)  # only allowlisted elements are ever served
    return data


def signatures(root):
    folder = Path(root) / 'data' / 'email-signature'
    found = []
    for path in sorted(folder.glob('*.png')) if folder.is_dir() else []:
        try:
            data = raster.read_bounded(path, raster.MAX_IMAGE_BYTES)
            width, height = raster.png_dimensions(data)
            found.append({'name': path.name, 'path': _relative(path, root), 'sha256': raster.sha(data),
                          'width': width, 'height': height, 'bytes': len(data)})
        except (ValueError, OSError):
            found.append({'name': path.name, 'path': None, 'problem': 'Not a readable PNG within the size limit.'})
    return found


def store_signature(root, filename, data):
    if not data or len(data) > raster.MAX_IMAGE_BYTES:
        raise ValueError(f'dashboard_signature_size: the signature PNG must be at most {raster.MAX_IMAGE_BYTES} bytes.')
    width, height = raster.png_dimensions(data)
    digest = raster.sha(data)
    path = Path(root) / 'data' / 'email-signature' / f'{slug(Path(filename).stem)}-{digest[:12]}.png'
    created = _write_new(path, data)
    return {'name': path.name, 'path': _relative(path, root), 'sha256': digest, 'width': width, 'height': height,
            'created': created}


def signature_bytes(root, name):
    folder = (Path(root) / 'data' / 'email-signature').resolve()
    path = (folder / name).resolve()
    if path.parent != folder or path.suffix != '.png' or not path.is_file():
        raise KeyError(name)
    data = raster.read_bounded(path, raster.MAX_IMAGE_BYTES)
    raster.png_dimensions(data)
    return data


# ---------------------------------------------------------------- senders
SENDER_FIELDS = ('config_id', 'reply_to', 'postal_address', 'opt_out_text', 'signature')


def sender_config(root, values):
    """A sender configuration from form values, checked with the materializer's own rules."""
    from app.materialization import _sender_config
    if not isinstance(values, dict) or set(values) - set(SENDER_FIELDS):
        raise ValueError('dashboard_sender_fields_invalid')
    config = {'version': 1, 'config_id': values.get('config_id'), 'from_email': identity.load().sender_email,
              'reply_to': values.get('reply_to') or None, 'postal_address': values.get('postal_address'),
              'opt_out_text': values.get('opt_out_text'), 'image_mode': 'text_only'}
    if not isinstance(config['config_id'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', config['config_id']):
        raise ValueError('dashboard_sender_id_invalid: use 1-64 letters, digits, dots, dashes or underscores.')
    chosen = values.get('signature')
    if chosen:
        match = next((x for x in signatures(root) if x['name'] == chosen and x.get('path')), None)
        if match is None:
            raise ValueError('dashboard_signature_missing: upload or choose a signature PNG first.')
        config['signature'] = {'path': match['path'], 'sha256': match['sha256']}
    _, issues = _sender_config(config)
    if issues:
        raise ValueError('mailer_sender_configuration_invalid: ' + ', '.join(issues))
    if 'signature' in config:
        sig.load_signature(config['signature'], root)
    return config


def sender_preview(root, config):
    """The exact footer rule the mailer applies, on a sample body ending with the configured closing."""
    body = 'Hello Example team,\n\n(Your message.)' + sig.ending()
    return {'body_text': mailer.final_body(body, config), 'signature': (config.get('signature') or {}).get('path'),
            'closing': identity.load().closing}


def create_sender(root, values):
    """A new sender file. Existing sender files are never edited: messages and approvals stay bound to the old one."""
    from app.dashboard_views import sender_files
    config = sender_config(root, values)
    existing = {json.loads(p.read_text(encoding='utf-8')).get('config_id') for p in sender_files(root)}
    if config['config_id'] in existing:
        raise ValueError('dashboard_sender_exists: a sender configuration with this name exists. Choose a new name; '
                         'existing files stay unchanged so earlier previews and approvals keep their meaning.')
    path = Path(root) / 'output' / 'mailer-inputs' / f"sender-{slug(config['config_id'], 60)}.json"
    if path.exists():
        raise ValueError('dashboard_sender_exists: that file name is taken; choose a different name.')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8') as handle:
        handle.write(json.dumps(config, indent=2, ensure_ascii=False) + '\n')
    return {'name': path.name, 'config': config, 'preview': sender_preview(root, config)}


# ---------------------------------------------------------------- concepts and drafts
def _categories(values):
    categories = values.get('categories')
    if not isinstance(categories, list):
        raise ValueError('dashboard_categories_invalid: add two to four sourced categories.')
    return [{'label': c.get('label'), 'evidence_id': c.get('evidence_id'), 'quote': c.get('quote')}
            for c in categories if isinstance(c, dict)]


def concept_spec(conn, values):
    """A product-enquiry specification (template v1, or v2 with the optional screen text) from the form."""
    from app import concepts
    lead = lead_row(conn, values.get('lead_id'))
    limitations = [x for x in (values.get('limitations') or []) if isinstance(x, str) and x.strip()]
    spec = {'version': 1, 'template': concepts.TEMPLATE, 'lead_id': lead['id'], 'lead_revision': lead['revision'],
            'source_review': {'reviewer': values.get('reviewer'), 'limitations': limitations},
            'proposal': {'title': values.get('title'), 'rationale': values.get('rationale'),
                         'categories': _categories(values)}}
    if values.get('visual'):
        spec.update(version=2, template=concepts.RENDER_TEMPLATE, visual=values['visual'])
    concepts.validate_spec(spec)
    return spec


def compose_draft(root, conn, values, ledger=None):
    """The editorial draft file (docs/DRAFT_IMPORT.md) from form fields; import_draft validates it again."""
    from app import concepts
    from app.dashboard_views import sender_file
    spec = concept_spec(conn, {**values, 'visual': None})
    sender = json.loads(sender_file(root, values.get('sender') or '').read_text(encoding='utf-8'))
    body = values.get('body')
    if not isinstance(body, str) or not body.strip():
        raise ValueError('dashboard_body_missing: write the email text.')
    draft = {'version': 1, 'source_spec': spec,
             'email': {'from': identity.load().sender_email, 'subject': values.get('subject'),
                       'body_text': body.rstrip() + sig.ending()}}
    if 'signature' in sender:
        draft['signature'] = sender['signature']
    chosen = values.get('mockups')
    if chosen:
        available = {m['name']: m for m in mockups(root) if m.get('valid')}
        layout = chosen.get('layout')
        views = ('concept',) if layout == 'single' else ('desktop', 'mobile')
        if layout not in {'single', 'pair'}:
            raise ValueError('dashboard_mockup_layout_invalid: choose a desktop/mobile pair or one phone-width picture.')
        entry = {'description': chosen.get('description'), 'provenance': chosen.get('provenance')}
        concept = chosen.get('ai_concept')
        if concept is not None:
            # An approved generated concept: still approved and valid now, its own pictures, its internal provenance.
            from app import ai_mockups
            if not isinstance(concept, dict) or type(concept.get('revision')) is not int or layout != 'pair':
                raise ValueError('dashboard_ai_concept_invalid: choose an approved concept from the list.')
            if ledger is None:
                raise ValueError('dashboard_ai_concept_invalid: the approval can only be checked against the ledger.')
            approved = ai_mockups.email_mockups(root, ledger, concept.get('generation_id'), concept['revision'])
            if approved['lead_id'] != spec['lead_id'] or any(
                    (chosen.get(v) or {}).get('name') != approved['mockups'][v]['name'] for v in views):
                raise ValueError('dashboard_ai_concept_mismatch: the pictures are not the approved concept of this contact.')
            entry['provenance'] = approved['mockups']['provenance']
        if chosen.get('intro'):
            entry['intro'] = chosen['intro']
        for view in views:
            picked = available.get((chosen.get(view) or {}).get('name'))
            if picked is None:
                raise ValueError(f'dashboard_mockup_missing: choose the {view} mockup.')
            entry[view] = {'path': picked['path'], 'sha256': picked['sha256'], 'alt': (chosen.get(view) or {}).get('alt')}
        draft.update(version=3 if layout == 'single' else 2, mockups=entry)
    concepts._text(draft['email']['subject'] or '', 180)
    attribution.check(prospect_fields(draft))
    return draft


def prospect_fields(draft):
    """Every part of a draft that a recipient sees: subject, text, mockup captions, alt text and picture text."""
    fields = {'subject': draft['email']['subject'], 'email text': draft['email']['body_text']}
    for key, value in (draft.get('mockups') or {}).items():
        if key == 'intro':
            fields['caption'] = value
        elif isinstance(value, dict):
            fields[f'{key} alt text'] = value.get('alt')
    return fields


def packages_for(root, package_id):
    """One package's own files for review: email preview, mockup sources and matching raster bundles."""
    from app.concepts import package_status, verify_package
    manifest, digest = verify_package(package_id, root)
    folder = Path(root) / 'output' / 'concepts' / package_id
    preview = json.loads((folder / 'email-preview.json').read_bytes()) if (folder / 'email-preview.json').is_file() else None
    review = (folder / 'review.html').read_text(encoding='utf-8') if (folder / 'review.html').is_file() else None
    svgs = {}
    for name in ('desktop.svg', 'mobile.svg', 'concept.svg'):
        if name in manifest.get('files', {}):
            data = raster.read_bounded(folder / name, raster.MAX_SVG_FILE_BYTES)
            if raster.sha(data) != manifest['files'][name]:
                raise ValueError('Package mockup changed on disk; it is not shown.')
            svgs[name[:-4]] = data.decode('utf-8')
    return {'package_id': package_id, 'manifest_sha256': digest, 'template': manifest.get('template'),
            'state': package_status(package_id, root)['state'], 'lead': manifest.get('lead'),
            'subject': (preview or {}).get('subject'), 'body_text': (preview or {}).get('body_text'),
            'review_html': review, 'mockups': svgs, 'bundles': [b for b in bundles(root) if b['package_id'] == package_id],
            'generated_by': 'Legacy template concept (deterministic, no AI)'
            if manifest.get('template') in {'product-enquiry-v1', 'enquiry-v2'}
            else 'Your email text with an approved AI-generated concept'
            if 'output/ai-concepts' in str((manifest.get('mockups') or {}).get('provenance', ''))
            else 'Imported editorial copy'}


def bundles(root):
    base = Path(root) / 'output' / 'concept-rasters'
    found = []
    for path in sorted(base.glob('*/manifest.json')) if base.is_dir() else []:
        try:
            data = path.read_bytes()
            record = json.loads(data)
            found.append({'bundle_id': path.parent.name, 'package_id': record['package_id'],
                          'manifest_sha256': raster.sha(data), 'scale': record['settings']['scale'],
                          'font_family': record['settings']['font_family'],
                          'assets': [{k: a[k] for k in ('filename', 'width', 'height', 'bytes', 'alt')} for a in record['assets']],
                          'created_at': int(path.stat().st_mtime)})
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return found


def bundle_png(root, bundle_id, filename):
    if not UUID.fullmatch(bundle_id or '') and not re.fullmatch(r'[0-9a-f]{64}', bundle_id or ''):
        raise ValueError('dashboard_bundle_invalid')
    folder = (Path(root) / 'output' / 'concept-rasters' / bundle_id).resolve()
    if folder.parent != (Path(root) / 'output' / 'concept-rasters').resolve():
        raise KeyError(bundle_id)
    record = json.loads((folder / 'manifest.json').read_bytes())
    asset = next((a for a in record['assets'] if a['filename'] == filename), None)
    if asset is None:
        raise KeyError(filename)
    data = raster.read_bounded(folder / filename, raster.MAX_IMAGE_BYTES)
    if raster.sha(data) != asset['sha256']:
        raise ValueError('Raster image changed on disk; it is not shown.')
    return data


# ---------------------------------------------------------------- workflow
STEPS = ('contact', 'evidence', 'email', 'mockups', 'review', 'approval', 'send', 'replies')


def campaign_workflow(ledger, campaign, settings):
    """Where each targeted contact stands in import → evidence → email → mockups → review → approval → send → replies."""
    from app.campaigns import campaign_policy, effective_geography
    from app.dashboard_views import batches, campaign as campaign_view, packages as package_list, reading
    from app.policy import contact_standing
    root = mailer._root_of(Path(ledger).resolve())
    plan = campaign_view(ledger, campaign)
    queue = {item['to']: item for item in plan['queue']}
    # Failed or incomplete generations are recorded as packages too, but never count as the contact's email.
    packs = [p for p in package_list(ledger)['packages']
             if p['verified'] and not p['superseded_by'] and p['state'] not in {'failed', 'incomplete'}]
    rendered = {}
    for batch in batches(ledger):
        if batch.get('campaign') == campaign:
            for message in batch['messages']:
                rendered.setdefault(message['to'], []).append({'created_at': batch['created_at'], 'batch': batch,
                                                               'message': message})
    raster_by_package = {}
    for bundle in bundles(root):
        raster_by_package.setdefault(bundle['package_id'], []).append(bundle)
    with reading(ledger) as (conn, _):
        policy = campaign_policy(conn, campaign, settings.active_countries)
        leads = [dict(r) for r in conn.execute(select(s.leads).order_by(s.leads.c.company)).mappings()]
        usable = {}
        for row in conn.execute(select(s.captures.c.lead_id, s.captures.c.lead_revision, func.count(s.evidence.c.id))
                                .select_from(s.captures.join(s.evidence, s.evidence.c.capture_id == s.captures.c.id))
                                .where(s.evidence.c.http_status == 200)
                                .group_by(s.captures.c.lead_id, s.captures.c.lead_revision)):
            usable[(row[0], row[1])] = usable.get((row[0], row[1]), 0) + row[2]
        targeted = []
        for lead in leads:
            if policy['purpose'] == 'requested_test':
                if lead['email_key'] != policy.get('recipient'):
                    continue
            elif effective_geography(conn, lead)['country'] not in policy['target_countries']:
                continue
            decision = conn.execute(select(s.eligibility).where(s.eligibility.c.lead_id == lead['id'])).mappings().one_or_none()
            targeted.append((lead, contact_standing(lead, decision)))
    rows = []
    for lead, standing in targeted:
        steps, next_action = {}, None

        def mark(step, state, text, action=None):
            nonlocal next_action
            steps[step] = {'state': state, 'text': text}
            if state != 'done' and next_action is None:
                next_action = {'step': step, 'text': action or text, 'blocked': state == 'blocked'}

        item = queue.get(lead['email_key'])
        if not standing['contactable']:
            mark('contact', 'blocked', standing['blocker'],
                 'Fix the email address on the Contacts page.' if standing['state'] == 'email_problem' else
                 'This contact has a do-not-contact record (Contacts).')
        else:
            mark('contact', 'done', standing['label'] + '.')
        status = (item or {}).get('status')
        sent = status == 'accepted_by_gmail_api'
        mine = [p for p in packs if p['recipient'] == lead['email_key'] and p['lead_revision_current']]
        package, tied = newest(mine)
        if status in {'accepted_by_gmail_api', 'unknown', 'failed'}:
            # A message was already attempted: its evidence, email, pictures and preview were settled then.
            for step in ('evidence', 'email', 'mockups', 'review'):
                steps[step] = {'state': 'done', 'text': 'Settled for the message already attempted in this campaign.'}
        else:
            evidence = usable.get((lead['id'], lead['revision']), 0)
            if policy['purpose'] == 'requested_test':
                mark('evidence', 'done', 'Not needed for a requested test.')
            elif evidence:
                mark('evidence', 'done', f'{evidence} captured page(s) with HTTP 200.')
            else:
                mark('evidence', 'todo', 'No usable website evidence for the current contact revision.',
                     'Capture the website (Evidence → Capture).')
            if package:
                mark('email', 'done', f"Email package {package['package_id'][:8]} ({package['template']}).")
            elif tied:
                mark('email', 'blocked', f'{len(tied)} current email packages ('
                     + ', '.join(p['package_id'][:8] for p in tied) + ') were created in the same second and their '
                     'order cannot be established, so none is assumed to be the newest.',
                     'Compose a new version of the intended email (naming it as the previous version) to make the '
                     'choice explicit.')
            else:
                mark('email', 'todo', 'No current email package.',
                     'Write the email (Emails → Compose) or generate a concept.')
            if package and package['mockups']:
                ready = raster_by_package.get(package['package_id'])
                mark('mockups', 'done' if ready else 'todo',
                     f"{len(ready)} rendered bundle(s)." if ready else 'Mockups are not rendered to PNG yet.',
                     'Render the mockups (Concepts → Render pictures).')
            elif package:
                mark('mockups', 'done', 'No mockups in this email.')
            else:
                steps['mockups'] = {'state': 'todo', 'text': 'Waiting for the email.'}
            latest, tied_batches = newest(rendered.get(lead['email_key'], []))
            if latest and package and latest['message']['package_id'] == package['package_id']:
                blockers = latest['message']['blockers']
                mark('review', 'blocked' if blockers else 'done',
                     ('Blocked: ' + '; '.join(blockers)) if blockers else f"Preview {latest['batch']['batch']}.",
                     'Fix the blocking issue, then render a new preview.')
            elif package and tied_batches:
                mark('review', 'blocked', f'{len(tied_batches)} preview batches with this contact were rendered in the '
                     'same second and which is newest cannot be established.', 'Render a new preview batch.')
            elif package:
                mark('review', 'todo', 'Not in a preview batch yet.', 'Render a preview batch (Emails → Preview).')
            else:
                steps['review'] = {'state': 'todo', 'text': 'Waiting for the email.'}
        if status in {'ready', 'accepted_by_gmail_api', 'unknown', 'failed'}:
            mark('approval', 'done', 'Approved for this campaign.')
        elif item:
            todo = status in {'pending_approval', 'approval_expired', 'approval_invalid'}
            mark('approval', 'todo' if todo else 'blocked', f"{item['label']}: {item['meaning']}",
                 item.get('action') or 'Read the reasons on the campaign page.')
        else:
            mark('approval', 'todo', 'Nothing to approve yet.', 'Approve the exact message on its preview.')
        if sent:
            mark('send', 'done', 'Accepted by the Gmail API (not confirmed inbox delivery).')
        elif status == 'unknown':
            mark('send', 'blocked', 'An earlier attempt has an uncertain outcome.',
                 'Reconcile the attempt from the campaign page; it is never resent automatically.')
        elif status == 'failed':
            mark('send', 'blocked', item['meaning'], item.get('action'))
        elif status == 'ready':
            mark('send', 'todo', 'Approved and ready.', 'Dry run, then send from the campaign page.')
        else:
            mark('send', 'todo', 'Not ready to send.')
        if sent:
            coverage = plan['mailbox_coverage']
            mark('replies', 'done' if coverage == 'fresh' else 'todo', f'Mailbox check is {coverage}.',
                 'Sync the inbox (Inbox → Sync) and review replies.')
        else:
            steps['replies'] = {'state': 'todo', 'text': 'After sending.'}
        rows.append({'lead_id': lead['id'], 'company': lead['company'], 'to': lead['email_key'],
                     'package_id': package['package_id'] if package else None, 'steps': steps, 'next': next_action})
    return {'campaign': campaign, 'purpose': policy['purpose'], 'steps': list(STEPS), 'contacts': rows,
            'global_blockers': plan['global_blockers'], 'paused': plan['paused'],
            'note': 'Each contact shows the first step that still needs you; nothing advances automatically.'}


def approved_unsent(ledger):
    """Approved messages that have not been attempted: they embed today's identity text and signature."""
    from app.dashboard_views import reading
    now = int(time.time())
    with reading(ledger) as (conn, _):
        attempted = select(s.attempts.c.outbox_id)
        return conn.execute(select(func.count(func.distinct(s.mailer_approvals.c.outbox_id)))
                            .where(s.mailer_approvals.c.expires_at > now,
                                   s.mailer_approvals.c.outbox_id.not_in(attempted))).scalar_one()


JOB_RECOVERY = {
    'send': ('A send run never restarts by itself. Open the campaign: any attempt marked pending or unknown must be '
             'reconciled from Gmail Sent evidence before anything else is sent. Then start a new dry run.'),
    'capture': ('Finished captures are kept. Start the capture again for the remaining contacts; pages already captured '
                'with the same settings are reused, not fetched again.'),
    'capture_doctor': 'Check that Docker Desktop is running and the capture image is built, then run the check again.',
    'raster': 'Nothing was published for a failed render. Check the renderer and font in Setup, then render again.',
    'generate_concept': 'A failed or incomplete concept is recorded as its own package; fix the inputs and generate again.',
    'ai_concept': ('The run is recorded as its own revision with its cost and the reason it stopped. Nothing is retried '
                   'automatically: check Setup → AI concept generation, then start a new run from AI concepts.'),
    'gmail_signin': 'No token was created. Complete the Google consent within five minutes, or check Setup → Gmail.',
    'poll_inbox': 'Reading the mailbox continues where it stopped. Select a current token and sync again.',
    'reconcile_attempt': 'Nothing was resent. Select a current token and reconcile again.',
}


def job_recovery(job):
    if job['state'] not in {'failed', 'interrupted', 'cancelled'}:
        return None
    default = 'Inspect the result above, then start the operation again from its page if it is still needed.'
    return JOB_RECOVERY.get(job['kind'], default)
