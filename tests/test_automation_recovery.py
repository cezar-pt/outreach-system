"""Recovery of automatic campaigns, with recorded model answers, the stand-in renderer and mocked Gmail only.

Temporary AI provider failures (HTTP 503 "high demand", unreachable, timeouts): a workspace-wide cooldown with bounded
exponential backoff and Retry-After, shared by every contact, never a contact's attempt; a restart keeps the cooldown,
the stage and the finished work; a contact skipped under the earlier rule is requeued and reuses its brief.

Prospects without a usable website page: the imported contact record (industry, research notes, published source)
carries a clearly labelled proposal when it says enough (blank website, inaccessible website); otherwise a specific,
recoverable "needs evidence" skip that a re-import with notes resolves. Recovery never touches sent or uncertain
contacts.
"""
import json

import pytest
from sqlalchemy import select

from app import ai_mockups, ai_provider, automation, lead_facts, mailer, schema as s
from app.capture import enqueue_captures, publish_capture
from app.jobs import claim
from test_ai_mockups import brief, email
from test_automation import CAMPAIGN, CLOCK, POLICY, clock, drive, sends, world  # noqa: F401 - fixtures
from test_capture import request_for
from test_html_mockups import CONFIG, FakeRenderer, html_design
from test_mailer import EMAILS, HEADERS, QUOTE, fonts, ledger, mail, message_id, query, write_csv  # noqa: F401

# Local USD limits apply on tier "paid" only (CONFIG is the free-tier configuration of this installation); the
# monetary-limit tests below use the same model under an explicit paid tier.
PAID = {**CONFIG, 'tier': 'paid'}

UNAVAILABLE = ('ai_provider_unavailable: the provider is temporarily unavailable or overloaded (HTTP 503 UNAVAILABLE: '
               'This model is currently experiencing high demand.). Nothing was retried in this run; automatic '
               'campaigns wait and try again later.')


def outage(retry_after=None):
    return ai_provider.ProviderError(UNAVAILABLE, spend='none', retry_after=retry_after)


@pytest.fixture(autouse=True)
def no_jitter(monkeypatch):
    """Deterministic backoff: the jitter term is zero, so delays are exactly 30 s, 60 s, 120 s ... (cap one hour)."""
    monkeypatch.setattr(automation, '_jitter', lambda: 0.5)


def start(world, lead_ids, limits=None):
    dashboard, client = world['start']()
    policy = {**POLICY, 'lead_ids': lead_ids}
    if limits:
        policy['limits'] = {**POLICY['limits'], **limits}
    client.post('/api/automation', policy)
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    return dashboard, client


def lead_view(client, email_):
    view = client.get('/api/automation')['campaigns'][0]
    return view, {x['email']: x for x in view['leads']}[email_]


# ---------------------------------------------------------------- temporary provider failures
def test_a_transient_failure_waits_with_a_shared_cooldown_and_then_succeeds_without_an_attempt(world):
    ledger = world['ledger']
    provider = world['provider']
    provider.by_company['Business 0'].insert(0, outage())  # the first brief request meets HTTP 503
    dashboard, client = start(world, [world['leads'][EMAILS[0]], world['leads'][EMAILS[2]]])
    now = CLOCK['now'] = 2_000_000_000.0
    drive(dashboard, now)
    view, lead = lead_view(client, EMAILS[0])
    # Not a skip, not an attempt: the contact keeps its stage with a reason that says when it is tried again.
    assert lead['status'] == 'pending' and lead['stage'] == 'brief' and lead['attempts'] == {}, lead
    assert lead['reason'].startswith('AI provider temporarily unavailable') and 'tried again at' in lead['reason']
    assert lead['data']['provider_waits'] == 1 and lead['data']['provider_wait']['stage'] == 'brief'
    state = view['ai_provider']
    assert state['active'] and state['failures'] == 1 and state['backoff_until'] == now + 30, state
    assert client.get('/api/automation')['readiness']['ai_provider']['failures'] == 1
    assert view['counts']['provider_wait'] >= 1 and view['counts']['skipped'] == 0
    # The cooldown is shared: no other contact asked the provider meanwhile (one request in total).
    assert len(provider.calls) == 1
    _, other = lead_view(client, EMAILS[2])
    assert other['status'] == 'pending' and other['stage'] == 'brief' and other['attempts'] == {}
    assert drive(dashboard, now + 10) == []  # inside the cooldown nothing is requested
    assert len(provider.calls) == 1
    # After the cooldown the same step runs again and succeeds; the campaign completes its sends.
    drive(dashboard, now + 31)
    view, lead = lead_view(client, EMAILS[0])
    assert lead['status'] == 'sent' and lead['attempts'] == {} and 'provider_wait' not in lead['data'], lead
    assert lead['data']['provider_waits'] == 1  # the history of availability retries stays
    assert not view['ai_provider']['active'] and view['ai_provider']['failures'] == 0
    drive(dashboard, now + 100)
    assert ledger.box.recipients() == [EMAILS[0], EMAILS[2]] and sends(ledger.box) == 2
    # Conservative accounting: the run that met the 503 still counts as a generation run of the day (a provider
    # failure never proves the request was not processed), so an outage cannot stretch the daily limits.
    assert ai_mockups.daily_usage(ledger.root, ai_provider.validate_config(CONFIG))['runs'] == 7
    ends = [json.loads(p.read_text(encoding='utf-8')) for p in (ledger.root / 'output/ai-concepts/runs').glob('*.end.json')]
    assert sum(1 for e in ends if e.get('transient_failure')) == 1 and len(ends) == 7
    assert any('waits for the AI provider' in e['text'] and 'no attempt used' in e['text'] for e in view['events'])


def test_a_persistent_outage_backs_off_exponentially_honours_retry_after_and_skips_nobody(world):
    ledger = world['ledger']
    provider = world['provider']
    provider.by_company['Business 0'] = [outage(), outage(), outage(retry_after=200), outage(), outage()]
    provider.by_company['Business 2'] = [outage(), outage(), outage(), outage(), outage()]
    dashboard, client = start(world, [world['leads'][EMAILS[0]], world['leads'][EMAILS[2]]],
                              {'max_text_runs': 1, 'max_design_runs': 1})
    now = CLOCK['now'] = 2_000_000_000.0
    expected = []
    for at, delay in ((now, 30), (now + 31, 60), (now + 92, 200), (now + 293, 240)):
        drive(dashboard, at)
        state = client.get('/api/automation')['readiness']['ai_provider']
        expected.append(state['backoff_until'])
        assert state['backoff_until'] == at + delay and state['failures'] == len(expected), (state, delay)
        assert state['since'] == now and state['reason'].startswith('AI provider temporarily unavailable')
        # Exactly one request per cooldown window, whichever contact made it; the other waited.
        assert len(provider.calls) == len(expected)
    view = client.get('/api/automation')['campaigns'][0]
    for email_ in (EMAILS[0], EMAILS[2]):
        lead = {x['email']: x for x in view['leads']}[email_]
        assert lead['status'] == 'pending' and lead['stage'] == 'brief' and lead['attempts'] == {}, lead
    assert view['counts']['skipped'] == 0 and view['counts']['failed'] == 0 and ledger.box.sent == []
    assert view['run']['state'] == 'running'
    # The cap: 30 s doubling never exceeds an hour (the fifth failure would be 480 s; a long outage ends at 3600 s).
    assert automation.AI_BACKOFF_MAX == 3600 and max(b - a for a, b in zip([now, now + 31, now + 92, now + 293],
                                                                           expected)) == 240


def test_a_restart_keeps_the_cooldown_the_stage_and_the_finished_brief(world):
    ledger = world['ledger']
    provider = world['provider']
    answers = provider.by_company['Business 0']
    answers.insert(1, outage())  # brief succeeds, the design request meets HTTP 503
    dashboard, client = start(world, [world['leads'][EMAILS[0]]])
    now = CLOCK['now'] = 2_000_000_000.0
    drive(dashboard, now)
    lead = dashboard.automation.lead(CAMPAIGN, world['leads'][EMAILS[0]])
    assert lead['stage'] == 'mockups' and lead['status'] == 'pending' and lead['attempts'] == {}
    assert lead['data']['brief_revision'] == 1 and lead['data']['generation_id']
    calls = len(provider.calls)
    dashboard.shutdown()
    dashboard, client = world['start']()  # restart while the cooldown runs: nothing is requested, nothing is lost
    state = dashboard.automation.ai_state()
    assert state['active'] and state['backoff_until'] == now + 30 and state['failures'] == 1
    assert drive(dashboard, now + 5) == [] and len(provider.calls) == calls
    lead = dashboard.automation.lead(CAMPAIGN, world['leads'][EMAILS[0]])
    assert lead['stage'] == 'mockups' and lead['status'] == 'pending' and lead['data']['brief_revision'] == 1
    drive(dashboard, now + 31)  # the design is requested; the brief is not written again
    lead = dashboard.automation.lead(CAMPAIGN, world['leads'][EMAILS[0]])
    assert lead['status'] == 'sent' and lead['data']['brief_revision'] == 1 and lead['data']['mockup_revision'] == 3
    assert sum(1 for e in dashboard.automation.events(CAMPAIGN) if 'brief written' in e['text']) == 1
    assert not provider.by_company['Business 0'] and ledger.box.recipients() == [EMAILS[0]]


def test_contacts_skipped_by_the_earlier_rule_are_requeued_reuse_their_brief_and_never_duplicate_a_send(world):
    """The live records: a contact skipped at mockups after two 503 answers, with its brief already written."""
    ledger = world['ledger']
    provider = world['provider']
    lead_id = world['leads'][EMAILS[0]]
    provider.by_company['Business 0'] = provider.by_company['Business 0'][:1]  # the brief answer only, for now
    dashboard, client = start(world, [lead_id])
    now = CLOCK['now'] = 2_000_000_000.0
    for _ in range(6):  # mailbox read, check, evidence, brief; then the design request has no answer left
        if dashboard.automation.lead(CAMPAIGN, lead_id)['stage'] == 'mockups':
            break
        for job in dashboard.automation_tick(now):
            dashboard.runner.wait(job['id'], 120)
    lead = dashboard.automation.lead(CAMPAIGN, lead_id)
    assert lead['stage'] == 'mockups' and lead['data']['brief_revision'] == 1
    # The record the earlier code wrote after two attempts: skipped, with the 503 text as a "technical problem".
    old = ('mockups: unresolved after 2 attempt(s) - technical problems remain: ai_provider_error: the provider failed '
           '(HTTP 503 UNAVAILABLE: This model is currently experiencing high demand.); try again later.')
    dashboard.automation.update_lead(CAMPAIGN, lead_id, status='skipped', reason=old, attempts={'mockups': 2},
                                     data={**lead['data'], 'mockup_attempt_revision': 2, 'problems': [old]})
    client.post(f'/api/automation/{CAMPAIGN}/pause', {'operator': 'Synthetic owner'})
    preview = client.post(f'/api/automation/{CAMPAIGN}/requeue', {'operator': 'Synthetic owner', 'execute': False})
    assert [x['kind'] for x in preview['requeued']] == ['provider_temporary'] and preview['backup'] is None
    skips = client.get('/api/automation')['campaigns'][0]['skips']
    assert skips[0]['kind'] == 'provider_temporary' and skips[0]['recoverable']
    done = client.post(f'/api/automation/{CAMPAIGN}/requeue', {'operator': 'Synthetic owner', 'execute': True})
    assert [x['lead_id'] for x in done['requeued']] == [lead_id] and done['run_state'] == 'paused'
    lead = dashboard.automation.lead(CAMPAIGN, lead_id)
    assert lead['stage'] == 'check' and lead['status'] == 'pending' and lead['attempts'] == {}
    assert 'mockup_attempt_revision' not in lead['data'] and 'problems' not in lead['data']
    assert lead['data']['brief_revision'] == 1  # finished work stays
    # Resume: design and email only (no brief answer is recorded, so a repeated brief request would fail).
    from app.dashboard_workflow import lead_evidence
    provider.by_company['Business 0'] = [html_design(), email(lead_evidence(ledger.path, lead_id)['pages'][0]['id'])]
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner'})
    drive(dashboard, now + 10)
    lead = dashboard.automation.lead(CAMPAIGN, lead_id)
    assert lead['status'] == 'sent' and lead['data']['brief_revision'] == 1, lead
    events = [e['text'] for e in dashboard.automation.events(CAMPAIGN)]
    assert any('brief reused (revision 1' in e for e in events) and not provider.by_company['Business 0']
    assert ledger.box.recipients() == [EMAILS[0]] and sends(ledger.box) == 1
    # Recovery never duplicates a send: a sent contact made to look skipped is refused, and more ticks send nothing.
    client.post(f'/api/automation/{CAMPAIGN}/pause', {'operator': 'Synthetic owner'})
    dashboard.automation.update_lead(CAMPAIGN, lead_id, status='skipped', reason=old)
    refused = client.post(f'/api/automation/{CAMPAIGN}/requeue', {'operator': 'Synthetic owner', 'execute': True})
    assert refused['requeued'] == [] and 'send attempt exists' in refused['not_requeued'][0]['blockers'][0]
    dashboard.automation.update_lead(CAMPAIGN, lead_id, status='uncertain', reason='forged')
    assert client.post(f'/api/automation/{CAMPAIGN}/requeue', {'operator': 'Synthetic owner', 'execute': True})['requeued'] == []
    dashboard.automation.update_lead(CAMPAIGN, lead_id, status='sent', reason=None)
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner'})
    drive(dashboard, now + 500)
    assert sends(ledger.box) == 1 and len(query(ledger, select(s.outbox))) == 1


# ---------------------------------------------------------------- prospects without a usable website page
NOTES = ('We supply commercial refrigeration and cooking equipment. Quotes are requested by phone or email; there is '
         'no online ordering yet.')


def add_lead(ledger, number, website, notes, industry='Commercial kitchen equipment'):
    """One more imported contact (its own CSV import, so the import row keeps the original record)."""
    row = {'company': f'Business {number}', 'contact_name': f'Contact {number}', 'email': f'contact{number}@business{number}.com',
           'website': website, 'country': 'US', 'industry': industry, 'notes': notes,
           'source_url': f'https://directory.example.net/listing/{number}' if notes else ''}
    path = write_csv(ledger.root / f'extra-{number}-{abs(hash(notes)) % 10000}.csv', [row])
    mailer.import_leads(ledger.path, path)
    return query(ledger, select(s.leads).where(s.leads.c.email_key == row['email']))[0]


def record_answers(provider, company, row):
    record = lead_facts.record_id(row)
    body = (f'Hello {company} team,\n\nYour listing says: We supply commercial refrigeration and cooking equipment. '
            'The concept below shows an equipment quote builder where kitchen operators choose items and send one '
            'itemised request, so your sales team receives complete requests.\n\nWould a guided quote request like '
            'this fit how your team handles enquiries?')
    # First in the dictionary: ByCompany matches the first company name found in the prompt, and "Business 1" is a
    # substring of "Business 11".
    provider.by_company = {company: [brief(record), html_design(), email(record, body)],
                           **{k: v for k, v in provider.by_company.items() if k != company}}
    return record


def blocked_capture(ledger, row):
    """A capture of the contact's website that the safety rules blocked (no received page), as the queue records it."""
    from app.db import make_engine
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        from test_mailer import lead_rows
        csv_path = write_csv(ledger.root / f'capture-{row["id"][:8]}.csv',
                             [{'company': row['company'], 'email': row['email'], 'website': row['website'],
                               'country': 'US'}] + lead_rows())
        enqueue_captures(engine, csv_path, 3, company=row['company'], campaign=CAMPAIGN)
        job = claim(engine, stage='website_capture')
        request = request_for(engine, job)
        capture_id = publish_capture(engine, job, request, {'status': 'blocked', 'error': 'robots_disallowed',
                                                            'pages': []}, {}, ledger.root / 'output/captures')
        assert capture_id
    finally:
        engine.dispose()


def _assert_imported_record_message(world, client, row, standing):
    ledger = world['ledger']
    view, lead = lead_view(client, row['email'])
    assert lead['status'] == 'sent', lead
    assert lead['data']['evidence_kind'] == 'imported_record' and lead['data']['site_images'] == []
    assert lead['data']['evidence_ids'] == [lead_facts.record_id(row)]
    assert lead['data']['website_standing']['state'] == standing
    assert view['counts']['imported_record'] == 1
    # The model was told plainly: no website evidence, imported record only, text-only name, illustrative data.
    prompts = [p.get('text', '') for c in world['provider'].calls for p in c['parts']]
    assert any('NO WEBSITE EVIDENCE' in t and 'imported contact record' in t and 'plain text' in t for t in prompts)
    assert not any('Captured website evidence' in t for t in prompts)
    # The package records the evidence kind and its limitation; the quotation was checked against the record.
    package = next(p for p in (ledger.root / 'output' / 'concepts').glob('*/sources.json')
                   if lead_facts.record_id(row) in p.read_text(encoding='utf-8'))
    sources = json.loads(package.read_text(encoding='utf-8'))
    assert all(x['kind'] == 'imported_record' and x['capture_id'] == '' and x['final_url'] == '' for x in sources)
    assert all(lead_facts.LIMITATION in x['recorded_limitations'] for x in sources)
    assert sources[0]['source_url'] == row['source_url']  # the published source: recorded, never visited
    from email import policy as email_policy
    from email.parser import BytesParser
    sent = BytesParser(policy=email_policy.default).parsebytes(ledger.box.sent[-1])
    text = sent.get_body(preferencelist=('plain',)).get_content()
    html = sent.get_body(preferencelist=('html',)).get_content()
    assert 'website' not in text.lower() and 'listing says' in text and 'demo data' in html.lower()


def test_a_blank_website_with_sufficient_imported_evidence_gets_a_labelled_proposal(world):
    ledger = world['ledger']
    row = add_lead(ledger, 7, '', NOTES)
    record_answers(world['provider'], 'Business 7', row)
    dashboard, client = start(world, [row['id']])
    drive(dashboard, 2_000_000_000.0)
    _assert_imported_record_message(world, client, row, 'blank')
    _, lead = lead_view(client, row['email'])
    assert 'not proof that none exists' in lead['data']['website_standing']['detail']


def test_an_inaccessible_website_with_sufficient_imported_evidence_gets_a_labelled_proposal(world):
    ledger = world['ledger']
    row = add_lead(ledger, 8, 'https://business8.com/', NOTES)
    blocked_capture(ledger, row)
    record_answers(world['provider'], 'Business 8', row)
    dashboard, client = start(world, [row['id']])
    drive(dashboard, 2_000_000_000.0)
    _assert_imported_record_message(world, client, row, 'inaccessible')
    _, lead = lead_view(client, row['email'])
    assert 'not proof that no website exists' in lead['data']['website_standing']['detail']
    assert 'robots_disallowed' in lead['data']['website_standing']['detail']


def test_insufficient_evidence_is_a_specific_recoverable_needs_evidence_skip(world):
    ledger = world['ledger']
    row = add_lead(ledger, 9, '', 'Synthetic', industry='')
    dashboard, client = start(world, [row['id']])
    now = CLOCK['now'] = 2_000_000_000.0
    drive(dashboard, now)
    view, lead = lead_view(client, row['email'])
    assert lead['status'] == 'skipped' and lead['stage'] == 'evidence'
    assert lead['reason'].startswith('needs evidence:') and 'the industry' in lead['reason']
    assert 'research notes of at least 40 characters' in lead['reason'] and 'import it again' in lead['reason']
    assert view['counts']['needs_evidence'] == 1 and world['provider'].calls == []
    skip = view['skips'][0]
    assert skip['kind'] == 'needs_evidence' and skip['recoverable']
    client.post(f'/api/automation/{CAMPAIGN}/pause', {'operator': 'Synthetic owner'})
    kept = client.post(f'/api/automation/{CAMPAIGN}/requeue', {'operator': 'Synthetic owner', 'execute': True})
    assert kept['requeued'] == [] and kept['not_requeued'][0]['blockers'][0].startswith('still needs evidence')
    # The operator adds the facts to the CSV and imports it again (a new contact revision); now it is requeued.
    row = add_lead(ledger, 9, '', NOTES)
    record_answers(world['provider'], 'Business 9', row)
    done = client.post(f'/api/automation/{CAMPAIGN}/requeue', {'operator': 'Synthetic owner', 'execute': True})
    assert [x['lead_id'] for x in done['requeued']] == [row['id']]
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner'})
    drive(dashboard, now + 10)
    _assert_imported_record_message(world, client, row, 'blank')


def test_a_quotation_outside_the_imported_record_is_refused_everywhere(world):
    """The record is checked like a page: a brief or a package that quotes words not in the imported fields fails."""
    ledger = world['ledger']
    row = add_lead(ledger, 10, '', NOTES)
    page = lead_facts.page(row)
    assert page['kind'] == 'imported_record' and QUOTE in page['text'] and page['url'] == row['source_url']
    bad = brief(lead_facts.record_id(row))
    bad['observed_facts'][0]['quote'] = 'award-winning service'
    assert any('does not occur' in p for p in ai_mockups.validate_brief(bad, [page]))
    assert ai_mockups.validate_brief(brief(lead_facts.record_id(row)), [page]) == []
    # An email that refers to their website is refused when no page was read.
    draft = email(lead_facts.record_id(row))
    assert any('refers to their website' in p for p in ai_mockups.validate_email(draft, [page], 'Business 10'))
    from app import concepts
    from app.db import make_engine
    spec = {'version': 1, 'template': concepts.TEMPLATE, 'lead_id': row['id'], 'lead_revision': row['revision'],
            'source_review': {'reviewer': 'Synthetic', 'limitations': ['Imported record only.']},
            'proposal': {'title': 'Equipment Quote Builder', 'rationale': 'A guided quote request.',
                         'categories': [{'label': 'commercial refrigeration', 'evidence_id': lead_facts.record_id(row),
                                         'quote': QUOTE},
                                        {'label': 'cooking equipment', 'evidence_id': lead_facts.record_id(row),
                                         'quote': QUOTE}]}}
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        lead, sources = concepts.resolve_sources(engine, spec, ledger.root)
        assert lead['id'] == row['id'] and [x['kind'] for x in sources] == ['imported_record'] * 2
        spec['proposal']['categories'][0]['quote'] = 'We supply award-winning equipment.'
        spec['proposal']['categories'][0]['label'] = 'award-winning'
        with pytest.raises(ValueError, match='imported contact record'):
            concepts.resolve_sources(engine, spec, ledger.root)
    finally:
        engine.dispose()


def test_website_standing_distinguishes_own_pages_other_sites_placeholders_and_failures():
    lead = {'id': 'l', 'revision': 1, 'company': 'C', 'website': 'https://www.c-example.com/', 'industry': 'x',
            'country': 'US', 'source_url': '', 'notes': '', 'updated_at': 1}
    own = {'id': 'e1', 'http_status': 200, 'final_url': 'https://c-example.com/about', 'source_url': '',
           'visible_text': 'Family-run bakery supplying cafes with sourdough, pastries and cakes since 1998.',
           'captured_at': 1}
    assert lead_facts.website_standing(lead, {'status': 'success', 'error': ''}, [own])['state'] == 'official'
    assert lead_facts.website_standing(lead, {'status': 'success', 'error': ''}, [own])['usable'] == ['e1']
    parked = {**own, 'visible_text': 'This domain is for sale. Coming soon.'}
    assert lead_facts.website_standing(lead, {'status': 'success', 'error': ''}, [parked])['state'] == 'placeholder'
    elsewhere = {**own, 'final_url': 'https://parent-group-example.com/brands'}
    other = lead_facts.website_standing(lead, {'status': 'success', 'error': ''}, [elsewhere])
    assert other['state'] == 'other_site' and other['usable'] == [] and 'parent-group-example.com' in other['detail']
    failed = {**own, 'http_status': 503, 'visible_text': ''}
    down = lead_facts.website_standing(lead, {'status': 'timeout', 'error': 'capture_timeout'}, [failed])
    assert down['state'] == 'inaccessible' and 'not proof that no website exists' in down['detail']
    assert lead_facts.website_standing(lead, None, [])['state'] == 'uncaptured'
    assert lead_facts.website_standing({**lead, 'website': ''}, None, [])['state'] == 'blank'
    assert lead_facts.assess(lead)['missing'] and not lead_facts.assess(lead)['sufficient']
    assert lead_facts.assess({**lead, 'notes': NOTES})['sufficient']
    assert lead_facts.record_id(lead) != lead_facts.record_id({**lead, 'revision': 2})


# ---------------------------------------------------------------- local daily run limit and configuration errors
def test_zero_daily_run_limit_means_unlimited_while_every_other_limit_stays(tmp_path):
    base = {**CONFIG, 'limits': {'max_runs_per_day': 0}}
    config = ai_provider.validate_config(base)
    assert config['limits']['max_runs_per_day'] == 0
    with pytest.raises(ValueError, match='max_runs_per_day'):
        ai_provider.validate_config({**CONFIG, 'limits': {'max_runs_per_day': -1}})
    with pytest.raises(ValueError, match='max_runs_per_day'):
        ai_provider.validate_config({**CONFIG, 'limits': {'max_runs_per_day': 201}})
    # With a limit of 1 the second run is refused; with 0 any number of runs is registered (requests still counted).
    limited = ai_provider.validate_config({**CONFIG, 'limits': {'max_runs_per_day': 1}})
    run = ai_mockups.claim_run(tmp_path, limited)
    ai_mockups.finish_run(tmp_path, run, 'g', 1, 0.01, requests=1)
    with pytest.raises(ValueError, match='ai_daily_limit'):
        ai_mockups.claim_run(tmp_path, limited)
    for _ in range(3):
        ai_mockups.finish_run(tmp_path, ai_mockups.claim_run(tmp_path, config), 'g', 1, 0.01, requests=1)
    assert ai_mockups.daily_usage(tmp_path, config)['runs'] == 4
    # The daily cost limit of tier "paid" is untouched by the unlimited run count.
    costly = ai_provider.validate_config({**PAID, 'limits': {'max_runs_per_day': 0, 'max_cost_usd_per_run': 0.5,
                                                             'max_cost_usd_per_day': 0.9}})
    ai_mockups.finish_run(tmp_path, ai_mockups.claim_run(tmp_path, costly), 'g', 1, 0.4, requests=1)
    with pytest.raises(ValueError, match='ai_daily_cost_limit'):
        ai_mockups.claim_run(tmp_path, costly)


def test_an_invalid_ai_configuration_blocks_the_campaign_without_attempts_and_is_recoverable(world):
    ledger = world['ledger']
    provider = world['provider']
    lead_id = world['leads'][EMAILS[0]]
    config_path = ledger.root / 'config/ai.json'
    good = config_path.read_text()
    dashboard, client = start(world, [lead_id])
    now = CLOCK['now'] = 2_000_000_000.0
    config_path.write_text(json.dumps({**CONFIG, 'limits': {'max_runs_per_day': 999}}))  # out of range: invalid
    drive(dashboard, now)
    view, lead = lead_view(client, EMAILS[0])
    assert lead['status'] == 'pending' and lead['stage'] == 'brief' and lead['attempts'] == {}, lead
    assert view['counts']['skipped'] == 0 and provider.calls == []
    assert view['run']['waiting'].startswith('AI configuration problem') and 'ai_config_invalid' in view['run']['waiting']
    assert view['run']['waiting_until'] == now + 900
    assert drive(dashboard, now + 100) == []  # blocked, not retried every tick
    # Corrected configuration: the campaign continues after the wait; no attempt was spent meanwhile.
    config_path.write_text(good)
    drive(dashboard, now + 901)
    view, lead = lead_view(client, EMAILS[0])
    assert lead['status'] == 'sent' and lead['attempts'] == {} and ledger.box.recipients() == [EMAILS[0]]
    # A contact the earlier code skipped for the same reason is recoverable, but only once the configuration is valid.
    client.post(f'/api/automation/{CAMPAIGN}/pause', {'operator': 'Synthetic owner'})
    row = add_lead(ledger, 11, '', NOTES)
    client.post('/api/automation', {**POLICY, 'lead_ids': [lead_id, row['id']]})
    old = ('brief: unresolved after 2 attempt(s) - ai_config_invalid: limits.max_runs_per_day must be between 1 and '
           '200.')
    dashboard.automation.update_lead(CAMPAIGN, row['id'], status='skipped', stage='brief', reason=old,
                                     attempts={'brief': 2}, data={'evidence_ids': [lead_facts.record_id(row)],
                                                                 'evidence_kind': 'imported_record', 'site_images': [],
                                                                 'problems': [old]})
    skips = {x['lead_id']: x for x in client.get('/api/automation')['campaigns'][0]['skips']}
    assert skips[row['id']]['kind'] == 'config_invalid' and skips[row['id']]['recoverable']
    config_path.write_text(json.dumps({**CONFIG, 'limits': {'max_runs_per_day': 999}}))
    kept = client.post(f'/api/automation/{CAMPAIGN}/requeue', {'operator': 'Synthetic owner', 'execute': True})
    assert kept['requeued'] == [] and 'still invalid' in kept['not_requeued'][0]['blockers'][0]
    config_path.write_text(good)
    record_answers(provider, 'Business 11', row)
    done = client.post(f'/api/automation/{CAMPAIGN}/requeue', {'operator': 'Synthetic owner', 'execute': True})
    assert [x['lead_id'] for x in done['requeued']] == [row['id']]
    lead = dashboard.automation.lead(CAMPAIGN, row['id'])
    assert lead['stage'] == 'check' and lead['attempts'] == {} and 'problems' not in lead['data']
    assert lead['data']['evidence_ids'] == [lead_facts.record_id(row)]  # finished work kept
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner'})
    drive(dashboard, now + 1000)
    assert dashboard.automation.lead(CAMPAIGN, row['id'])['status'] == 'sent'
    assert sends(ledger.box) == 2 and dashboard.automation.lead(CAMPAIGN, lead_id)['status'] == 'sent'


# ---------------------------------------------------------------- the isolated mockup renderer (Docker) unavailable
from app import mockup_render  # noqa: E402  (imported here for the stand-in renderer below)


class VanishingRenderer(FakeRenderer):
    """Docker answers the readiness check but disappears before the render (the engine pipe goes away between the
    check and the container start): the design has arrived by then."""

    def __init__(self):
        super().__init__()
        self.gone = True

    def render(self, jobs, files=None):
        if self.gone:
            raise mockup_render.RenderUnavailable('Docker operation failed: failed to connect to the docker API at '
                                                  'npipe:////./pipe/docker_engine (stand-in).')
        return super().render(jobs, files)


def test_an_unavailable_renderer_before_generation_waits_without_a_model_call_or_an_attempt(world):
    ledger = world['ledger']
    provider = world['provider']
    world['renderer'].available = False  # Docker is not running when the campaign reaches its first design
    dashboard, client = start(world, [world['leads'][EMAILS[0]], world['leads'][EMAILS[2]]])
    now = CLOCK['now'] = 2_000_000_000.0
    drive(dashboard, now)
    view, lead = lead_view(client, EMAILS[0])
    # Readiness was checked before any design request: the brief was written, no design was asked for, no attempt.
    assert lead['status'] == 'pending' and lead['stage'] == 'mockups' and lead['attempts'] == {}, lead
    assert lead['reason'].startswith('Mockup renderer unavailable') and 'no design was requested' in lead['reason']
    assert lead['data']['renderer_waits'] == 1 and 'pending_design_revision' not in lead['data']
    assert len(provider.calls) == 2  # one brief per contact; no design request at all
    state = view['renderer']
    assert state['active'] and state['failures'] == 1 and state['backoff_until'] == now + 60, state
    readiness = client.get('/api/automation')['readiness']
    # The shared wait is reported at once; the renderer row itself is the AI page's cached probe (up to a minute).
    assert readiness['renderer_wait']['failures'] == 1 and readiness['renderer_wait']['active']
    assert 'renderer' in readiness and readiness['ai_limits']['blocked'] is False
    assert view['counts']['renderer_wait'] == 1 and view['counts']['skipped'] == 0 and view['counts']['saved_designs'] == 0
    _, other = lead_view(client, EMAILS[2])
    assert other['status'] == 'pending' and other['stage'] == 'mockups' and other['attempts'] == {}
    assert any('waits for the mockup renderer' in e['text'] and 'no attempt used' in e['text'] for e in view['events'])
    # Inside the wait no mockup step of any contact runs; after it exactly one readiness check (still down) doubles
    # the wait, bounded at 15 minutes; still no design request.
    assert drive(dashboard, now + 30) == [] and len(provider.calls) == 2
    drive(dashboard, now + 61)
    state = client.get('/api/automation')['campaigns'][0]['renderer']
    assert state['failures'] == 2 and state['backoff_until'] == now + 61 + 120 and len(provider.calls) == 2
    assert automation.RENDER_BACKOFF_MAX == 900
    # Docker is back: both contacts continue from the design, with their attempts untouched.
    world['renderer'].available = True
    drive(dashboard, now + 61 + 121)
    view, lead = lead_view(client, EMAILS[0])
    assert lead['status'] == 'sent' and lead['attempts'] == {} and 'renderer_wait' not in lead['data'], lead
    assert not view['renderer']['active'] and view['renderer']['failures'] == 0
    drive(dashboard, now + 400)
    assert ledger.box.recipients() == [EMAILS[0], EMAILS[2]] and sends(ledger.box) == 2
    assert view['counts']['skipped'] == 0


def test_a_renderer_that_vanishes_after_the_design_arrived_keeps_it_and_renders_it_later_without_a_request(world):
    ledger = world['ledger']
    provider = world['provider']
    renderer = world['renderer'] = VanishingRenderer()
    lead_id = world['leads'][EMAILS[0]]
    dashboard, client = start(world, [lead_id])
    now = CLOCK['now'] = 2_000_000_000.0
    drive(dashboard, now)
    view, lead = lead_view(client, EMAILS[0])
    # The design was requested (readiness said yes) and arrived; Docker vanished before it could be rendered: the
    # design is saved in its revision, the contact waits, no attempt is used and no correction is asked for.
    assert lead['status'] == 'pending' and lead['stage'] == 'mockups' and lead['attempts'] == {}, lead
    assert lead['data']['pending_design_revision'] == 2 and lead['data']['renderer_waits'] == 1
    assert 'design of revision 2 is saved' in lead['reason'] and len(provider.calls) == 2
    assert view['counts']['saved_designs'] == 1 and view['counts']['renderer_wait'] == 1 and view['counts']['skipped'] == 0
    saved = ai_mockups.load_revision(ledger.root, lead['data']['generation_id'], 2)
    assert saved['manifest']['status'] == 'needs_attention' and ai_mockups.render_pending(saved['manifest'])
    assert 'desktop_html' in saved['design'] and 'mobile_html' in saved['design'] and saved['checks'] is None
    assert ai_mockups.saved_designs(ledger.root, lead['data']['generation_id']) == [2]
    # A restart keeps the shared wait, the stage, the attempts and the saved design; nothing is requested meanwhile.
    dashboard.shutdown()
    dashboard, client = world['start']()
    state = dashboard.automation.renderer_state()
    assert state['active'] and state['backoff_until'] == now + 60 and state['failures'] == 1
    lead = dashboard.automation.lead(CAMPAIGN, lead_id)
    assert lead['data']['pending_design_revision'] == 2 and lead['attempts'] == {} and lead['status'] == 'pending'
    assert drive(dashboard, now + 5) == [] and len(provider.calls) == 2
    # Docker is back: the saved design is rendered again through the existing render path (no model request), passes
    # the checks and the contact continues to its email and send.
    renderer.gone = False
    drive(dashboard, now + 61)
    view, lead = lead_view(client, EMAILS[0])
    assert lead['status'] == 'sent' and lead['attempts'] == {} and lead['data']['mockup_revision'] == 3, lead
    assert 'pending_design_revision' not in lead['data'] and 'renderer_wait' not in lead['data']
    assert len(provider.calls) == 3  # brief, design, email: the design was never requested twice
    rendered = ai_mockups.load_revision(ledger.root, lead['data']['generation_id'], 3)
    assert rendered['manifest']['stage'] == 'render' and rendered['manifest']['parent_revision'] == 2
    assert rendered['checks']['correction']['requests'] == 0 and rendered['manifest']['calls'] == 0
    assert any('saved design of revision 2 rendered again without a new model request' in e['text'] for e in view['events'])
    assert not view['renderer']['active'] and ledger.box.recipients() == [EMAILS[0]] and sends(ledger.box) == 1
    # The render registered no reservation: the daily accounting counts the two model runs only.
    assert ai_mockups.daily_usage(ledger.root, ai_provider.validate_config(CONFIG))['runs'] == 3


def test_a_saved_design_with_genuine_problems_still_follows_the_correction_workflow_and_its_limit(world):
    """A broken design that arrived during an outage is not rescued by the outage: rendered later, its technical
    problems count as the first design attempt, one correction is requested, and the contact is skipped after the
    configured runs as a design problem (not recoverable)."""
    ledger = world['ledger']
    provider = world['provider']
    renderer = world['renderer'] = VanishingRenderer()
    lead_id = world['leads'][EMAILS[1]]  # Business 1: every design answer has a technical problem
    dashboard, client = start(world, [lead_id])
    now = CLOCK['now'] = 2_000_000_000.0
    drive(dashboard, now)
    lead = dashboard.automation.lead(CAMPAIGN, lead_id)
    assert lead['attempts'] == {} and lead['data']['pending_design_revision'] == 2 and len(provider.calls) == 2
    renderer.gone = False
    drive(dashboard, now + 61)
    view, lead = lead_view(client, EMAILS[1])
    assert lead['status'] == 'skipped' and 'unresolved after 2 attempt(s)' in lead['reason'], lead
    assert 'Proposed concept' in lead['reason'] and 'pending_design_revision' not in lead['data']
    # Render again (no request) found the problems -> attempt 1; the correction run (its design request plus
    # the one in-run correction with screenshots, as in any design run) -> attempt 2. Four requests in all.
    assert len(provider.calls) == 4 and lead['attempts'] == {'mockups': 2}
    skip = view['skips'][0]
    assert skip['kind'] == 'design_problem' and not skip['recoverable']
    assert view['counts']['skipped'] == 1 and ledger.box.sent == []
    # The saved design was rendered again (revision 3, from revision 2) and is not picked up a second time.
    manifests = ai_mockups.revision_manifests(ledger.root, lead['data']['generation_id'])
    assert manifests[3]['stage'] == 'render' and manifests[3]['parent_revision'] == 2
    assert lead['data']['mockup_attempt_revision'] == 4 and manifests[4]['stage'] == 'mockups'


# ---------------------------------------------------------------- local daily AI limits
def test_the_daily_cost_limit_compares_unrounded_accounting_and_names_the_next_allowed_time(tmp_path):
    cfg = ai_provider.validate_config({**PAID, 'limits': {'max_cost_usd_per_run': 0.5, 'max_cost_usd_per_day': 2.0}})
    for cost in (0.5, 0.5, 0.503156):  # three runs estimated at $1.503156 (the live records of 11 November 2026)
        run = ai_mockups.claim_run(tmp_path, cfg)
        ai_mockups.finish_run(tmp_path, run, 'g', 1, cost, requests=1)
    detail = ai_mockups.daily_usage_detail(tmp_path, cfg)
    assert detail['runs'] == 3 and detail['estimated_usd'] == 1.503156 and detail['open_reservations'] == 0
    assert detail['blocked'] and detail['binding'] == 'max_cost_usd_per_day' and detail['projected_usd'] > 2.0
    assert detail['next_allowed_at'] == detail['entries'][0]['started_at'] + 86400  # the oldest run leaves the window
    with pytest.raises(ValueError) as refused:
        ai_mockups.claim_run(tmp_path, cfg)
    text = str(refused.value)
    assert text.startswith('ai_daily_cost_limit') and 'limits.max_cost_usd_per_day = $2.00' in text
    assert '$1.503156' in text and '$2.003156 in total' in text and 'The next run is allowed at' in text
    assert 'billed amount is in the provider console' in text and 'no unfinished run is reserved' in text
    # A run without an end record keeps its reservation and is reported as such; a render registers none.
    open_run = ai_mockups.claim_run(tmp_path, ai_provider.validate_config({**PAID, 'limits': {
        'max_cost_usd_per_run': 0.5, 'max_cost_usd_per_day': 20.0}}))
    ai_mockups.finish_run(tmp_path, ai_mockups.claim_run(tmp_path, cfg, requests_possible=False), 'g', 2, 0, requests=0)
    detail = ai_mockups.daily_usage_detail(tmp_path, cfg)
    assert detail['runs'] == 4 and detail['open_reservations'] == 1 and detail['open_reserved_usd'] == 0.5
    assert any(e['run_id'] == open_run and e['reserved'] for e in detail['entries'])
    assert '1 unfinished run(s) reserved at $0.500000' in ai_mockups.usage_sentence(detail)
    # The boundary admits an exact fit and ignores binary floating-point noise: two runs of $0.10 plus a $0.10
    # reservation fit a $0.30 limit exactly, although the floating-point sum is above 0.3.
    exact = ai_provider.validate_config({**PAID, 'limits': {'max_cost_usd_per_run': 0.1, 'max_cost_usd_per_day': 0.3}})
    folder = tmp_path / 'exact'
    for cost in (0.1, 0.1):
        ai_mockups.finish_run(folder, ai_mockups.claim_run(folder, exact), 'g', 1, cost, requests=1)
    assert 0.1 + 0.1 + 0.1 > 0.3  # the floating-point sum the earlier comparison would have refused
    assert not ai_mockups.daily_usage_detail(folder, exact)['blocked']
    ai_mockups.finish_run(folder, ai_mockups.claim_run(folder, exact), 'g', 1, 0.000001, requests=1)
    assert ai_mockups.daily_usage_detail(folder, exact)['blocked']
    # The run-count limit binds the same way and also names its field.
    counted = ai_provider.validate_config({**CONFIG, 'limits': {'max_runs_per_day': 3}})
    assert ai_mockups.daily_usage_detail(folder, counted)['binding'] == 'max_runs_per_day'
    with pytest.raises(ValueError, match='limits.max_runs_per_day = 3'):
        ai_mockups.claim_run(folder, counted)


def _cost_limited(ledger):
    """config/ai.json (tier "paid") with a $2.00 daily limit and a run ledger already at $1.503156: the next run is
    refused."""
    config_path = ledger.root / 'config/ai.json'
    config_path.write_text(json.dumps({**PAID, 'limits': {'max_cost_usd_per_run': 0.5, 'max_cost_usd_per_day': 2.0}}))
    cfg = ai_provider.validate_config(json.loads(config_path.read_text()))
    run = ai_mockups.claim_run(ledger.root, cfg)
    ai_mockups.finish_run(ledger.root, run, 'synthetic', 1, 1.503156, requests=1)
    return run


def test_a_raised_daily_cost_limit_makes_the_campaign_wait_without_an_attempt_and_shows_the_limit(world):
    ledger = world['ledger']
    provider = world['provider']
    lead_id = world['leads'][EMAILS[0]]
    run = _cost_limited(ledger)
    dashboard, client = start(world, [lead_id])
    now = CLOCK['now'] = 2_000_000_000.0
    drive(dashboard, now)
    view, lead = lead_view(client, EMAILS[0])
    assert lead['status'] == 'pending' and lead['stage'] == 'brief' and lead['attempts'] == {}, lead
    assert provider.calls == [] and view['counts']['skipped'] == 0
    waiting = view['run']['waiting']
    assert waiting.startswith('AI daily limit reached (no contact attempt is used)'), waiting
    assert 'limits.max_cost_usd_per_day = $2.00 in config/ai.json' in waiting and 'next run is allowed at' in waiting
    assert '$1.503156' in waiting and 'billed amount is in the provider console' in waiting
    # The ledger's clock is real time while the campaign clock is synthetic: the wait is bounded below by a minute
    # and above by an hour between checks, never a rapid retry.
    assert now + 60 <= view['run']['waiting_until'] <= now + automation.LIMIT_WAIT_MAX
    assert drive(dashboard, now + 30) == []
    readiness = client.get('/api/automation')['readiness']['ai_limits']
    assert readiness['blocked'] and readiness['binding'] == 'max_cost_usd_per_day' and readiness['money_enforced']
    assert not readiness['free_tier'] and readiness['tier'] == 'paid'
    assert readiness['estimated_usd'] == 1.503156 and 'limits.max_cost_usd_per_day = $2.00' in readiness['sentence']
    # The limit lifts (here: the synthetic run leaves the ledger): the campaign continues, no attempt was spent.
    for name in ('start', 'end'):
        (ledger.root / 'output/ai-concepts/runs' / f'{run}.{name}.json').unlink()
    drive(dashboard, now + automation.LIMIT_WAIT_MAX + 1)
    view, lead = lead_view(client, EMAILS[0])
    assert lead['status'] == 'sent' and lead['attempts'] == {} and ledger.box.recipients() == [EMAILS[0]]
    assert view['run']['waiting'] is None


def test_a_daily_limit_returned_in_a_generation_result_waits_the_same_way(world, monkeypatch):
    from app import dashboard as dash
    provider = world['provider']
    lead_id = world['leads'][EMAILS[0]]
    dashboard, client = start(world, [lead_id])
    now = CLOCK['now'] = 2_000_000_000.0
    original = dash._AutoServices.generate
    returned = []

    def refused(self, params, log):
        returned.append(params['stage'])
        return {'status': 'failed', 'generation_id': 'synthetic', 'revision': 1, 'calls': 0,
                'error': 'ai_daily_cost_limit: the estimated daily cost limit refuses another run. '
                         'limits.max_cost_usd_per_day = $2.00 in config/ai.json (synthetic).'}
    monkeypatch.setattr(dash._AutoServices, 'generate', refused)
    drive(dashboard, now)
    view, lead = lead_view(client, EMAILS[0])
    assert returned == ['brief'] and provider.calls == []
    assert lead['status'] == 'pending' and lead['stage'] == 'brief' and lead['attempts'] == {}, lead
    assert view['run']['waiting'].startswith('AI daily limit reached') and 'limits.max_cost_usd_per_day' in view['run']['waiting']
    assert drive(dashboard, now + 30) == [] and returned == ['brief']
    # The refusal is re-evaluated against the run ledger (here tier "free", which never binds a USD limit): after a
    # minute the stale wait ends and the step is tried once more; the refusal again costs no attempt, and the retry
    # is bounded to once a minute (never a tight loop).
    drive(dashboard, now + 100)
    view, lead = lead_view(client, EMAILS[0])
    assert returned == ['brief', 'brief'] and lead['attempts'] == {} and provider.calls == []
    assert drive(dashboard, now + 130) == [] and returned == ['brief', 'brief']
    # The per-run budget refusing the FIRST call is a configuration block, not an attempt either.
    monkeypatch.setattr(dash._AutoServices, 'generate', lambda self, params, log: {
        'status': 'failed', 'generation_id': 'synthetic', 'revision': 1, 'calls': 0,
        'error': 'ai_cost_limit: the next call could bring this run to an estimated $0.60, above the per-run limit.'})
    drive(dashboard, now + automation.LIMIT_WAIT_MAX + 1)
    view, lead = lead_view(client, EMAILS[0])
    assert lead['attempts'] == {} and view['run']['waiting'].startswith('AI configuration problem')
    monkeypatch.setattr(dash._AutoServices, 'generate', original)
    drive(dashboard, now + automation.LIMIT_WAIT_MAX + 902)
    _, lead = lead_view(client, EMAILS[0])
    assert lead['status'] == 'sent' and lead['attempts'] == {}


def test_historical_renderer_and_daily_limit_skips_are_classified_recoverable_and_never_duplicate_a_send(world):
    """The live records of 11 November 2026: contacts skipped after two "attempts" that were the unavailable Docker
    engine (design received, not rendered) or the daily cost limit."""
    ledger = world['ledger']
    provider = world['provider']
    sent_id, other_id = world['leads'][EMAILS[0]], world['leads'][EMAILS[2]]
    dashboard, client = start(world, [sent_id])
    now = CLOCK['now'] = 2_000_000_000.0
    drive(dashboard, now)
    assert dashboard.automation.lead(CAMPAIGN, sent_id)['status'] == 'sent'
    client.post(f'/api/automation/{CAMPAIGN}/pause', {'operator': 'Synthetic owner'})
    client.post('/api/automation', {**POLICY, 'lead_ids': [sent_id, other_id]})
    renderer_text = ('mockups: unresolved after 2 attempt(s) - technical problems remain: ' + ai_mockups.RENDER_PENDING
                     + 'The isolated mockup renderer image outreach-render:1 is not available. Start Docker Desktop '
                     'and build it. Nothing was rendered. Docker operation failed. failed to connect to the docker '
                     'API at npipe:////./pipe/docker_engine. Use "Render again" when the renderer is available; no '
                     'new model request is needed.')
    limit_text = ('brief: unresolved after 2 attempt(s) - ai_daily_cost_limit: runs in the last 24 hours are estimated '
                  'at $1.50 (unfinished runs at their full $0.50); another run could exceed the $2.00 daily limit in '
                  'config/ai.json.')
    # A sent contact made to look like a renderer skip is never requeued (no duplicate send).
    dashboard.automation.update_lead(CAMPAIGN, sent_id, status='skipped', reason=renderer_text,
                                     attempts={'mockups': 2})
    dashboard.automation.update_lead(CAMPAIGN, other_id, status='skipped', stage='brief', reason=limit_text,
                                     attempts={'brief': 2}, data={'problems': [limit_text]})
    skips = {x['lead_id']: x for x in client.get('/api/automation')['campaigns'][0]['skips']}
    assert skips[sent_id]['kind'] == 'renderer_unavailable' and skips[sent_id]['recoverable']
    assert skips[other_id]['kind'] == 'daily_limit' and skips[other_id]['recoverable']
    preview = client.post(f'/api/automation/{CAMPAIGN}/requeue', {'operator': 'Synthetic owner', 'execute': False})
    assert [x['lead_id'] for x in preview['requeued']] == [other_id] and preview['backup'] is None
    assert 'send attempt exists' in preview['not_requeued'][0]['blockers'][0]
    assert set(preview['readiness']) >= {'renderer', 'renderer_wait', 'ai_provider', 'ai_limits', 'capture', 'blockers'}
    assert preview['readiness']['renderer']['available'] is True and not preview['readiness']['ai_limits']['blocked']
    # A renderer skip whose last revision held the received design keeps it as the design to render.
    dashboard.automation.update_lead(CAMPAIGN, other_id, status='skipped', stage='mockups', reason=renderer_text,
                                     attempts={'mockups': 2}, data={'mockup_attempt_revision': 7, 'problems': [renderer_text]})
    done = client.post(f'/api/automation/{CAMPAIGN}/requeue', {'operator': 'Synthetic owner', 'execute': True})
    assert [x['lead_id'] for x in done['requeued']] == [other_id] and done['run_state'] == 'paused'
    lead = dashboard.automation.lead(CAMPAIGN, other_id)
    assert lead['stage'] == 'check' and lead['attempts'] == {} and lead['data']['pending_design_revision'] == 7
    assert 'mockup_attempt_revision' not in lead['data'] and 'problems' not in lead['data']
    assert lead['data']['requeued'][-1]['kind'] == 'renderer_unavailable'
    # The sent contact stays as it is after the requeue; the campaign runs again: the stale hint (no such revision)
    # is ignored, a design is requested normally, and exactly one more message is sent.
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner'})
    drive(dashboard, now + 100)
    assert dashboard.automation.lead(CAMPAIGN, other_id)['status'] == 'sent'
    assert ledger.box.recipients() == [EMAILS[0], EMAILS[2]] and sends(ledger.box) == 2
    assert not provider.by_company['Business 2']
    drive(dashboard, now + 1000)
    assert sends(ledger.box) == 2 and len(query(ledger, select(s.outbox))) == 2
