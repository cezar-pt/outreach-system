"""The finishing work on the proposal-mockup workflow (synthetic data only): CSS cleaning by tokenizer, the rendering
baseline, the brief's quotation labels and interface language, panel and text-size checks, the readable email crop,
server-side check state and selection, plain picture headings, and held outbox messages without send approval."""
import json

import pytest
from sqlalchemy import select

from app import ai_html, ai_mockups, mailer, mockup_render as mr, schema as s, signature, visual_email
from app.db import make_engine
from test_ai_mockups import FakeProvider, brief, png
from test_dashboard_workflow import board, run  # noqa: F401 - fixture
from test_html_mockups import LITE, brief_revision, html_ai, html_design, mockups  # noqa: F401 - fixture
from test_mailer import EMAILS, ledger, query, render  # noqa: F401 - fixture


# ---------------------------------------------------------------- CSS cleaning
@pytest.mark.parametrize('css,leak', [
    ("@import url('https://fonts.example/css2?family=A:wght@0,400;0,600;1,400&display=swap');", 'fonts.example'),
    ('@import "a;b.css" screen;', 'a;b.css'),
    ("@import /* ; */ url('http://x.example/a;b.css') /* ; */ screen;", 'x.example'),
    ('@\\69mport "http://x.example/a.css";', 'x.example'),
    ('@import url(a.css) { p{} }', 'a.css'),
])
def test_every_import_form_is_removed_and_the_rest_of_the_stylesheet_is_kept_byte_for_byte(css, leak):
    rest = 'body{background:#f4f1ea}/* note; with semicolon */button{font-size:16px}'
    clean, removed = mr.clean_css(css + rest)
    assert leak not in clean and clean.strip() == rest and [r['kind'] for r in removed] == ['css-import']


def test_resource_functions_are_removed_but_fragments_strings_and_comments_survive():
    kept = '.a{fill:url(#grad);mask:url("#m")}.b::after{content:"url(http://not.loaded) ; @import"}/* url(x) */'
    assert mr.clean_css(kept) == (kept, [])
    for css in ('.a{background:u\\72l(http://x.example/a.png)}', '.a{background:image-set("http://x.example/a" 1x)}',
                '.a{background:url( "http://x.example/a.png" )}', '.a{background:-webkit-image-set(url(//x.example/a) 1x)}'):
        clean, removed = mr.clean_css(css)
        assert 'x.example' not in clean and clean == '.a{background:none}' and removed[0]['kind'] == 'css-url'


def test_css_in_attributes_is_cleaned_after_entity_decoding_and_the_doctype_stays_first():
    clean, removed = mr.sanitize('<!doctype html><body><div style="background:&#117;rl(http://x.example/a.png)">a</div>'
                                 '<svg><rect fill="url(http://x.example/p)"/><rect fill="url(#ok)"/></svg></body>')
    assert 'x.example' not in clean and 'url(#ok)' in clean and clean.startswith('<!doctype html>')
    assert [r['kind'] for r in removed].count('css-url') == 2


def test_an_invalid_box_sizing_selector_in_the_design_is_covered_by_the_baseline():
    """A typo such as '*after' invalidates the design's own box-sizing rule; the baseline (before the design's CSS)
    still applies border-box, and the design can override anything in it."""
    raw = ('<!doctype html><html lang="en"><head><style>*,*:before,*after{box-sizing:border-box}'
           '.box{box-sizing:content-box}</style></head><body><div class="box">x</div></body></html>')
    finished, _ = mr.finish(raw, 'desktop')
    assert finished.index('*,*::before,*::after{box-sizing:border-box}') < finished.index('.box{box-sizing:content-box}')


# ---------------------------------------------------------------- the brief
def test_a_danish_quotation_may_carry_an_english_label_and_states_the_interface_language():
    value = brief('page-1')
    quote = value['email_categories'][0]['quote']
    value['email_categories'][0]['label'] = 'Booking contact'  # not part of the (any-language) quotation
    value['interface_language'] = 'da'
    pages = [{'evidence_id': 'page-1', 'text': ' '.join(c['quote'] for c in value['email_categories']) + ' '
              + ' '.join(f['quote'] for f in value['observed_facts'])}]
    assert ai_mockups.validate_brief(value, pages) == []
    assert ai_html.language_of(value) == 'da' and ai_html.language_of({}) == 'en'
    value['interface_language'] = 'klingon'
    assert any('interface_language' in p for p in ai_mockups.validate_brief(value, pages))
    value['interface_language'] = 'da'
    value['email_categories'][1]['label'] = 'booking CONTACT'
    assert any('must differ' in p for p in ai_mockups.validate_brief(value, pages))
    value['email_categories'][0]['quote'] = quote + ' (changed)'
    assert any('copied exactly' in p for p in ai_mockups.validate_brief(value, pages))


def test_package_categories_keep_source_text_as_the_package_label():
    categories = [{'label': 'Booking contact', 'evidence_id': 'e', 'quote': 'Kontakt os på booking@example.com i dag'},
                  {'label': 'opening hours', 'evidence_id': 'e', 'quote': 'Vores opening hours er 7-22'}]
    out = ai_mockups.package_categories(categories)
    assert out[0]['label'] == 'Kontakt os på booking@example.com i' and out[0]['label'] in categories[0]['quote']
    assert out[1]['label'] == 'opening hours' and len({c['label'].casefold() for c in out}) == 2
    assert all(len(c['label']) <= 36 and c['quote'] == q['quote'] for c, q in zip(out, categories))


def test_language_and_demo_plan_problems():
    design = {'desktop_html': '<!doctype html><html lang="da-DK"><head>', 'mobile_html': '<html class="x" lang="en">',
              'demo_data': {'records': [{'id': 'ENQ-1001'}, {'id': 'ENQ-1002'}]}}
    assert ai_html.language_problems(design, {'interface_language': 'da'}) == [
        'mobile: the screen must be in Danish as the brief states (<html lang="da">; found en)']
    assert ai_html.plan_problems(design, {'demo_data_plan': 'One enquiry ENQ-1001 for a workshop.'}) == [
        'demo_data: the record ENQ-1002 is not in the brief demo-data plan (ENQ-1001)']
    assert ai_html.plan_problems(design, {'demo_data_plan': 'A workshop enquiry.'}) == []


def test_the_design_prompt_states_the_language_baseline_and_balance_rules():
    value = {**brief('page-1'), 'interface_language': 'da'}
    pages = [{'evidence_id': 'page-1', 'url': 'https://example.com/', 'text': 'x', 'shown_chars': 1, 'total_chars': 1,
              'truncated': False}]
    _, parts = ai_html.design_prompt('Co', 'https://example.com/', pages, value, assets=[], references=[], shots=[])
    text = parts[-1]['text']
    assert 'every visible word in Danish' in text and '<html lang="da">' in text and '--safe-area-top' in text
    assert 'Natural content height' in text and 'next to the information it acts on' in text
    assert 'unused space in a sidebar, is acceptable' in text and 'complete and recognisable' in text
    assert 'empty third' not in text and 'Fill the screen' not in text  # no pressure to eliminate blank space


# ---------------------------------------------------------------- checks
def metrics(**extra):
    return {'compatMode': 'CSS1Compat', 'scrollWidth': 1280, 'scrollHeight': 800, 'texts': [], 'buttons': [],
            'images': [], 'blocks': [], **extra}


def text(txt, size, rect, **extra):
    return {'txt': txt, 'fontSize': size, 'rect': rect, 'visible': True, **extra}


def test_a_boxed_panel_with_an_empty_area_is_a_visual_note_never_a_blocker():
    rows = [text('Line', 16, [40, y, 600, y + 20]) for y in range(100, 760, 40)]
    panels = [{'selector': 'body > :nth-child(1)', 'rect': [32, 88, 678, 776], 'void': 260, 'at': [500, 760],
               'trailing': True},
              {'selector': 'body > :nth-child(2)', 'rect': [702, 88, 1248, 776], 'void': 150, 'at': [400, 550],
               'trailing': False}]
    problems, warnings, facts = mr.layout_check('desktop', metrics(texts=rows, panels=panels), [])
    assert any('x 32-678' in v and 'empty for 260 px' in v and 'normal for a sidebar' in v for v in facts['visual'])
    assert any('x 702-1248' in v and '150 px' in v for v in facts['visual'])
    assert problems == [] and len(facts['panels']) == 2


def test_mostly_small_text_fails_even_above_the_minimum_and_labels_alone_do_not():
    small = [text('A label that is small', 13, [40, y, 600, y + 18]) for y in range(100, 700, 30)]
    problems, _, facts = mr.layout_check('desktop', metrics(texts=small), [])
    assert any('of the visible text is below 14 px' in p for p in problems) and facts['text_below_core_share'] == 1.0
    mixed = small[:4] + [text('Core information shown at a readable size', 16, [40, y, 600, y + 20])
                         for y in range(250, 760, 30)]
    assert not any('below 14 px' in p for p in mr.layout_check('desktop', metrics(texts=mixed), [])[0])


def test_legibility_fixes_lift_undersized_text_and_actions_to_the_minimum_only():
    m = metrics(texts=[text('Tiny', 10, [10, 10, 60, 22], selector='body > :nth-child(1)')],
                buttons=[{'txt': 'Go', 'tag': 'button', 'fontSize': 13, 'rect': [10, 40, 90, 80], 'visible': True,
                          'selector': 'body > :nth-child(2)'}])
    _, _, facts = mr.layout_check('desktop', m, [])
    css, notes = mr.layout_rules(facts['fixes'])
    assert 'body > :nth-child(1){font-size:12px!important}' in css
    assert 'body > :nth-child(2){font-size:16px!important}' in css and all('text unchanged' in n for n in notes)
    many = [{'kind': 'min-text', 'selector': f'body > :nth-child({i})', 'px': 12} for i in range(1, 30)]
    assert mr.layout_rules(many) == ('', [])  # small throughout: a design change, not a patch


# ---------------------------------------------------------------- the readable email crop
def test_the_focus_crop_grows_from_the_action_never_slices_a_line_and_follows_the_card():
    action, total, far = [700, 600, 1240, 650], [700, 500, 1240, 530], [40, 100, 300, 130]
    lines = [[700, y, 1240, y + 22] for y in range(300, 760, 34)] + [action, total, far]
    crop = mr.focus_crop([far, total], anchor=action, panels=[{'rect': [690, 90, 1250, 780]}], others=lines)
    x, y, w, h = crop
    assert x <= 690 - 0 and x + w >= 1250 - 24 and w >= 640 and h <= mr.FOCUS_HEIGHT[1]
    assert y <= total[1] and y + h >= action[3]
    for r in lines:
        if r[2] > x and r[0] < x + w:
            assert not (r[1] < y < r[3]) and not (r[1] < y + h < r[3]), r
    assert mr.focus_crop([]) is None
    # A tall element holding a stray text node is not a line: it never drags the crop away from the main action.
    tall = [690, 107, 1250, 668]
    x, y, w, h = mr.focus_crop([total], anchor=action, panels=[{'rect': [690, 90, 1250, 780]}], others=lines + [tall])
    assert y <= action[1] and y + h >= action[3]


def test_the_desktop_email_picture_is_one_composite_with_the_readable_crop():
    page, (width, height) = mr.email_desktop_html([600, 300, 640, 320])
    assert width == mr.EMAIL_SLOTS['desktop'] and '/shots/showcase.png' in page and '/shots/desktop.png' in page
    assert height > round((mr.showcase_bounds()[3] - mr.showcase_bounds()[1]) * width /
                          (mr.showcase_bounds()[2] - mr.showcase_bounds()[0]))
    assert mr.email_width(640) == 584 and mr.email_width(340) == 284
    plain, (_, short) = mr.email_desktop_html(None)
    assert '/shots/desktop.png' not in plain and short < height


# ---------------------------------------------------------------- server-side check state and selection
def test_check_state_and_selection_come_from_the_server_and_agree_with_approval(html_ai, ledger, monkeypatch):
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    one = client.get(f'/api/ai/concepts/{generation}/1')
    assert one['check_status']['state'] == 'not_applicable' and one['selection']['selectable'] is False
    holder['provider'] = FakeProvider([html_design()], served=LITE)
    assert mockups(client, generation, lead)['result']['status'] == 'complete'
    two = client.get(f'/api/ai/concepts/{generation}/2')
    assert two['check_status'] == {'state': 'passed', 'current_validator': mr.VALIDATOR, 'checked_by': mr.VALIDATOR,
                                   'problems': 0, 'visual_notes': [], 'visual_notes_sha256': None}
    assert two['selection'] == {'selectable': True, 'blockers': [], 'acknowledgment_required': False}
    monkeypatch.setattr(mr, 'VALIDATOR', 'html-checks-next')
    stale = client.get(f'/api/ai/concepts/{generation}/2')
    assert stale['check_status']['state'] == 'stale' and stale['check_status']['current_validator'] == 'html-checks-next'
    assert stale['selection']['selectable'] is False and 'Render again' in stale['selection']['blockers'][0]
    status, refused, _ = client.request('POST', f'/api/ai/concepts/{generation}/2/approval',
                                        {'action': 'approve', 'operator': 'Test reviewer',
                                         'manifest_sha256': two['manifest_sha256']})
    assert status == 400 and 'Render again' in refused['error']
    # A revision whose checks failed under the current rules is "failed", never selectable.
    monkeypatch.setattr(mr, 'VALIDATOR', two['check_status']['current_validator'])
    holder['provider'] = FakeProvider([html_design(mobile=html_design()['mobile_html'].replace(
        'Send request</button>', 'Send request</button><p style="font-size:10px" data-fake-overflow>x</p>'))] * 2,
        served=LITE)
    failed = mockups(client, generation, lead)
    number = failed['result']['revision']
    revision = client.get(f'/api/ai/concepts/{generation}/{number}')
    assert revision['check_status']['state'] == 'failed' and revision['check_status']['problems'] > 0
    assert revision['selection']['selectable'] is False


# ---------------------------------------------------------------- email headings
def test_signed_pairs_use_plain_headings_and_earlier_records_still_verify(monkeypatch):
    assets = [{'filename': 'desktop.png', 'cid': 'd', 'alt': 'Desktop (demo data)'},
              {'filename': 'mobile.png', 'cid': 'm', 'alt': 'Mobile (demo data)'}]
    new = visual_email._pictures(assets, 300, visual_email.PAIR_LABELS)
    old = visual_email._pictures(assets, 300)
    assert 'Desktop view' in new and 'Mobile view' in new and 'readable detail' not in new
    assert 'Desktop concept / overview' in old  # the unsigned/legacy presentations keep their bytes
    monkeypatch.setattr(signature, 'signed_html', lambda body, a, sig, intro=None, style=None, canvas=None,
                        labels=None: visual_email._pictures(a, 300, labels or visual_email.PAIR_LABELS))
    assert signature.is_signed_html(new, 'b', assets, None) and signature.is_signed_html(old, 'b', assets, None)
    assert not signature.is_signed_html(new.replace('Desktop view', 'Something else'), 'b', assets, None)


# ---------------------------------------------------------------- held messages without send approval
def test_prepare_held_materializes_exact_messages_without_any_send_approval(ledger):
    batch = json.loads(open(render(ledger)['batch_file'], encoding='utf-8').read())
    tampered = json.loads(json.dumps(batch))
    tampered['messages'][0]['subject'] = 'Edited after review'
    assert mailer.prepare_held(ledger.path, tampered, 'Test reviewer', 'Held for inspection',
                               [EMAILS[0]])['results'][0]['result'] == 'changed_since_review'
    made = mailer.prepare_held(ledger.path, batch, 'Test reviewer', 'Held for inspection', [EMAILS[0]])
    assert [x['result'] for x in made['results']] == ['held'] and made['emails_sent'] == 0
    assert made['approved_to_send'] == 0
    outbox = made['results'][0]['outbox_id']
    assert [r['state'] for r in query(ledger, select(s.outbox))] == ['held']
    assert query(ledger, select(s.mailer_approvals)) == [] and query(ledger, select(s.gmail_authorizations)) == []
    assert query(ledger, select(s.final_message_reviews)) == []
    again = mailer.prepare_held(ledger.path, batch, 'Test reviewer', 'Held for inspection', [EMAILS[0]])
    assert again['results'][0]['result'] == 'already_held' and again['results'][0]['outbox_id'] == outbox
    statuses = {m['to']: m['status'] for m in mailer.status(ledger.path, 'batch-1')['campaigns']['batch-1']['messages']}
    assert statuses == {EMAILS[0]: 'pending_approval'}  # never sendable without the separate approval
    from app import dashboard_views as views
    data = views.message_mime(ledger.path, outbox)
    import hashlib
    assert hashlib.sha256(data).hexdigest() == made['results'][0]['final_message_sha256']
    # The separate approval still works on the same held message afterwards.
    approved = mailer.approve(ledger.path, batch, 'Synthetic operator', 'Approved', [EMAILS[0]])
    assert approved['results'][0]['outbox_id'] == outbox and approved['results'][0]['result'] == 'approved'


def test_the_dashboard_prepares_held_messages_and_exports_the_exact_eml(board, ledger):  # noqa: F811
    client = board()
    folder = ledger.root / 'output/mailer-inputs'
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'sender-batch-1.json').write_text(json.dumps(ledger.sender), encoding='utf-8')
    rendered = run(client, '/api/batches', {'campaign': 'batch-1', 'sender': 'sender-batch-1.json',
                                            'packages': [ledger.packages[EMAILS[0]]]})
    name = rendered['result']['batch']
    batch = next(b for b in client.get('/api/batches')['batches'] if b['batch'] == name)
    status, value, _ = client.request('POST', f'/api/batches/{name}/hold',
                                      {'expected_sha256': '0' * 64, 'reviewer': 'R', 'statement': 'S'})
    assert status == 409
    job = run(client, f'/api/batches/{name}/hold', {'expected_sha256': batch['batch_sha256'], 'reviewer': 'Test reviewer',
                                                    'statement': 'Held for inspection', 'idempotency_key': 'hold-request-1'})
    assert job['state'] == 'succeeded', job
    outbox = job['result']['results'][0]['outbox_id']
    message = client.get(f'/api/outbox/{outbox}')
    assert message['outbox_state'] == 'held' and message['approvals'] == [] and message['integrity'] == 'verified'
    assert message['source']['package_id'] == ledger.packages[EMAILS[0]]
    assert message['source']['final_message_approved'] is False
    code, data, headers = client.request('GET', f'/api/outbox/{outbox}/mime?download=eml')
    assert code == 200 and headers.getheader('Content-Type') == 'message/rfc822' and 'attachment' in headers.getheader('Content-Disposition')
    import hashlib
    assert hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest() == message['exact']['mime_sha256']


def test_saving_a_brief_with_an_empty_picture_list_removes_the_parent_pictures(html_ai, ledger):  # noqa: F811
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    data = png(64, 48)
    status, asset, _ = client.request('PUT', '/api/ai/assets?label=Reference&source=Synthetic%20test%20picture', raw=data)
    assert status == 200, asset
    value = client.get(f'/api/ai/concepts/{generation}/1')['brief']
    kept = client.post(f'/api/ai/concepts/{generation}/1/brief',
                       {'brief': value, 'operator': 'Test reviewer', 'reference_asset_ids': [asset['asset_id']]})
    assert client.get(f"/api/ai/concepts/{generation}/{kept['revision']}")['request']['reference_asset_ids'] == [asset['asset_id']]
    inherited = client.post(f"/api/ai/concepts/{generation}/{kept['revision']}/brief", {'brief': value, 'operator': 'Test reviewer'})
    assert client.get(f"/api/ai/concepts/{generation}/{inherited['revision']}")['request']['reference_asset_ids'] == [asset['asset_id']]
    removed = client.post(f"/api/ai/concepts/{generation}/{inherited['revision']}/brief",
                          {'brief': value, 'operator': 'Test reviewer', 'reference_asset_ids': []})
    assert client.get(f"/api/ai/concepts/{generation}/{removed['revision']}")['request']['reference_asset_ids'] == []


def test_request_free_runs_neither_count_nor_are_refused_by_the_daily_limits(tmp_path):
    config = {'limits': {'max_runs_per_day': 2, 'max_cost_usd_per_run': 0.5, 'max_cost_usd_per_day': 1.0}}
    generation = '00000000-0000-4000-8000-000000000001'
    for number in range(1, 6):  # five "render again" runs: no request possible, none counted, none refused
        run_id = ai_mockups.claim_run(tmp_path, config, requests_possible=False)
        ai_mockups.finish_run(tmp_path, run_id, generation, number, 0.0, 0)
    assert ai_mockups.daily_usage(tmp_path, config) == {'runs': 0, 'estimated_usd': 0.0}
    live = ai_mockups.claim_run(tmp_path, config)  # in flight: counted with its full reservation
    assert ai_mockups.daily_usage(tmp_path, config) == {'runs': 1, 'estimated_usd': 0.5}
    ai_mockups.finish_run(tmp_path, live, generation, 6, 0.03, 2)
    refused = ai_mockups.claim_run(tmp_path, config)
    ai_mockups.finish_run(tmp_path, refused, generation, 7, 0.0, 0)  # refused by the cap: sent nothing
    assert ai_mockups.daily_usage(tmp_path, config) == {'runs': 1, 'estimated_usd': 0.03}
    ai_mockups.finish_run(tmp_path, ai_mockups.claim_run(tmp_path, config), generation, 8, 0.03, 1)
    with pytest.raises(ValueError, match='ai_daily_limit'):
        ai_mockups.claim_run(tmp_path, config)
    ai_mockups.claim_run(tmp_path, config, requests_possible=False)  # rendering again still works at the limit


def test_a_manual_repair_stays_marked_when_it_is_rendered_again(html_ai, ledger):  # noqa: F811
    client, holder, lead, page = html_ai
    generation = brief_revision(client, holder, lead, page)
    holder['provider'] = FakeProvider([html_design()], served=LITE)
    assert mockups(client, generation, lead)['result']['status'] == 'complete'
    design = ai_mockups.load_revision(ledger.root, generation, 2)['design']
    repaired = design['desktop_html'].replace('h1{font-size:32px}', 'h1{font-size:34px}')
    params = {'stage': 'render', 'lead_id': lead, 'generation_id': generation, 'parent_revision': 2,
              'operator': 'Test reviewer', 'manual_repair': {'desktop_html': repaired, 'mobile_html': design['mobile_html'],
                                                             'note': 'Larger heading.'}}
    record = ai_mockups.run_generation(ledger.path, ledger.root, params, ai_mockups._OperatorProvider(),
                                       ai_mockups.ai_provider.load_config(ledger.root),
                                       lambda *a, **k: None, lambda: False, operator='Test reviewer',
                                       renderer=holder['renderer'])
    three = client.get(f"/api/ai/concepts/{generation}/{record['revision']}")
    assert three['checks']['correction']['manual_repair']['from_revision'] == 2
    listed = next(g for g in client.get(f'/api/ai/concepts?lead_id={lead}')['concepts'] if g['generation_id'] == generation)
    assert next(r for r in listed['revisions'] if r['revision'] == record['revision'])['manual_repair'] is True
    again = run(client, '/api/ai/concepts', {'stage': 'render', 'lead_id': lead, 'generation_id': generation,
                                             'parent_revision': record['revision']})
    four = client.get(f"/api/ai/concepts/{generation}/{again['result']['revision']}")
    marked = four['checks']['correction']['manual_repair']
    assert marked['from_revision'] == 2 and marked['recorded_in_revision'] == record['revision'] and marked['diffs'] == []
    assert 'manual repair' in four['checks']['correction']['chosen'] and four['calls'] == []
