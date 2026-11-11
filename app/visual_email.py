"""Exact inline PNG snapshots, CID HTML and a derived private browser preview."""
import base64
import html
import re

from app import identity
from app.raster import MAX_ASSET_BYTES, MAX_IMAGE_BYTES, png_dimensions, sha

# Presentation 3: one captioned concept image, signed messages only. Versions 1-2 show the desktop/mobile pair.
SINGLE_PRESENTATION = 3


def presented_files(message):
    return ['concept.png'] if message.get('presentation_version') == SINGLE_PRESENTATION else ['desktop.png', 'mobile.png']


def asset_metadata(assets):
    return [{k: v for k, v in asset.items() if k != 'data_base64'} for asset in assets]


def inline_assets(message):
    return message.get('assets', []) + ([message['signature']] if 'signature' in message else [])


def _checked_png(asset):
    if (not isinstance(asset, dict)
            or set(asset) != {'filename', 'sha256', 'width', 'height', 'bytes', 'content_type', 'alt', 'cid', 'data_base64'}
            or asset['content_type'] != 'image/png' or not isinstance(asset['data_base64'], str)
            or len(asset['data_base64']) > (MAX_IMAGE_BYTES + 2) // 3 * 4
            or not isinstance(asset['alt'], str) or not asset['alt'].strip() or len(asset['alt']) > 300
            or any(ord(c) < 32 for c in asset['alt'])):
        raise ValueError('Invalid or oversized inline image metadata.')
    try:
        png = base64.b64decode(asset['data_base64'], validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError('Invalid inline PNG encoding.') from exc
    if (len(png) != asset['bytes'] or sha(png) != asset['sha256']
            or png_dimensions(png) != (asset['width'], asset['height'])
            or asset['cid'] != asset['filename'][:-4] + '-' + sha(png) + '@' + identity.load().domain):
        raise ValueError('Inline image bytes/hash/dimensions/CID mismatch.')
    return png


def checked_assets(message):
    assets = message.get('assets', [])
    if message['image_mode'] == 'text_only':
        if assets:
            raise ValueError('Text-only messages cannot contain images.')
        return []
    if (message['image_mode'] != 'visual' or not isinstance(assets, list)
            or not all(isinstance(a, dict) for a in assets)
            or [a.get('filename') for a in assets] != presented_files(message)):
        raise ValueError('Visual email requires exactly the PNGs of its presentation version.')
    images = [_checked_png(asset) for asset in assets]
    if sum(map(len, images)) > MAX_ASSET_BYTES:
        raise ValueError('Combined inline image size limit exceeded.')
    return images


# Headings above the desktop/mobile pair. Signed messages rendered after 1 November 2026 use the plain headings;
# earlier records (and the unsigned presentations) keep the legacy wording so their stored bytes still verify.
LEGACY_PAIR_LABELS = ('Desktop concept / overview', 'Mobile concept / readable detail')
PAIR_LABELS = ('Desktop view', 'Mobile view')


def _pictures(assets, mobile_width, labels=LEGACY_PAIR_LABELS):
    escape = lambda value: html.escape(str(value), quote=True)
    if [asset['filename'] for asset in assets] == ['concept.png']:
        # The caption (the HTML-only intro above it) is its only label.
        return (f'<img src="cid:{escape(assets[0]["cid"])}" alt="{escape(assets[0]["alt"])}" width="{mobile_width}" '
                f'style="display:block;width:100%;max-width:{mobile_width}px;height:auto;border:0;margin:0 auto 24px">')
    pictures = []
    for asset in assets:
        mobile = asset['filename'] == 'mobile.png'
        label = labels[1] if mobile else labels[0]
        display_width = mobile_width if mobile else 688
        pictures.append(f'<p style="margin:24px 0 10px;font-size:16px">{label}</p>'
            f'<img src="cid:{escape(asset["cid"])}" alt="{escape(asset["alt"])}" width="{display_width}" '
            f'style="display:block;width:100%;max-width:{display_width}px;height:auto;border:0;margin:0 auto 24px">')
    return ''.join(pictures)


def _legacy_visual_html(body, assets):
    # Preserve exact unversioned message/export bytes from the first visual increment.
    paragraphs = ['<p style="margin:0 0 18px">' + html.escape(p, quote=True).replace('\n', '<br>') + '</p>'
                  for p in body.strip().split('\n\n')]
    # The body remains complete and readable when images are blocked by a client.
    content = ''.join(paragraphs[:-2]) + _pictures(assets, 390) + ''.join(paragraphs[-2:])
    return _frame(content, LEGACY_CANVAS)


# Email canvas behind the content. New signed messages use plain white. Records rendered before 29 October 2026,
# and the unsigned visual presentations, keep the original beige canvas so their stored bytes still verify.
CANVAS = '#ffffff'
LEGACY_CANVAS = '#f4f3ee'


def _frame(content, canvas=CANVAS):
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        f'<body style="margin:0;padding:0;background:{canvas};color:#183c35;font:16px/1.6 Arial,sans-serif">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">'
        '<tr><td align="center" style="padding:16px 12px">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="max-width:720px;background:#fff;border-collapse:collapse"><tr><td style="padding:16px;overflow-wrap:anywhere">'
        + content + '</td></tr></table></td></tr></table></body></html>')


def addressed_sections(body):
    me = identity.load()
    copy, separator, footer = body.partition(me.closing + '\n')
    if not separator or not copy.strip() or not footer.strip():
        raise ValueError('Addressed message requires the closing before its footer.')
    paragraph = lambda value: '<p style="margin:0 0 18px">' + html.escape(value).replace('\n', '<br>') + '</p>'
    copy_html = ''.join(paragraph(p) for p in copy.strip().split('\n\n'))
    closing_html = paragraph(me.sign_off + '\n' + me.sender_name)
    footer_html = ('<div style="font-size:13px;line-height:1.5;color:#5f6b62;margin:0">'
                   + html.escape(footer.strip()).replace('\n', '<br>') + '</div>')
    return copy_html, closing_html, footer_html


def visual_html(body, assets, version=2):
    if type(version) is not int or version not in {1, 2}:
        raise ValueError('Unsupported visual presentation version.')
    if version == 1:
        return _legacy_visual_html(body, assets)
    copy, closing, footer = addressed_sections(body)
    return _frame(copy + _pictures(assets, 300) + closing + footer, LEGACY_CANVAS)


def validate_visual(message):
    images = checked_assets(message)
    from app.signature import checked_signature, is_signed_html
    from app.signature import signed_layout
    signature = checked_signature(message)
    # Editorial copy keeps the signed layout with or without banner artwork.
    signed = signature is not None or signed_layout(message['body_text'])
    intro = message.get('mockup_intro')
    if intro is not None and (not images or not signed or not isinstance(intro, str) or not intro.strip()
                              or len(intro) > 200 or any(ord(c) < 32 for c in intro)):
        raise ValueError('An HTML mockup introduction needs signed mockups and one short line of text.')
    if message.get('presentation_version') == SINGLE_PRESENTATION and (not signed or intro is None):
        raise ValueError('A single concept image needs the signed layout and its caption.')
    if signed:
        if signature is not None:
            images.append(signature)
        if not is_signed_html(message['body_html'], message['body_text'], message.get('assets', []), signature and message['signature'], intro,
                              legacy=message.get('presentation_version') != SINGLE_PRESENTATION):
            raise ValueError('Signature HTML/CID references do not match the exact snapshot.')
    elif images and message['body_html'] != visual_html(message['body_text'], message['assets'],
                                                    version=message.get('presentation_version', 1)):
        raise ValueError('Visual HTML/CID references do not match the exact image snapshots.')
    if sum(map(len, images)) > MAX_ASSET_BYTES:
        raise ValueError('Combined inline image size limit exceeded.')
    return images


def offline_preview(message):
    validate_visual(message)
    content = message['body_html']
    for asset in inline_assets(message):
        content = content.replace('cid:' + asset['cid'], 'data:image/png;base64,' + asset['data_base64'])
    policy = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
    content = content.replace('<head>', '<head><meta http-equiv="Content-Security-Policy" content="' + policy + '">', 1)
    headers = '<div style="padding:16px;background:#e3e9df;font:16px/1.6 Arial,sans-serif;overflow-wrap:anywhere">'
    headers += '<p style="margin:0">PRIVATE OFFLINE PREVIEW / sending disabled / not email-client verification</p>'
    for label, field in [('From', 'from'), ('To', 'to'), ('Reply-To', 'reply_to'), ('Subject', 'subject')]:
        headers += '<div>' + label + ': ' + html.escape(str(message[field] if message[field] is not None else '(none)')) + '</div>'
    headers += '</div>'
    return re.sub(r'(<body[^>]*>)', lambda match: match[1] + headers, content, count=1)


def visual_files(message):
    images = validate_visual(message)
    if not images:
        return {}
    return {**{asset['filename']: png for asset, png in zip(inline_assets(message), images)},
            'preview.html': offline_preview(message).encode()}
