"""AI provider configuration and the Gemini adapter the concept generator calls.

Configuration is config/ai.json (personal, never shipped; config/ai.example.json documents it). The API key is
read server-side from the environment variable the configuration names (default GEMINI_API_KEY; a Windows user
environment variable is preferred because the project folder may be synchronised). When the process was started
before the variable was set, the Windows user environment is read directly (the value is kept out of os.environ,
so it never reaches a child process). The key is never returned, logged or written to a record: status reports
only whether it is present and where it was found, and provider error text is redacted.

"tier" says which Gemini API tier the operator intends to use. "free" (the default) accepts only text models whose
published pricing lists free-tier input and output (FREE_TIER_TEXT) and no image model, because no Gemini image
model has a free tier: a free-tier configuration can never request a separately billed picture. Google decides
free-tier eligibility per Google Cloud project; a project that is refused (HTTP 403 "free tier is not available for
this project") is reported as ai_free_tier_unavailable and not asked again in this process. The application never
enables billing, switches to another model or retries to get around a refusal. "paid" allows any priced model.

The adapter uses Google's official SDK (google-genai, requirements-ai.lock.txt) against the Gemini API:
- text and JSON from the configured text model (generate_content, JSON response mode, thinking level); the
  answers are validated field by field by the caller and never executed;
- with tier "paid" only, one image per run from the configured image model (response_modalities IMAGE).
Every request is bounded before it is sent: a deliberately high local estimate of the input tokens and the
output-token ceiling (which includes thinking tokens) give a worst-case cost at the listed prices, and that
worst case must fit the run's remaining budget. One call is exactly one HTTP request: SDK retries are set to a
single attempt and automatic continuation (the SDK's default of re-sending a request that stopped with
CONTINUATION) is off. A request that the provider blocks or that stops for safety is reported, never retried
and never sent to another model. A cancelled or timed-out call closes its connection and is charged at its
worst case.

Costs are ESTIMATES: provider-reported token usage multiplied by the list prices below (or "prices" in
config/ai.json). The billed amount is only in the provider's billing console. On the free tier nothing is billed
while the project stays on the free tier; the same figures are then a paid-price equivalent that bounds what the
usage would cost if billing were later linked to the project.
"""
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
import threading
import time

from app.paths import ROOT

CONFIG = Path('config') / 'ai.json'
PROVIDERS = ('gemini',)
VERSION = 2
TIERS = ('free', 'paid')
# Text models whose Standard pricing lists "Free of charge" input and output in the Free Tier column
# (ai.google.dev/gemini-api/docs/pricing, checked 31 October 2026). Every image model there shows "Not available".
FREE_TIER_TEXT = ('gemini-3.5-flash-lite',)
DEFAULT_TEXT_MODEL = 'gemini-3.5-flash-lite'
# Standard-tier Gemini API list prices in USD per million tokens, from ai.google.dev/gemini-api/docs/pricing,
# checked 31 October 2026. Text: (effective from YYYY-MM-DD UTC, input, output including thinking, cached input),
# newest first; '' is the earliest known price. Prompts are refused above PROMPT_LIMIT tokens, so tiered prices
# for longer prompts never apply.
TEXT_PRICES = {
    'gemini-4-argon': (('2026-12-01', 4.00, 20.00, 0.20), ('', 2.00, 10.00, 0.10)),
    'gemini-3.8-flash': (('2027-01-01', 1.50, 7.50, 0.15), ('', 0.75, 3.75, 0.075)),
    'gemini-3.6-flash': (('2027-01-01', 1.50, 7.50, 0.15), ('', 0.75, 3.75, 0.075)),
    'gemini-3.1-pro-preview': (('', 2.00, 12.00, 0.20),),
    'gemini-3-flash-preview': (('', 0.50, 3.00, 0.05),),
    'gemini-3.5-flash-lite': (('', 0.30, 2.50, 0.03),),
}
# Thinking levels each text model accepts (ai.google.dev/gemini-api/docs/thinking, 31 October 2026).
THINKING = {'gemini-4-argon': ('low', 'medium', 'high'), 'gemini-3.8-flash': ('low', 'medium', 'high'),
            'gemini-3.6-flash': ('minimal', 'low', 'medium', 'high'),
            'gemini-3.5-flash-lite': ('minimal', 'low', 'medium', 'high'),
            'gemini-3.1-pro-preview': ('low', 'medium', 'high'), 'gemini-3-flash-preview': ('minimal', 'low', 'medium', 'high')}
# Image models: input, text and thinking output, image output (USD per million tokens) and the output sizes
# each accepts (1K images are 1,120 output tokens on all four).
IMAGE_PRICES = {
    'gemini-nano-banana-2.1': {'input': 1.50, 'text_output': 7.50, 'image_output': 30.00, 'sizes': ('1K', '2K', '4K')},
    'gemini-3.1-flash-image': {'input': 0.50, 'text_output': 3.00, 'image_output': 60.00,
                               'sizes': ('0.5K', '1K', '2K', '4K')},
    'gemini-3.1-flash-lite-image': {'input': 0.25, 'text_output': 1.50, 'image_output': 30.00, 'sizes': ('1K',)},
    'gemini-3-pro-image': {'input': 2.00, 'text_output': 12.00, 'image_output': 120.00, 'sizes': ('1K', '2K', '4K')},
}
LEVELS = ('minimal', 'low', 'medium', 'high')
ASPECT_RATIOS = ('1:1', '3:2', '2:3', '3:4', '4:3', '4:5', '5:4', '9:16', '16:9', '21:9')
PROMPT_LIMIT = 200_000
# Local input estimate: at most two UTF-8 bytes per token (real text is about four characters per token) plus
# a generous allowance per image; the provider-reported count is recorded beside it after the call.
BYTES_PER_TOKEN, IMAGE_TOKENS, ESTIMATE_SLACK = 2, 2600, 64
DEFAULT_LIMITS = {'request_timeout_seconds': 420, 'max_output_tokens': 32000, 'max_image_output_tokens': 8192,
                  'max_model_calls_per_run': 5, 'max_images_per_run': 1, 'max_cost_usd_per_run': 3.0,
                  'max_runs_per_day': 20, 'max_cost_usd_per_day': 15.0, 'visual_review_rounds': 1}
LIMIT_RANGES = {'request_timeout_seconds': (30, 1800), 'max_output_tokens': (4000, 65536),
                'max_image_output_tokens': (2048, 32768), 'max_model_calls_per_run': (2, 8),
                # max_runs_per_day 0 = no local daily run limit (the provider's own quotas, the request cap, the
                # daily cost limit on tier "paid", cooldowns and every sending limit still apply). The two USD
                # limits are enforced only on tier "paid" (MONEY_LIMITS); on tier "free" they are kept, validated
                # for a later switch to "paid", and never refuse a request, a run or a campaign step.
                'max_images_per_run': (0, 2), 'max_cost_usd_per_run': (0.05, 50.0), 'max_runs_per_day': (0, 200),
                'max_cost_usd_per_day': (0.05, 500.0), 'visual_review_rounds': (0, 1)}
ENV_NAME = re.compile(r'[A-Z][A-Z0-9_]{2,63}')
MODEL_ID = re.compile(r'gemini-[a-z0-9][a-z0-9.\-]{1,60}')
COST_NOTE = ('Estimated from provider-reported token usage (input, output, thinking and image tokens) and the list '
             'prices in the configuration (worst-case bound where usage was not reported); the billed amount is shown '
             'only in the provider billing console.')
FREE_COST_NOTE = ('Free tier: Google does not bill these requests while the project stays on the free tier. Dollar '
                  'figures are a paid-price equivalent (provider-reported tokens at the paid list price, worst case where '
                  'usage was not reported) and bound what the same usage would cost if billing were linked to the '
                  'project; they never authorise spending.')
# Local monetary limits are a protection against billed spending: they apply on tier "paid" only. On tier "free"
# (an application setting, not proof of the Google project's billing status) the run-count limit, the workspace
# request cap, the per-run call limit, timeouts, token limits and the provider's own quotas still apply, and the
# paid-price equivalent stays recorded as information.
MONEY_LIMITS = ('max_cost_usd_per_run', 'max_cost_usd_per_day')
FREE_BUDGET_NOTE = ('Free tier: no local monetary budget is enforced (limits.max_cost_usd_per_run and '
                    'limits.max_cost_usd_per_day apply only with tier "paid"). Paid-price equivalents are recorded as '
                    'information only; they are not charges and never stop a run.')
SECRET =re.compile(r'AIza[0-9A-Za-z_\-]{20,}|AQ\.[0-9A-Za-z_\-.]{20,}|(?i:(?:key|token|authorization)[=:]\s*)\S+')
FREE_TIER_REFUSED = re.compile(r'free tier is not available|free tier (?:is )?unavailable', re.I)
_REJECTED = set()  # fingerprints of keys the provider rejected in this process; never retried
_UNAVAILABLE = set()  # fingerprints of keys whose project was refused the free tier in this process; not asked again


RENDERERS = ('html', 'layout')
REFERENCE_PATH = re.compile(r'data/ai-references/[A-Za-z0-9][A-Za-z0-9._-]{0,80}\.png')


class ProviderError(ValueError):
    """A provider call failed. The message is a fixed code plus plain guidance and redacted provider text.

    spend: 'none' (rejected before processing), 'unknown' (it may have been processed and billed) or a usage dict
    the provider reported (for example a blocked answer, which can be billed). retry_after: the delay in seconds the
    provider suggested for a rate limit, for display only (nothing here waits or retries)."""

    def __init__(self, message, spend='unknown', retry_after=None):
        super().__init__(message)
        self.spend = spend
        self.retry_after = retry_after


class BudgetExhausted(ProviderError):
    def __init__(self, message):
        super().__init__(message, spend='none')


class Cancelled(Exception):
    """The operator cancelled while a call was in flight (it may have been billed in part)."""


def config_path(root=ROOT):
    return Path(root) / CONFIG


def load_config(root=ROOT):
    """The validated configuration, or None when config/ai.json does not exist (AI generation not set up)."""
    path = config_path(root)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_bytes()[:65537])
    except (OSError, ValueError) as exc:
        raise ValueError('ai_config_invalid: config/ai.json is not valid JSON.') from exc
    return validate_config(data)


def _price_pair(value, keys, where):
    if not isinstance(value, dict) or set(value) != set(keys) \
            or not all(type(value[k]) in (int, float) and 0 <= value[k] <= 1000 for k in keys):
        raise ValueError(f'ai_config_invalid: {where} is {{{", ".join(keys)}}} in USD per million tokens.')
    return {k: float(value[k]) for k in keys}


def validate_config(data):
    if isinstance(data, dict) and (data.get('provider') == 'anthropic' or data.get('version') == 1):
        raise ValueError('ai_config_obsolete: config/ai.json describes the removed Anthropic integration. Replace it '
                         'with a copy of config/ai.example.json (Gemini) and set the GEMINI_API_KEY variable.')
    allowed = {'version', 'provider', 'tier', 'text_model', 'thinking_level', 'image_model', 'image_size',
               'api_key_env', 'prices', 'limits', 'mockup_renderer', 'visual_references'}
    if not isinstance(data, dict) or set(data) - allowed or data.get('version') != VERSION:
        raise ValueError(f'ai_config_invalid: config/ai.json needs version {VERSION} and only the documented fields '
                         '(see config/ai.example.json).')
    if data.get('provider') not in PROVIDERS:
        raise ValueError(f'ai_config_invalid: provider must be one of {", ".join(PROVIDERS)}.')
    # The tier decides whether local monetary limits are enforced, so it is never assumed: a missing or unknown tier
    # is a configuration block, never read as free (unlimited) or paid.
    if 'tier' not in data:
        raise ValueError('ai_config_invalid: config/ai.json has no "tier". Set "tier": "free" (free-tier models only, '
                         'no image model, no local monetary budget) or "tier": "paid" (local USD limits enforced).')
    tier = data['tier']
    if tier not in TIERS:
        raise ValueError(f'ai_config_invalid: tier must be "free" or "paid", not {json.dumps(tier)[:40]}.')
    text = data.get('text_model', DEFAULT_TEXT_MODEL)
    if not isinstance(text, str) or not MODEL_ID.fullmatch(text):
        raise ValueError(f'ai_config_invalid: text_model must be a Gemini model code such as {DEFAULT_TEXT_MODEL}.')
    image = data.get('image_model')
    if image is not None and (not isinstance(image, str) or not MODEL_ID.fullmatch(image)):
        raise ValueError('ai_config_invalid: image_model must be a Gemini image model code or null (no imagery).')
    if tier == 'free' and text not in FREE_TIER_TEXT:
        raise ValueError(f'ai_config_invalid: tier "free" uses only text models with a published free tier '
                         f'({", ".join(FREE_TIER_TEXT)}); {text} is not one. Choose one of those, or set tier to '
                         '"paid" if you intend billed use.')
    if tier == 'free' and image is not None:
        raise ValueError('ai_config_invalid: no Gemini image model has a free tier, so tier "free" needs image_model '
                         'null (designs are rendered locally without a generated picture).')
    env = data.get('api_key_env', 'GEMINI_API_KEY')
    if not isinstance(env, str) or not ENV_NAME.fullmatch(env):
        raise ValueError('ai_config_invalid: api_key_env is the NAME of an environment variable, never the key itself.')
    prices = data.get('prices') or {}
    if not isinstance(prices, dict) or set(prices) - {'text', 'image'}:
        raise ValueError('ai_config_invalid: prices accepts "text" and "image".')
    if 'text' in prices:
        text_price = _price_pair(prices['text'], ('input', 'output'), 'prices.text')
        text_prices = (('', text_price['input'], text_price['output'], text_price['input']),)
    elif text in TEXT_PRICES:
        text_prices = TEXT_PRICES[text]
    elif tier == 'free':
        text_prices = None  # no monetary gate on the free tier: no price table is needed; nothing is estimated
    else:
        raise ValueError(f'ai_config_invalid: no list price is known for {text}; add prices.text so every run stays '
                         'within its cost limit (tier "paid").')
    level = data.get('thinking_level', 'medium')
    if level not in THINKING.get(text, LEVELS):
        raise ValueError(f'ai_config_invalid: thinking_level for {text} is one of '
                         + ', '.join(THINKING.get(text, LEVELS)) + '.')
    image_price, size = None, data.get('image_size', '1K')
    if image is not None:
        if 'image' in prices:
            image_price = {**_price_pair(prices['image'], ('input', 'text_output', 'image_output'), 'prices.image'),
                           'sizes': ('0.5K', '1K', '2K', '4K')}
        elif image in IMAGE_PRICES:
            image_price = IMAGE_PRICES[image]
        else:
            raise ValueError(f'ai_config_invalid: no list price is known for {image}; add prices.image or set '
                             'image_model to null.')
        if size not in image_price['sizes']:
            raise ValueError(f'ai_config_invalid: image_size for {image} is one of {", ".join(image_price["sizes"])}.')
    limits = dict(DEFAULT_LIMITS)
    given = data.get('limits') or {}
    if not isinstance(given, dict) or set(given) - set(DEFAULT_LIMITS):
        raise ValueError('ai_config_invalid: limits accepts only ' + ', '.join(DEFAULT_LIMITS) + '.')
    for key, value in given.items():
        low, high = LIMIT_RANGES[key]
        if type(value) not in (int, float) or isinstance(value, bool) or not low <= value <= high \
                or (type(low) is int and type(value) is not int):
            raise ValueError(f'ai_config_invalid: limits.{key} must be between {low} and {high}.')
        limits[key] = value
    if tier == 'paid' and limits['max_cost_usd_per_day'] < limits['max_cost_usd_per_run']:
        raise ValueError('ai_config_invalid: limits.max_cost_usd_per_day must be at least max_cost_usd_per_run.')
    renderer = data.get('mockup_renderer', 'layout')
    if renderer not in RENDERERS:
        raise ValueError('ai_config_invalid: mockup_renderer is "html" (the model writes HTML/CSS, rendered in the '
                         'isolated container) or "layout" (the earlier structured-layout renderer).')
    references = data.get('visual_references') or []
    if not isinstance(references, list) or len(references) > 4 or not all(
            isinstance(r, dict) and set(r) <= {'path', 'use', 'note'} and isinstance(r.get('path'), str)
            and REFERENCE_PATH.fullmatch(r['path']) and r.get('use') in ('customer', 'staff', 'any')
            and isinstance(r.get('note', ''), str) and len(r.get('note', '')) <= 300 for r in references):
        raise ValueError('ai_config_invalid: visual_references is a list of at most 4 {"path": '
                         '"data/ai-references/<name>.png", "use": "customer"|"staff"|"any", "note": "..."} entries.')
    return {'version': VERSION, 'provider': data['provider'], 'tier': tier, 'text_model': text, 'model': text,
            'thinking_level': level, 'effort': level, 'image_model': image, 'image_size': size, 'api_key_env': env,
            'text_prices': text_prices, 'image_price': image_price, 'limits': limits,
            'mockup_renderer': renderer, 'visual_references': references,
            'money_enforced': tier == 'paid',
            'cost_note': FREE_COST_NOTE if tier == 'free' else COST_NOTE}


def money_enforced(config):
    """Whether local USD limits apply: tier "paid" only. A configuration without a tier (only partial internal
    dictionaries; validate_config refuses one) is treated conservatively as enforced, never as free."""
    return (config or {}).get('tier') != 'free'


def sdk_installed():
    import importlib.util
    try:
        return importlib.util.find_spec('google.genai') is not None
    except ModuleNotFoundError:
        return False


def _fingerprint(key):
    return hashlib.sha256(key.encode('utf-8')).hexdigest()[:16]


def _user_environment(name):
    """The value of a Windows user environment variable (HKCU\\Environment), or ''. Read on demand only: a process
    started before the variable was set does not see it in os.environ."""
    try:
        import winreg
    except ImportError:
        return ''
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as handle:
            value, kind = winreg.QueryValueEx(handle, name)
    except OSError:
        return ''
    if not isinstance(value, str):
        return ''
    return (os.path.expandvars(value) if kind == winreg.REG_EXPAND_SZ else value).strip()


def _key_and_source(config):
    """(key, where it was found). The key stays in this process's memory; it is not added to os.environ."""
    name = config['api_key_env']
    value = os.environ.get(name, '').strip()
    if value:
        return value, 'process environment'
    value = _user_environment(name)
    return (value, 'Windows user environment') if value else ('', None)


def _key(config):
    return _key_and_source(config)[0]


def status(root=ROOT):
    """What the operator needs to know to enable generation. Never includes the key or any part of it."""
    result = {'configured': False, 'ready': False, 'provider': None, 'tier': None, 'model': None, 'text_model': None,
              'image_model': None, 'effort': None, 'thinking_level': None, 'credential_variable': None,
              'credential_present': False, 'credential_source': None, 'sdk_installed': sdk_installed(), 'limits': None,
              'problems': [], 'cost_note': COST_NOTE, 'money_enforced': None, 'budget_note': None}
    try:
        config = load_config(root)
    except ValueError as exc:
        result['problems'].append(str(exc))
        return result
    if config is None:
        result['problems'].append('config/ai.json does not exist. Copy config/ai.example.json to config/ai.json '
                                  'and check the models and limits.')
        return result
    now = price_now(config['text_prices']) if config['text_prices'] else None
    result.update(configured=True, provider=config['provider'], tier=config['tier'], cost_note=config['cost_note'],
                  model=config['text_model'],
                  text_model=config['text_model'], image_model=config['image_model'], image_size=config['image_size'],
                  effort=config['thinking_level'], thinking_level=config['thinking_level'],
                  credential_variable=config['api_key_env'], limits=config['limits'],
                  mockup_renderer=config['mockup_renderer'], money_enforced=config['money_enforced'],
                  budget_note=None if config['money_enforced'] else FREE_BUDGET_NOTE,
                  prices={'text': {'input': now[1], 'output': now[2], 'effective_from': now[0] or None,
                                   'scheduled': [{'from': p[0], 'input': p[1], 'output': p[2]}
                                                 for p in config['text_prices'] if p[0] > _today()]} if now else None,
                          'image': {k: v for k, v in (config['image_price'] or {}).items() if k != 'sizes'} or None})
    key, source = _key_and_source(config)
    result['credential_present'], result['credential_source'] = bool(key), source
    if not result['sdk_installed']:
        result['problems'].append("Google's Gemini SDK is not installed: "
                                  '.\\.venv\\Scripts\\python.exe -m pip install -r requirements-ai.lock.txt')
    if not key:
        result['problems'].append(f"The environment variable {config['api_key_env']} is not set (neither in this process "
                                  'nor as a Windows user environment variable). Set it as a Windows user environment '
                                  'variable; the dashboard reads it on the next request.')
    elif _fingerprint(key) in _REJECTED:
        result['problems'].append(f"The provider rejected the key in {config['api_key_env']} during this session "
                                  '(ai_auth_failed, ai_key_blocked or ai_permission_denied). It is not tried again: set a '
                                  'valid key and restart the dashboard.')
    elif _fingerprint(key) in _UNAVAILABLE:
        result['problems'].append('Google reported during this session that the Gemini API free tier is not available '
                                  'for the Google Cloud project behind this key (ai_free_tier_unavailable). It is not '
                                  'asked again until the dashboard restarts. A new key in the same project does not change '
                                  'this; see Setup → AI concept generation.')
    from app import identity
    try:
        result['positioning'] = identity.positioning_state(root)
    except identity.IdentityMissing as exc:
        result['positioning'] = None
        result['problems'].append(str(exc))
    if result['positioning'] == 'missing':
        result['problems'].append(identity.POSITIONING_NEEDED)
    result['ready'] = not result['problems']
    return result


# ---------------------------------------------------------------- prices, estimates and the run budget
def _today(when=None):
    return time.strftime('%Y-%m-%d', time.gmtime(when if when is not None else time.time()))


def price_now(periods, when=None):
    day = _today(when)
    return next(p for p in periods if p[0] <= day)


def estimate_input_tokens(system, parts):
    """A deliberately high local estimate of the input tokens (no request is made to count them)."""
    size = len(system.encode('utf-8')) + sum(len(p['text'].encode('utf-8')) for p in parts if 'text' in p)
    return math.ceil(size / BYTES_PER_TOKEN) + IMAGE_TOKENS * sum(1 for p in parts if 'png' in p) + ESTIMATE_SLACK


def text_bound(config, input_tokens, max_tokens, start, timeout):
    """Worst case of one text call: every estimated input token and every output token at the highest price that
    can apply while it runs (a price change inside the call's time limit counts). None without a price table (only
    possible on tier "free", where nothing monetary is enforced)."""
    if not config.get('text_prices'):
        return None
    prices = [price_now(config['text_prices'], start), price_now(config['text_prices'], start + timeout + 60)]
    return max((input_tokens * p[1] + max_tokens * p[2]) / 1e6 for p in prices)


def text_cost(config, usage, start):
    if not config.get('text_prices'):
        return None
    _, rate_in, rate_out, rate_cache = price_now(config['text_prices'], start)
    cached = min(usage.get('cached_input_tokens', 0), usage['input_tokens'])
    return ((usage['input_tokens'] - cached) * rate_in + cached * rate_cache
            + (usage['output_tokens'] + usage.get('thinking_tokens', 0)) * rate_out) / 1e6


def image_bound(config, input_tokens, max_tokens):
    """Every output token (thinking and image) priced as image output, the highest output rate."""
    price = config['image_price']
    return (input_tokens * price['input'] + max_tokens * price['image_output']) / 1e6


def image_cost(config, usage):
    price = config['image_price']
    images = min(usage.get('image_output_tokens', 0), usage['output_tokens'])
    return (usage['input_tokens'] * price['input'] + images * price['image_output']
            + (usage['output_tokens'] - images + usage.get('thinking_tokens', 0)) * price['text_output']) / 1e6


@dataclass
class Budget:
    """Estimated spend of one generation run. The call limit always applies. With enforce_cost (tier "paid") every
    call's worst-case cost must fit what is left of max_cost; without it (tier "free") the estimate is recorded as a
    paid-price equivalent for information and never refuses a call. A cost of None means no price table is known
    (free tier only): nothing is estimated for that call."""
    max_cost: float
    max_calls: int
    spent: float = 0.0
    calls: int = 0
    log: list = field(default_factory=list)
    enforce_cost: bool = True

    def reserve(self, worst):
        """Refuse the call when the call limit is reached, or (enforce_cost) when its worst case does not fit the
        remaining budget; returns that worst case."""
        if self.calls >= self.max_calls:
            raise BudgetExhausted(f'ai_call_limit: this run already made {self.calls} model calls (limit {self.max_calls}).')
        if self.enforce_cost:
            if worst is None:
                raise BudgetExhausted('ai_cost_limit: no price is known for this model, so the per-run cost limit of '
                                      'tier "paid" cannot be checked. Nothing was requested; add prices to '
                                      'config/ai.json.')
            if self.spent + worst > self.max_cost:
                raise BudgetExhausted(f'ai_cost_limit: the next call could bring this run to an estimated '
                                      f'${self.spent + worst:.2f}, above the ${self.max_cost:.2f} limit in '
                                      'config/ai.json. Nothing more was requested.')
        self.calls += 1
        return worst

    def record(self, entry, worst, cost=None):
        """Add one finished call: its reported usage priced by the caller, or its worst case when usage is unknown."""
        if entry.get('usage') is None or cost is None:
            cost, basis = worst, 'worst-case bound (usage not reported)'
        else:
            basis = 'reported usage at list price'
        if cost is None:
            basis = 'not estimated (no price table for this model; free tier)'
        elif not self.enforce_cost:
            basis = 'paid-price equivalent, information only (free tier): ' + basis
        self.spent += cost or 0.0
        entry.update(cost_usd=round(cost, 6) if cost is not None else None, cost_basis=basis)
        self.log.append(entry)


# ---------------------------------------------------------------- the Gemini adapter
def redact(text, key=None):
    """Provider text with any key-like value removed, on one line and bounded."""
    value = ' '.join(str(text or '').split())
    if key:
        value = value.replace(key, '[redacted]')
    return SECRET.sub('[redacted]', value)[:400]


REFUSALS = {'SAFETY', 'PROHIBITED_CONTENT', 'BLOCKLIST', 'SPII', 'RECITATION', 'LANGUAGE', 'IMAGE_SAFETY',
            'IMAGE_PROHIBITED_CONTENT', 'IMAGE_RECITATION'}


def _name(value):
    return getattr(value, 'name', None) or (str(value) if value is not None else None)


def _usage(meta):
    if meta is None:
        return None
    images = sum(int(d.token_count or 0) for d in (getattr(meta, 'candidates_tokens_details', None) or [])
                 if _name(getattr(d, 'modality', None)) == 'IMAGE')
    return {'input_tokens': int(meta.prompt_token_count or 0),
            'cached_input_tokens': int(getattr(meta, 'cached_content_token_count', 0) or 0),
            'output_tokens': int(meta.candidates_token_count or 0),
            'thinking_tokens': int(getattr(meta, 'thoughts_token_count', 0) or 0),
            'image_output_tokens': images}


class GeminiProvider:
    """Gemini through google-genai. Each call is one request in a worker thread whose connection is closed when the
    operator cancels or the deadline passes."""
    name = 'gemini'
    WATCH_SECONDS = 0.25

    def __init__(self, config):
        self.config = config
        self.model = config['text_model']
        self.image_model = config['image_model']

    def _client(self):
        try:
            from google import genai
            from google.genai import types
            import httpx
        except ImportError as exc:
            raise ProviderError('ai_sdk_missing: install requirements-ai.lock.txt into the project environment.',
                                spend='none') from exc
        key = _key(self.config)
        if not key:
            raise ProviderError(f"ai_credentials_missing: set {self.config['api_key_env']} and restart the dashboard.",
                                spend='none')
        if _fingerprint(key) in _REJECTED:
            raise ProviderError(f"ai_auth_failed: the provider already rejected the key in {self.config['api_key_env']} "
                                'during this session; it is not tried again.', spend='none')
        if _fingerprint(key) in _UNAVAILABLE:
            raise ProviderError('ai_free_tier_unavailable: Google already reported during this session that the Gemini '
                                'API free tier is not available for the project behind this key; nothing was sent. '
                                'Restart the dashboard after the project owner has changed its status.', spend='none')
        timeout = float(self.config['limits']['request_timeout_seconds'])
        http = httpx.Client(timeout=httpx.Timeout(timeout, connect=min(30.0, timeout)))
        # One attempt (the SDK retries only when retry options are given, and an explicit single attempt also turns
        # off its implicit transport retries); timeout is in milliseconds.
        options = types.HttpOptions(timeout=int(timeout * 1000), retry_options=types.HttpRetryOptions(attempts=1),
                                    httpx_client=http)
        return genai, types, genai.Client(api_key=key, vertexai=False, http_options=options), http, key

    def _contents(self, types, parts):
        return [types.Content(role='user', parts=[
            types.Part.from_bytes(data=p['png'], mime_type='image/png') if 'png' in p else types.Part.from_text(text=p['text'])
            for p in parts])]

    def _run(self, call, http, key, cancelled, deadline):
        """Run one request; close its connection on cancellation or deadline and return without waiting for it."""
        from google.genai import errors
        import httpx
        outcome, done = {}, threading.Event()

        def work():
            try:
                outcome['value'] = call()
            except BaseException as exc:  # reported to the caller below
                outcome['error'] = exc
            finally:
                done.set()
        worker = threading.Thread(target=work, name='ai-call', daemon=True)
        worker.start()
        while not done.wait(self.WATCH_SECONDS):
            why = 'cancelled' if cancelled() else 'deadline' if time.monotonic() > deadline else None
            if why:
                http.close()
                if why == 'cancelled':
                    raise Cancelled()
                raise ProviderError('ai_timeout: the model did not finish within the time limit; the connection was '
                                    'closed and the call is charged at its worst case.')
        http.close()
        error = outcome.get('error')
        if error is None:
            return outcome['value']
        if isinstance(error, errors.APIError):
            raise _mapped(error, self.config, key) from None
        if isinstance(error, httpx.TimeoutException):
            raise ProviderError('ai_timeout: the provider did not answer within the request timeout.') from None
        if isinstance(error, httpx.ConnectError):
            raise ProviderError('ai_provider_unreachable: the provider could not be reached.', spend='none') from None
        if isinstance(error, httpx.TransportError):
            raise ProviderError('ai_provider_unreachable: the connection to the provider failed.') from None
        raise ProviderError('ai_provider_error: the provider call failed ('
                            + redact(type(error).__name__ + ': ' + str(error), key) + ').') from None

    @staticmethod
    def _candidate(response, usage, key):
        feedback = getattr(response, 'prompt_feedback', None)
        blocked = _name(getattr(feedback, 'block_reason', None))
        if blocked and blocked != 'BLOCKED_REASON_UNSPECIFIED':
            raise ProviderError(f'ai_refused: the provider blocked the request ({blocked}). It was not retried.',
                                spend=usage if usage is not None else 'unknown')
        candidates = getattr(response, 'candidates', None) or []
        if not candidates:
            raise ProviderError('ai_provider_error: the provider returned no answer.',
                                spend=usage if usage is not None else 'unknown')
        candidate = candidates[0]
        reason = _name(getattr(candidate, 'finish_reason', None)) or 'STOP'
        if reason in REFUSALS:
            raise ProviderError(f'ai_refused: the model stopped for {reason}. It was not retried.',
                                spend=usage if usage is not None else 'unknown')
        if reason in ('NO_IMAGE', 'IMAGE_OTHER'):
            raise ProviderError(f'ai_no_image: the image model returned no image ({reason}).',
                                spend=usage if usage is not None else 'unknown')
        if reason not in ('STOP', 'MAX_TOKENS', 'CONTINUATION', 'FINISH_REASON_UNSPECIFIED'):
            message = redact(getattr(candidate, 'finish_message', None), key)
            raise ProviderError(f'ai_provider_error: the model stopped ({reason})' + (f': {message}' if message else '')
                                + '.', spend=usage if usage is not None else 'unknown')
        return candidate, reason

    def complete(self, *, system, parts, max_tokens, cancelled, deadline, json_output=True):
        """parts: [{'text': str} | {'png': bytes}] in order. Returns text, stop reason, usage and served model."""
        genai, types, client, http, key = self._client()
        config = types.GenerateContentConfig(
            system_instruction=system, max_output_tokens=max_tokens, candidate_count=1, automatic_continuation=False,
            response_mime_type='application/json' if json_output else None,
            thinking_config=types.ThinkingConfig(thinking_level=self.config['thinking_level'].upper()))
        response = self._run(lambda: client.models.generate_content(model=self.model, contents=self._contents(types, parts),
                                                                    config=config), http, key, cancelled, deadline)
        usage = _usage(getattr(response, 'usage_metadata', None))
        candidate, reason = self._candidate(response, usage, key)
        text = ''.join(p.text for p in (getattr(candidate.content, 'parts', None) or [])
                       if getattr(p, 'text', None) and not getattr(p, 'thought', False))
        stop = {'MAX_TOKENS': 'max_tokens', 'CONTINUATION': 'max_tokens'}.get(reason, 'end_turn')
        return {'text': text, 'stop_reason': stop, 'finish_reason': reason,
                'model_served': getattr(response, 'model_version', None) or self.model,
                'request_id': getattr(response, 'response_id', None), 'usage': usage}

    def generate_image(self, *, prompt, aspect_ratio, max_tokens, cancelled, deadline):
        """One image from the image model. Returns the image bytes, MIME type, usage and served model."""
        if self.image_model is None or self.config.get('tier', 'free') != 'paid':
            raise ProviderError('ai_image_disabled: no image model is configured (image generation is billed and is '
                                'available only with tier "paid").', spend='none')
        genai, types, client, http, key = self._client()
        config = types.GenerateContentConfig(
            response_modalities=['IMAGE'], candidate_count=1, automatic_continuation=False, max_output_tokens=max_tokens,
            image_config=types.ImageConfig(aspect_ratio=aspect_ratio, image_size=self.config['image_size']))
        response = self._run(lambda: client.models.generate_content(model=self.image_model,
                                                                    contents=self._contents(types, [{'text': prompt}]),
                                                                    config=config), http, key, cancelled, deadline)
        usage = _usage(getattr(response, 'usage_metadata', None))
        candidate, reason = self._candidate(response, usage, key)
        images = [p.inline_data for p in (getattr(candidate.content, 'parts', None) or [])
                  if getattr(p, 'inline_data', None) is not None and not getattr(p, 'thought', False)
                  and (p.inline_data.mime_type or '').startswith('image/') and p.inline_data.data]
        if reason in ('MAX_TOKENS', 'CONTINUATION') or not images:
            raise ProviderError('ai_no_image: the image model returned no image'
                                + (' within its output limit.' if reason != 'STOP' else '.'),
                                spend=usage if usage is not None else 'unknown')
        return {'data': images[-1].data, 'mime_type': images[-1].mime_type, 'finish_reason': reason,
                'model_served': getattr(response, 'model_version', None) or self.image_model,
                'request_id': getattr(response, 'response_id', None), 'usage': usage}


def _error_details(exc):
    """The google.rpc detail objects of an API error (QuotaFailure, RetryInfo, ErrorInfo ...), or []."""
    body = getattr(exc, 'details', None)
    if isinstance(body, dict) and isinstance(body.get('error'), dict):
        body = body['error'].get('details')
    return [d for d in body if isinstance(d, dict)] if isinstance(body, list) else []


def _retry_seconds(details):
    for item in details:
        if str(item.get('@type', '')).endswith('google.rpc.RetryInfo'):
            match = re.fullmatch(r'(\d+(?:\.\d+)?)s', str(item.get('retryDelay', '')))
            if match:
                return math.ceil(float(match.group(1)))
    return None


def _quota_ids(details):
    found = []
    for item in details:
        if str(item.get('@type', '')).endswith('google.rpc.QuotaFailure'):
            for violation in item.get('violations') or []:
                if isinstance(violation, dict):
                    found.append(redact(str(violation.get('quotaId') or violation.get('quotaMetric') or ''))[:120])
    return [q for q in found if q]


def _reasons(details):
    return {str(d.get('reason')) for d in details if d.get('reason')}


TROUBLESHOOTING = 'https://ai.google.dev/gemini-api/docs/troubleshooting#project-unavailable'


def _mapped(exc, config, key):
    """A fixed error code for a Gemini API error, with the provider's status and redacted message.

    The classes follow Google's API error and troubleshooting pages (31 October 2026): an invalid key (401, or 400
    API_KEY_INVALID), a project refused the free tier or denied access (403), a missing model (404), an unsupported
    parameter (400 INVALID_ARGUMENT), an unmet prerequisite such as an unsupported location (400 FAILED_PRECONDITION),
    depleted prepaid credits (402), and rate limits or quotas (429, per minute or per day). Nothing is retried, and no
    other model, tier or billing change is attempted."""
    code = getattr(exc, 'code', None)
    status_name = getattr(exc, 'status', None) or ''
    message = redact(getattr(exc, 'message', None) or '', key)
    details = _error_details(exc)
    reasons = _reasons(details)
    detail = f' (HTTP {code} {status_name}: {message})' if message else f' (HTTP {code} {status_name})'
    model = config['text_model']
    reject = lambda: _REJECTED.add(_fingerprint(key)) if key else None
    if code == 401 or 'API_KEY_INVALID' in reasons or re.search(r'API key not valid|API key expired', message, re.I):
        reject()
        return ProviderError(f'ai_auth_failed: the provider did not accept the API key{detail}. It is not tried again in '
                             f"this session; correct the key in {config['api_key_env']} (Google AI Studio → API keys), "
                             'then restart the dashboard.', spend='none')
    if code == 403 and FREE_TIER_REFUSED.search(message):
        # A project-level eligibility decision, not an invalid key, a model problem or a quota: a new key in the same
        # project gets the same answer (see the troubleshooting page), so the project is not asked again here.
        if key:
            _UNAVAILABLE.add(_fingerprint(key))
        return ProviderError(f'ai_free_tier_unavailable: Google reports that the Gemini API free tier is not available '
                             f'for the Google Cloud project behind this key{detail}. Google decides free-tier '
                             'eligibility per project, so the key itself was accepted and another key in the same '
                             f'project would get the same answer ({TROUBLESHOOTING}). The model ({model}) was not the '
                             'cause. Nothing was retried, no other model was tried and no billing setting was changed; '
                             'how to proceed is the project owner\'s decision.', spend='none')
    if code == 403 and re.search(r'leaked|blocked', message, re.I):
        reject()
        return ProviderError(f'ai_key_blocked: Google reports this API key as leaked or blocked{detail}. Create a new key '
                             f"in Google AI Studio, put it in {config['api_key_env']} and restart the dashboard.",
                             spend='none')
    if code == 403 and ('SERVICE_DISABLED' in reasons or re.search(r'has not been used in project|is disabled', message, re.I)):
        return ProviderError(f'ai_api_disabled: the Generative Language API is not enabled for the project behind this '
                             f'key{detail}.', spend='none')
    if code == 403 and re.search(r'denied access|suspend', message, re.I):
        return ProviderError(f'ai_project_denied: Google denied the project behind this key access to the Gemini API'
                             f'{detail}. Check the project status in Google AI Studio ({TROUBLESHOOTING}).', spend='none')
    if code == 403:
        reject()
        return ProviderError(f'ai_permission_denied: the provider refused this key or project{detail}. It is not tried '
                             f"again in this session; check the key in {config['api_key_env']} and the project access, "
                             'then restart the dashboard.', spend='none')
    if code == 402:
        return ProviderError(f'ai_prepay_depleted: the prepaid credit of the project behind this key is used up{detail}. '
                             'Nothing was retried; this application never adds credit.', spend='none')
    if code == 404:
        return ProviderError(f'ai_model_not_found: the configured model {model} is not available to this key{detail}. '
                             'No other model is tried; check text_model in config/ai.json.', spend='none')
    if code == 429:
        wait = _retry_seconds(details)
        quotas = _quota_ids(details)
        joined = ' '.join(quotas)
        free = 'FreeTier' in joined or 'free_tier' in joined
        hint = (f' The provider suggests waiting {wait} s.' if wait is not None else '')
        which = f' Quota: {", ".join(quotas[:3])}.' if quotas else ''
        tier = 'free-tier ' if free else ''
        if re.search(r'PerDay', joined):
            label, what = 'ai_quota_daily', f'the daily {tier}request quota for {model} is used up'
            advice = ' Start another run after the daily reset (shown in Google AI Studio → Usage).'
        elif re.search(r'spend|spending cap', message, re.I):
            label, what = 'ai_spend_cap', 'the project reached its spend limit'
            advice = ''
        else:
            label, what = 'ai_rate_limited', f'the {tier}rate limit (requests or tokens per minute) for {model} was reached'
            advice = ' Wait before starting another run.'
        return ProviderError(f'{label}: {what}{detail}.{which}{hint} Nothing was retried automatically and no other '
                             f'model or tier was used.{advice}', spend='none', retry_after=wait)
    if code == 400 and status_name == 'FAILED_PRECONDITION':
        if re.search(r'location is not supported', message, re.I):
            return ProviderError(f'ai_region_unsupported: the Gemini API is not available from this location{detail}.',
                                 spend='none')
        return ProviderError(f'ai_precondition: a prerequisite of the project behind this key is not met{detail}.',
                             spend='none')
    if code == 400:
        return ProviderError(f'ai_bad_request: the provider refused the request parameters for {model}{detail}. '
                             'Nothing was retried.', spend='none')
    if code in (408, 504) or status_name == 'DEADLINE_EXCEEDED':
        return ProviderError(f'ai_timeout: the provider did not finish in time{detail}.')
    if code in (500, 502, 503) or status_name in ('UNAVAILABLE', 'INTERNAL'):
        # The service, not the request: overloaded ("high demand"), restarting or behind a failing gateway. A 5xx
        # answer does not prove that the request was never processed or counted, so its spend stays 'unknown'
        # (charged at the worst case, counted as a run of the day); an automatic campaign waits and tries again later.
        wait = _retry_seconds(details)
        if wait is None:
            wait = _retry_after_header(exc)
        hint = f' The provider asks to wait {wait} s.' if wait is not None else ''
        return ProviderError(f'ai_provider_unavailable: the provider is temporarily unavailable or overloaded{detail}.'
                             f'{hint} Nothing was retried in this run; automatic campaigns wait and try again later.',
                             retry_after=wait)
    return ProviderError(f'ai_provider_error: the provider failed{detail}; try again later.')


def _retry_after_header(exc):
    """The Retry-After header of the failed response in whole seconds (delay-seconds or an HTTP date), or None."""
    response = getattr(exc, 'response', None)
    headers = getattr(response, 'headers', None)
    value = None
    try:
        value = headers.get('retry-after') if headers is not None else None
    except (AttributeError, TypeError):
        value = None
    if not value:
        return None
    value = str(value).strip()
    if re.fullmatch(r'\d{1,7}', value):
        return int(value)
    try:
        from email.utils import parsedate_to_datetime
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        import datetime
        when = when.replace(tzinfo=datetime.timezone.utc)
    import datetime
    return max(0, math.ceil((when - datetime.datetime.now(datetime.timezone.utc)).total_seconds()))


# Error codes that describe the provider's availability, not the request or the content: an automatic campaign
# treats them as a waiting state (shared cooldown, tried again later) and never as a contact's failed attempt.
TRANSIENT_CODES = ('ai_provider_unavailable', 'ai_provider_unreachable', 'ai_timeout', 'ai_rate_limited',
                   'ai_quota_daily')
TRANSIENT_PATTERN = re.compile(r'^(' + '|'.join(TRANSIENT_CODES) + r'):')


def transient(message):
    """Whether a recorded provider error text is a temporary availability problem (TRANSIENT_CODES)."""
    return bool(message) and TRANSIENT_PATTERN.match(str(message)) is not None


def retry_hint(message):
    """The delay in seconds a recorded provider error text carries ("asks to wait N s" / "suggests waiting N s")."""
    match = re.search(r'(?:asks to wait|suggests waiting) (\d{1,7}) s', str(message or ''))
    return int(match.group(1)) if match else None


# ---------------------------------------------------------------- error classes (one table for every caller)
# Every AI error text starts with a fixed code ("ai_<name>: ..."), whether it is raised, returned in a failed run
# result or wrapped by a later stage ("brief: unresolved after 2 attempt(s) - ai_<name>: ..."). The automation, the
# skip classifier, readiness and recovery all classify through error_class(), so a new code of an existing kind (for
# example ai_daily_cost_limit next to ai_daily_limit) can never slip through a prefix or substring test.
#   provider_wait  temporary provider availability or the provider's own quota: shared cooldown, Retry-After wins
#   config         configuration, credentials, key or project access, model availability: an actionable readiness
#                  block for the whole workspace; never a contact's attempt
#   limit          a local limit (daily run count, daily cost on tier "paid", workspace request cap): wait for it
#   busy           a local lock held by a concurrent registration: a short, bounded wait
#   budget         the per-run limits (calls; cost on tier "paid"): configuration when the first call is refused,
#                  otherwise the run needed more than it may use (an ordinary attempt)
#   content        the generated content failed validation after its bounded correction: an ordinary attempt
#   evidence       the evidence changed or does not support a proposal: an ordinary attempt (specific reason)
#   other          anything else, including unknown codes: an ordinary attempt, guarded by the campaign-wide
#                  repeated-failure breaker in app/automation.py
ERROR_CLASSES = {
    **{code: 'provider_wait' for code in TRANSIENT_CODES},
    **{code: 'config' for code in (
        'ai_config_invalid', 'ai_config_obsolete', 'ai_not_configured', 'ai_not_ready', 'ai_sdk_missing',
        'ai_credentials_missing', 'ai_auth_failed', 'ai_key_blocked', 'ai_permission_denied', 'ai_api_disabled',
        'ai_project_denied', 'ai_free_tier_unavailable', 'ai_billing_required', 'ai_prepay_depleted', 'ai_spend_cap',
        'ai_model_not_found', 'ai_region_unsupported', 'ai_precondition')},
    **{code: 'limit' for code in ('ai_daily_cost_limit', 'ai_daily_limit', 'ai_request_cap')},
    **{code: 'busy' for code in ('ai_request_cap_busy', 'ai_run_ledger_busy', 'ai_approval_busy')},
    **{code: 'budget' for code in ('ai_cost_limit', 'ai_call_limit', 'ai_budget')},
    **{code: 'content' for code in ('ai_brief_invalid', 'ai_design_invalid', 'ai_email_invalid', 'ai_truncated',
                                     'ai_refused', 'ai_input_too_large', 'ai_visual_review_required')},
    **{code: 'evidence' for code in ('ai_evidence_stale', 'ai_evidence_integrity', 'ai_evidence_insufficient')},
}
_CODE = re.compile(r'(?<![A-Za-z0-9_])(ai_[a-z][a-z_]{1,48}):')
# Before codes were separated, "not configured" and "not ready" were reported under ai_daily_limit.
_LEGACY_NOT_READY = re.compile(r'ai_daily_limit: AI generation is not (?:ready|configured)')


def error_code(text):
    """The fixed code of an AI error text (raised, returned or wrapped), or None when it carries none."""
    text = str(text or '')
    if _LEGACY_NOT_READY.search(text):
        return 'ai_not_ready'
    match = _CODE.search(text)
    return match.group(1) if match else None


def error_class(text):
    """(code, class) of an AI error text; class is one of the ERROR_CLASSES values or 'other'."""
    code = error_code(text)
    return code, ERROR_CLASSES.get(code, 'other')


def provider_for(config):
    if config['provider'] == 'gemini':
        return GeminiProvider(config)
    raise ValueError('ai_config_invalid: unsupported provider.')


class RecordedProvider:
    """Replays recorded text answers (cached responses from an earlier revision) in order. It never makes a network
    request; its calls are recorded with provider "gemini-recorded" and model "recorded:<model>", so cached artifacts are
    always distinguishable from live ones."""
    name = 'gemini-recorded'

    def __init__(self, config, responses, source):
        self.config, self.model, self.image_model = config, config['text_model'], None
        self.responses, self.source = list(responses), source

    def complete(self, *, system, parts, max_tokens, cancelled, deadline, json_output=True):
        if not self.responses:
            raise ProviderError('ai_replay_exhausted: no recorded answer is left for this call; nothing was sent.',
                                spend='none')
        item = self.responses.pop(0)
        return {'text': item['text'], 'stop_reason': 'end_turn', 'finish_reason': 'STOP',
                'model_served': 'recorded:' + (item.get('model_served') or self.model), 'request_id': None,
                'usage': {'input_tokens': 0, 'cached_input_tokens': 0, 'output_tokens': 0, 'thinking_tokens': 0,
                          'image_output_tokens': 0}}

    def generate_image(self, **_):
        raise ProviderError('ai_replay_no_image: recorded replay has no pictures; nothing was sent.', spend='none')


def recorded_responses(calls, purposes=None):
    """The successful text answers of a revision's provenance calls (optionally only some purposes), in order."""
    return [{'text': c['response'], 'model_served': c.get('model_served'), 'purpose': c['purpose']}
            for c in calls if c.get('outcome') == 'ok' and isinstance(c.get('response'), str)
            and (purposes is None or c['purpose'] in purposes)]
