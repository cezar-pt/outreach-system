"""Campaign email templates for template email-only preparation: syntax, validation and rendering.

A template is plain text (subject and body) with a small set of variables and optional segments:

  {{company}}  {{first_name}}  {{industry}}  {{location}}  {{opening_line}}   contact facts (app/personalization.py)
  {{business_name}}  {{sender_name}}                                          your identity (config/business.json)

  [[ text with {{variables}} ]]          kept only when every variable inside has a value, otherwise left out
  [[ first || second || third ]]         the first alternative whose variables all have values; none -> left out

Segments do not nest. {{company}}, {{business_name}} and {{sender_name}} always have a value; any other variable
used OUTSIDE a segment is required, and a contact without it cannot be prepared with that template (activation
checks the campaign's contacts first and names the field). Values are inserted as text, in one pass: a value can
never add a variable, a segment or a header line, and the HTML part escapes everything (app/signature.py).

The closing, signature, postal address and opt-out line are added automatically; a template never contains them.
Optional variants replace the subject and/or body for contacts whose industry contains one of the variant's
keywords as whole words (the first matching variant wins). Saved templates are immutable versions; a campaign uses a version only
after it is activated under the campaign policy (app/automation.py), which is the campaign-level approval.
"""
import hashlib
import json
import re
import unicodedata

SYNTAX = 1
VARIABLES = {
    'company': 'Business name from the contact record (always present).',
    'first_name': 'First name of the recorded contact person, when the contact name is a usable personal name.',
    'industry': 'Industry from the contact record as a lower-case phrase, for example "construction and contracting".',
    'location': 'City and state from the curated CSV columns, or the US state from a structured "State:" line of '
                'the imported notes.',
    'opening_line': 'Curated CSV column opening_line: one sentence written for this contact by a person.',
    'business_name': 'Your business name (config/business.json).',
    'sender_name': 'The name that signs the email (config/business.json).',
}
ALWAYS = frozenset({'company', 'business_name', 'sender_name'})
CONTACT_INPUTS = ('company', 'first_name', 'industry', 'location', 'opening_line')
TOKEN = re.compile(r'\{\{\s*([A-Za-z_]+)\s*\}\}')
MAX_SUBJECT, MAX_BODY, MAX_VARIANTS = 150, 6000, 10
RENDERED_SUBJECT = 180
PRICE = re.compile(r'[$€£]\s?\d|\b\d[\d,.]*\s?(?:usd|eur|gbp|dollars?|euros?)\b|\b\d[\d,.]*\s?(?:per|a|/)\s?'
                   r'(?:month|mo|hour|hr|year|yr)\b', re.I)
ATTACHMENT = re.compile(r'\battach|\benclos|\bsee (?:the )?(?:mock-?ups?|image|picture|concept) below\b'
                        r'|\bmock-?ups? (?:below|attached|included)\b|\bbelow (?:is|are) (?:a |the )?(?:mock-?up|concept)',
                        re.I)
PHONE_CALL = re.compile(r'\bphone call\b|\bcall me\b|\bcall us\b|\bgive (?:me|us) a call\b|\bring me\b', re.I)
HTML_TAG = re.compile(r'<\s*/?\s*[A-Za-z!][^>]*>')
BOLD = re.compile(r'\*\*|__|<\s*/?\s*(?:b|strong)\b', re.I)


class TemplateInvalid(ValueError):
    """The template text cannot be used (a campaign-level configuration problem, never a contact's)."""


def sha(data):
    return hashlib.sha256(data.encode('utf-8')).hexdigest()


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


# ---------------------------------------------------------------- parsing
def parse(text, where):
    """[(kind, value)]: ('text', str) or ('segment', [alternative, ...]). Raises TemplateInvalid naming `where`."""
    if not isinstance(text, str):
        raise TemplateInvalid(f'{where}: text required.')
    parts, rest = [], text
    while rest:
        start, end = rest.find('[['), rest.find(']]')
        if start < 0:
            if end >= 0:
                raise TemplateInvalid(f'{where}: "]]" without an opening "[[".')
            parts.append(('text', rest))
            break
        if 0 <= end < start:
            raise TemplateInvalid(f'{where}: "]]" without an opening "[[".')
        close = rest.find(']]', start + 2)
        if close < 0:
            raise TemplateInvalid(f'{where}: an optional segment "[[" is not closed with "]]".')
        inner = rest[start + 2:close]
        if '[[' in inner:
            raise TemplateInvalid(f'{where}: optional segments cannot be nested.')
        if start:
            parts.append(('text', rest[:start]))
        options = inner.split('||')
        if not any(o.strip() for o in options):
            raise TemplateInvalid(f'{where}: an optional segment is empty.')
        parts.append(('segment', options))
        rest = rest[close + 2:]
    for kind, value in parts:
        for piece in ([value] if kind == 'text' else value):
            if kind == 'text' and '||' in piece:
                raise TemplateInvalid(f'{where}: "||" separates alternatives only inside [[ ... ]].')
            names = TOKEN.findall(piece)
            unknown = sorted({n for n in names if n not in VARIABLES})
            if unknown:
                raise TemplateInvalid(f'{where}: unknown variable(s) {", ".join("{{" + n + "}}" for n in unknown)}. '
                                      'Supported: ' + ', '.join('{{' + n + '}}' for n in VARIABLES) + '.')
            leftover = TOKEN.sub('', piece)
            if '{{' in leftover or '}}' in leftover:
                raise TemplateInvalid(f'{where}: a "{{{{" or "}}}}" that is not a complete variable such as '
                                      '{{company}}.')
    return parts


def variables(parts):
    """(required, optional) variable names of parsed text."""
    required, optional = set(), set()
    for kind, value in parts:
        if kind == 'text':
            required |= set(TOKEN.findall(value))
        else:
            for option in value:
                optional |= set(TOKEN.findall(option))
    return required, optional


def _fill(piece, values):
    return TOKEN.sub(lambda m: values.get(m.group(1), ''), piece)


def _render(parts, values):
    """(text, missing required variables, variables used). Values are inserted verbatim in one pass."""
    out, missing, used = [], set(), set()
    for kind, value in parts:
        if kind == 'text':
            names = set(TOKEN.findall(value))
            missing |= {n for n in names if not values.get(n)}
            used |= names
            out.append(_fill(value, values))
            continue
        for option in value:
            names = set(TOKEN.findall(option))
            if all(values.get(n) for n in names):
                used |= names
                out.append(_fill(option, values))
                break
    return ''.join(out), missing, used


def _tidy_line(line):
    line = re.sub(r'[ \t]+', ' ', line).strip()
    line = re.sub(r' ([,.;:!?])', r'\1', line)
    return line


def tidy_body(text):
    lines = [_tidy_line(x) for x in text.replace('\r\n', '\n').replace('\r', '\n').split('\n')]
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip('\n')


def rendered_problems(subject, body):
    """Plain checks of a rendered email: nothing unresolved, no broken punctuation from an empty value."""
    problems = []
    for name, text in (('subject', subject), ('body', body)):
        if not text.strip():
            problems.append(f'{name}: empty after personalization')
        if any(x in text for x in ('{{', '}}', '[[', ']]', '||')):
            problems.append(f'{name}: unresolved template markup')
        if re.search(r'\(\s*\)|,\s*,|(?<!\.)\.\.(?!\.)| ,|  ', text):
            problems.append(f'{name}: broken punctuation or spacing (an empty value left a gap)')
    if len(subject) > RENDERED_SUBJECT:
        problems.append(f'subject: longer than {RENDERED_SUBJECT} characters after personalization')
    for paragraph in body.split('\n\n'):
        first = paragraph.lstrip()[:1]
        if first.isalpha() and first.islower():
            problems.append('body: a paragraph starts with a lower-case letter: ' + paragraph[:60])
    return problems


# ---------------------------------------------------------------- validation
def _text_field(value, name, maximum, multiline):
    if not isinstance(value, str) or not value.strip():
        raise TemplateInvalid(f'{name}: text required.')
    value = value.replace('\r\n', '\n').replace('\r', '\n')
    if len(value) > maximum:
        raise TemplateInvalid(f'{name}: at most {maximum} characters.')
    if not multiline and '\n' in value:
        raise TemplateInvalid(f'{name}: one line only (a subject cannot contain a line break).')
    if any(unicodedata.category(c).startswith('C') and c != '\n' for c in value):
        raise TemplateInvalid(f'{name}: contains control characters.')
    return value


def _copy_checks(value, name, me):
    errors, warnings = [], []
    if HTML_TAG.search(value):
        errors.append(f'{name}: HTML tags are not allowed (the email body is plain text; it is laid out automatically).')
    if BOLD.search(value):
        errors.append(f'{name}: no bold text (** or __) in the email.')
    if 'REPLACE' in value:
        errors.append(f'{name}: replace the placeholder text marked REPLACE with your own words.')
    if PRICE.search(value):
        errors.append(f'{name}: no prices, rates or discounts in initial outreach.')
    if ATTACHMENT.search(value):
        errors.append(f'{name}: template emails carry no attachment or mockup; do not say one is attached or shown.')
    if me is not None and me.sign_off.casefold() in value.casefold():
        errors.append(f'{name}: remove "{me.sign_off}" and the signature; the closing, signature, postal address and '
                      'opt-out line are added automatically.')
    if PHONE_CALL.search(value):
        warnings.append(f'{name}: asks for a phone call; consider a reply or an online meeting instead.')
    if len(re.findall(r'https?://', value)) > 1:
        warnings.append(f'{name}: more than one link.')
    return errors, warnings


def validate(record, me=None):
    """Normalize and check a template record (subject, body, variants). Returns (normalized, warnings); raises
    TemplateInvalid with every error found, in plain words."""
    if not isinstance(record, dict):
        raise TemplateInvalid('Template: subject and body required.')
    errors, warnings = [], []
    out = {}
    try:
        out['subject'] = _text_field(record.get('subject'), 'subject', MAX_SUBJECT, False).strip()
        out['body'] = _text_field(record.get('body'), 'body', MAX_BODY, True).strip('\n')
    except TemplateInvalid as exc:
        raise TemplateInvalid(str(exc)) from None
    variants = record.get('variants') or []
    if not isinstance(variants, list) or len(variants) > MAX_VARIANTS:
        raise TemplateInvalid(f'variants: a list of at most {MAX_VARIANTS}.')
    out['variants'] = []
    names = set()
    for number, variant in enumerate(variants, 1):
        where = f'variant {number}'
        if not isinstance(variant, dict) or not set(variant) <= {'name', 'match', 'subject', 'body'}:
            raise TemplateInvalid(f'{where}: name, match keywords, and a subject and/or body.')
        name = variant.get('name')
        if not isinstance(name, str) or not re.fullmatch(r'[a-z0-9][a-z0-9 -]{0,39}', name.strip()) \
                or name.strip() in names or name.strip() == 'default':
            raise TemplateInvalid(f'{where}: a unique short name in lower-case letters, digits, spaces or hyphens '
                                  '(not "default").')
        name = name.strip()
        names.add(name)
        match = variant.get('match')
        if isinstance(match, str):
            match = [x for x in re.split(r'[,\n]', match)]
        match = [m.strip().casefold() for m in (match or []) if isinstance(m, str) and m.strip()]
        if not match or len(match) > 20 or any(len(m) < 2 or len(m) > 60 for m in match):
            raise TemplateInvalid(f'{where} ({name}): 1-20 industry keywords of 2-60 characters, for example '
                                  '"plumbing, hvac".')
        item = {'name': name, 'match': list(dict.fromkeys(match))}
        subject = (variant.get('subject') or '').strip()
        body = (variant.get('body') or '').strip('\n')
        if not subject and not body.strip():
            raise TemplateInvalid(f'{where} ({name}): give a subject and/or a body.')
        if subject:
            item['subject'] = _text_field(subject, f'{where} subject', MAX_SUBJECT, False).strip()
        if body.strip():
            item['body'] = _text_field(body, f'{where} body', MAX_BODY, True).strip('\n')
        out['variants'].append(item)
    texts = [('subject', out['subject']), ('body', out['body'])]
    for item in out['variants']:
        texts += [(f'variant {item["name"]} {k}', item[k]) for k in ('subject', 'body') if k in item]
    for where, value in texts:
        try:
            parts = parse(value, where)
        except TemplateInvalid as exc:
            errors.append(str(exc))
            continue
        required = variables(parts)[0] - ALWAYS
        if required:
            warnings.append(f'{where}: ' + ', '.join('{{' + n + '}}' for n in sorted(required)) + ' is used outside '
                            '[[ ... ]], so contacts without it cannot be prepared with this template; for example '
                            'write [[Hi {{first_name}},||Hello {{company}} team,]].')
        found_errors, found_warnings = _copy_checks(value, where, me)
        errors += found_errors
        warnings += found_warnings
    if not errors:
        # Sample renders: every optional value present, and every optional value missing.
        full = {n: 'Sample' for n in VARIABLES}
        bare = {n: ('Sample' if n in ALWAYS else '') for n in VARIABLES}
        for label, sample in (('with every field', full), ('with only the business name', bare)):
            for choice in [None] + out['variants']:
                subject, body = (choice or {}).get('subject', out['subject']), (choice or {}).get('body', out['body'])
                text_s, miss_s, _ = _render(parse(subject, 'subject'), sample)
                text_b, miss_b, _ = _render(parse(body, 'body'), sample)
                if miss_s | miss_b:
                    continue  # reported as a warning above (required variables)
                for problem in rendered_problems(_tidy_line(text_s), tidy_body(text_b)):
                    errors.append(f'{(choice or {}).get("name", "default")} ({label}): {problem}')
    if errors:
        raise TemplateInvalid(' '.join(dict.fromkeys(errors)))
    return out, list(dict.fromkeys(warnings))


def inputs_sha256(inputs):
    """The hash that binds a contact's template input snapshot (shared by rendering and package validation)."""
    return sha(_json(inputs))


def record_sha(record):
    return sha(_json(record))


# ---------------------------------------------------------------- rendering
def choose(template, industry):
    """The variant for a contact's industry (raw record text; a keyword matches whole words, case-insensitive), or
    None for the default text."""
    text = (industry or '').casefold()
    hit = lambda keyword: re.search(r'(?<!\w)' + re.escape(keyword) + r'(?!\w)', text) is not None
    return next((v for v in template.get('variants') or [] if any(hit(m) for m in v['match'])), None)


def render(template, facts_values, me, industry=''):
    """One contact's email from a validated template record. Returns {subject, body, variant, inputs,
    inputs_sha256, sender, missing, problems}; `missing` names required fields the contact lacks (no email then)."""
    variant = choose(template, industry)
    subject_text = (variant or {}).get('subject', template['subject'])
    body_text = (variant or {}).get('body', template['body'])
    values = {**{k: facts_values.get(k, '') for k in CONTACT_INPUTS},
              'business_name': me.business_name, 'sender_name': me.sender_name}
    subject, miss_s, used_s = _render(parse(subject_text, 'subject'), values)
    body, miss_b, used_b = _render(parse(body_text, 'body'), values)
    subject, body = _tidy_line(subject), tidy_body(body)
    missing = sorted(miss_s | miss_b)
    used = used_s | used_b
    # Every contact input the chosen texts refer to, used or tested for presence: the snapshot is what decided the
    # wording, so a later change of any of them makes the prepared email stale.
    referenced = set(TOKEN.findall(subject_text)) | set(TOKEN.findall(body_text))
    inputs = {k: values[k] for k in CONTACT_INPUTS if k in referenced}
    problems = [] if missing else rendered_problems(subject, body)
    return {'subject': subject, 'body': body, 'variant': (variant or {}).get('name', 'default'), 'inputs': inputs,
            'inputs_sha256': inputs_sha256(inputs), 'used': sorted(used & set(CONTACT_INPUTS)),
            'sender': {'business_name': me.business_name, 'sender_name': me.sender_name},
            'missing': missing, 'problems': problems}


def subject_convention(me):
    """The configured subject convention (config/business.json subject_template) in template syntax."""
    return me.subject_template.replace('{business_name}', '{{company}}')


def generic_starter(me):
    """A neutral starting point for a new campaign template: no business-specific claims. The REPLACE paragraph must
    be rewritten before the template validates."""
    return {'subject': subject_convention(me),
            'body': ('[[Hi {{first_name}},||Hello {{company}} team,]]\n\n'
                     "I'm {{sender_name}} from {{business_name}}. [[{{opening_line}} ]][[I'm getting in touch with "
                     "{{industry}} businesses in {{location}}.||I'm getting in touch with {{industry}} businesses.||"
                     "I'm getting in touch to introduce what we do.]]\n\n"
                     'REPLACE with one or two sentences: the one service you offer and the practical benefit for the '
                     'reader. No prices, no attachments.\n\n'
                     'Would you be open to a short online meeting to see whether this could be useful for {{company}}?'),
            'variants': []}


def describe():
    """The documented syntax for the dashboard and the CLI."""
    return {'syntax': SYNTAX, 'variables': VARIABLES, 'always': sorted(ALWAYS),
            'segments': {'optional': '[[ text with {{variables}} ]]: left out unless every variable inside has a value',
                         'alternatives': '[[ first || second ]]: the first alternative whose variables all have values'},
            'added_automatically': 'closing, signature, postal address and opt-out line',
            'limits': {'subject': MAX_SUBJECT, 'body': MAX_BODY, 'variants': MAX_VARIANTS}}
