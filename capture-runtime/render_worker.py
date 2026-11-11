"""Isolated renderer for generated mockup HTML (runs inside the network-less render container).

Protocol (JSON lines): the host writes ONE line {"files": {...shared...}, "jobs": [...]}; the worker answers {"type": "ready", ...} after
proving it has no network, then {"type": "result", "renders": [...]} or {"type": "fatal", "error": ...}.

A job is {"name", "html", "width", "height", "dsf", "files": {"/path": {"type", "b64"}}, "metrics", "full_page",
"transparent"}. The page and its listed files are served from memory at http://render.invalid/ to a Chromium context
with JavaScript disabled and a strict Content-Security-Policy; every other request (other origins, other paths,
websockets, downloads) is aborted and reported. The container has no network, a read-only file system, no
credentials and no access to host files: the untrusted markup can reach nothing but what the host listed.
"""
import asyncio
import base64
import hashlib
import json
from pathlib import Path
import socket
import sys

MAX_LINE = 64 * 1024 * 1024
MAX_JOBS = 16
MAX_HTML = 800_000
MAX_FILES_BYTES = 40_000_000
MAX_SIDE = 4000
ORIGIN = 'http://render.invalid'
CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src http://render.invalid data:; "
       "font-src http://render.invalid; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
TYPES = {'image/png', 'image/jpeg', 'image/svg+xml', 'font/woff2', 'text/css'}

METRICS = r"""() => {
  const vw = innerWidth, vh = innerHeight, de = document.documentElement;
  const out = {vw, vh, compatMode: document.compatMode,
    scrollWidth: Math.max(de.scrollWidth, document.body ? document.body.scrollWidth : 0),
    scrollHeight: Math.max(de.scrollHeight, document.body ? document.body.scrollHeight : 0),
    texts: [], outside: [], scrollers: [], hiddenByAncestor: [], buttons: [], images: [], spreaders: [], blocks: []};
  if (!document.body) return out;
  const rectOf = (r) => [r.left, r.top, r.right, r.bottom].map(Math.round);
  const shown = (el) => { const cs = getComputedStyle(el); return cs.display !== 'none' && cs.visibility !== 'hidden' && +cs.opacity !== 0; };
  const path = (el) => { const parts = []; for (let e = el; e && e !== document.body; e = e.parentElement) {
      parts.unshift(':nth-child(' + ([...e.parentElement.children].indexOf(e) + 1) + ')'); }
    return 'body > ' + parts.join(' > '); };
  // The first clipping ancestor that cuts this rectangle, or null.
  const clippedBy = (el, r) => { for (let a = el.parentElement; a && a !== de; a = a.parentElement) {
      const ac = getComputedStyle(a); if (ac.overflowX === 'visible' && ac.overflowY === 'visible') continue;
      const ar = a.getBoundingClientRect();
      if (r.top < ar.top - 1 || r.bottom > ar.bottom + 1 || r.left < ar.left - 1 || r.right > ar.right + 1)
        return a.tagName.toLowerCase() + '.' + String(a.className || '').slice(0, 40); }
    return null; };
  const inside = (r) => r.left >= -1 && r.top >= -1 && r.right <= vw + 1 && r.bottom <= vh + 1;
  for (const el of document.body.querySelectorAll('*')) {
    if (!shown(el)) continue;
    const own = [...el.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent.trim()).join(' ').trim();
    if (!own) continue;
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    const rect = rectOf(r), by = clippedBy(el, r), cs = getComputedStyle(el);
    const visible = !by && inside(r);
    if (out.texts.length < 1500) out.texts.push({txt: own.slice(0, 200), fontSize: parseFloat(cs.fontSize),
      weight: cs.fontWeight, family: cs.fontFamily.slice(0, 120), color: cs.color, rect, visible,
      ...(parseFloat(cs.fontSize) < 12 ? {selector: path(el)} : {})});
    if (!inside(r)) out.outside.push({txt: own.slice(0, 80), rect});
    if (by) out.hiddenByAncestor.push({txt: own.slice(0, 80), by});
  }
  for (const el of [de, document.body, ...document.body.querySelectorAll('*')]) {
    const cs = getComputedStyle(el);
    if (cs.overflowX === 'visible' && cs.overflowY === 'visible') continue;
    if (el.tagName === 'IMG' || el.tagName === 'svg' || el.tagName === 'SVG' || el.closest('svg')) continue;
    const hides = el.scrollHeight > el.clientHeight + 1 || el.scrollWidth > el.clientWidth + 1;
    const entry = {tag: el.tagName.toLowerCase(), cls: String(el.className || '').slice(0, 40), selector: el === de ? 'html' : el === document.body ? 'body' : path(el),
      overflow: cs.overflowX + '/' + cs.overflowY, hides,
      scroll: [el.scrollWidth, el.scrollHeight], client: [el.clientWidth, el.clientHeight], overflowing: []};
    if (hides) {
      const er = el.getBoundingClientRect();
      for (const d of el.querySelectorAll('*')) {
        if (!shown(d)) continue;
        const dr = d.getBoundingClientRect();
        if (dr.width === 0 || dr.height === 0) continue;
        if (dr.top < er.top - 1 || dr.bottom > er.bottom + 1 || dr.left < er.left - 1 || dr.right > er.right + 1) {
          const text = [...d.childNodes].some(n => n.nodeType === 3 && n.textContent.trim());
          if (entry.overflowing.length < 8) entry.overflowing.push({tag: d.tagName.toLowerCase(), text,
            by: Math.round(Math.max(er.top - dr.top, dr.bottom - er.bottom, er.left - dr.left, dr.right - er.right))});
        }
      }
    }
    out.scrollers.push(entry);
  }
  for (const b of document.querySelectorAll('button, [role=button], a')) {
    if (!shown(b)) continue;
    const r = b.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    out.buttons.push({txt: (b.innerText || '').trim().slice(0, 80), tag: b.tagName.toLowerCase(),
      fontSize: parseFloat(getComputedStyle(b).fontSize), rect: rectOf(r), visible: !clippedBy(b, r) && inside(r),
      selector: path(b)});
  }
  for (const i of document.images) {
    const r = i.getBoundingClientRect();
    out.images.push({src: i.getAttribute('src'), loaded: i.complete && i.naturalWidth > 0,
      natural: [i.naturalWidth, i.naturalHeight], rect: rectOf(r), objectFit: getComputedStyle(i).objectFit,
      visible: shown(i) && r.width > 0 && r.height > 0 && !clippedBy(i, r) && inside(r)});
  }
  // Meaningful visible content for empty-space measurement: text, controls, pictures and icons, never wrappers.
  for (const el of document.body.querySelectorAll('img, svg, button, input, select, textarea')) {
    if (!shown(el)) continue;
    const r = el.getBoundingClientRect();
    if (r.width > 4 && r.height > 4 && r.width * r.height < 0.8 * vw * vh) out.blocks.push(rectOf(r));
  }
  // Tall flex/grid columns that spread their children apart (justify/align-content space-*).
  for (const el of [document.body, ...document.body.querySelectorAll('*')]) {
    const cs = getComputedStyle(el);
    const grid = cs.display.includes('grid');
    const column = (cs.display.includes('flex') && cs.flexDirection.startsWith('column')) || grid;
    const spread = /space-(between|around|evenly)/.test(grid ? cs.alignContent : cs.justifyContent);
    if (!column || !spread) continue;
    const r = el.getBoundingClientRect();
    const kids = [...el.children].filter(shown).map(k => k.getBoundingClientRect()).filter(k => k.height > 0).sort((a, b) => a.top - b.top);
    if (r.height < 0.45 * vh || kids.length < 2) continue;
    let gap = 0; for (let k = 1; k < kids.length; k++) gap = Math.max(gap, kids[k].top - kids[k - 1].bottom);
    if (gap >= 48) out.spreaders.push({selector: el === document.body ? 'body' : path(el), height: Math.round(r.height), gap: Math.round(gap)});
  }
  // Boxed panels (cards, sidebars): visibly separated by a background, border or shadow. For each, the largest
  // vertical span inside its padding box with no visible content (text, controls, pictures, icons).
  const paint = (el) => { for (let e = el; e; e = e.parentElement) { const c = getComputedStyle(e).backgroundColor;
      if (c && c !== 'transparent' && !/rgba\(.*,\s*0\)$/.test(c)) return c; } return 'rgb(255, 255, 255)'; };
  const content = [...document.body.querySelectorAll('*')].filter(shown).filter(el => {
      if (el.matches('img, svg, button, input, select, textarea')) return true;
      return el.closest('svg') === null && [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim()); })
    .map(el => el.getBoundingClientRect()).filter(r => r.width > 0 && r.height > 0);
  out.panels = [];
  for (const el of document.body.querySelectorAll('*')) {
    if (out.panels.length >= 40 || !shown(el) || el.closest('svg')) continue;
    const r = el.getBoundingClientRect();
    if (r.height < 0.3 * vh || r.width < 0.15 * vw || r.width * r.height > 0.9 * vw * vh) continue;
    const cs = getComputedStyle(el);
    const boxed = (paint(el) !== paint(el.parentElement)) || parseFloat(cs.borderTopWidth) > 0 && cs.borderTopStyle !== 'none'
      || cs.boxShadow !== 'none';
    if (!boxed) continue;
    const top = r.top + parseFloat(cs.paddingTop) + parseFloat(cs.borderTopWidth);
    const bottom = r.bottom - parseFloat(cs.paddingBottom) - parseFloat(cs.borderBottomWidth);
    const spans = content.filter(c => c.top >= r.top - 1 && c.bottom <= r.bottom + 1 && c.left >= r.left - 1 && c.right <= r.right + 1)
      .map(c => [Math.max(c.top, top), Math.min(c.bottom, bottom)]).filter(s => s[1] > s[0]).sort((a, b) => a[0] - b[0]);
    if (!spans.length) continue;
    let largest = [0, 0, 0], reach = top;
    for (const [a, b] of spans) { if (a - reach > largest[0]) largest = [a - reach, reach, a]; reach = Math.max(reach, b); }
    if (bottom - reach > largest[0]) largest = [bottom - reach, reach, bottom];
    out.panels.push({selector: path(el), rect: rectOf(r), void: Math.round(largest[0]),
      at: [Math.round(largest[1]), Math.round(largest[2])], trailing: Math.round(largest[2]) === Math.round(bottom)});
  }
  out.fonts = [...document.fonts].map(f => f.family.replace(/["']/g, '') + ' ' + f.weight + ' ' + f.style + ' ' + f.status);
  out.families = [...new Set([...document.body.querySelectorAll('*')].map(e => getComputedStyle(e).fontFamily))].slice(0, 30);
  out.text = (document.body.innerText || '').slice(0, 40000);
  return out;
}"""


def send(value):
    sys.stdout.write(json.dumps(value, ensure_ascii=True) + '\n')
    sys.stdout.flush()


def isolated():
    if any(name != 'lo' for _, name in socket.if_nameindex()):
        raise ValueError('network_namespace_not_isolated')
    for address, port in [('169.254.169.254', 80), ('1.1.1.1', 443)]:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(.25)
            if sock.connect_ex((address, port)) == 0:
                raise ValueError('unexpected_direct_connection')
        finally:
            sock.close()


def _check_files(files):
    total = 0
    for path, item in (files or {}).items():
        if not isinstance(path, str) or not path.startswith('/') or '..' in path or item.get('type') not in TYPES:
            raise ValueError('invalid_file')
        total += len(item.get('b64', ''))
    return total


def validate(request):
    if set(request) - {'files', 'jobs', 'identity'}:
        raise ValueError('invalid_request')
    jobs = request.get('jobs')
    if request.get('identity') is True and jobs == []:
        return []  # readiness probe: prove isolation and identity, render nothing
    if not isinstance(jobs, list) or not 1 <= len(jobs) <= MAX_JOBS:
        raise ValueError('invalid_jobs')
    total = _check_files(request.get('files'))
    for job in jobs:
        if set(job) - {'name', 'html', 'width', 'height', 'dsf', 'files', 'metrics', 'full_page', 'transparent'}:
            raise ValueError('invalid_job_fields')
        if not isinstance(job.get('name'), str) or not job['name'].replace('-', '').replace('_', '').isalnum():
            raise ValueError('invalid_job_name')
        if not isinstance(job.get('html'), str) or len(job['html']) > MAX_HTML:
            raise ValueError('invalid_html')
        w, h, dsf = job.get('width'), job.get('height'), job.get('dsf', 1)
        if not all(type(v) is int and 100 <= v <= MAX_SIDE for v in (w, h)) or not (0.1 <= float(dsf) <= 3) \
                or w * dsf > MAX_SIDE * 1.5 or h * dsf > MAX_SIDE * 1.5:
            raise ValueError('invalid_viewport')
        total += _check_files(job.get('files'))
    if total > MAX_FILES_BYTES:
        raise ValueError('files_too_large')
    return jobs


def handler(files, page_path, html, blocked, served):
    """One route handler per job. (A one-argument closure: Playwright passes (route, request) to handlers that
    declare more parameters.)"""
    async def handle(route):
        url = route.request.url
        path = url[len(ORIGIN):].split('?')[0] if url.startswith(ORIGIN + '/') else None
        if path == page_path:
            served.append(path)
            return await route.fulfill(status=200, body=html, headers={
                'content-type': 'text/html; charset=utf-8', 'content-security-policy': CSP, 'cache-control': 'no-store'})
        if path in files and route.request.method == 'GET':
            served.append(path)
            kind, body = files[path]
            return await route.fulfill(status=200, body=body, headers={'content-type': kind})
        if len(blocked) < 50:
            blocked.append(url[:300])
        return await route.abort('blockedbyclient')
    return handle


async def render(jobs, shared):
    from playwright.async_api import async_playwright
    out = []
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, chromium_sandbox=True,
            args=['--disable-background-networking', '--disable-quic', '--disable-extensions', '--disable-sync',
                  '--no-first-run', '--disable-component-update'])
        common = {p: (item['type'], base64.b64decode(item['b64'], validate=True)) for p, item in (shared or {}).items()}
        for job in jobs:
            files = {**common, **{p: (item['type'], base64.b64decode(item['b64'], validate=True))
                                  for p, item in (job.get('files') or {}).items()}}
            page_path = '/' + job['name'] + '.html'
            blocked, served = [], []
            context = await browser.new_context(viewport={'width': job['width'], 'height': job['height']},
                device_scale_factor=float(job.get('dsf', 1)), java_script_enabled=False, service_workers='block',
                accept_downloads=False, locale='en-US')

            await context.route('**/*', handler(files, page_path, job['html'].encode('utf-8'), blocked, served))
            await context.route_web_socket('**/*', lambda websocket: websocket.close())
            page = await context.new_page()
            await page.goto(ORIGIN + page_path, wait_until='load', timeout=30000)
            await page.evaluate('() => document.fonts.ready.then(() => true)')
            await page.wait_for_timeout(250)
            entry = {'name': job['name'], 'blocked': blocked, 'served': sorted(set(served))}
            if job.get('metrics'):
                entry['metrics'] = await page.evaluate(METRICS)
            png = await page.screenshot(full_page=False, omit_background=bool(job.get('transparent')),
                                        animations='disabled')
            entry['png'] = base64.b64encode(png).decode('ascii')
            if job.get('full_page') and entry.get('metrics') and entry['metrics']['scrollHeight'] > job['height'] + 1:
                full = await page.screenshot(full_page=True, animations='disabled')
                entry['full_png'] = base64.b64encode(full).decode('ascii')
            out.append(entry)
            await context.close()
        await browser.close()
    return out


def main():
    try:
        line = sys.stdin.buffer.readline(MAX_LINE + 1)
        if not line or len(line) > MAX_LINE:
            raise ValueError('protocol_input_limit')
        request = json.loads(line)
        jobs = validate(request)
        isolated()
        send({'type': 'ready', 'worker_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'isolation': 'network-none'})
        send({'type': 'result', 'renders': asyncio.run(render(jobs, request.get('files'))) if jobs else []})
    except Exception as exc:  # reported to the host; the container is discarded either way
        send({'type': 'fatal', 'error': f'{type(exc).__name__}: {str(exc)[:500]}'})


if __name__ == '__main__':
    main()
