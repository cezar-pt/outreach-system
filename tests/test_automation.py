"""Automatic campaigns end to end, with recorded model answers, the stand-in HTML renderer and mocked Gmail delivery:
policy -> brief -> mockups -> automatic selection -> email -> package -> pictures -> batch -> authorization under the
policy -> paced sends -> mailbox reading (reply, opt-out) -> restart recovery, duplicate prevention, a skipped lead
with unresolved technical problems, and a crash during submission settled by reconciliation. Synthetic data only."""
import json
import threading
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import automation, gmail_delivery as g, schema as s
from app.dashboard import Dashboard
from app.dashboard_workflow import lead_evidence
from test_ai_mockups import FakeProvider, brief, email
from test_dashboard import Client, TOKEN
from test_html_mockups import CONFIG, DESKTOP, LITE, FakeRenderer, html_design
from test_mailer import EMAILS, Mailbox, ledger, mail, message_id, query  # noqa: F401 - fixture
from test_visual_email import fonts  # noqa: F401 - fixture

CAMPAIGN = 'batch-1'
POLICY = {'campaign': CAMPAIGN, 'confirm_campaign': CAMPAIGN, 'enabled_by': 'Synthetic owner',
          'statement': 'Synthetic automatic campaign: send the generated proposals to these attested contacts.',
          'offer': 'Propose the one software tool that best fits each business, based on its captured website.',
          'sender': 'sender-auto.json',
          'limits': {'max_design_runs': 2, 'max_text_runs': 2, 'daily_sends': 10, 'min_interval_seconds': 60,
                     'poll_interval_seconds': 900, 'authorization_days': 7}}


class ByCompany(FakeProvider):
    """Recorded answers per business: each call takes the next answer of the business named in its prompt."""

    def __init__(self, answers):
        super().__init__([], served=LITE)
        self.by_company = {k: list(v) for k, v in answers.items()}

    def complete(self, *, system, parts, max_tokens, cancelled, deadline, json_output=True):
        text = system + ' '.join(p.get('text', '') for p in parts)
        company = next(c for c in self.by_company if c in text)
        self.answers = [self.by_company[company].pop(0)]
        return super().complete(system=system, parts=parts, max_tokens=max_tokens, cancelled=cancelled,
                                deadline=deadline, json_output=json_output)


@pytest.fixture
def world(ledger, tmp_path, fonts):  # noqa: F811
    (ledger.root / 'config').mkdir(exist_ok=True)
    (ledger.root / 'config/ai.json').write_text(json.dumps(CONFIG))
    sender = ledger.root / 'output/mailer-inputs/sender-auto.json'
    sender.parent.mkdir(parents=True, exist_ok=True)
    sender.write_text(json.dumps(ledger.sender))
    static = tmp_path / 'static'
    (static / 'assets').mkdir(parents=True)
    (static / 'index.html').write_text('<!doctype html><title>bundle</title>', encoding='utf-8')
    leads = {r['email_key']: r['id'] for r in query(ledger, select(s.leads.c.id, s.leads.c.email_key))}
    pages = {e: lead_evidence(ledger.path, leads[e])['pages'][0]['id'] for e in EMAILS}
    broken = html_design(DESKTOP.replace('Proposed concept', 'Concept'))  # a technical problem every time

    def answers(i, design):
        body = (f'Hello Business {i} team,\n\nYour website says: We supply commercial refrigeration and cooking '
                'equipment. The concept below shows an equipment quote builder where kitchen operators choose items '
                'and send one itemised request, so your sales team receives complete requests.\n\nWould a guided '
                'quote request like this fit how your team handles enquiries?')
        return [brief(pages[EMAILS[i]])] + design + [email(pages[EMAILS[i]], body)]

    provider = ByCompany({'Business 0': answers(0, [html_design()]),
                          'Business 1': [brief(pages[EMAILS[1]]), broken, broken, broken, broken],
                          'Business 2': answers(2, [html_design()])})
    holder = {'provider': provider, 'renderer': FakeRenderer(), 'dashboards': []}

    def start(**extra):
        dashboard = Dashboard(ledger.path, port=0, static_dir=static, login_token=TOKEN, probe_capture=False,
                              enable_sending=True, scheduler_interval=0, api_factory=lambda allow_send: ledger.api,
                              ai_provider_factory=lambda config: holder['provider'], ai_renderer=holder['renderer'],
                              **extra)
        server = dashboard.make_server()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        holder['dashboards'].append(dashboard)
        return dashboard, Client(dashboard).login()

    holder.update(start=start, leads=leads, ledger=ledger)
    yield holder
    for dashboard in holder['dashboards']:
        dashboard.shutdown()


CLOCK = {'now': 2_000_000_000.0}


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """One clock for the scheduler and the automation records (pacing, polling, daily counts)."""
    import time as real
    monkeypatch.setattr(automation, 'time', SimpleNamespace(time=lambda: CLOCK['now'], sleep=real.sleep,
                                                            monotonic=real.monotonic))
    return CLOCK


def drive(dashboard, now, rounds=60):
    """Run scheduler ticks until nothing more is due at this time; returns the jobs that ran."""
    CLOCK['now'] = now
    ran = []
    for _ in range(rounds):
        jobs = dashboard.automation_tick(now)
        if not jobs:
            break
        for job in jobs:
            final = dashboard.runner.wait(job['id'], 120)
            assert final['state'] == 'succeeded', (job['kind'], final, dashboard.runner.logs(job['id']))
            ran.append({**final, 'kind': job['kind']})
    return ran


def sends(box):
    return sum(1 for c, name, _ in box.calls if (c, name) == ('messages', 'send'))


def test_an_automatic_campaign_runs_end_to_end_without_per_item_approval(world, monkeypatch):
    ledger = world['ledger']
    dashboard, client = world['start']()
    # Configuration and start from the dashboard API; the policy is the authorization source.
    refused = client.request('POST', '/api/automation', {**POLICY, 'confirm_campaign': 'other', 'lead_ids': EMAILS})
    assert refused[0] == 400
    policy = client.post('/api/automation', {**POLICY, 'lead_ids': [world['leads'][e] for e in EMAILS]})
    assert policy['version'] == 1 and len(policy['sha256']) == 64 and policy['enabled_by'] == 'Synthetic owner'
    assert dashboard.automation_tick() == []  # saved, not started: nothing runs
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    now = CLOCK['now'] = 2_000_000_000.0
    ran = drive(dashboard, now)
    view = client.get('/api/automation')['campaigns'][0]
    leads = {x['email']: x for x in view['leads']}
    # Business 0: prepared and sent; Business 1: skipped after two design runs with technical problems;
    # Business 2: prepared and ready, waiting for its paced slot.
    assert leads[EMAILS[0]]['status'] == 'sent', leads[EMAILS[0]]
    assert leads[EMAILS[1]]['status'] == 'skipped' and 'unresolved after 2 attempt(s)' in leads[EMAILS[1]]['reason']
    assert 'Proposed concept' in leads[EMAILS[1]]['reason']
    assert leads[EMAILS[2]]['status'] == 'ready'
    assert ledger.box.recipients() == [EMAILS[0]] and sends(ledger.box) == 1
    assert not world['provider'].by_company['Business 0'] and not world['provider'].by_company['Business 2']
    # Honest records: every automated decision names the policy, never a person.
    approvals = query(ledger, select(s.mailer_approvals))
    authorizations = query(ledger, select(s.gmail_authorizations))
    assert approvals and all('Automatic campaign policy batch-1 v1' in json.dumps(a['record_json'] if 'record_json' in a
                                                                                  else a) for a in authorizations)
    reviews = query(ledger, select(s.final_message_reviews))
    assert reviews and all('Automatic campaign policy' in json.dumps(dict(r), default=str) for r in reviews)
    selection = json.loads(next((ledger.root / 'output/ai-concepts').glob('*/approvals/000001.json')).read_text())
    assert selection['operator'] == 'Automatic campaign policy batch-1 v1' and 'No person reviewed' in selection['note']
    # Pacing: the next send waits for the interval; then it goes, exactly once.
    assert not any(j['kind'] == 'auto_send' for j in drive(dashboard, now + 30))
    drive(dashboard, now + 61)
    assert ledger.box.recipients() == [EMAILS[0], EMAILS[2]]
    # Duplicate prevention: more ticks never send again, and a manual repeat of the step changes nothing.
    drive(dashboard, now + 400)
    assert sends(ledger.box) == 2 and len(query(ledger, select(s.outbox))) == 2
    # Replies and opt-outs: Business 0 replies, Business 2 opts out.
    ids = {e: message_id(ledger, e) for e in (EMAILS[0], EMAILS[2])}
    ledger.box.add('r0', mail(EMAILS[0], 'hello@northwind.example.org', 'Re: proposal', 'Thanks, tell me more.',
                              In_Reply_To=ids[EMAILS[0]], References=ids[EMAILS[0]]))
    ledger.box.add('o2', mail(EMAILS[2], 'hello@northwind.example.org', 'Re: proposal', 'unsubscribe',
                              In_Reply_To=ids[EMAILS[2]], References=ids[EMAILS[2]]))
    drive(dashboard, now + 2000)
    view = client.get('/api/automation')['campaigns'][0]
    assert view['counts']['replied'] == 1 and view['counts']['opted_out'] == 1 and view['counts']['sent'] == 2
    assert query(ledger, select(s.suppressions.c.target)) == [{'target': EMAILS[2]}]
    assert sends(ledger.box) == 2 and any('no further automatic contact' in e['text'] for e in view['events'])
    # Pause stops scheduling.
    client.post(f'/api/automation/{CAMPAIGN}/pause', {'operator': 'Synthetic owner', 'reason': 'Synthetic pause'})
    assert dashboard.automation_tick(now + 5000) == []


def test_a_restart_continues_from_the_interrupted_step_and_a_crashed_send_is_reconciled_once(world, monkeypatch):
    ledger = world['ledger']
    dashboard, client = world['start']()
    client.post('/api/automation', {**POLICY, 'lead_ids': [world['leads'][EMAILS[0]]]})
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    now = CLOCK['now'] = 2_000_000_000.0
    # Run up to the brief, then simulate a dashboard stopping in the middle of the mockup step.
    lead_id = world['leads'][EMAILS[0]]
    for _ in range(8):  # first mailbox read, then check, evidence and brief
        if dashboard.automation.lead(CAMPAIGN, lead_id)['stage'] == 'mockups':
            break
        for job in dashboard.automation_tick(now):
            dashboard.runner.wait(job['id'], 120)
    lead = dashboard.automation.lead(CAMPAIGN, lead_id)
    assert lead['stage'] == 'mockups', lead
    with dashboard.runner._connect() as conn:  # the job row a crashed process leaves behind
        conn.execute("INSERT INTO jobs (id, kind, lane, scope, params_json, state, created_at) VALUES "
                     "('crashed-job', 'auto_prepare', 'ai', 'auto:batch-1', '{}', 'running', 0)")
    dashboard.automation.update_lead(CAMPAIGN, lead['lead_id'], status='active', job_id='crashed-job')
    dashboard.shutdown()
    dashboard, client = world['start']()  # restart: the job is interrupted, the lead continues from that step
    lead = dashboard.automation.lead(CAMPAIGN, lead['lead_id'])
    assert lead['status'] == 'pending' and lead['stage'] == 'mockups' and lead['attempts'] == {'mockups': 1}
    assert dashboard.runner.get('crashed-job')['state'] == 'interrupted'
    # The send crashes after the attempt was reserved (before submission): never resent blindly.
    original = g._start_submission
    monkeypatch.setattr(g, '_start_submission', lambda *a: (_ for _ in ()).throw(RuntimeError('Synthetic crash')))
    ran = []
    for _ in range(10):
        jobs = dashboard.automation_tick(now)
        if not jobs:
            break
        for job in jobs:
            ran.append(dashboard.runner.wait(job['id'], 120))
            if job['kind'] == 'auto_send':
                break
        if any(j['kind'] == 'auto_send' for j in ran):
            break
    assert ledger.box.sent == []
    lead = dashboard.automation.lead(CAMPAIGN, lead['lead_id'])
    assert lead['status'] == 'uncertain'  # the send job crashed: settled by reconciliation before anything else
    monkeypatch.setattr(g, '_start_submission', original)
    drive(dashboard, now + 120)  # reconcile (no start marker: never submitted), then exactly one send
    assert ledger.box.recipients() == [EMAILS[0]]
    drive(dashboard, now + 400)
    assert sends(ledger.box) == 1
    assert dashboard.automation.lead(CAMPAIGN, lead['lead_id'])['status'] == 'sent'


def test_a_reached_request_cap_makes_the_campaign_wait_without_spending_lead_attempts(world):
    from app import ai_mockups
    ledger = world['ledger']
    ai_mockups.set_request_cap(ledger.root, 0, 'Synthetic owner', 'No live requests in this test.')
    dashboard, client = world['start']()
    client.post('/api/automation', {**POLICY, 'lead_ids': [world['leads'][EMAILS[0]]]})
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    drive(dashboard, 2_000_000_000.0)
    view = client.get('/api/automation')['campaigns'][0]
    lead = view['leads'][0]
    assert lead['stage'] == 'brief' and lead['status'] == 'pending' and lead['attempts'] == {}
    assert 'ai_request_cap' in view['run']['waiting'] and world['provider'].calls == []
    assert drive(dashboard, 2_000_000_100.0) == []  # waits (an hour) instead of retrying at once
    assert ledger.box.sent == []
