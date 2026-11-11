"""Optional per-contact recommendations from the contacts CSV: suggested_packages and mockup_type.

They are hypotheses from whoever prepared the list, to be assessed against the captured website evidence; never
verified facts about the prospect and never stated as such. Stored with the import history (each import row's
snapshot, append-only), so they are versioned by import without changing the contact's own revision: a new
recommendation does not reset eligibility, and a blank cell never erases an earlier one (like every other field).
Generation records the recommendation it used in the revision's request.json.
"""
import json
import re

from sqlalchemy import select

PACKAGES = {  # exact name: what the package means for a proposal
    'Growth web + SEO': 'a faster, conversion-focused website with search visibility for the services the business '
                        'already offers',
    'AI SEO + content': 'a search-optimised content hub with an AI-assisted content workflow (topics, drafts, '
                        'publishing) for the business',
    'CRM + AI automation': 'a CRM workspace for enquiries and customers with automated follow-ups and reminders',
    'Commerce + CRM': 'an online storefront or ordering flow connected to customer records and repeat orders',
    'Operations ERP pilot': 'a focused operations dashboard pilot (orders, scheduling, stock or jobs) replacing manual '
                            'tracking',
}
MOCKUP_TYPES = {
    'responsive_website': 'a responsive public website: hero, services, proof and a clear enquiry action',
    'search_content_hub': 'a search-friendly content hub: topic pages, articles and a content workflow',
    'crm_workspace': 'a staff CRM workspace: pipeline, contact record and follow-up actions',
    'storefront_and_crm': 'a storefront or ordering page paired with the customer record behind it',
    'operations_dashboard': 'an operations dashboard: today\'s orders/jobs, status and the next action',
}
SEPARATOR = '|'
MOCKUP_TYPE = re.compile(r'[a-z][a-z0-9_]{1,39}')


def parse_packages(value):
    """' | '-separated exact package names in priority order -> list (empty for a blank cell)."""
    value = (value or '').strip()
    if not value:
        return []
    names = [part.strip() for part in value.split(SEPARATOR)]
    unknown = [n for n in names if n not in PACKAGES]
    if unknown or len(set(names)) != len(names):
        raise ValueError('suggested_packages: use the exact package names separated by " | " (each at most once): '
                         + '; '.join(PACKAGES) + (f'. Unknown: {", ".join(unknown)[:200]}' if unknown else ''))
    return names


def parse_mockup_type(value):
    value = (value or '').strip()
    if not value:
        return None
    if not MOCKUP_TYPE.fullmatch(value):
        raise ValueError('mockup_type: a short lower-case name such as ' + ', '.join(MOCKUP_TYPES)
                         + ' (letters, digits and _).')
    return value


def from_row(row):
    """The recommendation in a CSV row (keys suggested_packages / mockup_type), or None when both are blank."""
    packages = parse_packages(row.get('suggested_packages'))
    mockup = parse_mockup_type(row.get('mockup_type'))
    if not packages and not mockup:
        return None
    return {'suggested_packages': packages, 'mockup_type': mockup}


def merge(previous, new):
    """Blank parts of a new recommendation keep the earlier values (an empty cell never erases information)."""
    if new is None:
        return previous
    previous = previous or {'suggested_packages': [], 'mockup_type': None}
    return {'suggested_packages': new['suggested_packages'] or previous['suggested_packages'],
            'mockup_type': new['mockup_type'] or previous['mockup_type']}


def history(conn, lead_id=None):
    """{lead_id: latest recommendation with its import} from the import snapshots (latest import wins)."""
    from app import schema as s
    query = (select(s.import_rows.c.lead_id, s.import_rows.c.snapshot_json, s.import_rows.c.row_number,
                    s.imports.c.id, s.imports.c.created_at, s.imports.c.filename)
             .select_from(s.import_rows.join(s.imports, s.imports.c.id == s.import_rows.c.batch_id))
             .where(s.import_rows.c.snapshot_json.like('%"recommendation"%'))
             .order_by(s.imports.c.created_at, s.import_rows.c.row_number))
    if lead_id is not None:
        query = query.where(s.import_rows.c.lead_id == lead_id)
    found = {}
    for row in conn.execute(query).mappings():
        try:
            value = json.loads(row['snapshot_json']).get('recommendation')
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict):
            found[row['lead_id']] = {**value, 'import_id': row['id'], 'imported_at': row['created_at'],
                                     'source_file': row['filename']}
    return found


def current(conn, lead_id):
    return history(conn, lead_id).get(lead_id)


def prompt_block(recommendation, stage):
    """Text for the brief, design or email prompt; empty without a recommendation (automatic choice from evidence)."""
    if not recommendation or not (recommendation.get('suggested_packages') or recommendation.get('mockup_type')):
        return ''
    packages, mockup = recommendation.get('suggested_packages') or [], recommendation.get('mockup_type')
    lines = ['CAMPAIGN RECOMMENDATION FOR THIS CONTACT (from our contact list: a hypothesis to assess against the '
             'captured evidence, never a verified fact about the business; never present it as a fact, never say a '
             'list or recommendation suggested it):']
    if packages:
        lines.append(f'- Primary package: {packages[0]} - {PACKAGES[packages[0]]}. Focus the proposal on it when '
                     'the evidence supports it.')
    if len(packages) > 1:
        lines.append('- Secondary packages in priority order, only where the evidence makes them relevant: '
                     + '; '.join(f'{p} ({PACKAGES[p]})' for p in packages[1:]) + '.')
    if mockup:
        lines.append(f'- Product/workflow to visualise: {mockup}'
                     + (f' - {MOCKUP_TYPES[mockup]}' if mockup in MOCKUP_TYPES else '') + '.')
    lines.append({
        'brief': '- Choose the product, features and screens from this recommendation unless the captured evidence '
                 'clearly points elsewhere; then follow the evidence and explain the choice in the justification.',
        'design': '- Desktop and mobile show the same concept (this product/workflow, as the brief defines it), as an '
                  'original design for this business: its own vocabulary, look and workflow, never a template.',
        'email': '- The email proposes the primary concept only; mention a secondary package in at most one short '
                 'clause, and only when the evidence makes it relevant.',
    }[stage])
    return '\n'.join(lines) + '\n\n'
