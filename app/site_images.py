"""Official website pictures for proposal mockups: a few of the business's own product, project or venue photos.

Sources are the pages already captured as evidence for the contact. Each page is read again through the capture
broker (app.capture_net.Broker: public DNS pinned per request, same-site documents only, robots.txt honoured,
redirects validated hop by hop, per-response and total byte limits, timeouts), never with a browser and never
through a login, form or consent click. Candidate pictures are the page's own <img>/<picture> sources (and its
og:image as a last resort), on the website's own host or a recognised image CDN the page itself embeds. Icons, logos,
tracking pixels, social badges, payment marks, consent banners and tiny or extreme-aspect images are refused.

A picture is fetched through the same broker, validated by its header (PNG, JPEG or WebP; size and proportions), and
stored only after the isolated raster worker re-encodes it into a clean PNG (app.ai_html.add_asset): the renderer
reads local files only, and the finished mockup pictures are embedded in the email, so no recipient loads the
original URL. Each stored picture keeps its provenance: website, page, image URL, the text the page gives it (alt,
caption, link text, heading) and whether that text names it. Nothing else is inferred: no names, prices, stock or
specifications. A contact with no suitable picture continues with a typography-only layout; nothing here can skip a
contact.
"""
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import time
import uuid
from urllib.parse import urljoin, urlsplit, urlunsplit

MAX_PAGES = 3
MAX_CANDIDATES = 40
MAX_DOWNLOADS = 6
MAX_SELECTED = 3            # app.ai_html.MAX_ASSETS
MIN_SIDE = 200              # px, shorter side of the original
MIN_BYTES = 3000
ASPECT = (1 / 3, 3.0)
SETTINGS = dict(max_requests=40, total_seconds=90)
# Image CDNs that a website builder serves the site's own uploads from (the page itself must embed the picture).
CDN_SUFFIXES = ('cdn.shopify.com', 'shopifycdn.com', 'squarespace-cdn.com', 'static1.squarespace.com', 'wixstatic.com',
                'cloudfront.net', 'cloudinary.com', 'imgix.net', 'wp.com', 'wpengine.com', 'wpenginepowered.com',
                'website-files.com', 'webflow.com', 'wsimg.com', 'cdn-website.com', 'weebly.com', 'editmysite.com',
                'akamaized.net', 'b-cdn.net', 'ctfassets.net', 'sanity.io', 'storyblok.com', 'hubspotusercontent.net',
                'bigcommerce.com', 'myshopify.com', 'googleusercontent.com', 'jimcdn.com', 'site123.me', 'godaddy.com')
NOT_PRODUCT = re.compile(
    r'logo|icon|favicon|sprite|avatar|badge|flag|pixel|spacer|blank|placeholder|loading|spinner|arrow|chevron|social|'
    r'facebook|twitter|instagram|linkedin|youtube|pinterest|tiktok|whatsapp|payment|visa|mastercard|amex|paypal|'
    r'cookie|consent|cookiebot|onetrust|gdpr|captcha|recaptcha|qr[-_]?code|1x1|transparent|tracking|analytics|'
    r'doubleclick|gravatar|emoji|rating|stars|trustpilot|bbb|seal|banner-ad|newsletter|signature|map[-_.]|maps\.', re.I)
PRODUCT_HINT = re.compile(
    r'product|catalog|catalogue|shop|store|collection|gallery|portfolio|project|our work|furniture|sofa|couch|chair|'
    r'table|bed|mattress|dresser|cabinet|recliner|machin|equipment|part|component|fabricat|weld|cnc|steel|assembly|'
    r'print|packag|label|menu|dish|food|cater|event|venue|warehouse|pallet|inventory|wholesale|install|service',
    re.I)
SKIP_PATH_PARTS = ('/plugins/', '/emoji/', '/icons/', '/flags/', '/social/')


class _Images(HTMLParser):
    """The page's pictures with the text the page gives them (no scripts, styles or attributes are interpreted)."""
    VOID = {'img', 'source', 'meta', 'br', 'hr', 'input', 'link'}

    def __init__(self, page_url):
        super().__init__(convert_charrefs=True)
        self.page_url, self.base = page_url, page_url
        self.items, self.meta, self.title = [], {}, ''
        self.heading, self._heading_buffer, self._in_heading = '', [], 0
        self._chrome = 0          # inside header / nav / footer (logos, social icons)
        self._links = []          # open <a>: [title, text parts, indexes of pictures inside]
        self._figures = []        # open <figure>: indexes of pictures inside
        self._caption = None
        self._picture_sources = []
        self._in_title = False
        self._skip = 0            # inside script/style/noscript/template

    def _url(self, value):
        value = (value or '').strip()
        if not value or value.startswith(('data:', 'javascript:', 'blob:')) or len(value) > 2048:
            return None
        return urljoin(self.base, value)

    @staticmethod
    def _largest(srcset):
        best, size = None, -1
        for part in (srcset or '').split(','):
            bits = part.strip().split()
            if not bits:
                continue
            width = 0
            if len(bits) > 1 and re.fullmatch(r'\d+w', bits[1]):
                width = int(bits[1][:-1])
            elif len(bits) > 1 and re.fullmatch(r'\d+(?:\.\d+)?x', bits[1]):
                width = int(float(bits[1][:-1]) * 1000)
            if width > size:
                best, size = bits[0], width
        return best

    def handle_starttag(self, tag, attrs):
        a = {k: (v or '') for k, v in attrs}
        if tag in ('script', 'style', 'noscript', 'template'):
            self._skip += 1
            return
        if tag == 'base' and a.get('href'):
            self.base = urljoin(self.page_url, a['href'])
        elif tag == 'title':
            self._in_title = True
        elif tag in ('header', 'nav', 'footer'):
            self._chrome += 1
        elif tag in ('h1', 'h2', 'h3', 'h4'):
            self._in_heading += 1
            self._heading_buffer = []
        elif tag == 'a':
            self._links.append([a.get('title', ''), [], []])
        elif tag == 'figure':
            self._figures.append([])
        elif tag == 'figcaption':
            self._caption = []
        elif tag == 'picture':
            self._picture_sources = []
        elif tag == 'source' and (a.get('srcset') or a.get('data-srcset')):
            self._picture_sources.append(self._largest(a.get('srcset') or a.get('data-srcset')))
        elif tag == 'meta' and a.get('property', a.get('name', '')).lower() in ('og:image', 'og:title', 'og:image:alt'):
            self.meta[a.get('property', a.get('name', '')).lower()] = a.get('content', '')
        elif tag == 'img':
            source = (self._largest(a.get('srcset') or a.get('data-srcset')) or a.get('data-src')
                      or a.get('data-lazy-src') or a.get('data-original') or a.get('src'))
            if self._picture_sources and self._picture_sources[0]:
                source = self._picture_sources[0]
            url = self._url(source)
            if not url:
                return
            index = len(self.items)
            size = [int(a[k]) if re.fullmatch(r'\d{1,5}', a.get(k, '')) else None for k in ('width', 'height')]
            self.items.append({'url': url, 'alt': a.get('alt', ''), 'title': a.get('title', ''), 'caption': '',
                               'link_text': '', 'link_title': self._links[-1][0] if self._links else '',
                               'heading': self.heading, 'chrome': self._chrome > 0, 'declared': size,
                               'class': (a.get('class', '') + ' ' + a.get('id', ''))[:200], 'source': 'img',
                               'position': index})
            if self._links:
                self._links[-1][2].append(index)
            if self._figures:
                self._figures[-1].append(index)

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'noscript', 'template'):
            self._skip = max(0, self._skip - 1)
        elif tag == 'title':
            self._in_title = False
        elif tag in ('header', 'nav', 'footer'):
            self._chrome = max(0, self._chrome - 1)
        elif tag in ('h1', 'h2', 'h3', 'h4') and self._in_heading:
            self._in_heading -= 1
            self.heading = _clean(' '.join(self._heading_buffer))[:160]
        elif tag == 'a' and self._links:
            title, text, inside = self._links.pop()
            for index in inside:
                self.items[index]['link_text'] = _clean(' '.join(text))[:160]
        elif tag == 'figcaption' and self._caption is not None:
            caption = _clean(' '.join(self._caption))[:200]
            for index in (self._figures[-1] if self._figures else []):
                self.items[index]['caption'] = caption
            self._caption = None
        elif tag == 'figure' and self._figures:
            self._figures.pop()
        elif tag == 'picture':
            self._picture_sources = []

    def handle_data(self, data):
        if self._skip:
            return
        if self._in_title:
            self.title += data
        if self._in_heading:
            self._heading_buffer.append(data)
        if self._links:
            self._links[-1][1].append(data)
        if self._caption is not None:
            self._caption.append(data)


def _clean(text):
    return re.sub(r'\s+', ' ', text or '').strip()


def _describes(text):
    """Whether page text could name what a picture shows (not a file name, size or generic word)."""
    text = _clean(text)
    return (3 <= len(text) <= 160 and not re.fullmatch(r'[\w-]+\.(?:jpe?g|png|webp|gif)', text, re.I)
            and not re.fullmatch(r'(?:image|photo|picture|img|dsc|dscn|pxl|untitled|slide|banner|hero|thumbnail)?[\s_-]*\d*',
                                 text, re.I))


def parse(html, page_url):
    """(pictures, page title, og meta) from one page's HTML."""
    parser = _Images(page_url)
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001 - malformed markup yields whatever was parsed so far
        pass
    items = parser.items
    if parser.meta.get('og:image'):
        url = parser._url(parser.meta['og:image'])
        if url:
            items.append({'url': url, 'alt': parser.meta.get('og:image:alt', ''), 'title': '', 'caption': '',
                          'link_text': '', 'link_title': '', 'heading': _clean(parser.meta.get('og:title', ''))[:160],
                          'chrome': False, 'declared': [None, None], 'class': '', 'source': 'og:image',
                          'position': len(items)})
    return items, _clean(parser.title)[:200]


def host_relation(website, url):
    """'same_site', 'cdn' or None (a picture from anywhere else is never used)."""
    from app.capture_net import same_site
    if same_site(website, url):
        return 'same_site'
    host = (urlsplit(url).hostname or '').lower()
    return 'cdn' if any(host == s or host.endswith('.' + s) for s in CDN_SUFFIXES) else None


def _identity(url):
    """Variants of one picture (sizes, query strings) share an identity."""
    parts = urlsplit(url)
    path = re.sub(r'(?:[-_@](?:\d{2,4}x\d{2,4}|\d{2,4}w|scaled|thumb|small|medium|large|\dx))(?=\.\w+$)', '', parts.path,
                  flags=re.I)
    path = re.sub(r'/v1/fill/[^/]+/', '/', path)  # Wix rendition paths
    return urlunsplit((parts.scheme, (parts.hostname or '').lower(), path, '', ''))


def candidates(items, website):
    """Usable candidates, best first, each with its refusal or its score and the text the page gives it."""
    chosen, refused, seen = [], [], set()
    for item in items:
        url = item['url']
        parts = urlsplit(url)
        words = ' '.join([parts.path, item['alt'], item['title'], item['class']])
        reason = None
        if parts.scheme not in ('http', 'https'):
            reason = 'not a web address'
        elif re.search(r'\.(?:svg|gif|ico|bmp|tiff?)(?:$|\?)', parts.path, re.I):
            reason = 'not a photo format'
        elif host_relation(website, url) is None:
            reason = 'not on the website or a recognised image host of it'
        elif NOT_PRODUCT.search(words) or any(p in parts.path.lower() for p in SKIP_PATH_PARTS):
            reason = 'logo, icon, badge, tracking or consent graphic'
        elif any(isinstance(v, int) and v < MIN_SIDE // 2 for v in item['declared']):
            reason = 'declared too small'
        elif _identity(url) in seen:
            reason = 'another size of a picture already listed'
        if reason:
            refused.append({'url': url, 'reason': reason})
            continue
        seen.add(_identity(url))
        texts = {k: _clean(item[k]) for k in ('caption', 'alt', 'link_text', 'title', 'link_title') if _describes(item[k])}
        score = 0.0
        score += 3 if texts else 0
        score += 2 if PRODUCT_HINT.search(' '.join([*texts.values(), item['heading'], parts.path])) else 0
        score += 1 if all(isinstance(v, int) and v >= 400 for v in item['declared']) else 0
        score -= 4 if item['chrome'] else 0
        score -= 2 if item['source'] == 'og:image' else 0
        score -= item['position'] * 0.02
        chosen.append({**item, 'texts': texts, 'score': round(score, 2), 'relation': host_relation(website, url)})
    chosen.sort(key=lambda c: -c['score'])
    return chosen[:MAX_CANDIDATES], refused


REFERENCE_WORDS = re.compile(
    r'equipment|machin|facilit|warehouse|plant\b|shop\b|workshop|fleet|truck|vehicle|crane|forklift|team|staff|'
    r'venue|room\b|building|office|location|project|our work|capabilit|tool|process|production|install', re.I)


def picture_role(record):
    """'product' (the page names an item, so it may stand beside its own price) or 'reference' (equipment, facility,
    work, or an unnamed photo: never the quoted item)."""
    provenance = record.get('provenance') or {}
    if provenance.get('role') in ('product', 'reference'):
        return provenance['role']
    named = provenance.get('named')
    words = ' '.join([record.get('label') or '', provenance.get('heading') or '',
                      *((provenance.get('texts') or {}).values())])
    return 'product' if named and not REFERENCE_WORDS.search(words) else 'reference'


def label_for(candidate, company, page_title):
    """(label, named): the page's own words for the picture when it gives any; otherwise a neutral description."""
    for key in ('caption', 'alt', 'link_text', 'title', 'link_title'):
        text = candidate['texts'].get(key)
        if text and text.casefold() != (company or '').casefold():
            return text[:120], True
    where = page_title or urlsplit(candidate['page_url']).path or 'home page'
    return f'photo on their website ({where})'[:120], False


WP_SIZED = re.compile(r'^(/(?:[\w.-]+/)*wp-content/uploads/(?:[\w.-]+/)*[\w.%-]+?)-\d{2,4}x\d{2,4}(\.(?:jpe?g|png|webp))$',
                      re.I)


def variants(url):
    """The picture's full-size original first, when the page links a WordPress thumbnail of an upload on the same
    host (name-WxH.jpg is a resized copy of name.jpg); then the URL as the page gives it."""
    parts = urlsplit(url)
    match = WP_SIZED.match(parts.path)
    if not match or parts.query:
        return [url]
    return [urlunsplit((parts.scheme, parts.netloc, match.group(1) + match.group(2), '', '')), url]


def _fetch(broker, url, resource):
    """One broker request with validated redirects (same checks every hop); the final response and URL."""
    for _ in range(4):
        response = broker.fetch(url, resource=resource)
        if response.status in (301, 302, 303, 307, 308):
            url = response.headers['location']
            continue
        return response, url
    raise ValueError('too many redirects')


def picture_check(data):
    """(kind, width, height) of an acceptable photo, or raises ValueError with the reason."""
    from app import raster
    if len(data) < MIN_BYTES:
        raise ValueError('too small a file to be a photo')
    kind, width, height = raster.generated_image_size(data)
    if min(width, height) < MIN_SIDE:
        raise ValueError(f'too small ({width} x {height})')
    if not ASPECT[0] <= width / height <= ASPECT[1]:
        raise ValueError(f'extreme proportions ({width} x {height})')
    return kind, width, height


def collect(root, lead, pages, *, broker_factory=None, adder=None, log=print, now=None):
    """Find, fetch, validate and store up to MAX_SELECTED official pictures for one contact.

    lead: {'id', 'company', 'website'}; pages: evidence pages [{'url', 'evidence_id'}] already captured for it.
    Returns {'assets': [{'asset_id', 'label', 'named', 'image_url', 'page_url'}], 'note', 'audit'}. Never raises:
    any problem leaves fewer (or no) pictures and is recorded in the audit file."""
    from app import ai_html
    from app.capture_net import Broker, CaptureBlocked, CaptureSettings, CaptureTimeout
    now = now or time.time()
    adder = adder or ai_html.add_asset
    audit = {'version': 1, 'lead_id': lead['id'], 'website': lead['website'], 'started_at': int(now), 'pages': [],
             'candidates': [], 'refused': [], 'downloads': [], 'selected': []}
    result = {'assets': [], 'note': '', 'audit': None}
    try:
        if not lead.get('website'):
            raise ValueError('the contact has no website')
        broker = (broker_factory or (lambda site: Broker(site, CaptureSettings(**SETTINGS))))(lead['website'])
        found = []
        for page in [p for p in pages if p.get('url')][:MAX_PAGES]:
            entry = {'url': page['url']}
            try:
                response, final = _fetch(broker, page['url'], 'document')
                entry.update(status=response.status, final_url=final, bytes=len(response.body))
                if response.status == 200:
                    items, title = parse(response.body.decode('utf-8', errors='replace'), final)
                    entry.update(title=title, pictures=len(items))
                    found += [{**i, 'page_url': final, 'page_title': title,
                               'position': i['position'] + 1000 * len(audit['pages'])} for i in items]
            except (CaptureBlocked, CaptureTimeout, OSError, ValueError) as exc:
                entry['error'] = str(exc)[:200]
            audit['pages'].append(entry)
        chosen, refused = candidates(found, lead['website'])
        audit['refused'] = refused[:100]
        audit['candidates'] = [{k: c[k] for k in ('url', 'page_url', 'score', 'texts', 'heading', 'relation', 'source')}
                               for c in chosen]
        existing = {(a.get('provenance') or {}).get('original_sha256'): a
                    for a in ai_html.list_assets(root, lead['id']) if a.get('lead_id') == lead['id']}
        for candidate in chosen[:MAX_DOWNLOADS]:
            if len(result['assets']) >= MAX_SELECTED:
                break
            record = {'url': candidate['url']}
            try:
                failures = []
                for url in variants(candidate['url']):
                    try:
                        response, final = _fetch(broker, url, 'image')
                        if response.status != 200:
                            raise ValueError(f'HTTP {response.status}')
                        if host_relation(lead['website'], final) is None:
                            raise ValueError('redirected away from the website and its image hosts')
                        kind, width, height = picture_check(response.body)
                        break
                    except ValueError as exc:
                        failures.append(f'{url}: {exc}')
                else:
                    raise ValueError('; '.join(failures))
                if failures:
                    record['tried'] = failures
                digest = hashlib.sha256(response.body).hexdigest()
                record.update(final_url=final, bytes=len(response.body), format=kind, size=[width, height],
                              sha256=digest)
                if any(digest == x['original_sha256'] for x in result['assets']):
                    raise ValueError('the same picture was already chosen')
                label, named = label_for(candidate, lead.get('company'), candidate['page_title'])
                provenance = {'kind': 'official_website', 'website': lead['website'], 'page_url': candidate['page_url'],
                              'image_url': candidate['url'], 'final_url': final, 'relation': candidate['relation'],
                              'texts': candidate['texts'], 'heading': candidate['heading'], 'named': named,
                              'original_sha256': digest, 'fetched_at': int(now), 'source_element': candidate['source']}
                provenance['role'] = picture_role({'label': label, 'provenance': provenance})
                stored = existing.get(digest)
                if stored is None:
                    source = (f'Official website of {lead.get("company") or "this business"}: {final} on page '
                              f'{candidate["page_url"]}, fetched {time.strftime("%Y-%m-%d", time.gmtime(now))}. Used '
                              'only in proposals to this business.')[:400]
                    stored = adder(root, response.body, label, source, private_review_only=False, lead_id=lead['id'],
                                   provenance=provenance)
                result['assets'].append({'asset_id': stored['asset_id'], 'label': stored['label'], 'named': named,
                                         'image_url': final, 'page_url': candidate['page_url'],
                                         'original_sha256': digest})
                record['stored'] = stored['asset_id']
            except (CaptureBlocked, CaptureTimeout, OSError, ValueError) as exc:
                record['error'] = str(exc)[:200]
            audit['downloads'].append(record)
        audit['selected'] = result['assets']
        result['note'] = (f'{len(result["assets"])} official picture(s) from the website'
                          if result['assets'] else 'no suitable official pictures; layout and typography only')
    except Exception as exc:  # noqa: BLE001 - pictures are optional: the contact continues without them
        audit['error'] = f'{type(exc).__name__}: {str(exc)[:300]}'
        result['note'] = 'website pictures unavailable (' + audit['error'][:120] + '); layout and typography only'
    folder = Path(root) / 'output' / 'ai-concepts' / 'site-images' / lead['id']
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(now)) + '-' + uuid.uuid4().hex[:6] + '.json')
    path.write_text(json.dumps(audit, indent=2, ensure_ascii=False), encoding='utf-8')
    result['audit'] = str(path)
    log(f'{lead.get("company")}: {result["note"]}.')
    return result
