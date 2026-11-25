"""Private, hash-pinned signature artwork, independent of concept PNGs and footers."""
import base64
import html
from pathlib import Path
import re

from app import identity
from app.raster import MAX_IMAGE_BYTES, png_dimensions, read_bounded, sha

VERSION = 1
# A fixed 480px width kept its full size as the table's minimum width once the image failed to load,
# so phones scrolled sideways when images were blocked. A percentage width shrinks with the frame.
BANNER_STYLE = 'display:block;width:100%;max-width:480px;height:auto;border:0'
# Packages and messages stored before that fix keep their exact bytes and still verify.
LEGACY_BANNER_STYLE = 'display:block;width:480px;max-width:100%;height:auto;border:0'


def closing():
    """The configured sign-off and sender name that every message ends with."""
    return identity.load().closing


def contact_text():
    """Readable plain-text contacts (business, phone, email) after the closing."""
    return identity.load().contact_text


def ending():
    """The closing and plain-text contacts every NEW message ends with (identity.contact_text)."""
    return closing() + contact_text() + '\n'


def endings():
    """Every closing-and-contacts block a STORED message may end with: the current one first, then the block of the
    other phone setting (identity.contact_variants). Verification of stored records accepts each; readiness and new
    drafts require ending() exactly, so an unsent draft with an outdated contact block is never sent."""
    return tuple(closing() + text + '\n' for text in identity.load().contact_variants)


def _ending_in(body):
    """The stored ending this body carries (current first), or None."""
    return next((e for e in endings() if e in body), None)


def validate_config(config):
    if (not isinstance(config, dict) or set(config) != {'path', 'sha256'}
            or not isinstance(config['path'], str) or not config['path'].strip()
            or not isinstance(config['sha256'], str)
            or re.fullmatch(r'[0-9a-f]{64}', config['sha256']) is None):
        raise ValueError('Signature requires a private local path and exact SHA-256.')
    path = Path(config['path'])
    if path.is_absolute() or '..' in path.parts or path.suffix != '.png':
        raise ValueError('Signature must be a relative private PNG path.')


def load_signature(config, root):
    validate_config(config)
    path = (Path(root) / config['path']).resolve()
    if not path.is_relative_to((Path(root) / 'data/email-signature').resolve()):
        raise ValueError('Signature must stay within data/email-signature.')
    png = read_bounded(path, MAX_IMAGE_BYTES)
    if sha(png) != config['sha256']:
        raise ValueError('Signature image hash changed.')
    width, height = png_dimensions(png)
    return {'filename': 'signature.png', 'sha256': sha(png), 'width': width, 'height': height,
            'bytes': len(png), 'content_type': 'image/png', 'alt': identity.load().alt,
            'cid': 'signature-' + sha(png) + '@' + identity.load().domain,
            'data_base64': base64.b64encode(png).decode('ascii')}


def checked_signature(message):
    if 'signature' not in message:
        if 'signature_version' in message:
            raise ValueError('Signature version requires a signature snapshot.')
        return None
    from app.visual_email import _checked_png
    asset = message['signature']
    if (type(message.get('signature_version')) is not int or message['signature_version'] != VERSION
            or not isinstance(asset, dict) or asset.get('filename') != 'signature.png'
            or asset.get('alt') not in identity.load().alt_variants):
        raise ValueError('Invalid signature snapshot or presentation version.')
    return _checked_png(asset)


def with_contacts(body):
    """Add readable plain-text contacts once; never substitute them for a legal footer. A body that already ends
    with a stored contact block is kept as it is (readiness decides whether that block is still current)."""
    if any(body.endswith(e) for e in endings()):
        return body
    if not body.endswith(closing()):
        raise ValueError('Signature requires the exact configured closing (sign-off and sender name).')
    return body + contact_text() + '\n'


def signed_layout(body):
    """Copy that ends with the configured closing and plain-text contacts (editorial copy) uses signed_html,
    with or without banner artwork."""
    return _ending_in(body) is not None


def signed_html(body, assets, signature, intro=None, banner_style=BANNER_STYLE, canvas=None, labels=None):
    """Same renderer for editorial previews and final addressed messages.

    intro is an HTML-only sentence shown directly above the mockups; the plain-text part never carries it.
    Without signature artwork (signature=None) the contact lines are shown as text where the banner would be.
    """
    from app.visual_email import CANVAS, PAIR_LABELS, _frame, _pictures, addressed_sections
    me = identity.load()
    # The contact block the body itself carries (a stored record keeps the block it was made with).
    found = _ending_in(body) or ending()
    contacts = found[len(closing()):-1]
    copy, marker, footer = body.partition(found)
    if not marker or not copy.strip():
        raise ValueError('Signed message requires the closing and plain-text contacts.')
    if footer.strip():
        copy_html, sign_off, footer_html = addressed_sections(copy + me.closing + '\n' + footer.strip())
    else:
        copy_html = ''.join('<p style="margin:0 0 18px">' + html.escape(p).replace('\n', '<br>') + '</p>'
                            for p in copy.strip().split('\n\n'))
        sign_off = ('<p style="margin:0 0 18px">' + html.escape(me.sign_off) + '<br>'
                    + html.escape(me.sender_name) + '</p>')
        footer_html = ''
    sign_off = sign_off.replace('margin:0 0 18px', 'margin:0 0 4px')
    if signature is None:
        banner = ('<p style="margin:0 0 18px">' + html.escape(contacts).replace('\n', '<br>')
                  + f'<br><a href="{html.escape(me.website, quote=True)}">{html.escape(me.website)}</a></p>')
    else:
        banner = (f'<a href="{html.escape(me.website, quote=True)}" style="display:block;margin:0 0 18px;text-decoration:none">'
                  f'<img src="cid:{html.escape(signature["cid"], quote=True)}" '
                  f'alt="{html.escape(signature["alt"], quote=True)}" width="480" '
                  f'style="{banner_style}"></a>')
    lead = '<p style="margin:0 0 18px">' + html.escape(intro) + '</p>' if intro and assets else ''
    return _frame(copy_html + lead + _pictures(assets, 300, labels or PAIR_LABELS) + sign_off + banner + footer_html,
                  canvas or CANVAS)


def is_signed_html(markup, body, assets, signature, intro=None, legacy=True):
    """Stored HTML is exactly the current render, or the render of a record made before a later presentation fix.

    Accepted: the current banner on the white canvas or on the earlier beige canvas; with legacy=True also the
    pre-fix banner, which only ever appeared on the beige canvas. legacy=False is for formats introduced after
    the banner fix.
    """
    from app.visual_email import CANVAS, LEGACY_CANVAS, LEGACY_PAIR_LABELS, PAIR_LABELS
    # Picture headings: the current ones, or the wording used before 1 November 2026 (records made then).
    headings = (PAIR_LABELS, LEGACY_PAIR_LABELS) if assets else (PAIR_LABELS,)
    if signature is None:  # Introduced after the presentation fixes: only the current render (either heading set).
        return any(markup == signed_html(body, assets, None, intro, labels=h) for h in headings)
    variants = [(BANNER_STYLE, CANVAS), (BANNER_STYLE, LEGACY_CANVAS)] + ([(LEGACY_BANNER_STYLE, LEGACY_CANVAS)] if legacy else [])
    return any(markup == signed_html(body, assets, signature, intro, style, canvas, h)
               for style, canvas in variants for h in headings)
