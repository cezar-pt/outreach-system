"""The operator's business identity, read from configuration; nothing is built in.

Every sender address, sign-off, plain-text contact block, signature banner alt text and
link, CID/Message-ID domain and capture contact comes from ``config/business.json``
(or the file named by ``OUTREACH_BUSINESS_CONFIG``). A missing or placeholder file stops
the command with instructions instead of falling back to any default identity.

Optional fields (``subject_template``, ``signature_text``, ``brand``) change only new
previews; leaving them out keeps the built-in subject, alt text and preview colors.
``positioning`` (what the business does, completing "We are <business_name>, ...") and
``email_language`` (the language of AI-written emails) shape only new AI briefs, designs and
email drafts; leaving them out keeps the built-in sentence and English, unchanged.
``show_phone`` (true or false; default true) decides whether the phone number appears in the
plain-text contacts and the signature alt text of NEW messages. Messages stored under either
setting keep verifying (contact_variants, alt_variants); new and unsent drafts must use the
current setting before they can be sent.
"""
from dataclasses import dataclass, field
from functools import lru_cache
import json
import os
from pathlib import Path
import re
from string import Formatter
import unicodedata
from urllib.parse import urlsplit

from app.paths import ROOT

CONFIG = Path('config/business.json')
EXAMPLE = Path('config/business.example.json')
FIELDS = {'version', 'business_name', 'website', 'sender_name', 'sender_email', 'phone', 'sign_off'}
OPTIONAL = {'subject_template', 'signature_text', 'brand', 'positioning', 'email_language', 'show_phone'}
DEFAULT_SUBJECT = 'Growth Opportunities for {business_name}'
# The AI prompts' description of the sender when business.json sets none (kept word for word for existing
# installations) and the language of AI-written emails.
DEFAULT_POSITIONING = 'a software studio that designs and builds tailored software for small and medium businesses'
# The built-in sentence is used only by an installation that already generated AI concepts with it (prompts stay word
# for word). A new installation has to describe its own business before the optional AI-assisted mode can run, so it
# is never presented to prospects as a software studio by default (positioning_state, ai_provider.status).
AI_HISTORY = Path('output') / 'ai-concepts'
POSITIONING_NEEDED = ('Describe what your business does before using the AI-assisted mode: fill in "Your business, '
                      'as the AI describes it" on the Proposal mockups (AI) page (Settings → Advanced tools), or set '
                      '"positioning" in config/business.json. Email-only campaigns do not need it.')
DEFAULT_EMAIL_LANGUAGE = 'English'
LANGUAGE_NAME = re.compile(r'[^\W\d_]+(?:[ -][^\W\d_]+){0,3}')
# Colors of generated concept previews (SVG): headings/text, action button, option cards, details panel,
# page background and the small caption.
DEFAULT_BRAND = {'text': '#183c35', 'accent': '#183c35', 'card': '#ffffff', 'panel': '#dce7d6',
                 'canvas': '#f4f3ee', 'muted': '#52685d'}
HELP = ('Copy config/business.example.json to config/business.json and fill in your business name, website, '
        'sender name and email, phone (or "") and sign-off. See SETUP_AND_USAGE.md, Step 4.')


class IdentityMissing(ValueError):
    """The business identity is not configured or is incomplete."""


@dataclass(frozen=True)
class Identity:
    business_name: str
    website: str
    sender_name: str
    sender_email: str
    phone: str
    sign_off: str
    subject_template: str = DEFAULT_SUBJECT
    signature_text: str = ''
    brand: dict = field(default_factory=lambda: dict(DEFAULT_BRAND))
    positioning: str = DEFAULT_POSITIONING
    email_language: str = DEFAULT_EMAIL_LANGUAGE
    show_phone: bool = True
    positioning_configured: bool = False  # business.json sets "positioning" (otherwise the built-in sentence)

    @property
    def custom_voice(self):
        """Whether positioning or email language differ from the built-in defaults (the prompts then name them)."""
        return (self.positioning, self.email_language) != (DEFAULT_POSITIONING, DEFAULT_EMAIL_LANGUAGE)

    @property
    def domain(self):
        """Mail domain for Content-IDs, Message-IDs and own-domain mailbox rules."""
        return self.sender_email.rsplit('@', 1)[1]

    @property
    def closing(self):
        return f'\n\n{self.sign_off}\n{self.sender_name}\n'

    def _contacts(self, phone):
        return '\n'.join(x for x in (self.business_name, phone, self.sender_email) if x)

    def _alt(self, phone):
        if self.signature_text:
            return self.signature_text
        host = urlsplit(self.website).hostname
        return ' | '.join(x for x in (f'{self.business_name} — {host}', self.sender_email, phone) if x)

    @property
    def contact_text(self):
        """Readable plain-text contacts of NEW messages: business, phone (unless show_phone is false), email."""
        return self._contacts(self.phone if self.show_phone else '')

    @property
    def contact_variants(self):
        """The contact texts a STORED message may carry: the current one first, then the one of the other phone
        setting (records made before show_phone changed keep verifying; readiness still requires the current one)."""
        return tuple(dict.fromkeys((self.contact_text, self._contacts(self.phone), self._contacts(''))))

    @property
    def alt(self):
        """Descriptive text for the signature artwork (alt text); configured, or built from the identity."""
        return self._alt(self.phone if self.show_phone else '')

    @property
    def alt_variants(self):
        """Alt texts a stored signature snapshot may carry (current first), like contact_variants."""
        return tuple(dict.fromkeys((self.alt, self._alt(self.phone), self._alt(''))))

    @property
    def user_agent(self):
        return f'OutreachEvidence/0.1 (+mailto:{self.sender_email})'


def config_path():
    value = os.environ.get('OUTREACH_BUSINESS_CONFIG')
    path = Path(value) if value else CONFIG
    return path if path.is_absolute() else ROOT / path


def _line(data, key, maximum, *, optional=False):
    value = data.get(key)
    if optional and value == '':
        return ''
    if (not isinstance(value, str) or not value.strip() or value != value.strip() or len(value) > maximum
            or any(unicodedata.category(c).startswith('C') for c in value)):
        raise IdentityMissing(f'Business identity field "{key}" must be one line of at most {maximum} characters. ' + HELP)
    if 'REPLACE' in value or 'example.com' in value.casefold():
        raise IdentityMissing(f'Business identity field "{key}" still contains a placeholder. ' + HELP)
    return value


@lru_cache(maxsize=16)
def _parse(path, mtime_ns, size):
    from app.normalize import email_address
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        raise IdentityMissing(f'{path} is not valid JSON. ' + HELP) from None
    if not isinstance(data, dict) or not FIELDS <= set(data) <= FIELDS | OPTIONAL or data.get('version') != 1:
        raise IdentityMissing(f'{path} must contain these fields: {", ".join(sorted(FIELDS))} '
                              f'(optional: {", ".join(sorted(OPTIONAL))}). ' + HELP)
    website = _line(data, 'website', 200)
    parts = urlsplit(website)
    if parts.scheme not in {'https', 'http'} or not parts.hostname:
        raise IdentityMissing('Business identity field "website" must be a full http(s) address. ' + HELP)
    sender = _line(data, 'sender_email', 254)
    try:
        sender = email_address(sender)[1]
    except ValueError:
        raise IdentityMissing('Business identity field "sender_email" is not a valid email address. ' + HELP) from None
    if not re.fullmatch(r'[a-z0-9.-]+\.[a-z]{2,}', sender.rsplit('@', 1)[1]):
        raise IdentityMissing('Business identity field "sender_email" needs a plain domain. ' + HELP)
    extra = {}
    if 'subject_template' in data:
        template = _line(data, 'subject_template', 180)
        try:
            names = {f for _, f, spec, conv in Formatter().parse(template) if f is not None}
            ok = names <= {'business_name'} and template.format(business_name='X')
        except (ValueError, IndexError):
            ok = False
        if not ok:
            raise IdentityMissing('Business identity field "subject_template" may use only {business_name}. ' + HELP)
        extra['subject_template'] = template
    if 'signature_text' in data:
        extra['signature_text'] = _line(data, 'signature_text', 200)
    if 'brand' in data:
        brand = data['brand']
        if (not isinstance(brand, dict) or not set(brand) <= set(DEFAULT_BRAND)
                or not all(isinstance(v, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', v) for v in brand.values())):
            raise IdentityMissing('Business identity field "brand" maps any of ' + ', '.join(DEFAULT_BRAND)
                                  + ' to a #rrggbb color. ' + HELP)
        extra['brand'] = {**DEFAULT_BRAND, **{k: v.lower() for k, v in brand.items()}}
    if 'positioning' in data:
        positioning = _line(data, 'positioning', 200)
        if positioning.endswith('.') or len(positioning) < 8:
            raise IdentityMissing('Business identity field "positioning" completes the sentence "We are <business_name>, '
                                  '...": at least 8 characters, without a final full stop. ' + HELP)
        extra['positioning'] = positioning
        extra['positioning_configured'] = True
    if 'email_language' in data:
        language = _line(data, 'email_language', 40)
        if not LANGUAGE_NAME.fullmatch(language):
            raise IdentityMissing('Business identity field "email_language" names a language in words, for example '
                                  '"English" or "German". ' + HELP)
        extra['email_language'] = language
    if 'show_phone' in data:
        if type(data['show_phone']) is not bool:
            raise IdentityMissing('Business identity field "show_phone" is true or false (whether the phone number '
                                  'appears in the signature contacts of new messages). ' + HELP)
        extra['show_phone'] = data['show_phone']
    return Identity(_line(data, 'business_name', 120), website, _line(data, 'sender_name', 80), sender,
                    _line(data, 'phone', 40, optional=True), _line(data, 'sign_off', 60), **extra)


def load():
    """The configured identity; raises IdentityMissing with instructions when absent or incomplete."""
    path = config_path()
    try:
        stat = path.stat()
    except OSError:
        raise IdentityMissing(f'Business identity is not configured ({path} is missing). ' + HELP) from None
    return _parse(str(path), stat.st_mtime_ns, stat.st_size)


def positioning_state(root=ROOT):
    """'configured' (business.json sets positioning), 'legacy' (not set, and this installation already generated AI
    concepts with the built-in sentence, which stays in use word for word) or 'missing' (not set and no earlier AI
    concept: the AI-assisted mode asks for it first)."""
    if load().positioning_configured:
        return 'configured'
    try:
        if any(p.is_dir() for p in (Path(root) / AI_HISTORY).glob('*/revisions')):
            return 'legacy'
    except OSError:
        pass
    return 'missing'


def describe(sender_path=None, root=ROOT):
    """Effective personalization as configured: identity, derived text and (optionally) one sender file.

    Read-only; prints no credentials and never contacts a mailbox.
    """
    from app.materialization import _sender_config
    from app.signature import load_signature
    me = load()
    result = {'business_config': str(config_path()),
              'identity': {'business_name': me.business_name, 'website': me.website, 'sender_name': me.sender_name,
                           'sender_email': me.sender_email, 'phone': me.phone, 'sign_off': me.sign_off,
                           'subject_template': me.subject_template, 'signature_text': me.alt, 'brand': me.brand,
                           'positioning': me.positioning, 'email_language': me.email_language,
                           'show_phone': me.show_phone},
              'derived': {'closing': me.closing, 'contact_text': me.contact_text, 'message_domain': me.domain}}
    if sender_path is not None:
        try:
            config = json.loads(Path(sender_path).read_text(encoding='utf-8'))
        except (OSError, ValueError, UnicodeError):
            config = {'unreadable': True}
        normalized, issues = _sender_config(config)
        signature = None
        if isinstance(normalized.get('signature'), dict) and 'signature_configuration_invalid' not in issues:
            try:
                artwork = load_signature(normalized['signature'], root)
                signature = {'path': normalized['signature']['path'], 'width': artwork['width'], 'height': artwork['height']}
            except (ValueError, OSError):
                issues.append('signature_artwork_unavailable')
        result['sender'] = {'path': str(sender_path), 'valid': not issues, 'issues': issues,
                            **{k: normalized.get(k) for k in ('from_email', 'reply_to', 'postal_address', 'opt_out_text',
                                                              'image_mode')},
                            'signature': signature}
    return result
