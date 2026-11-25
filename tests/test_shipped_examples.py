"""The fictional files a new installation starts from: the email contacts CSV, the editable email template and the
business identity template. They must be recognized and validated by the same rules the dashboard and the CLI use, and
the template must refuse to be used until its placeholder sentence is replaced."""
import json
from pathlib import Path

import pytest

from app import email_templates, identity, importer, personalization

PROJECT = Path(__file__).resolve().parents[1]
REPLACEMENT = 'We repair and service commercial ovens, usually on the same day.'


def rows():
    _, reader = importer.read_csv(PROJECT / 'examples/email-contacts.example.csv')
    columns = importer.recognize_columns(reader.fieldnames)
    assert set(columns) == set(reader.fieldnames)  # every column is recognized without a mapping
    return [importer.parse_row(row, columns) for row in reader]


def template():
    return json.loads((PROJECT / 'examples/email-template.example.json').read_text(encoding='utf-8'))


def test_the_sample_csv_uses_reserved_example_addresses_and_every_row_parses():
    parsed = rows()
    assert len(parsed) == 4
    for data, _, _ in parsed:
        assert data['email_key'].rsplit('@', 1)[1].split('.')[-2] == 'example'
        assert 'SYNTHETIC EXAMPLE' in data['company']


def test_the_example_template_cannot_be_used_until_its_placeholder_is_replaced():
    with pytest.raises(email_templates.TemplateInvalid, match='REPLACE'):
        email_templates.validate(template(), identity.load())
    filled = template()
    filled['body'] = '\n\n'.join(REPLACEMENT if part.startswith('REPLACE') else part
                                 for part in filled['body'].split('\n\n'))
    normalized, _ = email_templates.validate(filled, identity.load())
    me = identity.load()
    rendered = []
    for data, _, curated in parsed_contacts():
        values = {'company': personalization.company_name(data['company']),
                  'first_name': personalization.first_name(data.get('contact_name')),
                  'industry': personalization.industry_phrase(data.get('industry')),
                  'location': ', '.join(x for x in ((curated or {}).get('city', ''), (curated or {}).get('state', ''))
                                        if x),
                  'opening_line': (curated or {}).get('opening_line', '')}
        result = email_templates.render(normalized, values, me, industry=data.get('industry') or '')
        assert result['missing'] == [] and result['problems'] == [], result
        rendered.append(result)
    assert [r['variant'] for r in rendered] == ['default', 'contractors', 'default', 'default']
    assert rendered[0]['body'].startswith('Hi Jordan,') and 'Springfield, Illinois' in rendered[0]['body']
    assert rendered[3]['body'].startswith('Hello Example Garden Center')  # "Office" is not a personal name
    assert REPLACEMENT in rendered[2]['body'] and 'regional trade fair' in rendered[2]['body']
    assert all(me.sign_off not in r['body'] for r in rendered)  # the closing is added automatically


def parsed_contacts():
    return rows()


def test_the_business_template_starts_with_a_neutral_subject_and_placeholders_that_block_use(tmp_path, monkeypatch):
    example = json.loads((PROJECT / 'config/business.example.json').read_text(encoding='utf-8'))
    assert example['subject_template'] == 'A quick question for {business_name}'
    path = tmp_path / 'business.json'
    path.write_text(json.dumps(example), encoding='utf-8')
    monkeypatch.setenv('OUTREACH_BUSINESS_CONFIG', str(path))
    with pytest.raises(identity.IdentityMissing, match='placeholder'):
        identity.load()
    filled = {**example, 'business_name': 'Lakeside Oven Service', 'website': 'https://ovens.example.net',
              'sender_name': 'Riley Example', 'sender_email': 'riley@ovens.example.net'}
    filled.pop('positioning')  # optional: only the AI-assisted mode uses it
    path.write_text(json.dumps(filled), encoding='utf-8')
    me = identity.load()
    assert email_templates.generic_starter(me)['subject'] == 'A quick question for {{company}}'
    assert me.phone == '' and 'Lakeside Oven Service' in me.contact_text
