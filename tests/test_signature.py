from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import Path
import struct
import zlib

import pytest

from app import identity, materialization as m, message_review as review, signature, visual_email
from app.raster import sha
from test_concepts import concept, pilot, snapshot
from test_materialization import approved_package, configured
from test_message_review import decide, hashes, revise
from test_visual_email import fonts, stored_payload, visual_config


def synthetic_png(value=100):
    def chunk(kind, data):
        return struct.pack('!I', len(data)) + kind + data + struct.pack('!I', zlib.crc32(kind + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!2I5B', 8, 2, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress((b'\0' + bytes([value, 20, 30]) * 8) * 2)) + chunk(b'IEND', b''))


@pytest.fixture
def signed_config(configured, tmp_path):
    path = tmp_path / 'data/email-signature/synthetic.png'
    path.parent.mkdir(parents=True)
    path.write_bytes(synthetic_png())
    return {**configured, 'signature': {'path': 'data/email-signature/synthetic.png', 'sha256': sha(path.read_bytes())}}


def materialize(db, package, config, root):
    result = m.materialize_email(db, package['package_id'], package['approval_id'], config, root=root)
    assert result['created'], result
    return result


class Markup(HTMLParser):
    def __init__(self):
        super().__init__(); self.images = []; self.links = []; self.text = ''
    def handle_starttag(self, tag, attrs):
        if tag == 'img': self.images.append(dict(attrs))
        if tag == 'a': self.links.append(dict(attrs))
    def handle_data(self, data):
        self.text += data


@pytest.mark.parametrize('visual', [False, True])
def test_signature_mime_and_review_are_separate_from_concepts_and_footer(
        db, approved_package, signed_config, tmp_path, visual, request):
    # Signature-only coverage must also run when the optional rasterizer is absent.
    base = request.getfixturevalue('visual_config')[0] if visual else signed_config
    config = {**base, 'signature': signed_config['signature']}
    created = materialize(db, approved_package[0], config, tmp_path)
    payload = stored_payload(db, created['outbox_id'])
    view = review.revision_view(db, created['outbox_id'], root=tmp_path)
    assert len(view['included_assets']) == (2 if visual else 0)
    assert view['included_signature']['filename'] == 'signature.png'
    assert 'data_base64' not in view['message']['signature']
    assert view['review_state'] == 'pending' and not view['sendable']
    assert view['footer']['postal_address'] == config['postal_address']
    assert view['readiness']['image_handling']['visual_email_complete'] == visual
    message = BytesParser(policy=policy.default).parsebytes(m.mime_bytes(payload))
    plain, related = list(message.iter_parts())
    assert signature.contact_text() in plain.get_content().replace('\r\n', '\n')
    body, *images = list(related.iter_parts())
    assert len(images) == (3 if visual else 1)
    assert images[-1].get_filename() == 'signature.png'
    assert images[-1].get_payload(decode=True) == synthetic_png()
    cids = [part['Content-ID'].strip('<>') for part in images]
    assert len(cids) == len(set(cids))
    assert all(part['Content-Disposition'].startswith('inline') for part in images)
    assert cids[-1].startswith('signature-')
    markup = Markup(); markup.feed(payload['body_html'])
    assert [im['src'] for im in markup.images] == ['cid:' + cid for cid in cids]
    assert markup.links[-1]['href'] == 'https://northwind.example.org'
    assert markup.images[-1]['alt'] == identity.load().alt
    assert markup.images[-1]['width'] == '480'
    assert markup.images[-1]['style'] == signature.BANNER_STYLE
    assert 'Northwind Synthetic Studio' not in markup.text and 'hello@northwind.example.org' not in markup.text
    assert payload['body_html'].index('Kind regards,') < payload['body_html'].index('cid:' + cids[-1])
    assert payload['body_html'].index('cid:' + cids[-1]) < payload['body_html'].index('SYNTHETIC TEST ADDRESS')
    directory = Path(m.export_draft(db, created['outbox_id'], tmp_path))
    assert (directory / 'signature.png').read_bytes() == synthetic_png()
    assert 'cid:' not in (directory / 'preview.html').read_text()
    assert decide(db, view, tmp_path)['final_approval_usable']


@pytest.mark.parametrize('mutation', ['cid', 'alt', 'bytes', 'version', 'html', 'drop'])
def test_signature_snapshot_or_html_tampering_is_rejected(db, approved_package, signed_config, tmp_path, mutation):
    created = materialize(db, approved_package[0], signed_config, tmp_path)
    payload = stored_payload(db, created['outbox_id'])
    if mutation == 'cid': payload['signature']['cid'] = 'desktop-duplicate@northwind.example.org'
    elif mutation == 'alt': payload['signature']['alt'] = ''
    elif mutation == 'bytes': payload['signature']['data_base64'] = 'AAAA'
    elif mutation == 'version': payload['signature_version'] = True
    elif mutation == 'html': payload['body_html'] = payload['body_html'].replace('https://northwind.example.org', 'https://invalid.example')
    else: del payload['signature']
    with pytest.raises(ValueError): m.mime_bytes(payload)


@pytest.mark.parametrize('visual', [False, True])
def test_blocked_images_cannot_widen_signed_layout(db, approved_package, signed_config, tmp_path, visual, request):
    # A blocked image with a fixed CSS pixel width keeps that width as the frame table's minimum,
    # so a 480px banner made phones scroll sideways. Every image must shrink with the frame instead.
    base = request.getfixturevalue('visual_config')[0] if visual else signed_config
    created = materialize(db, approved_package[0], {**base, 'signature': signed_config['signature']}, tmp_path)
    payload = stored_payload(db, created['outbox_id'])
    markup = Markup(); markup.feed(payload['body_html'])
    assert len(markup.images) == (3 if visual else 1)
    for image in markup.images:
        rules = dict(rule.split(':', 1) for rule in image['style'].split(';'))
        assert rules['width'] == '100%' and rules['max-width'].endswith('px') and rules['height'] == 'auto'
    assert 'table-layout' not in payload['body_html']  # The frame tables are unchanged.


def test_pre_fix_signed_html_still_verifies_and_other_markup_does_not(db, approved_package, signed_config, tmp_path):
    created = materialize(db, approved_package[0], signed_config, tmp_path)
    payload = stored_payload(db, created['outbox_id'])
    legacy = signature.signed_html(payload['body_text'], [], payload['signature'],
                                   banner_style=signature.LEGACY_BANNER_STYLE, canvas=visual_email.LEGACY_CANVAS)
    assert legacy != payload['body_html'] and 'width:480px' in legacy
    m.mime_bytes({**payload, 'body_html': legacy})
    with pytest.raises(ValueError):
        m.mime_bytes({**payload, 'body_html': legacy.replace('width:480px', 'width:520px')})


def test_new_signed_messages_use_a_white_canvas_and_beige_records_still_verify(db, approved_package, signed_config, tmp_path):
    created = materialize(db, approved_package[0], signed_config, tmp_path)
    payload = stored_payload(db, created['outbox_id'])
    assert 'background:#ffffff' in payload['body_html'] and visual_email.LEGACY_CANVAS not in payload['body_html']
    beige = signature.signed_html(payload['body_text'], [], payload['signature'], canvas=visual_email.LEGACY_CANVAS)
    m.mime_bytes({**payload, 'body_html': beige})  # a record rendered before the change keeps verifying
    for markup in (payload['body_html'].replace('background:#ffffff', 'background:#000000'),
                   signature.signed_html(payload['body_text'], [], payload['signature'],
                                         banner_style=signature.LEGACY_BANNER_STYLE)):  # pre-fix banner never had white
        with pytest.raises(ValueError):
            m.mime_bytes({**payload, 'body_html': markup})


@pytest.mark.parametrize('mutation', ['missing', 'altered', 'path', 'hash', 'footer'])
def test_signature_readiness_fails_closed_without_relaxing_footer(db, approved_package, signed_config, tmp_path, mutation):
    path = tmp_path / signed_config['signature']['path']
    if mutation == 'missing': path.unlink()
    elif mutation == 'altered': path.write_bytes(synthetic_png(110))
    elif mutation == 'path': signed_config['signature']['path'] = '../outside.png'
    elif mutation == 'hash': signed_config['signature']['sha256'] = 'not-a-hash'
    else: signed_config['postal_address'] = None
    before = snapshot(db)
    package = approved_package[0]
    result = m.materialize_email(db, package['package_id'], package['approval_id'], signed_config, root=tmp_path)
    assert result['state'] == 'blocked' and not result['created']
    assert snapshot(db) == before


def test_signature_revision_requires_fresh_approval_and_preserves_prior_export(db, approved_package, signed_config, tmp_path):
    package = approved_package[0]
    created = materialize(db, package, signed_config, tmp_path)
    view = review.revision_view(db, created['outbox_id'], root=tmp_path)
    assert decide(db, view, tmp_path)['final_approval_usable']
    directory = Path(m.export_draft(db, created['outbox_id'], tmp_path))
    before = hashes(directory)
    path = tmp_path / 'data/email-signature/revised.png'; path.write_bytes(synthetic_png(120))
    config = {**signed_config, 'signature': {'path': 'data/email-signature/revised.png', 'sha256': sha(path.read_bytes())}}
    replaced = revise(db, view, package, config, tmp_path, 'Synthetic signature replacement')
    assert replaced['revision_number'] == 2 and not replaced['final_approval_usable']
    assert replaced['revision_sha256'] != view['revision_sha256']
    assert replaced['final_message_sha256'] != view['final_message_sha256']
    assert hashes(directory) == before
    assert decide(db, replaced, tmp_path)['final_approval_usable']


def test_signature_size_counts_toward_combined_limit(db, approved_package, signed_config, tmp_path, monkeypatch):
    created = materialize(db, approved_package[0], signed_config, tmp_path)
    payload = stored_payload(db, created['outbox_id'])
    monkeypatch.setattr(visual_email, 'MAX_ASSET_BYTES', len(synthetic_png()) - 1)
    with pytest.raises(ValueError, match='Combined'): m.mime_bytes(payload)


def test_unsigned_historical_mime_does_not_acquire_signature(db, approved_package, configured, signed_config, tmp_path):
    created = materialize(db, approved_package[0], configured, tmp_path)
    directory = Path(m.export_draft(db, created['outbox_id'], tmp_path))
    before = hashes(directory)
    view = review.revision_view(db, created['outbox_id'], root=tmp_path)
    assert view['included_signature'] is None
    assert 'signature' not in view['message']
    m.export_draft(db, created['outbox_id'], tmp_path)
    assert hashes(directory) == before
