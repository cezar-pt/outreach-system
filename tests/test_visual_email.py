import base64
import copy
from concurrent.futures import ThreadPoolExecutor
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
import hashlib
import importlib.util
import json
from pathlib import Path
import struct
import subprocess
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from app import concepts, materialization as m, message_review as review, raster, visual_email, schema as s
from app.cli import app
from synthetic_identity import CLOSING
from test_concepts import concept, pilot, snapshot
from test_materialization import approved_package, configured
from test_message_review import decide, revise, hashes


@pytest.fixture
def fonts():
    if importlib.util.find_spec('resvg_py') is None:
        pytest.skip('Optional pinned resvg-py renderer is not installed')
    for regular, bold in [('C:/Windows/Fonts/arial.ttf', 'C:/Windows/Fonts/arialbd.ttf'),
                          ('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf')]:
        if Path(regular).is_file() and Path(bold).is_file():
            return [Path(regular), Path(bold)]
    pytest.skip('No supported explicit local test font pair is installed')


@pytest.fixture
def visual_config(approved_package, configured, fonts, tmp_path):
    bundle = raster.export_rasters(approved_package[0]['package_id'], fonts, root=tmp_path)
    return {**configured, 'image_mode': 'visual', 'raster_bundle_id': bundle['bundle_id'],
            'raster_manifest_sha256': bundle['manifest_sha256']}, bundle


@pytest.fixture
def visual_draft(db, approved_package, visual_config, tmp_path):
    config, _ = visual_config
    package = approved_package[0]
    created = m.materialize_email(db, package['package_id'], package['approval_id'], config, root=tmp_path)
    assert created['created'], created
    return review.revision_view(db, created['outbox_id'], root=tmp_path)


def stored_payload(db, identity):
    with db.connect() as conn:
        row = conn.execute(select(s.email_revisions).join(s.email_revision_heads,
            s.email_revision_heads.c.revision_id == s.email_revisions.c.id).where(s.email_revision_heads.c.outbox_id == identity)).mappings().one()
        return json.loads(json.loads(row['materialization_json'])['message_json'])


def test_real_raster_export_preserves_package_and_records_exact_provenance(approved_package, fonts, tmp_path):
    package = approved_package[0]
    directory = Path(package['manifest']).parent
    before = hashes(directory)
    first = raster.export_rasters(package['package_id'], fonts, root=tmp_path)
    second = raster.export_rasters(package['package_id'], fonts, root=tmp_path)
    assert first == second and hashes(directory) == before
    manifest = json.loads((Path(first['directory']) / 'manifest.json').read_text())
    assert manifest['renderer']['name'] == 'resvg-py' and manifest['renderer']['version'] == '0.5.0'
    assert manifest['settings']['external_references'] is False and manifest['settings']['system_fonts'] is False
    assert manifest['package_manifest_sha256'] == package['manifest_sha256']
    for asset in manifest['assets']:
        data = (Path(first['directory']) / asset['filename']).read_bytes()
        assert raster.png_dimensions(data) == (asset['width'], asset['height'])
        assert len(data) == asset['bytes'] and raster.sha(data) == asset['sha256']
        assert asset['content_type'] == 'image/png'


def test_concurrent_raster_export_and_cli_use_one_immutable_bundle(approved_package, fonts, tmp_path, monkeypatch):
    package = approved_package[0]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: raster.export_rasters(package['package_id'], fonts, root=tmp_path), range(2)))
    assert results[0] == results[1]
    original = raster.export_rasters
    monkeypatch.setattr(raster, 'export_rasters', lambda *args, **kwargs: original(*args, **{**kwargs, 'root': tmp_path}))
    result = CliRunner().invoke(app, ['concept-raster', package['package_id'], '--font-file', str(fonts[0]),
                                    '--bold-font-file', str(fonts[1])])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)['bundle_id'] == results[0]['bundle_id']


@pytest.mark.parametrize('addition', [
    '<image href="https://never-fetch.invalid/pixel"/>', '<image href="file:///C:/private.png"/>',
    '<script>run()</script>', '<foreignObject/>', '<style>@import "https://never-fetch.invalid";</style>',
    '<use href="#foo"/>', '<text onclick="run()">x</text>', '<rect fill="url(file:///secret)"/>'])
def test_svg_references_and_executable_features_are_rejected(addition):
    svg = '<svg xmlns="http://www.w3.org/2000/svg" width="390" height="100" viewBox="0 0 390 100">' + addition + '</svg>'
    with pytest.raises(ValueError):
        raster.validate_svg(svg.encode())


@pytest.mark.parametrize('prefix', [b'<!DOCTYPE svg [<!ENTITY x SYSTEM "file:///secret">]>', b'<?xml-stylesheet href="https://invalid"?>'])
def test_svg_declarations_never_reach_the_renderer(prefix):
    with pytest.raises(ValueError):
        raster.validate_svg(prefix + b'<svg/>')


@pytest.mark.parametrize('mode', ['missing', 'timeout', 'bad_output'])
def test_renderer_failure_is_explicit_and_retry_has_no_placeholder(approved_package, fonts, tmp_path, monkeypatch, mode):
    original = raster.subprocess.run
    def failure(*args, **kwargs):
        if mode == 'timeout':
            raise subprocess.TimeoutExpired('synthetic renderer', raster.RENDER_TIMEOUT)
        return SimpleNamespace(returncode=1 if mode == 'missing' else 0, stdout=b'{}', stderr=b'')
    monkeypatch.setattr(raster.subprocess, 'run', failure)
    with pytest.raises((ValueError, KeyError)):
        raster.export_rasters(approved_package[0]['package_id'], fonts, root=tmp_path)
    assert not (tmp_path / 'output/concept-rasters').exists()
    monkeypatch.setattr(raster.subprocess, 'run', original)
    success = raster.export_rasters(approved_package[0]['package_id'], fonts, root=tmp_path)
    assert (Path(success['directory']) / 'desktop.png').is_file()


def test_raster_dimensions_and_output_size_are_bounded(approved_package, fonts, tmp_path, monkeypatch):
    for width, height in [(4001, 2), (4000, 4000), (0, 100), (-1, 200)]:
        with pytest.raises(ValueError, match='limit'):
            raster.dimensions(width, height)
    monkeypatch.setattr(raster, 'MAX_IMAGE_BYTES', 100)
    with pytest.raises(ValueError, match='oversized'):
        raster.export_rasters(approved_package[0]['package_id'], fonts, root=tmp_path)
    assert not (tmp_path / 'output/concept-rasters').exists()


def test_visual_mime_cids_exact_png_bytes_and_derived_preview(db, visual_draft, visual_config, tmp_path):
    identity = visual_draft['outbox_id']
    directory = Path(m.export_draft(db, identity, tmp_path))
    message = BytesParser(policy=policy.default).parsebytes((directory / 'message.eml').read_bytes())
    assert message.get_content_type() == 'multipart/alternative'
    plain, related = list(message.iter_parts())
    assert plain.get_content_type() == 'text/plain' and related.get_content_type() == 'multipart/related'
    assert related.get_param('type') == 'text/html'
    body, desktop, mobile = list(related.iter_parts())
    assert body.get_content_type() == 'text/html'
    assert [p.get_content_type() for p in (desktop, mobile)] == ['image/png', 'image/png']
    html = body.get_content()
    assert 'data:' not in html and 'https://' not in html and '<svg' not in html and '<script' not in html
    assert plain.get_content().replace('\r\n', '\n') == visual_draft['message']['body_text']
    preview = (directory / 'preview.html').read_text(encoding='utf-8')
    assert 'Content-Security-Policy' in preview and 'cid:' not in preview
    class ImageAttributes(HTMLParser):
        def __init__(self):
            super().__init__(); self.images = []
        def handle_starttag(self, tag, attrs):
            if tag == 'img':
                self.images.append(dict(attrs))
    for markup in (html, preview):
        parsed = ImageAttributes(); parsed.feed(markup)
        mobile_image = parsed.images[1]
        assert mobile_image['width'] == '300'
        assert all(rule in mobile_image['style'] for rule in ('width:100%', 'max-width:300px', 'height:auto'))
        assert markup.index('Kind regards,<br>Robin Fixture') < markup.index('SYNTHETIC TEST ADDRESS')
        assert 'font-size:13px;line-height:1.5;color:#5f6b62' in markup
    text = plain.get_content().replace('\r\n', '\n')
    assert text.index('Kind regards,\nRobin Fixture') < text.index('SYNTHETIC TEST ADDRESS')
    assert text.endswith(visual_config[0]['opt_out_text'] + '\n')
    assert 'PRIVATE OFFLINE PREVIEW' not in html + text and 'PRIVATE OFFLINE PREVIEW' in preview
    assert visual_draft['message']['presentation_version'] == 2
    for asset, part in zip(visual_draft['included_assets'], (desktop, mobile)):
        image = part.get_payload(decode=True)
        assert part['Content-ID'] == '<' + asset['cid'] + '>'
        assert 'cid:' + asset['cid'] in html and asset['alt'] in html
        assert image == (Path(visual_config[1]['directory']) / asset['filename']).read_bytes()
        assert image == (directory / asset['filename']).read_bytes()
        assert raster.sha(image) == asset['sha256'] and len(image) == asset['bytes']
        assert 'data:image/png;base64,' + base64.b64encode(image).decode() in preview
    assert raster.sha((directory / 'message.eml').read_bytes()) == visual_draft['final_message_sha256']
    approved = decide(db, visual_draft, tmp_path)
    assert approved['final_approval_usable'] and not approved['sendable'] and not approved['delivery_ready']
    assert approved['readiness']['image_handling']['visual_email_complete']
    assert 'email_client_rendering_unverified' in approved['readiness']['delivery_blockers']


@pytest.mark.parametrize('mutation', ['missing', 'bytes', 'dimensions', 'manifest', 'foreign_package'])
def test_missing_altered_or_mismatched_raster_blocks_materialization(db, approved_package, visual_config, tmp_path, mutation):
    config, bundle = visual_config
    folder = Path(bundle['directory'])
    if mutation == 'missing':
        (folder / 'desktop.png').unlink()
    elif mutation == 'bytes':
        data = bytearray((folder / 'desktop.png').read_bytes()); data[-1] ^= 1
        (folder / 'desktop.png').write_bytes(data)
    else:
        manifest = json.loads((folder / 'manifest.json').read_text())
        if mutation == 'dimensions':
            manifest['assets'][0]['width'] += 1
        elif mutation == 'foreign_package':
            manifest['package_id'] = '00000000-0000-4000-8000-000000000001'
        else:
            manifest['sources']['desktop.svg'] = '0' * 64
        data = concepts._json(manifest).encode()
        (folder / 'manifest.json').write_bytes(data)
        config['raster_manifest_sha256'] = raster.sha(data)
    package = approved_package[0]
    before = snapshot(db)
    result = m.materialize_email(db, package['package_id'], package['approval_id'], config, root=tmp_path)
    assert result['state'] == 'blocked' and 'raster_assets_missing_altered_or_mismatched' in result['readiness']['local_blockers']
    assert snapshot(db) == before


@pytest.mark.parametrize('mutation', ['missing_bundle', 'bundle_bytes', 'stored_snapshot', 'exported_png', 'preview'])
def test_asset_or_preview_changes_block_existing_approval(db, visual_draft, visual_config, tmp_path, mutation):
    approved = decide(db, visual_draft, tmp_path)
    directory = Path(m.export_draft(db, visual_draft['outbox_id'], tmp_path))
    if mutation in {'exported_png', 'preview'}:
        (directory / ('desktop.png' if mutation == 'exported_png' else 'preview.html')).write_bytes(b'altered')
    elif mutation in {'missing_bundle', 'bundle_bytes'}:
        path = Path(visual_config[1]['directory']) / 'mobile.png'
        if mutation == 'missing_bundle':
            path.unlink()
        else:
            path.write_bytes(b'altered')
    else:
        with db.begin() as conn:
            record = conn.execute(select(s.email_revisions).where(s.email_revisions.c.id == visual_draft['revision_id'])).mappings().one()
            mat = json.loads(record['materialization_json']); payload = json.loads(mat['message_json'])
            payload['assets'][0]['data_base64'] = base64.b64encode(b'altered').decode()
            mat['message_json'] = concepts._json(payload)
            conn.execute(s.email_revisions.update().where(s.email_revisions.c.id == visual_draft['revision_id']).values(materialization_json=concepts._json(mat)))
    current = review.revision_view(db, visual_draft['outbox_id'], approval_id=approved['review_record']['id'], root=tmp_path)
    assert not current['final_approval_usable'] and not current['final_review_ready']
    with pytest.raises(ValueError):
        m.export_draft(db, visual_draft['outbox_id'], tmp_path)


@pytest.mark.parametrize('mutation', ['cid', 'size', 'html', 'duplicate', 'alt', 'image_bytes'])
def test_mime_rejects_invalid_inline_snapshots(db, visual_draft, mutation):
    payload = stored_payload(db, visual_draft['outbox_id'])
    if mutation == 'cid':
        payload['assets'][0]['cid'] = 'wrong@northwind.example.org'
    elif mutation == 'size':
        payload['assets'][0]['bytes'] += 1
    elif mutation == 'html':
        payload['body_html'] += '<img src="https://never-fetch.invalid/pixel">'
    elif mutation == 'duplicate':
        payload['assets'].append(payload['assets'][0])
    elif mutation == 'alt':
        payload['assets'][0]['alt'] = ''
    else:
        payload['assets'][0]['data_base64'] = 'a' * 3_000_000
    with pytest.raises(ValueError):
        m.mime_bytes(payload)


def test_combined_assets_and_total_mime_limits(db, visual_draft, monkeypatch):
    payload = stored_payload(db, visual_draft['outbox_id'])
    with monkeypatch.context() as context:
        context.setattr(visual_email, 'MAX_ASSET_BYTES', 1)
        with pytest.raises(ValueError, match='Combined'):
            m.mime_bytes(payload)
    monkeypatch.setattr(m, 'MAX_MESSAGE_BYTES', 100)
    with pytest.raises(ValueError, match='MIME message'):
        m.mime_bytes(payload)


def test_visual_export_failure_retry_preserves_one_revision(db, visual_draft, tmp_path, monkeypatch):
    before = snapshot(db)
    original = Path.write_bytes
    def failed(path, data):
        if path.name == 'mobile.png' and '.building-' in str(path):
            raise OSError('Synthetic export failure')
        return original(path, data)
    monkeypatch.setattr(Path, 'write_bytes', failed)
    with pytest.raises(OSError, match='Synthetic'):
        m.export_draft(db, visual_draft['outbox_id'], tmp_path)
    monkeypatch.setattr(Path, 'write_bytes', original)
    directory = Path(m.export_draft(db, visual_draft['outbox_id'], tmp_path))
    assert (directory / 'preview.html').is_file() and snapshot(db) == before


def test_text_only_historical_export_metadata_is_preserved(db, approved_package, configured, tmp_path):
    package = approved_package[0]
    created = m.materialize_email(db, package['package_id'], package['approval_id'], configured, root=tmp_path)
    directory = Path(m.export_draft(db, created['outbox_id'], tmp_path))
    manifest_file = directory / 'manifest.json'
    manifest = json.loads(manifest_file.read_text())
    manifest['image_handling']['raster_export'] = 'not_implemented'  # Previous checkpoint's diagnostic snapshot.
    manifest_file.write_text(concepts._json(manifest))
    before = hashes(directory)
    assert m.export_draft(db, created['outbox_id'], tmp_path) == str(directory)
    assert hashes(directory) == before
    assert review.revision_view(db, created['outbox_id'], root=tmp_path)['included_assets'] == []


def test_original_visual_layout_remains_verifiable_after_presentation_revision(db, approved_package, visual_config, tmp_path, monkeypatch):
    package = approved_package[0]
    config = visual_config[0]
    original_message = m._message
    def legacy_message(context, campaign, step):
        payload, trace, _ = original_message(context, campaign, step)
        payload.pop('presentation_version')
        sender = context['sender_config']
        payload['body_text'] = (context['preview']['body_text'][:-len(CLOSING)] + '\n\n'
                                + sender['postal_address'] + '\n' + sender["opt_out_text"] + CLOSING)
        payload['body_html'] = visual_email.visual_html(payload['body_text'], payload['assets'], version=1)
        request = concepts._hash(concepts._json({'trace': trace,
            'message': {k: v for k, v in payload.items() if k != 'message_id'}, 'campaign': campaign, 'step': step}))
        payload['message_id'] = '<offline-' + request + '@northwind.example.org>'
        return payload, trace, request
    with monkeypatch.context() as context:
        context.setattr(m, '_message', legacy_message)
        old = m.materialize_email(db, package['package_id'], package['approval_id'], config, root=tmp_path)
    old_view = review.revision_view(db, old['outbox_id'], root=tmp_path)
    approved = decide(db, old_view, tmp_path)
    assert approved['final_approval_usable']
    old_export = Path(m.export_draft(db, old['outbox_id'], tmp_path))
    before = hashes(old_export)
    replacement = revise(db, old_view, package, config, tmp_path, 'Synthetic presentation revision')
    assert replacement['revision_number'] == 2 and replacement['message']['presentation_version'] == 2
    assert not replacement['final_approval_usable']
    assert replacement['final_message_sha256'] != old_view['final_message_sha256']
    assert 'max-width:300px' in replacement['message']['body_html']
    prior = review.revision_view(db, old['outbox_id'], old_view['revision_id'], approved['review_record']['id'], tmp_path)
    assert prior['message']['body_html'] == old_view['message']['body_html']
    assert not prior['final_approval_usable'] and prior['review_state'] == 'approved'
    assert hashes(old_export) == before
    assert decide(db, replacement, tmp_path)['final_approval_usable']


def test_complete_synthetic_visual_flow_and_asset_revision(db, approved_package, configured, visual_config, fonts, tmp_path):
    package = approved_package[0]
    config, bundle = visual_config
    created = m.materialize_email(db, package['package_id'], package['approval_id'], config, root=tmp_path)
    first = review.revision_view(db, created['outbox_id'], root=tmp_path)
    first_directory = Path(m.export_draft(db, created['outbox_id'], tmp_path))
    first_hashes = hashes(first_directory)
    approved = decide(db, first, tmp_path)
    replacement_bundle = raster.export_rasters(package['package_id'], fonts, scale=2, root=tmp_path)
    assert replacement_bundle['bundle_id'] != bundle['bundle_id']
    replacement_config = {**config, 'raster_bundle_id': replacement_bundle['bundle_id'],
                          'raster_manifest_sha256': replacement_bundle['manifest_sha256']}
    replacement = revise(db, first, package, replacement_config, tmp_path, 'Synthetic image resolution revision')
    old = review.revision_view(db, created['outbox_id'], first['revision_id'], approved['review_record']['id'], tmp_path)
    assert not old['final_approval_usable'] and 'message_revision_superseded' in old['readiness']['local_blockers']
    assert replacement['revision_number'] == 2 and not replacement['final_approval_usable']
    assert replacement['final_message_sha256'] != first['final_message_sha256']
    final = decide(db, replacement, tmp_path)
    assert final['final_approval_usable']
    final_directory = Path(m.export_draft(db, created['outbox_id'], tmp_path))
    assert all(hashes(first_directory)[p] == value for p, value in first_hashes.items())
    for result in (first, approved, replacement, old, final):
        assert result['sendable'] is False and result['delivery_ready'] is False
    summary = {'synthetic': True, 'package_id': package['package_id'], 'initial_bundle': bundle,
        'replacement_bundle': replacement_bundle, 'first_revision': first, 'first_approval': approved['review_record'],
        'old_approval_check': old, 'replacement_review': final, 'initial_export': str(first_directory),
        'replacement_export': str(final_directory), 'eml': str(final_directory / 'message.eml'),
        'preview': str(final_directory / 'preview.html'), 'sendable': False, 'delivery_ready': False}
    (tmp_path / 'visual-demonstration.json').write_text(json.dumps(summary, indent=2))
