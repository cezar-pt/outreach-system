"""Bounded, offline export of the fixed internal SVG subset into immutable PNG bundles."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET
import zlib

from app.concepts import _json, _uuid, verify_package
from app.paths import ROOT

VERSION = 1
MAX_SOURCE_BYTES = 262144
MAX_DIMENSION = 4000
MAX_PIXELS = 8_000_000
MAX_IMAGE_BYTES = 1_500_000
MAX_ASSET_BYTES = 2_500_000
MAX_MESSAGE_BYTES = 4_000_000
# Generated concept imagery: at most two embedded PNG images per SVG, 900 kB of PNG data in total, kept outside the
# unchanged MAX_SOURCE_BYTES limit of the drawing itself.
MAX_EMBEDDED_IMAGES = 2
MAX_EMBEDDED_BYTES = 900_000
MAX_SVG_FILE_BYTES = MAX_SOURCE_BYTES + MAX_EMBEDDED_BYTES * 4 // 3 + 4096
IMAGE_PREFIX = 'data:image/png;base64,'
# Generated image input for the isolated normaliser: PNG, JPEG or WebP, at most 12 MB and 4096 x 4096 pixels.
MAX_GENERATED_BYTES = 12_000_000
MAX_GENERATED_SIDE = 4096
RENDER_TIMEOUT = 15
VIEWS = ('desktop', 'mobile')
# One phone-width concept shown alone in email (editorial draft version 3). Its own name keeps
# single bundles and messages apart from desktop/mobile pairs; pairs keep bundle version 1.
SINGLE_VIEWS = ('concept',)
SINGLE_VERSION = 2


def sha(data):
    return hashlib.sha256(data).hexdigest()


def package_views(manifest):
    """The mockup views a package owns: a curated single concept, or the original desktop/mobile pair."""
    return SINGLE_VIEWS if (manifest.get('mockups') or {}).get('layout') == 'single' else VIEWS


def bundle_identity(record):
    content = {k: v for k, v in record.items() if k not in {'bundle_id', 'sendable', 'delivery_ready'}}
    return str(uuid.uuid5(uuid.NAMESPACE_URL, sha(_json(content).encode())))


def read_bounded(path, maximum):
    with Path(path).open('rb') as stream:
        data = stream.read(maximum + 1)
    if len(data) > maximum:
        raise ValueError('Artifact exceeds its byte limit.')
    return data


def dimensions(width, height, max_side=None, max_pixels=None):
    max_side = MAX_DIMENSION if max_side is None else max_side
    max_pixels = MAX_PIXELS if max_pixels is None else max_pixels
    if (type(width) is not int or type(height) is not int or min(width, height) < 1
            or max(width, height) > max_side or width * height > max_pixels):
        raise ValueError('Raster dimensions/pixel limit exceeded.')
    return width, height


def embedded_png(href):
    """The PNG inside an allowlisted image reference (a base64 PNG data URI that passes png_dimensions)."""
    if not isinstance(href, str) or not href.startswith(IMAGE_PREFIX) or len(href) > MAX_EMBEDDED_BYTES * 4 // 3 + 64:
        raise ValueError('SVG images must be embedded PNG data.')
    try:
        png = base64.b64decode(href[len(IMAGE_PREFIX):], validate=True)
    except ValueError as exc:
        raise ValueError('SVG image data is not valid base64.') from exc
    png_dimensions(png)
    return png


def validate_svg(data):
    """No scripts, styles, external references, entities, URLs or arbitrary SVG features.

    The drawing itself stays within MAX_SOURCE_BYTES. At most MAX_EMBEDDED_IMAGES <image> elements are allowed,
    each a base64 PNG data URI whose PNG passes png_dimensions (8-bit RGB/RGBA, only IHDR/IDAT/IEND chunks, so no
    metadata) with MAX_EMBEDDED_BYTES of PNG data in total."""
    if len(data) > MAX_SVG_FILE_BYTES or b'<!' in data or b'<?' in data:
        raise ValueError('Unsupported SVG declarations or size.')
    try:
        tree = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError('Invalid SVG.') from exc
    namespace = '{http://www.w3.org/2000/svg}'
    allowed = {'svg': {'width', 'height', 'viewBox', 'role'}, 'title': set(),
        'rect': {'x', 'y', 'width', 'height', 'rx', 'fill'},
        'text': {'x', 'y', 'textLength', 'lengthAdjust', 'font-family', 'font-size', 'font-weight', 'fill'},
        'image': {'x', 'y', 'width', 'height', 'href', 'preserveAspectRatio'}}
    nodes = list(tree.iter())
    if tree.tag != namespace + 'svg' or len(nodes) > 1000:
        raise ValueError('Unsupported SVG root/node count.')
    embedded = [node.attrib.get('href', '') for node in nodes if node.tag == namespace + 'image']
    if len(embedded) > MAX_EMBEDDED_IMAGES or len(data) - sum(map(len, embedded)) > MAX_SOURCE_BYTES:
        raise ValueError('Unsupported SVG declarations or size.')
    if sum(len(embedded_png(href)) for href in embedded) > MAX_EMBEDDED_BYTES:
        raise ValueError('Embedded SVG images exceed their byte limit.')
    for node in nodes:
        tag = node.tag.removeprefix(namespace)
        if node.tag != namespace + tag or tag not in allowed or set(node.attrib) - allowed[tag]:
            raise ValueError('SVG contains unsupported elements or attributes.')
        if node is not tree and tag == 'svg' or tag in {'rect', 'text', 'title', 'image'} and len(node):
            raise ValueError('Unsupported nested SVG content.')
        if tag == 'image' and not {'x', 'y', 'width', 'height', 'href'} <= set(node.attrib):
            raise ValueError('SVG images need a position, a size and embedded data.')
        for key, value in node.attrib.items():
            if key == 'href':
                continue  # checked above: embedded PNG data only
            if key == 'preserveAspectRatio' and value != 'xMidYMid slice':
                raise ValueError('Unsupported SVG image fitting.')
            if key in {'x', 'y', 'width', 'height', 'rx', 'textLength', 'font-size', 'font-weight'}:
                if not re.fullmatch(r'\d+(?:\.\d+)?', value) or not 0 <= float(value) <= 16000:
                    raise ValueError('Unsupported SVG numeric value.')
            elif key == 'fill' and not re.fullmatch(r'#[0-9a-fA-F]{6}', value):
                raise ValueError('Only literal SVG colors are supported.')
            elif key == 'font-family' and value != 'Arial, sans-serif':
                raise ValueError('Unsupported SVG font family.')
            elif key == 'lengthAdjust' and value != 'spacingAndGlyphs':
                raise ValueError('Unsupported text sizing.')
            elif key == 'role' and value != 'img':
                raise ValueError('Unsupported SVG role.')
    try:
        width, height = int(tree.attrib['width']), int(tree.attrib['height'])
        if tree.attrib['viewBox'] != f'0 0 {width} {height}':
            raise ValueError('SVG viewport disagrees with dimensions.')
    except (KeyError, TypeError) as exc:
        raise ValueError('SVG dimensions are missing.') from exc
    return tree, dimensions(width, height)


# Limits for the application's own full-resolution previews (rendered screens, showcases): larger than an email
# picture, still bounded. The same complete validation applies; only the limits differ.
PREVIEW_LIMITS = {'max_bytes': 16_000_000, 'max_side': 8000, 'max_pixels': 12_000_000}


def png_dimensions(data, max_bytes=None, max_side=None, max_pixels=None):
    """Validate the bounded PNG container, CRCs and exact bounded decompressed rows. The limits default to the
    email-picture limits (read at call time); previews pass PREVIEW_LIMITS."""
    max_bytes = MAX_IMAGE_BYTES if max_bytes is None else max_bytes
    if len(data) > max_bytes or not data.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('PNG is missing, invalid or oversized.')
    position, chunks, compressed = 8, [], bytearray()
    width = height = channels = None
    while position < len(data):
        if position + 12 > len(data):
            raise ValueError('Truncated PNG.')
        size, kind = struct.unpack('>I4s', data[position:position + 8])
        end = position + size + 12
        if end > len(data) or size > max_bytes:
            raise ValueError('Truncated/oversized PNG chunk.')
        payload = data[position + 8:end - 4]
        if zlib.crc32(kind + payload) & 0xffffffff != struct.unpack('>I', data[end - 4:end])[0]:
            raise ValueError('PNG checksum mismatch.')
        if kind == b'IHDR' and not chunks and size == 13:
            width, height, depth, color, compression, filtering, interlace = struct.unpack('>IIBBBBB', payload)
            dimensions(width, height, max_side, max_pixels)
            if depth != 8 or color not in {2, 6} or (compression, filtering, interlace) != (0, 0, 0):
                raise ValueError('Unsupported PNG encoding.')
            channels = 4 if color == 6 else 3
        elif kind == b'IDAT' and width is not None and b'IEND' not in chunks:
            compressed.extend(payload)
        elif kind == b'IEND' and size == 0 and end == len(data):
            pass
        else:
            raise ValueError('Unsupported PNG chunk/order.')
        chunks.append(kind)
        position = end
    if not chunks or chunks[-1] != b'IEND' or b'IDAT' not in chunks:
        raise ValueError('Incomplete PNG.')
    expected = (width * channels + 1) * height
    try:
        decoder = zlib.decompressobj()
        rows = decoder.decompress(compressed, expected + 1)
        if (len(rows) != expected or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
                or any(rows[offset] > 4 for offset in range(0, expected, width * channels + 1))):
            raise ValueError('PNG pixel data disagrees with dimensions.')
    except zlib.error as exc:
        raise ValueError('Invalid PNG pixel stream.') from exc
    return width, height


def font_info(path):
    """Read the family from an explicitly selected bounded TrueType/OpenType font."""
    data = read_bounded(path, 5_000_000)
    try:
        count = struct.unpack('>H', data[4:6])[0]
        for offset in range(12, 12 + min(count, 256) * 16, 16):
            tag, _, start, size = struct.unpack('>4sIII', data[offset:offset + 16])
            if tag == b'name':
                table = data[start:start + size]
                _, records, strings = struct.unpack('>HHH', table[:6])
                for i in range(min(records, 1000)):
                    platform, _, _, identifier, length, relative = struct.unpack('>HHHHHH', table[6 + i * 12:18 + i * 12])
                    if platform in {0, 3} and identifier == 1:
                        family = table[strings + relative:strings + relative + length].decode('utf-16-be')
                        if family and len(family) <= 100 and all(c.isalnum() or c in ' -' for c in family):
                            return {'filename': Path(path).name, 'family': family, 'sha256': sha(data)}
    except (ValueError, struct.error, UnicodeError):
        pass
    raise ValueError('An explicit readable font with a supported family is required.')


WORKER_ENVIRONMENT = ('SYSTEMROOT', 'SystemRoot', 'WINDIR', 'PATH', 'TEMP', 'TMP', 'TMPDIR', 'LANG', 'LC_ALL')


def worker_environment():
    """The renderer's environment: only what the interpreter needs; no keys, tokens, proxies or database URLs."""
    return {name: os.environ[name] for name in WORKER_ENVIRONMENT if name in os.environ}


class RendererUnavailable(ValueError):
    """The optional offline renderer (requirements-raster.lock.txt) is not installed or cannot start; the input was
    not judged, so callers must not report it as a problem with the picture or drawing."""


def _worker(request, output_limit):
    try:
        result = subprocess.run([sys.executable, '-m', 'app.raster_worker'], input=_json(request).encode(),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=RENDER_TIMEOUT, cwd=ROOT, env=worker_environment(),
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0)
    except subprocess.TimeoutExpired as exc:
        raise ValueError('Offline raster renderer timed out; no bundle published.') from exc
    except OSError as exc:
        raise RendererUnavailable('Offline raster renderer is unavailable.') from exc
    if result.returncode:
        if b'renderer_unavailable' in result.stderr:
            raise RendererUnavailable('Offline raster renderer unavailable; install requirements-raster.lock.txt. '
                                      'No bundle published.')
        raise ValueError('Offline raster export failed; install the pinned raster extra and supply valid fonts. No bundle published.')
    if len(result.stdout) > output_limit:
        raise ValueError('Renderer output exceeds its limit.')
    return result.stdout


def generated_image_size(data):
    """(format, width, height) from the header of a generated PNG, JPEG or WebP; refuses anything else."""
    if not isinstance(data, bytes) or not 16 < len(data) <= MAX_GENERATED_BYTES:
        raise ValueError('Generated image is missing or oversized.')
    try:
        if data.startswith(b'\x89PNG\r\n\x1a\n') and data[12:16] == b'IHDR':
            kind, (width, height) = 'png', struct.unpack('>II', data[16:24])
        elif data.startswith(b'\xff\xd8'):
            position, kind, width = 2, 'jpeg', None
            while position + 9 < len(data):
                if data[position] != 0xff:
                    raise ValueError('Generated JPEG is malformed.')
                marker, length = data[position + 1], struct.unpack('>H', data[position + 2:position + 4])[0]
                if 0xc0 <= marker <= 0xcf and marker not in (0xc4, 0xc8, 0xcc):
                    height, width = struct.unpack('>HH', data[position + 5:position + 9])
                    break
                position += 2 + length
            if width is None:
                raise ValueError('Generated JPEG has no frame header.')
        elif data[:4] == b'RIFF' and data[8:12] == b'WEBP':
            kind, chunk = 'webp', data[12:16]
            if chunk == b'VP8X':
                width, height = 1 + int.from_bytes(data[24:27], 'little'), 1 + int.from_bytes(data[27:30], 'little')
            elif chunk == b'VP8L':
                bits = int.from_bytes(data[21:25], 'little')
                width, height = (bits & 0x3fff) + 1, ((bits >> 14) & 0x3fff) + 1
            elif chunk == b'VP8 ':
                width, height = (struct.unpack('<H', data[26:28])[0] & 0x3fff, struct.unpack('<H', data[28:30])[0] & 0x3fff)
            else:
                raise ValueError('Generated WebP is malformed.')
        else:
            raise ValueError('Generated image is not PNG, JPEG or WebP.')
    except struct.error as exc:
        raise ValueError('Generated image header is truncated.') from exc
    if not (0 < width <= MAX_GENERATED_SIDE and 0 < height <= MAX_GENERATED_SIDE):
        raise ValueError('Generated image dimensions are outside the allowed range.')
    return kind, width, height


def normalize_image(data, targets):
    """Decode an untrusted generated image only inside the isolated renderer and return one clean PNG per target
    (width, height), cropped to fill (xMidYMid slice). The PNGs carry only IHDR/IDAT/IEND chunks."""
    kind, _, _ = generated_image_size(data)
    if not 1 <= len(targets) <= 4 or not all(isinstance(t, (list, tuple)) and len(t) == 2 for t in targets):
        raise ValueError('Image normalisation needs one to four target sizes.')
    for width, height in targets:
        dimensions(width, height)
    request = {'normalize': {'format': kind, 'image': base64.b64encode(data).decode('ascii'),
                             'targets': [list(t) for t in targets]}}
    output = json.loads(_worker(request, 4 * MAX_ASSET_BYTES))
    if set(output) != {'renderer', 'images'} or len(output['images']) != len(targets):
        raise ValueError('Offline raster renderer returned an invalid bounded response.')
    images = [base64.b64decode(item, validate=True) for item in output['images']]
    for png, (width, height) in zip(images, targets):
        if png_dimensions(png) != (width, height):
            raise ValueError('Normalised image dimensions do not match.')
    return images, output['renderer']


def _render(svgs, font_paths, scale):
    request = {'svgs': {name: data.decode('utf-8') for name, data in svgs.items()},
               'font_paths': [str(Path(p).resolve()) for p in font_paths], 'scale': scale}
    stdout = _worker(request, 2 * MAX_ASSET_BYTES)
    try:
        output = json.loads(stdout)
        if set(output) != {'renderer', 'fonts', 'images'} or set(output['images']) != set(svgs):
            raise ValueError('Invalid renderer response fields.')
        return output, {name: base64.b64decode(output['images'][name], validate=True) for name in svgs}
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError('Offline raster renderer returned an invalid bounded response.') from exc


def export_rasters(package_id, font_paths, scale=1, root=ROOT):
    if type(scale) is not int or scale not in {1, 2} or not 1 <= len(font_paths) <= 2:
        raise ValueError('Raster export needs one/two explicit fonts and scale 1 or 2.')
    manifest, digest = verify_package(package_id, root)
    if manifest.get('generation_state') != 'complete':
        raise ValueError('Raster export requires a complete package.')
    folder = Path(root) / 'output/concepts' / package_id
    views = package_views(manifest)
    svgs = {name: read_bounded(folder / (name + '.svg'), MAX_SVG_FILE_BYTES) for name in views}
    sizes = {}
    for name, data in svgs.items():
        if sha(data) != manifest['files'][name + '.svg']:
            raise ValueError('Source SVG changed while reading.')
        _, (width, height) = validate_svg(data)
        sizes[name] = dimensions(width * scale, height * scale)
    fonts = [font_info(p) for p in font_paths]
    if any(font['family'] != fonts[0]['family'] for font in fonts):
        raise ValueError('Selected regular/bold fonts must share a family.')
    output, images = _render(svgs, font_paths, scale)
    if output['fonts'] != fonts:
        raise ValueError('Font configuration changed during rendering.')
    if sum(map(len, images.values())) > MAX_ASSET_BYTES:
        raise ValueError('Total PNG size limit exceeded.')
    settings = {'scale': scale, 'font_family': fonts[0]['family'], 'fonts': fonts,
                'system_fonts': False, 'external_references': False, 'timeout_seconds': RENDER_TIMEOUT,
                'max_dimension': MAX_DIMENSION, 'max_pixels': MAX_PIXELS, 'max_image_bytes': MAX_IMAGE_BYTES,
                'max_source_bytes': MAX_SOURCE_BYTES, 'max_asset_bytes': MAX_ASSET_BYTES,
                'max_message_bytes': MAX_MESSAGE_BYTES}
    record = {'version': VERSION, 'package_id': package_id, 'package_manifest_sha256': digest,
        'renderer': output['renderer'], 'settings': settings,
        'sources': {name + '.svg': sha(data) for name, data in svgs.items()}, 'assets': []}
    if views == SINGLE_VIEWS:
        record.update(version=SINGLE_VERSION, layout='single')
    for name in views:
        width, height = png_dimensions(images[name])
        if (width, height) != sizes[name]:
            raise ValueError('Renderer dimensions do not match requested output.')
        # Curated editorial mockups carry their own reviewed alt text.
        alt = (manifest.get('mockups') or {}).get('alt', {}).get(name) or             f'{name.capitalize()} enquiry concept for {manifest["lead"]["company"]}; proposed workflow with synthetic example data'
        record['assets'].append({'filename': name + '.png', 'sha256': sha(images[name]), 'width': width,
            'height': height, 'bytes': len(images[name]), 'content_type': 'image/png', 'alt': alt})
    identity = bundle_identity(record)
    record.update(bundle_id=identity, sendable=False, delivery_ready=False)
    files = {name + '.png': data for name, data in images.items()}
    files['manifest.json'] = _json(record).encode()
    base = Path(root) / 'output/concept-rasters'
    base.mkdir(parents=True, exist_ok=True)
    target = base / identity
    if not target.exists():
        staging = base / ('.building-' + uuid.uuid4().hex)
        staging.mkdir()
        for name, data in files.items():
            (staging / name).write_bytes(data)
        try:
            staging.rename(target)
        except OSError:
            # Concurrent identical export: verify the winner; never replace it.
            if not target.exists():
                raise
    if {p.name for p in target.iterdir()} != set(files) or any((target / name).read_bytes() != data for name, data in files.items()):
        raise ValueError('Existing raster bundle differs; it will not be overwritten.')
    return {'bundle_id': identity, 'manifest_sha256': sha(files['manifest.json']), 'directory': str(target.resolve()),
            'assets': record['assets'], 'sendable': False, 'delivery_ready': False}


def load_bundle(bundle_id, expected_hash, package_id, package_hash, root=ROOT):
    _uuid(bundle_id)
    if not isinstance(expected_hash, str) or not re.fullmatch('[0-9a-f]{64}', expected_hash):
        raise ValueError('An exact raster manifest hash is required.')
    base = (Path(root) / 'output/concept-rasters').resolve()
    directory = (base / bundle_id).resolve()
    if directory.parent != base:
        raise ValueError('Raster bundle escaped its private directory.')
    data = read_bounded(directory / 'manifest.json', 65536)
    if sha(data) != expected_hash:
        raise ValueError('Raster manifest hash mismatch.')
    manifest = json.loads(data)
    if _json(manifest).encode() != data:
        raise ValueError('Raster manifests are immutable canonical artifacts.')
    single = manifest.get('version') == SINGLE_VERSION
    views = SINGLE_VIEWS if single else VIEWS
    if (manifest['version'] not in {VERSION, SINGLE_VERSION} or manifest.get('layout') != ('single' if single else None)
            or manifest['bundle_id'] != bundle_id
            or bundle_identity(manifest) != bundle_id
            or manifest['package_id'] != package_id or manifest['package_manifest_sha256'] != package_hash
            or manifest['sendable'] is not False or manifest['delivery_ready'] is not False
            or [a['filename'] for a in manifest['assets']] != [name + '.png' for name in views]):
        raise ValueError('Raster bundle/package identity mismatch.')
    source, current_hash = verify_package(package_id, root)
    if (current_hash != package_hash or package_views(source) != views
            or manifest['sources'] != {name + '.svg': source['files'][name + '.svg'] for name in views}):
        raise ValueError('Raster sources do not match the package.')
    assets = []
    for asset in manifest['assets']:
        path = (directory / asset['filename']).resolve()
        if path.parent != directory:
            raise ValueError('Raster image escaped the bundle.')
        png = read_bounded(path, MAX_IMAGE_BYTES)
        if (sha(png) != asset['sha256'] or len(png) != asset['bytes']
                or png_dimensions(png) != (asset['width'], asset['height']) or asset['content_type'] != 'image/png'):
            raise ValueError('Raster image bytes/dimensions mismatch.')
        from app import identity
        assets.append({**asset, 'cid': asset['filename'][:-4] + '-' + asset['sha256'] + '@' + identity.load().domain,
                       'data_base64': base64.b64encode(png).decode('ascii')})
    if sum(asset['bytes'] for asset in assets) > MAX_ASSET_BYTES:
        raise ValueError('Total PNG size limit exceeded.')
    return manifest, assets
