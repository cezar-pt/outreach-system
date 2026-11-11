"""Dashboard workflows beyond the mailer: setup, capture, concepts, mockups, senders and the campaign path.

Synthetic ledgers, a controlled capture renderer and stand-in helpers only; no network, Docker, Gmail or real records.
"""
import json
import sys
import threading
import time

import pytest
from sqlalchemy import select

from app import dashboard_workflow as flow, mailer, schema as s
from app.capture_runtime import RuntimeUnavailable
from app.dashboard import Dashboard
from app.db import make_engine
from test_capture_explicit import ControlledRenderer
from test_dashboard import TOKEN, Client
from test_mailer import EMAILS, QUOTE, ledger, render  # noqa: F401 - fixture

DESKTOP = ('<svg xmlns="http://www.w3.org/2000/svg" width="688" height="360" viewBox="0 0 688 360" role="img">'
           '<title>Proposed enquiry dashboard (demo data)</title><rect x="0" y="0" width="688" height="360" fill="#ffffff"/>'
           '<text x="40" y="110" font-family="Arial, sans-serif" font-size="14" fill="#333333">Demo data: Sample Customer'
           '</text></svg>')
MOBILE = DESKTOP.replace('688', '360')


@pytest.fixture
def board(ledger, tmp_path):
    """A dashboard on the synthetic ledger; capture probing off, optional stand-in sign-in helper."""
    static = tmp_path / 'static'
    (static / 'assets').mkdir(parents=True)
    (static / 'index.html').write_text('<!doctype html><title>bundle</title>', encoding='utf-8')
    started = []

    def start(**kwargs):
        dashboard = Dashboard(ledger.path, port=0, static_dir=static, login_token=TOKEN, probe_capture=False,
                              api_factory=lambda allow_send: ledger.api, **kwargs)
        server = dashboard.make_server()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        started.append(dashboard)
        return Client(dashboard).login()

    yield start
    for dashboard in started:
        dashboard.shutdown()


def run(client, path, body, expect=(200, 202)):
    status, job, _ = client.request('POST', path, body)
    assert status in expect, (path, status, job)
    final = client.dashboard.runner.wait(job['id'], 60)
    return {**final, **client.get(f"/api/jobs/{job['id']}")}


def lead_ids(ledger):
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        with engine.connect() as conn:
            return {r['email_key']: r['id'] for r in conn.execute(select(s.leads.c.id, s.leads.c.email_key)).mappings()}
    finally:
        engine.dispose()


def digest(path):
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------- setup and Gmail sign-in
def test_setup_lists_prerequisites_and_tokens_without_contents(board, ledger):
    folder = ledger.root / 'output/credentials'
    folder.mkdir(parents=True)
    (folder / 'mailer-20261030T100000Z.json').write_text(json.dumps(
        {'access_token': 'SYNTHETIC-TOKEN-VALUE-NEVER-SHOWN', 'expires_at': time.time() + 3600.5}))  # as the helper writes
    (folder / 'mailer-20261029T100000Z.json').write_text(json.dumps({'access_token': 'OLD', 'expires_at': 1}))
    client = board()
    setup = client.get('/api/setup')
    text = json.dumps(setup)
    assert 'SYNTHETIC-TOKEN-VALUE' not in text and str(folder) not in text
    assert [(t['name'], t['state']) for t in setup['tokens']] == [
        ('mailer-20261030T100000Z.json', 'valid'), ('mailer-20261029T100000Z.json', 'expired')]
    gmail = next(x for x in setup['items'] if x['key'] == 'gmail')
    assert gmail['state'] != 'ok' and not setup['signin_available'] and setup['ai_generation']['ready'] is False
    assert any('google-oauth-client.json' in a for a in gmail['actions'])
    # Selecting is by listed name only: no paths, no traversal.
    for name in ('../mail.db', 'C:/x/mailer-20261030T100000Z.json', 'mailer-x.json'):
        assert client.request('POST', '/api/setup/token', {'name': name})[0] == 400
    chosen = client.post('/api/setup/token', {'name': 'mailer-20261030T100000Z.json'})
    assert chosen['gmail_token_file']['state'] == 'valid' and 'SYNTHETIC' not in json.dumps(chosen)
    assert next(x for x in client.get('/api/setup')['items'] if x['key'] == 'gmail')['state'] == 'ok'
    # Without the helper environment and client file the sign-in job explains what is missing.
    failed = run(client, '/api/setup/signin', {'confirm': True})
    assert failed['state'] == 'failed' and 'signin_unavailable' in failed['error'] and failed['recovery']
    assert client.request('POST', '/api/setup/signin', {})[0] == 400  # needs explicit confirmation


def test_signin_helper_runs_fixed_command_logs_only_guidance_and_can_be_cancelled(board, ledger):
    script = ("import json,sys,time,pathlib;p=pathlib.Path('output/credentials');p.mkdir(parents=True,exist_ok=True);"
              "print('Opening Google consent. Select the configured account.');"
              "print('access_token=' + 'x'*50);"
              "(p/'mailer-20261030T120000Z.json').write_text(json.dumps({'access_token':'T','expires_at':int(time.time())+3600}));"
              "print('Token saved to output/credentials/mailer-20261030T120000Z.json.')")
    client = board(signin_command=[sys.executable, '-c', script])
    done = run(client, '/api/setup/signin', {'confirm': True})
    assert done['state'] == 'succeeded' and done['result']['token'] == 'mailer-20261030T120000Z.json'
    messages = [x['message'] for x in done['logs']]
    assert any('Opening Google consent' in m for m in messages) and not any('access_token' in m for m in messages)
    slow = board(signin_command=[sys.executable, '-c', 'import time; time.sleep(60)'])
    status, job, _ = slow.request('POST', '/api/setup/signin', {'confirm': True})
    time.sleep(1)
    slow.post(f"/api/jobs/{job['id']}/cancel")
    assert slow.dashboard.runner.wait(job['id'], 30)['state'] == 'cancelled'


def test_existing_sign_in_files_are_used_in_place_by_path(board, ledger, tmp_path):
    elsewhere = tmp_path / 'elsewhere'
    client_file = elsewhere / 'client.json'
    client_file.parent.mkdir()
    client_file.write_text(json.dumps({'installed': {'client_id': 'synthetic-id', 'client_secret': 'SYNTHETIC-CLIENT-VALUE',
                                                     'token_uri': 'https://oauth2.googleapis.com/token'}}))
    venv = elsewhere / 'oauth-venv'
    (venv / 'Lib' / 'site-packages' / 'google_auth_oauthlib').mkdir(parents=True)
    (venv / 'Scripts').mkdir()
    python = venv / 'Scripts' / 'python.exe'
    python.write_bytes(b'')
    other = elsewhere / 'other.json'
    other.write_text('{"web": {}}')
    script = ('import os,sys;print("client env " + ("matches" if os.environ.get("OUTREACH_OAUTH_CLIENT") == sys.argv[1] '
              'else "missing"));sys.exit(1)')
    client = board(signin_command=[sys.executable, '-c', script, str(client_file)])
    (ledger.root / 'scripts').mkdir(exist_ok=True)
    (ledger.root / 'scripts/gmail_readonly_oauth.py').write_text('# placeholder: the stand-in command runs instead\n')
    bare =elsewhere / 'bare-venv' / 'Scripts' / 'python.exe'  # an environment without the OAuth libraries
    bare.parent.mkdir(parents=True)
    bare.write_bytes(b'')
    for body in ({'oauth_client_file': str(other)}, {'oauth_client_file': 'client.json'},
                 {'oauth_client_file': str(elsewhere / 'absent.json')}, {'oauth_python': str(client_file)},
                 {'oauth_python': str(bare)}):
        assert client.request('PUT', '/api/config/dashboard', body)[0] == 400, body
    assert client.request('PUT', '/api/config/dashboard', {'oauth_client_file': str(client_file),
                                                           'oauth_python': str(python)})[0] == 200
    setup = client.get('/api/setup')
    assert setup['oauth'] == {'client_file': str(client_file), 'python': str(python)} and setup['signin_available']
    assert 'SYNTHETIC-CLIENT-VALUE' not in json.dumps(setup) and not (ledger.root / 'config/google-oauth-client.json').exists()
    # The sign-in helper receives the configured client location; the file stays where it is.
    failed = run(client, '/api/setup/signin', {'confirm': True})
    assert any('client env matches' in x['message'] for x in failed['logs']) and client_file.is_file()
    assert client.request('PUT', '/api/config/dashboard', {'oauth_client_file': None, 'oauth_python': None})[0] == 200
    assert client.get('/api/setup')['oauth'] == {'client_file': None, 'python': None}


# ---------------------------------------------------------------- website capture
def test_capture_job_runs_the_capture_services_for_selected_contacts(board, ledger, monkeypatch):
    import app.capture as service
    renderer = ControlledRenderer(texts={'https://business0.com/services/': 'We repair commercial refrigeration.'})
    monkeypatch.setattr(service, 'require_verified_runtime', lambda: renderer)
    ids = lead_ids(ledger)
    client = board()
    # Already captured with the same settings: reused, nothing fetched again.
    reused = run(client, '/api/captures', {'campaign': 'batch-1', 'lead_ids': [ids[EMAILS[0]]]})
    assert reused['state'] == 'succeeded' and not renderer.calls
    fresh = run(client, '/api/captures', {'campaign': 'batch-1', 'lead_ids': [ids[EMAILS[0]]], 'refresh': True})
    assert fresh['state'] == 'succeeded' and [c['status'] for c in fresh['result']['captures']] == ['success']
    named = run(client, '/api/captures', {'campaign': 'batch-1', 'lead_ids': [ids[EMAILS[0]]],
                                          'pages': ['https://business0.com/services/']})
    assert named['state'] == 'succeeded' and renderer.calls[-1][1] == ('https://business0.com/services/',)
    # Artifacts stay with the ledger's installation.
    assert list((ledger.root / 'output/captures').glob('*/manifest.json'))
    pages = client.get(f"/api/leads/{ids[EMAILS[0]]}/evidence")['pages']
    assert any(p['visible_text'] == 'We repair commercial refrigeration.' for p in pages)
    # Off-site pages and unbounded requests are refused with an explanation, before any capture.
    off = run(client, '/api/captures', {'campaign': 'batch-1', 'lead_ids': [ids[EMAILS[1]]],
                                        'pages': ['https://unrelated.com/x/']})
    assert off['state'] == 'failed' and "own website" in off['error']
    reserved = run(client, '/api/captures', {'campaign': 'batch-1', 'lead_ids': [ids[EMAILS[1]]],
                                             'pages': ['https://unrelated.example.net/']})
    assert reserved['state'] == 'failed' and 'reserved or example host' in reserved['error']
    assert client.request('POST', '/api/captures', {'campaign': 'batch-1', 'lead_ids': list(ids.values()) + [ids[EMAILS[0]]]})[0] == 400
    assert client.request('POST', '/api/captures', {'campaign': 'batch-1', 'lead_ids': [ids[EMAILS[0]], ids[EMAILS[1]]],
                                                    'pages': ['https://business0.com/a/']})[0] == 400


def test_capture_without_verified_runtime_and_cancellation_between_contacts(board, ledger, monkeypatch):
    import app.capture as service

    def missing():
        raise RuntimeUnavailable('External capture is disabled until the capture check succeeds.')
    monkeypatch.setattr(service, 'require_verified_runtime', missing)
    ids = lead_ids(ledger)
    client = board()
    failed = run(client, '/api/captures', {'campaign': 'batch-1', 'lead_ids': [ids[EMAILS[0]]], 'refresh': True})
    assert failed['state'] == 'failed' and 'capture check' in failed['error'] and 'Finished captures' in failed['recovery']
    gate, entered = threading.Event(), threading.Event()

    class Slow(ControlledRenderer):
        def render(self, url, settings, broker, heartbeat=lambda: True):
            entered.set()
            gate.wait(20)
            return super().render(url, settings, broker, heartbeat)
    slow = Slow()
    monkeypatch.setattr(service, 'require_verified_runtime', lambda: slow)
    status, job, _ = client.request('POST', '/api/captures', {'campaign': 'batch-1', 'refresh': True,
                                                              'lead_ids': [ids[EMAILS[1]], ids[EMAILS[2]]]})
    assert entered.wait(20)
    client.post(f"/api/jobs/{job['id']}/cancel")
    gate.set()
    final = client.dashboard.runner.wait(job['id'], 30)
    assert final['state'] == 'cancelled' and [c[0] for c in slow.calls] == ['https://business1.com/']


# ---------------------------------------------------------------- concepts, mockups and pictures
def concept_values(ids, **changes):
    return {'lead_id': ids[EMAILS[0]], 'reviewer': 'Synthetic reviewer', 'limitations': ['Synthetic capture text only.'],
            'title': 'Equipment enquiry', 'rationale': 'A proposed structured enquiry.', **changes,
            'categories': changes.get('categories') or [
                {'label': 'commercial refrigeration', 'evidence_id': changes.get('evidence'), 'quote': QUOTE},
                {'label': 'cooking equipment', 'evidence_id': changes.get('evidence'), 'quote': QUOTE}]}


def test_concept_generation_mockup_pictures_and_preview_batch(board, ledger):
    ids = lead_ids(ledger)
    client = board()
    page = client.get(f"/api/leads/{ids[EMAILS[0]]}/evidence")['pages'][0]
    values = concept_values(ids, evidence=page['id'])
    values.pop('evidence')
    # The label must appear in its quotation: refused before any job.
    bad = {**values, 'categories': [{**values['categories'][0], 'label': 'bakery'}, values['categories'][1]]}
    assert client.request('POST', '/api/concepts', {'values': bad})[0] == 400
    made = run(client, '/api/concepts', {'values': values})
    assert made['state'] == 'succeeded', made
    package = client.get(f"/api/packages/{made['result']['package_id']}")
    assert set(package['mockups']) == {'desktop', 'mobile'} and package['generated_by'].startswith('Legacy template')
    assert package['subject'] and package['body_text']
    # A quotation that is not on the page yields an explained failure, never an invented visual.
    wrong = {**values, 'categories': [{**c, 'quote': c['label'] + ' (not on the page)'} for c in values['categories']]}
    missing = run(client, '/api/concepts', {'values': wrong})
    assert missing['state'] == 'failed' and 'exact' in missing['error']
    fonts = client.get('/api/bundles')['fonts']
    assert client.request('POST', f"/api/packages/{made['result']['package_id']}/pictures", {'font': 'no-such-font'})[0] == 400
    if not fonts or not flow.renderer_status()['installed']:
        pytest.skip('No local renderer or font for the picture step on this machine.')
    pictures = run(client, f"/api/packages/{made['result']['package_id']}/pictures", {'font': fonts[0]['id'], 'scale': 1})
    assert pictures['state'] == 'succeeded', pictures
    bundle = pictures['result']
    status, png, response = client.request('GET', f"/api/bundles/{bundle['bundle_id']}/desktop.png")
    assert status == 200 and png.startswith(b'\x89PNG') and response.getheader('Content-Type') == 'image/png'
    # The preview batch binds the package's own pictures.
    sender = (ledger.root / 'output/mailer-inputs/sender.json')
    sender.parent.mkdir(parents=True, exist_ok=True)
    sender.write_text(json.dumps(ledger.sender))
    rendered = run(client, '/api/batches', {'campaign': 'batch-1', 'sender': 'sender.json',
                                           'packages': [made['result']['package_id']],
                                           'rasters': {made['result']['package_id']:
                                                       f"{bundle['bundle_id']}:{bundle['manifest_sha256']}"}})
    assert rendered['state'] == 'succeeded', rendered
    workflow = client.get('/api/campaigns/batch-1/workflow')
    row = next(r for r in workflow['contacts'] if r['to'] == EMAILS[0])
    assert row['steps']['mockups']['state'] == 'done' and row['package_id'] == made['result']['package_id']


def test_same_second_packages_follow_publication_order_or_are_reported_ambiguous(board, ledger, monkeypatch):
    """Random package IDs are not chronological: same-second packages are ordered by publication number only."""
    from app import concepts
    ids = lead_ids(ledger)
    client = board()
    page = client.get(f"/api/leads/{ids[EMAILS[0]]}/evidence")['pages'][0]
    values = concept_values(ids, evidence=page['id'])
    values.pop('evidence')
    second = int(time.time()) + 5  # later than the fixture's package, identical for both new ones
    original = concepts._base_manifest
    monkeypatch.setattr(concepts, '_base_manifest', lambda *a, **k: {**original(*a, **k), 'created_at': second})
    made = [run(client, '/api/concepts', {'values': values})['result']['package_id'] for _ in range(2)]

    def row():
        workflow = client.get('/api/campaigns/batch-1/workflow')
        return next(r for r in workflow['contacts'] if r['to'] == EMAILS[0])
    manifests = {p: json.loads((ledger.root / 'output/concepts' / p / 'manifest.json').read_bytes()) for p in made}
    assert manifests[made[1]]['publication_sequence'] > manifests[made[0]]['publication_sequence']
    # Whatever the UUIDs, the later publication is the contact's package.
    for _ in range(3):
        assert row()['package_id'] == made[1] and row()['steps']['email']['state'] == 'done'
    listed = [p['package_id'] for p in client.get('/api/packages')['packages'] if p['package_id'] in made]
    assert listed == [made[1], made[0]]
    # A same-second package without a publication number (published before it existed) cannot be ordered:
    # the workflow says so instead of picking one.
    path = ledger.root / 'output/concepts' / made[0] / 'manifest.json'
    del manifests[made[0]]['publication_sequence']
    path.write_bytes(json.dumps(manifests[made[0]], indent=2, sort_keys=True).encode())
    ambiguous = row()
    assert ambiguous['package_id'] is None and ambiguous['steps']['email']['state'] == 'blocked'
    assert 'same second' in ambiguous['steps']['email']['text'] and made[0][:8] in ambiguous['steps']['email']['text']
    # A later package settles it without rewriting either record.
    monkeypatch.setattr(concepts, '_base_manifest', lambda *a, **k: {**original(*a, **k), 'created_at': second + 1})
    later = run(client, '/api/concepts', {'values': values})['result']['package_id']
    assert row()['package_id'] == later


def test_same_second_preview_batches_are_reported_ambiguous(board, ledger, monkeypatch):
    from app import dashboard_views
    package = ledger.packages[EMAILS[0]]
    fake = [{'batch': name, 'campaign': 'batch-1', 'created_at': 100, 'messages': [
        {'to': EMAILS[0], 'package_id': package, 'blockers': blockers}]} for name, blockers in (('a', []), ('b', ['x']))]
    monkeypatch.setattr(dashboard_views, 'batches', lambda path: fake)
    client = board()
    row = next(r for r in client.get('/api/campaigns/batch-1/workflow')['contacts'] if r['to'] == EMAILS[0])
    assert row['package_id'] == package and row['steps']['review']['state'] == 'blocked'
    assert 'same second' in row['steps']['review']['text']
    fake[1]['created_at'] = 101
    row = next(r for r in client.get('/api/campaigns/batch-1/workflow')['contacts'] if r['to'] == EMAILS[0])
    assert row['steps']['review']['text'] == 'Blocked: x'


def test_newest_rule_never_orders_by_identifier():
    from app.concepts import newest
    assert newest([]) == (None, [])
    a, b = {'id': 'f', 'created_at': 10, 'publication_sequence': 1}, {'id': 'a', 'created_at': 10, 'publication_sequence': 2}
    assert newest([a, b]) == (b, []) and newest([b, a]) == (b, [])
    assert newest([a, {'id': 'z', 'created_at': 9, 'publication_sequence': 9}]) == (a, [])
    old = {'id': '0', 'created_at': 10}
    assert newest([a, old]) == (None, [a, old])
    assert newest([a, {**b, 'publication_sequence': 1}])[0] is None
    assert newest([old, {'id': '1', 'created_at': 11}])[0]['id'] == '1'


def test_mockup_upload_validation_and_compose_with_mockups(board, ledger):
    client = board()
    status, value, _ = client.request('PUT', '/api/mockups?filename=desk.svg', raw=DESKTOP.encode())
    assert status == 200 and value['path'].startswith('data/mockups/') and value['width'] == 688
    again = client.request('PUT', '/api/mockups?filename=desk.svg', raw=DESKTOP.encode())[1]
    assert again['name'] == value['name'] and not again['created']
    mobile = client.request('PUT', '/api/mockups?filename=phone.svg', raw=MOBILE.encode())[1]
    for unsafe in (DESKTOP.replace('Demo data', 'Customer'), DESKTOP.replace('<title>', '<script>x</script><title>'),
                   'not svg'):
        assert client.request('PUT', '/api/mockups?filename=x.svg', raw=unsafe.encode())[0] == 400
    status, svg, response = client.request('GET', f"/api/mockups/{value['name']}")
    assert status == 200 and response.getheader('Content-Type') == 'image/svg+xml'
    assert "default-src 'none'" in response.getheader('Content-Security-Policy')
    assert client.request('GET', '/api/mockups/..%2Fmail.db')[0] in (400, 404)
    sender = ledger.root / 'output/mailer-inputs/sender.json'
    sender.parent.mkdir(parents=True, exist_ok=True)
    sender.write_text(json.dumps(ledger.sender))
    ids = lead_ids(ledger)
    page = client.get(f"/api/leads/{ids[EMAILS[1]]}/evidence")['pages'][0]
    values = {**concept_values(ids, evidence=page['id']), 'lead_id': ids[EMAILS[1]], 'sender': 'sender.json',
              'subject': 'Equipment enquiries for Business 1',
              'body': 'Hello Business 1 team,\n\nYour website lists commercial refrigeration and cooking equipment.',
              'mockups': {'layout': 'pair', 'description': 'An enquiry screen.', 'provenance': 'Drawn by the operator.',
                          'desktop': {'name': value['name'], 'alt': 'Enquiry screen, desktop (demo data)'},
                          'mobile': {'name': mobile['name'], 'alt': 'Enquiry screen, mobile (demo data)'}}}
    values.pop('evidence')
    made = run(client, '/api/drafts/compose', {'values': values})
    assert made['state'] == 'succeeded', made
    package = client.get(f"/api/packages/{made['result']['package_id']}")
    assert set(package['mockups']) == {'desktop', 'mobile'} and package['body_text'].startswith('Hello Business 1 team')
    # The configured closing is added once, never typed by hand.
    from app.signature import ending
    assert package['body_text'].endswith(ending()) and package['body_text'].count(ending()) == 1
    missing = {**values, 'mockups': {**values['mockups'], 'mobile': {'name': 'absent.svg', 'alt': 'x demo'}}}
    assert client.request('POST', '/api/drafts/compose', {'values': missing})[0] == 400


# ---------------------------------------------------------------- senders and identity edits
def test_sender_files_are_created_never_edited_and_approvals_stay_bound(board, ledger):
    client = board()
    png = (ledger.root / 'data/email-signature/synthetic.png').read_bytes()
    uploaded = client.request('PUT', '/api/signatures?filename=banner.png', raw=png)[1]
    assert uploaded['path'].startswith('data/email-signature/') and uploaded['sha256'] == digest(
        ledger.root / 'data/email-signature/synthetic.png')
    assert client.request('PUT', '/api/signatures?filename=x.png', raw=b'not a png')[0] == 400
    values = {'config_id': 'spring', 'reply_to': '', 'postal_address': '1 Synthetic Street, Example City',
              'opt_out_text': 'Reply to opt out of further messages.', 'signature': uploaded['name']}
    preview = client.post('/api/senders/preview', {'values': values})
    assert '1 Synthetic Street' in preview['preview']['body_text'] and not list(
        (ledger.root / 'output/mailer-inputs').glob('sender-*.json'))
    assert client.request('POST', '/api/senders/preview', {'values': {**values, 'postal_address': ''}})[0] == 400
    created = client.post('/api/senders', {'values': values})
    path = ledger.root / 'output/mailer-inputs' / created['name']
    before = path.read_bytes()
    status, value, _ = client.request('POST', '/api/senders', {'values': {**values, 'postal_address': 'Changed'}})
    assert status == 400 and 'exists' in value['error'] and path.read_bytes() == before
    listed = client.get('/api/senders')['senders']
    assert [x['valid'] for x in listed if x['name'] == created['name']] == [True]
    # An approval made with one sender file is untouched by creating another.
    from test_mailer import approve_all
    approve_all(ledger, EMAILS[:1])
    plan = client.post('/api/campaigns/batch-1/dry-run', {'limit': 5})
    stored = mailer.status(ledger.path)
    client.post('/api/senders', {'values': {**values, 'config_id': 'summer', 'postal_address': '2 Other Street'}})
    assert client.post('/api/campaigns/batch-1/dry-run', {'limit': 5}) == plan and mailer.status(ledger.path) == stored


def test_identity_edit_that_changes_message_text_needs_acknowledgement(board, ledger, business_identity):
    from test_mailer import approve_all
    approve_all(ledger, EMAILS[:1])
    client = board()
    config = client.get('/api/config')
    values = dict(config['identity'])
    sha = config['business_config']['sha256']
    status, value, _ = client.request('PUT', '/api/config/business',
                                      {'expected_sha256': sha, 'values': {**values, 'sign_off': 'Warm regards,'}})
    assert status == 409 and '1 approved message' in value['error']
    assert json.loads(business_identity.read_text())['sign_off'] != 'Warm regards,'
    status, value, _ = client.request('PUT', '/api/config/business', {'expected_sha256': sha, 'acknowledge_reapproval': True,
                                                                      'values': {**values, 'sign_off': 'Warm regards,'}})
    assert status == 200
    # The stored message is never rewritten: it now fails closed until it is rendered and approved again.
    queue = {x['to']: x for x in client.get('/api/campaigns/batch-1')['queue']}
    assert queue[EMAILS[0]]['status'] != 'ready'


# ---------------------------------------------------------------- campaign workflow and eligibility
def test_campaign_workflow_shows_next_action_and_specific_blockers(board, ledger):
    client = board()
    ids = lead_ids(ledger)
    workflow = client.get('/api/campaigns/batch-1/workflow')
    rows = {r['to']: r for r in workflow['contacts']}
    assert set(rows) == set(EMAILS) and workflow['steps'][0] == 'contact'
    assert rows[EMAILS[0]]['steps']['evidence']['state'] == 'done'
    assert rows[EMAILS[0]]['next']['step'] == 'review'
    # Holding a contact blocks it at the first step, with the reason.
    assert client.request('POST', f"/api/leads/{ids[EMAILS[2]]}/eligibility", {'decision': 'maybe'})[0] == 400
    client.post(f"/api/leads/{ids[EMAILS[2]]}/eligibility", {'decision': 'held', 'reason': 'Asked to wait',
                                                              'evidence': 'Phone call', 'reviewer': 'Synthetic operator'})
    row = next(r for r in client.get('/api/campaigns/batch-1/workflow')['contacts'] if r['to'] == EMAILS[2])
    assert row['next'] == {'step': 'contact', 'blocked': True,
                           'text': 'This contact has a do-not-contact record (Contacts).'}
    assert row['steps']['contact'] == {'state': 'blocked', 'text': 'Eligibility held: Asked to wait'}
    from test_mailer import approve_all, send
    approve_all(ledger, EMAILS[:1])
    row = next(r for r in client.get('/api/campaigns/batch-1/workflow')['contacts'] if r['to'] == EMAILS[0])
    assert row['steps']['approval']['state'] == 'done' and row['next']['step'] == 'send'
    # After a (mocked) send, newer packages for that contact never pull it back to preview: replies come next.
    mailer.resume(ledger.path, 'Synthetic operator', 'Synthetic send')
    assert send(ledger, 1)['outcomes']['accepted'] == 1
    row = next(r for r in client.get('/api/campaigns/batch-1/workflow')['contacts'] if r['to'] == EMAILS[0])
    assert row['steps']['send']['state'] == 'done' and 'not confirmed inbox delivery' in row['steps']['send']['text']
    assert all(row['steps'][s]['state'] == 'done' for s in ('evidence', 'email', 'mockups', 'review', 'approval'))
    # The send run read the mailbox first, so the reply check is current and nothing is left to do.
    assert row['steps']['replies'] == {'state': 'done', 'text': 'Mailbox check is fresh.'} and row['next'] is None
