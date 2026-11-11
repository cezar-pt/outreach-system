"""Tier-aware budgets and campaign-wide failure handling, with recorded model answers, the stand-in renderer and
mocked Gmail only (no live AI request, no real email).

The owner's installation runs tier "free" with max_runs_per_day 0: hypothetical paid-price estimates must never stop
it, while the run-count limit, the workspace request cap, the provider's own quotas and Retry-After, timeouts and the
bounded content corrections still apply. Tier "paid" keeps its monetary limits; a missing or unknown tier is a clear
configuration block. Every campaign-wide condition (configuration, limits, locks, provider availability, renderer,
an unrecognised failure repeated across contacts) waits without spending contact attempts, stale waits end as soon as
their condition is gone, recovery touches only what it should, and a paused campaign stays paused throughout.
"""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import ai_mockups, ai_provider, automation, schema as s
from test_ai_mockups import FakeProvider
from test_automation import CAMPAIGN, CLOCK, POLICY, clock, drive, sends, world  # noqa: F401 - fixtures
from test_automation_recovery import NOTES, PAID, add_lead, lead_view, no_jitter, outage, start  # noqa: F401
from test_html_mockups import CONFIG
from test_mailer import EMAILS, fonts, ledger, mail, message_id, query  # noqa: F401 - fixtures

FREE_HEADER = 'Free tier — no local monetary budget enforced.'
LIVE_WAIT = ('AI daily limit reached (no contact attempt is used): limits.max_cost_usd_per_day = $2.00 in config/ai.json: '
             'the 40 run(s) of the last 24 hours are estimated at $1.503156 (no unfinished run is reserved) and the next '
             'run reserves its worst case of $0.50 (limits.max_cost_usd_per_run), $2.003156 in total, above the limit. '
             'The next run is allowed at 2026-11-11 21:40:21 (when the oldest counted run leaves the 24-hour window). '
             'These are the application\'s own estimates as a paid-price equivalent; the free tier is not billed, so '
             'this is not a Google charge.')


def write_config(ledger, base=CONFIG, **limits):
    path = ledger.root / 'config/ai.json'
    path.write_text(json.dumps({**base, 'limits': limits} if limits else base))
    return ai_provider.validate_config(json.loads(path.read_text())) if base.get('tier') in ('free', 'paid') else None


def history(root, cfg, costs, unfinished=0):
    """Earlier runs in the 24-hour run ledger at the given estimated costs, plus unfinished (open) runs."""
    for cost in costs:
        ai_mockups.finish_run(root, ai_mockups.claim_run(root, cfg), 'synthetic', 1, cost, requests=1)
    for _ in range(unfinished):
        ai_mockups.claim_run(root, cfg)


# ---------------------------------------------------------------- 1. tier-aware money limits
def test_free_tier_generates_although_earlier_estimates_exceed_both_usd_limits_and_never_sends_twice(world):
    ledger, provider = world['ledger'], world['provider']
    # Both USD limits at their minimum: one worst-case call alone (about $0.08 at the paid list price) is above the
    # per-run limit, and the earlier runs ($5.00 plus an unfinished one) are a hundred times the daily limit.
    cfg = write_config(ledger, max_runs_per_day=0, max_cost_usd_per_run=0.05, max_cost_usd_per_day=0.05)
    history(ledger.root, cfg, [2.5, 2.5], unfinished=1)
    usage = ai_mockups.daily_usage_detail(ledger.root, cfg)
    assert usage['estimated_usd'] >= 5.0 and not usage['blocked'] and usage['money_enforced'] is False
    dashboard, client = start(world, [world['leads'][EMAILS[0]]])
    now = CLOCK['now'] = 2_000_000_000.0
    drive(dashboard, now)
    view, lead = lead_view(client, EMAILS[0])
    assert lead['status'] == 'sent' and lead['attempts'] == {}, lead
    assert len(provider.calls) == 3 and ledger.box.recipients() == [EMAILS[0]] and sends(ledger.box) == 1
    # The paid-price equivalent is still recorded, labelled as information; no money was reserved for the runs.
    revision = ai_mockups.load_revision(ledger.root, lead['data']['generation_id'], lead['data']['mockup_revision'])
    assert revision['manifest']['calls'] >= 1
    calls = json.loads((ledger.root / 'output/ai-concepts' / lead['data']['generation_id'] / 'revisions' / '001'
                        / 'provenance.json').read_text(encoding='utf-8'))['calls']
    assert calls and all(c['cost_basis'].startswith('paid-price equivalent, information only') for c in calls)
    assert all(c['cost_usd'] is not None and c['cost_usd'] > 0 for c in calls)  # token usage and estimates kept
    starts = [json.loads(p.read_text()) for p in (ledger.root / 'output/ai-concepts/runs').glob('*.start.json')]
    assert starts and all(x['reserved_usd'] == 0 and x['tier'] == 'free' for x in starts)
    readiness = client.get('/api/automation')['readiness']
    limits = readiness['ai_limits']
    assert not limits['blocked'] and limits['money_enforced'] is False and limits['sentence'] is None
    assert limits['summary'].startswith(FREE_HEADER) and 'unlimited (limits.max_runs_per_day = 0)' in limits['summary']
    assert 'information only; not a charge and not a limit' in limits['summary']
    # A second scheduler pass (and a restart) never sends the same contact again.
    drive(dashboard, now + 1000)
    dashboard.shutdown()
    dashboard, client = world['start']()
    drive(dashboard, now + 2000)
    assert sends(ledger.box) == 1 and len(query(ledger, select(s.outbox))) == 1
    assert client.get('/api/automation')['campaigns'][0]['counts']['sent'] == 1


def test_free_tier_with_zero_daily_runs_passes_beyond_the_old_run_count_and_the_run_limit_still_works(tmp_path):
    cfg = ai_provider.validate_config({**CONFIG, 'limits': {'max_runs_per_day': 0, 'max_cost_usd_per_run': 0.05,
                                                            'max_cost_usd_per_day': 0.05}})
    history(tmp_path, cfg, [0.04] * 25)  # beyond the old default of 20 runs, and $1.00 against a $0.05 "limit"
    run = ai_mockups.claim_run(tmp_path, cfg)
    assert run and ai_mockups.daily_usage(tmp_path, cfg)['runs'] == 26
    detail = ai_mockups.daily_usage_detail(tmp_path, cfg)
    assert not detail['blocked'] and detail['binding'] is None
    assert detail['limits']['max_cost_usd_per_day'] == 0.05  # the configured value is kept and shown, not applied
    # A configured run-count limit still binds on the free tier, and its message says no money is involved.
    counted = ai_provider.validate_config({**CONFIG, 'limits': {'max_runs_per_day': 20}})
    with pytest.raises(ValueError) as refused:
        ai_mockups.claim_run(tmp_path, counted)
    assert str(refused.value).startswith('ai_daily_limit') and 'tier "free": no local monetary budget' in str(refused.value)
    # The free tier needs no price table to run: a model without a known price is simply not estimated.
    assert ai_provider.text_bound({**cfg, 'text_prices': None}, 1000, 1000, 0, 60) is None
    budget = ai_provider.Budget(0.05, 5, enforce_cost=False)
    entry = {'usage': {'input_tokens': 10, 'output_tokens': 10}}
    assert budget.reserve(None) is None
    budget.record(entry, None, None)
    assert entry['cost_usd'] is None and entry['cost_basis'].startswith('not estimated')


def test_paid_tier_keeps_its_per_run_and_daily_monetary_limits(world, tmp_path):
    # Daily: $1.503156 of earlier runs plus the $0.50 reservation is above $2.00 (the live figures of 11 November).
    tmp_path = tmp_path / 'unit'  # its own run ledger, apart from the campaign's workspace
    paid = ai_provider.validate_config({**PAID, 'limits': {'max_cost_usd_per_run': 0.5, 'max_cost_usd_per_day': 2.0}})
    history(tmp_path, paid, [1.503156])
    with pytest.raises(ValueError, match='ai_daily_cost_limit'):
        ai_mockups.claim_run(tmp_path, paid)
    free = ai_provider.validate_config({**CONFIG, 'limits': {'max_cost_usd_per_run': 0.5, 'max_cost_usd_per_day': 2.0}})
    assert ai_mockups.claim_run(tmp_path, free)  # the same ledger does not stop the free tier
    # Per run: one worst-case call above max_cost_usd_per_run is refused before anything is sent on tier "paid" ...
    tight = {'max_cost_usd_per_run': 0.05, 'max_cost_usd_per_day': 0.05}
    provider = FakeProvider(['{"ok": true}'])
    run = ai_mockups.Run(provider, ai_provider.validate_config({**PAID, 'limits': tight}), lambda *a: None,
                         lambda: False)
    with pytest.raises(ai_provider.BudgetExhausted, match='ai_cost_limit'):
        run.call('test', 'system', [{'text': 'x' * 1000}])
    assert provider.calls == [] and run.budget.calls == 0
    # ... and recorded as information only on tier "free".
    run = ai_mockups.Run(provider, ai_provider.validate_config({**CONFIG, 'limits': tight}), lambda *a: None,
                         lambda: False)
    assert run.call('test', 'system', [{'text': 'x' * 1000}]) == '{"ok": true}' and len(provider.calls) == 1
    assert run.budget.log[0]['cost_basis'].startswith('paid-price equivalent, information only')
    # In a campaign, a paid per-run limit below one call is a configuration block of every contact, never an attempt.
    ledger = world['ledger']
    write_config(ledger, PAID, **tight)
    dashboard, client = start(world, [world['leads'][EMAILS[0]]])
    now = CLOCK['now'] = 2_000_000_000.0
    drive(dashboard, now)
    view, lead = lead_view(client, EMAILS[0])
    assert lead['stage'] == 'brief' and lead['status'] == 'pending' and lead['attempts'] == {}, lead
    assert view['run']['waiting'].startswith('AI configuration problem') and 'ai_cost_limit' in view['run']['waiting']
    assert view['run']['waiting_kind'] == 'config' and world['provider'].calls == []
    limits = client.get('/api/automation')['readiness']['ai_limits']
    assert limits['money_enforced'] is True and limits['summary'].startswith('Tier "paid"')


@pytest.mark.parametrize('tier', [None, 'trial'])
def test_a_missing_or_unknown_tier_blocks_clearly_and_the_corrected_file_ends_the_wait_at_once(world, tier):
    ledger, provider = world['ledger'], world['provider']
    broken = {k: v for k, v in CONFIG.items() if k != 'tier'}
    if tier:
        broken['tier'] = tier
    dashboard, client = start(world, [world['leads'][EMAILS[0]]])
    write_config(ledger, broken)  # broken after the campaign was saved and started
    # Saving a policy refuses such a file with the same clear reason.
    status, refused, _ = client.request('POST', '/api/automation', {**POLICY, 'lead_ids': [world['leads'][EMAILS[0]]]})
    assert status == 400 and 'tier' in refused['error']
    now = CLOCK['now'] = 2_000_000_000.0
    drive(dashboard, now)
    view, lead = lead_view(client, EMAILS[0])
    assert lead['stage'] == 'brief' and lead['status'] == 'pending' and lead['attempts'] == {}, lead
    waiting = view['run']['waiting']
    assert waiting.startswith('AI configuration problem') and 'ai_config_invalid' in waiting and 'tier' in waiting
    assert 'Setup → AI concept generation' in waiting and 'on the Setup page' not in waiting
    assert view['run']['waiting_kind'] == 'config' and provider.calls == [] and view['counts']['skipped'] == 0
    # Never read as free (unlimited): the readiness shows no budget at all and lists the configuration block.
    assert client.get('/api/automation')['readiness']['ai_limits'] is None
    blockers = automation.readiness(dashboard.automation, ledger.root, world['renderer'])['blockers']
    assert any(b.startswith('AI configuration: ai_config_invalid') for b in blockers), blockers
    assert drive(dashboard, now + 100) == []
    # The corrected file ends the wait on the next tick, long before its recorded 15-minute deadline.
    write_config(ledger)
    drive(dashboard, now + 105)
    view, lead = lead_view(client, EMAILS[0])
    assert lead['status'] == 'sent' and lead['attempts'] == {} and sends(ledger.box) == 1, lead
    assert any(e['text'].startswith('Wait ended: the configuration is valid again') for e in view['events'])


# ---------------------------------------------------------------- 2. one classification for raised and returned errors
CASES = [
    ('ai_daily_cost_limit: the estimated daily cost limit refuses another run.', automation.Wait, 'limit'),
    ('ai_daily_limit: 20 generation runs in the last 24 hours reached the limit in config/ai.json.', automation.Wait,
     'limit'),
    ('ai_request_cap: 5 of the 5 provider requests allowed in this workspace have been used.', automation.Wait, 'limit'),
    ('ai_run_ledger_busy: another run is being registered.', automation.Wait, 'busy'),
    ('ai_request_cap_busy: another request is being counted.', automation.Wait, 'busy'),
    ('ai_config_invalid: config/ai.json has no "tier".', automation.Wait, 'config'),
    ('ai_not_ready: AI generation is not ready - The environment variable GEMINI_API_KEY is not set.', automation.Wait,
     'config'),
    ('ai_daily_limit: AI generation is not ready - the key is missing (wording before codes were separated).',
     automation.Wait, 'config'),
    ('ai_credentials_missing: set GEMINI_API_KEY and restart the dashboard.', automation.Wait, 'config'),
    ('ai_cost_limit: the next call could bring this run to an estimated $0.60, above the $0.50 limit.', automation.Wait,
     'config'),
    ('ai_auth_failed: the provider did not accept the API key (HTTP 401).', automation.Wait, 'access'),
    ('ai_free_tier_unavailable: Google reports that the Gemini API free tier is not available.', automation.Wait,
     'access'),
    ('ai_model_not_found: the configured model is not available to this key (HTTP 404).', automation.Wait, 'access'),
    ('ai_provider_unavailable: overloaded (HTTP 503). The provider asks to wait 120 s.', automation.ProviderWait, 120),
    ('ai_rate_limited: the free-tier rate limit was reached. The provider suggests waiting 45 s.',
     automation.ProviderWait, 45),
    ('ai_quota_daily: the daily free-tier request quota is used up.', automation.ProviderWait, automation.AI_BACKOFF_MAX),
    ('ai_timeout: the provider did not finish in time.', automation.ProviderWait, None),
]


def _services(tmp_path, outcome):
    (tmp_path / 'config').mkdir(exist_ok=True)
    (tmp_path / 'config/ai.json').write_text(json.dumps(CONFIG))

    def generate(params, log):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    return SimpleNamespace(root=tmp_path, generate=generate)


@pytest.mark.parametrize('text,expected,detail', CASES, ids=[c[0].split(':')[0] + f'-{i}' for i, c in enumerate(CASES)])
def test_raised_and_returned_errors_are_classified_alike(tmp_path, text, expected, detail):
    store = automation.Store(tmp_path)
    policy, lead = {'campaign': 'c', 'version': 1}, {'lead_id': 'L'}
    outcomes = []
    for outcome in (ValueError(text), {'status': 'failed', 'error': text, 'calls': 0, 'generation_id': 'g', 'revision': 1}):
        with pytest.raises((automation.Wait, automation.ProviderWait)) as caught:
            automation._generate(_services(tmp_path, outcome), store, policy, lead, {'stage': 'brief'}, lambda *a: None)
        outcomes.append(caught.value)
    raised, returned = outcomes
    assert type(raised) is type(returned) is expected
    if expected is automation.Wait:
        assert raised.kind == returned.kind == detail
    else:
        assert raised.retry_after == returned.retry_after == detail
    # Wrapped by a later stage (a recorded skip reason), the same code keeps its class.
    assert ai_provider.error_class(f'brief: unresolved after 2 attempt(s) - {text}')[1] == ai_provider.error_class(text)[1]


def test_content_and_budget_after_a_call_stay_ordinary_attempts(tmp_path):
    store = automation.Store(tmp_path)
    policy, lead = {'campaign': 'c', 'version': 1}, {'lead_id': 'L'}
    for text, calls in (('ai_design_invalid: the design still had problems after one correction: x', 2),
                        ('ai_cost_limit: the next call could bring this run above its limit.', 3),
                        ('ai_call_limit: this run already made 5 model calls (limit 5).', 5)):
        result = {'status': 'failed', 'error': text, 'calls': calls, 'generation_id': 'g', 'revision': 1}
        assert automation._generate(_services(tmp_path, result), store, policy, lead, {'stage': 'brief'},
                                    lambda *a: None)[0] is result
    with pytest.raises(ValueError, match='ai_brief_invalid'):
        automation._generate(_services(tmp_path, ValueError('ai_brief_invalid: x')), store, policy, lead,
                             {'stage': 'brief'}, lambda *a: None)
    assert automation.failure_signature(ValueError(), 'brief: ai_brief_invalid: the brief still had problems') is None
    assert automation.failure_signature(ValueError(), 'technical problems remain: x') is None
    assert automation.failure_signature(ValueError(), 'brief: ai_provider_error: the provider failed') == 'ai_provider_error'
    # The historical skip texts of 11 November are classified by the same table.
    assert ai_provider.error_class('brief: unresolved after 2 attempt(s) - ai_daily_cost_limit: runs ...') == \
        ('ai_daily_cost_limit', 'limit')


# ---------------------------------------------------------------- 3. stale waits end; unrelated state stays
def test_a_stale_free_tier_cost_wait_ends_without_touching_the_provider_cooldown_or_the_pause(world):
    ledger, provider = world['ledger'], world['provider']
    write_config(ledger, max_runs_per_day=0, max_cost_usd_per_run=0.5, max_cost_usd_per_day=2.0)
    lead_id = world['leads'][EMAILS[0]]
    dashboard, client = start(world, [lead_id])
    now = CLOCK['now'] = 2_000_000_000.0
    store = dashboard.automation
    # The live state before this fix: a legacy wait (no kind recorded) an hour into the future, and its text on the
    # waiting contact, recorded a while ago. A provider cooldown runs at the same time.
    CLOCK['now'] = now - 600
    store.set_run(CAMPAIGN, waiting=LIVE_WAIT, waiting_until=now + 3000)
    store.update_lead(CAMPAIGN, lead_id, reason=LIVE_WAIT)
    CLOCK['now'] = now
    until, _ = store.ai_error('ai_provider_unavailable: synthetic 503', retry_after=120)
    drive(dashboard, now)
    run = store.run(CAMPAIGN)
    assert run['waiting'] is None and run['waiting_until'] is None and run['state'] == 'running', run
    state = store.ai_state()
    assert state['active'] and state['backoff_until'] == until  # the cooldown is untouched
    view, lead = lead_view(client, EMAILS[0])
    assert lead['stage'] == 'brief' and lead['attempts'] == {} and provider.calls == []  # model steps still wait
    assert any('Wait ended: the local AI limits admit a run again' in e['text'] for e in view['events'])
    drive(dashboard, now + 121)
    assert dashboard.automation.lead(CAMPAIGN, lead_id)['status'] == 'sent' and sends(ledger.box) == 1
    # Paused: the stale wait ends, the pause stays, nothing is scheduled.
    client.post(f'/api/automation/{CAMPAIGN}/pause', {'operator': 'Synthetic owner'})
    store.set_run(CAMPAIGN, waiting=LIVE_WAIT, waiting_until=now + 9999)
    assert dashboard.automation_tick(now + 200) == []
    run = store.run(CAMPAIGN)
    assert run['state'] == 'paused' and run['waiting'] is None and run['waiting_until'] is None
    # On tier "paid" the same ledger still binds, so a real limit wait is not ended early.
    write_config(ledger, PAID, max_cost_usd_per_run=0.5, max_cost_usd_per_day=0.5)
    paid = ai_provider.validate_config(json.loads((ledger.root / 'config/ai.json').read_text()))
    if not ai_mockups.daily_usage_detail(ledger.root, paid)['blocked']:
        history(ledger.root, paid, [0.4])
    assert ai_mockups.daily_usage_detail(ledger.root, paid)['blocked']
    store.set_run(CAMPAIGN, waiting=automation.LIMIT_WAIT + 'synthetic', waiting_until=now + 9999, waiting_kind='limit')
    dashboard.automation_tick(now + 300)
    assert store.run(CAMPAIGN)['waiting'].startswith(automation.LIMIT_WAIT)


# ---------------------------------------------------------------- 4. provider waits: Retry-After, quotas, request cap
def test_retry_after_longer_than_an_hour_is_honoured_and_persists(world):
    ledger, provider = world['ledger'], world['provider']
    provider.by_company['Business 0'].insert(0, outage(retry_after=7200))
    lead_id = world['leads'][EMAILS[0]]
    dashboard, client = start(world, [lead_id])
    now = CLOCK['now'] = 2_000_000_000.0
    drive(dashboard, now)
    state = dashboard.automation.ai_state()
    assert state['backoff_until'] == now + 7200 and len(provider.calls) == 1
    # Persisted across a restart; nothing is requested before the provider's time, however long.
    dashboard.shutdown()
    dashboard, client = world['start']()
    assert dashboard.automation.ai_state()['backoff_until'] == now + 7200
    drive(dashboard, now + 3601)
    assert len(provider.calls) == 1
    drive(dashboard, now + 7201)
    _, lead = lead_view(client, EMAILS[0])
    assert lead['status'] == 'sent' and lead['attempts'] == {} and sends(ledger.box) == 1
    # Only an implausible value is bounded (two days).
    until, _ = dashboard.automation.ai_error('synthetic', retry_after=10 ** 7, now=now)
    assert until == now + automation.AI_RETRY_AFTER_MAX


def test_an_exhausted_provider_quota_and_the_request_cap_wait_without_attempts(world):
    ledger, provider = world['ledger'], world['provider']
    quota = ai_provider.ProviderError('ai_quota_daily: the daily free-tier request quota for gemini-3.5-flash-lite is '
                                      'used up (HTTP 429 RESOURCE_EXHAUSTED).', spend='none')
    provider.by_company['Business 0'].insert(0, quota)
    lead_id = world['leads'][EMAILS[0]]
    dashboard, client = start(world, [lead_id])
    now = CLOCK['now'] = 2_000_000_000.0
    drive(dashboard, now)
    state = dashboard.automation.ai_state()
    # No reset information: an hour at once, never a 30-second probe of an exhausted daily quota.
    assert state['backoff_until'] == now + automation.AI_BACKOFF_MAX and len(provider.calls) == 1
    _, lead = lead_view(client, EMAILS[0])
    assert lead['stage'] == 'brief' and lead['attempts'] == {}
    # The workspace request cap still applies on the free tier: reached, the campaign waits (no request, no attempt).
    used = ai_mockups.request_cap(ledger.root)['used']
    ai_mockups.set_request_cap(ledger.root, used, 'Synthetic owner', 'Cap reached in this test.')
    drive(dashboard, now + automation.AI_BACKOFF_MAX + 1)
    view, lead = lead_view(client, EMAILS[0])
    assert len(provider.calls) == 1 and lead['attempts'] == {} and 'ai_request_cap' in view['run']['waiting']
    assert view['run']['waiting_kind'] == 'limit'
    readiness = automation.readiness(dashboard.automation, ledger.root, world['renderer'])
    assert readiness['request_cap'] == {'limit': used, 'used': used}
    assert any(b.startswith('AI request cap') for b in readiness['blockers'])
    # Raising the cap is the owner's explicit decision; the wait then ends within a minute instead of after an hour.
    ai_mockups.set_request_cap(ledger.root, used + 10, 'Synthetic owner', 'Raised in this test.')
    drive(dashboard, now + automation.AI_BACKOFF_MAX + 1 + automation.REFRESH_MIN_AGE)
    assert dashboard.automation.lead(CAMPAIGN, lead_id)['status'] == 'sent' and sends(ledger.box) == 1


# ---------------------------------------------------------------- 5. shared faults never sweep through the list
def test_one_unrecognised_shared_failure_never_skips_the_contacts(world):
    ledger, provider = world['ledger'], world['provider']
    teapot = 'ai_provider_error: the provider failed (HTTP 418 TEAPOT); try again later.'
    for company in ('Business 0', 'Business 2'):
        provider.by_company[company].insert(0, ai_provider.ProviderError(teapot, spend='none'))
    ids = [world['leads'][EMAILS[0]], world['leads'][EMAILS[2]]]
    dashboard, client = start(world, ids)
    now = CLOCK['now'] = 2_000_000_000.0
    drive(dashboard, now)
    view = client.get('/api/automation')['campaigns'][0]
    leads = {x['lead_id']: x for x in view['leads']}
    assert all(leads[i]['status'] == 'pending' and leads[i]['stage'] == 'brief' for i in ids), leads
    assert sum(sum(leads[i]['attempts'].values()) for i in ids) <= 1  # the second identical failure used none
    assert view['run']['waiting_kind'] == 'breaker' and 'looks campaign-wide' in view['run']['waiting']
    assert view['counts']['skipped'] == 0 and len(provider.calls) == 2
    assert drive(dashboard, now + 100) == []  # bounded wait, no rapid retries
    drive(dashboard, now + automation.BREAKER_WAIT + 1)
    drive(dashboard, now + automation.BREAKER_WAIT + 200)
    assert ledger.box.recipients() == [EMAILS[0], EMAILS[2]] and sends(ledger.box) == 2
    assert client.get('/api/automation')['campaigns'][0]['counts']['skipped'] == 0


def test_a_provider_access_refusal_waits_its_full_time_and_spends_no_attempt(world):
    ledger, provider = world['ledger'], world['provider']
    refused = 'ai_model_not_found: the configured model gemini-3.5-flash-lite is not available to this key (HTTP 404).'
    for company in ('Business 0', 'Business 2'):
        provider.by_company[company].insert(0, ai_provider.ProviderError(refused, spend='none'))
    ids = [world['leads'][EMAILS[0]], world['leads'][EMAILS[2]]]
    dashboard, client = start(world, ids)
    now = CLOCK['now'] = 2_000_000_000.0
    drive(dashboard, now)
    view = client.get('/api/automation')['campaigns'][0]
    assert view['run']['waiting_kind'] == 'access' and 'ai_model_not_found' in view['run']['waiting']
    assert all(x['attempts'] == {} and x['status'] == 'pending' for x in view['leads'])
    calls = len(provider.calls)
    # The configuration file is valid, but only another request can tell whether access is back: no early retry.
    assert drive(dashboard, now + 100) == [] and len(provider.calls) == calls
    for company in ('Business 0', 'Business 2'):  # access restored (the next answers are the normal ones)
        provider.by_company[company] = [a for a in provider.by_company[company] if not isinstance(a, Exception)]
    drive(dashboard, now + automation.CONFIG_WAIT_SECONDS + 1)
    drive(dashboard, now + automation.CONFIG_WAIT_SECONDS + 200)
    assert sends(ledger.box) == 2 and client.get('/api/automation')['campaigns'][0]['counts']['skipped'] == 0


def test_an_unavailable_picture_renderer_is_an_infrastructure_wait(world, monkeypatch):
    from app import raster
    ledger = world['ledger']
    real = raster.export_rasters

    def unavailable(*args, **kwargs):
        raise raster.RendererUnavailable('Offline raster renderer unavailable; install requirements-raster.lock.txt.')
    monkeypatch.setattr(raster, 'export_rasters', unavailable)
    lead_id = world['leads'][EMAILS[0]]
    dashboard, client = start(world, [lead_id])
    now = CLOCK['now'] = 2_000_000_000.0
    drive(dashboard, now)
    view, lead = lead_view(client, EMAILS[0])
    assert lead['stage'] == 'raster' and lead['status'] == 'pending' and lead['attempts'] == {}, lead
    assert view['run']['waiting_kind'] == 'infrastructure' and sends(ledger.box) == 0
    monkeypatch.setattr(raster, 'export_rasters', real)
    drive(dashboard, now + 901)
    assert dashboard.automation.lead(CAMPAIGN, lead_id)['status'] == 'sent' and sends(ledger.box) == 1


# ---------------------------------------------------------------- 6. recovery: targeted, never touching stops or sends
def test_attempt_recovery_restores_only_misattributed_attempts_and_preserves_every_stop_and_send(world):
    ledger = world['ledger']
    sent_id = world['leads'][EMAILS[0]]
    dashboard, client = start(world, [sent_id])
    now = CLOCK['now'] = 2_000_000_000.0
    drive(dashboard, now)
    assert dashboard.automation.lead(CAMPAIGN, sent_id)['status'] == 'sent'
    client.post(f'/api/automation/{CAMPAIGN}/pause', {'operator': 'Synthetic owner'})
    extra = [add_lead(ledger, n, '', NOTES)['id'] for n in (21, 22, 23, 24, 25, 26)]
    uncertain, replied, opted_out, suppressed, budget, design = extra
    client.post('/api/automation', {**POLICY, 'lead_ids': [sent_id, *extra]})
    store = dashboard.automation
    limit_text = ('ai_daily_cost_limit: runs in the last 24 hours are estimated at $1.50 (unfinished runs at their full '
                  '$0.50); another run could exceed the $2.00 daily limit in config/ai.json.')
    store.update_lead(CAMPAIGN, uncertain, stage='send', status='uncertain', attempts={'mockups': 1},
                      reason='Send outcome uncertain: reconciled from Sent evidence before anything else.',
                      data={'outbox_id': 'synthetic-outbox'})
    store.update_lead(CAMPAIGN, replied, stage='sent', status='sent', data={'mailbox': 'replied (synthetic)'})
    store.update_lead(CAMPAIGN, opted_out, stage='sent', status='sent', data={'mailbox': 'opted out (synthetic)'})
    store.update_lead(CAMPAIGN, suppressed, stage='check', status='skipped', reason='Suppressed: synthetic suppression.')
    for lead_id, reason in ((uncertain, limit_text), (budget, limit_text),
                            (design, 'technical problems remain: synthetic genuine problem')):
        store.event(CAMPAIGN, f'Business: mockups attempt 1 of 2 failed - {reason}', 'warning', lead_id)
    store.update_lead(CAMPAIGN, budget, stage='mockups', status='pending', attempts={'mockups': 1})
    store.update_lead(CAMPAIGN, design, stage='mockups', status='pending', attempts={'mockups': 1})
    before = {x['lead_id']: x for x in store.leads(CAMPAIGN)}
    with store.connect() as conn:
        sends_before = conn.execute('SELECT * FROM sends ORDER BY attempt_id').fetchall()
    # Preview: exactly one contact, the one whose attempt the old daily cost limit spent.
    preview = automation.restore_attempts(store, CAMPAIGN, 'Synthetic owner')
    assert [x['lead_id'] for x in preview['restore']] == [budget] and preview['backup'] is None
    assert store.leads(CAMPAIGN) == list(before.values())
    done = automation.restore_attempts(store, CAMPAIGN, 'Synthetic owner', execute=True)
    assert [x['lead_id'] for x in done['restore']] == [budget] and done['backup'] and done['run_state'] == 'paused'
    after = {x['lead_id']: x for x in store.leads(CAMPAIGN)}
    assert after[budget]['attempts'] == {} and after[budget]['stage'] == 'mockups'
    assert after[budget]['data']['attempts_restored'][0]['count'] == 1
    for lead_id in (sent_id, uncertain, replied, opted_out, suppressed, design):
        assert {k: v for k, v in after[lead_id].items() if k != 'updated_at'} == \
               {k: v for k, v in before[lead_id].items() if k != 'updated_at'}, lead_id
    # Requeue leaves the suppression (a genuine stop) and every non-skipped contact alone.
    requeued = client.post(f'/api/automation/{CAMPAIGN}/requeue', {'operator': 'Synthetic owner', 'execute': True})
    assert requeued['requeued'] == [] and requeued['run_state'] == 'paused'
    with store.connect() as conn:
        assert conn.execute('SELECT * FROM sends ORDER BY attempt_id').fetchall() == sends_before
    assert store.run(CAMPAIGN)['state'] == 'paused' and sends(ledger.box) == 1
    # Idempotent: nothing is left to restore.
    assert automation.restore_attempts(store, CAMPAIGN, 'Synthetic owner', execute=True)['restore'] == []
    with pytest.raises(ValueError, match='automation_restore_running'):
        client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner'})
        automation.restore_attempts(store, CAMPAIGN, 'Synthetic owner', execute=True)


def test_a_paused_campaign_stays_paused_through_restart_recovery_and_configuration_changes(world):
    ledger, provider = world['ledger'], world['provider']
    lead_id = world['leads'][EMAILS[0]]
    dashboard, client = start(world, [lead_id])
    now = CLOCK['now'] = 2_000_000_000.0
    client.post(f'/api/automation/{CAMPAIGN}/pause', {'operator': 'Synthetic owner'})
    store = dashboard.automation
    write_config(ledger, {k: v for k, v in CONFIG.items() if k != 'tier'})  # invalid
    assert dashboard.automation_tick(now) == []
    dashboard.shutdown()
    dashboard, client = world['start']()  # restart: recovery runs
    store = dashboard.automation
    write_config(ledger)  # corrected
    store.set_run(CAMPAIGN, waiting=LIVE_WAIT, waiting_until=now + 3600)
    assert drive(dashboard, now + 10) == []
    automation.restore_attempts(store, CAMPAIGN, 'Synthetic owner', execute=True)
    client.post(f'/api/automation/{CAMPAIGN}/requeue', {'operator': 'Synthetic owner', 'execute': True})
    write_config(ledger, PAID, max_cost_usd_per_run=0.5, max_cost_usd_per_day=0.5)
    assert drive(dashboard, now + 5000) == []
    run = store.run(CAMPAIGN)
    assert run['state'] == 'paused' and run['waiting'] is None
    assert provider.calls == [] and sends(ledger.box) == 0
    assert dashboard.automation.lead(CAMPAIGN, lead_id)['stage'] == 'check'


# ---------------------------------------------------------------- 7. renderer smoke states (application path)
def test_the_renderer_smoke_check_tells_an_unreachable_engine_from_a_failing_render():
    from app import mockup_render

    class Stand(object):
        def __init__(self, outcome):
            self.outcome = outcome

        def status(self, probe=False):
            return {'available': True, 'state': 'ready', 'image': 'sha256:' + '0' * 64}

        def render(self, jobs, files=None, timeout=240, identity=False):
            raise self.outcome
    unreachable = mockup_render.smoke_check(Stand(mockup_render.RenderUnavailable('Docker operation failed (stand-in)')))
    assert not unreachable['available'] and unreachable['state'] == 'docker_not_running'
    failing = mockup_render.smoke_check(Stand(ValueError('render_worker_failed: synthetic page crashed')))
    assert not failing['available'] and failing['state'] == 'render_failed' and 'Rebuild' in failing['action']
