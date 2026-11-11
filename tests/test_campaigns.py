import json
from pathlib import Path
import uuid

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import inspect, select, text
from typer.testing import CliRunner

from app import campaigns as cp, concepts, materialization as m, message_review as mr, schema as s
from app import gmail_delivery as g, gmail_mailbox as box
from app.capture import select_pilot, enqueue_captures
from app.cli import app
from app.config import Settings
from app.db import make_engine, migrate
from app.gmail_api import GmailAPI
from app.importer import import_csv
from app.policy import blocked_reasons, record_eligibility, suppress
from app.reports import make_report
from test_concepts import concept, pilot, snapshot
from test_materialization import approved_package, configured
from test_gmail import ScriptedGmail


def commercial(db, root, name='fr-ca', countries=('FR','CA')):
    return cp.create_campaign(db,name,list(countries),'Operator','Reviewed market targeting, not contact eligibility',root=root)


@pytest.mark.parametrize('country,targets,allowed',[
    ('US',['US'],True),('FR',['FR','CA'],True),('CA',['FR','CA'],True),
    ('US',['FR'],False),('FR',['US'],False),('', ['FR','US'],False)])
def test_campaign_targeting_is_separate_from_contact_eligibility(db,approved_package,configured,tmp_path,country,targets,allowed):
    package,lead = approved_package
    cp.record_geography(db,lead['email'],country,'Operator','Synthetic geography evidence',root=tmp_path)
    commercial(db,tmp_path,countries=targets)
    ready = m.email_readiness(db,package['package_id'],package['approval_id'],configured,campaign='fr-ca',root=tmp_path)
    assert ready['materialization_ready'] is allowed
    assert ('country_outside_campaign' in ready['local_blockers']) is (not allowed)
    with db.begin() as conn:
        conn.execute(s.eligibility.update().values(decision='unknown'))
    ready = m.email_readiness(db,package['package_id'],package['approval_id'],configured,campaign='fr-ca',root=tmp_path)
    # No separate assessment is needed for a valid address; targeting still decides.
    assert not any(b.startswith('contact_eligibility') for b in ready['local_blockers'])
    assert ('country_outside_campaign' in ready['local_blockers']) is (not allowed)
    with db.begin() as conn:
        conn.execute(s.eligibility.update().values(decision='held',reason='Asked not to be contacted'))
    ready = m.email_readiness(db,package['package_id'],package['approval_id'],configured,campaign='fr-ca',root=tmp_path)
    assert 'contact_eligibility_held' in ready['local_blockers']


@pytest.mark.parametrize('country',['FR','CA',''])
def test_concept_source_integrity_has_no_commercial_country_requirement(db,concept,tmp_path,country):
    spec,_ = concept
    with db.begin() as conn:
        conn.execute(s.leads.update().where(s.leads.c.id == spec['lead_id']).values(country=country))
    before = snapshot(db)
    package = concepts.generate_preview(db,spec,root=tmp_path)
    assert package['state'] == 'pending_review' and snapshot(db) == before


def test_settings_and_explicit_campaigns_preserve_legacy_us_default(db,tmp_path,monkeypatch):
    monkeypatch.setenv('SEND_MODE','dry-run')
    monkeypatch.setenv('ACTIVE_COUNTRIES','FR,CA')
    assert Settings.load().active_countries == {'FR','CA'}
    with db.connect() as conn:
        assert cp.campaign_policy(conn,'existing-campaign')['target_countries'] == ['US']
        assert cp.campaign_policy(conn,None,{'FR','CA'})['target_countries'] == ['CA','FR']
    for value in ['', '*', 'FR,,CA', 'France', 'U1']:
        monkeypatch.setenv('ACTIVE_COUNTRIES',value)
        with pytest.raises(ValueError): Settings.load()


def test_capture_and_report_use_campaign_targets_and_geography_corrections(db,pilot,tmp_path):
    commercial(db,tmp_path,countries=['FR'])
    with db.connect() as conn:
        leads = conn.execute(select(s.leads)).mappings().all()
    for lead in leads:
        cp.record_geography(db,lead['email'],'FR','Operator','Synthetic country correction',root=tmp_path)
    assert len(select_pilot(db,pilot,campaign='fr-ca')) == 3
    assert len(enqueue_captures(db,pilot,campaign='fr-ca')) == 3
    with pytest.raises(ValueError,match='target countries'):
        select_pilot(db,pilot)  # The unchanged default USA pilot does not select FR.
    report = Path(make_report(db,tmp_path/'review.html',campaign='fr-ca')).read_text()
    assert '<b>FR</b>Campaign targeting' in report and 'FR / REVISION' in report


def test_geography_correction_survives_reimport_and_invalidates_final_review(db,approved_package,configured,tmp_path,pilot):
    package,lead = approved_package
    commercial(db,tmp_path,countries=['US','FR'])
    made = m.materialize_email(db,package['package_id'],package['approval_id'],configured,campaign='fr-ca',root=tmp_path)
    view = mr.revision_view(db,made['outbox_id'],root=tmp_path)
    approval = mr.record_final_review(db,made['outbox_id'],view['revision_id'],view['final_message_sha256'],
        view['revision_sha256'],'approved','Reviewer','Synthetic',root=tmp_path)
    assert approval['final_approval_usable']
    correction = cp.record_geography(db,lead['email'],'FR','Operator','Evidence',root=tmp_path)
    assert not mr.revision_view(db,made['outbox_id'],root=tmp_path)['final_approval_usable']
    import_csv(db,pilot)
    with db.connect() as conn:
        imported = conn.execute(select(s.leads).where(s.leads.c.id == lead['id'])).mappings().one()
        assert imported['country'] == 'US'  # Historical import has not been rewritten.
        assert cp.effective_geography(conn,imported)['country'] == 'FR'
    with pytest.raises(ValueError,match='changed'):
        cp.record_geography(db,lead['email'],'','Operator','Missing evidence',root=tmp_path)
    cp.record_geography(db,lead['email'],'','Operator','Country unverified',previous_id=correction['id'],root=tmp_path)
    assert 'country_outside_campaign' in mr.revision_view(db,made['outbox_id'],root=tmp_path)['readiness']['local_blockers']


@pytest.fixture
def owner_integration(db,tmp_path,monkeypatch):
    if db.dialect.name != 'sqlite':
        pytest.skip('Owner Gmail integration is deliberately SQLite-only')
    monkeypatch.setenv('SEND_MODE','dry-run')
    config = {'version':1,'database':str(Path(db.url.database).resolve()),'artifact_root':str(tmp_path.resolve()),
        'sender_email':'hello@northwind.example.org','mailbox_email':'hello@northwind.example.org',
        'recipient_allowlist':[f'contact{i}@business{i}.com' for i in range(3)],'campaign':'owner-check','lifetime_limit':1,
        'window_limit':1,'window_seconds':3600,'poll_max_age_seconds':300,'evidence_kind':'mocked-api'}
    g.initialize_integration(db,config,root=tmp_path)
    cp.create_campaign(db,'owner-check',[],'Operator','Noncommercial mailbox tests',purpose='owner_test',root=tmp_path)
    return config


@pytest.fixture
def owner_case(owner_integration,approved_package,configured,db,tmp_path):
    package,lead = approved_package
    # No global commercial eligibility is bestowed by test ownership consent.
    with db.begin() as conn:
        conn.execute(s.eligibility.update().where(s.eligibility.c.lead_id == lead['id']).values(decision='unknown'))
    cp.record_geography(db,lead['email'],'','Operator','No verified location; not inferred from fixture',root=tmp_path)
    args = dict(campaign='owner-check',recipient=lead['email'],package_id=package['package_id'],
        package_manifest_sha256=package['manifest_sha256'],sender_config=configured,
        reviewer='Owner',ownership_evidence='Explicit mailbox ownership and permission for this synthetic test',noncommercial=True)
    consent = cp.record_owner_test_review(db,**args,root=tmp_path)
    return package,lead,args,consent


def owner_materialize(db,case,configured,root):
    return m.materialize_email(db,case[0]['package_id'],case[0]['approval_id'],configured,campaign='owner-check',root=root)


@pytest.mark.parametrize('db',['sqlite'],indirect=True)
def test_owner_test_unknown_country_uses_scoped_consent_not_commercial_eligibility(db,owner_case,configured,tmp_path,pilot):
    made = owner_materialize(db,owner_case,configured,tmp_path)
    assert made['created']
    view = mr.revision_view(db,made['outbox_id'],root=tmp_path)
    assert view['final_review_ready'] and not view['final_approval_usable']
    assert view['provenance']['targeting']['geography']['country'] == ''
    with db.connect() as conn:
        assert conn.execute(select(s.eligibility.c.decision).where(s.eligibility.c.lead_id == owner_case[1]['id'])).scalar_one() == 'unknown'
        assert conn.execute(select(s.gmail_authorizations)).first() is None
        assert blocked_reasons(conn,owner_case[1])  # Commercial geography AND eligibility still block.
    assert m.email_readiness(db,owner_case[0]['package_id'],owner_case[0]['approval_id'],configured,
        campaign='unrelated',root=tmp_path)['local_blockers']
    with pytest.raises(ValueError,match='does not authorize website capture'):
        select_pilot(db,pilot,campaign='owner-check')


@pytest.mark.parametrize('mutation',['held','email_suppression','domain_suppression','reply_hold','revoked','recipient',
                                    'lead_revision','sender','package','tampered_authorization','campaign','unknown_attempt'])
@pytest.mark.parametrize('db',['sqlite'],indirect=True)
def test_owner_test_stops_and_exact_bindings_remain_required(db,owner_case,configured,tmp_path,mutation):
    package,lead,args,consent = owner_case
    if mutation == 'held':
        record_eligibility(db,lead['email'],'held','Stop','Evidence','Reviewer')
    elif mutation == 'email_suppression':
        suppress(db,lead['email'],'Stop')
    elif mutation == 'domain_suppression':
        suppress(db,lead['domain'],'Stop','domain')
    elif mutation == 'reply_hold':
        with db.begin() as conn:
            event_id = str(uuid.uuid4())
            conn.execute(s.gmail_mailbox_messages.insert().values(id=event_id,provider_id='reply1',content_sha256='0'*64,
                resource_json='{}',classification='reply',reason='Fixture',received_at=1))
            conn.execute(s.gmail_contact_holds.insert().values(email_key=lead['email_key'],lead_id=lead['id'],
                event_id=event_id,reason='Reply',created_at=1))
    elif mutation == 'revoked':
        cp.record_owner_test_review(db,**args,decision='revoked',previous_id=consent['id'],root=tmp_path)
    elif mutation in {'recipient','lead_revision'}:
        changes = {'email':'other@business0.com','email_key':'other@business0.com'} if mutation == 'recipient' else {'revision':2}
        with db.begin() as conn:conn.execute(s.leads.update().where(s.leads.c.id == lead['id']).values(**changes))
    elif mutation == 'sender':
        configured = {**configured,'postal_address':'Another synthetic footer'}
    elif mutation == 'package':
        concepts.record_review(package['package_id'],'changes_requested','Reviewer','No approval',package['manifest_sha256'],tmp_path)
    elif mutation == 'tampered_authorization':
        with db.begin() as conn:conn.execute(s.owner_test_reviews.update().values(record_sha256='0'*64))
    elif mutation == 'campaign':
        with db.begin() as conn:conn.execute(s.campaign_targeting.update().values(record_sha256='0'*64))
    else:
        from app.outbox import save_draft, reserve_attempt
        other = save_draft(db,lead['id'],lead['email'],'earlier',0,'Subject','Body')
        with db.begin() as conn:conn.execute(s.outbox.update().where(s.outbox.c.id == other).values(state='ready'))
        reserve_attempt(db,other)
    made = owner_materialize(db,owner_case,configured,tmp_path)
    assert not made['created'] and made['state'] == 'blocked'


@pytest.mark.parametrize('change',['noncommercial','missing_evidence','unlisted','commercial'])
@pytest.mark.parametrize('db',['sqlite'],indirect=True)
def test_owner_registration_requires_explicit_valid_scope(db,owner_case,tmp_path,change):
    args = dict(owner_case[2]); args['previous_id'] = owner_case[3]['id']
    if change == 'noncommercial':args['noncommercial'] = False
    if change == 'missing_evidence':args['ownership_evidence'] = ''
    if change == 'unlisted':args['recipient'] = 'outside@fixture.test'
    if change == 'commercial':args['campaign'] = 'real-outreach'
    before = snapshot(db)
    with pytest.raises(ValueError):cp.record_owner_test_review(db,**args,root=tmp_path)
    assert snapshot(db) == before


@pytest.mark.parametrize('db',['sqlite'],indirect=True)
def test_owner_revocation_blocks_already_approved_dispatch_before_reservation(db,owner_case,configured,tmp_path):
    made = owner_materialize(db,owner_case,configured,tmp_path)
    view = mr.revision_view(db,made['outbox_id'],root=tmp_path)
    view = mr.record_final_review(db,made['outbox_id'],view['revision_id'],view['final_message_sha256'],
        view['revision_sha256'],'approved','Owner','Approved synthetic test',root=tmp_path)
    auth = g.authorize_test(db,made['outbox_id'],view['revision_id'],view['revision_sha256'],view['final_message_sha256'],
        view['review_record']['id'],'Owner','Mock test send permission',root=tmp_path)
    service = ScriptedGmail(); api = GmailAPI(service,enabled=True,mocked=True)
    g.set_controls(db,enabled=True,paused=False,root=tmp_path)
    box.poll_mailbox(db,api,tmp_path); box.poll_mailbox(db,api,tmp_path)
    cp.record_owner_test_review(db,**owner_case[2],decision='revoked',previous_id=owner_case[3]['id'],root=tmp_path)
    with pytest.raises(ValueError):g.dispatch(db,made['outbox_id'],auth['authorization_id'],str(uuid.uuid4()),api,tmp_path)
    assert not mr.revision_view(db,made['outbox_id'],root=tmp_path)['final_approval_usable']
    with db.connect() as conn:assert conn.execute(select(s.attempts)).first() is None


@pytest.mark.parametrize('db',['sqlite'],indirect=True)
def test_owner_test_mock_dispatch_keeps_single_attempt_and_lifetime_quota(db,owner_case,configured,tmp_path):
    made = owner_materialize(db,owner_case,configured,tmp_path)
    view = mr.revision_view(db,made['outbox_id'],root=tmp_path)
    view = mr.record_final_review(db,made['outbox_id'],view['revision_id'],view['final_message_sha256'],
        view['revision_sha256'],'approved','Owner','Synthetic content',root=tmp_path)
    auth = g.authorize_test(db,made['outbox_id'],view['revision_id'],view['revision_sha256'],view['final_message_sha256'],
        view['review_record']['id'],'Owner','Mock submission only',root=tmp_path)
    service = ScriptedGmail(); api = GmailAPI(service,enabled=True,mocked=True)
    g.set_controls(db,enabled=True,paused=False,root=tmp_path)
    box.poll_mailbox(db,api,tmp_path); box.poll_mailbox(db,api,tmp_path)
    request_id = str(uuid.uuid4())
    first = g.dispatch(db,made['outbox_id'],auth['authorization_id'],request_id,api,tmp_path)
    assert first['state'] == 'accepted' and first['real_emails_sent'] == 0
    assert g.dispatch(db,made['outbox_id'],auth['authorization_id'],request_id,api,tmp_path)['state'] == 'accepted'
    assert len([call for call in service.calls if call[:2] == ('messages','send')]) == 1
    second = m.materialize_email(db,owner_case[0]['package_id'],owner_case[0]['approval_id'],configured,
                                 campaign='owner-check',step=1,root=tmp_path)
    view2 = mr.revision_view(db,second['outbox_id'],root=tmp_path)
    view2 = mr.record_final_review(db,second['outbox_id'],view2['revision_id'],view2['final_message_sha256'],
        view2['revision_sha256'],'approved','Owner','Second mock only',root=tmp_path)
    auth2 = g.authorize_test(db,second['outbox_id'],view2['revision_id'],view2['revision_sha256'],view2['final_message_sha256'],
        view2['review_record']['id'],'Owner','Mock limit test',root=tmp_path)
    with pytest.raises(ValueError,match='limits exhausted'):
        g.dispatch(db,second['outbox_id'],auth2['authorization_id'],str(uuid.uuid4()),api,tmp_path)
    with db.connect() as conn:
        assert len(conn.execute(select(s.attempts)).all()) == len(conn.execute(select(s.gmail_attempts)).all()) == 1


def test_campaign_immutability_and_no_retrofit_of_existing_history(db,approved_package,configured,tmp_path):
    first = commercial(db,tmp_path)
    assert commercial(db,tmp_path) == first
    with pytest.raises(ValueError,match='immutable'):commercial(db,tmp_path,countries=['US'])
    made = m.materialize_email(db,approved_package[0]['package_id'],approved_package[0]['approval_id'],configured,root=tmp_path)
    assert made['created']
    with pytest.raises(ValueError,match='retrofit'):commercial(db,tmp_path,name='offline-preview')


def test_additive_migration_preserves_legacy_and_refuses_audit_loss(tmp_path,csv_file,lead):
    engine = make_engine('sqlite:///'+str(tmp_path/'legacy.db'))
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root/'alembic.ini'));cfg.set_main_option('script_location',str(root/'migrations'))
    try:
        with engine.begin() as conn:
            cfg.attributes['connection'] = conn;command.upgrade(cfg,'g20261023')
        import_csv(engine,csv_file([lead]))
        with engine.connect() as conn:
            names = [n for n in inspect(conn).get_table_names() if n != 'alembic_version']
            before = {n:conn.execute(text('SELECT * FROM "'+n+'" ORDER BY 1')).all() for n in names}
            assert cp.campaign_policy(conn,'legacy')['target_countries'] == ['US']
        migrate(engine)
        with engine.connect() as conn:
            assert {n:conn.execute(text('SELECT * FROM "'+n+'" ORDER BY 1')).all() for n in names} == before
        commercial(engine,tmp_path)
        with pytest.raises(ValueError,match='must not be discarded'):
            with engine.begin() as conn:
                cfg.attributes['connection'] = conn;command.downgrade(cfg,'g20261023')
    finally:engine.dispose()


def test_campaign_cli_explicit_database_and_invalid_config(db,tmp_path,monkeypatch):
    if db.dialect.name != 'sqlite':pytest.skip('Explicit local-path CLI is SQLite-only; library supports PostgreSQL')
    monkeypatch.setenv('SEND_MODE','dry-run')
    monkeypatch.setenv('DATABASE_URL','sqlite:///'+str(tmp_path/'never-created.db'))
    config = tmp_path/'campaign.json'
    config.write_text(json.dumps(dict(campaign='canada',target_countries=['CA'],reviewer='Operator',evidence='Synthetic')))
    import app.cli as cli
    monkeypatch.setattr(cli,'ROOT',tmp_path)  # The command's project folder (its review-dispatch lock).
    result = CliRunner().invoke(app,['campaign-create','--config',str(config),'--database',str(db.url.database)])
    assert result.exit_code == 0,result.output
    assert json.loads(result.stdout)['target_countries'] == ['CA'] and not (tmp_path/'never-created.db').exists()
