"""Factual personalization inputs for template emails, from the stored contact record only.

Every value comes from a field the contact record actually holds, through a fixed, documented rule; nothing is
researched, inferred from a website or copied from free-text research notes:

  company       the contact's company field (whitespace tidied, one trailing legal form such as "Inc.", "LLC",
                "Corp." or "Ltd." left out: "Northwind Tools, Inc." -> "Northwind Tools")
  first_name    the first word of the recorded contact name, when it is a usable personal name (not an initial,
                title or role such as "Office" or "Sales")
  industry      the industry field as a lower-case phrase ("Construction and contracting" -> "construction and
                contracting"; a leading acronym such as "HVAC" keeps its capitals); empty when it holds a comma or
                more than five words, so a long description never makes an awkward sentence
  location      "City, State" from the curated CSV columns city/state; otherwise the US state named on a structured
                line "State: <full state name>" of the imported notes (checked against the list of US states)
  opening_line  the curated CSV column opening_line: one sentence written for this contact by the person who
                prepared the list (never generated)

The curated columns (city, state, opening_line) are optional CSV columns. Like the campaign recommendations they are
versioned with each import in the import snapshot (append-only, a blank cell never erases an earlier value) and do
not change the contact's revision. A missing value is an empty string; templates decide how to read without it.
"""
import json
import re
import unicodedata

from sqlalchemy import select

INPUTS = ('company', 'first_name', 'industry', 'location', 'opening_line')
CURATED = ('city', 'state', 'opening_line')
US_STATES = {
    'AL': 'Alabama', 'AK': 'Alaska', 'AZ': 'Arizona', 'AR': 'Arkansas', 'CA': 'California', 'CO': 'Colorado',
    'CT': 'Connecticut', 'DE': 'Delaware', 'DC': 'District of Columbia', 'FL': 'Florida', 'GA': 'Georgia',
    'HI': 'Hawaii', 'ID': 'Idaho', 'IL': 'Illinois', 'IN': 'Indiana', 'IA': 'Iowa', 'KS': 'Kansas', 'KY': 'Kentucky',
    'LA': 'Louisiana', 'ME': 'Maine', 'MD': 'Maryland', 'MA': 'Massachusetts', 'MI': 'Michigan', 'MN': 'Minnesota',
    'MS': 'Mississippi', 'MO': 'Missouri', 'MT': 'Montana', 'NE': 'Nebraska', 'NV': 'Nevada', 'NH': 'New Hampshire',
    'NJ': 'New Jersey', 'NM': 'New Mexico', 'NY': 'New York', 'NC': 'North Carolina', 'ND': 'North Dakota',
    'OH': 'Ohio', 'OK': 'Oklahoma', 'OR': 'Oregon', 'PA': 'Pennsylvania', 'RI': 'Rhode Island',
    'SC': 'South Carolina', 'SD': 'South Dakota', 'TN': 'Tennessee', 'TX': 'Texas', 'UT': 'Utah', 'VT': 'Vermont',
    'VA': 'Virginia', 'WA': 'Washington', 'WV': 'West Virginia', 'WI': 'Wisconsin', 'WY': 'Wyoming'}
STATE_NAMES = {v.casefold(): v for v in US_STATES.values()}
STATE_LINE = re.compile(r'(?m)^State:[ \t]*([A-Za-z][A-Za-z .]{1,30}?)[ \t]*$')
# Words that make a recorded "contact name" a role, a mailbox or a title rather than a person's first name.
NOT_A_NAME = frozenset('''team office owner owners manager management info information sales support admin
administration service services customer customers accounts accounting billing contact contacts reception hr staff
dispatch the and of inc llc ltd co corp company department dept general front desk estimating estimates estimator
operations marketing mr mrs ms mx dr prof sir madam miss president ceo cfo coo founder principal partner partners
director hello hi dear unknown n/a na none tbd'''.split())
LEGAL_FORM = re.compile(r'(?:,?\s+(?:inc|incorporated|llc|l\.l\.c|ltd|limited|corp|co|pc|p\.c|pllc|llp|lp)\.?)$',
                        re.I)
NAME_WORD = re.compile(r"[^\W\d_](?:[^\W\d_]|['’-](?=[^\W\d_]))+")
ORIGINS = {
    'company': 'contact record: company (a trailing legal form left out)',
    'first_name': 'contact record: first word of contact_name (a usable personal name only)',
    'industry': 'contact record: industry (as a lower-case phrase)',
    'location_curated': 'curated CSV columns city/state',
    'location_notes': 'structured "State:" line of the imported notes (a US state name)',
    'opening_line': 'curated CSV column opening_line',
}


def _clean(value, maximum):
    """One tidy line: control characters removed, whitespace collapsed; empty when longer than maximum."""
    text = ''.join(' ' if unicodedata.category(c).startswith(('C', 'Z')) else c for c in str(value or ''))
    text = ' '.join(text.split())
    return text if len(text) <= maximum else ''


def first_name(contact_name):
    """The first word of a recorded contact name when it reads as a personal first name, else ''."""
    text = _clean(contact_name, 120)
    text = re.split(r'\s+[-–—·|/]\s+|[,(;·|/]', text)[0].strip()
    words = text.split()
    if not words:
        return ''
    word = words[0].rstrip('.,')
    if not NAME_WORD.fullmatch(word) or len(word) < 2 or word.casefold() in NOT_A_NAME:
        return ''
    if word.isupper() or word.islower():
        word = word[:1].upper() + word[1:].lower()
    return word


def company_name(company):
    text = _clean(company, 120)
    trimmed = LEGAL_FORM.sub('', text).rstrip(' ,')
    return trimmed if len(trimmed) >= 2 else text


def industry_phrase(industry):
    text = _clean(industry, 80).rstrip('.;:,')
    if not text or len(text.split()) > 5 or any(c in text for c in '{}[]<>|,;'):
        return ''
    first = text.split()[0]
    if len(first) >= 2 and first.isupper():
        return text  # a leading acronym (HVAC, IT) keeps its capitals
    return text[:1].lower() + text[1:]


def state_name(value):
    text = _clean(value, 40).rstrip('.')
    if not text:
        return ''
    return US_STATES.get(text.upper()) or STATE_NAMES.get(text.casefold(), '')


def notes_state(notes):
    """The US state named on a structured 'State: <name>' line of the imported notes, else ''."""
    found = {state_name(m.group(1)) for m in STATE_LINE.finditer(str(notes or ''))} - {''}
    return found.pop() if len(found) == 1 else ''


def parse_curated(row):
    """The curated personalization columns of one CSV row -> dict of nonblank values (or None). Raises ValueError
    with an actionable message for an unusable value."""
    found = {}
    city = _clean(row.get('city'), 60)
    if (row.get('city') or '').strip():
        if not city or not re.fullmatch(r"[^\W\d_][^\W\d_ .'’-]*", city):
            raise ValueError('city: a town or city name in letters (at most 60 characters).')
        found['city'] = city
    if (row.get('state') or '').strip():
        state = state_name(row.get('state'))
        if not state:
            raise ValueError('state: a US state name or its two-letter code (for example New York or NY).')
        found['state'] = state
    if (row.get('opening_line') or '').strip():
        line = _clean(row.get('opening_line'), 300)
        if (not line or len(line) < 10 or not line[-1] in '.!?' or re.search(r'https?://|www\.|@|\{|\}|\[|\]|<|>', line)):
            raise ValueError('opening_line: one sentence of 10-300 characters ending with . ! or ?, without links, '
                             'email addresses, brackets or braces.')
        found['opening_line'] = line
    return found or None


def merge(previous, new):
    """Blank parts of a new import keep the earlier values (an empty cell never erases information)."""
    if not new:
        return previous
    return {**(previous or {}), **new}


def curated(conn, lead_id):
    """The latest curated personalization of one contact from its import snapshots (later imports win)."""
    from app import schema as s
    query = (select(s.import_rows.c.snapshot_json)
             .select_from(s.import_rows.join(s.imports, s.imports.c.id == s.import_rows.c.batch_id))
             .where(s.import_rows.c.lead_id == lead_id, s.import_rows.c.snapshot_json.like('%"personalization"%'))
             .order_by(s.imports.c.created_at, s.import_rows.c.row_number))
    found = {}
    for (snapshot,) in conn.execute(query):
        try:
            value = json.loads(snapshot).get('personalization')
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict):
            found.update({k: v for k, v in value.items() if k in CURATED and isinstance(v, str) and v})
    return found


def facts(conn, lead):
    """{'values': {input: text}, 'origins': {input: where it came from}} for one contact record (read only)."""
    extra = curated(conn, lead['id']) if conn is not None else {}
    values, origins = {}, {}
    values['company'], origins['company'] = company_name(lead['company']), ORIGINS['company']
    values['first_name'] = first_name(lead['contact_name'])
    origins['first_name'] = ORIGINS['first_name'] if values['first_name'] else None
    values['industry'] = industry_phrase(lead['industry'])
    origins['industry'] = ORIGINS['industry'] if values['industry'] else None
    city, state = extra.get('city', ''), extra.get('state', '')
    if city or state:
        values['location'] = ', '.join(x for x in (city, state) if x)
        origins['location'] = ORIGINS['location_curated']
    else:
        values['location'] = notes_state(lead['notes'])
        origins['location'] = ORIGINS['location_notes'] if values['location'] else None
    values['opening_line'] = extra.get('opening_line', '')
    origins['opening_line'] = ORIGINS['opening_line'] if values['opening_line'] else None
    return {'values': values, 'origins': origins}


def source_entry(inputs, found):
    """The package's source record for a template email: exactly the fields used, with where each came from."""
    return {'kind': 'contact_record_fields', 'fields': dict(inputs),
            'origins': {k: found['origins'].get(k) for k in inputs},
            'note': 'Stored contact-record fields used to personalize a campaign template. No website visit, '
                    'research or observation is implied, and no other contact detail is copied.'}
