"""Official website pictures in proposal mockups (app/site_images.py) and the classification and recovery of skipped
contacts. A stand-in broker serves synthetic pages and pictures: no network. Pictures are re-encoded by the real
isolated raster worker where a test needs stored assets."""
from email import policy as email_policy
from email.parser import BytesParser
import json
import random
import struct
import time
import zlib
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import ai_html, automation, raster, schema as s, site_images
from app.capture_net import Broker, CaptureBlocked, CaptureSettings
from app.db import make_engine
from test_automation import CAMPAIGN, POLICY, clock, drive, world  # noqa: F401 - fixtures
from test_mailer import EMAILS, ledger, query  # noqa: F401 - fixtures
from test_visual_email import fonts  # noqa: F401 - fixture

SITE = 'https://furniture-maker.biz/'
PAGE = """<!doctype html><html><head><title>Our furniture</title>
<meta property="og:image" content="/media/og-cover.jpg"><meta property="og:title" content="Furniture Maker">
<script>var img = '<img src="/media/script.jpg">';</script></head><body>
<header><img src="/media/logo.png" alt="Furniture Maker logo"><nav><img src="/icons/facebook.png" alt=""></nav></header>
<main><h2>Dining collection</h2>
<figure><img src="/media/walnut-table-300x200.jpg" srcset="/media/walnut-table-300x200.jpg 300w, /media/walnut-table.jpg 1200w"
  alt="Walnut dining table" width="600" height="400"><figcaption>Hand-finished walnut dining table</figcaption></figure>
<a href="/chairs" title="Oak chairs"><img data-src="https://cdn.shopify.com/s/files/oak-chair.jpg" alt=""> Oak chair set</a>
<picture><source srcset="/media/sofa-800.webp 800w, /media/sofa-1600.webp 1600w"><img src="/media/sofa-400.jpg" alt="IMG_2041"></picture>
<img src="https://tracker.example.net/pixel.gif" width="1" height="1">
<img src="https://unrelated-host.biz/stock/photo.jpg" alt="Stock photo">
<img src="/media/badge.svg" alt="Award">
<img src="data:image/png;base64,AAAA" alt="inline">
</main><footer><img src="/media/payment-visa.png" alt="Visa"></footer></body></html>"""


def png(width, height, colour=(120, 90, 60)):
    """A valid RGB PNG of the given size (synthetic product photo)."""
    noise = random.Random(width * 7919 + height + sum(colour))  # photo-like detail: compresses like a photo
    raw = zlib.compress(b''.join(b'\x00' + bytes(min(255, c + noise.randrange(40)) for _ in range(width) for c in colour)
                                 for _ in range(height)))
    chunk = lambda kind, data: struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', raw) + chunk(b'IEND', b''))


class FakeBroker:
    """Serves synthetic pages and pictures by URL; anything else is refused like the real broker would."""

    def __init__(self, files):
        self.files, self.requests = files, []

    def fetch(self, url, *, resource='document'):
        self.requests.append((url, resource))
        if url not in self.files:
            raise CaptureBlocked('network_error')
        status, kind, body = self.files[url]
        return SimpleNamespace(status=status, headers={'content-type': kind}, body=body)


def site_files(page=PAGE):
    big = png(640, 480)
    return {SITE: (200, 'text/html', page.encode()),
            SITE + 'media/walnut-table.jpg': (200, 'image/png', big),
            'https://cdn.shopify.com/s/files/oak-chair.jpg': (200, 'image/png', png(500, 500, (90, 80, 70))),
            SITE + 'media/sofa-1600.webp': (200, 'image/png', png(800, 400, (60, 60, 90))),
            SITE + 'media/og-cover.jpg': (200, 'image/png', png(1200, 630, (10, 10, 10)))}


# ---------------------------------------------------------------- finding pictures
def test_only_the_businesss_own_product_pictures_are_candidates():
    items, title = site_images.parse(PAGE, SITE)
    chosen, refused = site_images.candidates([{**i, 'page_url': SITE, 'page_title': title} for i in items], SITE)
    urls = [c['url'] for c in chosen]
    assert title == 'Our furniture' and SITE + 'media/script.jpg' not in urls  # script text is never parsed
    assert urls[:3] == [SITE + 'media/walnut-table.jpg', 'https://cdn.shopify.com/s/files/oak-chair.jpg',
                        SITE + 'media/sofa-1600.webp']
    assert urls[-1] == SITE + 'media/og-cover.jpg'  # og:image only as a last resort
    reasons = {r['url']: r['reason'] for r in refused}
    assert 'logo' in reasons[SITE + 'media/logo.png'] and 'logo' in reasons[SITE + 'icons/facebook.png']
    assert reasons['https://tracker.example.net/pixel.gif'] == 'not a photo format'
    assert reasons['https://unrelated-host.biz/stock/photo.jpg'].startswith('not on the website')
    assert reasons[SITE + 'media/badge.svg'] == 'not a photo format' and 'logo' in reasons[SITE + 'media/payment-visa.png']
    table = chosen[0]
    assert table['texts']['caption'] == 'Hand-finished walnut dining table' and table['heading'] == 'Dining collection'
    assert site_images.label_for(table, 'Furniture Maker', title) == ('Hand-finished walnut dining table', True)
    chair = chosen[1]
    assert site_images.label_for(chair, 'Furniture Maker', title) == ('Oak chair set', True)  # its link text
    sofa = chosen[2]  # "IMG_2041" is a file name, not a description: no name is invented
    assert site_images.label_for(sofa, 'Furniture Maker', title) == ('photo on their website (Our furniture)', False)


def test_a_wordpress_thumbnail_is_replaced_by_its_full_size_original_first():
    thumb = 'https://shop.biz/wp-content/uploads/2017/01/Lathe-Turning-150x150.jpg'
    assert site_images.variants(thumb) == ['https://shop.biz/wp-content/uploads/2017/01/Lathe-Turning.jpg', thumb]
    assert site_images.variants('https://shop.biz/media/table-150x150.jpg') == ['https://shop.biz/media/table-150x150.jpg']
    files = {SITE: (200, 'text/html', b'<img src="/wp-content/uploads/2017/01/lathe-150x150.jpg" alt="Large part turning">'),
             SITE + 'wp-content/uploads/2017/01/lathe-150x150.jpg': (200, 'image/png', png(150, 150)),
             SITE + 'wp-content/uploads/2017/01/lathe.jpg': (200, 'image/png', png(900, 600))}
    adder = lambda root, data, label, source, **k: {'asset_id': 'a' * 32, 'label': label}
    result = site_images.collect(None or __import__('tempfile').mkdtemp(), {'id': 'l', 'company': 'C', 'website': SITE},
                                 [{'url': SITE}], broker_factory=lambda site: FakeBroker(files), adder=adder)
    assert [(a['label'], a['image_url']) for a in result['assets']] == [
        ('Large part turning', SITE + 'wp-content/uploads/2017/01/lathe.jpg')]


def test_collection_validates_records_provenance_and_never_raises(tmp_path):
    stored = []

    def adder(root, data, label, source, private_review_only, lead_id, provenance):
        stored.append({'label': label, 'source': source, 'private': private_review_only, 'lead_id': lead_id,
                       'provenance': provenance})
        return {'asset_id': f'{len(stored):032x}', 'label': label}

    files = site_files()
    files[SITE + 'media/walnut-table.jpg'] = (200, 'image/png', png(120, 90))  # too small: refused, next one used
    broker = FakeBroker(files)
    lead = {'id': 'lead-1', 'company': 'Furniture Maker', 'website': SITE}
    result = site_images.collect(tmp_path, lead, [{'url': SITE, 'evidence_id': 'e1'}],
                                 broker_factory=lambda site: broker, adder=adder, now=1_800_000_000)
    assert [a['label'] for a in result['assets']] == ['Oak chair set', 'photo on their website (Our furniture)',
                                                      'photo on their website (Our furniture)']
    first = stored[0]
    assert first['lead_id'] == 'lead-1' and first['private'] is False
    assert first['provenance']['kind'] == 'official_website' and first['provenance']['relation'] == 'cdn'
    assert first['provenance']['page_url'] == SITE and first['provenance']['named'] is True
    assert 'Used only in proposals to this business' in first['source']
    audit = json.loads(open(result['audit'], encoding='utf-8').read())
    assert any('too small' in d.get('error', '') for d in audit['downloads'])
    assert all(resource in ('document', 'image') for _, resource in broker.requests)
    # Nothing usable: an empty result with a note, never an exception (the contact is not skipped for it).
    empty = site_images.collect(tmp_path, lead, [{'url': SITE, 'evidence_id': 'e1'}],
                                broker_factory=lambda site: FakeBroker({}), adder=adder)
    assert empty['assets'] == [] and 'typography only' in empty['note']
    broken = site_images.collect(tmp_path, lead, [{'url': SITE, 'evidence_id': 'e1'}],
                                 broker_factory=lambda site: (_ for _ in ()).throw(RuntimeError('boom')), adder=adder)
    assert broken['assets'] == [] and 'unavailable' in broken['note']


def test_a_real_broker_refuses_private_addresses_and_cross_site_pages():
    broker = Broker(SITE, CaptureSettings(), resolver=lambda host, port, timeout: ['10.0.0.5'],
                    transport=lambda *a: pytest.fail('never connects'))
    with pytest.raises(CaptureBlocked):
        site_images._fetch(broker, SITE + 'media/walnut-table.jpg', 'image')
    with pytest.raises(CaptureBlocked, match='cross_site_document'):
        site_images._fetch(broker, 'https://other-business.biz/', 'document')


def test_stored_pictures_are_re_encoded_lead_scoped_and_carry_their_provenance(tmp_path):
    try:
        raster.normalize_image(png(300, 200), [(300, 200)])
    except raster.RendererUnavailable:
        pytest.skip('the optional raster renderer is not installed')
    lead = {'id': 'lead-1', 'company': 'Furniture Maker', 'website': SITE}
    result = site_images.collect(tmp_path, lead, [{'url': SITE, 'evidence_id': 'e1'}],
                                 broker_factory=lambda site: FakeBroker(site_files()))
    assert len(result['assets']) == 3
    record, data = ai_html.load_asset(tmp_path, result['assets'][0]['asset_id'])
    assert record['provenance']['image_url'] == SITE + 'media/walnut-table.jpg' and not record['private_review_only']
    assert data.startswith(b'\x89PNG') and record['original']['sha256'] == record['provenance']['original_sha256']
    with pytest.raises(ValueError, match='ai_asset_other_business'):
        ai_html.assets_for(tmp_path, [record['asset_id']], lead_id='another-lead')
    # A second collection reuses the stored pictures instead of duplicating them.
    again = site_images.collect(tmp_path, lead, [{'url': SITE, 'evidence_id': 'e1'}],
                                broker_factory=lambda site: FakeBroker(site_files()))
    assert [a['asset_id'] for a in again['assets']] == [a['asset_id'] for a in result['assets']]


# ---------------------------------------------------------------- design rules and checks
def test_the_designer_is_told_what_each_official_picture_may_claim():
    named = {'asset_id': 'a' * 32, 'width': 600, 'height': 400, 'label': 'Walnut dining table',
             'provenance': {'kind': 'official_website', 'named': True}}
    unnamed = {**named, 'asset_id': 'b' * 32, 'label': 'photo on their website (Home)',
               'provenance': {'kind': 'official_website', 'named': False}}
    assert ai_html.official_label(named) == 'official photo (PRODUCT) from their website, shown on their page as ' \
                                            '"Walnut dining table"'
    assert 'give it none' in ai_html.official_label(unnamed)
    assert 'never a demo-data name' in ai_html.OFFICIAL_PICTURES and 'SAME pictures' in ai_html.OFFICIAL_PICTURES
    assert 'object-fit: contain' in ai_html.HTML_FORMAT


def metrics_with(images):
    return {'images': images}


def test_desktop_and_mobile_must_show_the_same_pictures_and_crops_are_noted():
    a, b = '/assets/' + 'a' * 32 + '.png', '/assets/' + 'b' * 32 + '.png'
    image = lambda src, rect=(0, 0, 300, 200), natural=(600, 400), fit='contain': {
        'src': src, 'rect': list(rect), 'natural': list(natural), 'objectFit': fit, 'loaded': True, 'visible': True}
    visual = []
    problems = ai_html.picture_problems({'desktop': metrics_with([image(a)]), 'mobile': metrics_with([image(a), image(b)])},
                                        {a, b}, visual)
    assert problems == [f'mobile: the picture {b} is not used on desktop; show the same products in both views']
    assert visual == []
    visual = []
    assert ai_html.picture_problems({'desktop': metrics_with([image(a, rect=(0, 0, 300, 300), fit='cover')]),
                                     'mobile': metrics_with([image(a)])}, {a}, visual) == []
    assert visual and 'cropped to about 67%' in visual[0]  # a 3:2 photo in a square frame loses a third
    # The business's own equipment photo captioned as a customer's CAD attachment (seen in a real preview): refused.
    caption = {'txt': 'Attached CAD Drawing Reference', 'rect': [310, 20, 480, 40], 'visible': True}
    far = {'txt': 'Upload your drawing on the next page', 'rect': [10, 700, 300, 720], 'visible': True}
    found = ai_html.picture_problems({'desktop': {'images': [image(a)], 'texts': [caption, far]},
                                      'mobile': metrics_with([image(a)])}, {a}, [])
    assert len(found) == 1 and 'presented as "Attached"' in found[0]
    assert ai_html.picture_problems({'desktop': {'images': [image(a)], 'texts': [far]},
                                     'mobile': metrics_with([image(a)])}, {a}, []) == []


# ---------------------------------------------------------------- the whole automatic workflow
def test_official_pictures_reach_the_design_and_the_email_embeds_the_finished_mockups(world):  # noqa: F811
    try:
        raster.normalize_image(png(300, 200), [(300, 200)])
    except raster.RendererUnavailable:
        pytest.skip('the optional raster renderer is not installed')
    ledger = world['ledger']
    dashboard, client = world['start']()
    lead_id = world['leads'][EMAILS[0]]
    from app.dashboard_workflow import lead_evidence
    page = lead_evidence(ledger.path, lead_id)['pages'][0]
    url = page['final_url'] or page['source_url']
    host = url.split('://', 1)[0] + '://' + url.split('://', 1)[1].split('/', 1)[0] + '/'
    files = {url: (200, 'text/html', PAGE.replace('/media/', host + 'media/').encode()),
             host + 'media/walnut-table.jpg': (200, 'image/png', png(640, 480)),
             host + 'media/sofa-1600.webp': (200, 'image/png', png(800, 400, (60, 60, 90)))}
    dashboard.site_image_broker = lambda site: FakeBroker(files)
    client.post('/api/automation', {**POLICY, 'lead_ids': [lead_id]})
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    drive(dashboard, 2_000_000_000.0)
    lead = dashboard.automation.lead(CAMPAIGN, lead_id)
    assert lead['status'] == 'sent', lead
    assert [p['label'] for p in lead['data']['site_images']][:1] == ['Hand-finished walnut dining table']
    design_call = next(c for c in world['provider'].calls
                       if any('OFFICIAL PICTURES' in p.get('text', '') for p in c['parts']))
    assert sum(1 for p in design_call['parts'] if 'png' in p) >= len(lead['data']['site_images'])
    concept = next((ledger.root / 'output/ai-concepts').glob(lead['data']['generation_id'] + '/revisions/*/request.json'))
    requests = [json.loads(p.read_text()) for p in concept.parent.parent.glob('*/request.json')]
    assert any(r.get('asset_ids') == [a['asset_id'] for a in lead['data']['site_images']] for r in requests)
    from app.dashboard_views import message_mime
    mime = BytesParser(policy=email_policy.default).parsebytes(message_mime(ledger.path, lead['data']['outbox_id']))
    pictures = [p for p in mime.walk() if p.get_content_type() == 'image/png']
    html = next(p for p in mime.walk() if p.get_content_type() == 'text/html').get_content()
    assert pictures and all(p['Content-ID'] for p in pictures) and 'cid:' in html
    assert 'src="http' not in html and url not in html  # nothing is loaded from the website by the recipient


# ---------------------------------------------------------------- skipped contacts: reasons and recovery
def add_capture(ledger, lead_id, errors):  # noqa: F811
    """A later capture of a lead whose pages were all refused (synthetic ledger rows)."""
    engine = make_engine('sqlite:///' + str(ledger.path))
    now = int(time.time()) + 10
    try:
        with engine.begin() as conn:
            job = 'job-' + lead_id[:8]
            revision = conn.execute(select(s.leads.c.revision).where(s.leads.c.id == lead_id)).scalar_one()
            conn.execute(s.jobs.insert().values(id=job, lead_id=lead_id, stage='website_capture', lead_revision=revision,
                                                generation=9, state='completed', attempts=1, max_attempts=3,
                                                next_run_at=now, created_at=now))
            conn.execute(s.capture_requests.insert().values(job_id=job, cache_key=(lead_id.replace('-', '') * 2)[:64], generation=9,
                                                            website_url='https://x.biz/', settings_json='{}',
                                                            pilot_sha256='0' * 64, pilot_record=2))
            conn.execute(s.captures.insert().values(id='cap-' + lead_id[:8], job_id=job, lead_id=lead_id,
                                                    lead_revision=revision, created_at=now, status='blocked',
                                                    error='', manifest_path='', manifest_sha256='0' * 64,
                                                    network_json='{}'))
            for i, (viewport, error) in enumerate(zip(('desktop', 'mobile'), errors)):
                conn.execute(s.evidence.insert().values(
                    id=f'ev-{lead_id[:8]}-{i}', capture_id='cap-' + lead_id[:8], source_url='https://x.biz/',
                    final_url='https://x.biz/', viewport=viewport, width=1, height=1, captured_at=now, status='blocked',
                    http_status=None, title='', visible_text='', text_path='', text_sha256='0' * 64,
                    screenshot_path='', screenshot_sha256='0' * 64, error=error))
    finally:
        engine.dispose()


def test_skips_are_classified_and_only_recoverable_ones_are_requeued(world):  # noqa: F811
    ledger = world['ledger']
    dashboard, client = world['start']()
    ids = [world['leads'][e] for e in EMAILS]
    client.post('/api/automation', {**POLICY, 'lead_ids': ids})
    add_capture(ledger, ids[1], ['response_size_limit', 'response_size_limit'])
    add_capture(ledger, ids[2], ['timeout', 'response_size_limit'])
    reasons = {ids[0]: 'website capture refused or failed: Capture verification is stale. Run `python -m app '
                       'capture-doctor --verify` again.',
               ids[1]: 'no usable website evidence (the capture found no readable HTTP 200 page)',
               ids[2]: 'no usable website evidence (the capture found no readable HTTP 200 page)'}
    store = dashboard.automation
    for lead_id, reason in reasons.items():
        store.update_lead(CAMPAIGN, lead_id, status='skipped', stage='evidence', reason=reason)
    store.set_run(CAMPAIGN, state='paused')
    report = {x['lead_id']: x for x in automation.skip_report(store, ledger.path, CAMPAIGN)}
    assert report[ids[0]]['kind'] == 'capture_unavailable' and report[ids[0]]['recoverable']
    assert report[ids[1]]['kind'] == 'website_too_large' and report[ids[1]]['recoverable']
    # No usable page and an imported record without industry or research notes: recoverable once those are imported.
    assert report[ids[2]]['kind'] == 'needs_evidence' and report[ids[2]]['recoverable']
    done = client.post(f'/api/automation/{CAMPAIGN}/requeue', {'operator': 'Synthetic owner', 'execute': True})
    assert sorted(x['lead_id'] for x in done['requeued']) == sorted(ids[:2])
    assert done['not_requeued'][0]['lead_id'] == ids[2]
    assert done['not_requeued'][0]['blockers'][0].startswith('still needs evidence')
    assert done['run_state'] == 'paused'  # a pause is never lifted by recovery
    lead = store.lead(CAMPAIGN, ids[0])
    assert lead['stage'] == 'check' and lead['status'] == 'pending' and lead['data']['requeued'][0]['kind'] == \
        'capture_unavailable'
    assert store.lead(CAMPAIGN, ids[2])['status'] == 'skipped'
    with pytest.raises(ValueError, match='automation_requeue_kind_invalid'):
        automation.requeue_skipped(store, ledger.path, CAMPAIGN, 'Synthetic owner', kinds=['design_problem'])


def test_a_demo_contact_gets_a_clear_reason_and_is_never_recoverable(db, csv_file, lead, tmp_path):
    from app.campaigns import create_campaign
    from app.capture import enqueue_captures
    from app.importer import import_csv
    demo = {**lead, 'company': 'Demo Works', 'email': 'sales@demo-works.example.com',
            'website': 'https://demo-works.example.com'}
    path = csv_file([demo])
    import_csv(db, path)
    create_campaign(db, 'demo-campaign', ['US'], 'Operator', 'Synthetic campaign evidence', root=tmp_path)
    # A one-row file, as an automatic campaign writes it for each contact.
    with pytest.raises(ValueError, match='capture_website_refused: .*reserved example or test domain'):
        enqueue_captures(db, path, 1, campaign='demo-campaign')
    with db.connect() as conn:
        row = conn.execute(select(s.leads)).mappings().one()
        kind, label, recoverable = automation.classify_skip(conn, {'reason': 'website capture refused or failed: x'}, row)
    assert (kind, recoverable) == ('demo_contact', False) and 'reserved' in label


def test_a_large_builder_homepage_fits_the_capture_limits():
    assert CaptureSettings().max_response_bytes == 4 * 1024 * 1024
    page = b'<html>' + b'x' * (2_200_000) + b'</html>'
    responses = {SITE + 'robots.txt': SimpleNamespace(status=404, headers={}, body=b''),
                 SITE: SimpleNamespace(status=200, headers={'content-type': 'text/html'}, body=page)}
    broker = Broker(SITE, CaptureSettings(), resolver=lambda host, port, timeout: ['93.184.216.34'],
                    transport=lambda url, address, timeout, limit: responses[url])
    assert len(broker.fetch(SITE).body) == len(page)  # 2.2 MB (a Wix homepage) was over the earlier 2 MiB limit
