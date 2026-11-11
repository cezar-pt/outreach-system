"""The mailer ledger continues a closed synthetic pilot lineage without changing it."""
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from app import mailer, pilot_activation as p, schema as s
from app.adoption_inventory import sha
from app.db import make_engine
from app.policy import suppress
from test_gmail import db, integration, ready, api, service, draft, approved_package, configured, concept, pilot
from test_pilot_activation import build
from test_pilot_lifecycle import approve, first_inputs, requested_item, run, signed_sender, successor_inputs, transport_for

LIMITS = {'version': 1, 'evidence_kind': 'mocked-api', 'daily_limit': 20, 'window_limit': 1, 'window_seconds': 120,
          'poll_max_age_seconds': 120}


def test_ledger_carries_forward_stops_attempts_checkpoint_and_events(db, ready, api, service, approved_package,
                                                                     tmp_path, monkeypatch):
    _, base, _, _, protected = build(db, ready, api, service, approved_package, tmp_path, monkeypatch, create=False)
    sender = signed_sender(tmp_path)
    inputs = first_inputs(base, sender, approve(tmp_path, requested_item(sender)))
    first = p.start(inputs, 'self-test-1', tmp_path)
    engine = p.open_context(first['database'], tmp_path)
    try:
        suppress(engine, 'new-stop@example.org', 'Synthetic stop recorded during the first pilot')
    finally:
        engine.dispose()
    with pytest.raises(ValueError, match='mailer_pilot_context_open'):
        mailer.create(LIMITS, tmp_path)
    assert run(first['database'], tmp_path, transport_for('102'))['closed']['outcome'] == 'accepted'
    closed = next(x for x in p.ledger(tmp_path) if x['kind'] == 'close')
    with pytest.raises(ValueError, match='namespace_mismatch'):
        mailer.create({**LIMITS, 'evidence_kind': 'gmail-controlled-test'}, tmp_path)

    created = mailer.create(LIMITS, tmp_path)
    assert created['paused'] and not created['enabled'] and created['mailbox']['history_id'] == '102'
    assert created['limits'] == {k: LIMITS[k] for k in mailer.LIMITS}
    path = mailer.default_database(tmp_path)
    record = mailer.manifest(path)
    assert record['predecessor']['context'] == 'self-test-1' and record['checkpoint']['history_id'] == '102'
    assert record['source_sha256'] == closed['database_sha256'] == sha(tmp_path / first['database'])
    engine = make_engine('sqlite:///' + str(path))
    try:
        with engine.connect() as conn:
            targets = set(conn.execute(select(s.suppressions.c.target)).scalars())
            assert {'new-stop@example.org', 'stopped@historical.example.com'} <= targets
            assert conn.execute(select(s.attempts.c.state)).scalars().all() == ['accepted']
            config = json.loads(conn.execute(select(s.gmail_control.c.config_json)).scalar_one())
            assert config['version'] == 3 and config['purpose'] == mailer.PURPOSE
            events = conn.execute(select(s.mailer_events.c.event_id)).scalars().all()
            assert len(events) == len(record['copied_events'])  # Event copying itself: test_mailer.
            assert {x['path'] for x in record['runtimes']} and all(sha(tmp_path / x['path']) == x['sha256'] for x in record['runtimes'])
    finally:
        engine.dispose()
    # The pilot path cannot start from the now-stale lineage, and nothing sealed changed.
    with pytest.raises(ValueError, match='pilot_mailer_ledger_exists'):
        p.start(successor_inputs(inputs, 'self-test-1', 'requested-self-test-2'), 'self-test-2', tmp_path)
    with pytest.raises(ValueError, match='mailer_ledger_exists'):
        mailer.create(LIMITS, tmp_path)
    assert sha(tmp_path / first['database']) == closed['database_sha256']
    assert all(sha(Path(file)) == pin for file, pin in protected.items())


def test_mailer_migration_keeps_every_existing_row_and_refuses_populated_downgrade(db, ready, api, tmp_path):
    from alembic import command
    from alembic.config import Config
    from app.adoption_inventory import database
    from app.db import migrate
    from test_gmail import dispatch
    dispatch(db, ready, api, tmp_path)
    suppress(db, 'kept@synthetic.example.com', 'Synthetic stop that must survive the migration')
    cfg = Config(str(Path(__file__).resolve().parents[1] / 'alembic.ini'))
    cfg.set_main_option('script_location', str(Path(__file__).resolve().parents[1] / 'migrations'))

    def move(revision, step=command.downgrade):
        with db.begin() as conn:
            cfg.attributes['connection'] = conn; step(cfg, revision)

    path = Path(db.url.database)
    tables = {'mailer_events', 'mailer_event_reviews', 'mailer_approvals', 'mailer_log'}
    move('k20261024')
    historical = database(path)
    assert historical['version'] == 'k20261024' and not tables & set(historical['rows'])
    assert all(historical['rows'][x] for x in ('leads', 'suppressions', 'send_attempts', 'gmail_attempts', 'gmail_control'))
    backup = migrate(db, backup=True)
    assert database(Path(backup)) == historical
    after = database(path)
    assert after['version'] == 'l20261026' and all(after['rows'][x] == [] for x in tables)
    old = lambda report: {k: v for k, v in report['rows'].items() if k not in tables | {'alembic_version'}}
    assert old(after) == old(historical)
    # An empty mailer schema downgrades to exactly the original rows; a used one refuses.
    move('k20261024')
    assert database(path)['rows'] == historical['rows']
    migrate(db)
    with db.begin() as conn:
        conn.execute(s.mailer_log.insert().values(id='synthetic', kind='init', detail_json='{}', created_at=1))
    with pytest.raises(ValueError, match='must not be discarded'):
        move('k20261024')
    assert database(path)['rows']['mailer_log'] and old(database(path)) == old(historical)
