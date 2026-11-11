"""Private bounded renderer process. Only the allowlisted internal SVG subset is accepted."""
import base64
import hashlib
import json
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

from app.raster import (MAX_ASSET_BYTES, MAX_GENERATED_BYTES, MAX_SVG_FILE_BYTES, dimensions, font_info,
                        generated_image_size, png_dimensions, validate_svg, SINGLE_VIEWS, VIEWS)

MIME = {'png': 'image/png', 'jpeg': 'image/jpeg', 'webp': 'image/webp'}


def normalize(job):
    """Re-encode one untrusted generated image as clean PNGs at fixed sizes. The image is only ever referenced as a
    data URI inside an SVG this process writes; no file, font or network resource is available to it."""
    import resvg_py
    if set(job) != {'format', 'image', 'targets'} or not 1 <= len(job['targets']) <= 4:
        raise ValueError('Unsupported normalisation request.')
    data = base64.b64decode(job['image'], validate=True)
    kind, _, _ = generated_image_size(data)
    if kind != job['format']:
        raise ValueError('Generated image format mismatch.')
    href = f'data:{MIME[kind]};base64,' + base64.b64encode(data).decode('ascii')
    images = []
    for width, height in job['targets']:
        dimensions(width, height)
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
               f'<image x="0" y="0" width="{width}" height="{height}" preserveAspectRatio="xMidYMid slice" href="{href}"/>'
               '</svg>')
        png = resvg_py.svg_to_bytes(svg_string=svg, width=width, height=height, skip_system_fonts=True, font_dirs=[])
        png = bytes(png)
        png_dimensions(png)
        images.append(png)
    if sum(map(len, images)) > 2 * MAX_ASSET_BYTES:
        raise ValueError('Total normalised output is oversized.')
    print(json.dumps({'renderer': {'name': 'resvg-py', 'version': resvg_py.__version__,
        'resvg_version': resvg_py.__resvg_version__,
        'worker_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()},
        'images': [base64.b64encode(png).decode('ascii') for png in images]}))


def main():
    # All user-specified resources are rejected by validate_svg before resvg sees SVG.
    import resvg_py
    bound = max(2 * MAX_SVG_FILE_BYTES, MAX_GENERATED_BYTES * 4 // 3) + 65536
    data = sys.stdin.buffer.read(bound + 1)
    if len(data) > bound:
        raise ValueError('Renderer input exceeds its bound.')
    request = json.loads(data)
    if set(request) == {'normalize'}:
        return normalize(request['normalize'])
    if set(request) != {'svgs', 'font_paths', 'scale'} or set(request['svgs']) not in (set(VIEWS), set(SINGLE_VIEWS)):
        raise ValueError('Unsupported renderer request.')
    views = SINGLE_VIEWS if set(request['svgs']) == set(SINGLE_VIEWS) else VIEWS
    scale = request['scale']
    if type(scale) is not int or scale not in {1, 2} or not 1 <= len(request['font_paths']) <= 2:
        raise ValueError('Unsupported renderer settings.')
    fonts = [font_info(p) for p in request['font_paths']]
    images = {}
    for name in views:
        svg, (width, height) = validate_svg(request['svgs'][name].encode())
        dimensions(width * scale, height * scale)
        for node in svg.iter():
            if 'font-family' in node.attrib:
                node.attrib['font-family'] = fonts[0]['family']
        png = resvg_py.svg_to_bytes(svg_string=ET.tostring(svg, encoding='unicode'),
            width=width * scale, height=height * scale, skip_system_fonts=True,
            font_files=request['font_paths'], font_dirs=[], font_family=fonts[0]['family'])
        png_dimensions(png)
        images[name] = png
    if sum(map(len, images.values())) > MAX_ASSET_BYTES:
        raise ValueError('Total renderer output is oversized.')
    print(json.dumps({'renderer': {'name': 'resvg-py', 'version': resvg_py.__version__,
        'resvg_version': resvg_py.__resvg_version__,
        'worker_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()},
        'fonts': fonts, 'images': {name: base64.b64encode(data).decode('ascii') for name, data in images.items()}}))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        message = 'renderer_unavailable' if isinstance(exc, ImportError) else 'raster_export_failed'
        print(message + ': no successful raster output.', file=sys.stderr)
        sys.exit(1)
