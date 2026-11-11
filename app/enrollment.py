"""Disposable enrolled databases plus a durable, namespace-aware stop/coverage index.

This is a local offline workspace, never a live enrollment or coverage clearance.
Historical configs remain sealed. Destination bindings are separate audit records.
"""
import json
import os
from pathlib import Path
import re
import time
import uuid

from sqlalchemy import inspect, select
from sqlalchemy.exc import SQLAlchemyError

from app import schema as s
from app.adoption import preserved, verify_history, write_json
from app.adoption_inventory import database, local_path, names, rel, relative_record, sha, summary
from app.adoption_lineage import digest, require
from app.adoption_recovery import CONDITIONS, pinned, validate_bundle
from app.concepts import _json, local_readonly_engine
from app.db import make_engine, migrate, snapshot_sqlite
from app.paths import ROOT, project_root_of
from app.review_lock import local_lock

COVERAGE = 'Enrollment mailbox coverage unresolved; sending is prohibited.'
INVALID = 'Enrollment metadata missing, incomplete or inconsistent; sending is prohibited.'
TABLES = {'enrollment_state', 'enrollment_stops'}


def _reserved(path):
    return any(p.name == 'enrollments' and p.parent.name == 'output' for p in Path(path).parents)


def _destination(path, root):
    path = local_path(path, root)
    require(not path.is_file() or path.stat().st_nlink == 1,
            'Hard-linked enrollment destinations are unsafe.')
    return path


def _record(conn):
    require(inspect(conn).has_table('enrollment_state'), INVALID)
    rows = conn.execute(select(s.enrollment_state)).mappings().all()
    require(len(rows) == 1 and rows[0]['id'] == 1, INVALID)
    value = json.loads(rows[0]['record_json'])
    require(isinstance(value, dict), INVALID)
    require(digest(value) == rows[0]['record_sha256'], INVALID)
    require(all(value.get(k) == v for k, v in CONDITIONS.items()) and value.get('sendable') is False, INVALID)
    return value


def _insert(conn, record):
    conn.execute(s.enrollment_state.insert().values(id=1, record_json=_json(record), record_sha256=digest(record)))


def _read(path):
    engine = local_readonly_engine('sqlite:///' + str(path))
    try:
        with engine.connect() as conn:
            return _record(conn)
    finally:
        engine.dispose()


def _stops(conn):
    result = []
    for row in conn.execute(select(s.enrollment_stops)).mappings():
        value = json.loads(row['record_json'])
        require(row['id'] == digest(value), INVALID)
        result.append(value)
    return sorted(result, key=_json)


def _binding(record, partition):
    return {**CONDITIONS, 'version': 1, 'kind': 'partition', 'enrollment_id': record['enrollment_id'],
            'workspace': record['workspace'], 'workspace_sha256': digest(record),
            'project_root': record['project_root'], 'partition': partition}


def _load(workspace, root):
    workspace = _destination(workspace, root)
    require(workspace.name == 'workspace.db' and _reserved(workspace) and workspace.is_file(), INVALID)
    record = _read(workspace)
    # Stored paths are project-relative ('.' is the project folder), so a moved project keeps working.
    require(record['kind'] == 'workspace' and record['version'] == 1
            and names(record['workspace'], workspace, root) and names(record['project_root'], root, root), INVALID)
    target = workspace.parent.parent
    complete = json.loads(_destination(target / 'complete.json', root).read_bytes())
    require(set(complete) == {'version', 'workspace', 'record_sha256'} and complete['version'] == 1
            and names(complete['workspace'], workspace, root) and complete['record_sha256'] == digest(record), INVALID)
    owner = json.loads(_destination(target / 'owner.json', root).read_bytes())
    require(owner == {'version': 1, 'bundle': record['bundle']}, INVALID)
    require(record['partitions'] and len({p['source'] for p in record['partitions']}) == len(record['partitions']), INVALID)
    for p in record['partitions']:
        path = _destination(p['database'], root)
        require(path.is_relative_to(workspace.parent / 'partitions') and path.is_file(), INVALID)
    engine = local_readonly_engine('sqlite:///' + str(workspace))
    try:
        with engine.connect() as conn: stops = _stops(conn)
    finally: engine.dispose()
    require(digest(stops) == record['stops_sha256'], INVALID)
    return record, stops


def reasons(conn, lead=None):
    """Coverage and inherited stops, independent of pause/path/fresh-poll gates."""
    from app import mailer, pilot_activation
    if pilot_activation.marked(conn):
        return pilot_activation.reasons(conn, lead)
    if mailer.marked(conn):
        return mailer.reasons(conn, lead)
    path = (next((row[2] for row in conn.exec_driver_sql('PRAGMA database_list') if row[1] == 'main'), None)
            if conn.dialect.name == 'sqlite' else None)
    from app.mailbox_recovery import reserved as recovery_reserved, check_binding
    marked = bool(path and (_reserved(path) or recovery_reserved(path)))
    try:
        if inspect(conn).has_table('gmail_recovery_steps'):
            marked = marked or conn.execute(select(s.gmail_recovery_steps.c.sequence)).first() is not None
        if not inspect(conn).has_table('enrollment_state'):
            return [INVALID] if marked else []
        present = conn.execute(select(s.enrollment_state.c.id)).first()
        if not present:
            return [INVALID] if marked else []
        row = _record(conn)
        root = project_root_of(path)
        require(names(row['project_root'], root, root), INVALID)
        record, stops = _load(row['workspace'], root)
        actual_path = local_path(path, root)
        if row['kind'] == 'workspace':
            require(row == record and names(record['workspace'], actual_path, root), INVALID)
            namespace = 'operational'
        else:
            partition = next(p for p in record['partitions'] if p['source'] == row['partition']['source'])
            require(row == _binding(record, partition), INVALID)
            if not names(partition['database'], actual_path, root):
                require(check_binding(conn, actual_path, row), INVALID)
            namespace = partition['namespace']
        result = [COVERAGE]
        if (not names(record['workspace'], actual_path, root) and row['kind'] != 'workspace'
                and not names(partition['database'], actual_path, root)):
            from app.coverage import guard
            assessment = guard(conn, actual_path, root)
            result.extend(assessment['blockers'][1:])
        for stop in stops:
            # Operational stops apply everywhere; mocked observations never affect real history.
            allowed = {'operational', 'mocked-api'} if namespace == 'mocked-api' else {'operational', 'gmail-controlled-test'}
            if stop['namespace'] not in allowed: continue
            applicable = stop['scope'] == 'global'
            if lead is not None:
                applicable |= stop['scope'] == 'email' and stop['target'] == lead['email_key']
                applicable |= stop['scope'] == 'domain' and stop['target'] in {lead['domain'], lead['email_key'].rsplit('@', 1)[-1]}
            if applicable: result.append('Inherited ' + stop['kind'] + ': ' + stop['reason'])
        return result
    except (ValueError, KeyError, TypeError, OSError, SQLAlchemyError, StopIteration):
        return [INVALID]


def refuse(conn):
    blocked = reasons(conn)
    if blocked: raise ValueError('; '.join(blocked))


def stop_index(sources):
    """Conservative stop union across all retained sources, without ledger merging."""
    indexed = {}
    for source, db in sources:
        namespace = source['namespace']
        require(namespace in {'operational', 'gmail-controlled-test', 'mocked-api'}, 'Unsupported enrollment namespace.')
        leads = {r['id']: r for r in db['rows'].get('leads', [])}
        def add(scope, target, kind, reason, table, row):
            item = {'namespace': namespace, 'scope': scope, 'target': target, 'kind': kind,
                    'reason': reason, 'table': table, 'record_sha256': digest(row)}
            entry = indexed.setdefault(digest(item), {**item, 'sources': []})
            entry['sources'].append(source['source'])
        for row in db['rows'].get('suppressions', []):
            add(row['scope'], row['target'], 'suppression', row['reason'], 'suppressions', row)
        for row in db['rows'].get('gmail_contact_holds', []):
            add('email', row['email_key'], 'reply hold', row['reason'], 'gmail_contact_holds', row)
        for row in db['rows'].get('eligibility', []):
            if row['decision'] == 'held': add('email', leads[row['lead_id']]['email_key'], 'eligibility hold', row['reason'], 'eligibility', row)
        for row in db['rows'].get('gmail_stop_reviews', []):
            add('email', leads[row['lead_id']]['email_key'], 'operator stop', row['action'], 'gmail_stop_reviews', row)
        for row in db['rows'].get('gmail_control', []):
            if row['review_hold']: add('global', '*', 'global mailbox hold', 'Historical manual-review hold', 'gmail_control', row)
    for entry in indexed.values(): entry['sources'] = sorted(set(entry['sources']))
    return sorted(indexed.values(), key=_json)


def _history(db):
    # Empty tables added by later additive migrations are not history.
    additive = {'gmail_recovery_steps', 'mailer_events', 'mailer_event_reviews', 'mailer_approvals', 'mailer_log'}
    return {table: rows for table, rows in db['rows'].items() if table not in TABLES | {'alembic_version'}
            and not (table in additive and not rows)}


def _copy(source, destination, expected):
    require(sha(source) == expected, 'Enrollment input changed.')
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open('xb') as handle: handle.write(Path(source).read_bytes())
    require(sha(destination) == expected, 'Enrollment copy differs.')


def enroll(bundle_path, bundle_sha256, run_id, root=ROOT):
    require(os.getenv('SEND_MODE', 'dry-run') == 'dry-run', 'Enrollment requires dry-run.')
    require(isinstance(run_id, str) and re.fullmatch('[a-zA-Z0-9_-]{1,32}', run_id), 'Use a short literal enrollment ID.')
    root = Path(root).resolve()
    bundle_path = local_path(bundle_path, root)
    validate_bundle(bundle_path, bundle_sha256, root)
    bundle = pinned(bundle_path, bundle_sha256, root)
    base = local_path(root / 'output/enrollments', root)
    target = local_path(base / run_id, root)
    # No writable destination is caller-supplied. Refuse any enrolled input as well.
    info = bundle['recovery']
    input_paths = [bundle_path, Path(info['decision']['path'])]
    for item in info['sources']: input_paths.extend(Path(item[k]) for k in ('path', 'snapshot', 'adopted_copy'))
    input_paths.extend(Path(a[k]) for a in info['artifacts'] for k in ('original', 'copy'))
    input_paths.extend(Path(c['path']) for c in info['input_copies'])
    require(not any(local_path(p, root).is_relative_to(base) for p in input_paths), 'Enrollment destinations cannot be input sources.')
    owner = {'version': 1, 'bundle': {'path': rel(bundle_path, root), 'sha256': bundle_sha256}}
    with local_lock(_destination(base / ('.' + run_id + '.lock'), root), timeout=30):
        if target.exists():
            require((target / 'owner.json').is_file() and json.loads((target / 'owner.json').read_bytes()) == owner,
                    'Unowned or conflicting enrollment destination.')
            for path in target.rglob('*'): _destination(path, root)
        else:
            target.mkdir(parents=True, exist_ok=False)
            write_json(target / 'owner.json', owner)
        if (target / 'complete.json').is_file():
            workspace = json.loads((target / 'complete.json').read_bytes())['workspace']
            return {**status(workspace, root), 'reused': True}
        # Incomplete passes are retained. No existing DB or artifact is overwritten.
        work = target / ('pass-' + str(len(list(target.glob('pass-*'))) + 1))
        work.mkdir(exist_ok=False)
        sources, archived, files = [], [], {}
        for item in info['sources']:
            sid = item['source_id']
            require(re.fullmatch('[a-zA-Z0-9_-]{1,40}', sid), 'Invalid source label.')
            source = {**item, 'source': sid}
            for field, pin in [('snapshot', 'snapshot_sha256'), ('adopted_copy', 'copy_sha256')]:
                original = local_path(item[field], root)
                require(sha(original) == item[pin], 'Recovery source copy changed.')
                copy = work / 'history' / sid / (field + '.db')
                snapshot_sqlite(original, copy)
                require(database(copy) == database(original), 'Inconsistent enrollment snapshot.')
                source[field] = rel(copy, root)
                files[rel(copy, root)] = sha(copy)
            data = database(local_path(source['adopted_copy'], root))
            require(not any(data['rows'].get(t) for t in TABLES), 'Nested enrollment is not supported.')
            require(not any(rows for table, rows in data['rows'].items() if table.startswith('simulation_')),
                    'Simulation histories need a separate enrollment model; no relabeling as operational evidence.')
            controls = data['rows'].get('gmail_control', [])
            source['namespace'] = controls[0]['evidence_kind'] if controls else 'operational'
            sources.append((source, data)); archived.append(source)
        artifact_root = work / 'artifacts'
        for item in info['artifacts']:
            dest = artifact_root / local_path(item['original'], root).relative_to(root)
            _copy(local_path(item['copy'], root), dest, item['sha256']); files[rel(dest, root)] = item['sha256']
        for item in info['input_copies']:
            dest = work / 'audit' / (item['name'] + '.json')
            _copy(local_path(item['path'], root), dest, item['sha256']); files[rel(dest, root)] = item['sha256']
        dest = work / 'audit/bundle.json'; _copy(bundle_path, dest, bundle_sha256); files[rel(dest, root)] = bundle_sha256
        partitions = []
        for n, selected in enumerate(bundle['partitions']):
            source, before = next((s, db) for s, db in sources if s['source'] == selected['source'])
            destination = work / 'partitions' / ('p' + str(n) + '.db')
            snapshot_sqlite(local_path(source['adopted_copy'], root), destination)
            engine = make_engine('sqlite:///' + str(destination))
            try: migrate(engine)
            finally: engine.dispose()
            after = database(destination); preserved(before, after); verify_history(destination, artifact_root)
            require(_history(before) == _history(after), 'Enrollment changed historical records.')
            partitions.append({**selected, 'source_database': selected['database'], 'database': rel(destination, root),
                               'before': summary(before), 'after': summary(after), 'history_sha256': digest(_history(after))})
        stops = stop_index(sources)
        workspace = work / 'workspace.db'
        record = {**CONDITIONS, 'version': 1, 'kind': 'workspace', 'enrollment_id': str(uuid.uuid4()),
                  'created_at': int(time.time()), 'workspace': rel(workspace, root), 'project_root': '.',
                  'bundle': owner['bundle'], 'decision': info['decision'], 'partitions': partitions,
                  'retained_sources': archived, 'files': files, 'artifact_root': rel(artifact_root, root),
                  'stops_sha256': digest(stops), 'catalog': bundle['catalog']}
        engine = make_engine('sqlite:///' + str(workspace))
        try:
            migrate(engine)
            with engine.begin() as conn:
                _insert(conn, record)
                for stop in stops: conn.execute(s.enrollment_stops.insert().values(id=digest(stop), record_json=_json(stop)))
        finally: engine.dispose()
        for partition in partitions:
            engine = make_engine('sqlite:///' + str(local_path(partition['database'], root)))
            try:
                with engine.begin() as conn: _insert(conn, _binding(record, partition))
            finally: engine.dispose()
        # Recheck input authority and every created file before the publication point.
        validate_bundle(bundle_path, bundle_sha256, root)
        _verify(record, stops, root, bundle)
        write_json(target / 'complete.json', {'version': 1, 'workspace': rel(workspace, root), 'record_sha256': digest(record)})
        return {**status(workspace, root), 'reused': False}


def _verify(record, stops, root, bundle):
    work = local_path(record['workspace'], root).parent
    require(record['decision'] == bundle['recovery']['decision'] and record['catalog'] == bundle['catalog'], INVALID)
    require(len(record['partitions']) == len(bundle['partitions']), INVALID)
    for actual, selected in zip(record['partitions'], bundle['partitions']):
        require({k: actual[k] for k in selected if k != 'database'} == {k: v for k, v in selected.items() if k != 'database'}
                and actual['source_database'] == selected['database'], INVALID)
    required_files = set()
    files = relative_record(record['files'], root)
    bound = {item['path']: item for item in bundle['recovery']['sources']}
    require(len(record['retained_sources']) == len(bound) and {x['path'] for x in record['retained_sources']} == set(bound), INVALID)
    for copy in record['retained_sources']:
        original = bound[copy['path']]
        require(all(copy[k] == original[k] for k in ('source_id', 'provenance', 'snapshot_sha256', 'copy_sha256'))
                and copy['source'] == original['source_id'], INVALID)
        for field in ('snapshot', 'adopted_copy'):
            required_files.add(rel(copy[field], root))
            require(database(local_path(copy[field], root)) == database(local_path(original[field], root)),
                    'Retained source differs from the bound recovery history.')
    for item in bundle['recovery']['artifacts']:
        path = rel(local_path(record['artifact_root'], root) / local_path(item['original'], root).relative_to(root), root)
        required_files.add(path)
        require(files.get(path) == item['sha256'], INVALID)
    for item in bundle['recovery']['input_copies']:
        path = rel(work / 'audit' / (item['name'] + '.json'), root)
        required_files.add(path)
        require(files.get(path) == item['sha256'], INVALID)
    path = rel(work / 'audit/bundle.json', root); required_files.add(path)
    require(files.get(path) == record['bundle']['sha256'] and set(files) == required_files, INVALID)
    for name, expected in files.items():
        path = _destination(name, root)
        require(path.is_relative_to(work) and sha(path) == expected, 'Enrolled historical copy/artifact changed.')
    sources = [(source, database(local_path(source['adopted_copy'], root))) for source in record['retained_sources']]
    for source, db in sources:
        controls = db['rows'].get('gmail_control', [])
        require(source['namespace'] == (controls[0]['evidence_kind'] if controls else 'operational'), INVALID)
    require(stops == stop_index(sources), 'Effective stop index differs from retained histories.')
    for partition in record['partitions']:
        path = _destination(partition['database'], root)
        require(path.is_relative_to(work / 'partitions'), INVALID)
        require(_read(path) == _binding(record, partition), INVALID)
        db = database(path)
        require(db['integrity'] == ['ok'] and not db['foreign_keys'] and digest(_history(db)) == partition['history_sha256'],
                'Enrolled partition history changed; review required.')
        require(_history(db) == _history(database(local_path(partition['source_database'], root))),
                'Enrolled partition no longer preserves its selected history.')


def status(workspace, root=ROOT):
    root = Path(root).resolve()
    record, stops = _load(workspace, root)
    validate_bundle(record['bundle']['path'], record['bundle']['sha256'], root)
    bundle = pinned(record['bundle']['path'], record['bundle']['sha256'], root)
    _verify(record, stops, root, bundle)
    from app.policy import blocked_reasons
    from app.campaigns import normalize_targets
    countries = frozenset(normalize_targets(os.getenv('ACTIVE_COUNTRIES', 'US').split(',')))
    readiness = []
    for p in record['partitions']:
        engine = local_readonly_engine('sqlite:///' + str(local_path(p['database'], root)))
        try:
            with engine.connect() as conn:
                for lead in conn.execute(select(s.leads)).mappings():
                    campaigns = conn.execute(select(s.outbox.c.campaign).where(s.outbox.c.lead_id == lead['id']).distinct()).scalars().all()
                    for campaign in campaigns or [None]:
                        readiness.append({'partition': p['source'], 'namespace': p['namespace'], 'lead_id': lead['id'],
                                          'campaign': campaign, 'blockers': blocked_reasons(conn, lead, countries,
                                              campaign=campaign, root=local_path(record['artifact_root'], root))})
        finally: engine.dispose()
    return {**CONDITIONS, 'state': 'enrolled-disposable', 'workspace': record['workspace'],
            'enrollment_id': record['enrollment_id'], 'bundle': record['bundle'], 'decision': record['decision'],
            'partitions': record['partitions'], 'retained_sources': len(record['retained_sources']),
            'effective_stops': stops, 'readiness': readiness, 'blockers': [COVERAGE, 'Disposable enrollment has no operational sending authorization.'],
            'fallback_countries': sorted(countries),
            'reserved_quota_by_namespace': record['catalog']['reserved_quota_by_namespace'],
            'unique_attempts': len(record['catalog']['unique_attempts'])}
