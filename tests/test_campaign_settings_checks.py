"""Three campaign settings and checks of the simplified dashboard, with synthetic data and mocked Gmail only:

1. A failed mailbox check never leaves a campaign silently "preparing": a configuration or sign-in problem shows
   "needs attention" with the correction and is not retried until the operator asks (Check Gmail again or Resume);
   a temporary failure retries with the bounded backoff (a new job each time, never the same failed one) and says so.
2. The campaign's send interval: 60 s for a new email campaign unless the operator's latest campaign says otherwise,
   changed on the campaign page through the existing policy activation, saved policies untouched.
3. The optional AI-assisted mode needs a positioning on a new installation; an installation that already generated AI
   concepts keeps its built-in sentence word for word; the AI page saves it with the identity file's own rules."""
import json
from types import SimpleNamespace

import pytest

from app import ai_provider, automation, campaign_flow, identity
from synthetic_identity import NORTHWIND, write_identity
from test_automation import CAMPAIGN, CLOCK, clock, sends  # noqa: F401 - fixtures
from test_email_only import T0, TEMPLATE, email_world, template_policy  # noqa: F401 - fixtures
from test_mailer import ledger  # noqa: F401 - fixture
from test_simple_dashboard import OWNER, create, ready_email, row, started, upload
from test_visual_email import fonts  # noqa: F401 - fixture

OTHER_ACCOUNT = 'someone.else@other-mailbox.example.net'


def tick(dashboard, now, rounds=60):
    """Scheduler ticks at one time, like test_automation.drive, but failed jobs are allowed and returned."""
    CLOCK['now'] = now
    ran = []
    for _ in range(rounds):
        jobs = dashboard.automation_tick(now)
        if not jobs:
            break
        for job in jobs:
            final = dashboard.runner.wait(job['id'], 120)
            ran.append((job['kind'], final['state'], job.get('idempotency_key')))
    return ran


class HTTPFailure(Exception):
    """What the Google client raises: an HTTP status on .resp (GmailAPI turns it into GmailAPIError)."""

    def __init__(self, status):
        super().__init__(f'HTTP {status}')
        self.resp = SimpleNamespace(status=status)


def profile(box, address=None, status=None):
    def answer(_):
        if status is not None:
            raise HTTPFailure(status)
        return {'emailAddress': address or 'hello@northwind.example.org', 'historyId': '10'}
    box.handlers[(None, 'getProfile')] = answer


def started_campaign(email_world):  # noqa: F811
    dashboard, client = email_world['start']()
    client.post(f'/api/automation/{CAMPAIGN}/templates', {**TEMPLATE, 'operator': 'Synthetic owner'})
    client.post('/api/automation', template_policy(email_world))
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    return dashboard, client


def page(client):
    return client.get(f'/api/mail-campaigns/{CAMPAIGN}')


# ---------------------------------------------------------------- 1. the first mailbox check
def test_a_wrong_mailbox_account_needs_attention_is_not_retried_and_continues_after_check_gmail_again(email_world):
    box = email_world['ledger'].box
    dashboard, client = started_campaign(email_world)
    profile(box, OTHER_ACCOUNT)
    ran = tick(dashboard, T0)
    assert [(k, s) for k, s, _ in ran] == [('auto_mailbox', 'failed')]
    failed_key = ran[0][2]
    shown = page(client)
    assert shown['status'] == 'attention' and shown['attention_kind'] == 'mailbox'
    assert 'not the sending address' in shown['attention'] and 'Check Gmail again' in shown['attention']
    assert 'Preparing emails;' not in shown['waiting']
    listed = next(x for x in client.get('/api/mail-campaigns')['campaigns'] if x['campaign'] == CAMPAIGN)
    assert listed['status_label'] == campaign_flow.STATUS_LABEL['attention']
    # A problem no retry can fix is not retried: no new job at any later time, no contact touched.
    before = {x['lead_id']: (x['status'], x['stage'], x['attempts']) for x in dashboard.automation.leads(CAMPAIGN)}
    for later in (T0 + 61, T0 + 600, T0 + 7200):
        assert tick(dashboard, later) == []
    assert {x['lead_id']: (x['status'], x['stage'], x['attempts']) for x in dashboard.automation.leads(CAMPAIGN)} == before
    assert sends(box) == 0
    # The operator connects the right account and presses Check Gmail again: a new read, then the campaign goes on.
    profile(box)
    released = client.post(f'/api/mail-campaigns/{CAMPAIGN}/check-mailbox', {'operator': 'Synthetic owner'})
    assert released['released'] == [CAMPAIGN]
    ran = tick(dashboard, T0 + 7300)
    mail_jobs = [(s, key) for kind, s, key in ran if kind == 'auto_mailbox']
    assert mail_jobs and mail_jobs[0][0] == 'succeeded' and mail_jobs[0][1] != failed_key
    for step in range(12):
        tick(dashboard, T0 + 7400 + step * 100)
    assert sends(box) == 5 and len(set(box.recipients())) == 5  # every contact once
    assert page(client)['status'] != 'attention'


def test_resume_also_schedules_a_new_check_after_the_correction(email_world):
    box = email_world['ledger'].box
    dashboard, client = started_campaign(email_world)
    profile(box, status=401)
    tick(dashboard, T0)
    shown = page(client)
    assert shown['attention_kind'] == 'mailbox' and 'HTTP 401' in shown['attention']
    assert tick(dashboard, T0 + 3600) == []
    profile(box)
    client.post(f'/api/automation/{CAMPAIGN}/pause', {'operator': 'Synthetic owner'})
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner'})
    ran = tick(dashboard, T0 + 3700)
    assert ran[0][:2] == ('auto_mailbox', 'succeeded')
    assert page(client)['attention_kind'] is None


def test_a_temporary_gmail_failure_retries_with_the_bounded_backoff_and_says_so(email_world):
    box = email_world['ledger'].box
    dashboard, client = started_campaign(email_world)
    profile(box, status=503)
    keys, now = [], T0
    for failure in range(1, 6):
        # Preparation goes on meanwhile (it needs no Gmail); reading and sending wait for Gmail.
        ran = [x for x in tick(dashboard, now) if x[0] in ('auto_mailbox', 'auto_send')]
        assert [(k, s) for k, s, _ in ran] == [('auto_mailbox', 'failed')], (failure, ran)
        keys.append(ran[0][2])
        state = dashboard.automation.mailbox_state()
        assert state['failures'] == failure
        delay = state['backoff_until'] - now
        assert delay == min(automation.BACKOFF_MAX, automation.BACKOFF_BASE * 2 ** (failure - 1))
        assert [x for x in tick(dashboard, now + delay - 1) if x[0] in ('auto_mailbox', 'auto_send')] == []
        shown = page(client)  # no duplicate job while the backoff runs; the page names the Gmail wait
        assert 'Gmail' in shown['waiting'] and sends(box) == 0
        if failure < automation.MAILBOX_ATTENTION_FAILURES:
            assert shown['status'] == 'running' and shown['attention'] is None
        now += delay
    assert len(set(keys)) == 5  # a new job each time, never the same failed one again
    shown = page(client)
    assert shown['status'] == 'attention' and 'failed 5 times in a row' in shown['attention']
    assert shown['attention_kind'] is None  # temporary: no operator action needed, retries continue
    profile(box)
    ran = [x for x in tick(dashboard, now) if x[0] == 'auto_mailbox']
    assert ran[0][:2] == ('auto_mailbox', 'succeeded')
    for step in range(12):
        tick(dashboard, now + 100 + step * 100)
    assert sends(box) == 5 and len(set(box.recipients())) == 5
    assert dashboard.automation.mailbox_state()['failures'] == 0


def test_a_later_sign_in_rejection_stops_reading_and_sending_until_corrected_and_keeps_progress(email_world):
    box = email_world['ledger'].box
    dashboard, client = started_campaign(email_world)
    tick(dashboard, T0)
    tick(dashboard, T0 + 100)
    sent_before = sends(box)
    assert sent_before >= 1
    progress = {x['lead_id']: x['status'] for x in dashboard.automation.leads(CAMPAIGN)}
    profile(box, status=401)
    ran = []
    for step in range(2, 40):  # until a read fails (the next scheduled mailbox read)
        ran = tick(dashboard, T0 + step * 100)
        if any(k == 'auto_mailbox' and s == 'failed' for k, s, _ in ran):
            break
    assert page(client)['attention_kind'] == 'mailbox'
    frozen = sends(box)
    for step in range(40, 50):
        assert all(k != 'auto_mailbox' and k != 'auto_send' for k, _, _ in tick(dashboard, T0 + step * 100))
    assert sends(box) == frozen
    sent_ids = {k for k, v in progress.items() if v == 'sent'}
    assert all(dashboard.automation.lead(CAMPAIGN, k)['status'] == 'sent' for k in sent_ids)
    profile(box)
    client.post(f'/api/mail-campaigns/{CAMPAIGN}/check-mailbox', {'operator': 'Synthetic owner'})
    for step in range(50, 70):
        tick(dashboard, T0 + step * 100)
    assert sends(box) == 5 and len(set(box.recipients())) == 5  # nothing sent twice


# ---------------------------------------------------------------- 2. the send interval
def test_a_new_email_campaign_sends_every_60_seconds_and_the_page_changes_the_interval(email_world):  # noqa: F811
    dashboard, client = started(email_world)
    first = create(dashboard, client, upload(client, [row(1), row(2)], 'first.csv'), 'first-batch')
    assert first['campaign'] == 'first-batch'
    detail = ready_email(dashboard, client, 'first-batch')
    assert detail['policy']['limits']['min_interval_seconds'] == campaign_flow.EMAIL_SEND_INTERVAL == 60
    version = detail['policy']['version']
    # The campaign page saves the interval through the existing activation: a new settings version, nothing else.
    body = {'mode': 'template_email', 'confirm_campaign': 'first-batch', 'template_version': 1,
            'limits': {'min_interval_seconds': 45}}
    saved = client.post('/api/automation/first-batch/activate', body)
    assert saved['version'] == version + 1 and saved['limits']['min_interval_seconds'] == 45
    assert saved['limits']['daily_sends'] == detail['policy']['limits']['daily_sends']
    assert saved['template'] == dashboard.automation.policy('first-batch', version)['template']
    status, refused, _ = client.request('POST', '/api/automation/first-batch/activate',
                                        {**body, 'limits': {'min_interval_seconds': 5}})
    assert status == 400 and dashboard.automation.policy('first-batch')['version'] == version + 1
    client.post('/api/automation/first-batch/start', {'operator': OWNER})
    status, refused, _ = client.request('POST', '/api/automation/first-batch/activate', body)
    assert status in (400, 409) and 'pause' in json.dumps(refused).lower()
    # A later campaign starts with the operator's latest setting; the first campaign's saved settings stay.
    create(dashboard, client, upload(client, [row(3)], 'second.csv'), 'second-batch')
    second = ready_email(dashboard, client, 'second-batch')
    assert second['policy']['limits']['min_interval_seconds'] == 45
    assert dashboard.automation.policy('first-batch', version)['limits']['min_interval_seconds'] == 60
    pacing = client.get('/api/mailer/pacing')  # what the page uses to explain a slower mailbox pacing
    assert {'window_limit', 'window_seconds'} <= set(pacing['limits'])


def test_existing_campaign_intervals_are_kept_and_new_ones_copy_the_latest(email_world):  # noqa: F811
    dashboard, client = started(email_world)
    client.post(f'/api/automation/{CAMPAIGN}/templates', {**TEMPLATE, 'operator': OWNER})
    client.post('/api/automation', template_policy(email_world, min_interval_seconds=600))
    assert campaign_flow.default_limits(dashboard.automation)['min_interval_seconds'] == 600
    assert dashboard.automation.policy(CAMPAIGN)['limits']['min_interval_seconds'] == 600


# ---------------------------------------------------------------- 3. the optional AI positioning
AI_CONFIG = {'version': 2, 'provider': 'gemini', 'tier': 'free', 'text_model': 'gemini-3.5-flash-lite',
             'thinking_level': 'medium', 'image_model': None, 'api_key_env': 'SYNTHETIC_AI_KEY_FOR_TESTS',
             'mockup_renderer': 'html',
             'limits': json.loads((identity.ROOT / 'config/ai.example.json').read_text(encoding='utf-8'))['limits']}


@pytest.fixture
def ai_root(tmp_path, monkeypatch):
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config/ai.json').write_text(json.dumps(AI_CONFIG), encoding='utf-8')
    monkeypatch.setenv('SYNTHETIC_AI_KEY_FOR_TESTS', 'AQ' + '.SYNTHETIC-NOT-A-KEY-0123456789')
    monkeypatch.setattr(ai_provider, 'sdk_installed', lambda: True)
    return tmp_path


def test_a_new_installation_needs_a_positioning_before_the_ai_mode_and_never_defaults_to_a_software_studio(ai_root):
    assert identity.positioning_state(ai_root) == 'missing'
    state = ai_provider.status(ai_root)
    assert not state['ready'] and state['positioning'] == 'missing'
    assert identity.POSITIONING_NEEDED in state['problems']


def test_an_installation_with_earlier_ai_concepts_keeps_its_built_in_sentence(ai_root):
    (ai_root / 'output/ai-concepts/00000000-0000-4000-8000-000000000001/revisions').mkdir(parents=True)
    assert identity.positioning_state(ai_root) == 'legacy'
    state = ai_provider.status(ai_root)
    assert state['ready'] and state['positioning'] == 'legacy'
    me = identity.load()
    assert me.positioning == identity.DEFAULT_POSITIONING and not me.custom_voice  # prompts unchanged


def test_a_configured_positioning_is_used(ai_root, tmp_path, monkeypatch):
    path = write_identity(tmp_path / 'business.json', {**NORTHWIND, 'positioning': 'a bakery equipment workshop'})
    monkeypatch.setenv('OUTREACH_BUSINESS_CONFIG', str(path))
    assert identity.positioning_state(ai_root) == 'configured' and ai_provider.status(ai_root)['ready']
    assert identity.load().custom_voice


def test_the_ai_page_saves_the_positioning_with_the_identity_rules(email_world, business_identity):  # noqa: F811
    dashboard, client = email_world['start']()
    data = json.loads(business_identity.read_text(encoding='utf-8'))
    business_identity.write_text(json.dumps({**data, 'subject_template': 'A note for {business_name}'}), encoding='utf-8')
    shown = client.get('/api/ai/status')['identity']
    assert shown['state'] == 'missing' and shown['positioning'] == ''
    status, refused, _ = client.request('POST', '/api/ai/identity', {'positioning': 'a joinery workshop.',
                                                                    'expected_sha256': shown['config_sha256']})
    assert status == 400
    saved = client.post('/api/ai/identity', {'positioning': 'a joinery workshop that builds shop fittings',
                                             'email_language': 'German', 'expected_sha256': shown['config_sha256']})
    assert saved['state'] == 'configured' and saved['positioning'] == 'a joinery workshop that builds shop fittings'
    stored = json.loads(business_identity.read_text(encoding='utf-8'))
    assert stored['email_language'] == 'German' and stored['subject_template'] == 'A note for {business_name}'
    assert stored['show_phone'] is False  # the email-only fixture's own setting is kept
    status, _, _ = client.request('POST', '/api/ai/identity', {'positioning': 'x' * 20,
                                                              'expected_sha256': shown['config_sha256']})
    assert status == 409  # the file changed since it was read
    cleared = client.post('/api/ai/identity', {'positioning': '', 'email_language': '',
                                               'expected_sha256': saved['config_sha256']})
    assert cleared['state'] == 'missing' and 'positioning' not in json.loads(business_identity.read_text(encoding='utf-8'))
