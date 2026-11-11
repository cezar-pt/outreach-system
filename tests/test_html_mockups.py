"""HTML/CSS mockups (config mockup_renderer "html") with a stand-in provider and a stand-in isolated renderer.

No network, no Docker and no credentials: FakeRenderer answers like capture-runtime/render_worker.py (PNG screenshots
plus DOM metrics) from the sanitised markup it receives, so the checks, the bounded correction, the presentation
pictures, approval and the composer hand-off run end to end.
"""
import base64
import copy
import json
import re

import pytest

from app import ai_html, ai_mockups, ai_provider, attribution, mockup_render as mr, raster
from test_ai_mockups import FakeProvider, brief, email, outbox_count, png
from test_dashboard_workflow import board, lead_ids, run  # noqa: F401 - fixture
from test_mailer import EMAILS, ledger  # noqa: F401 - fixture

LITE = 'gemini-3.5-flash-lite'
CONFIG = {'version': 2, 'provider': 'gemini', 'tier': 'free', 'text_model': LITE, 'thinking_level': 'medium',
          'image_model': None, 'api_key_env': 'SYNTHETIC_AI_KEY_FOR_TESTS', 'mockup_renderer': 'html'}

STYLE = ('<style>*{box-sizing:border-box}body{margin:0;font-family:"Inter",sans-serif;color:#1f2933;background:#fff}'
         '.badge{font-size:12px}button{font-size:16px;padding:12px 18px}h1{font-size:32px}</style>')
DESKTOP = ('<!doctype html><html lang="en"><head><meta charset="utf-8">' + STYLE + '</head><body>'
           '<header><b>Equipment Quote Builder</b><span class="badge">Proposed concept</span></header>'
           '<h1>Quote Q-2041</h1><p>Reach-in refrigerator, 2-door</p><p>$4,200.00</p>'
           '<p>Countertop griddle, 36 in</p><p>$2,300.00</p><p>Subtotal $6,500.00</p><p>Delivery &amp; install $350.00</p>'
           '<p class="key">Total $6,850.00</p><button type="button">Send request</button></body></html>')
MOBILE = ('<!doctype html><html lang="en"><head><meta charset="utf-8">' + STYLE + '</head><body style="padding:56px 16px 30px">'
          '<b>Equipment Quote Builder</b><h1>Quote Q-2041</h1><p>Total $6,850.00</p>'
          '<button type="button">Send request</button></body></html>')


def html_design(desktop=DESKTOP, mobile=MOBILE):
    return {'concept': {'desktop_audience': 'customer', 'mobile_audience': 'customer', 'main_action': 'Send request',
                        'fonts': ['Inter']},
            'demo_data': {'currency': 'USD', 'records': [{
                'id': 'Q-2041', 'kind': 'quote request', 'fields': {'Customer': 'Riverside Diner'},
                'line_items': [{'description': 'Reach-in refrigerator, 2-door', 'quantity': 1, 'unit_price': 4200, 'amount': 4200},
                               {'description': 'Countertop griddle, 36 in', 'quantity': 2, 'unit_price': 1150, 'amount': 2300}],
                'subtotal': 6500, 'adjustments': [{'label': 'Delivery & install', 'amount': 350}], 'total': 6850}]},
            'desktop_html': desktop, 'mobile_html': mobile,
            'alt': {'desktop': 'Proposed Equipment Quote Builder, quote Q-2041 on desktop (demo data)',
                    'mobile': 'Proposed Equipment Quote Builder, quote Q-2041 on a phone (demo data)'},
            'notes': 'Items beside a running summary; the send action is always visible.'}


class FakeRenderer:
    """Stands in for the isolated container. Metrics follow simple, documented markers in the sanitised markup:
    'font-size:10px' produces 10 px text, <h1> 34 px text, class="key" 32 px text, buttons 28 px on the desktop
    (16 px on the phone), 'data-fake-overflow' content taller than the screen, a missing doctype quirks mode, and every
    <img src> must be one of the files the host listed (else it is blocked)."""

    def __init__(self, available=True):
        self.available, self.batches = available, []

    def status(self):
        return {'available': self.available, 'engine': 'stand-in'} if self.available else \
            {'available': False, 'reason': 'Docker is not running (stand-in).'}

    def render(self, jobs, files=None):
        if not self.available:
            raise mr.RenderUnavailable('The isolated mockup renderer is unavailable (stand-in).')
        jobs = [{**job, 'shared': files or {}} for job in jobs]
        self.batches.append(jobs)
        out = []
        for job in jobs:
            w, h, dsf = job['width'], job['height'], job['dsf']
            entry = {'name': job['name'], 'blocked': [], 'served': [],
                     'png': base64.b64encode(png(max(1, round(w * dsf / 8)), max(1, round(h * dsf / 8)))).decode()}
            if job.get('metrics'):
                entry['metrics'] = self.metrics(job, entry)
            out.append(entry)
        return out

    @staticmethod
    def metrics(job, entry):
        html, w, h = job['html'], job['width'], job['height']
        body = re.sub(r'<head>.*?</head>', '', html, flags=re.S)
        lines = [re.sub(r'\s+', ' ', t).strip() for t in re.split(r'<[^>]+>', body)]
        lines = [t.replace('&amp;', '&') for t in lines if t and not t.startswith('<!')]
        sizes = {}
        for tag, attrs, text in re.findall(r'<(\w+)([^>]*)>([^<]+)', body):
            text = re.sub(r'\s+', ' ', text).strip().replace('&amp;', '&')
            if tag == 'h1' or 'class="key"' in attrs:
                sizes[text] = 34 if tag == 'h1' else 32
        small = 'font-size:10px' in html
        actions = re.findall(r'<button[^>]*>([^<]+)</button>', html)
        lines = [t for t in lines if t not in actions]
        # Content is laid out top to bottom over the usable screen (like a real design that fills it), so the
        # empty-space rules see realistic gaps; 'data-fake-sparse' leaves the lower half empty.
        top, count = 60, len(lines) + len(actions)
        step = (h - top - 40) / max(count, 1) / (2 if 'data-fake-sparse' in html else 1)
        at = lambda i, height=20: [16, round(top + step * i), 300, round(top + step * i) + max(height, round(step) - 60)]
        texts = [{'txt': t, 'fontSize': 10 if small and i == 0 else sizes.get(t, 16), 'weight': '400',
                  'family': '"Inter", sans-serif',
                  'color': 'rgb(0,0,0)', 'rect': at(i), 'visible': True} for i, t in enumerate(lines)]
        hidden = re.findall(r'<p data-fake-hidden>([^<]+)</p>', html)
        for t in hidden:  # clipped by its container: in the page text, never visible
            for item in texts:
                if item['txt'] == t:
                    item['visible'] = False
        images = []
        for src in re.findall(r'<img[^>]*\ssrc="([^"]+)"', html):
            loaded = src in (job.get('shared') or {})
            if not loaded:
                entry['blocked'].append('http://render.invalid' + src)
            images.append({'src': src, 'loaded': loaded, 'natural': [16, 9], 'rect': [0, 0, 160, 90], 'objectFit': 'cover'})
        overflow = 'data-fake-overflow' in html
        return {'vw': w, 'vh': h, 'compatMode': 'CSS1Compat' if html.lstrip().lower().startswith('<!doctype html>')
                else 'BackCompat', 'scrollWidth': w, 'scrollHeight': h + 200 if overflow else h, 'texts': texts,
                'outside': [], 'scrollers': [], 'spreaders': [],
                'hiddenByAncestor': [{'txt': t, 'by': 'div.card'} for t in hidden],
                'buttons': [{'txt': t, 'tag': 'button', 'fontSize': 28 if w >= 1000 else 16,
                             'rect': at(len(lines) + j, 44), 'visible': True}
                            for j, t in enumerate(actions)],
                'blocks': [i['rect'] for i in images],
                'images': images, 'fonts': ['Inter 400 normal loaded'], 'families': ['"Inter", sans-serif'],
                'text': '\n'.join(lines + actions)}


@pytest.fixture
def html_ai(board, ledger):
    folder = ledger.root / 'config'
    folder.mkdir(exist_ok=True)
    (folder / 'ai.json').write_text(json.dumps(CONFIG))
    holder = {'renderer': FakeRenderer()}

    def factory(config):
        assert config['mockup_renderer'] == 'html' and config['tier'] == 'free'
        return holder['provider']

    class Switch:  # the dashboard keeps one renderer object; tests swap the stand-in behind it
        def status(self):
            return holder['renderer'].status()

        def render(self, jobs, files=None):
            return holder['renderer'].render(jobs, files)

        image = 'stand-in'
    client = board(ai_provider_factory=factory, ai_renderer=Switch())
    lead = lead_ids(ledger)[EMAILS[0]]
    page = client.get(f'/api/leads/{lead}/evidence')['pages'][0]['id']
    return client, holder, lead, page


def brief_revision(client, holder, lead, page):
    holder['provider'] = FakeProvider([brief(page)], served=LITE)
    job = run(client, '/api/ai/concepts', {'stage': 'brief', 'lead_id': lead, 'evidence_ids': [page],
                                           'solution': 'A guided quote request for their equipment ranges.'})
    assert job['state'] == 'succeeded', job
    return job['result']['generation_id']


def mockups(client, generation, lead, parent=1, **extra):
    return run(client, '/api/ai/concepts', {'stage': 'mockups', 'lead_id': lead, 'generation_id': generation,
                                            'parent_revision': parent, **extra})


# ---------------------------------------------------------------- the workflow end to end
def test_html_workflow_renders_presents_approves_and_hands_to_the_composer(html_ai, ledger):
    client, holder, lead, page = html_ai
    before = outbox_count(ledger)
    status = client.get('/api/ai/status')
    assert status['renderer'] == {'mode': 'html', 'available': True, 'engine': 'stand-in'}
    generation = brief_revision(client, holder, lead, page)
    holder['provider'] = FakeProvider([html_design()], served=LITE)
    job = mockups(client, generation, lead)
    assert job['state'] == 'succeeded' and job['result']['status'] == 'complete', (job.get('error'), job.get('log'))
    calls = holder['provider'].calls
    assert len(calls) == 1  # no correction needed, no visual-review call
    text = calls[0]['parts'][-1]['text']
    assert 'you have NOT visited it' in text and '<evidence id="' + page in text and 'Proposed concept' in text
    two = client.get(f'/api/ai/concepts/{generation}/2')
    assert two['checks']['problems'] == [] and two['checks']['renderer'] == 'html'
    assert 'operator' in two['checks']['judgement'] and two['design']['concept']['main_action'] == 'Send request'
    assert set(two['images']) >= {'showcase', 'detail-mobile', 'screen-desktop', 'screen-mobile', 'preview-email-640',
                                  'preview-email-340', 'preview-detail-340', 'desktop', 'mobile'}
    assert two['provenance']['capabilities']['html_rendering'].startswith('isolated container')
    assert two['request']['renderer'] == 'html' and two['brief'] == client.get(f'/api/ai/concepts/{generation}/1')['brief']
    for svg in two['svgs'].values():  # email wrappers pass the existing allowlist and carry no attribution
        raster.validate_svg(svg.encode())
        assert not any(attribution.problems(t) for t in attribution.svg_texts(svg)) and 'gemini' not in svg.lower()
    status_code, data, headers = client.request('GET', f'/api/ai/concepts/{generation}/2/images/showcase.png')
    assert status_code == 200 and raster.png_dimensions(data)
    assert client.request('GET', f'/api/ai/concepts/{generation}/2/images/design.png')[0] == 404
    # Rendering happened in two isolated batches (views, then presentation); the markup the renderer saw was sanitised
    # and carries the strict content-security policy and the bundled fonts.
    views, presentation, composite, previews = holder['renderer'].batches
    assert {j['name'] for j in views} == {'desktop', 'desktop-1x', 'mobile', 'mobile-1x'}
    assert all('Content-Security-Policy' in j['html'] and "font-family:'Inter'" in j['html'] for j in views)
    assert {j['name'] for j in presentation} >= {'showcase', 'detail-mobile', 'preview-detail-340'}
    assert {j['name'] for j in composite} == {'email-desktop-20', 'email-desktop-15', 'email-desktop-10',
                                              'email-mobile-20', 'email-mobile-15', 'email-mobile-10'}
    assert not any('/shots/desktop.png' in j['html'] for j in composite if j['name'].startswith('email-desktop'))
    assert {j['name'] for j in previews} == {'preview-email-640', 'preview-email-340'}
    # Approval (operator visual judgement) and the existing email/composer path.
    client.post(f'/api/ai/concepts/{generation}/2/approval', {'action': 'approve', 'operator': 'Synthetic operator',
                                                              'manifest_sha256': two['manifest_sha256']})
    holder['provider'] = FakeProvider([email(page)], served=LITE)
    assert run(client, '/api/ai/concepts', {'stage': 'email', 'lead_id': lead, 'generation_id': generation,
                                            'parent_revision': 2})['state'] == 'succeeded'
    handed = client.post(f'/api/ai/concepts/{generation}/2/email', {'email_revision': 3})
    assert handed['mockups']['layout'] == 'pair' and handed['mockups']['desktop']['alt'].endswith('(demo data)')
    sender = ledger.root / 'output/mailer-inputs/sender.json'
    sender.parent.mkdir(parents=True, exist_ok=True)
    sender.write_text(json.dumps(ledger.sender))
    values = {'lead_id': lead, 'sender': 'sender.json', 'reviewer': 'Synthetic reviewer',
              'limitations': ['Synthetic capture text only.'], **handed['source'],
              'subject': handed['draft']['subject'], 'body': handed['draft']['body'],
              'mockups': {**handed['mockups'], 'ai_concept': {'generation_id': generation, 'revision': 2}}}
    made = run(client, '/api/drafts/compose', {'values': values})
    assert made['state'] == 'succeeded', made
    package = client.get(f"/api/packages/{made['result']['package_id']}")
    assert package['state'] == 'pending_review' and outbox_count(ledger) == before
    preview = (ledger.root / 'output/concepts' / made['result']['package_id'] / 'email-preview.html').read_text(encoding='utf-8')
    assert attribution.problems(preview) == [] and 'gemini' not in preview.lower()


def test_failed_layout_checks_get_one_correction_with_the_rendered_screenshots(html_ai, ledger):
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    broken = html_design(DESKTOP.replace('.badge{font-size:12px}', '.badge{font-size:10px}'),
                         MOBILE.replace('<body ', '<body data-fake-overflow '))
    holder['provider'] = FakeProvider([broken, html_design()], served=LITE)
    job = mockups(client, generation, lead)
    assert job['result']['status'] == 'complete', job
    first, second = holder['provider'].calls
    correction = second['parts'][-1]['text']
    assert 'actual renders' in correction and '10 px' in correction and '1044 px tall' in correction
    assert sum(1 for p in second['parts'] if 'png' in p) == sum(1 for p in first['parts'] if 'png' in p) + 2
    two = client.get(f'/api/ai/concepts/{generation}/2')
    assert two['checks']['correction']['chosen'] == 'correction' and two['checks']['correction']['requests'] == 2
    assert [c['purpose'] for c in two['calls']] == ['interface design', 'interface design (correction)']


def test_remaining_problems_keep_the_draft_for_attention_and_block_approval(html_ai, ledger):
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    broken = html_design(DESKTOP.replace('Proposed concept', 'Concept'))
    holder['provider'] = FakeProvider([broken, broken], served=LITE)
    job = mockups(client, generation, lead)
    assert job['state'] == 'succeeded' and job['result']['status'] == 'needs_attention', job
    two = client.get(f'/api/ai/concepts/{generation}/2')
    assert two['manifest']['status'] == 'needs_attention' and 'Proposed concept' in two['manifest']['error']
    assert 'showcase' in two['images']  # what it rendered is kept for review, never swapped for a template
    status, refused, _ = client.request('POST', f'/api/ai/concepts/{generation}/2/approval',
                                        {'action': 'approve', 'operator': 'Synthetic operator',
                                         'manifest_sha256': two['manifest_sha256']})
    assert status == 400
    # A plain-language change request starts from that revision's brief and design.
    holder['provider'] = FakeProvider([html_design()], served=LITE)
    fixed = mockups(client, generation, lead, parent=2, change_request='Show the Proposed concept mark once.')
    assert fixed['result']['status'] == 'complete'
    assert 'Previous design' in holder['provider'].calls[0]['parts'][-1]['text']


def test_unsafe_markup_is_removed_and_attribution_or_unknown_amounts_fail(html_ai, ledger):
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    unsafe = DESKTOP.replace('</header>', '</header><script>fetch("https://x.example")</script>'
                             '<img src="https://tracker.example/p.png" onerror="alert(1)">'
                             '<p onclick="steal()">Designed with Gemini</p><p>Rush fee $99.00</p>'
                             '<style>@import url(https://fonts.example/x.css);</style>')
    holder['provider'] = FakeProvider([html_design(unsafe), html_design(unsafe)], served=LITE)
    job = mockups(client, generation, lead)
    assert job['result']['status'] == 'needs_attention'
    views = holder['renderer'].batches[0]
    for job_ in views:
        assert '<script' not in job_['html'] and 'onerror' not in job_['html'] and 'onclick' not in job_['html']
        assert 'tracker.example' not in job_['html'] and '@import' not in job_['html']
    checks = client.get(f'/api/ai/concepts/{generation}/2')['checks']
    assert any('Gemini' in p for p in checks['problems']) and any('$99.00' in p for p in checks['problems'])
    assert any(r['kind'] == 'element' for r in checks['sanitiser']['desktop'])


def test_renderer_outage_keeps_the_design_and_render_again_needs_no_model_request(html_ai, ledger):
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    holder['renderer'] = FakeRenderer(available=False)
    assert client.get('/api/ai/status')['renderer']['available'] in (False, True)  # cached status may lag 30 s
    holder['provider'] = FakeProvider([html_design()], served=LITE)
    job = mockups(client, generation, lead)
    assert job['state'] == 'failed' and 'no new model request' in job['error'], job
    two = client.get(f'/api/ai/concepts/{generation}/2')
    assert two['manifest']['status'] == 'needs_attention' and two['images'] == [] and two['design'] is not None
    holder['renderer'] = FakeRenderer()
    holder['provider'] = FakeProvider([], served=LITE)
    again = run(client, '/api/ai/concepts', {'stage': 'render', 'lead_id': lead, 'generation_id': generation,
                                             'parent_revision': 2})
    assert again['state'] == 'succeeded' and again['result']['status'] == 'complete', again
    assert holder['provider'].calls == []
    three = client.get(f'/api/ai/concepts/{generation}/3')
    assert three['calls'] == [] and three['checks']['correction']['requests'] == 0 and 'showcase' in three['images']


@pytest.mark.parametrize('error', [
    ai_provider.ProviderError('ai_rate_limited: the free-tier quota for this model is used up (HTTP 429 '
                              'RESOURCE_EXHAUSTED). Nothing was retried automatically.', spend='none'),
    ai_provider.ProviderError('ai_timeout: the provider did not answer within the request timeout.')])
def test_provider_errors_and_quota_fail_once_without_retry(html_ai, ledger, error):
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    holder['provider'] = FakeProvider([error, html_design()], served=LITE)
    job = mockups(client, generation, lead)
    assert job['state'] == 'failed' and job['result']['status'] == 'failed'
    assert len(holder['provider'].calls) == 1 and holder['renderer'].batches == []
    assert str(error).split(':')[0] in client.get(f'/api/ai/concepts/{generation}/2')['manifest']['error']


def test_duplicate_submission_is_refused_and_cancellation_is_recorded(html_ai, ledger):
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    holder['provider'] = FakeProvider(['wait'], served=LITE)
    status, job, _ = client.request('POST', '/api/ai/concepts', {'stage': 'mockups', 'lead_id': lead,
                                                                 'generation_id': generation, 'parent_revision': 1})
    assert status == 202
    holder['provider'].waiting.wait(10)
    status, refused, _ = client.request('POST', '/api/ai/concepts', {'stage': 'mockups', 'lead_id': lead,
                                                                     'generation_id': generation, 'parent_revision': 1})
    assert status == 409 and 'already_active' in refused['error']
    client.post(f"/api/jobs/{job['id']}/cancel", {})
    final = client.dashboard.runner.wait(job['id'], 30)
    assert final['state'] == 'cancelled'
    listing = client.get(f'/api/ai/concepts?lead_id={lead}')['concepts'][0]['revisions']
    assert [r['status'] for r in listing] == ['complete', 'cancelled']
    # Starting again is an explicit new run (never an automatic retry of a paid request).
    holder['provider'] = FakeProvider([html_design()], served=LITE)
    assert mockups(client, generation, lead)['result']['status'] == 'complete'


def test_supplied_pictures_are_reencoded_listed_and_served_only_to_the_renderer(html_ai, ledger):
    client, holder, lead, page = html_ai
    status, bad, _ = client.request('PUT', '/api/ai/assets?label=x&source=y', raw=b'not a picture')
    assert status == 400
    status, asset, _ = client.request('PUT', '/api/ai/assets?label=Showroom%20counter&source=Operator%20photo%2C%20private',
                                      raw=png(320, 180))
    assert status == 200 and asset['private_review_only'] is True and asset['width'] == 320
    assert client.get('/api/ai/assets')['assets'][0]['asset_id'] == asset['asset_id']
    path = f"/assets/{asset['asset_id']}.png"
    generation = brief_revision(client, holder, lead, page)
    with_picture = html_design(DESKTOP.replace('<h1>', f'<img src="{path}" alt="Counter" style="object-fit:cover"><h1>'))
    holder['provider'] = FakeProvider([with_picture], served=LITE)
    job = mockups(client, generation, lead, asset_ids=[asset['asset_id']])
    assert job['result']['status'] == 'complete', job
    assert path in holder['renderer'].batches[0][0]['shared']
    assert path in holder['provider'].calls[0]['parts'][-1]['text']
    two = client.get(f'/api/ai/concepts/{generation}/2')
    assert two['request']['asset_ids'] == [asset['asset_id']]
    assert client.request('GET', f"/api/ai/assets/{asset['asset_id']}/preview.png")[0] == 200
    # A picture marked private review only keeps the mockups out of the email composer.
    status, refused, _ = client.request('POST', f'/api/ai/concepts/{generation}/2/approval',
                                        {'action': 'approve', 'operator': 'Synthetic operator',
                                         'manifest_sha256': two['manifest_sha256']})
    assert status == 400 and 'private review only' in refused['error']


def test_operator_brief_creates_a_revision_without_a_model_request(html_ai, ledger):
    client, holder, lead, page = html_ai
    holder['provider'] = FakeProvider([], served=LITE)
    bad = brief(page)
    bad['observed_facts'][0]['quote'] = 'a sentence that is not on the page'
    status, refused, _ = client.request('POST', '/api/ai/briefs', {'lead_id': lead, 'evidence_ids': [page], 'brief': bad,
                                                                   'solution': 'Quote requests.', 'operator': 'Op'})
    assert status == 400 and 'not' in refused['error'].lower()
    made = client.post('/api/ai/briefs', {'lead_id': lead, 'evidence_ids': [page], 'brief': brief(page),
                                          'solution': 'Quote requests.', 'operator': 'Op'})
    one = client.get(f"/api/ai/concepts/{made['generation_id']}/1")
    assert one['manifest']['stage'] == 'brief' and one['request']['source'] == 'operator' and one['calls'] == []
    edited = brief(page)
    edited['summary'] = 'A quote builder for kitchen operators, reviewed by the sales team before sending.'
    again = client.post(f"/api/ai/concepts/{made['generation_id']}/1/brief", {'brief': edited, 'operator': 'Op'})
    assert again['revision'] == 2 and holder['provider'].calls == []
    assert client.get(f"/api/ai/concepts/{made['generation_id']}/2")['brief']['summary'] == edited['summary']


def test_recorded_responses_replay_without_a_live_request(html_ai, ledger):
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    holder['provider'] = FakeProvider([html_design()], served=LITE)
    mockups(client, generation, lead)
    record = ai_mockups.load_revision(ledger.root, generation, 2)
    replay = ai_provider.RecordedProvider(ai_provider.load_config(ledger.root),
                                          ai_provider.recorded_responses(record['provenance']['calls']), 'test')
    holder['provider'] = replay
    job = mockups(client, generation, lead)
    three = client.get(f'/api/ai/concepts/{generation}/3')
    assert job['result']['status'] == 'complete' and three['provenance']['provider'] == 'gemini-recorded'
    assert three['provenance']['models_served'] == [f'recorded:{LITE}'] and three['provenance']['cost_usd'] == 0


# ---------------------------------------------------------------- units
def test_sanitiser_and_generic_finishing():
    raw = ('<doctype html><html><head><style>body{height:844px;overflow:hidden} .list{overflow-y:auto}'
           '.x{background:url(https://e.example/a.png)}</style></head><body onload="x()"><script>1</script>'
           '<img src="/assets/ok.png" alt="a"><img src="/assets/other.png"><img src="/assets/ok.png" onerror="y">'
           '<a href="https://evil.example">k</a><svg><use href="#i"/></svg></body></html>')
    finished, changes = mr.finish(raw)
    assert finished.startswith('<!doctype html>') and 'overflow-y:visible' in finished
    assert any('standards mode' in c for c in changes) and any('page clipping' in c for c in changes)
    clean, removed = mr.sanitize(finished, {'/assets/ok.png'})
    assert '<script' not in clean and 'onload' not in clean and 'onerror' not in clean and 'evil.example' not in clean
    assert clean.count('<img') == 1 and 'src="/assets/ok.png"' in clean and 'href="#i"' in clean
    assert 'e.example' not in clean and "default-src 'none'" in clean
    assert {r['kind'] for r in removed} >= {'element', 'event-attribute', 'reference-attribute', 'css-url'}


def test_layout_check_reports_hidden_content_safe_areas_sizes_and_blocked_files():
    metrics = {'compatMode': 'CSS1Compat', 'scrollWidth': 390, 'scrollHeight': 844,
               'texts': [{'txt': 'Brand', 'fontSize': 16, 'rect': [16, 20, 200, 40]},
                         {'txt': 'Fine print', 'fontSize': 11, 'rect': [16, 830, 200, 842]}],
               'outside': [], 'hiddenByAncestor': [{'txt': 'Note', 'by': 'div.card'}],
               'scrollers': [{'tag': 'div', 'cls': 'list', 'overflow': 'visible/auto', 'hides': True,
                              'scroll': [358, 900], 'client': [358, 600]}],
               'buttons': [{'txt': 'Send', 'tag': 'button', 'fontSize': 14, 'rect': [16, 790, 374, 836]}],
               'images': [{'src': '/assets/a.png', 'loaded': True, 'natural': [16, 9], 'rect': [0, 0, 100, 100],
                           'objectFit': 'fill'}], 'fonts': [], 'families': ['"Comic Neue", sans-serif']}
    problems, warnings, facts = mr.layout_check('mobile', metrics, ['http://render.invalid/x.png'])
    text = ' '.join(problems)
    for needle in ('hides part of its content', 'cut off by its container', '11 px', 'use at least 16 px',
                   'outside the usable screen area', 'reserved for the phone camera', 'home indicator', 'blocked',
                   'distorted'):
        assert needle in text, needle
    assert any('Comic Neue' in w for w in warnings) and facts['smallest_text_px'] == 11
    assert any('empty band of 690 px' in v for v in facts['visual'])  # image ends at 100, the button starts at 790
    assert not any('empty band' in p for p in problems)  # spacing is a visual note, not a blocker


def test_email_wrapper_is_an_allowlisted_svg_and_structure_is_checked():
    svg = mr.svg_wrapper(png(400, 225), 688, 'Equipment Quote Builder')
    tree, (width, height) = raster.validate_svg(svg.encode())
    assert (width, height) == (688, 387 + 22)
    assert ai_html.structure_problems({'desktop_html': '<p>x</p>'})
    good = html_design()
    assert ai_html.structure_problems(good) == []
    worse = copy.deepcopy(good)
    worse['alt']['mobile'] = 'A phone'
    worse['demo_data']['records'][0]['total'] = 1
    problems = ai_html.structure_problems(worse)
    assert any('alt' in p for p in problems) and any('total must equal' in p for p in problems)
