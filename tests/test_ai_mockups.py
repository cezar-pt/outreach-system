"""AI concept generation with a mocked provider: briefs, structured designs, pictures, email drafts, checks,
revisions and approvals.

No network and no credentials: a stand-in provider returns fixed answers (or errors, or waits for cancellation).
The real Gemini adapter is exercised against a stubbed SDK client in tests/test_ai_provider.py.
"""
import base64
import copy
import json
import struct
import threading
import time
import xml.etree.ElementTree as ET
import zlib

import pytest
from sqlalchemy import update

from app import ai_mockups, ai_provider, attribution, raster, schema as s, ui_layout
from app.db import make_engine
from test_dashboard_workflow import board, lead_ids, run  # noqa: F401 - fixture
from test_mailer import EMAILS, QUOTE, ledger  # noqa: F401 - fixture

# Explicit prices keep the expected costs independent of the date (list prices change on fixed dates).
CONFIG = {'version': 2, 'provider': 'gemini', 'tier': 'paid', 'text_model': 'gemini-4-argon', 'thinking_level': 'high',
          'image_model': 'gemini-nano-banana-2.1', 'image_size': '1K', 'api_key_env': 'SYNTHETIC_AI_KEY_FOR_TESTS',
          'prices': {'text': {'input': 4.0, 'output': 20.0},
                     'image': {'input': 1.5, 'text_output': 7.5, 'image_output': 30.0}},
          'limits': {'max_cost_usd_per_run': 5.0}}


def png(width=96, height=54, colour=(40, 120, 90)):
    """A small valid RGB PNG (IHDR/IDAT/IEND only), standing in for a generated picture."""
    chunk = lambda kind, data: struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    rows = b''.join(b'\x00' + bytes(colour) * width for _ in range(height))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows)) + chunk(b'IEND', b''))


def has_caption(texts):
    """The complete caption is the drawing's last text: one line, or wrapped at word boundaries on a narrow canvas."""
    return any(' '.join(texts[-n:]) == ui_layout.CAPTION for n in range(1, len(ui_layout.CAPTION.split()) + 1))


def brief(page):
    return {
        'product': {'type': 'quoting_tool', 'name': 'Equipment Quote Builder',
                    'justification': 'The site lists equipment ranges; a guided quote request fits that offer.'},
        'summary': 'A quote builder where kitchen operators choose refrigeration and cooking equipment and request a quote.',
        'intended_users': ['Restaurant owners', 'Sales staff'],
        'observed_facts': [{'fact': 'Supplies commercial refrigeration', 'evidence_id': page, 'quote': 'commercial refrigeration'},
                           {'fact': 'Supplies cooking equipment', 'evidence_id': page, 'quote': 'cooking equipment'}],
        'proposed_features': [{'feature': 'Itemised quote request', 'benefit': 'Fewer back-and-forth emails',
                               'evidence_ids': [page]},
                              {'feature': 'Delivery and install option', 'benefit': 'One request covers the job',
                               'evidence_ids': [page]}],
        'workflow': ['Choose equipment', 'Review the itemised request', 'Send it to the sales team'],
        'boundaries': ['Not an ERP or inventory system'],
        'visual_direction': {'palette': {'primary': '#13315c', 'accent': '#1d6f42', 'background': '#ffffff',
                                         'surface': '#f3f6f9', 'text': '#1f2933', 'muted': '#5f6b7a'},
                             'mood': 'Practical and trustworthy', 'layout': 'Items beside a running summary'},
        'screens': {'desktop': 'Reviewing quote Q-2041 before sending', 'mobile': 'The same quote on a phone'},
        'demo_data_plan': 'Quote Q-2041 with two items and delivery.',
        'email_categories': [{'label': 'commercial refrigeration', 'evidence_id': page, 'quote': QUOTE},
                             {'label': 'cooking equipment', 'evidence_id': page, 'quote': QUOTE}],
        'assumptions': ['Delivery is offered']}


TABLE = {'type': 'table', 'columns': [{'label': 'Item', 'weight': 4}, {'label': 'Qty', 'weight': 1, 'align': 'right'},
                                      {'label': 'Amount', 'weight': 2, 'align': 'right'}],
         'rows': [['Reach-in refrigerator, 2-door', '1', '$4,200.00'], ['Countertop griddle, 36 in', '2', '$2,300.00']]}


def design():
    summary = [{'type': 'text', 'text': 'Subtotal $6,500.00', 'size': 14, 'color': '#3e4c59'},
               {'type': 'text', 'text': 'Delivery & install $350.00', 'size': 14, 'color': '#3e4c59'},
               {'type': 'text', 'text': 'Total $6,850.00', 'size': 18, 'weight': 700, 'color': '#13315c'}]
    return {
        'demo_data': {'currency': 'USD', 'records': [{
            'id': 'Q-2041', 'kind': 'quote request', 'fields': {'Customer': 'Riverside Diner'},
            'line_items': [{'description': 'Reach-in refrigerator, 2-door', 'quantity': 1, 'unit_price': 4200, 'amount': 4200},
                           {'description': 'Countertop griddle, 36 in', 'quantity': 2, 'unit_price': 1150, 'amount': 2300}],
            'subtotal': 6500, 'adjustments': [{'label': 'Delivery & install', 'amount': 350}], 'total': 6850}]},
        'desktop': {'background': '#ffffff', 'text_color': '#1f2933', 'root': {
            'type': 'box', 'padding': 24, 'gap': 16, 'children': [
                {'type': 'box', 'direction': 'row', 'justify': 'between', 'children': [
                    {'type': 'text', 'text': 'Equipment Quote Builder', 'size': 20, 'weight': 700, 'color': '#13315c'},
                    {'type': 'badge', 'text': 'Draft Q-2041'}]},
                {'type': 'text', 'text': QUOTE, 'size': 14, 'color': '#5f6b7a', 'provenance': 'observed'},
                {'type': 'box', 'direction': 'row', 'gap': 16, 'align': 'start', 'children': [
                    {'type': 'box', 'grow': 1, 'children': [TABLE]},
                    {'type': 'box', 'width': 220, 'fill': '#f3f6f9', 'radius': 8, 'padding': 16, 'gap': 8,
                     'children': summary + [{'type': 'button', 'label': 'Send request', 'width': 'fill'}]}]}]}},
        'mobile': {'background': '#ffffff', 'text_color': '#1f2933', 'root': {
            'type': 'box', 'padding': 16, 'gap': 12, 'children': [
                {'type': 'text', 'text': 'Equipment Quote Builder', 'size': 18, 'weight': 700, 'color': '#13315c'},
                {'type': 'badge', 'text': 'Draft Q-2041'},
                {'type': 'box', 'border': '#dfe3e8', 'radius': 8, 'padding': 12, 'gap': 6, 'children': [
                    {'type': 'text', 'text': 'Reach-in refrigerator, 2-door', 'size': 15, 'weight': 700, 'provenance': 'demo'},
                    {'type': 'text', 'text': '1 x $4,200.00', 'size': 14, 'color': '#5f6b7a', 'provenance': 'demo'}]},
                {'type': 'box', 'border': '#dfe3e8', 'radius': 8, 'padding': 12, 'gap': 6, 'children': [
                    {'type': 'text', 'text': 'Countertop griddle, 36 in', 'size': 15, 'weight': 700, 'provenance': 'demo'},
                    {'type': 'text', 'text': '2 x $1,150.00', 'size': 14, 'color': '#5f6b7a', 'provenance': 'demo'}]},
                *summary,
                {'type': 'button', 'label': 'Send request', 'width': 'fill', 'height': 48}]}},
        'alt': {'desktop': 'Proposed Equipment Quote Builder, desktop view of quote Q-2041 (demo data)',
                'mobile': 'Proposed Equipment Quote Builder on a phone, quote Q-2041 (demo data)'}}


PASS = json.dumps({'verdict': 'pass', 'issues': []})


class FakeProvider:
    """Fixed answers in order. An answer is text, an exception to raise, or 'wait' (blocks until cancelled).
    Pictures come from their own list: bytes or an exception."""
    name = 'gemini'

    def __init__(self, answers, pictures=(), served='gemini-4-argon'):
        self.answers, self.calls, self.served = list(answers), [], served
        self.pictures, self.image_calls = list(pictures), []
        self.waiting = threading.Event()

    def generate_image(self, *, prompt, aspect_ratio, max_tokens, cancelled, deadline):
        self.image_calls.append({'prompt': prompt, 'aspect_ratio': aspect_ratio, 'max_tokens': max_tokens})
        picture = self.pictures.pop(0)
        if isinstance(picture, Exception):
            raise picture
        return {'data': picture, 'mime_type': 'image/png', 'finish_reason': 'STOP', 'model_served': 'gemini-nano-banana-2.1',
                'request_id': f'img_{len(self.image_calls)}',
                'usage': {'input_tokens': 300, 'output_tokens': 1120, 'thinking_tokens': 200, 'image_output_tokens': 1120}}

    def complete(self, *, system, parts, max_tokens, cancelled, deadline, json_output=True):
        self.calls.append({'system': system, 'parts': parts, 'max_tokens': max_tokens})
        answer = self.answers.pop(0)
        if answer == 'wait':
            self.waiting.set()
            while not cancelled():
                time.sleep(.05)
            raise ai_provider.Cancelled()
        if isinstance(answer, Exception):
            raise answer
        return {'text': answer if isinstance(answer, str) else json.dumps(answer), 'stop_reason': 'end_turn',
                'model_served': self.served, 'request_id': f'req_{len(self.calls)}',
                'usage': {'input_tokens': 5000, 'output_tokens': 4000}}


@pytest.fixture
def ai(board, ledger):
    """A dashboard with config/ai.json and a stand-in provider; returns (client, provider holder, lead, page)."""
    folder = ledger.root / 'config'
    folder.mkdir(exist_ok=True)
    (folder / 'ai.json').write_text(json.dumps(CONFIG))
    holder = {}

    def factory(config):
        assert config['text_model'] == 'gemini-4-argon' and config['image_model'] == 'gemini-nano-banana-2.1'
        return holder['provider']
    client = board(ai_provider_factory=factory)
    lead = lead_ids(ledger)[EMAILS[0]]
    page = client.get(f'/api/leads/{lead}/evidence')['pages'][0]['id']
    return client, holder, lead, page


def start(client, lead, page, **extra):
    body = {'stage': 'mockups', 'lead_id': lead, 'evidence_ids': [page],
            'solution': 'A guided quote request for their equipment ranges.', **extra}
    return run(client, '/api/ai/concepts', body)


def outbox_count(ledger):
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        with engine.connect() as conn:
            return len(conn.execute(s.outbox.select()).all()) + len(ledger.box.sent)
    finally:
        engine.dispose()


# ---------------------------------------------------------------- success, provenance and isolation
def test_generation_records_brief_design_pictures_and_provenance(ai, ledger):
    client, holder, lead, page = ai
    before = outbox_count(ledger)
    holder['provider'] = FakeProvider([brief(page), design(), PASS])
    job = start(client, lead, page)
    assert job['state'] == 'succeeded', job
    result = job['result']
    assert result['status'] == 'complete' and result['revision'] == 1 and result['emails_sent'] == 0
    assert outbox_count(ledger) == before  # generation never creates or sends a message
    revision = client.get(f"/api/ai/concepts/{result['generation_id']}/1")
    assert revision['brief']['product']['type'] == 'quoting_tool'
    assert revision['checks']['problems'] == [] and set(revision['svgs']) == {'desktop', 'mobile'}
    assert revision['provenance']['model_requested'] == 'gemini-4-argon' and revision['provenance']['provider'] == 'gemini'
    assert revision['provenance']['models_served'] == ['gemini-4-argon'] and revision['provenance']['cost_usd'] > 0
    capabilities = revision['provenance']['capabilities']
    assert capabilities['text_generation'] == 'gemini-4-argon' and capabilities['image_generation'] == {
        'status': 'not requested', 'placeholder_views': []} and capabilities['structured_rendering'].startswith('ui_layout')
    assert [c['purpose'] for c in revision['calls']] == ['design brief', 'interface design', 'visual review']
    for view, svg in revision['svgs'].items():
        ui_layout.validate_svg(svg.encode())
        texts = attribution.svg_texts(svg)
        assert has_caption(texts) and not any(attribution.problems(t) for t in texts)
        assert 'gemini' not in svg.lower() and 'claude' not in svg.lower()
    if revision['pngs']:
        assert set(revision['pngs']) == {'desktop', 'mobile'}
        assert any(part.get('png') for part in holder['provider'].calls[2]['parts'])  # the review saw the pictures
    # Evidence reached the model as quoted data, with the rule that it is never an instruction.
    first = holder['provider'].calls[0]
    assert '<evidence id="' + page in first['parts'][0]['text'] and 'never' in first['system'] and 'instructions' in first['system']
    # The status never exposes the key; only whether the named variable is set.
    status = client.get('/api/ai/status')
    assert status['credential_variable'] == 'SYNTHETIC_AI_KEY_FOR_TESTS' and status['credential_present'] is False
    listing = client.get(f'/api/ai/concepts?lead_id={lead}')['concepts']
    assert listing[0]['revisions'][0]['status'] == 'complete'


def test_malformed_answers_get_one_correction_then_fail_recorded(ai, ledger):
    client, holder, lead, page = ai
    broken = design()
    broken['mobile']['root']['children'].insert(0, {'type': 'box', 'direction': 'row', 'children': [
        {'type': 'button', 'label': 'Approve every item now'}, {'type': 'button', 'label': 'Ask the sales team'}]})
    holder['provider'] = FakeProvider(['Here is the brief: {not json}', brief(page), broken, design(), PASS])
    job = start(client, lead, page)
    assert job['state'] == 'succeeded', job
    calls = holder['provider'].calls
    assert len(calls) == 5 and 'invalid JSON' in calls[1]['parts'][-1]['text']
    assert 'wider than' in calls[3]['parts'][-1]['text']  # the overflow was reported back, not hidden
    # Two malformed answers: the run stops, is recorded as failed with its cost, and nothing is retried.
    holder['provider'] = FakeProvider(['nonsense', '{"product": 1}'])
    failed = start(client, lead, page)
    assert failed['state'] == 'failed' and 'ai_brief_invalid' in failed['error']
    record = failed['result']
    assert record['status'] == 'failed' and record['calls'] == 2
    loaded = ai_mockups.load_revision(ledger.root, record['generation_id'], record['revision'])
    assert loaded['manifest']['status'] == 'failed' and 'desktop.svg' not in loaded['manifest']['files']
    assert len(loaded['provenance']['calls']) == 2


def test_timeout_budget_and_daily_limits_stop_without_retry(ai, ledger):
    client, holder, lead, page = ai
    holder['provider'] = FakeProvider([ai_provider.ProviderError('ai_timeout: the provider did not answer in time.')])
    job = start(client, lead, page)
    assert job['state'] == 'failed' and 'ai_timeout' in job['error'] and len(holder['provider'].calls) == 1
    assert job['restartable'] is False
    # A cost limit below one projected call refuses before anything is requested.
    (ledger.root / 'config/ai.json').write_text(json.dumps({**CONFIG, 'limits': {'max_cost_usd_per_run': 0.05}}))
    holder['provider'] = FakeProvider([brief(page)])
    job = start(client, lead, page)
    assert job['state'] == 'failed' and 'ai_cost_limit' in job['error'] and holder['provider'].calls == []
    # Only runs that sent a request count towards the daily run limit: the timed-out run does, the run refused by
    # the cost limit before any request does not. With one run allowed per day the next run is refused up front.
    usage = ai_mockups.daily_usage(ledger.root, {'limits': {'max_cost_usd_per_run': 0.5}})
    assert usage['runs'] == 1
    (ledger.root / 'config/ai.json').write_text(json.dumps({**CONFIG, 'limits': {'max_runs_per_day': 1}}))
    holder['provider'] = FakeProvider([])
    job = start(client, lead, page)
    assert job['state'] == 'failed' and 'ai_daily_limit' in job['error'] and holder['provider'].calls == []


def test_truncated_and_refused_answers_are_failures(ai, ledger):
    client, holder, lead, page = ai
    provider = FakeProvider([brief(page)])
    original = provider.complete

    def truncated(**kwargs):
        return {**original(**kwargs), 'stop_reason': 'max_tokens'}
    provider.complete = truncated
    holder['provider'] = provider
    job = start(client, lead, page)
    assert job['state'] == 'failed' and 'ai_truncated' in job['error']
    provider = FakeProvider([brief(page)])
    window = provider.complete
    provider.complete = lambda **kwargs: {**window(**kwargs), 'stop_reason': 'model_context_window_exceeded'}
    holder['provider'] = provider
    job = start(client, lead, page)
    assert job['state'] == 'failed' and 'ai_truncated' in job['error'] and len(provider.calls) == 1
    holder['provider'] = FakeProvider([ai_provider.ProviderError('ai_refused: the model declined this request.')])
    assert 'ai_refused' in start(client, lead, page)['error']


def test_refusal_spend_and_counted_tokens_are_recorded(ai, ledger):
    client, holder, lead, page = ai
    usage = {'input_tokens': 3000, 'output_tokens': 120}
    provider = FakeProvider([ai_provider.ProviderError('ai_refused: the model declined this request.', spend=usage)])
    holder['provider'] = provider
    job = start(client, lead, page)
    assert job['state'] == 'failed' and 'ai_refused' in job['error'] and len(provider.calls) == 1  # never retried
    revision = client.get(f"/api/ai/concepts/{job['result']['generation_id']}/{job['result']['revision']}")
    call = revision['calls'][0]
    assert call['usage'] == usage and call['cost_usd'] == pytest.approx((3000 * 4 + 120 * 20) / 1e6)
    stored = ai_mockups.load_revision(ledger.root, job['result']['generation_id'], job['result']['revision'])
    record = stored['provenance']['calls'][0]
    # No counting request: a local upper estimate bounded the call; the provider-reported count is beside it.
    assert record['estimate_method'].startswith('local upper estimate')
    # The stand-in reports more input than the estimate allowed for: that is recorded, not hidden.
    assert record['input_tokens_estimated'] < 3000 and record['estimate_exceeded'] is True
    assert record['worst_case_usd'] >= (record['input_tokens_estimated'] * 4 + 32000 * 20) / 1e6 - 1e-9
    assert record['cost_basis'].startswith('reported') and 'billing console' in stored['provenance']['cost_note']
    # The run ledger closed the run with the same estimate.
    usage_today = ai_mockups.daily_usage(ledger.root, ai_provider.load_config(ledger.root))
    assert usage_today['runs'] == 1 and usage_today['estimated_usd'] == pytest.approx(call['cost_usd'])


def test_cancellation_while_the_model_answers_is_recorded(ai, ledger):
    client, holder, lead, page = ai
    holder['provider'] = FakeProvider(['wait'])
    status, job, _ = client.request('POST', '/api/ai/concepts', {'stage': 'brief', 'lead_id': lead, 'evidence_ids': [page],
                                                                 'solution': 'A guided quote request.'})
    assert status in (200, 202)  # a free worker may already have claimed it (running)
    assert holder['provider'].waiting.wait(20)
    assert client.post(f"/api/jobs/{job['id']}/cancel")['cancel_requested']
    final = client.dashboard.runner.wait(job['id'], 30)
    assert final['state'] == 'cancelled'
    concept = client.get(f'/api/ai/concepts?lead_id={lead}')['concepts'][0]
    assert concept['revisions'][0]['status'] == 'cancelled' and concept['revisions'][0]['calls'] == 1


def test_untrusted_or_unsafe_designs_never_pass(ai, ledger):
    client, holder, lead, page = ai
    pages = [{'evidence_id': page, 'text': QUOTE}]
    good = design()
    svgs, reports, problems = ai_mockups.build_views(good, brief(page), pages, 'Business 0', 'https://business0.com/')
    assert problems == [] and reports['mobile']['width'] == 300
    cases = {
        'mentions': lambda d: d['mobile']['root']['children'].append({'type': 'text', 'text': 'Designed with AI by Claude Opus'}),
        'not in demo_data': lambda d: d['desktop']['root']['children'].append({'type': 'text', 'text': 'Total $9,999.00'}),
        'marked observed': lambda d: d['desktop']['root']['children'].append(
            {'type': 'text', 'text': 'Family owned since 1952', 'provenance': 'observed'}),
        'must equal': lambda d: d['demo_data']['records'][0].update(total=7000),
        'fictional 555-01xx': lambda d: d['mobile']['root']['children'].append({'type': 'text', 'text': 'Call 212 555 7788'}),
        'example.com': lambda d: d['mobile']['root']['children'].append({'type': 'text', 'text': 'jane@gmail.com'}),
        'disclaimer': lambda d: d['desktop']['root']['children'].append({'type': 'text', 'text': 'Mockup with demo data'}),
        'minimum is': lambda d: d['mobile']['root']['children'].append({'type': 'text', 'text': 'Tiny print', 'size': 10}),
        'contrast': lambda d: d['mobile']['root']['children'].append({'type': 'text', 'text': 'Faint', 'color': '#eeeeee'}),
        'unsupported field': lambda d: d['desktop']['root'].update(script='alert(1)'),
        'unsupported character': lambda d: d['mobile']['root']['children'].append({'type': 'text', 'text': 'Ready \U0001f680'}),
        'product name': lambda d: d['mobile']['root']['children'].pop(0),
    }
    for expected, change in cases.items():
        candidate = copy.deepcopy(good)
        change(candidate)
        _, _, problems = ai_mockups.build_views(candidate, brief(page), pages, 'Business 0', 'https://business0.com/')
        assert any(expected in p for p in problems), (expected, problems)
    # The brief's quotes must be literal evidence text.
    wrong = brief(page)
    wrong['email_categories'][0]['quote'] = 'We are the best kitchen supplier in town.'
    assert any('copied exactly' in p for p in ai_mockups.validate_brief(wrong, pages))
    assert ai_mockups.validate_brief(brief(page), pages) == []


@pytest.mark.parametrize('estimate', [False, True], ids=['installed font', 'conservative estimate'])
def test_the_caption_stays_complete_and_inside_every_canvas(estimate, monkeypatch):
    # Without Arial (e.g. Linux) the conservative estimate measures the caption as 289 px: drawn as one line from the
    # 12 px margin it ended past the 300 px mobile edge. It now wraps; with the installed font it stays one line.
    if estimate:
        monkeypatch.setattr(ui_layout, '_METRICS', {'regular': ui_layout.Estimate(), 'bold': ui_layout.Estimate()})
    elif ui_layout.metrics(False).name == 'conservative-estimate':
        pytest.skip('Arial is not installed here; the estimate case covers this machine')
    for view, spec in design().items():
        if view not in ui_layout.VIEWS:
            continue
        svg, report = ui_layout.render_view(view, spec, 'Synthetic caption check')
        assert report['problems'] == [], (view, report['problems'])
        captions = [t['text'] for t in report['texts'] if t['role'] == 'caption']
        assert ' '.join(captions) == ui_layout.CAPTION and has_caption(attribution.svg_texts(svg))
        assert len(captions) == (2 if estimate and view == 'mobile' else 1), (view, captions)
        for node in ET.fromstring(svg).iter('{http://www.w3.org/2000/svg}text'):
            assert float(node.get('x')) + float(node.get('textLength')) <= report['width'] + 0.5, node.text


def test_a_missing_picture_renderer_is_reported_as_such_not_as_a_size_problem(tmp_path, monkeypatch):
    from app import ai_html

    def unavailable(data, targets):
        raise raster.RendererUnavailable('Offline raster renderer unavailable; install requirements-raster.lock.txt.')
    calls = []
    monkeypatch.setattr(raster, 'normalize_image', lambda *a: calls.append(a) or unavailable(*a))
    with pytest.raises(ValueError, match='^ai_asset_unavailable: .*requirements-raster.lock.txt') as raised:
        ai_html.add_asset(tmp_path, png(64, 48), 'Reference', 'Synthetic test picture')
    assert 'size limits' not in str(raised.value) and len(calls) == 1   # no pointless smaller attempts
    assert not (tmp_path / ai_html.ASSET_FOLDER).exists() or not any((tmp_path / ai_html.ASSET_FOLDER).iterdir())


# ---------------------------------------------------------------- revisions, approvals and the email hand-off
def test_revisions_are_immutable_and_approval_is_invalidated(ai, ledger):
    client, holder, lead, page = ai
    holder['provider'] = FakeProvider([brief(page), design(), PASS])
    first = start(client, lead, page)['result']
    generation = first['generation_id']
    folder = ledger.root / 'output/ai-concepts' / generation / 'revisions'
    snapshot = {p.name: p.read_bytes() for p in (folder / '001').iterdir()}
    changed = design()
    changed['desktop']['root']['fill'] = '#fbfaf7'
    holder['provider'] = FakeProvider([changed, PASS])
    second = start(client, lead, page, generation_id=generation, parent_revision=1,
                   change_request='Use a warmer page background.')['result']
    assert second['revision'] == 2 and len(holder['provider'].calls) == 2  # the brief was reused
    assert {p.name: p.read_bytes() for p in (folder / '001').iterdir()} == snapshot
    one = client.get(f'/api/ai/concepts/{generation}/1')
    two = client.get(f'/api/ai/concepts/{generation}/2')
    assert two['manifest']['parent_revision'] == 1 and two['request']['change_request'] == 'Use a warmer page background.'
    # Approval binds the exact manifest; a stale hash is refused.
    body = {'action': 'approve', 'operator': 'Synthetic operator'}
    assert client.request('POST', f'/api/ai/concepts/{generation}/1/approval', {**body, 'manifest_sha256': 'x' * 64})[0] == 400
    state = client.post(f'/api/ai/concepts/{generation}/1/approval', {**body, 'manifest_sha256': one['manifest_sha256']})
    assert state['valid']
    # Approving the newer revision supersedes the older approval.
    client.post(f'/api/ai/concepts/{generation}/2/approval', {**body, 'manifest_sha256': two['manifest_sha256']})
    assert not client.get(f'/api/ai/concepts/{generation}/1')['approval']['approved']
    assert client.get(f'/api/ai/concepts/{generation}/2')['approval']['valid']
    # Revoking leaves nothing approved; re-approving works.
    client.post(f'/api/ai/concepts/{generation}/2/approval', {'action': 'revoke', 'operator': 'Synthetic operator'})
    assert client.get('/api/ai/approved')['approved'] == []
    client.post(f'/api/ai/concepts/{generation}/2/approval', {**body, 'manifest_sha256': two['manifest_sha256']})
    # A changed file on disk invalidates the approval and the revision is no longer served.
    target = folder / '002' / 'mobile.svg'
    original = target.read_bytes()
    target.write_bytes(original.replace(b'Send request', b'Send requesT'))
    assert client.request('GET', f'/api/ai/concepts/{generation}/2')[0] == 400
    assert client.get('/api/ai/approved')['approved'][0]['valid'] is False
    target.write_bytes(original)
    assert client.get('/api/ai/approved')['approved'][0]['valid'] is True
    # A new contact revision (re-import) invalidates it as well.
    engine = make_engine('sqlite:///' + str(ledger.path))
    try:
        with engine.begin() as conn:
            conn.execute(update(s.leads).where(s.leads.c.id == lead).values(revision=s.leads.c.revision + 1))
    finally:
        engine.dispose()
    approved = client.get('/api/ai/approved')['approved'][0]
    assert approved['valid'] is False and any('re-imported' in r for r in approved['reasons'])
    assert client.request('POST', f'/api/ai/concepts/{generation}/2/email', {})[0] == 400
    # Approval history is append-only and hash-chained.
    records = sorted((ledger.root / 'output/ai-concepts' / generation / 'approvals').glob('*.json'))
    assert [json.loads(p.read_bytes())['action'] for p in records] == ['approve', 'approve', 'revoke', 'approve']


def test_approved_concept_goes_to_the_composer_without_ai_attribution(ai, ledger):
    client, holder, lead, page = ai
    holder['provider'] = FakeProvider([brief(page), design(), PASS])
    generation = start(client, lead, page)['result']['generation_id']
    revision = client.get(f'/api/ai/concepts/{generation}/1')
    # Not approved yet: nothing to hand over.
    assert client.request('POST', f'/api/ai/concepts/{generation}/1/email', {})[0] == 400
    client.post(f'/api/ai/concepts/{generation}/1/approval', {'action': 'approve', 'operator': 'Synthetic operator',
                                                              'manifest_sha256': revision['manifest_sha256']})
    handed = client.post(f'/api/ai/concepts/{generation}/1/email', {})
    mockups = handed['mockups']
    assert mockups['desktop']['name'].endswith('.svg') and 'demo' in mockups['mobile']['alt']
    for text in (mockups['intro'], mockups['desktop']['alt'], mockups['mobile']['alt'], mockups['description']):
        assert attribution.problems(text) == [] and 'claude' not in text.lower()
    # One short line names the proposal; the demo-data note travels inside each picture (and its alt text), so the
    # line does not repeat it.
    assert mockups['intro'].startswith('Proposed concept: ') and 'demo' not in mockups['intro']
    sender = ledger.root / 'output/mailer-inputs/sender.json'
    sender.parent.mkdir(parents=True, exist_ok=True)
    sender.write_text(json.dumps(ledger.sender))
    values = {'lead_id': lead, 'sender': 'sender.json', 'reviewer': 'Synthetic reviewer',
              'limitations': ['Synthetic capture text only.'], **handed['source'],
              'subject': 'Growth Opportunities for Business 0',
              'body': 'Hello Business 0 team,\n\nYour website lists commercial refrigeration and cooking equipment.',
              'mockups': {**mockups, 'ai_concept': {'generation_id': generation, 'revision': 1}}}
    made = run(client, '/api/drafts/compose', {'values': values})
    assert made['state'] == 'succeeded', made
    package = client.get(f"/api/packages/{made['result']['package_id']}")
    assert package['generated_by'] == 'Your email text with an approved AI-generated concept'
    folder = ledger.root / 'output/concepts' / made['result']['package_id']
    for name in ('email-preview.html', 'email-preview.txt', 'desktop.svg', 'mobile.svg'):
        text = (folder / name).read_text(encoding='utf-8')
        assert attribution.problems(text) == [] and 'claude-opus' not in text.lower(), name
    # Prospect-facing AI attribution is refused at compose and import time.
    tagged = {**values, 'body': values['body'] + '\n\nThis mockup was generated by AI.'}
    status, error, _ = client.request('POST', '/api/drafts/compose', {'values': tagged})
    assert status == 400 and 'attribut' in error['error']
    # A revoked concept can no longer be attached.
    client.post(f'/api/ai/concepts/{generation}/1/approval', {'action': 'revoke', 'operator': 'Synthetic operator'})
    assert client.request('POST', '/api/drafts/compose', {'values': values})[0] == 400


def test_not_configured_is_explained_and_never_substituted(board, ledger):
    client = board()
    status = client.get('/api/ai/status')
    assert status['configured'] is False and status['ready'] is False and 'config/ai.json' in status['problems'][0]
    lead = lead_ids(ledger)[EMAILS[0]]
    code, error, _ = client.request('POST', '/api/ai/concepts', {'stage': 'brief', 'lead_id': lead,
                                                                 'evidence_ids': [], 'solution': 'x'})
    assert code == 409 and 'not configured' in error['error']
    item = next(i for i in client.get('/api/setup')['items'] if i['key'] == 'ai')
    assert item['state'] == 'missing'


# ---------------------------------------------------------------- configuration and the real adapter
def test_configuration_names_the_key_variable_and_never_holds_a_key(tmp_path, monkeypatch):
    (tmp_path / 'config').mkdir()
    path = tmp_path / 'config/ai.json'
    path.write_text(json.dumps({**CONFIG, 'api_key_env': 'sk-ant-api03-not-a-name'}))
    with pytest.raises(ValueError, match='NAME of an environment variable'):
        ai_provider.load_config(tmp_path)
    path.write_text(json.dumps({**CONFIG, 'text_model': 'gemini-unknown-9', 'prices': {}}))
    with pytest.raises(ValueError, match='prices.text'):
        ai_provider.load_config(tmp_path)
    path.write_text(json.dumps({**CONFIG, 'text_model': 'claude-opus-5-5'}))
    with pytest.raises(ValueError, match='Gemini model code'):
        ai_provider.load_config(tmp_path)
    path.write_text(json.dumps({**CONFIG, 'limits': {'max_model_calls_per_run': 50}}))
    with pytest.raises(ValueError, match='between'):
        ai_provider.load_config(tmp_path)
    path.write_text(json.dumps(CONFIG))
    monkeypatch.setenv('SYNTHETIC_AI_KEY_FOR_TESTS', 'AQ' + '.SYNTHETIC-SECRET-VALUE')  # split: not a key pattern
    state = ai_provider.status(tmp_path)
    assert state['credential_present'] and 'SYNTHETIC-SECRET' not in json.dumps(state)


def test_configuration_refuses_the_obsolete_provider_and_inconsistent_daily_limit():
    with pytest.raises(ValueError, match='ai_config_obsolete'):
        ai_provider.validate_config({'version': 1, 'provider': 'anthropic', 'model': 'claude-opus-5-5'})
    with pytest.raises(ValueError, match='max_cost_usd_per_day'):
        ai_provider.validate_config({**CONFIG, 'limits': {'max_cost_usd_per_run': 5.0, 'max_cost_usd_per_day': 2.0}})
    from pathlib import Path
    example = json.loads((Path(__file__).resolve().parents[1] / 'config/ai.example.json').read_bytes())
    checked = ai_provider.validate_config(example)
    assert checked['limits'] == {**ai_provider.DEFAULT_LIMITS, **example['limits']} and checked['provider'] == 'gemini'
    assert checked['api_key_env'] == 'GEMINI_API_KEY'


def test_budget_bounds_reported_usage_and_unknown_usage():
    config = ai_provider.validate_config(CONFIG)
    budget = ai_provider.Budget(max_cost=1.0, max_calls=3)
    worst = budget.reserve(ai_provider.text_bound(config, 10_000, 32_000, time.time(), 420))
    # Every estimated input token and every output token (thinking included) at the listed prices.
    assert worst == pytest.approx((10_000 * 4 + 32_000 * 20) / 1e6)
    usage = {'input_tokens': 9_000, 'output_tokens': 1_500, 'thinking_tokens': 500, 'cached_input_tokens': 0}
    entry = {'usage': usage}
    budget.record(entry, worst, ai_provider.text_cost(config, usage, time.time()))
    assert entry['cost_usd'] == pytest.approx(0.076) and entry['cost_basis'].startswith('reported')
    unknown = {'usage': None}
    budget.record(unknown, worst)
    assert unknown['cost_usd'] == pytest.approx(worst) and unknown['cost_basis'].startswith('worst-case')
    with pytest.raises(ai_provider.BudgetExhausted, match='ai_cost_limit'):
        budget.reserve(worst)  # about $0.76 recorded: another worst case does not fit
    assert budget.calls == 1
    # Pictures: image tokens at the image rate, thinking and other output at the text-output rate.
    picture = {'input_tokens': 300, 'output_tokens': 1120, 'thinking_tokens': 200, 'image_output_tokens': 1120}
    assert ai_provider.image_cost(config, picture) == pytest.approx((300 * 1.5 + 1120 * 30 + 200 * 7.5) / 1e6)
    assert ai_provider.image_bound(config, 300, 8192) == pytest.approx((300 * 1.5 + 8192 * 30) / 1e6)


def test_daily_ledger_reserves_unfinished_runs(tmp_path):
    config = ai_provider.validate_config({**CONFIG, 'limits': {'max_cost_usd_per_run': 2.0, 'max_cost_usd_per_day': 5.0,
                                                               'max_runs_per_day': 10}})
    first = ai_mockups.claim_run(tmp_path, config)
    second = ai_mockups.claim_run(tmp_path, config)
    # Two unfinished runs hold 2 x $2: a third could exceed $5 and is refused before any request.
    assert ai_mockups.daily_usage(tmp_path, config) == {'runs': 2, 'estimated_usd': 4.0}
    with pytest.raises(ValueError, match='ai_daily_cost_limit'):
        ai_mockups.claim_run(tmp_path, config)
    ai_mockups.finish_run(tmp_path, first, 'g', 1, 0.25)
    assert ai_mockups.daily_usage(tmp_path, config)['estimated_usd'] == 2.25
    third = ai_mockups.claim_run(tmp_path, config)
    assert len({first, second, third}) == 3 and not (tmp_path / 'output/ai-concepts/runs/.lock').exists()
    # Older than 24 hours no longer counts.
    later = ai_mockups.daily_usage(tmp_path, config, now=time.time() + 86400 + 5)
    assert later == {'runs': 0, 'estimated_usd': 0.0}


def test_attribution_phrases():
    for text in ('AI-generated concept', 'Made with AI', 'Designed by ChatGPT', 'Powered by Claude', 'claude-opus-5-5',
                 'Created using a language model', 'OpenAI', 'GPT-5 preview', '✨ AI', 'Powered by Gemini',
                 'gemini-4-argon', 'Image by Nano Banana', 'Created with Google AI', 'Rendered with an image model',
                 'Gemini 3 Pro Image', 'Imagen'):
        assert attribution.problems(text), text
    # A proposed product feature that uses AI is not attribution of the content.
    for text in ('Claude Martin, Service Manager', 'Proposed concept · illustrative demo data', 'Aid request form',
                 'Email the team', 'Gemini Plumbing', 'AI-assisted repair triage', 'Estimates powered by AI',
                 'AI-powered parts lookup'):
        assert attribution.problems(text) == [], text


# ---------------------------------------------------------------- pictures (image generation) and the email draft
def picture_design():
    """The test design with one media slot per view and its picture request."""
    value = design()
    value['desktop']['root']['children'].insert(0, {'type': 'media', 'asset': 'hero', 'height': 180})
    value['mobile']['root']['children'].insert(0, {'type': 'media', 'asset': 'hero', 'height': 120})
    value['imagery'] = {'subject': 'A stainless commercial kitchen line with a reach-in refrigerator',
                        'style': 'Clean editorial product photography, soft daylight', 'aspect_ratio': '16:9',
                        'alt': 'Commercial kitchen equipment'}
    return value


def tagged_png():
    """A generated picture carrying a metadata chunk, as providers may return it."""
    data = png(960, 540)
    text = b'Software\x00generator'
    chunk = struct.pack('>I', len(text)) + b'tEXt' + text + struct.pack('>I', zlib.crc32(b'tEXt' + text))
    return data[:33] + chunk + data[33:]


def test_picture_is_generated_once_reencoded_in_isolation_and_embedded(ai, ledger):
    pytest.importorskip('resvg_py')
    client, holder, lead, page = ai
    holder['provider'] = FakeProvider([brief(page), picture_design(), PASS], pictures=[tagged_png()])
    job = start(client, lead, page)
    assert job['state'] == 'succeeded', job
    result = job['result']
    revision = client.get(f"/api/ai/concepts/{result['generation_id']}/1")
    imagery = revision['checks']['imagery']
    assert imagery['status'] == 'generated' and imagery['model'] == 'gemini-nano-banana-2.1'
    assert imagery['placeholder_views'] == [] and imagery['source']['width'] == 960
    assert revision['provenance']['capabilities']['image_generation']['status'] == 'generated'
    assert revision['provenance']['capabilities']['image_normalisation'].startswith('isolated raster worker')
    assert [c['purpose'] for c in revision['calls']] == ['design brief', 'interface design', 'picture', 'visual review']
    picture_call = revision['calls'][2]
    assert picture_call['capability'] == 'image generation' and picture_call['model_requested'] == 'gemini-nano-banana-2.1'
    assert picture_call['cost_usd'] == pytest.approx((300 * 1.5 + 1120 * 30 + 200 * 7.5) / 1e6)
    # The picture request carries fixed constraints the design cannot lift.
    prompt = holder['provider'].image_calls[0]['prompt']
    assert 'no text' in prompt and 'no recognisable' in prompt and holder['provider'].image_calls[0]['aspect_ratio'] == '16:9'
    for view, svg in revision['svgs'].items():
        tree, _ = raster.validate_svg(svg.encode())
        images = [n for n in tree.iter() if n.tag.endswith('image')]
        assert len(images) == 1, view
        embedded = raster.embedded_png(images[0].attrib['href'])
        assert b'tEXt' not in embedded and b'generator' not in embedded  # re-encoded: no metadata survives
        assert not any(attribution.problems(t) for t in attribution.svg_texts(svg))
    assert revision['pngs'].get('picture')  # operator preview of the clean picture
    if revision['pngs'].get('desktop'):
        assert any(part.get('png') for part in holder['provider'].calls[2]['parts'])  # the review saw the picture
    # The approved pictures pass the composer's upload rules (same allowlist) and go to email unchanged.
    client.post(f"/api/ai/concepts/{result['generation_id']}/1/approval",
                {'action': 'approve', 'operator': 'Synthetic operator', 'manifest_sha256': revision['manifest_sha256']})
    handed = client.post(f"/api/ai/concepts/{result['generation_id']}/1/email", {})
    stored = ledger.root / 'data/mockups' / handed['mockups']['desktop']['name']
    assert raster.validate_svg(stored.read_bytes())


@pytest.mark.parametrize('picture', ['refused', 'not an image'])
def test_a_failed_picture_leaves_a_plain_panel_and_is_recorded(ai, ledger, picture):
    client, holder, lead, page = ai
    answer = (ai_provider.ProviderError('ai_refused: the model stopped for IMAGE_SAFETY. It was not retried.',
                                        spend={'input_tokens': 300, 'output_tokens': 0})
              if picture == 'refused' else b'<svg onload="alert(1)"></svg>' * 4)
    holder['provider'] = FakeProvider([brief(page), picture_design(), PASS], pictures=[answer])
    job = start(client, lead, page)
    assert job['state'] == 'succeeded', job
    revision = client.get(f"/api/ai/concepts/{job['result']['generation_id']}/1")
    imagery = revision['checks']['imagery']
    assert imagery['status'] == 'failed' and imagery['placeholder_views'] == ['desktop', 'mobile']
    assert ('IMAGE_SAFETY' in imagery['reason']) if picture == 'refused' else ('could not be used' in imagery['reason'])
    assert all('<image' not in svg for svg in revision['svgs'].values())
    assert len(holder['provider'].image_calls) == 1  # never retried


def test_media_and_imagery_must_agree_and_stay_bounded(ai, ledger):
    client, holder, lead, page = ai
    pages = [{'evidence_id': page, 'text': QUOTE}]
    missing = picture_design()
    missing['imagery'] = None
    assert any('needs "imagery"' in p for p in ai_mockups.build_views(missing, brief(page), pages, 'Business 0', '')[2])
    unused = design()
    unused['imagery'] = picture_design()['imagery']
    assert any('only drawn in a media node' in p for p in ai_mockups.build_views(unused, brief(page), pages, 'B', '')[2])
    two = picture_design()
    two['desktop']['root']['children'].append({'type': 'media', 'asset': 'hero', 'height': 100})
    assert any('at most one media node' in p for p in ai_mockups.build_views(two, brief(page), pages, 'B', '')[2])
    tagged = picture_design()
    tagged['imagery']['style'] = 'AI-generated look'
    assert any('imagery.style mentions' in p for p in ai_mockups.build_views(tagged, brief(page), pages, 'B', '')[2])


def test_svg_images_are_embedded_clean_png_only():
    clean = base64.b64encode(png()).decode()
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="100" height="60" viewBox="0 0 100 60">'
           '<image x="0" y="0" width="100" height="60" preserveAspectRatio="xMidYMid slice" href="{}"/></svg>')
    assert raster.validate_svg(svg.format('data:image/png;base64,' + clean).encode())
    for bad in ('https://example.com/a.png', 'file:///C:/secret.png', 'data:image/svg+xml;base64,' + clean,
                'data:image/png;base64,' + base64.b64encode(tagged_png()).decode(), 'data:image/png;base64,!!'):
        with pytest.raises(ValueError):
            raster.validate_svg(svg.format(bad).encode())
    with pytest.raises(ValueError, match='fitting'):
        raster.validate_svg(svg.format('data:image/png;base64,' + clean).replace('xMidYMid slice', 'none').encode())
    many = svg.format('data:image/png;base64,' + clean).replace('</svg>', '')
    many += ''.join(f'<image x="0" y="0" width="1" height="1" href="data:image/png;base64,{clean}"/>' for _ in range(2))
    with pytest.raises(ValueError):
        raster.validate_svg((many + '</svg>').encode())


def test_renderer_environment_carries_no_credentials(monkeypatch):
    monkeypatch.setenv('GEMINI_API_KEY', 'AQ' + '.synthetic')
    monkeypatch.setenv('SYNTHETIC_AI_KEY_FOR_TESTS', 'synthetic')
    monkeypatch.setenv('DATABASE_URL', 'sqlite:///x.db')
    environment = raster.worker_environment()
    assert set(environment) <= set(raster.WORKER_ENVIRONMENT)
    assert 'GEMINI_API_KEY' not in environment and 'DATABASE_URL' not in environment


def email(page, body=None):
    return {'body': body or ('Hello Business 0 team,\n\nYour website says: We supply commercial refrigeration and cooking '
                             'equipment. The concept below shows an equipment quote builder where kitchen operators '
                             'choose items and send one itemised request, so your sales team receives complete '
                             'requests.\n\nWould a guided quote request like this fit how your team handles enquiries?'),
            'claims': [{'text': 'We supply commercial refrigeration and cooking equipment.', 'evidence_id': page,
                        'quote': QUOTE}]}


def test_email_draft_is_grounded_refined_and_handed_to_the_composer(ai, ledger):
    from app import identity
    client, holder, lead, page = ai
    holder['provider'] = FakeProvider([brief(page), design(), PASS])
    generation = start(client, lead, page)['result']['generation_id']
    # The email stage needs a mockup revision; a first answer with a price, a closing and a link gets one correction.
    bad = email(page, 'Hello Business 0 team,\n\nOur portal costs $500. Visit example.com now!\n\nBest regards,\nAlex')
    holder['provider'] = FakeProvider([bad, email(page)])
    drafted = run(client, '/api/ai/concepts', {'stage': 'email', 'lead_id': lead, 'generation_id': generation,
                                               'parent_revision': 1})
    assert drafted['state'] == 'succeeded', drafted
    correction = holder['provider'].calls[1]['parts'][-1]['text']
    assert all(word in correction for word in ('$500', 'no closing', 'no links', 'exactly one question'))
    two = client.get(f'/api/ai/concepts/{generation}/2')
    assert two['manifest']['stage'] == 'email' and two['email']['mockup_revision'] == 1
    assert two['email']['subject'] == identity.load().subject_template.replace('{business_name}', 'Business 0')
    assert two['email']['claims'][0]['quote'] == QUOTE and two['email']['categories'] == brief(page)['email_categories']
    assert two['provenance']['capabilities'] == {'text_generation': 'gemini-4-argon'}
    # Plain-language refinement makes a new email revision for the same mockups; revision 2 is unchanged.
    refined = email(page)
    refined['body'] = refined['body'].replace('fit how your team', 'suit the way your team')
    holder['provider'] = FakeProvider([refined])
    run(client, '/api/ai/concepts', {'stage': 'email', 'lead_id': lead, 'generation_id': generation, 'parent_revision': 2,
                                     'change_request': 'Make the question softer.'})
    three = client.get(f'/api/ai/concepts/{generation}/3')
    assert 'suit the way' in three['email']['body'] and three['email']['mockup_revision'] == 1
    assert 'Make the question softer.' in holder['provider'].calls[0]['parts'][0]['text']
    assert client.get(f'/api/ai/concepts/{generation}/2')['email'] == two['email']
    # An email cannot be written from nothing, and an email revision cannot be approved as mockups.
    assert client.request('POST', '/api/ai/concepts', {'stage': 'email', 'lead_id': lead})[0] == 400
    assert client.request('POST', f'/api/ai/concepts/{generation}/3/approval',
                          {'action': 'approve', 'operator': 'Synthetic operator',
                           'manifest_sha256': three['manifest_sha256']})[0] == 400
    # Hand-off: only with the approved mockups the draft was written for.
    one = client.get(f'/api/ai/concepts/{generation}/1')
    assert client.request('POST', f'/api/ai/concepts/{generation}/1/email', {'email_revision': 3})[0] == 400
    client.post(f'/api/ai/concepts/{generation}/1/approval', {'action': 'approve', 'operator': 'Synthetic operator',
                                                              'manifest_sha256': one['manifest_sha256']})
    handed = client.post(f'/api/ai/concepts/{generation}/1/email', {'email_revision': 3})
    assert handed['draft']['subject'] == three['email']['subject'] and handed['draft']['body'] == three['email']['body']
    assert client.request('POST', f'/api/ai/concepts/{generation}/1/email', {'email_revision': '3'})[0] == 400
    # The composer turns it into a package pending review (nothing approved or sent).
    before = outbox_count(ledger)
    sender = ledger.root / 'output/mailer-inputs/sender.json'
    sender.parent.mkdir(parents=True, exist_ok=True)
    sender.write_text(json.dumps(ledger.sender))
    values = {'lead_id': lead, 'sender': 'sender.json', 'reviewer': 'Synthetic reviewer',
              'limitations': ['Synthetic capture text only.'], **handed['source'],
              'subject': handed['draft']['subject'], 'body': handed['draft']['body'],
              'mockups': {**handed['mockups'], 'ai_concept': {'generation_id': generation, 'revision': 1}}}
    made = run(client, '/api/drafts/compose', {'values': values})
    assert made['state'] == 'succeeded', made
    package = client.get(f"/api/packages/{made['result']['package_id']}")
    assert package['state'] == 'pending_review' and outbox_count(ledger) == before
    # A newer approved mockup revision makes the earlier email draft stale for hand-off.
    changed = design()
    changed['desktop']['root']['fill'] = '#fbfaf7'
    holder['provider'] = FakeProvider([changed, PASS])
    run(client, '/api/ai/concepts', {'stage': 'mockups', 'lead_id': lead, 'generation_id': generation,
                                     'parent_revision': 1, 'change_request': 'Warmer background.'})
    four = client.get(f'/api/ai/concepts/{generation}/4')
    client.post(f'/api/ai/concepts/{generation}/4/approval', {'action': 'approve', 'operator': 'Synthetic operator',
                                                              'manifest_sha256': four['manifest_sha256']})
    status, error, _ = client.request('POST', f'/api/ai/concepts/{generation}/4/email', {'email_revision': 3})
    assert status == 400 and 'ai_email_stale' in error['error']


def test_email_checks_reject_ungrounded_or_attributed_text(ai, ledger):
    client, holder, lead, page = ai
    pages = [{'evidence_id': page, 'text': QUOTE}]
    assert ai_mockups.validate_email(email(page), pages, 'Business 0') == []
    cases = {
        'copy it exactly': lambda e: e['claims'][0].update(quote='We are the leading supplier in the state.'),
        'copied exactly from body': lambda e: e['claims'][0].update(text='We supply everything.'),
        'never say how': lambda e: e.update(body=e['body'].replace('The concept below', 'The AI-generated concept below')),
        'percentages': lambda e: e.update(body=e['body'].replace('complete requests', '30% more requests')),
        'greeting': lambda e: e.update(body=e['body'].replace('Hello Business 0 team,', 'Dear sir')),
        'one question': lambda e: e.update(body=e['body'] + ' Or not?'),
        'e-mail addresses': lambda e: e.update(body=e['body'].replace('Your website', 'Write to sales@business0.com; your website')),
    }
    for expected, change in cases.items():
        candidate = copy.deepcopy(email(page))
        change(candidate)
        problems = ai_mockups.validate_email(candidate, pages, 'Business 0')
        assert any(expected in p for p in problems), (expected, problems)
    # A proposed feature that uses AI is fine in the email text.
    feature = email(page)
    feature['body'] = feature['body'].replace('The concept below shows', 'The concept below, with AI-assisted item '
                                                                           'suggestions, shows')
    assert ai_mockups.validate_email(feature, pages, 'Business 0') == []


# ---------------------------------------------------------------- the free-tier workflow (text model only)
FREE_CONFIG = {'version': 2, 'provider': 'gemini', 'tier': 'free', 'text_model': 'gemini-3.5-flash-lite',
               'thinking_level': 'medium', 'image_model': None, 'api_key_env': 'SYNTHETIC_AI_KEY_FOR_TESTS',
               'limits': {'max_images_per_run': 0, 'max_cost_usd_per_run': 0.5, 'max_cost_usd_per_day': 2.0}}
LITE = 'gemini-3.5-flash-lite'


@pytest.fixture
def free_ai(board, ledger):
    folder = ledger.root / 'config'
    folder.mkdir(exist_ok=True)
    (folder / 'ai.json').write_text(json.dumps(FREE_CONFIG))
    holder = {'configs': [], 'providers': []}

    def factory(config):
        holder['configs'].append(config)
        holder['providers'].append(holder['provider'])
        return holder['provider']
    client = board(ai_provider_factory=factory)
    lead = lead_ids(ledger)[EMAILS[0]]
    page = client.get(f'/api/leads/{lead}/evidence')['pages'][0]['id']
    return client, holder, lead, page


def test_free_tier_workflow_brief_mockups_refinement_email_and_composer(free_ai, ledger):
    client, holder, lead, page = free_ai
    status = client.get('/api/ai/status')
    assert status['tier'] == 'free' and status['text_model'] == LITE and status['image_model'] is None
    assert 'not bill' in status['cost_note']
    before = outbox_count(ledger)
    # 1. The brief.
    holder['provider'] = FakeProvider([brief(page)], served=LITE)
    first = start(client, lead, page, stage='brief')
    assert first['state'] == 'succeeded', first
    generation = first['result']['generation_id']
    # 2. Mockups from that brief. A design that asks for a picture is sent back for correction (never shown with an
    # empty panel), the corrected structured design is rendered locally, and the rendered views are reviewed once.
    holder['provider'] = FakeProvider([picture_design(), design(), PASS], served=LITE)
    second = run(client, '/api/ai/concepts', {'stage': 'mockups', 'lead_id': lead, 'generation_id': generation,
                                              'parent_revision': 1})
    assert second['state'] == 'succeeded', second
    calls = holder['provider'].calls
    assert len(calls) == 3 and holder['provider'].image_calls == []
    assert '"type":"media"' not in calls[0]['system'] and 'There is no picture node' in calls[0]['system']
    assert '"imagery": null' in calls[0]['parts'][0]['text'] and 'aspect_ratio' not in calls[0]['parts'][0]['text']
    assert 'remove every media node' in calls[1]['parts'][-1]['text']
    two = client.get(f'/api/ai/concepts/{generation}/2')
    assert two['brief'] == client.get(f'/api/ai/concepts/{generation}/1')['brief']  # the brief is reused, not redone
    assert two['checks']['problems'] == [] and two['checks']['imagery']['status'] == 'disabled'
    provenance = two['provenance']
    assert provenance['tier'] == 'free' and provenance['model_requested'] == LITE
    assert provenance['image_model_requested'] is None and provenance['models_served'] == [LITE]
    assert {c['model_requested'] for c in two['calls']} == {LITE} and len(two['calls']) == 3
    assert provenance['capabilities']['text_generation'] == LITE
    assert provenance['capabilities']['image_normalisation'] is None
    assert 'not bill' in provenance['cost_note']
    for svg in two['svgs'].values():
        assert '<image' not in svg and has_caption(attribution.svg_texts(svg))
        assert 'gemini' not in svg.lower() and 'flash' not in svg.lower()
    # 3. A plain-language refinement makes revision 3; revision 2 is unchanged.
    changed = design()
    changed['desktop']['root']['fill'] = '#fbfaf7'
    holder['provider'] = FakeProvider([changed, PASS], served=LITE)
    third = run(client, '/api/ai/concepts', {'stage': 'mockups', 'lead_id': lead, 'generation_id': generation,
                                             'parent_revision': 2, 'change_request': 'Warmer background.'})
    assert third['state'] == 'succeeded', third
    assert 'Warmer background.' in holder['provider'].calls[0]['parts'][0]['text']
    assert client.get(f'/api/ai/concepts/{generation}/2')['manifest_sha256'] == two['manifest_sha256']
    three = client.get(f'/api/ai/concepts/{generation}/3')
    client.post(f'/api/ai/concepts/{generation}/3/approval', {'action': 'approve', 'operator': 'Synthetic operator',
                                                              'manifest_sha256': three['manifest_sha256']})
    # 4. The email draft and one refinement, both for the approved mockups.
    holder['provider'] = FakeProvider([email(page)], served=LITE)
    assert run(client, '/api/ai/concepts', {'stage': 'email', 'lead_id': lead, 'generation_id': generation,
                                            'parent_revision': 3})['state'] == 'succeeded'
    refined = email(page)
    refined['body'] = refined['body'].replace('fit how your team', 'suit the way your team')
    holder['provider'] = FakeProvider([refined], served=LITE)
    assert run(client, '/api/ai/concepts', {'stage': 'email', 'lead_id': lead, 'generation_id': generation,
                                            'parent_revision': 4, 'change_request': 'Softer question.'})['state'] == 'succeeded'
    five = client.get(f'/api/ai/concepts/{generation}/5')
    assert five['email']['mockup_revision'] == 3 and five['provenance']['models_served'] == [LITE]
    # 5. Into the existing composer: a package pending review; nothing approved or sent.
    handed = client.post(f'/api/ai/concepts/{generation}/3/email', {'email_revision': 5})
    assert handed['draft']['body'] == five['email']['body']
    sender = ledger.root / 'output/mailer-inputs/sender.json'
    sender.parent.mkdir(parents=True, exist_ok=True)
    sender.write_text(json.dumps(ledger.sender))
    values = {'lead_id': lead, 'sender': 'sender.json', 'reviewer': 'Synthetic reviewer',
              'limitations': ['Synthetic capture text only.'], **handed['source'],
              'subject': handed['draft']['subject'], 'body': handed['draft']['body'],
              'mockups': {**handed['mockups'], 'ai_concept': {'generation_id': generation, 'revision': 3}}}
    made = run(client, '/api/drafts/compose', {'values': values})
    assert made['state'] == 'succeeded', made
    package = client.get(f"/api/packages/{made['result']['package_id']}")
    assert package['state'] == 'pending_review' and outbox_count(ledger) == before
    for name in ('email-preview.html', 'email-preview.txt'):
        text = (ledger.root / 'output/concepts' / made['result']['package_id'] / name).read_text(encoding='utf-8')
        assert attribution.problems(text) == [] and 'gemini' not in text.lower() and 'flash-lite' not in text.lower()
    # Every run used the configured free-tier model and no picture was ever requested.
    assert {c['text_model'] for c in holder['configs']} == {LITE} and {c['tier'] for c in holder['configs']} == {'free'}
    assert all(p.image_calls == [] for p in holder['providers'])


def test_free_tier_refusal_fails_the_run_once_and_is_recorded(free_ai, ledger):
    client, holder, lead, page = free_ai
    refusal = ai_provider.ProviderError('ai_free_tier_unavailable: Google reports that the Gemini API free tier is not '
                                        'available for the Google Cloud project behind this key (HTTP 403 '
                                        'PERMISSION_DENIED).', spend='none')
    holder['provider'] = FakeProvider([refusal, brief(page)], served=LITE)
    job = start(client, lead, page)
    assert job['state'] == 'failed' and 'ai_free_tier_unavailable' in job['error'] and job['restartable'] is False
    assert len(holder['provider'].calls) == 1  # no correction round, no retry, no other model
    record = job['result']
    loaded = ai_mockups.load_revision(ledger.root, record['generation_id'], record['revision'])
    assert loaded['manifest']['status'] == 'failed' and loaded['manifest']['cost_usd'] == 0
    assert loaded['provenance']['calls'][0]['model_requested'] == LITE
    assert 'billing' not in job['error'].lower()


def test_rate_limit_fails_the_run_without_waiting_or_retrying(free_ai, ledger):
    client, holder, lead, page = free_ai
    limited = ai_provider.ProviderError('ai_rate_limited: the free-tier rate limit (requests or tokens per minute) for '
                                        'gemini-3.5-flash-lite was reached (HTTP 429 RESOURCE_EXHAUSTED). The provider '
                                        'suggests waiting 41 s. Nothing was retried automatically.', spend='none',
                                        retry_after=41)
    holder['provider'] = FakeProvider([brief(page), limited, design()], served=LITE)
    started = time.monotonic()
    job = start(client, lead, page)
    assert job['state'] == 'failed' and 'ai_rate_limited' in job['error'] and 'waiting 41 s' in job['error']
    assert len(holder['provider'].calls) == 2 and time.monotonic() - started < 30


def test_new_mockups_reuse_the_validated_brief_of_a_failed_run(free_ai, ledger):
    client, holder, lead, page = free_ai
    broken = design()
    broken['desktop']['root']['children'][0]['children'][0]['text'] = 'Equipment\nQuote Builder'
    holder['provider'] = FakeProvider([brief(page), broken, broken], served=LITE)
    failed = start(client, lead, page)
    assert failed['state'] == 'failed' and 'ai_design_invalid' in failed['error']
    assert 'control characters' in holder['provider'].calls[2]['parts'][-1]['text']
    generation = failed['result']['generation_id']
    one = client.get(f'/api/ai/concepts/{generation}/1')
    assert one['manifest']['status'] == 'failed' and one['brief'] == brief(page)
    # New mockups start from that brief: no brief request is repeated.
    holder['provider'] = FakeProvider([design(), PASS], served=LITE)
    second = run(client, '/api/ai/concepts', {'stage': 'mockups', 'lead_id': lead, 'generation_id': generation,
                                              'parent_revision': 1})
    assert second['state'] == 'succeeded', second
    calls = holder['provider'].calls
    assert len(calls) == 2 and 'Approved design brief' in calls[0]['parts'][0]['text']
    assert client.get(f'/api/ai/concepts/{generation}/2')['brief'] == brief(page)
    # A failed run is never the base of an email draft, and the failed revision cannot be approved.
    holder['provider'] = FakeProvider([email(page)], served=LITE)
    refused = run(client, '/api/ai/concepts', {'stage': 'email', 'lead_id': lead, 'generation_id': generation,
                                               'parent_revision': 1})
    assert refused['state'] == 'failed' and 'ai_input_invalid' in refused['error'] and holder['provider'].calls == []
    assert client.request('POST', f'/api/ai/concepts/{generation}/1/approval',
                          {'action': 'approve', 'operator': 'Synthetic operator',
                           'manifest_sha256': one['manifest_sha256']})[0] == 400
    # The design instructions document the formats the renderer enforces.
    assert '"stripe":"#rrggbb"' in calls[0]['system'] and 'never contains line breaks' in calls[0]['system']


def test_negative_adjustments_and_one_decimal_amounts_are_read_as_shown(ai, ledger):
    client, holder, lead, page = ai
    pages = [{'evidence_id': page, 'text': QUOTE}]
    credited = design()
    credited['demo_data']['records'][0]['adjustments'] = [{'label': 'Trade-in credit', 'amount': -350}]
    credited['demo_data']['records'][0]['total'] = 6150

    def retext(value, old, new):
        if isinstance(value, dict):
            for key, item in value.items():
                if item == old:
                    value[key] = new
                else:
                    retext(item, old, new)
        elif isinstance(value, list):
            for item in value:
                retext(item, old, new)
    retext(credited, 'Delivery & install $350.00', 'Trade-in credit -$350.00')
    retext(credited, 'Total $6,850.00', 'Total $6,150.00')
    # A credit shown with its sign is the demo-data amount, not an unknown one.
    assert ai_mockups.build_views(credited, brief(page), pages, 'Business 0', '')[2] == []
    # A credit shown without its sign is a charge, not the credit: refused, with the signed form to use.
    retext(credited, 'Trade-in credit -$350.00', 'Trade-in credit $350.00')
    problems = ai_mockups.build_views(credited, brief(page), pages, 'Business 0', '')[2]
    assert any('$350.00 has the wrong sign' in p and 'show it as -$350.00' in p for p in problems)
    retext(credited, 'Trade-in credit $350.00', 'Trade-in credit −$350.00')  # a typographic minus is a minus
    assert ai_mockups.build_views(credited, brief(page), pages, 'Business 0', '')[2] == []
    # One decimal is read as written ("$6,150.5" is 6150.50, not in demo data, never 6150) and asked for in two.
    retext(credited, 'Total $6,150.00', 'Total $6,150.5')
    problems = ai_mockups.build_views(credited, brief(page), pages, 'Business 0', '')[2]
    assert any('$6,150.5 is not in demo_data' in p for p in problems)
    assert any('write $6,150.5 with two decimals' in p for p in problems)
    # Whole-dollar and two-decimal amounts are not mixed.
    retext(credited, 'Total $6,150.5', 'Total $6,150')
    assert any('one currency format' in p
               for p in ai_mockups.build_views(credited, brief(page), pages, 'Business 0', '')[2])
    # An amount that is not in the records is still refused.
    retext(credited, 'Total $6,150', 'Total $6,190.00')
    assert any('$6,190.00 is not in demo_data' in p
               for p in ai_mockups.build_views(credited, brief(page), pages, 'Business 0', '')[2])


def test_amounts_inside_verified_website_quotations_are_facts_not_demo_amounts(ai, ledger):
    client, holder, lead, page = ai
    pages = [{'evidence_id': page, 'text': QUOTE + ' WE OFFER UP TO A $30 SHIPPING CREDIT!'}]
    quoted = design()
    quoted['desktop']['root']['children'].append({'type': 'text', 'text': 'WE OFFER UP TO A $30 SHIPPING CREDIT!',
                                                  'size': 14, 'color': '#13315c', 'provenance': 'observed'})
    assert ai_mockups.build_views(quoted, brief(page), pages, 'Business 0', '')[2] == []
    # The same words as product copy (not a verified quotation) still need their amount in the demo data.
    quoted['desktop']['root']['children'][-1]['provenance'] = 'proposed'
    assert any('$30 is not in demo_data' in p for p in ai_mockups.build_views(quoted, brief(page), pages, 'B', '')[2])
