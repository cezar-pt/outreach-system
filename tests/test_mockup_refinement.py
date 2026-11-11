"""Refinement rules for proposal mockups: desktop headings, key amounts and the primary action readable at the email's
display scale; one refinement request for large empty areas (an optional request that never costs a valid design); a
business's own picture identified as what it is and never presented with an amount; an imagery-only revision that keeps
the previous design's illustrative data. Stand-in provider and renderer; synthetic data only."""
import json
import re

import pytest

from app import ai_html, ai_mockups
from test_ai_mockups import FakeProvider
from test_dashboard_workflow import board  # noqa: F401 - fixture
from test_html_mockups import DESKTOP, LITE, MOBILE, brief_revision, html_ai, html_design, mockups  # noqa: F401
from test_mailer import ledger  # noqa: F401 - fixture
from test_site_images import png

PICTURE = '/assets/' + 'a' * 32 + '.png'


def texts(*items):
    return [{'txt': t, 'fontSize': size, 'rect': list(rect), 'visible': True} for t, size, rect in items]


# ---------------------------------------------------------------- readability at the email scale
def test_desktop_headings_amounts_and_action_must_be_readable_in_the_email():
    small = {'texts': texts(('Quote QR-4089', 24, (0, 0, 300, 30)), ('Total $4,400.00', 18, (0, 40, 300, 60))),
             'buttons': [{'txt': 'Approve quote', 'fontSize': 16, 'visible': True}]}
    problems = ai_html.email_readability(small)
    assert len(problems) == 3 and 'largest heading is 24 px' in problems[0] and 'show less detail' in problems[0]
    assert 'key amount' in problems[1] and 'primary action label is 16 px' in problems[2]
    large = {'texts': texts(('Quote QR-4089', 34, (0, 0, 300, 40)), ('Total $4,400.00', 32, (0, 50, 300, 90))),
             'buttons': [{'txt': 'Approve quote', 'fontSize': 28, 'visible': True}]}
    assert ai_html.email_readability(large) == []
    assert ai_html.EMAIL_KEY_PX * 0.31 >= 9  # about 9 px in the 640 px email


# ---------------------------------------------------------------- the business's own pictures
def test_an_official_picture_is_captioned_as_what_it_is_and_never_sits_with_an_amount():
    record = {'label': 'heavy machining', 'provenance': {'kind': 'official_website'}}
    image = {'src': PICTURE, 'rect': [16, 300, 374, 650], 'natural': [400, 300], 'objectFit': 'contain',
             'loaded': True, 'visible': True}
    quoted = {'images': [image], 'texts': texts(('Precision Steel Weldment', 20, (16, 240, 374, 270)),
                                                ('Total Estimate $6,450.00', 18, (16, 680, 374, 700)))}
    found = ai_html.picture_problems({'desktop': quoted, 'mobile': quoted}, {PICTURE}, [], {PICTURE: record})
    assert any('has no caption saying what it shows' in p for p in found)
    assert any('sits with the amount "Total Estimate $6,450.00"' in p for p in found)
    captioned = {'images': [image], 'texts': texts(('Our equipment: heavy machining', 16, (16, 660, 374, 680)),
                                                   ('Total Estimate $6,450.00', 18, (16, 900, 374, 920)))}
    assert ai_html.picture_problems({'desktop': captioned, 'mobile': captioned}, {PICTURE}, [],
                                    {PICTURE: record}) == []
    # Operator-supplied pictures (not from the website) keep the earlier rules only.
    assert not [p for p in ai_html.picture_problems({'desktop': quoted, 'mobile': quoted}, {PICTURE}, [], {})
                if 'caption' in p or 'amount' in p]


# ---------------------------------------------------------------- imagery-only revisions keep the data
def test_the_illustrative_data_of_a_design_is_its_amounts_and_ids():
    data = ai_html.design_data(html_design())
    assert data == {'Q-2041', '$4,200.00', '$2,300.00', '$6,500.00', '$350.00', '$6,850.00'}
    metrics = {'desktop': {'texts': texts(('Quote Q-2041', 34, (0, 0, 1, 1)), ('Total $6,900.00', 32, (0, 0, 1, 1)))}}
    problems = ai_html.data_problems(data, metrics)
    assert 'missing: $2,300.00, $350.00, $4,200.00, $6,500.00, $6,850.00' in problems[0]
    assert 'new: $6,900.00' in problems[1]


def official_asset(root, lead):
    try:
        return ai_html.add_asset(root, png(400, 300), 'heavy machining', 'Official website (synthetic)',
                                 private_review_only=False, lead_id=lead,
                                 provenance={'kind': 'official_website', 'named': True})
    except ValueError as exc:
        if 'ai_asset_unavailable' in str(exc):
            pytest.skip('the optional raster renderer is not installed')
        raise


def with_picture(html, asset_id, total='$6,850.00'):
    """The same design with the picture in its own captioned card first (the stand-in lays content top down)."""
    card = f'<img src="/assets/{asset_id}.png" alt=""><p>Our equipment: heavy machining</p>'
    return re.sub(r'(<body[^>]*>)', lambda m: m.group(1) + card, html, count=1).replace('$6,850.00', total)


def test_adding_pictures_to_an_existing_design_keeps_its_data(html_ai, ledger):  # noqa: F811
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    holder['provider'] = FakeProvider([html_design()], served=LITE)
    assert mockups(client, generation, lead)['result']['status'] == 'complete'
    asset = official_asset(ledger.root, lead)['asset_id']
    kept = html_design(with_picture(DESKTOP, asset), with_picture(MOBILE, asset))
    holder['provider'] = FakeProvider([kept], served=LITE)
    job = mockups(client, generation, lead, parent=2, asset_ids=[asset])
    assert job['result']['status'] == 'complete', job.get('error')
    request = json.loads((ledger.root / 'output/ai-concepts' / generation / 'revisions/003/request.json').read_text())
    assert request['imagery_only'] is True and request['change_request'] == ai_mockups.IMAGERY_ONLY
    prompt = ' '.join(p.get('text', '') for p in holder['provider'].calls[0]['parts'])
    assert 'Previous design (to change)' in prompt and 'keep every name, record ID, line item' in prompt
    # A revision that changes the data is caught (both the design and its correction): it needs attention.
    drifted = html_design(with_picture(DESKTOP, asset, '$6,900.00'), with_picture(MOBILE, asset, '$6,900.00'))
    holder['provider'] = FakeProvider([drifted, drifted], served=LITE)
    job = mockups(client, generation, lead, parent=2, asset_ids=[asset])
    assert job['result']['status'] == 'needs_attention'
    assert 'these values are new: $6,900.00' in job['result']['error']


def test_a_failed_refinement_request_keeps_the_valid_design(html_ai, ledger):  # noqa: F811
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    sparse = MOBILE.replace('<body ', '<body data-fake-sparse ')
    holder['provider'] = FakeProvider([html_design(mobile=sparse)], served=LITE)  # no answer for the refinement
    job = mockups(client, generation, lead)
    assert job['result']['status'] == 'complete' and len(holder['provider'].calls) == 2
    checks = json.loads((ledger.root / 'output/ai-concepts' / generation / 'revisions/002/checks.json').read_text())
    assert checks['problems'] == [] and checks['visual_notes']


def test_a_corrected_design_with_large_empty_areas_gets_one_refinement(html_ai, ledger):  # noqa: F811
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    broken = html_design(DESKTOP.replace('Proposed concept', 'Concept'))
    sparse = html_design(mobile=MOBILE.replace('<body ', '<body data-fake-sparse '))
    holder['provider'] = FakeProvider([broken, sparse, html_design()], served=LITE)
    job = mockups(client, generation, lead)
    assert job['result']['status'] == 'complete' and len(holder['provider'].calls) == 3
    record = json.loads((ledger.root / 'output/ai-concepts' / generation / 'revisions/002/checks.json')
                        .read_text())['correction']
    assert record['chosen'] == 'refinement' and record['refinement']['reason'] == 'empty space'
    assert record['correction']['problems_after'] == 0 and record['requests'] == 3


def test_an_official_picture_is_never_given_promotional_claims_the_evidence_lacks():
    record = {'label': 'heavy machining', 'provenance': {'kind': 'official_website'}}
    image = {'src': PICTURE, 'rect': [16, 100, 374, 300], 'natural': [400, 300], 'objectFit': 'contain',
             'loaded': True, 'visible': True}
    view = {'images': [image], 'texts': texts(('Our equipment: heavy machining', 16, (16, 310, 374, 330)),
                                              ('State-of-the-art precision equipment', 14, (16, 335, 374, 355)))}
    found = ai_html.picture_problems({'desktop': view, 'mobile': view}, {PICTURE}, [], {PICTURE: record}, '')
    assert any('described as "State-of-the-art"' in p for p in found)
    quoted = 'we run state of the art boring mills'  # the website says it: allowed
    assert ai_html.picture_problems({'desktop': view, 'mobile': view}, {PICTURE}, [], {PICTURE: record}, quoted) == []


# ---------------------------------------------------------------- the space pass (shared finishing)
STRETCHED = ('<!doctype html><html><head><style>.app{width:1280px;height:800px;display:flex;flex-direction:column}'
             '.main{flex:1;display:grid;grid-template-columns:1fr 1fr}.card{min-height:400px}.hero{min-height:120px}'
             '@media (max-width:600px){.main{flex:1}}</style></head><body><div class="app"></div></body></html>')


def test_unneeded_stretching_is_removed_from_the_designs_own_rules():
    from app import mockup_render as mr
    css, notes = mr.unstretch_rules(STRETCHED, 'desktop')
    assert '.app{height:auto!important;width:auto!important;max-width:100%!important}' in css
    assert '.main{flex-grow:0!important}' in css and '.card{min-height:0!important}' in css
    assert '.hero' not in css  # a modest minimum height is intentional
    assert '@media' not in css and len(notes) == 3
    hostile = '<style>.a</style><script>x{height:800px}</style>'
    assert '<' not in mr.unstretch_rules(hostile, 'desktop')[0]


def test_a_sparse_desktop_is_scaled_up_only_when_it_gains_and_never_on_the_phone():
    from app import mockup_render as mr
    assert mr.fit_zoom('desktop', {'content_top_bottom': [0, 496]}) == 1.3
    assert mr.fit_zoom('desktop', {'content_top_bottom': [0, 760]}) is None
    assert mr.fit_zoom('mobile', {'content_top_bottom': [0, 400]}) is None
    assert mr.empty_px(['desktop: visible content ends at y=496; 304 px of the screen below it is empty',
                        'desktop: an empty band of 102 px across the screen (y 81-183)']) == 406


def test_single_line_texts_that_touch_are_a_problem_but_wrapped_blocks_are_not():
    from app import mockup_render as mr
    base = {'vw': 1280, 'vh': 800, 'compatMode': 'CSS1Compat', 'scrollWidth': 1280, 'scrollHeight': 800,
            'outside': [], 'scrollers': [], 'hiddenByAncestor': [], 'buttons': [], 'images': [], 'fonts': [],
            'families': [], 'spreaders': []}
    touching = texts(('Total', 32, (100, 500, 190, 540)), ('$4,400.00', 32, (190, 500, 400, 540)))
    problems, _, _ = mr.layout_check('desktop', {**base, 'texts': touching}, [], [])
    assert any('"Total" and "$4,400.00" touch' in p for p in problems)
    wrapped = texts(('Quote Request #QR-4089', 32, (100, 100, 300, 180)), ('Under Review', 16, (300, 110, 380, 150)))
    problems, _, _ = mr.layout_check('desktop', {**base, 'texts': wrapped}, [], [])
    assert not any('touch' in p for p in problems)


# ---------------------------------------------------------------- a picture's role, not its distance to a price
def test_a_named_product_may_stand_beside_its_price_but_a_reference_photo_may_not():
    image = {'src': PICTURE, 'rect': [16, 100, 374, 300], 'natural': [400, 300], 'objectFit': 'contain',
             'loaded': True, 'visible': True}
    product = {'label': 'Walnut dining table', 'provenance': {'kind': 'official_website', 'named': True}}
    with_name = {'images': [image], 'texts': texts(('Walnut dining table', 18, (16, 310, 374, 330)),
                                                   ('$1,240.00', 20, (16, 335, 200, 360)))}
    assert ai_html.picture_problems({'desktop': with_name, 'mobile': with_name}, {PICTURE}, [], {PICTURE: product}) == []
    without_name = {'images': [image], 'texts': texts(('From our collection', 16, (16, 310, 374, 330)),
                                                      ('$1,240.00', 20, (16, 335, 200, 360)))}
    found = ai_html.picture_problems({'desktop': without_name, 'mobile': without_name}, {PICTURE}, [],
                                     {PICTURE: product})
    assert any('without its own name' in p for p in found)
    equipment = {'label': 'heavy machining', 'provenance': {'kind': 'official_website', 'named': True}}
    quoted = {'images': [image], 'texts': texts(('Our equipment: heavy machining', 16, (16, 310, 374, 330)),
                                                ('Total $4,400.00', 20, (16, 335, 300, 360)))}
    found = ai_html.picture_problems({'desktop': quoted, 'mobile': quoted}, {PICTURE}, [], {PICTURE: equipment})
    assert any('not a product' in p and 'reads as the quoted item' in p for p in found)
    unnamed = {'label': 'photo on their website (Home)', 'provenance': {'kind': 'official_website', 'named': False}}
    from app import site_images
    assert site_images.picture_role(product) == 'product' and site_images.picture_role(equipment) == 'reference'
    assert site_images.picture_role(unnamed) == 'reference'
