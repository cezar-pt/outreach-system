"""The Gemini adapter against a stubbed google-genai client: request shape, single attempts, usage and prices,
refusals, error mapping with redaction, the no-retry rule for a rejected key, and cancellation.

No network and no credentials: google.genai.Client is replaced; responses use the SDK's own types.
"""
import threading
import time

import pytest

from app import ai_provider

genai = pytest.importorskip('google.genai')
from google.genai import errors, types  # noqa: E402

CONFIG = {'version': 2, 'provider': 'gemini', 'tier': 'paid', 'text_model': 'gemini-4-argon', 'thinking_level': 'high',
          'image_model': 'gemini-nano-banana-2.1', 'image_size': '1K', 'api_key_env': 'SYNTHETIC_AI_KEY_FOR_TESTS'}
KEY = 'AQ' + '.Synthetic-test-key-value-0123456789abcdef'  # split: not a key pattern in the source


def response(parts=None, finish='STOP', images=0, blocked=None, thoughts=300):
    usage = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=1200, candidates_token_count=800 + images, thoughts_token_count=thoughts,
        cached_content_token_count=200,
        candidates_tokens_details=[types.ModalityTokenCount(modality=types.MediaModality.IMAGE, token_count=images)]
        if images else None)
    candidate = types.Candidate(content=types.Content(role='model', parts=parts or [types.Part(text='{"a": 1}')]),
                                finish_reason=getattr(types.FinishReason, finish))
    feedback = types.GenerateContentResponsePromptFeedback(block_reason=getattr(types.BlockedReason, blocked)) \
        if blocked else None
    return types.GenerateContentResponse(candidates=[] if blocked else [candidate], usage_metadata=usage,
                                         model_version='gemini-4-argon-001', response_id='resp-1', prompt_feedback=feedback)


@pytest.fixture
def stub(monkeypatch):
    """Replace google.genai.Client; seen['answer'] is a response, an exception, or 'silent' (blocks until closed)."""
    seen = {'clients': [], 'requests': [], 'answer': response()}

    class Client:
        def __init__(self, **kwargs):
            seen['clients'].append(kwargs)
            outer = self

            class Models:
                def generate_content(self, **request):
                    seen['requests'].append(request)
                    answer = seen['answer']
                    if answer == 'silent':  # a model thinking silently: only closing the connection ends it
                        http = outer.kwargs['http_options'].httpx_client
                        while not http.is_closed:
                            time.sleep(.02)
                        raise ConnectionError('closed')
                    if isinstance(answer, BaseException):
                        raise answer
                    return answer
            self.kwargs = kwargs
            self.models = Models()
    monkeypatch.setattr(genai, 'Client', Client)
    monkeypatch.setenv('SYNTHETIC_AI_KEY_FOR_TESTS', KEY)
    monkeypatch.setattr(ai_provider, '_user_environment', lambda name: '')  # never the real Windows variable
    ai_provider._REJECTED.clear()
    ai_provider._UNAVAILABLE.clear()
    yield seen
    ai_provider._REJECTED.clear()
    ai_provider._UNAVAILABLE.clear()


def adapter(**changes):
    return ai_provider.GeminiProvider(ai_provider.validate_config({**CONFIG, **changes}))


def complete(provider, **extra):
    return provider.complete(system='sys', parts=[{'text': 'hello'}, {'png': b'\x89PNG-bytes'}], max_tokens=4000,
                             cancelled=lambda: False, deadline=time.monotonic() + 60, **extra)


def test_text_request_is_one_attempt_without_continuation_or_other_models(stub):
    result = complete(adapter())
    client = stub['clients'][0]
    assert client['api_key'] == KEY and client['vertexai'] is False
    options = client['http_options']
    assert options.retry_options.attempts == 1 and options.timeout == 420_000
    request = stub['requests'][0]
    config = request['config']
    assert request['model'] == 'gemini-4-argon' and len(stub['requests']) == 1
    assert config.automatic_continuation is False and config.candidate_count == 1
    assert config.max_output_tokens == 4000 and config.response_mime_type == 'application/json'
    assert config.thinking_config.thinking_level == types.ThinkingLevel.HIGH and config.system_instruction == 'sys'
    assert config.tools is None and config.model_selection_config is None and config.temperature is None
    parts = request['contents'][0].parts
    assert parts[0].text == 'hello' and parts[1].inline_data.mime_type == 'image/png'
    assert result['text'] == '{"a": 1}' and result['stop_reason'] == 'end_turn'
    assert result['model_served'] == 'gemini-4-argon-001' and result['request_id'] == 'resp-1'
    assert result['usage'] == {'input_tokens': 1200, 'cached_input_tokens': 200, 'output_tokens': 800,
                               'thinking_tokens': 300, 'image_output_tokens': 0}


def test_thought_parts_are_not_answer_text_and_truncation_is_reported(stub):
    stub['answer'] = response(parts=[types.Part(text='thinking...', thought=True), types.Part(text='{"b": 2}')])
    assert complete(adapter())['text'] == '{"b": 2}'
    for finish in ('MAX_TOKENS', 'CONTINUATION'):
        stub['answer'] = response(finish=finish)
        assert complete(adapter())['stop_reason'] == 'max_tokens'


def test_image_request_and_usage(stub):
    picture = types.Part(inline_data=types.Blob(mime_type='image/png', data=b'\x89PNG-final'))
    interim = types.Part(inline_data=types.Blob(mime_type='image/png', data=b'\x89PNG-interim'), thought=True)
    stub['answer'] = response(parts=[interim, picture], images=1120)
    result = adapter().generate_image(prompt='a workbench', aspect_ratio='16:9', max_tokens=8192,
                                      cancelled=lambda: False, deadline=time.monotonic() + 60)
    request = stub['requests'][0]
    assert request['model'] == 'gemini-nano-banana-2.1'
    config = request['config']
    assert config.response_modalities == ['IMAGE'] and config.automatic_continuation is False
    assert config.image_config.aspect_ratio == '16:9' and config.image_config.image_size == '1K'
    assert config.max_output_tokens == 8192
    assert result['data'] == b'\x89PNG-final' and result['usage']['image_output_tokens'] == 1120
    stub['answer'] = response(parts=[types.Part(text='I cannot draw that')], finish='STOP')
    with pytest.raises(ai_provider.ProviderError, match='ai_no_image') as raised:
        adapter().generate_image(prompt='x', aspect_ratio='1:1', max_tokens=8192, cancelled=lambda: False,
                                 deadline=time.monotonic() + 60)
    assert raised.value.spend['input_tokens'] == 1200
    with pytest.raises(ai_provider.ProviderError, match='ai_image_disabled'):
        adapter(image_model=None).generate_image(prompt='x', aspect_ratio='1:1', max_tokens=8192,
                                                 cancelled=lambda: False, deadline=time.monotonic() + 60)


@pytest.mark.parametrize('finish', ['SAFETY', 'PROHIBITED_CONTENT', 'RECITATION', 'IMAGE_SAFETY', 'SPII'])
def test_refusals_are_reported_with_spend_and_never_retried(stub, finish):
    stub['answer'] = response(finish=finish)
    with pytest.raises(ai_provider.ProviderError, match=f'ai_refused.*{finish}.*not retried') as raised:
        complete(adapter())
    assert raised.value.spend['output_tokens'] == 800 and len(stub['requests']) == 1


def test_blocked_prompt_is_a_refusal(stub):
    stub['answer'] = response(blocked='SAFETY')
    with pytest.raises(ai_provider.ProviderError, match=r'ai_refused: the provider blocked the request \(SAFETY\)'):
        complete(adapter())


def api_error(code, status, message, reason=None):
    body = {'error': {'code': code, 'status': status, 'message': message,
                      'details': [{'reason': reason}] if reason else []}}
    return (errors.ClientError if code < 500 else errors.ServerError)(code, body)


def test_invalid_key_is_redacted_reported_and_not_tried_again(stub, tmp_path):
    stub['answer'] = api_error(400, 'INVALID_ARGUMENT', f'API key not valid. Please pass a valid API key. key={KEY}',
                               'API_KEY_INVALID')
    with pytest.raises(ai_provider.ProviderError) as raised:
        complete(adapter())
    message = str(raised.value)
    assert message.startswith('ai_auth_failed') and 'INVALID_ARGUMENT' in message and 'API key not valid' in message
    assert KEY not in message and 'Synthetic-test-key' not in message and raised.value.spend == 'none'
    # The same key is never sent again in this process: no request, and status says why.
    with pytest.raises(ai_provider.ProviderError, match='already rejected'):
        complete(adapter())
    assert len(stub['requests']) == 1
    (tmp_path / 'config').mkdir()
    import json
    (tmp_path / 'config/ai.json').write_text(json.dumps(CONFIG))
    state = ai_provider.status(tmp_path)
    assert not state['ready'] and any('rejected the key' in p for p in state['problems'])
    assert KEY not in json.dumps(state)


FREE_TIER_REFUSAL = ('The Gemini API free tier is not available for this project. To use the Gemini API, please set up '
                     'billing to upgrade to the paid tier at https://aistudio.google.com/billing. For more information, '
                     'see https://ai.google.dev/gemini-api/docs/troubleshooting#project-unavailable.')


@pytest.mark.parametrize('model', ['gemini-3.5-flash-lite', 'gemini-4-argon'])
def test_free_tier_refusal_is_a_project_decision_not_a_key_or_model_problem(stub, tmp_path, model):
    # The provider's answer in the live checks of 31 October 2026 (gemini-4-argon, then gemini-3.5-flash-lite).
    stub['answer'] = api_error(403, 'PERMISSION_DENIED', FREE_TIER_REFUSAL)
    provider = adapter(tier='free', text_model='gemini-3.5-flash-lite', image_model=None, thinking_level='minimal') \
        if model == 'gemini-3.5-flash-lite' else adapter()
    with pytest.raises(ai_provider.ProviderError) as raised:
        complete(provider)
    message = str(raised.value)
    assert message.startswith('ai_free_tier_unavailable') and raised.value.spend == 'none'
    assert 'HTTP 403 PERMISSION_DENIED' in message and 'per project' in message and model in message
    assert 'troubleshooting#project-unavailable' in message  # the provider's own guidance is kept whole
    # Not presented as an invalid key, a missing model or an instruction to enable billing.
    for wrong in ('ai_auth_failed', 'ai_billing_required', 'ai_model_not_found', 'Enable billing', 'invalid key'):
        assert wrong not in message
    assert ai_provider._REJECTED == set()
    # The project is not asked again in this process: no second request, and status explains why.
    stub['answer'] = response()
    with pytest.raises(ai_provider.ProviderError, match='ai_free_tier_unavailable: Google already reported'):
        complete(provider)
    assert len(stub['requests']) == 1
    import json
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config/ai.json').write_text(json.dumps(CONFIG))
    state = ai_provider.status(tmp_path)
    assert not state['ready'] and any('free tier is not available' in p for p in state['problems'])
    assert KEY not in json.dumps(state)


def quota_error(quota_id, delay='41s'):
    body = {'error': {'code': 429, 'status': 'RESOURCE_EXHAUSTED', 'message': 'You exceeded your current quota.',
                      'details': [{'@type': 'type.googleapis.com/google.rpc.QuotaFailure',
                                   'violations': [{'quotaMetric': 'generativelanguage.googleapis.com/'
                                                                  'generate_content_free_tier_requests',
                                                   'quotaId': quota_id}]},
                                  {'@type': 'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': delay}]}}
    return errors.ClientError(429, body)


@pytest.mark.parametrize('quota_id, code, words', [
    ('GenerateRequestsPerMinutePerProjectPerModel-FreeTier', 'ai_rate_limited', 'free-tier rate limit'),
    ('GenerateRequestsPerDayPerProjectPerModel-FreeTier', 'ai_quota_daily', 'daily free-tier request quota'),
])
def test_rate_limits_are_reported_with_the_suggested_wait_and_never_retried(stub, quota_id, code, words):
    stub['answer'] = quota_error(quota_id)
    with pytest.raises(ai_provider.ProviderError) as raised:
        complete(adapter())
    message = str(raised.value)
    assert message.startswith(code) and words in message and quota_id in message
    assert 'waiting 41 s' in message and raised.value.retry_after == 41 and raised.value.spend == 'none'
    assert 'billing' not in message.lower() and 'Nothing was retried automatically' in message
    assert len(stub['requests']) == 1 and ai_provider._REJECTED == set() and ai_provider._UNAVAILABLE == set()
    # A rate limit does not block the key: the next run may ask again.
    stub['answer'] = response()
    assert complete(adapter())['text'] == '{"a": 1}'


@pytest.mark.parametrize('error, code, spend', [
    (lambda: api_error(403, 'PERMISSION_DENIED', 'Your API key was reported as leaked.'), 'ai_key_blocked', 'none'),
    (lambda: api_error(403, 'PERMISSION_DENIED', 'Your project has been denied access.'), 'ai_project_denied', 'none'),
    (lambda: api_error(403, 'PERMISSION_DENIED', 'Caller lacks permission.'), 'ai_permission_denied', 'none'),
    (lambda: api_error(401, 'UNAUTHENTICATED', 'Request had invalid authentication credentials.'), 'ai_auth_failed', 'none'),
    (lambda: api_error(404, 'NOT_FOUND', 'models/gemini-4-argon is not found.'), 'ai_model_not_found', 'none'),
    (lambda: api_error(429, 'RESOURCE_EXHAUSTED', 'Quota exceeded.'), 'ai_rate_limited', 'none'),
    (lambda: api_error(400, 'FAILED_PRECONDITION', 'User location is not supported for the API use.'),
     'ai_region_unsupported', 'none'),
    (lambda: api_error(400, 'FAILED_PRECONDITION', 'Precondition check failed.'), 'ai_precondition', 'none'),
    (lambda: api_error(402, 'PAYMENT_REQUIRED', 'Prepay credits are depleted.'), 'ai_prepay_depleted', 'none'),
    (lambda: api_error(400, 'INVALID_ARGUMENT', 'Unsupported field.'), 'ai_bad_request', 'none'),
    (lambda: api_error(500, 'INTERNAL', 'Internal error.'), 'ai_provider_unavailable', 'unknown'),
    (lambda: api_error(503, 'UNAVAILABLE', 'This model is currently experiencing high demand.'),
     'ai_provider_unavailable', 'unknown'),
    (lambda: api_error(504, 'DEADLINE_EXCEEDED', 'Deadline.'), 'ai_timeout', 'unknown'),
])
def test_provider_errors_map_to_fixed_codes(stub, error, code, spend):
    stub['answer'] = error()
    with pytest.raises(ai_provider.ProviderError, match=code) as raised:
        complete(adapter())
    assert raised.value.spend == spend and len(stub['requests']) == 1
    assert 'Enable billing' not in str(raised.value)


def test_transport_errors(stub):
    import httpx
    request = httpx.Request('POST', 'https://generativelanguage.googleapis.com/')
    for error, code, spend in ((httpx.ConnectError('down', request=request), 'ai_provider_unreachable', 'none'),
                               (httpx.ReadTimeout('slow', request=request), 'ai_timeout', 'unknown'),
                               (httpx.RemoteProtocolError('cut', request=request), 'ai_provider_unreachable', 'unknown')):
        stub['answer'] = error
        with pytest.raises(ai_provider.ProviderError, match=code) as raised:
            complete(adapter())
        assert raised.value.spend == spend


def test_missing_key_and_redaction(stub, monkeypatch):
    monkeypatch.delenv('SYNTHETIC_AI_KEY_FOR_TESTS')
    with pytest.raises(ai_provider.ProviderError, match='ai_credentials_missing') as raised:
        complete(adapter())
    assert raised.value.spend == 'none' and stub['requests'] == []
    text = f'failed for key={KEY} and AIza' + 'SyA-synthetic-0123456789abcdefghij token: abc'
    cleaned = ai_provider.redact(text, KEY)
    assert KEY not in cleaned and 'AIza' not in cleaned and 'abc' not in cleaned


@pytest.mark.parametrize('why', ['cancelled', 'deadline'])
def test_a_silent_call_is_closed_on_cancel_or_deadline(stub, why):
    stub['answer'] = 'silent'
    flag = threading.Event()
    threading.Timer(0.3, flag.set).start()
    started = time.monotonic()
    expected = ai_provider.Cancelled if why == 'cancelled' else ai_provider.ProviderError
    with pytest.raises(expected) as raised:
        adapter().complete(system='s', parts=[{'text': 't'}], max_tokens=4000,
                           cancelled=flag.is_set if why == 'cancelled' else (lambda: False),
                           deadline=time.monotonic() + (1e6 if why == 'cancelled' else 0.3))
    assert time.monotonic() - started < 5
    if why == 'deadline':
        assert 'ai_timeout' in str(raised.value) and raised.value.spend == 'unknown'
    assert stub['clients'][0]['http_options'].httpx_client.is_closed


def test_dated_prices_and_configuration_rules():
    import calendar
    config = ai_provider.validate_config(CONFIG)
    before = calendar.timegm((2026, 11, 30, 12, 0, 0))
    after = calendar.timegm((2026, 12, 2, 12, 0, 0))
    assert ai_provider.price_now(config['text_prices'], before)[1:3] == (2.0, 10.0)
    assert ai_provider.price_now(config['text_prices'], after)[1:3] == (4.0, 20.0)
    usage = {'input_tokens': 1000, 'cached_input_tokens': 200, 'output_tokens': 500, 'thinking_tokens': 500}
    assert ai_provider.text_cost(config, usage, before) == pytest.approx((800 * 2 + 200 * 0.1 + 1000 * 10) / 1e6)
    # A call that could still be running when the price changes is bounded at the higher price.
    edge = calendar.timegm((2026, 11, 30, 23, 58, 0))
    assert ai_provider.text_bound(config, 1000, 1000, edge, 420) == pytest.approx((1000 * 4 + 1000 * 20) / 1e6)
    assert ai_provider.text_bound(config, 1000, 1000, before, 420) == pytest.approx((1000 * 2 + 1000 * 10) / 1e6)
    with pytest.raises(ValueError, match='thinking_level'):
        ai_provider.validate_config({**CONFIG, 'thinking_level': 'minimal'})
    with pytest.raises(ValueError, match='image_size'):
        ai_provider.validate_config({**CONFIG, 'image_model': 'gemini-3.1-flash-lite-image', 'image_size': '2K'})
    with pytest.raises(ValueError, match='prices.image'):
        ai_provider.validate_config({**CONFIG, 'image_model': 'gemini-unknown-image'})
    assert ai_provider.validate_config({**CONFIG, 'image_model': None})['image_price'] is None
    with pytest.raises(ValueError, match='only the documented fields'):
        ai_provider.validate_config({**CONFIG, 'fallbacks': 'default'})


FREE = {'version': 2, 'provider': 'gemini', 'tier': 'free', 'text_model': 'gemini-3.5-flash-lite',
        'thinking_level': 'minimal', 'image_model': None, 'api_key_env': 'SYNTHETIC_AI_KEY_FOR_TESTS'}


def test_the_free_tier_is_explicit_and_refuses_paid_models_and_pictures():
    import json
    from pathlib import Path
    config = ai_provider.validate_config(FREE)
    assert config['tier'] == 'free' and config['image_model'] is None and config['image_price'] is None
    assert 'not bill' in config['cost_note'] and 'never authorise spending' in config['cost_note']
    assert config['money_enforced'] is False
    # The default model is the free-tier model; nothing silently picks another one.
    assert ai_provider.validate_config({k: v for k, v in FREE.items() if k != 'text_model'})['text_model'] \
        == 'gemini-3.5-flash-lite'
    with pytest.raises(ValueError, match='tier "free" uses only text models with a published free tier'):
        ai_provider.validate_config({**FREE, 'text_model': 'gemini-4-argon', 'thinking_level': 'high'})
    with pytest.raises(ValueError, match='no Gemini image model has a free tier'):
        ai_provider.validate_config({**FREE, 'image_model': 'gemini-3.1-flash-lite-image'})
    # The tier decides whether money limits apply: an unknown or missing tier is never read as free or paid.
    with pytest.raises(ValueError, match='tier must be "free" or "paid"'):
        ai_provider.validate_config({**FREE, 'tier': 'trial'})
    with pytest.raises(ValueError, match='has no "tier"'):
        ai_provider.validate_config({k: v for k, v in FREE.items() if k != 'tier'})
    # Paid use is an explicit choice.
    assert ai_provider.validate_config({**CONFIG})['tier'] == 'paid'
    # The shipped example is the free-tier workflow, without an image model and without any key value.
    example = json.loads((Path(ai_provider.ROOT) / 'config/ai.example.json').read_text())
    shipped = ai_provider.validate_config(example)
    assert (shipped['tier'], shipped['text_model'], shipped['image_model']) == ('free', 'gemini-3.5-flash-lite', None)
    assert shipped['limits']['max_images_per_run'] == 0 and example['api_key_env'] == 'GEMINI_API_KEY'


def test_free_tier_request_shape_and_no_picture_request(stub):
    provider = ai_provider.GeminiProvider(ai_provider.validate_config(FREE))
    complete(provider)
    request = stub['requests'][0]
    config = request['config']
    assert request['model'] == 'gemini-3.5-flash-lite' and len(stub['requests']) == 1
    assert stub['clients'][0]['http_options'].retry_options.attempts == 1
    assert config.response_mime_type == 'application/json' and config.max_output_tokens == 4000
    assert config.thinking_config.thinking_level == types.ThinkingLevel.MINIMAL
    assert config.response_modalities is None and config.image_config is None and config.tools is None
    assert config.automatic_continuation is False and config.candidate_count == 1
    # Even if a caller asked for a picture, a free-tier adapter sends nothing.
    with pytest.raises(ai_provider.ProviderError, match='ai_image_disabled') as raised:
        provider.generate_image(prompt='x', aspect_ratio='1:1', max_tokens=8192, cancelled=lambda: False,
                                deadline=time.monotonic() + 60)
    assert raised.value.spend == 'none' and len(stub['requests']) == 1


def test_key_from_the_windows_user_environment_stays_out_of_the_process_environment(stub, monkeypatch, tmp_path):
    import json
    import os
    monkeypatch.delenv('SYNTHETIC_AI_KEY_FOR_TESTS')
    monkeypatch.setattr(ai_provider, '_user_environment',
                        lambda name: KEY if name == 'SYNTHETIC_AI_KEY_FOR_TESTS' else '')
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config/ai.json').write_text(json.dumps(FREE))
    # An installation with earlier AI concepts (the synthetic identity sets no positioning; a new installation would
    # be asked for one first, tests/test_campaign_settings_checks.py).
    (tmp_path / 'output/ai-concepts/00000000-0000-4000-8000-000000000001/revisions').mkdir(parents=True)
    state = ai_provider.status(tmp_path)
    assert state['ready'] and state['credential_present'] and state['credential_source'] == 'Windows user environment'
    assert KEY not in json.dumps(state)
    complete(ai_provider.GeminiProvider(ai_provider.validate_config(FREE)))
    assert stub['clients'][0]['api_key'] == KEY and 'SYNTHETIC_AI_KEY_FOR_TESTS' not in os.environ
    # The process environment wins when both are set.
    monkeypatch.setenv('SYNTHETIC_AI_KEY_FOR_TESTS', KEY + 'x')
    assert ai_provider._key_and_source(ai_provider.validate_config(FREE)) == (KEY + 'x', 'process environment')
