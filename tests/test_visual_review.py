"""Technical blockers versus visual notes, the reviewer's acknowledgment of visual notes when selecting, and the simpler
email pictures (clean showcase, mobile picture with only plain bottom padding trimmed). Synthetic data only."""
import struct
import zlib

import pytest

from app import ai_html, ai_mockups, mockup_render as mr
from test_ai_mockups import FakeProvider
from test_dashboard_workflow import board, run  # noqa: F401 - fixture
from test_html_mockups import (LITE, MOBILE, FakeRenderer, brief_revision, html_ai, html_design,  # noqa: F401
                               mockups)
from test_mailer import ledger  # noqa: F401 - fixture


def metrics(view='desktop', **extra):
    w, h = mr.VIEWS[view]['width'], mr.VIEWS[view]['height']
    return {'compatMode': 'CSS1Compat', 'scrollWidth': w, 'scrollHeight': h, 'texts': [], 'buttons': [],
            'images': [], 'blocks': [], **extra}


def text(txt, rect, size=16, **extra):
    return {'txt': txt, 'fontSize': size, 'rect': rect, 'visible': True, **extra}


def button(txt, rect, **extra):
    return {'txt': txt, 'tag': 'button', 'fontSize': 16, 'rect': rect, 'visible': True, **extra}


# ---------------------------------------------------------------- severity
def test_trailing_whitespace_alone_is_a_visual_note_and_not_a_blocker():
    # A finished design whose content ends at y=582 on the desktop screen: 218 px below it are empty.
    rows = [text(f'Estimate line {i}', [40, 100 + 40 * i, 600, 120 + 40 * i]) for i in range(11)]
    m = metrics(texts=rows, buttons=[button('Approve estimate', [40, 540, 300, 582])])
    problems, warnings, facts = mr.layout_check('desktop', m, [])
    assert problems == []
    assert facts['visual'] == ['desktop: visible content ends at y=582; 218 px of the screen below it is empty '
                               '(guide: under 200 px)']


def test_lost_functionality_still_blocks():
    rows = [text('Total $6,850.00', [40, 100, 400, 124])]
    clipped = metrics(texts=rows, buttons=[button('Send request', [40, 700, 300, 744], visible=False)])
    problems, _, _ = mr.layout_check('desktop', clipped, [])
    assert any('"Send request" is cut off by its container' in p for p in problems)
    outside = metrics(texts=rows, buttons=[button('Send request', [40, 790, 300, 834])])
    assert any('outside the usable screen area' in p for p in mr.layout_check('desktop', outside, [])[0])
    overflow = metrics(texts=rows, scrollWidth=1400)
    assert any('horizontal overflow' in p for p in mr.layout_check('desktop', overflow, [])[0])
    tiny = metrics(texts=[text('Total $6,850.00', [40, 100, 400, 112], size=10)])
    assert any('the minimum is 12 px' in p for p in mr.layout_check('desktop', tiny, [])[0])


def test_missing_required_total_clipped_required_button_and_wrong_arithmetic_block():
    brief = {'product': {'name': 'Quote Builder'}, 'requirements': {'desktop': [
        {'label': 'total', 'kind': 'content', 'any_of': ['Total']},
        {'label': 'send', 'kind': 'action', 'any_of': ['Send request']}], 'mobile': []}}
    shown = {'desktop': metrics(texts=[text('Quote Builder', [40, 20, 300, 44])],
                                buttons=[button('Send request', [40, 600, 300, 644], visible=False)],
                                text='Quote Builder\nTotal $6,850.00\nSend request'),
             'mobile': metrics('mobile', texts=[text('Quote Builder', [16, 60, 300, 84])], text='Quote Builder')}
    problems, results = ai_html.requirement_results(brief, shown)
    assert 'desktop: the required content "total" ("Total") is present but hidden, clipped or off-screen' in problems
    assert any('"send"' in p and 'not a visible control' in p for p in problems)
    assert [r['ok'] for r in results['desktop']] == [True, False, False]
    wrong = html_design()['demo_data']
    wrong['records'][0]['total'] = 6900
    assert any('total' in p for p in ai_mockups.check_demo_data(wrong))


def test_older_checks_stay_current_only_when_they_passed():
    passed = {'checks': {'renderer': 'html', 'validator': 'html-checks-v4', 'problems': []}}
    assert ai_mockups.outdated_checks(passed) is None
    failed = {'checks': {'renderer': 'html', 'validator': 'html-checks-v4', 'problems': ['desktop: x']}}
    assert 'Render again' in ai_mockups.outdated_checks(failed)
    older = {'checks': {'renderer': 'html', 'validator': 'html-checks-v3', 'problems': []}}
    assert 'Render again' in ai_mockups.outdated_checks(older)


# ---------------------------------------------------------------- acknowledgment when selecting
def test_visual_notes_need_the_reviewers_acknowledgment_not_a_code_edit(html_ai, ledger):  # noqa: F811
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    sparse = MOBILE.replace('<body ', '<body data-fake-sparse ')
    # Large empty areas earn one refinement request; here the answer is the same sparse design, which is kept.
    holder['provider'] = FakeProvider([html_design(mobile=sparse), html_design(mobile=sparse)], served=LITE)
    made = mockups(client, generation, lead)
    assert made['result']['status'] == 'complete'  # visual notes never make a run "needs attention"
    assert len(holder['provider'].calls) == 2 and 'empty areas' in holder['provider'].calls[1]['parts'][-1]['text']
    number = made['result']['revision']
    revision = client.get(f'/api/ai/concepts/{generation}/{number}')
    status = revision['check_status']
    assert status['state'] == 'passed' and status['problems'] == 0
    assert any('below it is empty' in n for n in status['visual_notes']) and len(status['visual_notes_sha256']) == 64
    assert revision['selection'] == {'selectable': True, 'blockers': [], 'acknowledgment_required': True}
    assert revision['checks']['visual_notes'] == status['visual_notes']
    path = f'/api/ai/concepts/{generation}/{number}/approval'
    body = {'action': 'approve', 'operator': 'Test reviewer', 'manifest_sha256': revision['manifest_sha256']}
    code, refused, _ = client.request('POST', path, body)
    assert code == 400 and 'ai_visual_review_required' in refused['error']
    code, refused, _ = client.request('POST', path, {**body, 'acknowledged_visual_notes': '0' * 64})
    assert code == 400 and 'ai_visual_review_required' in refused['error']
    done = client.post(path, {**body, 'note': 'Bottom whitespace reviewed; acceptable.',
                              'acknowledged_visual_notes': status['visual_notes_sha256']})
    assert done['approved'] and done['valid']
    record = ai_mockups.approval_summary(ledger.root, generation)
    assert record['visual_review'] == {'notes': status['visual_notes'], 'notes_sha256': status['visual_notes_sha256'],
                                       'acknowledged': True}
    # Rendering it again uses no request and reproduces the same notes.
    again = run(client, '/api/ai/concepts', {'stage': 'render', 'lead_id': lead, 'generation_id': generation,
                                             'parent_revision': number})
    rendered = client.get(f"/api/ai/concepts/{generation}/{again['result']['revision']}")
    assert rendered['calls'] == [] and rendered['checks']['correction']['requests'] == 0
    assert rendered['check_status']['visual_notes'] == status['visual_notes']


def test_a_revision_without_visual_notes_is_selected_without_acknowledgment(html_ai, ledger):  # noqa: F811
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    holder['provider'] = FakeProvider([html_design()], served=LITE)
    number = mockups(client, generation, lead)['result']['revision']
    revision = client.get(f'/api/ai/concepts/{generation}/{number}')
    assert revision['selection']['acknowledgment_required'] is False
    client.post(f'/api/ai/concepts/{generation}/{number}/approval',
                {'action': 'approve', 'operator': 'Test reviewer', 'manifest_sha256': revision['manifest_sha256']})
    assert ai_mockups.approval_summary(ledger.root, generation)['visual_review'] == {
        'notes': [], 'notes_sha256': None, 'acknowledged': False}


# ---------------------------------------------------------------- email pictures
def encode(rows, filters):
    """An RGB PNG whose rows use the given filter types (0-4), to exercise the decoder."""
    chunk = lambda kind, data: struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    out, previous = bytearray(), bytes(len(rows[0]))
    for row, kind in zip(rows, filters):
        line = bytearray()
        for i, x in enumerate(row):
            a = row[i - 3] if i >= 3 else 0
            b, c = previous[i], previous[i - 3] if i >= 3 else 0
            p = a + b - c
            pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
            predictor = (0, a, b, (a + b) // 2, a if pa <= pb and pa <= pc else b if pb <= pc else c)[kind]
            line.append((x - predictor) & 255)
        out += bytes([kind]) + line
        previous = row
    width = len(rows[0]) // 3
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, len(rows), 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(bytes(out))) + chunk(b'IEND', b''))


def test_only_a_plain_band_at_the_bottom_counts_as_trimmable_padding():
    white, ink = bytes([250, 250, 250]) * 8, bytes([250, 250, 250, 20, 40, 60] * 4)
    rows = [ink] * 3 + [white] * 7
    png = encode(rows, [0, 1, 2, 3, 4, 1, 2, 3, 4, 0])
    assert mr.png_rows(png)[0] == rows
    assert mr.blank_bottom(png) == 7
    sidebar = bytes([250, 250, 250] * 6 + [200, 210, 220] * 2)  # a coloured column running off the screen
    assert mr.blank_bottom(encode([ink] * 3 + [sidebar] * 7, [4] * 10)) == 0
    assert mr.blank_bottom(encode([white] * 10, [0] * 10)) == 0  # nothing to frame: never trimmed away


def test_email_pictures_default_to_a_clean_showcase_and_a_trimmed_mobile_screen(monkeypatch):
    renderer = FakeRenderer()
    # The stand-in renders at 1/8 scale: report the lower quarter of the probe as plain padding (211 CSS px).
    monkeypatch.setattr(mr, 'blank_bottom', lambda png: mr.png_size(png)[1] // 4)
    out = mr.presentation(renderer, b'desktop', b'mobile')
    jobs = {job['name']: job for batch in renderer.batches for job in batch}
    composite = jobs['email-desktop-20']['html']
    assert '/shots/showcase.png' in composite and '/shots/desktop.png' not in composite  # no zoom strip
    blank = round(jobs['mobile-probe']['height'] * jobs['mobile-probe']['dsf'] / 8) // 4 * 844 / round(844 / 8)
    trim = round(blank) - mr.MOBILE_TRIM_MARGIN
    mobile = jobs['email-mobile-20']
    assert mobile['height'] == 844 - trim and 'height:844px' in mobile['html'] and f'height:{844 - trim}px' in mobile['html']
    assert out['meta']['mobile_email'] == {'screen_height': 844, 'shown_height': 844 - trim,
                                           'blank_bottom_px': round(blank), 'trimmed_px': trim,
                                           'margin_kept_px': mr.MOBILE_TRIM_MARGIN}
    assert out['meta']['desktop_email'] == 'device showcase (desktop and mobile)'
    assert jobs['detail-mobile']['height'] == mr.detail_html()[1][1]  # the device-framed phone keeps its proportions
    monkeypatch.setattr(mr, 'blank_bottom', lambda png: 0)
    renderer.batches.clear()
    assert mr.presentation(renderer, b'd', b'm')['meta']['mobile_email']['trimmed_px'] == 0
