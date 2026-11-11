"""Regression tests for the HTML mockup checks and the operational safeguards around them.

Covered: per-screen required content and actions measured on VISIBLE rendered text; clipping (text and controls
versus a harmless picture frame or baseline gap); empty space measured on visible content; the layout-only finishing
pass (no model request, recorded, kept only when it helps); the validator-version gate on approval; reference-only
versus embedded pictures; picture listing beyond 12, search, explicit limits and per-business association; the live
request cap; full PNG validation of preview pictures; reported (never silent) omission of unusable evidence
screenshots; CLI exit statuses. No network, Docker or credentials (stand-in renderer and provider).
"""
import copy
import json
import zlib

import pytest

from app import ai_html, ai_mockups, mockup_render as mr, raster
from test_ai_mockups import FakeProvider, brief, png
from test_dashboard_workflow import board, lead_ids, run  # noqa: F401 - fixture
from test_html_mockups import (DESKTOP, LITE, MOBILE, FakeRenderer, brief_revision, html_ai, html_design,  # noqa: F401
                               mockups)
from test_mailer import EMAILS, ledger  # noqa: F401 - fixture

PAGES = [{'evidence_id': 'e1', 'text': 'Observed fixture text.', 'url': 'https://example.com/'}]
REQUIRED = {'desktop': [{'label': 'quote total', 'kind': 'content', 'any_of': ['$6,850.00']},
                        {'label': 'send the request', 'kind': 'action', 'any_of': ['Send request']}],
            'mobile': [{'label': 'quote ID', 'kind': 'content', 'any_of': ['Q-2041']},
                       {'label': 'send the request', 'kind': 'action', 'any_of': ['Send request']}]}


def with_requirements(page='e1', requirements=REQUIRED):
    value = brief(page)
    value['requirements'] = copy.deepcopy(requirements)
    return value


def evaluate(design, value=None, renderer=None):
    return ai_html.evaluate(renderer or FakeRenderer(), design, value or with_requirements(), PAGES,
                            'https://example.com', {})


# ---------------------------------------------------------------- required content per screen
def test_required_content_and_actions_pass_when_visible():
    result = evaluate(html_design())
    assert result['problems'] == [], result['problems']
    assert all(item['ok'] for view in result['requirements'].values() for item in view)
    assert result['requirements']['desktop'][0]['source'] == 'brief.product.name'


def test_a_missing_required_item_on_one_screen_is_reported_for_that_screen():
    mobile = MOBILE.replace('<h1>Quote Q-2041</h1>', '<h1>Your quote</h1>')
    result = evaluate(html_design(mobile=mobile))
    assert 'mobile: the required content "quote ID" ("Q-2041") is missing' in result['content_problems']
    assert not any(p.startswith('desktop: the required') for p in result['content_problems'])
    assert result['layout_problems'] == []


def test_hidden_or_clipped_text_does_not_count_as_present():
    mobile = MOBILE.replace('<h1>Quote Q-2041</h1>', '<p data-fake-hidden>Q-2041</p>')
    result = evaluate(html_design(mobile=mobile))
    assert any('"quote ID"' in p and 'hidden, clipped or off-screen' in p for p in result['content_problems'])
    assert any('cut off by its container' in p for p in result['layout_problems'])


def test_a_required_action_must_be_a_visible_control_not_just_text():
    mobile = MOBILE.replace('<button type="button">Send request</button>', '<p>Send request</p>')
    result = evaluate(html_design(mobile=mobile))
    assert any('required action "send the request"' in p and 'not a visible control' in p
               for p in result['content_problems'])


def test_the_design_cannot_redefine_the_requirements():
    """Requirements come from the brief only: a design that renames or drops a required item fails, whatever its own
    concept.main_action or demo_data say."""
    design = html_design(DESKTOP.replace('Send request', 'Contact us'), MOBILE.replace('Send request', 'Contact us'))
    design['concept']['main_action'] = 'Contact us'
    result = evaluate(design)
    assert sum('"send the request"' in p for p in result['content_problems']) == 2


def test_the_product_name_is_required_on_both_screens_even_without_brief_requirements():
    result = evaluate(html_design(mobile=MOBILE.replace('<b>Equipment Quote Builder</b>', '')), brief('e1'))
    assert result['content_problems'] == ['mobile: the required content "product name" ("Equipment Quote Builder") '
                                          'is missing']


def test_brief_requirements_are_validated():
    assert ai_html.requirement_problems_in_brief(REQUIRED) == []
    bad = {'desktop': [{'label': 'x', 'kind': 'decoration', 'any_of': ['a']}], 'tablet': []}
    assert ai_html.requirement_problems_in_brief(bad)
    assert ai_html.requirement_problems_in_brief({'mobile': [{'label': 'x', 'kind': 'content', 'any_of': []}]})
    pages = [{'evidence_id': 'e1', 'text': brief_text()}]
    assert not any('requirements' in p for p in ai_mockups.validate_brief(with_requirements(), pages))
    broken = with_requirements()
    broken['requirements']['mobile'][0]['any_of'] = ['made with Gemini']
    assert any('requirements.mobile[0] mentions' in p for p in ai_mockups.validate_brief(broken, pages))


def brief_text():
    value = brief('e1')
    return ' '.join(f['quote'] for f in value['observed_facts']) + ' ' + ' '.join(c['quote'] for c in
                                                                                 value['email_categories'])


def test_the_design_prompt_lists_the_required_items():
    value = with_requirements()
    block = ai_html.required_block(value)
    assert '- mobile: quote ID (content): show "Q-2041" as visible text' in block
    assert '- desktop: send the request (action): show "Send request" as a visible button' in block


# ---------------------------------------------------------------- clipping and empty space (units)
def base_metrics(**extra):
    texts = [{'txt': f'Line {i}', 'fontSize': 16, 'rect': [16, 60 + 90 * i, 300, 120 + 90 * i], 'visible': True}
             for i in range(8)]
    metrics = {'compatMode': 'CSS1Compat', 'scrollWidth': 390, 'scrollHeight': 844, 'texts': texts, 'outside': [],
               'hiddenByAncestor': [], 'scrollers': [], 'buttons': [], 'images': [], 'blocks': [], 'spreaders': [],
               'fonts': [], 'families': []}
    metrics.update(extra)
    return metrics


def scroller(overflowing, hidden=4, selector='body > :nth-child(2)'):
    return {'tag': 'div', 'cls': 'frame', 'overflow': 'hidden/hidden', 'hides': True, 'scroll': [300, 200 + hidden],
            'client': [300, 200], 'overflowing': overflowing, 'selector': selector}


def test_a_container_that_cuts_off_text_or_a_control_always_fails():
    for cut in ([{'tag': 'span', 'text': True, 'by': 2}], [{'tag': 'button', 'text': False, 'by': 1}]):
        problems, _, _ = mr.layout_check('mobile', base_metrics(scrollers=[scroller(cut, hidden=2)]), [])
        assert any('cuts off text or a control' in p for p in problems), cut


def test_a_picture_frame_or_baseline_gap_is_only_advisory_and_offers_a_layout_fix():
    problems, warnings, facts = mr.layout_check('mobile', base_metrics(
        scrollers=[scroller([{'tag': 'img', 'text': False, 'by': 40}], hidden=40)]), [])
    assert problems == [] and any('crops a picture' in w for w in warnings)
    problems, warnings, facts = mr.layout_check('mobile', base_metrics(scrollers=[scroller([], hidden=4)]), [])
    assert problems == [] and any('baseline' in w for w in warnings)
    assert facts['fixes'] == [{'kind': 'baseline', 'selector': 'body > :nth-child(2)', 'px': 4}]
    # An unexplained larger hidden area is never tolerated.
    problems, _, _ = mr.layout_check('mobile', base_metrics(scrollers=[scroller([], hidden=30)]), [])
    assert any('hides part of its content' in p for p in problems)


def test_empty_space_is_measured_on_visible_content_not_wrappers():
    # Content stops at y=420 on the phone: 376 px of empty screen (limit 30 % of 770 = 231).
    texts = [{'txt': f'Line {i}', 'fontSize': 16, 'rect': [16, 60 + 60 * i, 300, 100 + 60 * i], 'visible': True}
             for i in range(7)]
    problems, _, facts = mr.layout_check('mobile', base_metrics(texts=texts), [])
    # Spacing is a visual note for the reviewer, never a blocker.
    assert any('below it is empty' in v for v in facts['visual']) and facts['trailing_limit_px'] == 231
    assert not any('empty' in p for p in problems)
    # Hidden text does not fill a gap: the band between y=120 and y=700 is measured as empty.
    texts = [{'txt': 'Top', 'fontSize': 16, 'rect': [16, 60, 300, 120], 'visible': True},
             {'txt': 'Clipped', 'fontSize': 16, 'rect': [16, 300, 300, 340], 'visible': False},
             {'txt': 'Bottom', 'fontSize': 16, 'rect': [16, 700, 300, 800], 'visible': True}]
    problems, _, facts = mr.layout_check('mobile', base_metrics(texts=texts), [])
    assert any('empty band of 580 px' in v for v in facts['visual']) and facts['band_limit_px'] == 139
    # The same layout with a picture block in the gap has no band note.
    _, _, facts = mr.layout_check('mobile', base_metrics(texts=texts, blocks=[[16, 130, 374, 690]]), [])
    assert not any('empty band' in v for v in facts['visual'])


def test_layout_rules_accept_only_measured_structural_selectors():
    css, notes = mr.layout_rules([{'kind': 'spread', 'selector': 'body > :nth-child(1)', 'px': 200},
                                  {'kind': 'baseline', 'selector': 'div{}</style><script>', 'px': 3},
                                  {'kind': 'spread', 'selector': '.card', 'px': 100}])
    assert css == 'body > :nth-child(1){justify-content:flex-start!important;align-content:start!important}'
    assert len(notes) == 1 and 'packs its sections' in notes[0]


class SpreadRenderer(FakeRenderer):
    """Reports a spread-apart column and a 4 px baseline gap until the layout pass's style element is present."""

    @staticmethod
    def metrics(job, entry):
        metrics = FakeRenderer.metrics(job, entry)
        if 'render-finishing-layout' not in job['html']:
            metrics['spreaders'] = [{'selector': 'body > :nth-child(2)', 'height': 700, 'gap': 200}]
            metrics['scrollers'] = [scroller([], hidden=4, selector='body > :nth-child(3)')]
        return metrics


def test_layout_only_finishing_needs_no_model_request_and_is_recorded():
    renderer = SpreadRenderer()
    result = evaluate(html_design(), renderer=renderer)
    assert result['problems'] == [] and result['warnings'] == []
    assert result['layout_pass']['attempted'] and result['layout_pass']['kept']
    assert len(renderer.batches) == 2  # first render, then the finished render; no model involved
    page = result['pages']['desktop']
    assert '<style id="render-finishing-layout">' in page
    assert 'body > :nth-child(2){justify-content:flex-start!important' in page
    assert 'body > :nth-child(3) img,body > :nth-child(3) svg{vertical-align:bottom!important}' in page
    assert any('packs its sections' in rule for rule in result['finishing']['desktop'])
    assert '(generic finishing)' in result['finishing_diff']['desktop'] and '(layout pass)' in result['finishing_diff']['desktop']


def test_a_layout_pass_that_adds_a_problem_is_discarded():
    class Worse(SpreadRenderer):
        @staticmethod
        def metrics(job, entry):
            metrics = SpreadRenderer.metrics(job, entry)
            if 'render-finishing-layout' in job['html']:
                metrics['texts'] = metrics['texts'][:2]  # packing leaves the lower screen empty
                metrics['buttons'] = []
            return metrics
    result = evaluate(html_design(), renderer=Worse())
    assert result['layout_pass']['attempted'] and not result['layout_pass']['kept']
    assert 'render-finishing-layout' not in result['pages']['desktop']


# ---------------------------------------------------------------- workflow-level safeguards
def test_approval_requires_the_current_validator_and_render_again_recheck(html_ai, ledger, monkeypatch):
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    holder['provider'] = FakeProvider([html_design()], served=LITE)
    assert mockups(client, generation, lead)['result']['status'] == 'complete'
    two = client.get(f'/api/ai/concepts/{generation}/2')
    assert two['checks']['validator'] == mr.VALIDATOR
    client.post(f'/api/ai/concepts/{generation}/2/approval', {'action': 'approve', 'operator': 'Test reviewer',
                                                              'manifest_sha256': two['manifest_sha256']})
    assert client.get(f'/api/ai/concepts/{generation}/2')['approval']['valid'] is True
    # The checks change: the old approval no longer supports an email, and approving the old revision is refused.
    monkeypatch.setattr(mr, 'VALIDATOR', 'html-checks-next')
    state = client.get(f'/api/ai/concepts/{generation}/2')['approval']
    assert state['valid'] is False and any('Render again' in r for r in state['reasons'])
    status, refused, _ = client.request('POST', f'/api/ai/concepts/{generation}/2/email', {})
    assert status == 400 and 'not_approved' in refused['error']
    client.post(f'/api/ai/concepts/{generation}/2/approval', {'action': 'revoke', 'operator': 'Test reviewer'})
    status, refused, _ = client.request('POST', f'/api/ai/concepts/{generation}/2/approval',
                                        {'action': 'approve', 'operator': 'Test reviewer',
                                         'manifest_sha256': two['manifest_sha256']})
    assert status == 400 and 'ai_approval_outdated' in refused['error']
    # Render again: a NEW revision checked by the current rules, without a model request; the old one is unchanged.
    holder['provider'] = FakeProvider([], served=LITE)
    again = run(client, '/api/ai/concepts', {'stage': 'render', 'lead_id': lead, 'generation_id': generation,
                                             'parent_revision': 2})
    assert again['result']['revision'] == 3 and again['result']['status'] == 'complete'
    three = client.get(f'/api/ai/concepts/{generation}/3')
    assert three['checks']['validator'] == 'html-checks-next' and three['calls'] == []
    assert client.get(f'/api/ai/concepts/{generation}/2')['manifest_sha256'] == two['manifest_sha256']


def test_required_items_from_the_brief_reach_the_checks_end_to_end(html_ai, ledger):
    client, holder, lead, page = html_ai
    value = with_requirements(page)
    made = client.post('/api/ai/briefs', {'lead_id': lead, 'evidence_ids': [page], 'brief': value,
                                          'solution': 'Quote requests.', 'operator': 'Op'})
    one = client.get(f"/api/ai/concepts/{made['generation_id']}/1")
    assert one['brief']['requirements'] == value['requirements']  # round trip keeps every field
    holder['provider'] = FakeProvider([html_design(mobile=MOBILE.replace('Q-2041', 'Q-2042')),
                                       html_design()], served=LITE)
    job = mockups(client, made['generation_id'], lead)
    assert job['result']['status'] == 'complete'
    first, second = holder['provider'].calls
    assert 'REQUIRED ON EACH SCREEN' in first['parts'][-1]['text']
    assert 'the required content "quote ID" ("Q-2041") is missing' in second['parts'][-1]['text']


def test_reference_only_pictures_are_never_embedded_and_do_not_block_approval(html_ai, ledger):
    client, holder, lead, page = html_ai
    status, private, _ = client.request('PUT', f'/api/ai/assets?label=Dining%20room&source=Their%20website%2C%20no%20'
                                               f'reuse%20permission&lead_id={lead}', raw=png(320, 180))
    assert status == 200 and private['private_review_only'] and private['lead_id'] == lead
    generation = brief_revision(client, holder, lead, page)
    holder['provider'] = FakeProvider([html_design()], served=LITE)
    job = mockups(client, generation, lead, reference_asset_ids=[private['asset_id']])
    assert job['result']['status'] == 'complete', job
    call = holder['provider'].calls[0]
    assert 'REFERENCE ONLY' in call['parts'][0]['text'] and f"/assets/{private['asset_id']}" not in call['parts'][-1]['text']
    assert holder['renderer'].batches[0][0]['shared'].keys().isdisjoint({f"/assets/{private['asset_id']}.png"})
    two = client.get(f'/api/ai/concepts/{generation}/2')
    assert two['request']['reference_asset_ids'] == [private['asset_id']] and two['request']['asset_ids'] == []
    client.post(f'/api/ai/concepts/{generation}/2/approval', {'action': 'approve', 'operator': 'Test reviewer',
                                                              'manifest_sha256': two['manifest_sha256']})
    assert client.get(f'/api/ai/concepts/{generation}/2')['approval']['valid'] is True
    # The same picture may not be both embedded and a reference.
    status, refused, _ = client.request('POST', '/api/ai/concepts', {
        'stage': 'mockups', 'lead_id': lead, 'generation_id': generation, 'parent_revision': 1,
        'asset_ids': [private['asset_id']], 'reference_asset_ids': [private['asset_id']]})
    job = client.dashboard.runner.wait(refused['id'], 30) if status == 202 else None
    assert status == 400 or (job['state'] == 'failed' and 'either embedded' in job['error'])


def test_more_than_twelve_pictures_are_listed_paged_searched_and_limits_are_explicit(html_ai, ledger):
    client, holder, lead, page = html_ai
    other = [v for k, v in lead_ids(ledger).items() if v != lead][0]
    ids = []
    for i in range(15):
        status, asset, _ = client.request('PUT', f'/api/ai/assets?label=Picture%20{i:02d}&source=Operator%20photo&'
                                                 f'private=0&lead_id={lead}', raw=png(64 + i, 36))
        assert status == 200
        ids.append(asset['asset_id'])
    status, foreign, _ = client.request('PUT', f'/api/ai/assets?label=Other%20business&source=x&private=0&lead_id={other}',
                                        raw=png(64, 36))
    first = client.get(f'/api/ai/assets?lead_id={lead}&limit=12')
    assert first['total'] == 15 and len(first['assets']) == 12 and first['max_embedded'] == 3
    rest = client.get(f'/api/ai/assets?lead_id={lead}&limit=12&offset=12')
    assert len(rest['assets']) == 3
    assert {a['asset_id'] for a in first['assets'] + rest['assets']} == set(ids)  # the newest one is visible too
    assert [a['label'] for a in client.get(f'/api/ai/assets?lead_id={lead}&q=picture%2007')['assets']] == ['Picture 07']
    assert foreign['asset_id'] not in {a['asset_id'] for a in first['assets'] + rest['assets']}
    assert client.get(f'/api/ai/assets?lead_id={lead}&other=1&limit=48')['total'] == 16
    generation = brief_revision(client, holder, lead, page)
    status, refused, _ = client.request('POST', '/api/ai/concepts', {
        'stage': 'mockups', 'lead_id': lead, 'generation_id': generation, 'parent_revision': 1, 'asset_ids': ids[:4]})
    assert status == 400 and 'at most 3' in refused['error'] and 'you chose 4' in refused['error']
    holder['provider'] = FakeProvider([html_design()], served=LITE)
    job = mockups(client, generation, lead, asset_ids=[foreign['asset_id']])
    assert job['state'] == 'failed' and 'another business' in job['error'] and holder['provider'].calls == []


def test_the_live_request_cap_counts_attempts_and_refuses_without_sending(html_ai, ledger):
    client, holder, lead, page = html_ai
    ai_mockups.set_request_cap(ledger.root, 2, 'Test operator', 'Regression test cap.')
    generation = brief_revision(client, holder, lead, page)  # attempt 1
    holder['provider'] = FakeProvider([html_design(DESKTOP.replace('Proposed concept', 'Concept')), html_design()],
                                      served=LITE)
    job = mockups(client, generation, lead)  # attempt 2 (design); the correction would be attempt 3: refused
    assert job['result']['status'] == 'needs_attention' and len(holder['provider'].calls) == 1
    assert ai_mockups.request_cap(ledger.root)['used'] == 2
    assert client.get('/api/ai/status')['request_cap'] == {'limit': 2, 'used': 2}
    # At the cap the dashboard refuses before starting a run (the run itself also refuses: see the correction above).
    status, refused, _ = client.request('POST', '/api/ai/concepts', {'stage': 'mockups', 'lead_id': lead,
                                                                     'generation_id': generation, 'parent_revision': 1})
    assert status == 409 and 'request cap' in refused['error']
    assert len(holder['provider'].calls) == 1 and ai_mockups.request_cap(ledger.root)['used'] == 2
    # Raising the cap is explicit and recorded; the count is never reset.
    state = ai_mockups.set_request_cap(ledger.root, 3, 'Test operator', 'One more for the test.')
    assert state['used'] == 2 and [h['limit'] for h in state['history']] == [2, 3]
    # Replays of recorded answers and render-again need no live request and are not counted.
    record = ai_mockups.load_revision(ledger.root, generation, 2)
    from app import ai_provider
    holder['provider'] = ai_provider.RecordedProvider(ai_provider.load_config(ledger.root),
                                                      ai_provider.recorded_responses(record['provenance']['calls']), 't')
    mockups(client, generation, lead)
    run(client, '/api/ai/concepts', {'stage': 'render', 'lead_id': lead, 'generation_id': generation, 'parent_revision': 2})
    assert ai_mockups.request_cap(ledger.root)['used'] == 2


def test_duplicate_clicks_with_the_same_request_key_start_one_run(html_ai, ledger):
    """Contract: 202 Accepted only for the request that created the job; every other request with the same key gets
    that job back with 200 and deduplicated=true, whatever state it has reached. Proven with simultaneous requests
    while the run is held in progress (a blocking provider), so the old state-based race cannot decide the answer."""
    import threading
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    holder['provider'] = FakeProvider(['wait'], served=LITE)  # holds the job running until it is cancelled
    body = {'stage': 'mockups', 'lead_id': lead, 'generation_id': generation, 'parent_revision': 1,
            'idempotency_key': 'click-key-0001'}
    barrier, answers = threading.Barrier(4), []

    def click():
        barrier.wait()
        status, value, _ = client.request('POST', '/api/ai/concepts', body)
        answers.append((status, value))

    clicks = [threading.Thread(target=click) for _ in range(4)]
    for thread in clicks:
        thread.start()
    for thread in clicks:
        thread.join(30)
    assert len(answers) == 4 and len({value['id'] for _, value in answers}) == 1
    statuses = sorted(status for status, _ in answers)
    assert statuses == [200, 200, 200, 202]
    assert all(value.get('deduplicated') is True for status, value in answers if status == 200)
    assert all(value.get('job_created') is True and 'deduplicated' not in value for status, value in answers if status == 202)
    job = answers[0][1]['id']
    assert holder['provider'].waiting.wait(30)  # the one run is executing now
    # A later duplicate click (the job is running, not queued) is still the same job, 200, deduplicated.
    status, again, _ = client.request('POST', '/api/ai/concepts', body)
    assert status == 200 and again['id'] == job and again['deduplicated'] is True
    # Reading a job is never "Accepted".
    assert client.request('GET', f'/api/jobs/{job}')[0] == 200
    client.request('POST', f'/api/jobs/{job}/cancel', {})
    final = client.dashboard.runner.wait(job, 60)
    assert final['state'] == 'cancelled' and len(holder['provider'].calls) == 1  # executed exactly once
    jobs = client.get('/api/jobs?kind=ai_concept')['jobs']
    assert [j['id'] for j in jobs if j['params']['lead_id'] == lead and j['params']['stage'] == 'mockups'] == [job]


def test_unusable_evidence_screenshots_are_reported_not_silently_skipped(html_ai, ledger, monkeypatch):
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    import app.concepts as concepts
    original = concepts._artifact
    # Only the screenshot is corrupted (a truncated PNG); the page text stays readable.
    monkeypatch.setattr(concepts, '_artifact', lambda path, digest, *a, **k: (
        b'\x89PNG\r\n\x1a\n' + b'\0' * 16 if str(path).endswith('.png') else original(path, digest, *a, **k)))
    holder['provider'] = FakeProvider([html_design()], served=LITE)
    job = mockups(client, generation, lead)
    two = client.get(f'/api/ai/concepts/{generation}/2')
    omitted = two['request']['evidence_screenshots_omitted']
    assert omitted and omitted[0]['evidence_id'] == page and two['request']['evidence_screenshots'] == []
    assert any('could not be used and was not sent' in line['message']
               for line in client.get(f"/api/jobs/{job['id']}")['logs'])


# ---------------------------------------------------------------- pictures, exit statuses
def noisy_png(width, height):
    import os
    import struct
    chunk = lambda kind, data: struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    rows = b''.join(b'\x00' + os.urandom(width * 3) for _ in range(height))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows, 1)) + chunk(b'IEND', b''))


def test_preview_pictures_are_fully_validated_with_their_own_limits():
    big = noisy_png(1000, 700)  # about 2.1 MB: above the email-picture limit, valid as a preview
    with pytest.raises(ValueError):
        raster.png_dimensions(big)
    assert raster.png_dimensions(big, **raster.PREVIEW_LIMITS)[:2] == (1000, 700)
    for broken in (big[:len(big) // 2], big[:33] + b'\0' * 64 + big[97:]):
        with pytest.raises(ValueError):
            raster.png_dimensions(broken, **raster.PREVIEW_LIMITS)


@pytest.mark.parametrize('status,code', [('complete', 0), ('needs_attention', 2), ('failed', 1), ('cancelled', 1)])
def test_ai_concept_exit_status_reflects_the_outcome(monkeypatch, tmp_path, status, code):
    from typer.testing import CliRunner
    from app import ai_provider, cli
    monkeypatch.setattr(cli, '_ai_root', lambda database: (tmp_path / 'mail.db', tmp_path))
    monkeypatch.setattr(ai_provider, 'load_config', lambda root: {'tier': 'free'})
    monkeypatch.setattr(ai_provider, 'status', lambda root: {'ready': True, 'problems': []})
    monkeypatch.setattr(ai_provider, 'provider_for', lambda config: object())

    def fake_run(*args, **kwargs):
        if status == 'cancelled':
            raise ai_mockups.RunCancelled()
        record = {'generation_id': 'g', 'revision': 2, 'status': status, 'error': None if status == 'complete' else 'x'}
        if status != 'complete':
            record['__failure__'] = 'x'
        return record
    monkeypatch.setattr(ai_mockups, 'run_generation', fake_run)
    result = CliRunner().invoke(cli.app, ['ai-concept', '--lead', 'l', '--stage', 'mockups'])
    assert result.exit_code == code, result.output


def test_renderer_status_names_the_missing_piece(monkeypatch):
    from app import capture_runtime as cr
    renderer = mr.DockerRenderer()

    def no_docker(*args):
        raise cr.RuntimeUnavailable('Docker is unavailable.')
    monkeypatch.setattr(cr, 'docker_command', no_docker)
    state = renderer.status(probe=True)
    assert state['state'] == 'docker_missing' and 'Install Docker Desktop' in state['action']
    monkeypatch.setattr(cr, 'docker_command', lambda *a: ['docker', *a])

    def engine_down(*args):
        raise cr.RuntimeUnavailable('Cannot connect to the Docker daemon.')
    monkeypatch.setattr(cr, 'docker_output', engine_down)
    assert renderer.status()['state'] == 'docker_not_running'
    monkeypatch.setattr(cr, 'docker_output', lambda *a: '{}' if a[0] == 'version' else (_ for _ in ()).throw(
        cr.RuntimeUnavailable('No such image')))
    assert renderer.status()['state'] == 'image_missing'
    monkeypatch.setattr(renderer, 'identity', lambda: 'sha256:' + '0' * 64)

    def stale(*a, **k):
        raise mr.RenderUnavailable('The renderer image is stale or not isolated; rebuild outreach-render:1.')
    monkeypatch.setattr(renderer, 'render', stale)
    state = renderer.status(probe=True)
    assert state['state'] == 'image_outdated' and 'Rebuild' in state['action']


def test_missing_or_altered_fonts_are_not_offered_and_are_reported(monkeypatch, tmp_path):
    import shutil
    for path in mr.FONT_DIR.iterdir():
        shutil.copy(path, tmp_path / path.name)
    monkeypatch.setattr(mr, 'FONT_DIR', tmp_path)
    mr._FONTS.clear()
    assert set(mr.available_families()) == set(mr.FAMILIES)
    (tmp_path / 'manrope-latin-500-normal.woff2').unlink()
    data = (tmp_path / 'fraunces-latin-700-normal.woff2').read_bytes()
    (tmp_path / 'fraunces-latin-700-normal.woff2').write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    assert mr.font_inventory() == {'Inter': 'ok', 'Manrope': 'missing', 'Libre Baskerville': 'ok', 'Fraunces': 'changed'}
    assert set(mr.available_families()) == {'Inter', 'Libre Baskerville'}
    assert '"Manrope"' not in mr.font_note() and 'Fraunces' not in mr.font_faces()
    assert not any('fraunces' in p for p in mr.font_files())
    mr._FONTS.clear()


def test_a_whole_css_import_is_removed_even_when_its_url_contains_semicolons():
    """A font @import whose URL contains ';' must not leave a fragment (with an unmatched quote) that breaks the rest
    of the stylesheet; nothing external is ever loaded either way."""
    css = ("@import url('https://fonts.example/css2?family=X:wght@0,400;0,600;1,400&display=swap');"
           "body{background:#f4f1ea}button{font-size:16px}")
    clean, removed = mr.sanitize(f'<!doctype html><html><head><style>{css}</style></head><body><button>Go</button>'
                                 '</body></html>')
    assert '<style>body{background:#f4f1ea}button{font-size:16px}</style>' in clean
    assert 'fonts.example' not in clean and [r['kind'] for r in removed] == ['css-import']
    for variant in ('@import "a;b.css" screen;', "@import url(a.css);", "@import 'x.css';"):
        out, _ = mr.sanitize(f'<style>{variant}p{{color:red}}</style>')
        assert out.endswith('<style>p{color:red}</style>') or out.endswith('<style> p{color:red}</style>'), out[-60:]


def test_the_rendering_baseline_comes_before_the_design_styles_and_never_hides_content():
    finished, changes = mr.finish('<!doctype html><html><head><style>.cta{font-size:18px}</style></head><body>'
                                  '<button class="cta">Go</button></body></html>', 'desktop')
    base = finished[finished.index('render-finishing-base'):finished.index('</style>')]
    assert finished.index('render-finishing-base') < finished.index('.cta{font-size:18px}')
    assert 'box-sizing:border-box' in base and 'font:inherit' in base and 'img{max-width:100%;height:auto}' in base
    assert 'overflow' not in base and '--safe-area-top:0px' in base
    assert any('rendering baseline' in c for c in changes)
    mobile, _ = mr.finish('<!doctype html><html><head></head><body><p>x</p></body></html>', 'mobile')
    assert f'--safe-area-top:{mr.PHONE_SAFE[0]}px;--safe-area-bottom:{mr.PHONE_SAFE[1]}px' in mobile
