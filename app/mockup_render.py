"""Isolated rendering, layout checks, generic finishing and presentation for model-written mockup HTML.

The text model writes each view as static HTML and CSS (untrusted data, never executed by this process). This
module
- sanitises it (no scripts, event handlers, frames, forms, external references; only allowlisted images);
- renders it in the isolated render container (capture-runtime/render_worker.py in the Playwright image: network
  none, read-only root, all capabilities dropped, seccomp, JavaScript disabled, only listed files served from memory)
  - never in a host browser;
- measures the rendered DOM (overflow, scroll/clip containers hiding content, text outside the screen or its
  container, text and button sizes, safe areas, images, empty bands) for automatic checks;
- applies generic, documented finishing (standards mode, removing body clipping and internal scroll areas) that
  works for any design - never business-specific patches;
- composes the presentation pictures (desktop + phone showcase, a tightly framed phone detail, email-width
  exports and 640/340 px previews) with CSS-drawn devices, rendered by the same isolated worker.

Passing these checks is automatic validation only; an operator still judges and approves the pictures.
"""
import base64
from collections import deque
import difflib
import hashlib
import html as html_lib
import json
from pathlib import Path
import queue
import re
import struct
import subprocess
import threading
import time
import uuid
import zlib

from app.paths import ROOT

VERSION = 1
IMAGE = 'outreach-render:1'
WORKER = ROOT / 'capture-runtime' / 'render_worker.py'
FONT_DIR = ROOT / 'app' / 'render_assets' / 'fonts'
VIEWS = {'desktop': {'width': 1280, 'height': 800, 'dsf': 2}, 'mobile': {'width': 390, 'height': 844, 'dsf': 3}}
PHONE_SAFE = (50, 24)          # camera island / home indicator, in mobile CSS px (declared once, used everywhere)
MIN_TEXT = 12
BASELINE_GAP = 8     # px a container may hide when NO element is cut off (inline-picture baseline space)
BAND_MIN = 120       # an internal empty band is a visual note from max(BAND_MIN, BAND_SHARE x usable height)
BAND_SHARE = 0.18
TRAILING_SHARE = {'desktop': 0.25, 'mobile': 0.30}  # empty screen below the last visible content (visual-note guide)
MEDIA_TAGS = {'img', 'svg', 'picture', 'path', 'g', 'circle', 'rect', 'line', 'polyline', 'polygon', 'ellipse'}
ACTION_TAGS = {'button', 'a', 'input', 'select', 'textarea', 'label'}
VALIDATOR = 'html-checks-v5'   # approval requires a revision checked by this version (render again to re-check)
# v5 only moved spacing from blockers to visual notes: a v4 revision WITHOUT problems has no v5 blocker either, so its
# checks stay current (its spacing measurements, if any, are among its v4 warnings).
PASSED_COMPATIBLE = {'html-checks-v4'}
PANEL_VOID_MIN = 140   # an empty span inside a boxed panel is a large visual note from max(PANEL_VOID_MIN, SHARE x height)
PANEL_VOID_SHARE = 0.3
CORE_TEXT = {'desktop': 14, 'mobile': 14}   # core information size; at most CORE_SHARE of the text may be smaller
CORE_SHARE = 0.4
MIN_ACTION = {'desktop': 15, 'mobile': 15}
MAX_HTML = 150_000
ASSET_PREFIX = '/assets/'
# Email slots of the existing composer layout (app/visual_email.py): desktop 688 px, mobile 300 px wide.
EMAIL_SLOTS = {'desktop': 688, 'mobile': 300}
FAMILIES = {
    'Inter': [(w, 'normal', f'inter-latin-{w}-normal.woff2') for w in (400, 500, 600, 700)],
    'Manrope': [(w, 'normal', f'manrope-latin-{w}-normal.woff2') for w in (400, 500, 600, 700)],
    'Libre Baskerville': [(400, 'normal', 'libre-baskerville-latin-400-normal.woff2'),
                          (700, 'normal', 'libre-baskerville-latin-700-normal.woff2'),
                          (400, 'italic', 'libre-baskerville-latin-400-italic.woff2')],
    'Fraunces': [(400, 'normal', 'fraunces-latin-400-normal.woff2'), (600, 'normal', 'fraunces-latin-600-normal.woff2'),
                 (700, 'normal', 'fraunces-latin-700-normal.woff2'), (400, 'italic', 'fraunces-latin-400-italic.woff2')],
}
FONT_NOTE = ('"Inter" (400-700, neutral sans), "Manrope" (400-700, friendly geometric sans), "Libre Baskerville" '
             '(400, 400 italic, 700, classic book serif), "Fraunces" (400, 400 italic, 600, 700, warm display serif)')
GENERIC_FAMILIES = {'serif', 'sans-serif', 'system-ui', 'monospace', 'ui-sans-serif', 'ui-serif', '-apple-system',
                    'blinkmacsystemfont', 'segoe ui', 'arial', 'helvetica', 'georgia', 'times new roman'}


class RenderUnavailable(ValueError):
    """The isolated renderer cannot run (Docker or its image is missing); nothing was rendered."""


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode('utf-8')).hexdigest()


def png_size(data):
    if data[:8] != b'\x89PNG\r\n\x1a\n':
        raise ValueError('not a PNG')
    return struct.unpack('>II', data[16:24])


# ---------------------------------------------------------------- fonts
def font_inventory():
    """{family: 'ok' | 'missing' | 'changed'}: a family is offered only when every file is present and matches the
    SHA-256 pinned in fonts.json (a missing or altered file is reported, never served)."""
    try:
        pinned = json.loads((FONT_DIR / 'fonts.json').read_text(encoding='utf-8'))['files']
    except (OSError, ValueError, KeyError):
        pinned = {}
    state = {}
    for family, faces in FAMILIES.items():
        files = [FONT_DIR / f for _, _, f in faces]
        if not all(p.is_file() for p in files):
            state[family] = 'missing'
        elif not all(p.name in pinned and sha(p.read_bytes()) == pinned[p.name]['sha256'] for p in files):
            state[family] = 'changed'
        else:
            state[family] = 'ok'
    return state


_FONTS = {}


def available_families():
    """Bundled families whose files are present and verified (app/render_assets/fonts/README.md)."""
    key = tuple((f, (FONT_DIR / f).stat().st_mtime_ns if (FONT_DIR / f).is_file() else 0)
                for faces in FAMILIES.values() for _, _, f in faces)
    if key not in _FONTS:
        _FONTS.clear()
        inventory = font_inventory()
        _FONTS[key] = {family: faces for family, faces in FAMILIES.items() if inventory[family] == 'ok'}
    return _FONTS[key]


def font_note():
    families = available_families()
    if len(families) == len(FAMILIES):
        return FONT_NOTE
    if not families:
        return 'no web fonts (use system-ui, sans-serif or serif)'
    return ', '.join(f'"{family}"' for family in families)


def font_faces():
    return '\n'.join(f"@font-face{{font-family:'{family}';font-style:{style};font-weight:{weight};font-display:block;"
                     f"src:url(/fonts/{file}) format('woff2');}}"
                     for family, faces in available_families().items() for weight, style, file in faces)


def font_files():
    return {f'/fonts/{file}': ('font/woff2', (FONT_DIR / file).read_bytes())
            for faces in available_families().values() for _, _, file in faces}


# ---------------------------------------------------------------- sanitising
BLOCKS = r'script|iframe|object|embed|template|noscript|audio|video|canvas|foreignObject|title|style\s+[^>]*media'
VOIDS = r'link|img|base|input|source|track|image|embed|meta|param|frame|frameset|form|textarea|select'
HEADER = ('<meta charset="utf-8">\n<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
          'style-src \'unsafe-inline\'; font-src http://render.invalid; img-src data: http://render.invalid; '
          'base-uri \'none\'; form-action \'none\'">\n')


URL_FUNCTIONS = {'url', 'src', 'image', 'image-set', '-webkit-image-set', 'cross-fade', '-webkit-cross-fade',
                 'element', '-moz-element', 'expression'}
CSS_RISK = re.compile(r'\\|@|\b(?:url|src|image|image-set|cross-fade|element|expression)\s*\(', re.I)


def _css_ident(css, i):
    """(name, end): a CSS identifier starting at i with its escapes decoded (u\\72l reads as "url")."""
    name, n = [], len(css)
    while i < n:
        c = css[i]
        if c == '\\' and i + 1 < n and css[i + 1] != '\n':
            hexa = re.match(r'[0-9a-fA-F]{1,6}', css[i + 1:i + 7])
            if hexa:
                code = int(hexa.group(0), 16)
                name.append(chr(code) if 0 < code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF else '\ufffd')
                i += 1 + len(hexa.group(0))
                if i < n and css[i] in ' \t\n\r\f':
                    i += 1
            else:
                name.append(css[i + 1])
                i += 2
        elif c.isalnum() or c in '-_' or ord(c) > 127:
            name.append(c)
            i += 1
        else:
            break
    return ''.join(name), i


def _css_skip(css, i, closers):
    """Index just after the construct that ends at the first unnested character in closers (strings, comments and
    escapes respected), or len(css) when it never ends."""
    depth, n = 0, len(css)
    while i < n:
        c = css[i]
        if c == '\\':
            i += 2
            continue
        if c in '"\'':
            i += 1
            while i < n and css[i] != c and css[i] != '\n':
                i += 2 if css[i] == '\\' else 1
            i += 1
            continue
        if css.startswith('/*', i):
            end = css.find('*/', i + 2)
            i = n if end < 0 else end + 2
            continue
        if depth == 0 and c in closers:
            return i + 1
        if c in '([{':
            depth += 1
        elif c in ')]}':
            depth = max(0, depth - 1)
        i += 1
    return n


def clean_css(css):
    """(clean css, removed): every @import statement (also with a quoted or url() target containing ';', comments or
    escapes) and every function that can load a resource (url() except url(#id) for inline SVG, image-set(), src(),
    image(), cross-fade(), element(), expression()) is removed; everything else, including comments, is kept
    byte-for-byte. A pure tokenizer: no regular expression decides where a statement ends."""
    out, found, i, n = [], [], 0, len(css)
    start = 0
    while i < n:
        c = css[i]
        if c in '"\'':
            i += 1
            while i < n and css[i] != c and css[i] != '\n':
                i += 2 if css[i] == '\\' else 1
            i += 1
            continue
        if css.startswith('/*', i):
            end = css.find('*/', i + 2)
            i = n if end < 0 else end + 2
            continue
        if c == '@':
            name, j = _css_ident(css, i + 1)
            if name.lower() == 'import':
                end = _css_skip(css, j, ';{')
                if end <= n and css[end - 1:end] == '{':
                    end = _css_skip(css, end, '}')
                out.append(css[start:i])
                found.append({'kind': 'css-import', 'text': css[i:end][:160]})
                i = start = end
                continue
            i = j if j > i + 1 else i + 1
            continue
        if c.isalpha() or c in '-_\\' or ord(c) > 127:
            name, j = _css_ident(css, i)
            k = j
            if k < n and css[k] == '(' and name.lower() in URL_FUNCTIONS:
                end = _css_skip(css, k + 1, ')')
                argument = css[k + 1:end - 1].strip()
                if name.lower() == 'url' and (argument.startswith('#') or argument[1:2] == '#'
                                              and argument[:1] in '"\'' and argument[-1:] == argument[:1]
                                              and '\\' not in argument):
                    i = end
                    continue
                out.append(css[start:i])
                kind = 'css-expression' if name.lower() == 'expression' else 'css-url'
                found.append({'kind': kind, 'text': css[i:end][:160]})
                out.append('none')
                i = start = end
                continue
            i = max(j, i + 1)
            continue
        i += 1
    out.append(css[start:])
    return ''.join(out), found


def sanitize(html, allowed_images=()):
    """(clean html, removed constructs). Everything active or external is removed; <img> survives only when its src
    is exactly one of allowed_images and it has no attributes besides src/alt/class/width/height/style/loading."""
    found = []
    allowed_images = set(allowed_images)

    def note(kind, text):
        found.append({'kind': kind, 'text': text[:160]})
        return ''

    out = re.sub(r'<(script|iframe|object|embed|template|noscript|audio|video|canvas|foreignObject|title)\b[^>]*>.*?'
                 r'</\1\s*>', lambda m: note('element', m.group(0)), html, flags=re.I | re.S)
    out = re.sub(r'<(script|iframe|object|embed|template|noscript|audio|video|canvas|foreignObject|title)\b[^>]*/?>',
                 lambda m: note('element', m.group(0)), out, flags=re.I)

    def void(m):
        tag = m.group(1).lower()
        if tag == 'img':
            src = re.search(r'\ssrc\s*=\s*"([^"]*)"', m.group(0), re.I)
            rest = re.sub(r'\s(src|alt|class|width|height|style|loading)\s*=\s*"[^"]*"', '', m.group(0)[4:], flags=re.I)
            if src and src.group(1) in allowed_images and re.fullmatch(r'\s*/?>', rest):
                return m.group(0).replace(src.group(0), ' data-allowed-src="' + src.group(1) + '"')
            return note('element', m.group(0))
        if tag == 'meta' and re.match(r'<meta\s+(charset=["\']?utf-8["\']?|name=["\']viewport["\'][^>]*)\s*/?>$',
                                      m.group(0), re.I):
            return m.group(0)
        return note('element', m.group(0))
    out = re.sub(rf'<({VOIDS})\b[^>]*>', void, out, flags=re.I)
    out = re.sub(r'</(form|textarea|select)\s*>', lambda m: note('element', m.group(0)), out, flags=re.I)
    out = re.sub(r'\s(on[a-z]+)\s*=\s*("[^"]*"|\'[^\']*\'|[^\s>]+)', lambda m: note('event-attribute', m.group(0)),
                 out, flags=re.I)
    out = re.sub(r'\s((?:xlink:)?href|src|srcset|action|formaction|background|poster|data|ping)\s*=\s*'
                 r'("([^"]*)"|\'([^\']*)\'|[^\s>]+)',
                 lambda m: (m.group(0) if (m.group(3) or m.group(4) or m.group(2)).strip('"\'').strip().startswith('#')
                            else note('reference-attribute', m.group(0))), out, flags=re.I)
    out = re.sub(r'data-allowed-src="([^"]*)"', lambda m: 'src="' + m.group(1) + '"', out)
    # CSS is cleaned by a tokenizer (clean_css) wherever the browser would parse it: the raw text of <style>
    # elements and the entity-decoded value of every attribute that can carry CSS functions (style, and SVG
    # presentation attributes such as fill or filter). Quoted strings, comments, escapes and nested parentheses
    # are respected, so a quoted URL containing ';' can never leave a fragment behind.
    def style_element(m):
        css, notes = clean_css(m.group(2))
        found.extend(notes)
        return m.group(1) + css + m.group(3)
    out = re.sub(r'(<style\b[^>]*>)(.*?)(</style\s*>)', style_element, out, flags=re.I | re.S)

    def css_attribute(m):
        value = html_lib.unescape(m.group(3) if m.group(3) is not None else m.group(4))
        if not CSS_RISK.search(value):
            return m.group(0)
        css, notes = clean_css(value)
        found.extend(notes)
        return f'{m.group(1)}="{html_lib.escape(css, quote=True)}"'
    out = re.sub(r'(\s[A-Za-z_:][-\w:.]*)\s*=\s*("([^"]*)"|\'([^\']*)\')', css_attribute, out)
    if re.search(r'<head[^>]*>', out, re.I):
        out = re.sub(r'(<head[^>]*>)', lambda m: m.group(1) + '\n' + HEADER + f'<style id="render-fonts">{font_faces()}'
                     '</style>\n', out, count=1, flags=re.I)
    else:
        found.append({'kind': 'structure', 'text': 'no <head>; the isolation header was prepended'})
        doctype = re.match(r'\s*<!doctype html>\s*', out, re.I)
        cut = doctype.end() if doctype else 0  # the doctype must stay first (standards mode)
        out = out[:cut] + HEADER + f'<style id="render-fonts">{font_faces()}</style>\n' + out[cut:]
    return out, found


# ---------------------------------------------------------------- generic finishing
FINISHING = 'generic-finishing-v6'   # v6: the space pass (unstretch, desktop fit)
# The rendering baseline: a small, standard reset placed BEFORE the design's own styles, so every rule the design
# writes still wins (any selector of equal or higher specificity, later in the document). It never sets overflow,
# heights or anything that could hide content. Mobile pages also get the phone's safe areas as custom properties.
BASELINE = ('*,*::before,*::after{box-sizing:border-box}'
            'button,input,select,textarea{font:inherit}'
            'img{max-width:100%;height:auto}')


def baseline_css(view=None):
    top, bottom = PHONE_SAFE if view == 'mobile' else (0, 0)
    return BASELINE + f':root{{--safe-area-top:{top}px;--safe-area-bottom:{bottom}px}}'


def finish(html, view=None):
    """Generic, documented corrections that never change content: the rendering baseline (border-box sizing,
    controls inherit the page font, pictures bounded by their container, safe areas as CSS variables), standards
    mode, no clipping on html/body and no hidden internal scroll areas, so overflow becomes visible to the checks
    instead of being concealed. Returns (html, changes) where each change names the rule; business-specific
    restyling is left to the model."""
    changes, out = [], html
    if not re.match(r'\s*<!doctype html>', out, re.I):
        out = re.sub(r'^\s*<!?doctype[^>]*>\s*', '', out, flags=re.I)
        out = '<!doctype html>\n' + out
        changes.append('standards mode: added or repaired <!doctype html>')
    hidden = re.subn(r'(overflow(?:-[xy])?\s*:\s*)(auto|scroll|overlay)\b', r'\1visible', out, flags=re.I)
    if hidden[1]:
        out = hidden[0]
        changes.append(f'internal scroll areas: {hidden[1]} overflow auto/scroll declaration(s) set to visible')
    base = f'<style id="render-finishing-base">{baseline_css(view)}</style>'
    if re.search(r'<head[^>]*>', out, re.I):
        out = re.sub(r'(<head[^>]*>)', lambda m: m.group(1) + base, out, count=1, flags=re.I)
    else:
        out = re.sub(r'^(<!doctype html>\s*)', lambda m: m.group(1) + base, out, count=1, flags=re.I)
    changes.append('rendering baseline before the design\'s styles: border-box sizing, controls inherit the page font, '
                   'pictures bounded by their container' + (', phone safe areas as --safe-area-top/--safe-area-bottom'
                                                            if view == 'mobile' else ''))
    # Clipping is removed, the design's own height is kept: a fixed-height body that overflows still reports its
    # full scroll height to the checks, while children sized against it (height:100%, flex stretch) keep the layout
    # the design intended (releasing the height to auto collapsed full-height sidebars).
    rule = 'html,body{max-height:none!important;overflow:visible!important}'
    if re.search(r'(?<![\w-])(html|body)[^{}]*\{[^}]*(max-height\s*:|overflow\s*:\s*hidden)', out, re.I):
        out = re.sub(r'</head>', f'<style id="render-finishing">{rule}</style></head>', out, count=1, flags=re.I) \
            if re.search(r'</head>', out, re.I) else out + f'<style id="render-finishing">{rule}</style>'
        changes.append('page clipping: html/body overflow:hidden and max-height released (the design\'s height kept)')
    return out, changes


def diff(before, after, name, labels=('model', 'finished')):
    split = lambda s: s.replace('}', '}\n').replace('><', '>\n<').splitlines(keepends=True)
    return ''.join(difflib.unified_diff(split(before), split(after), fromfile=f'{name} ({labels[0]})',
                                        tofile=f'{name} ({labels[1]})'))


# ---------------------------------------------------------------- the isolated renderer
class DockerRenderer:
    """Renders through capture-runtime/render_worker.py in a fresh, network-less container per batch."""
    MAX_LINE = 96 * 1024 * 1024

    def __init__(self, image=IMAGE):
        self.image = image
        self._identity = None

    def identity(self):
        from app import capture_runtime as cr
        try:
            value = json.loads(cr.docker_output('image', 'inspect', self.image))[0]
        except (cr.RuntimeUnavailable, ValueError, IndexError) as exc:
            raise RenderUnavailable(
                f'The isolated mockup renderer image {self.image} is not available. Start Docker Desktop and build it '
                '(SETUP_AND_USAGE.md, "Mockup renderer"). Nothing was rendered. ' + str(exc)[:300]) from None
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', value.get('Id', '')):
            raise RenderUnavailable('Unexpected renderer image identity.')
        return value['Id']

    def status(self, probe=False):
        """Readiness with an actionable reason: docker_missing, docker_not_running, image_missing, image_outdated
        (the image was built from an older worker; found by a no-render identity probe when probe=True) or ready.
        Fonts are reported separately (missing optional fonts fall back to system fonts and are named in the checks)."""
        from app import capture_runtime as cr
        inventory = font_inventory()
        fonts = {'available': sorted(f for f, v in inventory.items() if v == 'ok'),
                 'missing': sorted(f for f, v in inventory.items() if v == 'missing'),
                 'changed': sorted(f for f, v in inventory.items() if v == 'changed')}
        build = ('docker build -f render.Dockerfile --build-arg BASE=outreach-capture:1 -t outreach-render:1 . '
                 '(in capture-runtime; see SETUP_AND_USAGE.md, "Mockup renderer")')
        try:
            cr.docker_command('version')
        except cr.RuntimeUnavailable:
            return {'available': False, 'state': 'docker_missing', 'fonts': fonts,
                    'reason': 'Docker is not installed or not on PATH, so the isolated renderer cannot run.',
                    'action': 'Install Docker Desktop, then build the renderer image: ' + build}
        try:
            cr.docker_output('version', '--format', '{{.Server.Version}}')
        except cr.RuntimeUnavailable as exc:
            # Engine unreachable through the application's pinned endpoint (the `default` context, stripped
            # environment). The diagnostics say whether a shell's own context would reach Docker Desktop meanwhile.
            engine = cr.engine_diagnostics()
            reason = ('Docker is installed but its engine is unreachable at ' + (engine['endpoint'] or 'the default '
                      'context') + ' (the application always uses the default context and ignores DOCKER_HOST and '
                      'DOCKER_CONTEXT).')
            if engine.get('shell_reachable'):
                reason += (f' Your shell reaches Docker through the {engine["shell_context"]} context '
                           f'({engine["shell_endpoint"]}), so Docker Desktop runs but has not exposed the default '
                           'endpoint (yet).')
            return {'available': False, 'state': 'docker_not_running', 'fonts': fonts, 'reason': reason,
                    'detail': str(exc)[-400:], 'engine': engine,
                    'action': 'Start Docker Desktop (or wait until it finishes starting) and check that `docker '
                              '--context default version` works; the application retries by itself.'}
        try:
            image = self.identity()
        except RenderUnavailable:
            return {'available': False, 'state': 'image_missing', 'fonts': fonts,
                    'reason': f'The renderer image {self.image} has not been built on this computer.',
                    'action': 'Build it: ' + build}
        if probe:
            try:
                self.render([], identity=True, timeout=60)
            except (RenderUnavailable, ValueError) as exc:
                stale = 'stale' in str(exc)
                return {'available': False, 'state': 'image_outdated' if stale else 'renderer_failed', 'fonts': fonts,
                        'image': image, 'reason': ('The renderer image was built from an older version of the render '
                                                   'worker.' if stale else 'The renderer did not start: ' + str(exc)[:300]),
                        'action': 'Rebuild it: ' + build if stale else 'Check Docker Desktop, then rebuild: ' + build}
        return {'available': True, 'state': 'ready', 'image': image, 'fonts': fonts, 'probed': probe,
                'engine': 'isolated container (network none)'}

    def render(self, jobs, files=None, timeout=240, identity=False):
        """jobs: render jobs; files: {path: (type, bytes)} shared by every job of the batch (sent once)."""
        from app import capture_runtime as cr
        image = self.identity()
        name = 'outreach-render-' + uuid.uuid4().hex
        args = ['create', '--pull', 'never', '--name', name, '-i', '--network', 'none', '--read-only',
                '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges=true', '--security-opt',
                'seccomp=' + str(ROOT / 'capture-runtime' / 'seccomp.json'), '--pids-limit', '256',
                '--memory', '1g', '--cpus', '1', '--shm-size', '256m', '--init', '--user', 'pwuser',
                '--tmpfs', '/tmp:rw,nosuid,nodev,size=268435456', image]
        proc, lines, stderr = None, queue.Queue(maxsize=4), deque(maxlen=32)
        try:
            try:
                cr.docker_output(*args)
                cr.inspect_isolation(json.loads(cr.docker_output('inspect', name))[0], image)
            except cr.RuntimeUnavailable as exc:
                raise RenderUnavailable(str(exc)) from None
            proc = subprocess.Popen(cr.docker_command('start', '-a', '-i', name), env=cr.child_environment(),
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            def drain_stderr():
                while chunk := proc.stderr.read1(4096):
                    stderr.append(chunk)
            threading.Thread(target=drain_stderr, daemon=True).start()

            def read_lines():
                while True:
                    line = proc.stdout.readline(self.MAX_LINE + 1)
                    lines.put(line if line and len(line) <= self.MAX_LINE else None)
                    if not line or len(line) > self.MAX_LINE:
                        return
            threading.Thread(target=read_lines, daemon=True).start()
            payload = {'files': _files_payload(files or {}), 'jobs': jobs}
            if identity:
                payload['identity'] = True
            proc.stdin.write((json.dumps(payload, ensure_ascii=True) + '\n').encode())
            proc.stdin.flush()
            ready, started = False, time.monotonic()
            while time.monotonic() - started < timeout:
                try:
                    line = lines.get(timeout=.25)
                except queue.Empty:
                    continue
                if line is None:
                    raise RenderUnavailable('The render container stopped unexpectedly: '
                                            + b''.join(stderr).decode('utf-8', 'replace')[-600:])
                message = json.loads(line)
                if message.get('type') == 'ready':
                    if message.get('worker_sha256') != sha(WORKER.read_bytes()) or message.get('isolation') != 'network-none':
                        raise RenderUnavailable('The renderer image is stale or not isolated; rebuild outreach-render:1.')
                    ready = True
                elif message.get('type') == 'fatal':
                    raise ValueError('render_failed: ' + str(message.get('error'))[:600])
                elif message.get('type') == 'result' and ready:
                    renders = message.get('renders')
                    if not isinstance(renders, list) or len(renders) != len(jobs):
                        raise ValueError('render_failed: incomplete renderer answer.')
                    return renders
                else:
                    raise RenderUnavailable('The renderer did not prove its isolation before answering.')
            raise ValueError('render_timeout: the isolated renderer did not finish in time.')
        finally:
            if proc:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=10)
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    stream.close()
            try:
                cr.docker_output('rm', '-f', name)
            except cr.RuntimeUnavailable:
                pass


_STATUS = {}
SMOKE_HTML = ('<!doctype html><html lang="en"><head><meta charset="utf-8"><style>body{margin:0;font-family:Inter,'
              'sans-serif;color:#1f2933;background:#fff}.card{margin:24px;padding:24px;border:1px solid #cbd2d9;'
              'border-radius:12px}h1{font-size:28px;margin:0 0 8px}p{font-size:16px;margin:0}</style></head><body>'
              '<div class="card"><h1>Renderer smoke check</h1><p>Synthetic page; no business data.</p></div>'
              '</body></html>')


def smoke_check(renderer=None, timeout=240):
    """The readiness states plus one real render of a synthetic page through the same path the dashboard uses
    (DockerRenderer.render inside the isolated container). Distinguishes the engine (docker_missing,
    docker_not_running), the image (image_missing, image_outdated), a renderer that does not start
    (renderer_failed) and a render that fails or times out (render_failed). Never raises."""
    renderer = renderer or DockerRenderer()
    state = renderer.status(probe=True)
    if not state['available']:
        return {**state, 'smoke': None}
    started = time.monotonic()
    try:
        pages = {view: finish(SMOKE_HTML, view)[0] for view in ('desktop', 'mobile')}
        views = render_views(renderer, pages, {})
        smoke = {'ok': True, 'seconds': round(time.monotonic() - started, 1),
                 'views': {v: {'png_bytes': len(r['png']), 'size': png_size(r['png']), 'blocked': r['blocked']}
                           for v, r in views.items()}}
        if any(r['blocked'] for r in views.values()) or any(len(r['png']) < 100 for r in views.values()):
            return {**state, 'available': False, 'state': 'render_failed', 'smoke': smoke,
                    'reason': 'The isolated renderer answered, but the synthetic page did not render completely.',
                    'action': 'Rebuild the renderer image (SETUP_AND_USAGE.md, "Mockup renderer").'}
        return {**state, 'smoke': smoke}
    except RenderUnavailable as exc:
        return {**state, 'available': False, 'state': 'docker_not_running', 'smoke': None,
                'reason': 'Docker became unreachable during the render: ' + str(exc)[:400],
                'action': 'Check Docker Desktop; the application retries by itself.'}
    except ValueError as exc:
        return {**state, 'available': False, 'state': 'render_failed', 'smoke': None,
                'reason': 'The isolated renderer failed on a synthetic page: ' + str(exc)[:400],
                'action': 'Rebuild the renderer image (SETUP_AND_USAGE.md, "Mockup renderer").'}


def renderer_status(renderer=None, max_age=60):
    """Cached readiness including the identity probe (the dashboard polls); never raises."""
    renderer = renderer or DockerRenderer()
    key = getattr(renderer, 'image', type(renderer).__name__)
    cached = _STATUS.get(key)
    if cached and time.monotonic() - cached[0] < max_age:
        return cached[1]
    try:
        value = renderer.status(probe=True)
    except TypeError:  # test doubles without a probe
        value = renderer.status()
    _STATUS[key] = (time.monotonic(), value)
    return value


# ---------------------------------------------------------------- render + measure
def _files_payload(files):
    return {path: {'type': kind, 'b64': base64.b64encode(data).decode('ascii')} for path, (kind, data) in files.items()}


def render_views(renderer, pages, assets):
    """pages: {view: sanitised html}; assets: {'/assets/x.png': png bytes}. Returns {view: {'png', 'png_1x',
    'full_png', 'metrics', 'blocked', 'served'}}."""
    files = {**font_files(), **{p: ('image/png', data) for p, data in assets.items()}}
    jobs = []
    for view, html in pages.items():
        spec = VIEWS[view]
        jobs.append({'name': view, 'html': html, 'width': spec['width'], 'height': spec['height'], 'dsf': spec['dsf'],
                     'metrics': True, 'full_page': True})
        jobs.append({'name': view + '-1x', 'html': html, 'width': spec['width'], 'height': spec['height'], 'dsf': 1})
    results = {r['name']: r for r in renderer.render(jobs, files)}
    out = {}
    for view in pages:
        main, one = results[view], results[view + '-1x']
        out[view] = {'png': base64.b64decode(main['png']), 'png_1x': base64.b64decode(one['png']),
                     'full_png': base64.b64decode(main['full_png']) if main.get('full_png') else None,
                     'metrics': main.get('metrics') or {}, 'blocked': main.get('blocked', []),
                     'served': main.get('served', [])}
    return out


def _norm(text):
    return re.sub(r'\s+', ' ', (text or '').replace('−', '-')).strip()


def _spans(rects):
    merged = []
    for a, b in sorted([r[1], r[3]] for r in rects):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


def layout_check(view, metrics, blocked, required_images=()):
    """(problems, warnings, facts) from the rendered DOM of one view. Problems are technical blockers (lost or
    unreadable content, overflow, broken assets, blocked references); warnings inform; facts['visual'] holds the
    spacing measurements (empty bands, unused screen, empty panel areas, spread columns): visual notes the operator
    reviews and acknowledges before selecting, never blockers.

    Empty space is measured on what is actually visible (text, controls, pictures and icons; never wrappers or
    backgrounds). A container may crop only pictures (a deliberate frame) or an unexplained gap of at most
    BASELINE_GAP px with no element cut off; any text, amount or control it cuts off is a problem, whatever the amount.
    facts['fixes'] lists layout-only corrections the automatic finishing pass may apply (no model request)."""
    problems, warnings, facts = [], [], {'fixes': []}
    spec = VIEWS[view]
    w, h = spec['width'], spec['height']
    safe_top, safe_bottom = PHONE_SAFE if view == 'mobile' else (0, 0)
    usable = h - safe_top - safe_bottom
    texts = metrics.get('texts', [])
    visible_texts = [t for t in texts if t.get('visible', True)]
    if metrics.get('compatMode') == 'BackCompat':
        problems.append(f'{view}: the page renders in quirks mode (start with <!doctype html>)')
    if metrics.get('scrollWidth', 0) > w + 1:
        problems.append(f'{view}: content is {metrics["scrollWidth"]} px wide in a {w} px screen (horizontal overflow)')
    if metrics.get('scrollHeight', 0) > h + 1:
        problems.append(f'{view}: content is {metrics["scrollHeight"]} px tall in a {h} px screen; everything must fit '
                        'without scrolling')
    for sc in metrics.get('scrollers', []):
        if not sc.get('hides'):
            continue
        hidden = max(sc['scroll'][0] - sc['client'][0], sc['scroll'][1] - sc['client'][1])
        cut = sc.get('overflowing') or []
        where = f'the {sc["tag"]}.{sc["cls"]} container (overflow {sc["overflow"]})'
        if any(d.get('text') or d['tag'] in ACTION_TAGS for d in cut):
            problems.append(f'{view}: {where} cuts off text or a control '
                            f'({sc["scroll"][0]}x{sc["scroll"][1]} content in {sc["client"][0]}x{sc["client"][1]})')
        elif cut and all(d['tag'] in MEDIA_TAGS for d in cut):
            warnings.append(f'{view}: {where} crops a picture by up to {max(d["by"] for d in cut)} px (a frame; no '
                            'text or control affected)')
        elif not cut and hidden <= BASELINE_GAP:
            warnings.append(f'{view}: {where} hides a {hidden} px gap with no element cut off (typically the baseline '
                            'space under an inline picture)')
            if sc.get('selector'):
                facts['fixes'].append({'kind': 'baseline', 'selector': sc['selector'], 'px': hidden})
        else:
            problems.append(f'{view}: {where} hides part of its content ({sc["scroll"][0]}x{sc["scroll"][1]} in '
                            f'{sc["client"][0]}x{sc["client"][1]})')
    for item in metrics.get('hiddenByAncestor', [])[:6]:
        problems.append(f'{view}: the text "{item["txt"]}" is cut off by its container ({item["by"]})')
    for item in metrics.get('outside', [])[:6]:
        problems.append(f'{view}: the text "{item["txt"]}" is outside the screen at {item["rect"]}')
    small = [t for t in texts if t['fontSize'] < MIN_TEXT]
    for t in small[:6]:
        problems.append(f'{view}: "{t["txt"][:40]}" is {t["fontSize"]:g} px; the minimum is {MIN_TEXT} px')
    for t in small:
        if t.get('selector'):
            facts['fixes'].append({'kind': 'min-text', 'selector': t['selector'], 'px': MIN_TEXT})
    for b in metrics.get('buttons', []):
        l_, t_, r_, b_ = b['rect']
        if b['tag'] == 'button' and b['txt'] and b['fontSize'] < MIN_ACTION[view]:
            problems.append(f'{view}: the action "{b["txt"][:40]}" is {b["fontSize"]:g} px; use at least 16 px')
            if b.get('selector'):
                facts['fixes'].append({'kind': 'min-action', 'selector': b['selector'], 'px': 16})
        if t_ < safe_top or b_ > h - safe_bottom or l_ < -1 or r_ > w + 1:
            problems.append(f'{view}: the control "{b["txt"][:40]}" at {b["rect"]} is outside the usable screen area')
        elif b.get('visible') is False:
            problems.append(f'{view}: the control "{b["txt"][:40]}" is cut off by its container')
    if view == 'mobile' and texts:
        top = min(t['rect'][1] for t in texts)
        bottom = max(t['rect'][3] for t in texts)
        if top < safe_top:
            problems.append(f'mobile: text starts at y={top}, inside the top {safe_top} px reserved for the phone camera')
        if bottom > h - safe_bottom:
            problems.append(f'mobile: text reaches y={bottom}, inside the bottom {safe_bottom} px reserved for the home '
                            'indicator')
    for item in metrics.get('fonts', []):
        if item.endswith(' error'):
            problems.append(f'{view}: the font {item.rsplit(" ", 1)[0]} failed to load')
    for stack in metrics.get('families', []):
        first = stack.split(',')[0].strip().strip('"\'')
        if first and first not in FAMILIES and first.lower() not in GENERIC_FAMILIES:
            warnings.append(f'{view}: the font "{first}" is not available; the browser used a fallback')
    if blocked:
        problems.append(f'{view}: {len(blocked)} reference(s) to unavailable files or external addresses were blocked '
                        f'(for example {blocked[0][:80]})')
    facts['images'] = []
    for i in metrics.get('images', []):
        bw, bh = i['rect'][2] - i['rect'][0], i['rect'][3] - i['rect'][1]
        facts['images'].append({'src': i['src'], 'box': [bw, bh], 'fit': i['objectFit'], 'loaded': i['loaded'],
                                'visible': i.get('visible', True)})
        if not i['loaded']:
            problems.append(f'{view}: the image {i["src"]} did not load')
        nat = i['natural'][0] / i['natural'][1] if i['natural'][1] else 0
        if bh and nat and i['objectFit'] in ('fill', '') and abs((bw / bh) / nat - 1) > 0.03:
            problems.append(f'{view}: the image {i["src"]} is distorted ({bw}x{bh} box for a {nat:.2f} picture; use '
                            'object-fit: cover or height: auto)')
    for src in required_images:
        if not any(i['src'] == src for i in metrics.get('images', [])):
            warnings.append(f'{view}: the supplied picture {src} is not used')
    # Empty space, measured on visible content only. Spacing is a layout preference, not lost functionality: these
    # measurements are VISUAL NOTES for the operator's review (facts['visual']), never blockers. Content pushed out of
    # sight is caught above (scrolling, clipping, off-screen text and controls) and does block.
    visual = facts['visual'] = []
    rects = [t['rect'] for t in visible_texts] + [b['rect'] for b in metrics.get('buttons', []) if b.get('visible', True)]
    rects += metrics.get('blocks', []) if 'blocks' in metrics else [i['rect'] for i in metrics.get('images', [])]
    rects = [r for r in rects if r[3] > safe_top and r[1] < h - safe_bottom]
    merged = _spans(rects)
    band_limit = max(BAND_MIN, round(BAND_SHARE * usable))
    for a, b in ((merged[k][1], merged[k + 1][0]) for k in range(len(merged) - 1)):
        if b - a >= band_limit:
            visual.append(f'{view}: a large empty band of {b - a} px across the screen (y {a}-{b}; guide: under '
                          f'{band_limit} px); check that the sections still read as one screen')
        elif b - a > 90:
            visual.append(f'{view}: an empty band of {b - a} px across the screen (y {a}-{b})')
    bottom = merged[-1][1] if merged else 0
    unused = h - safe_bottom - bottom if merged else usable
    trailing_limit = round(TRAILING_SHARE[view] * usable)
    if unused >= trailing_limit:
        visual.append(f'{view}: visible content ends at y={bottom}; {unused} px of the screen below it is empty '
                      f'(guide: under {trailing_limit} px)')
    elif unused > 100:
        visual.append(f'{view}: visible content ends at y={bottom}; {unused} px of the screen is unused')
    # Cards and sidebars: an empty area inside a boxed panel. A sidebar with unused space is normal; a card left a
    # third empty, or a button separated from its content, is a composition weakness for the operator to judge.
    facts['panels'] = []
    for panel in metrics.get('panels', []):
        l_, t_, r_, b_ = panel['rect']
        height = b_ - t_
        if t_ >= h - safe_bottom or b_ <= safe_top:
            continue
        where = (f'the boxed panel at x {l_}-{r_}, y {t_}-{b_}' + (' (below its last content)' if panel.get('trailing')
                                                                   else ' (between its sections)'))
        facts['panels'].append({'rect': panel['rect'], 'void': panel['void'], 'at': panel['at']})
        if panel['void'] >= max(PANEL_VOID_MIN, round(PANEL_VOID_SHARE * height)):
            visual.append(f'{view}: {where} is empty for {panel["void"]} px of its {height} px height (y '
                          f'{panel["at"][0]}-{panel["at"][1]}); normal for a sidebar, a stretched card or a detached '
                          'button when it holds a card\'s content apart')
        elif panel['void'] >= max(96, round(0.2 * height)):
            visual.append(f'{view}: {where} has an empty area of {panel["void"]} px')
    # Body text: the minimum alone lets a design shrink everything to 12-13 px. Most of the visible text (by
    # characters) must reach the core size, so content is never made to fit by shrinking all of it.
    chars = [(len(t['txt']), t['fontSize']) for t in visible_texts if t['txt'].strip()]
    total = sum(n for n, _ in chars)
    small_share = sum(n for n, size in chars if size < CORE_TEXT[view]) / total if total else 0
    facts['text_below_core_share'] = round(small_share, 2)
    if total >= 120 and small_share > CORE_SHARE:
        problems.append(f'{view}: {round(small_share * 100)}% of the visible text is below {CORE_TEXT[view]} px; '
                        f'core information needs at least {CORE_TEXT[view]} px (labels may be smaller)')
    # Two separate texts on one line with no space between them read as one word ("Total$4,400.00"): a collision.
    # Element boxes match the visible text only on a single line (a wrapped block fills the available width).
    line = sorted((t for t in visible_texts if t['txt'].strip()
                   and t['rect'][3] - t['rect'][1] < 1.8 * max(t.get('fontSize') or 16, 1)),
                  key=lambda t: (t['rect'][1], t['rect'][0]))
    for i, a in enumerate(line):
        for b in line[i + 1:]:
            if b['rect'][1] >= a['rect'][3]:
                break
            (al, at, ar, ab), (bl, bt, br, bb) = a['rect'], b['rect']
            overlap = min(ab, bb) - max(at, bt)
            if overlap < 0.6 * min(ab - at, bb - bt):
                continue
            left, right = (a, b) if al <= bl else (b, a)
            gap = right['rect'][0] - left['rect'][2]
            if 0 <= gap < TOUCH_GAP:
                problems.append(f'{view}: the texts "{left["txt"][:30]}" and "{right["txt"][:30]}" touch on one line '
                                f'({gap} px apart): they read as one word; give them space or separate lines')
                break
    for sp in metrics.get('spreaders', []):
        visual.append(f'{view}: a {sp["height"]} px tall column spreads its sections apart (largest gap {sp["gap"]} '
                      'px, space-between/around/evenly)')
        facts['fixes'].append({'kind': 'spread', 'selector': sp['selector'], 'px': sp['gap']})
    facts['content_top_bottom'] = [merged[0][0], bottom] if merged else None
    facts['band_limit_px'], facts['trailing_limit_px'] = band_limit, trailing_limit
    facts['smallest_text_px'] = min((t['fontSize'] for t in texts), default=None)
    facts['smallest_action_px'] = min((b['fontSize'] for b in metrics.get('buttons', []) if b['tag'] == 'button'),
                                      default=None)
    facts['hidden_texts'] = len(texts) - len(visible_texts)
    return problems, warnings, facts


SELECTOR = re.compile(r'(?:html|body|body(?: > :nth-child\(\d{1,4}\)){1,60})')


def layout_rules(fixes):
    """CSS for the layout-only finishing pass: (css, [description]). Selectors come from the measured DOM and are
    validated structural paths (body > :nth-child(n) ...), never text from the design."""
    css, notes, seen = [], [], set()
    for fix in fixes:
        sel = fix.get('selector', '')
        if not SELECTOR.fullmatch(sel) or (fix['kind'], sel) in seen:
            continue
        seen.add((fix['kind'], sel))
        if fix['kind'] == 'baseline':
            css.append(f'{sel} img,{sel} svg{{vertical-align:bottom!important}}')
            notes.append(f'baseline: pictures inside {sel} aligned to the bottom of their line ({fix["px"]} px gap)')
        elif fix['kind'] == 'spread':
            css.append(f'{sel}{{justify-content:flex-start!important;align-content:start!important}}')
            notes.append(f'spacing: {sel} packs its sections instead of spreading them ({fix["px"]} px gap)')
        elif fix['kind'] in ('min-text', 'min-action'):
            css.append(f'{sel}{{font-size:{int(fix["px"])}px!important}}')
            notes.append(f'legibility: {sel} raised to the {"action" if fix["kind"] == "min-action" else "text"} '
                         f'minimum of {int(fix["px"])} px (text unchanged)')
    if sum(1 for f in fixes if f.get('kind') in ('min-text', 'min-action')) > 24:
        # Many undersized items mean the design is small throughout: that needs a design change, not a patch.
        keep = [i for i, n in enumerate(notes) if not n.startswith('legibility:')]
        css, notes = [css[i] for i in keep], [notes[i] for i in keep]
    return ''.join(css), notes


STRETCH_SELECTOR = re.compile(r'[\w\s.#:>+~,*()\[\]=\-"\'^$|]{1,300}')
MIN_HEIGHT_SHARE = 0.25   # an inner min-height above this share of the screen is "oversized"
MAX_FIT_ZOOM = 1.3        # the fit pass scales a sparse desktop design up by at most this much
TOUCH_GAP = 3             # px: separate texts on one line closer than this collide


def empty_px(notes):
    """Total empty space the visual notes measure (bands, space below the content, empty panel areas), in px."""
    total = 0
    for note in notes:
        found = re.search(r'band of (\d+) px|(\d+) px of the screen|empty for (\d+) px|empty area of (\d+) px', note)
        if found:
            total += int(next(g for g in found.groups() if g))
    return total


def _rules(css):
    """Top-level (selector, declarations) pairs of a stylesheet; @-blocks (media, keyframes, font-face) are skipped."""
    out, depth, start, i = [], 0, 0, 0
    text = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
    while i < len(text):
        c = text[i]
        if c == '{':
            if depth == 0:
                head, body_start = text[start:i].strip(), i + 1
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                if not head.startswith('@'):
                    out.append((head, text[body_start:i]))
                start = i + 1
            depth = max(depth, 0)
        i += 1
    return out


def unstretch_rules(html, view):
    """(css, notes) that remove stretching the design does not need, from its own stylesheet: fixed heights or
    minimum heights equal to the screen become automatic; inner minimum heights above MIN_HEIGHT_SHARE of the screen are
    dropped; a flex-grow that stretches a section is set to 0 (the following content then follows the content
    instead of the bottom edge); a fixed width equal to the screen becomes fluid. Selectors are the design's own
    (validated characters only); no coordinates, no new content."""
    w, h = VIEWS[view]['width'], VIEWS[view]['height']
    css = ''.join(re.findall(r'<style[^>]*>(.*?)</style>', html, flags=re.S | re.I))
    out, notes = [], []
    for selector, body in _rules(css):
        if not STRETCH_SELECTOR.fullmatch(selector) or '<' in selector:
            continue
        decls = {k.strip().lower(): v.strip().lower() for k, _, v in
                 (d.partition(':') for d in body.split(';') if ':' in d)}
        fix = []
        for prop in ('height', 'min-height'):
            value = re.sub(r'\s*!important$', '', decls.get(prop, ''))
            px = re.fullmatch(r'(\d+(?:\.\d+)?)px', value)
            if value in ('100vh', '100dvh', '100svh') or (px and abs(float(px.group(1)) - h) <= 2):
                fix.append(f'{prop}:auto!important')
            elif prop == 'min-height' and px and float(px.group(1)) > MIN_HEIGHT_SHARE * h \
                    and not re.search(r'\b(html|body)\b', selector):
                fix.append('min-height:0!important')
        grow = re.match(r'(\d+(?:\.\d+)?)', decls.get('flex-grow', decls.get('flex', '')))
        if grow and float(grow.group(1)) > 0 and decls.get('flex', '') not in ('none', ''):
            fix.append('flex-grow:0!important')
        elif grow and float(grow.group(1)) > 0 and 'flex-grow' in decls:
            fix.append('flex-grow:0!important')
        width = re.fullmatch(r'(\d+(?:\.\d+)?)px', re.sub(r'\s*!important$', '', decls.get('width', '')))
        if width and abs(float(width.group(1)) - w) <= 2:
            fix.append('width:auto!important;max-width:100%!important')
        if fix:
            out.append(f'{selector}{{{";".join(fix)}}}')
            notes.append(f'spacing: {selector.strip()[:60]} no longer stretched ({", ".join(f.split(":")[0] for f in fix)})')
    return ''.join(out), notes


def fit_zoom(view, facts):
    """The proportional scale (CSS zoom on the page) that lets a sparse desktop design use the screen, or None: content
    measured top to bottom, at most MAX_FIT_ZOOM, only when it would gain at least 8%. The phone keeps its own sizes."""
    if view != 'desktop' or not facts.get('content_top_bottom'):
        return None
    top, bottom = facts['content_top_bottom']
    h = VIEWS[view]['height']
    used = max(1, bottom)
    zoom = min(MAX_FIT_ZOOM, (h - 24) / used)
    return round(zoom, 2) if zoom >= 1.08 else None


def finish_layout(html, css):
    """Add the layout-only finishing rules as a separate, identifiable style element (the model's markup and the
    first finishing pass are kept unchanged)."""
    tag = f'<style id="render-finishing-layout">{css}</style>'
    return re.sub(r'</head>', tag + '</head>', html, count=1, flags=re.I) if re.search(r'</head>', html, re.I) \
        else html + tag


# ---------------------------------------------------------------- presentation
BACKDROP = ('background:radial-gradient(70% 60% at 50% 32%,#ffffff 0%,#f1f3f6 48%,#e1e5eb 100%)',
            'linear-gradient(180deg,rgba(255,255,255,0) 62%,rgba(20,30,50,.05) 82%,rgba(20,30,50,.09) 100%)')


def _base_css(backdrop):
    bg, overlay = backdrop
    return (f'html,body{{margin:0;overflow:hidden}}.scene{{position:relative;overflow:hidden;{bg}}}'
            f'.scene:before{{content:"";position:absolute;inset:0;pointer-events:none;background:{overlay}}}'
            '.glare{position:absolute;inset:0;pointer-events:none;background:linear-gradient(118deg,'
            'rgba(255,255,255,.07) 0%,rgba(255,255,255,0) 34%)}.screen img{display:block;width:100%;height:100%}')


def _phone(x, y, sw, sh, s):
    k = s / 0.86
    bz = round(14 * k)
    W, H = sw + 2 * bz, sh + 2 * bz
    iw, ih, itop = round(118 * k), round(32 * k), bz + round(11 * k)
    if (itop - bz + ih) / s > PHONE_SAFE[0] + 0.5:
        raise ValueError('phone frame camera island exceeds the declared safe area')
    css = (f'.phone{{position:absolute;left:{x}px;top:{y}px;width:{W}px;height:{H}px;border-radius:{round(60 * k)}px;'
           'background:#0e0f11;box-shadow:0 0 0 1.5px #5d6168,0 0 0 3px #c9ccd1,0 0 0 4.5px #868a91,0 0 0 5.5px #3e4146,'
           '-22px 34px 60px -20px rgba(15,22,38,.45),0 10px 22px -10px rgba(15,22,38,.35)}'
           f'.phone .screen{{position:absolute;left:{bz}px;top:{bz}px;width:{sw}px;height:{sh}px;'
           f'border-radius:{round(47 * k)}px;overflow:hidden;background:#fff}}'
           f'.phone .island{{position:absolute;left:50%;top:{itop}px;width:{iw}px;height:{ih}px;margin-left:-{iw / 2}px;'
           f'border-radius:{ih / 2}px;background:#040405;z-index:2}}'
           f'.phone .homebar{{position:absolute;left:50%;bottom:{bz + round(6 * k)}px;width:{round(134 * k)}px;'
           f'height:{max(3, round(4 * k))}px;margin-left:-{round(67 * k)}px;border-radius:3px;background:rgba(18,18,20,.55);'
           'z-index:2}.pbtn{position:absolute;width:4px;border-radius:2px;background:linear-gradient(90deg,#6f737a,#c4c7cc)}'
           f'.pshadow{{position:absolute;left:{x + 18}px;top:{y + H - 14}px;width:{W - 36}px;height:22px;border-radius:50%;'
           'background:rgba(15,22,38,.42);filter:blur(9px)}')
    q = H / 870
    html = ('<div class="pshadow"></div>'
            + ''.join(f'<div class="pbtn" style="left:{x - 5}px;top:{y + round(t * q)}px;height:{round(hh * q)}px"></div>'
                      for t, hh in ((170, 34), (228, 64), (304, 64)))
            + f'<div class="pbtn" style="left:{x + W + 1}px;top:{y + round(250 * q)}px;height:{round(100 * q)}px"></div>'
            '<div class="phone"><div class="screen"><img src="/shots/mobile.png" alt=""><div class="glare"></div></div>'
            '<div class="island"></div><div class="homebar"></div></div>')
    return css, html, (W, H)


def showcase_html(backdrop=BACKDROP):
    """Desktop in a laptop and mobile in a phone, 1920 x 1080 CSS; the phone overlaps only the laptop bezel."""
    dw, dh = VIEWS['desktop']['width'], VIEWS['desktop']['height']
    mw, mh = VIEWS['mobile']['width'], VIEWS['mobile']['height']
    CW, CH = 1920, 1080
    s = 1180 / dw
    SW, SH = round(dw * s), round(dh * s)
    bzs, bzt, bzb = 16, 24, 22
    LW, LH = SW + 2 * bzs, SH + bzt + bzb
    BW, BH = LW + 160, 24
    sm = 0.86
    PSW, PSH = round(mw * sm), round(mh * sm)
    pbz = round(14 * sm / 0.86)
    PW, PH = PSW + 2 * pbz, PSH + 2 * pbz
    overlap = 14
    lx, ly = round((CW - ((LW + 80) + (PW - overlap) + 80)) / 2) + 80, 92
    px, py = lx + LW - overlap, ly + LH + BH + 34 - PH
    if px < lx + bzs + SW:
        raise ValueError('the phone would cover the laptop screen')
    pcss, phtml, _ = _phone(px, py, PSW, PSH, sm)
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><style>{_base_css(backdrop)}'
            f'html,body,.scene{{width:{CW}px;height:{CH}px}}'
            f'.lid{{position:absolute;left:{lx}px;top:{ly}px;width:{LW}px;height:{LH}px;border-radius:24px 24px 6px 6px;'
            'background:linear-gradient(180deg,#141518,#0b0c0e);box-shadow:0 0 0 1.5px #8e939b,0 0 0 3px #dfe2e6,'
            '0 0 0 4px #a5a9b0,0 36px 70px -28px rgba(15,22,38,.45)}'
            '.lid .cam{position:absolute;left:50%;top:9px;width:7px;height:7px;margin-left:-3.5px;border-radius:50%;'
            'background:radial-gradient(circle at 40% 40%,#3b4352,#08090b 70%)}'
            f'.lid .screen{{position:absolute;left:{bzs}px;top:{bzt}px;width:{SW}px;height:{SH}px;overflow:hidden;'
            'border-radius:3px;background:#fff}'
            f'.hinge{{position:absolute;left:{lx + 30}px;top:{ly + LH}px;width:{LW - 60}px;height:6px;'
            'background:linear-gradient(180deg,#2b2d31,#60646b)}'
            f'.base{{position:absolute;left:{lx - 80}px;top:{ly + LH + 4}px;width:{BW}px;height:{BH}px;'
            f'border-radius:2px 2px {BH}px {BH}px / 2px 2px 16px 16px;'
            'background:linear-gradient(180deg,#f4f5f7 0%,#dcdfe3 30%,#bfc3c9 70%,#90949b 100%);'
            'box-shadow:inset 0 1px 0 rgba(255,255,255,.9),inset 0 -2px 3px rgba(0,0,0,.18)}'
            '.base .notch{position:absolute;left:50%;top:0;width:200px;height:8px;margin-left:-100px;'
            'border-radius:0 0 10px 10px;background:linear-gradient(180deg,#a3a7ae,#cfd2d6)}'
            f'.lshadow{{position:absolute;left:{lx - 60}px;top:{ly + LH + BH - 4}px;width:{BW - 40}px;height:16px;'
            'border-radius:50%;background:rgba(15,22,38,.55);filter:blur(7px)}'
            f'.lshadow2{{position:absolute;left:{lx - 120}px;top:{ly + LH + BH - 10}px;width:{BW + 80}px;height:46px;'
            'border-radius:50%;background:rgba(15,22,38,.18);filter:blur(22px)}'
            f'{pcss}</style></head><body><div class="scene"><div class="lshadow2"></div><div class="lshadow"></div>'
            '<div class="lid"><div class="cam"></div><div class="screen"><img src="/shots/desktop.png" alt="">'
            '<div class="glare"></div></div></div><div class="hinge"></div><div class="base"><div class="notch"></div>'
            f'</div>{phtml}</div></body></html>'), (CW, CH)


def detail_html(backdrop=BACKDROP, margin=22):
    """The phone alone at 1:1 CSS scale, tightly framed: the readable view of the essential content."""
    mw, mh = VIEWS['mobile']['width'], VIEWS['mobile']['height']
    bz = round(14 / 0.86)
    W, H = mw + 2 * bz, mh + 2 * bz
    CW, CH = W + 2 * margin + 12, H + 2 * margin + 18
    pcss, phtml, _ = _phone(margin + 6, margin + 4, mw, mh, 1.0)
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><style>{_base_css(backdrop)}'
            f'html,body,.scene{{width:{CW}px;height:{CH}px}}{pcss}</style></head><body><div class="scene">{phtml}</div>'
            '</body></html>'), (CW, CH)


def plain_html(width, height, crop=None):
    """The mobile screen alone at its own proportions; crop (CSS px) keeps only the top of it (never scaled)."""
    shown = crop or height
    return (f'<!doctype html><html><head><meta charset="utf-8"><style>html,body{{margin:0;width:{width}px;'
            f'height:{shown}px;overflow:hidden;background:#fff}}img{{display:block;width:{width}px;height:{height}px}}'
            '</style></head><body><img src="/shots/mobile.png" alt=""></body></html>')


def png_rows(data):
    """Decoded rows (bytes, one per pixel row) and channel count of a trusted 8-bit RGB/RGBA PNG from our own
    renderer (validated by raster.png_dimensions first)."""
    from app import raster
    width, height = raster.png_dimensions(data, **raster.PREVIEW_LIMITS)
    channels = 4 if data[25] == 6 else 3
    position, compressed = 8, bytearray()
    while position < len(data):
        size, kind = struct.unpack('>I4s', data[position:position + 8])
        if kind == b'IDAT':
            compressed += data[position + 8:position + 8 + size]
        position += size + 12
    raw, stride, rows, previous = zlib.decompress(bytes(compressed)), width * channels, [], bytes(width * channels)
    for y in range(height):
        kind, line = raw[y * (stride + 1)], bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        if kind == 1:
            for i in range(channels, stride):
                line[i] = (line[i] + line[i - channels]) & 255
        elif kind == 2:
            line = bytearray((a + b) & 255 for a, b in zip(line, previous))
        elif kind == 3:
            for i in range(stride):
                line[i] = (line[i] + ((line[i - channels] if i >= channels else 0) + previous[i]) // 2) & 255
        elif kind == 4:
            for i in range(stride):
                a = line[i - channels] if i >= channels else 0
                b, c = previous[i], previous[i - channels] if i >= channels else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        previous = bytes(line)
        rows.append(previous)
    return rows, channels


MOBILE_TRIM_MARGIN = 32   # CSS px kept below the last painted row of the standalone mobile picture
MOBILE_TRIM_MIN = 48      # trims smaller than this are not worth changing the picture's proportions


def blank_bottom(png, tolerance=4):
    """The height (in the PNG's pixels) of the plain band at the bottom of a screen picture: rows identical to the
    bottom row, which itself must be ONE colour across the whole width (a plain page background, not a card, sidebar
    or gradient running off the screen). 0 when the bottom is not plain."""
    rows, channels = png_rows(png)
    last = rows[-1]
    first = last[:channels]
    if any(abs(last[i] - first[i % channels]) > tolerance for i in range(len(last))):
        return 0
    blank = 0
    for row in reversed(rows):
        if row != last and any(abs(a - b) > tolerance for a, b in zip(row, last)):
            break
        blank += 1
    return 0 if blank == len(rows) else blank   # an entirely plain screen has nothing to frame


def showcase_bounds(margin=28):
    """(x0, y0, x1, y1) of the devices (with their shadows) inside the 1920 x 1080 showcase: the email crops the empty
    backdrop around them so the devices are as large as the slot allows."""
    dw, dh = VIEWS['desktop']['width'], VIEWS['desktop']['height']
    mw, mh = VIEWS['mobile']['width'], VIEWS['mobile']['height']
    s, sm = 1180 / dw, 0.86
    LW, LH = round(dw * s) + 32, round(dh * s) + 46
    PW, PH = round(mw * sm) + 2 * round(14 * sm / 0.86), round(mh * sm) + 2 * round(14 * sm / 0.86)
    lx, ly = round((1920 - ((LW + 80) + (PW - 14) + 80)) / 2) + 80, 92
    x0, x1 = lx - 120, lx + LW - 14 + PW + 8
    y0, y1 = min(ly, ly + LH + 24 + 34 - PH), ly + LH + 24 + 30
    return max(0, x0 - margin), max(0, y0 - margin), min(1920, x1 + margin), min(1080, y1 + margin)


# The readable crop of the desktop screen in the email: wide enough for context, narrow enough that core text stays
# legible in the 688 px slot (scale 688 / width, at least ~0.9).
FOCUS_WIDTH = (520, 760)
FOCUS_HEIGHT = (240, 440)


PANEL_FOCUS_MAX = 900   # a containing card up to this wide is shown whole (scale >= 0.74 in the 688 px slot)


def focus_crop(rects, view='desktop', anchor=None, panels=None, others=None):
    """The crop (x, y, w, h) of a screen around the given content rectangles (the brief's required items as
    measured on the render), or None. Never business-specific: it follows whatever the design placed there.
    Starting from the anchor (the main action) or the first item, the nearest items are added while they still fit
    a legible crop; the crop then uses the widest legible width for context."""
    rects = [r for r in rects if r and r[2] > r[0] and r[3] > r[1]]
    if anchor and anchor[2] > anchor[0] and anchor[3] > anchor[1]:
        rects = [anchor] + [r for r in rects if r != anchor]
    if not rects:
        return None
    W, H = VIEWS[view]['width'], VIEWS[view]['height']
    x0, y0, x1, y1 = rects[0]
    centre = lambda r: ((r[0] + r[2]) / 2, (r[1] + r[3]) / 2)
    ax, ay = centre(rects[0])
    for r in sorted(rects[1:], key=lambda r: (centre(r)[0] - ax) ** 2 + (centre(r)[1] - ay) ** 2):
        nx0, ny0, nx1, ny1 = min(x0, r[0]), min(y0, r[1]), max(x1, r[2]), max(y1, r[3])
        if nx1 - nx0 + 64 <= FOCUS_WIDTH[1] and ny1 - ny0 + 64 <= FOCUS_HEIGHT[1]:
            x0, y0, x1, y1 = nx0, ny0, nx1, ny1
    w = min(FOCUS_WIDTH[1], W)
    h = min(max(y1 - y0 + 96, FOCUS_HEIGHT[0]), FOCUS_HEIGHT[1])
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    # Never cut a row in half: when the items sit inside one boxed panel (card) that fits a legible width, the crop
    # spans that panel's full width.
    holders = [p['rect'] for p in panels or () if p['rect'][0] <= x0 and p['rect'][2] >= x1
               and p['rect'][1] <= y0 and p['rect'][3] >= y1 and p['rect'][2] - p['rect'][0] + 24 <= PANEL_FOCUS_MAX]
    if holders:
        px0, py0, px1, py1 = min(holders, key=lambda r: (r[2] - r[0]) * (r[3] - r[1]))
        w, cx = max(640, px1 - px0 + 24), (px0 + px1) / 2
        if py1 - py0 + 24 <= FOCUS_HEIGHT[1]:
            h, cy = py1 - py0 + 24, (py0 + py1) / 2
    x = min(max(0, round(cx - w / 2)), W - w)
    y = min(max(0, round(cy - h / 2)), H - h)
    # Never slice through a line of text or a control: move the top edge above anything it crosses and end the crop
    # above anything the bottom edge would cut (or below it when that keeps the crop within its maximum height).
    # Lines and controls only: a tall element (a card holding a stray text node) is not a line to keep whole.
    across = [r for r in others or () if r[2] > x and r[0] < x + w and r[3] - r[1] <= 120]
    for r in sorted(across, key=lambda r: r[1]):
        if r[1] < y < r[3]:
            h, y = h + (y - max(0, r[1] - 8)), max(0, r[1] - 8)
    for r in sorted(across, key=lambda r: r[1]):
        if r[1] < y + h < r[3]:
            if r[3] + 8 - y <= FOCUS_HEIGHT[1]:
                h = min(H - y, r[3] + 8 - y)
            else:
                h = max(1, r[1] - 8 - y)
    first = rects[0]  # the anchor (main action) or the first item always stays whole inside the crop
    if first[1] < y or first[3] > y + h:
        y = max(0, min(first[1] - 16, H - h)) if first[1] < y else max(0, min(first[3] + 16 - h, H - h))
    return [x, y, w, h]


def email_desktop_html(focus, slot=None):
    """The desktop email picture: the cropped device showcase, and below it (when a focus crop is known) the readable
    part of the desktop screen at about 1:1, framed like a zoomed screen. One picture, so the email format (a
    desktop and a mobile picture) is unchanged."""
    slot = slot or EMAIL_SLOTS['desktop']
    x0, y0, x1, y1 = showcase_bounds()
    k = slot / (x1 - x0)
    hero_h = round((y1 - y0) * k)
    parts = [f'<div class="hero" style="height:{hero_h}px"><img src="/shots/showcase.png" alt="" '
             f'style="width:{round(1920 * k, 2)}px;left:-{round(x0 * k, 2)}px;top:-{round(y0 * k, 2)}px"></div>']
    total = hero_h
    if focus:
        fx, fy, fw, fh = focus
        inner = slot - 24
        s = inner / fw
        dh = round(fh * s)
        parts.append(f'<div class="zoom" style="height:{dh}px"><img src="/shots/desktop.png" alt="" '
                     f'style="width:{round(VIEWS["desktop"]["width"] * s, 2)}px;left:-{round(fx * s, 2)}px;'
                     f'top:-{round(fy * s, 2)}px"></div>')
        total += 12 + dh + 2 + 14
    page = ('<!doctype html><html lang="en"><head><meta charset="utf-8"><style>html,body{margin:0;overflow:hidden;'
            f'background:#fff;width:{slot}px;height:{total}px}}.hero,.zoom{{position:relative;overflow:hidden}}'
            '.hero img,.zoom img{position:absolute;display:block;max-width:none}'
            '.zoom{margin:12px 12px 14px;border:1px solid #d7dbe1;border-radius:10px;'
            'box-shadow:0 10px 24px -14px rgba(15,22,38,.45)}'
            # Soft side edges: a crop narrower than its card reads as a magnified detail, not as cut-off text.
            '.zoom:before,.zoom:after{content:"";position:absolute;top:0;bottom:0;width:36px;z-index:1}'
            '.zoom:before{left:0;background:linear-gradient(90deg,#fff 15%,rgba(255,255,255,0))}'
            '.zoom:after{right:0;background:linear-gradient(270deg,#fff 15%,rgba(255,255,255,0))}'
            '</style></head><body>' + ''.join(parts) + '</body></html>')
    return page, (slot, total)


# Effective widths of the pictures inside the email (app/visual_email.py: 12 px + 16 px padding on each side, at most
# 720 px wide): what a reader actually sees in a 640 px window and on a 340 px phone screen.
def email_width(window):
    return min(720, window - 24) - 32


def email_preview_html(window):
    content = email_width(window)
    d, m = min(EMAIL_SLOTS['desktop'], content), min(EMAIL_SLOTS['mobile'], content)
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8"><style>html,body{margin:0;background:#fff}'
            f'body{{width:{window}px;font:16px/1.6 Arial,sans-serif;color:#183c35}}.c{{padding:16px 28px}}'
            'p{margin:20px 0 8px}img{display:block;height:auto;margin:0 auto}</style></head><body><div class="c">'
            f'<p>Desktop view</p><img src="/shots/email-desktop.png" alt="" style="width:{d}px">'
            f'<p>Mobile view</p><img src="/shots/email-mobile.png" alt="" style="width:{m}px"></div></body></html>')


PRESENTATION = 'email-pictures-v2'   # clean showcase + standalone mobile picture (bottom padding trimmed)


def presentation(renderer, desktop_png, mobile_png, backdrop=BACKDROP, focus=None):
    """Showcase, phone detail, email-slot exports and previews of both email pictures at their effective widths in a
    640 px and a 340 px email, all rendered in the isolated worker from the final screen pictures (trusted PNGs).

    The desktop email picture is the clean device showcase (desktop and mobile together). The mobile email picture is
    the mobile screen alone, at its own proportions, with only a plain blank band at the bottom trimmed (blank_bottom;
    MOBILE_TRIM_MARGIN kept). focus (a crop from focus_crop) adds the enlarged desktop strip under the showcase; it is
    off by default (a crop cannot reliably show a whole card). Returns {file name: png} plus 'meta' (a dict)."""
    from app import raster
    show, (sw, sh) = showcase_html(backdrop)
    detail, (dw, dh) = detail_html(backdrop)
    mw, mh = VIEWS['mobile']['width'], VIEWS['mobile']['height']
    files = {'/shots/desktop.png': ('image/png', desktop_png), '/shots/mobile.png': ('image/png', mobile_png)}
    slot_d, slot_m = EMAIL_SLOTS['desktop'], EMAIL_SLOTS['mobile']
    jobs = [{'name': 'showcase', 'html': show, 'width': sw, 'height': sh, 'dsf': 1.25},
            {'name': 'detail-mobile', 'html': detail, 'width': dw, 'height': dh, 'dsf': 2},
            {'name': 'preview-detail-340', 'html': detail, 'width': dw, 'height': dh, 'dsf': 340 / dw},
            {'name': 'mobile-probe', 'html': plain_html(mw, mh), 'width': mw, 'height': mh, 'dsf': 1}]
    rendered = {r['name']: base64.b64decode(r['png']) for r in renderer.render(jobs, files)}
    out = {k: rendered[k] for k in ('showcase', 'detail-mobile', 'preview-detail-340')}
    blank = round(blank_bottom(rendered['mobile-probe']) * mh / png_size(rendered['mobile-probe'])[1])
    trim = blank - MOBILE_TRIM_MARGIN if blank - MOBILE_TRIM_MARGIN >= MOBILE_TRIM_MIN else 0
    crop = mh - trim
    plain = plain_html(mw, mh, crop)
    composite, (cw, ch) = email_desktop_html(focus)
    files2 = {'/shots/showcase.png': ('image/png', rendered['showcase']), '/shots/desktop.png': files['/shots/desktop.png'],
              '/shots/mobile.png': files['/shots/mobile.png']}
    jobs2 = [{'name': f'email-desktop-{int(density * 10)}', 'html': composite, 'width': cw, 'height': ch, 'dsf': density}
             for density in (2, 1.5, 1)]
    jobs2 += [{'name': f'email-mobile-{int(density * 10)}', 'html': plain, 'width': mw, 'height': crop,
               'dsf': slot_m * density / mw} for density in (2, 1.5, 1)]
    rendered.update({r['name']: base64.b64decode(r['png']) for r in renderer.render(jobs2, files2)})
    out['meta'] = {'version': PRESENTATION,
                   'desktop_email': 'device showcase (desktop and mobile)' + (' with an enlarged desktop strip'
                                                                             if focus else ''),
                   'mobile_email': {'screen_height': mh, 'shown_height': crop, 'blank_bottom_px': blank,
                                    'trimmed_px': trim, 'margin_kept_px': MOBILE_TRIM_MARGIN if trim else None}}
    for view in ('desktop', 'mobile'):
        for density in (2, 1.5, 1):
            png = rendered[f'email-{view}-{int(density * 10)}']
            if len(png) <= raster.MAX_EMBEDDED_BYTES:
                out[f'email-{view}'] = png
                break
        else:
            raise ValueError(f'render_failed: the {view} email picture exceeds the embedded-image limit at every density.')
    files3 = {'/shots/email-desktop.png': ('image/png', out['email-desktop']),
              '/shots/email-mobile.png': ('image/png', out['email-mobile'])}
    d_w, d_h = png_size(out['email-desktop'])
    m_w, m_h = png_size(out['email-mobile'])
    jobs3 = []
    for window in (640, 340):
        content = email_width(window)
        height = 16 + 2 * 46 + round(min(slot_d, content) * d_h / d_w) + round(min(slot_m, content) * m_h / m_w) + 24
        jobs3.append({'name': f'preview-email-{window}', 'html': email_preview_html(window), 'width': window,
                      'height': height, 'dsf': 1})
    out.update({r['name']: base64.b64decode(r['png']) for r in renderer.render(jobs3, files3)})
    return out


CAPTION = 'Illustrative demo data'


def svg_wrapper(png, slot_width, title):
    """An allowlisted SVG (app.raster.validate_svg) that carries one rendered PNG at the email slot width plus the
    small caption the existing review rules require on every mockup ("demo" in visible text), so approval, the
    composer and the raster pipeline use it unchanged."""
    from xml.sax.saxutils import escape
    from app import raster
    pw, ph = png_size(png)
    height = max(1, round(slot_width * ph / pw))
    band = 22
    total = height + band
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{slot_width}" height="{total}" '
           f'viewBox="0 0 {slot_width} {total}" role="img"><title>{escape(title[:200])}</title>'
           f'<rect x="0" y="0" width="{slot_width}" height="{total}" fill="#ffffff"/>'
           f'<image x="0" y="0" width="{slot_width}" height="{height}" preserveAspectRatio="xMidYMid slice" '
           f'href="{raster.IMAGE_PREFIX}{base64.b64encode(png).decode("ascii")}"/>'
           f'<text x="4" y="{height + 15}" font-family="Arial, sans-serif" font-size="11" fill="#6b7280">{CAPTION}</text>'
           '</svg>')
    raster.validate_svg(svg.encode('utf-8'))
    return svg
