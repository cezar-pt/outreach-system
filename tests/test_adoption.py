import json
from pathlib import Path
import sqlite3
import uuid

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from app.paths import portable
from app import adoption as a, gmail_delivery as g, schema as s
from app.adoption_inventory import database, inventory, sha
from app.cli import app
from app.db import make_engine, migrate, snapshot_sqlite
from app.gmail_api import GmailAPIError
from app.outbox import reserve_attempt
from app.gmail_stops import record_stop
from test_gmail_stops import stop_case
from test_gmail import db, integration, ready, api, service, draft, approved_package, configured, concept, pilot, dispatch
from test_signature import signed_config


def plan(root, db, extra=()):
    operational = root / 'op.db'
    if not operational.exists():
        engine = make_engine('sqlite:///' + str(operational))
        migrate(engine)
        engine.dispose()
    files = [operational, Path(db.url.database), *extra]
    for name in ('captures', 'concepts', 'concept-reviews', 'email-drafts'):
        files.extend(p for p in (root / 'output' / name).rglob('*') if p.is_file())
    manifest = root / 'protected.json'
    manifest.write_text(json.dumps({str(p): sha(p) for p in files}))
    return {'version': 1, 'operational_database': str(operational), 'preservation_manifests': [str(manifest)],
            'history_records': [], 'additional_databases': [], 'artifact_files': []}


@pytest.mark.parametrize('outcome', ['accepted', 'unknown', 'pending'])
def test_complete_bundle_preserves_stops_attempts_quota_and_blocks_dispatch(db, stop_case, ready, api, service, tmp_path, outcome):
    g.set_controls(db, enabled=True, paused=False, root=tmp_path)
    if outcome == 'unknown':
        def timeout(_): raise TimeoutError('Synthetic timeout')
        service.handlers[('messages', 'send')] = timeout
        with pytest.raises(GmailAPIError): dispatch(db, ready, api, tmp_path)
    else:
        dispatch(db, ready, api, tmp_path)
        if outcome == 'pending':
            # Synthetic crash fixture retaining the full reservation/snapshot.
            with db.begin() as conn:
                conn.execute(s.attempts.update().values(state='pending'))
                conn.execute(s.outbox.update().where(s.outbox.c.id == ready[0]['outbox_id']).values(state='pending'))
                conn.execute(s.gmail_attempts.update().values(result=None, finished_at=None, provider_message_id=None,
                    provider_thread_id=None, evidence_json=None, evidence_sha256=None))
    g.set_controls(db, enabled=False, paused=True, root=tmp_path)
    record_stop(db, {**stop_case, 'action': 'suppress'}, tmp_path)
    with db.begin() as conn: conn.execute(s.gmail_control.update().values(review_hold=1))
    spec = plan(tmp_path, db)
    original, calls = database(Path(db.url.database)), list(service.calls)
    report = a.rehearse(spec, 'ok', tmp_path)
    assert report['state'] == 'complete', report['errors']
    assert report['catalog']['reserved_quota_by_namespace'] == {'mocked-api': 1}
    assert report['source_files_unchanged'] and database(Path(db.url.database)) == original
    assert len(report['catalog']['stop_provenance']) == 4
    source = next(r for r in report['sources'] if r['path'] == portable(db.url.database, tmp_path))
    copied = make_engine('sqlite:///' + str(tmp_path / source['adopted_copy']))
    try:
        after = database(tmp_path / source['adopted_copy'])
        assert after['rows'] == original['rows']
        from app.policy import blocked_reasons
        with copied.connect() as conn:
            lead = conn.execute(select(s.leads).where(s.leads.c.id == stop_case['lead_id'])).mappings().one()
            reasons = blocked_reasons(conn, lead)
            assert any(r.startswith('Suppressed:') for r in reasons)
            assert any(r.startswith('Reply hold:') for r in reasons)
        with pytest.raises(ValueError, match='Reconcile'):
            reserve_attempt(copied, ready[0]['outbox_id'])
        with pytest.raises(ValueError, match='exact dedicated'):
            dispatch(copied, ready, api, tmp_path)
        config = {**integration_config(db), 'database': source['adopted_copy']}
        with pytest.raises(ValueError, match='refuses existing'):
            g.initialize_integration(copied, config, tmp_path)
    finally: copied.dispose()
    assert service.calls == calls
    repeated = a.rehearse(spec, 'ok', tmp_path)
    assert repeated['reused'] and repeated['pass'] == 1


def integration_config(db):
    with db.connect() as conn: return json.loads(conn.execute(select(s.gmail_control.c.config_json)).scalar_one())


def test_duplicate_histories_are_indexed_once_and_conflicts_block(db, ready, api, tmp_path):
    dispatch(db, ready, api, tmp_path)
    g.set_controls(db, enabled=False, paused=True, root=tmp_path)
    duplicate = tmp_path / 'archive.db'
    snapshot_sqlite(db.url.database, duplicate)
    spec = plan(tmp_path, db, [duplicate])
    result = a.rehearse(spec, 'same', tmp_path)
    assert result['state'] == 'complete', result['errors']
    assert result['catalog']['exact_overlaps'] > 0
    assert result['catalog']['reserved_quota_by_namespace'] == {'mocked-api': 1}
    assert len(result['catalog']['selected_partitions']) == 2  # Operational plus one Gmail history.
    with sqlite3.connect(duplicate) as conn: conn.execute("UPDATE send_attempts SET state='unknown'")
    spec = plan(tmp_path, db, [duplicate])
    conflict = a.rehearse(spec, 'conflict', tmp_path)
    assert conflict['state'] == 'blocked'
    assert any(e['kind'] == 'attempt_identity_conflict' for e in conflict['errors'])
    assert not list((tmp_path / conflict['report_path']).parent.rglob('adopted.json'))


@pytest.mark.parametrize('failure', ['missing', 'corrupt'])
def test_artifact_failures_are_explicit_and_do_not_touch_original_db(db, ready, tmp_path, failure):
    spec = plan(tmp_path, db)
    preserved = json.loads((tmp_path / 'protected.json').read_bytes())
    artifact = next(Path(p) for p in preserved if p.endswith('sources.json'))
    if failure == 'missing': artifact.unlink()
    else: artifact.write_text('corrupt synthetic artifact')
    original = sha(Path(db.url.database))
    report = a.rehearse(spec, failure, tmp_path)
    assert report['state'] == 'blocked'
    assert any('artifact' in e['kind'] or 'preserv' in e['kind'] for e in report['errors'])
    assert sha(Path(db.url.database)) == original


def test_migration_failure_restores_and_restart_retries_only_disposable_copies(db, tmp_path, monkeypatch):
    spec = plan(tmp_path, db)
    original_migrate = a.migrate
    def fail(engine):
        with engine.begin() as conn: conn.exec_driver_sql('DROP TABLE gmail_poll_runs')
        raise RuntimeError('Injected migration failure')
    monkeypatch.setattr(a, 'migrate', fail)
    report = a.rehearse(spec, 'recover', tmp_path)
    assert report['state'] == 'blocked' and all(r['verified'] for r in report['recovery'])
    assert all(database(tmp_path / r['snapshot']) == database(tmp_path / next(p['restored'] for p in report['recovery'] if p['source'] == r['source_id'])) for r in report['sources'])
    monkeypatch.setattr(a, 'migrate', original_migrate)
    restarted = a.rehearse(spec, 'recover', tmp_path)
    assert restarted['state'] == 'complete' and restarted['pass'] == 2
    assert (tmp_path / report['sources'][0]['adopted_copy']).exists()  # Failed evidence retained.


def test_interruption_restart_and_output_tamper(db, tmp_path, monkeypatch):
    spec = plan(tmp_path, db)
    original_snapshot = a.snapshot_sqlite
    calls = 0
    def interrupt(source, target):
        nonlocal calls
        calls += 1
        if calls == 2: raise KeyboardInterrupt()
        return original_snapshot(source, target)
    monkeypatch.setattr(a, 'snapshot_sqlite', interrupt)
    with pytest.raises(KeyboardInterrupt): a.rehearse(spec, 'restart', tmp_path)
    monkeypatch.setattr(a, 'snapshot_sqlite', original_snapshot)
    result = a.rehearse(spec, 'restart', tmp_path)
    assert result['state'] == 'complete' and result['pass'] == 2
    (tmp_path / result['sources'][0]['adopted_copy']).write_bytes(b'damaged disposable output')
    with pytest.raises(ValueError, match='output changed'): a.rehearse(spec, 'restart', tmp_path)


def test_inventory_missing_history_and_unowned_destination_are_blocked(db, tmp_path):
    spec = plan(tmp_path, db)
    record = tmp_path / 'historical.json'
    record.write_text(json.dumps({'database_checks': [{'path': str(tmp_path / 'missing-history.db')}]}))
    spec['history_records'] = [str(record)]
    report = a.rehearse(spec, 'missing', tmp_path)
    assert any(e['kind'] == 'missing_database' for e in report['errors'])
    target = tmp_path / 'output/adoption-rehearsals/original'
    target.mkdir()
    sentinel = target / 'original.txt'
    sentinel.write_text('Must survive')
    with pytest.raises(ValueError, match='not this rehearsal'): a.rehearse(spec, 'original', tmp_path)
    assert sentinel.read_text() == 'Must survive'
    with pytest.raises(ValueError, match='literal'): a.rehearse(spec, '../original', tmp_path)


def test_old_operational_schema_and_snapshot_wal(db, tmp_path):
    spec = plan(tmp_path, db)
    engine = make_engine('sqlite:///' + str(tmp_path / spec['operational_database']))
    config = Config(str(Path(__file__).resolve().parents[1] / 'alembic.ini'))
    config.set_main_option('script_location', str(Path(__file__).resolve().parents[1] / 'migrations'))
    with engine.begin() as conn:
        config.attributes['connection'] = conn
        command.downgrade(config, 'b20261022')
    engine.dispose()
    spec = plan(tmp_path, db)
    report = a.rehearse(spec, 'old', tmp_path)
    assert report['state'] == 'complete', report['errors']
    op = next(r for r in report['sources'] if r['identity'] == 'operational')
    assert op['before']['version'] == 'b20261022' and op['after']['version'] == 'l20261026'
    wal = tmp_path / 'wal.db'
    with sqlite3.connect(wal) as writer:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('CREATE TABLE fixture (id INTEGER)')
        writer.execute('INSERT INTO fixture VALUES (42)')
        writer.commit()
        copy = tmp_path / 'wal-copy.db'
        snapshot_sqlite(wal, copy)
        with sqlite3.connect(copy) as conn: assert conn.execute('SELECT id FROM fixture').fetchone() == (42,)


def test_cli_private_report_and_mock_real_namespaces_stay_distinct(db, tmp_path, monkeypatch):
    spec = plan(tmp_path, db)
    source = inventory(spec, tmp_path)['sources']
    gmail = next(s for s in source if s['evidence_kind'] == 'mocked-api')
    data = database(tmp_path / gmail['path'])
    indexed = a.catalog([(gmail, data), ({**gmail, 'identity': str(uuid.uuid4()), 'source_id': 'historical', 'evidence_kind': 'gmail-controlled-test'}, data)])
    assert len(indexed['selected_partitions']) == 2 and not indexed['conflicts']
    original = a.rehearse
    monkeypatch.setattr(a, 'rehearse', lambda spec, run, **kwargs: original(spec, run, tmp_path, **kwargs))
    file = tmp_path / 'inventory.json'
    file.write_text(json.dumps(spec))
    result = CliRunner().invoke(app, ['adoption-rehearse', '--manifest', str(file), '--run-id', 'cli'])
    assert result.exit_code == 0, result.output
    assert set(json.loads(result.stdout)) == {'state', 'sendable', 'report_path'}


def test_sources_in_destination_tree_and_linked_destination_are_rejected(db, tmp_path):
    spec = plan(tmp_path, db)
    base = tmp_path / 'output/adoption-rehearsals'
    base.mkdir(parents=True)
    source = base / 'original.db'
    snapshot_sqlite(db.url.database, source)
    spec['additional_databases'] = [str(source)]
    original = sha(source)
    with pytest.raises(ValueError, match='cannot be source'):
        a.rehearse(spec, 'guard', tmp_path)
    assert sha(source) == original
    with pytest.raises(ValueError, match='distinct'):
        snapshot_sqlite(source, source)
    # Existing hard links cannot be replaced by the exclusive snapshot primitive.
    link = tmp_path / 'linked.db'
    import os
    os.link(source, link)
    with pytest.raises(FileExistsError): snapshot_sqlite(source, link)
    assert sha(source) == original


def test_changed_sources_and_corrupt_audits_are_not_silently_reused(db, stop_case, tmp_path):
    record_stop(db, stop_case, tmp_path)
    spec = plan(tmp_path, db)
    result = a.rehearse(spec, 'sealed', tmp_path)
    assert result['state'] == 'complete', result['errors']
    with db.begin() as conn: conn.execute(s.gmail_stop_reviews.update().values(action='suppress'))
    with pytest.raises(ValueError, match='Sources changed'):
        a.rehearse(spec, 'sealed', tmp_path)
    spec = plan(tmp_path, db)
    result = a.rehearse(spec, 'audit', tmp_path)
    assert result['state'] == 'blocked'
    assert any('audit integrity' in e.get('detail', '') for e in result['errors'])


def test_conflicting_identity_provider_and_split_histories_block_catalog(db, ready, api, tmp_path):
    dispatch(db, ready, api, tmp_path)
    spec = plan(tmp_path, db)
    source = next(r for r in inventory(spec, tmp_path)['sources'] if r['evidence_kind'] == 'mocked-api')
    data = database(tmp_path / source['path'])
    import copy
    other = copy.deepcopy(data)
    other['rows']['leads'][0]['email_key'] = 'different@synthetic.example.com'
    other['rows']['send_attempts'][0]['id'] = str(uuid.uuid4())
    other['rows']['gmail_attempts'][0]['attempt_id'] = other['rows']['send_attempts'][0]['id']
    indexed = a.catalog([(source, data), ({**source, 'source_id': 'other'}, other)])
    kinds = {e['kind'] for e in indexed['conflicts']}
    assert {'lead_identity_conflict', 'provider_message_id_collision', 'request_id_collision', 'no_complete_history'} <= kinds
    mixed = a.catalog([(source, data), ({**source, 'evidence_kind': 'gmail-controlled-test'}, data)])
    assert any(e['kind'] == 'evidence_namespace_conflict' for e in mixed['conflicts'])


def test_signature_dependency_is_discovered_and_verified_without_private_artwork(db, approved_package, signed_config, tmp_path):
    from app.materialization import materialize_email
    materialize_email(db, approved_package[0]['package_id'], approved_package[0]['approval_id'], signed_config, root=tmp_path)
    spec = plan(tmp_path, db)  # Deliberately does not list signature files.
    result = a.rehearse(spec, 'signature', tmp_path)
    assert result['state'] == 'complete', result['errors']
    image = tmp_path / signed_config['signature']['path']
    assert result['inventory']['artifacts'][portable(image, tmp_path)] == signed_config['signature']['sha256']
    image.write_bytes(b'corrupt synthetic PNG')
    result = a.rehearse(spec, 'damaged', tmp_path)
    assert result['state'] == 'blocked'
    assert any(e['kind'] == 'artifact_missing_or_corrupt' and e['path'] == portable(image, tmp_path) for e in result['errors'])


@pytest.mark.parametrize('origin', ['history_record', 'integration_directory', 'preserved_history'])
def test_missing_control_identity_is_never_silently_excluded(db, ready, api, tmp_path, origin):
    if origin == 'preserved_history':
        dispatch(db, ready, api, tmp_path)
    archive = (tmp_path / 'output/gmail-integrations/archive/integration.db'
               if origin == 'integration_directory' else tmp_path / 'archive.db')
    snapshot_sqlite(db.url.database, archive)
    with sqlite3.connect(archive) as conn:
        if origin == 'preserved_history':
            conn.execute('DELETE FROM gmail_control')
        else:
            for table in s.metadata.tables:
                if table.startswith('gmail_'):
                    conn.execute('DELETE FROM "' + table + '"')
    spec = plan(tmp_path, db, [archive])
    if origin == 'history_record':
        record = tmp_path / 'history.json'
        record.write_text(json.dumps({'database_checks': [{'path': str(archive)}]}))
        spec['history_records'] = [str(record)]
    before = sha(archive)
    result = a.rehearse(spec, 'missingcontrol', tmp_path)
    assert result['state'] == 'blocked'
    assert any(e['kind'] == 'ambiguous_source_identity' and e['path'] == portable(archive, tmp_path) for e in result['errors'])
    assert any(s['path'] == portable(archive, tmp_path) for s in result['inventory']['sources'])
    assert not any(s['path'] == portable(archive, tmp_path) for s in result['inventory']['excluded_databases'])
    assert sha(archive) == before
    assert not list((tmp_path / result['report_path']).parent.rglob('adopted.json'))


def test_silently_ignored_control_update_blocks_publication(db, ready, tmp_path, monkeypatch):
    spec = plan(tmp_path, db)
    original = a.migrate
    def ignore_control_update(engine):
        original(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql('CREATE TRIGGER ignore_controls BEFORE UPDATE OF enabled, paused ON gmail_control BEGIN SELECT RAISE(IGNORE); END')
    monkeypatch.setattr(a, 'migrate', ignore_control_update)
    source_hash = sha(Path(db.url.database))
    result = a.rehearse(spec, 'controlguard', tmp_path)
    assert result['state'] == 'blocked'
    assert any('Copied controls are not disabled/paused' in e.get('detail', '') for e in result['errors'])
    assert all(r['verified'] for r in result['recovery'])
    assert sha(Path(db.url.database)) == source_hash
    assert not list((tmp_path / result['report_path']).parent.rglob('adopted.json'))
