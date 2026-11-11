"""The imported contact record as proposal evidence, and the standing of a contact's website.

A contact whose website gives no usable page (none recorded, unreachable, blocked, a placeholder, or a redirect to
another site) can still get a tailored proposal when the imported contact record says enough about the business: its
name, industry, country, published source URL and research notes, as the contact list supplied them (`leads` row of
the current revision, snapshot in `import_rows`). That record is a separate, clearly labelled evidence kind:

- its evidence id is a deterministic UUID of the lead id and revision (`record_id`), so every quotation a brief or an
  email cites is checked against the exact imported text (`facts_text`) the same way captured page text is checked,
  and a changed contact (new revision) invalidates it;
- it is never a captured page: no http status, no screenshot, no visit of the published source URL (recorded as
  where the facts were published, not read by this system); nothing is inferred from an address or a domain;
- a failed or refused capture is never read as proof that the business has no website (`website_standing`).

Sufficiency (`assess`) is a plain rule, shown as a specific, recoverable "needs evidence" reason when it fails:
industry and research notes of at least NOTES_MIN_CHARS characters (the published source URL is recorded when present).
"""
import hashlib
import re
from urllib.parse import urlsplit
import uuid

NAMESPACE = uuid.UUID('6f1c1b2e-4a0d-5c3e-9b7a-2d8e1f0c5a41')
NOTES_MIN_CHARS = 40
KIND = 'imported_record'
LIMITATION = ('Imported contact record (business identity, industry, published source URL and research notes supplied '
              'with the contact list); no website page was captured, read or verified for this message.')
PLACEHOLDER = re.compile(r'coming soon|under construction|domain (?:is )?for sale|parked (?:domain|free)|this domain|'
                         r'website coming|default web ?page|index of /|site not found|account suspended|buy this domain|'
                         r'is parked|page not found|hello,? world', re.I)
PLACEHOLDER_CHARS = 40      # less readable text than this on the whole site: nothing to ground a proposal in
PLACEHOLDER_SHORT = 400     # a parked/coming-soon phrase counts only on a site with this little text
STATES = {
    'official': 'the business\'s own website was read (pages on the recorded website)',
    'other_site': 'the recorded website address led to another site (parent, affiliate or unrelated), so its pages are '
                  'not treated as this business\'s own',
    'placeholder': 'the recorded website shows only a placeholder or parked page',
    'inaccessible': 'the recorded website could not be read now (blocked, timed out, consent wall, refused or no '
                    'received page); this is not proof that no website exists',
    'uncaptured': 'the recorded website has not been captured yet',
    'blank': 'no website address is recorded for this contact; this is not proof that none exists',
}
WEBSITE_REFERENCE = re.compile(r"\b(?:your|their|the company'?s?)\s+(?:web\s?site|site|home ?page|web ?page|online shop|"
                               r"web shop)\b|\bon(?:line)? at your\b|\bI (?:saw|read|visited|looked at)\b", re.I)


def record_id(lead):
    """The evidence id of the imported record of this lead revision (a canonical UUID)."""
    return str(uuid.uuid5(NAMESPACE, f'{lead["id"]}:{lead["revision"]}'))


def facts(lead):
    """The imported fields that may serve as evidence, as they were imported (blank ones left out)."""
    out = {}
    for key, label in (('company', 'Business name'), ('industry', 'Industry'), ('country', 'Country'),
                       ('source_url', 'Published source'), ('notes', 'Research notes')):
        value = (lead.get(key) or '').strip()
        if value:
            out[key] = (label, value)
    return out


def facts_text(lead):
    """The exact text a quotation must occur in: one labelled line per imported field."""
    return '\n'.join(f'{label}: {value}' for label, value in facts(lead).values())


def _public_url(value):
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return parts.scheme in ('http', 'https') and bool(parts.hostname) and '.' in parts.hostname


def assess(lead):
    """Whether the imported record says enough for a tailored proposal, and what is missing when it does not."""
    found = facts(lead)
    missing = []
    if 'industry' not in found:
        missing.append('the industry')
    notes = found.get('notes', ('', ''))[1]
    if len(notes) < NOTES_MIN_CHARS:
        missing.append(f'research notes of at least {NOTES_MIN_CHARS} characters describing what the business does, '
                       'sells or whom it serves' + (' (none imported)' if not notes else f' ({len(notes)} imported)'))
    source = found.get('source_url', ('', ''))[1]
    return {'sufficient': not missing, 'missing': missing, 'fields': sorted(found),
            'published_source': source if _public_url(source) else None,
            'text_sha256': hashlib.sha256(facts_text(lead).encode('utf-8')).hexdigest()}


def page(lead):
    """The imported record shaped like a captured evidence page for the generator (prompts and validation)."""
    text = facts_text(lead)
    published = assess(lead)['published_source']
    return {'evidence_id': record_id(lead), 'url': published or '', 'kind': KIND,
            'title': f'Imported contact record: {lead["company"]}', 'captured_at': int(lead.get('updated_at') or 0),
            'text_sha256': hashlib.sha256(text.encode('utf-8')).hexdigest(), 'text': text, 'shown_chars': len(text),
            'total_chars': len(text), 'truncated': False}


def source_entry(lead, label, quote):
    """A resolved proposal source for the imported record (concepts.resolve_sources), with the same keys as a page
    source so every record and report that lists sources reads it unchanged."""
    published = assess(lead)['published_source'] or ''
    return {'label': label, 'quote': quote, 'evidence_id': record_id(lead), 'kind': KIND, 'capture_id': '',
            'capture_status': KIND, 'capture_error': '', 'source_url': published, 'final_url': '',
            'captured_at': int(lead.get('updated_at') or 0), 'viewport': '', 'status': KIND, 'error': '',
            'text_sha256': hashlib.sha256(facts_text(lead).encode('utf-8')).hexdigest(), 'manifest_sha256': '',
            'recorded_limitations': [LIMITATION], 'text_usability': 'imported record (not a web page)',
            'screenshot_usability': 'none'}


def is_record(pages):
    return any(p.get('kind') == KIND for p in pages)


def _host(url):
    name = (urlsplit(url).hostname or '') if url else ''
    return name[4:] if name.startswith('www.') else name


def website_standing(lead, capture, rows, refusal=None):
    """Classify the contact's website from the latest capture of the current revision (read only).

    lead: the leads row; capture: the captures row or None; rows: its evidence rows; refusal: the text of a capture
    refusal for this business (reserved address, robots, DNS ...). Returns {'state', 'detail', 'usable': [evidence ids
    of readable HTTP 200 pages on the recorded website]}."""
    website = (lead.get('website') or '').strip()
    if not website:
        return {'state': 'blank', 'detail': STATES['blank'], 'usable': []}
    site = _host(website)
    received = [r for r in rows if r.get('http_status') == 200 and (r.get('visible_text') or '').strip()]
    own = [r for r in received if _host(r.get('final_url') or r.get('source_url') or '') == site]
    if own:
        text = ' '.join((r.get('visible_text') or '') for r in own).strip()
        if len(text) < PLACEHOLDER_CHARS or (len(text) < PLACEHOLDER_SHORT and PLACEHOLDER.search(text)):
            return {'state': 'placeholder', 'detail': STATES['placeholder'] + f' ({website})', 'usable': []}
        return {'state': 'official', 'detail': STATES['official'], 'usable': [r['id'] for r in own]}
    if received:
        elsewhere = sorted({_host(r.get('final_url') or r.get('source_url') or '') for r in received} - {''})
        return {'state': 'other_site', 'detail': STATES['other_site'] + f' ({website} led to {", ".join(elsewhere)})',
                'usable': []}
    if refusal:
        return {'state': 'inaccessible', 'detail': STATES['inaccessible'] + f' ({website}: {refusal})', 'usable': []}
    if capture is None:
        return {'state': 'uncaptured', 'detail': STATES['uncaptured'] + f' ({website})', 'usable': []}
    why = capture.get('status') or 'no received page'
    if capture.get('error'):
        why += f': {capture["error"]}'
    return {'state': 'inaccessible', 'detail': STATES['inaccessible'] + f' ({website}: {why})', 'usable': []}


NO_WEBSITE_NOTE = """NO WEBSITE EVIDENCE for this business: no page of its website was captured (none is recorded, or it could
not be read). That is NOT proof that the business has no website: never say or imply that it has none, never
describe, quote or praise its website, and never say or imply that you visited or read anything of theirs. The
evidence marked as an imported contact record is the business identity, industry, country, published source and
research notes supplied with our contact list; treat only what it states as fact. Propose either a first website
or the software tool that best fits those facts. Show the business name as plain text (a text wordmark in the
interface typeface): no logo, brand colours, slogan or tagline is known, so invent none, and invent no customers,
testimonials, reviews, awards, figures or history. Every record shown is illustrative demo data."""
