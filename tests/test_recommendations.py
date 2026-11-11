"""Optional contact-list recommendations (suggested_packages, mockup_type): CSV import, versioning without a new
contact revision, dashboard display, and their path into the brief, design and email prompts (manual and automatic).
Synthetic data only."""
import json

import pytest
from sqlalchemy import select

from app import mailer, recommendations as rec, schema as s
from app.dashboard_views import reading
from test_ai_mockups import FakeProvider, brief, email
from test_automation import CAMPAIGN, CLOCK, POLICY, clock, drive, world  # noqa: F401 - fixtures
from test_dashboard_workflow import board, run  # noqa: F401 - fixture
from test_html_mockups import LITE, brief_revision, html_ai, html_design, mockups  # noqa: F401 - fixture
from test_mailer import EMAILS, ATTESTATION, ledger, lead_rows, query, write_csv  # noqa: F401 - fixture
from test_visual_email import fonts  # noqa: F401 - fixture


def recommend(ledger, tmp_path, email_address, packages, mockup, name='recommend.csv'):
    """A contacts CSV with the two optional columns (the template's header names)."""
    import csv
    rows = [{'company': r['company'], 'email': r['email'], 'suggested_packages': packages, 'mockup_type': mockup}
            for r in lead_rows() if r['email'] == email_address]
    path = tmp_path / name
    with path.open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=['company', 'email', 'suggested_packages', 'mockup_type'])
        writer.writeheader()
        writer.writerows(rows)
    return mailer.import_leads(ledger.path, path)


def test_package_names_are_exact_and_ordered_and_mockup_types_are_simple_names():
    assert rec.parse_packages('CRM + AI automation | Growth web + SEO') == ['CRM + AI automation', 'Growth web + SEO']
    assert rec.parse_packages('  ') == [] and rec.parse_mockup_type('') is None
    for bad in ('CRM', 'Growth web + SEO | Growth web + SEO', 'crm + ai automation'):
        with pytest.raises(ValueError, match='exact package names'):
            rec.parse_packages(bad)
    assert rec.parse_mockup_type('crm_workspace') == 'crm_workspace'
    with pytest.raises(ValueError, match='mockup_type'):
        rec.parse_mockup_type('CRM workspace!')
    assert rec.prompt_block(None, 'brief') == ''


def test_import_versions_recommendations_without_a_new_contact_revision(ledger, tmp_path):
    before = {r['email_key']: (r['revision'], r['id']) for r in query(ledger, select(s.leads))}
    eligibility = {r['lead_id']: r['decision'] for r in query(ledger, select(s.eligibility))}
    result = recommend(ledger, tmp_path, EMAILS[0], 'CRM + AI automation | Growth web + SEO', 'crm_workspace')
    assert result['updated'] == 1 and result['errors'] == []
    lead_id = before[EMAILS[0]][1]
    with reading(ledger.path) as (conn, _):
        current = rec.current(conn, lead_id)
    assert current['suggested_packages'] == ['CRM + AI automation', 'Growth web + SEO']
    assert current['mockup_type'] == 'crm_workspace'
    after = {r['email_key']: r['revision'] for r in query(ledger, select(s.leads))}
    assert after[EMAILS[0]] == before[EMAILS[0]][0]  # contact data unchanged: same revision
    assert {r['lead_id']: r['decision'] for r in query(ledger, select(s.eligibility))} == eligibility  # no reset
    # A blank cell keeps the earlier value; a new value is a new version.
    recommend(ledger, tmp_path, EMAILS[0], '', 'operations_dashboard', 'second.csv')
    with reading(ledger.path) as (conn, _):
        current = rec.current(conn, lead_id)
    assert current['suggested_packages'] == ['CRM + AI automation', 'Growth web + SEO']
    assert current['mockup_type'] == 'operations_dashboard' and current['source_file'] == 'second.csv'
    # The same values again: nothing new to record.
    assert recommend(ledger, tmp_path, EMAILS[0], '', 'operations_dashboard', 'third.csv')['duplicate'] == 1
    # An unknown package name is a row error with the exact names; other rows are unaffected.
    bad = recommend(ledger, tmp_path, EMAILS[1], 'CRM', '', 'bad.csv')
    assert bad['errors'] and 'exact package names' in bad['errors'][0]['error']


def test_existing_csvs_without_the_columns_still_import(ledger, tmp_path):
    result = mailer.import_leads(ledger.path, write_csv(tmp_path / 'plain.csv', lead_rows()),
                                 attestation=ATTESTATION, attested_by='Synthetic operator')
    assert result['errors'] == []
    with reading(ledger.path) as (conn, _):
        assert rec.history(conn) == {}


def prompts(provider):
    return [c['system'] + ' '.join(p.get('text', '') for p in c['parts']) for c in provider.calls]


def test_the_recommendation_reaches_the_brief_design_and_email_prompts(html_ai, ledger, tmp_path):
    client, holder, lead, page = html_ai
    # Blank: automatic choice from the evidence, no recommendation in the prompt.
    generation = brief_revision(client, holder, lead, page)
    assert not any('CAMPAIGN RECOMMENDATION' in text for text in prompts(holder['provider']))
    email_address = next(r['email_key'] for r in query(ledger, select(s.leads)) if r['id'] == lead)
    recommend(ledger, tmp_path, email_address, 'Commerce + CRM | AI SEO + content', 'storefront_and_crm')
    listed = next(x for x in client.get('/api/leads')['leads'] if x['id'] == lead)
    assert listed['recommendation']['suggested_packages'] == ['Commerce + CRM', 'AI SEO + content']
    holder['provider'] = FakeProvider([brief(page)], served=LITE)
    made = run(client, '/api/ai/concepts', {'stage': 'brief', 'lead_id': lead, 'evidence_ids': [page],
                                            'solution': 'A guided quote request for their equipment ranges.'})
    text = prompts(holder['provider'])[0]
    assert 'Primary package: Commerce + CRM' in text and 'AI SEO + content' in text and 'storefront_and_crm' in text
    assert 'hypothesis to assess against the captured evidence' in text
    generation, number = made['result']['generation_id'], made['result']['revision']
    stored = client.get(f'/api/ai/concepts/{generation}/{number}')['request']['recommendation']
    assert stored['suggested_packages'] == ['Commerce + CRM', 'AI SEO + content'] and stored['mockup_type'] == 'storefront_and_crm'
    holder['provider'] = FakeProvider([html_design()], served=LITE)
    designed = mockups(client, generation, lead, parent=number)
    design_text = prompts(holder['provider'])[0]
    assert 'Primary package: Commerce + CRM' in design_text and 'Desktop and mobile show the same concept' in design_text
    holder['provider'] = FakeProvider([email(page)], served=LITE)
    run(client, '/api/ai/concepts', {'stage': 'email', 'lead_id': lead, 'generation_id': generation,
                                     'parent_revision': designed['result']['revision']})
    email_text = prompts(holder['provider'])[0]
    assert 'Primary package: Commerce + CRM' in email_text and 'proposes the primary concept only' in email_text


def test_the_automatic_pipeline_uses_the_recommendation_without_any_approval(world, tmp_path):
    ledger = world['ledger']
    recommend(ledger, tmp_path, EMAILS[0], 'Operations ERP pilot', 'operations_dashboard')
    dashboard, client = world['start']()
    client.post('/api/automation', {**POLICY, 'lead_ids': [world['leads'][EMAILS[0]]]})
    client.post(f'/api/automation/{CAMPAIGN}/start', {'operator': 'Synthetic owner', 'resume_mailer': True})
    drive(dashboard, 2_000_000_000.0)
    texts = prompts(world['provider'])
    assert len(texts) == 3 and all('Primary package: Operations ERP pilot' in t and 'operations_dashboard' in t
                                   for t in texts)
    assert ledger.box.recipients() == [EMAILS[0]]
    view = client.get('/api/automation')
    assert view['recommendations'][world['leads'][EMAILS[0]]]['mockup_type'] == 'operations_dashboard'
