"""Bounded offline reconciliation of mocked enrolled partitions.

Pinned local replay and explicitly injected mocked Gmail clients are executable. Historical integration config,
enrollment manifests and original ledgers are never repinned or opened writable.
The journal is a transport/progress audit; mailbox evidence and stops use the
existing Gmail tables and classifier. Completion never establishes coverage.
"""
import copy
import json
import os
from pathlib import Path
import re
import time

from sqlalchemy import inspect, select, text

from app import enrollment as e, schema as s
from app.adoption import write_json, verify_history
from app.adoption_inventory import database, local_path, names, quoted, rel, sha
from app.adoption_lineage import digest, require
from app.adoption_recovery import CONDITIONS
from app.concepts import _json, local_readonly_engine
from app.db import make_engine, migrate, snapshot_sqlite
from app.gmail_api import history_id, provider_id
from app.gmail_mailbox import raw_message, ingest_message, _classification, _apply_response, _page_token
from app.paths import ROOT, located, project_root_of
from app.review_lock import local_lock

TABLE = 'gmail_recovery_steps'
GAPS = ['historical_lineage_unproven', 'mailbox_coverage_unresolved',
        'mocked_observations_are_not_provider_evidence', 'unavailable_historical_mail_not_reconstructable',
        'history_before_selected_anchor_not_assessed']
MAX_ACTIONS = 2000
MAX_RETRIES = 3


def reserved(path):
    return any(p.name == 'reconciliations' and p.parent.name == 'output' for p in Path(path).parents)


def _dry():
    require(os.getenv('SEND_MODE', 'dry-run') == 'dry-run', 'Offline recovery requires dry-run.')


def inventory(workspace, root=ROOT):
    """Content-free read-only inventory; real anchors are observed, never executed."""
    root = Path(root).resolve()
    result = e.status(workspace, root)
    record = e._read(e._destination(workspace, root))
    partitions = []
    for p in record['partitions']:
        db = database(local_path(p['database'], root)); controls = db['rows'].get('gmail_control', [])
        row = controls[0] if controls else None
        anchors = []
        for retained in record['retained_sources']:
            source = database(local_path(retained['adopted_copy'], root))
            for control in source['rows'].get('gmail_control', []):
                if row and control['integration_id'] == row['integration_id'] and control['evidence_kind'] == row['evidence_kind']:
                    anchors.append({'source': retained['source'], 'history_id': control['history_id'],
                                    'saved_events': len(source['rows'].get('gmail_mailbox_messages', [])),
                                    'incomplete_polls': sum(x['state'] == 'running' for x in source['rows'].get('gmail_poll_runs', []))})
        partitions.append({'source': p['source'], 'namespace': p['namespace'],
            'integration_id': row['integration_id'] if row else None,
            'mailbox': json.loads(row['config_json'])['mailbox_email'] if row else None,
            'selected_anchor': row['history_id'] if row else None, 'retained_anchors': anchors,
            'saved_events': len(db['rows'].get('gmail_mailbox_messages', [])),
            'uncertain_attempts': sum(x['state'] in {'pending', 'unknown'} for x in db['rows'].get('send_attempts', [])),
            'executable_mocked_partition': p['namespace'] == 'mocked-api'})
    return {**CONDITIONS, 'workspace': result['workspace'], 'partitions': partitions,
            'residual_gaps': GAPS, 'execution': 'local-json-replay-only', 'blockers': [e.COVERAGE]}


def _fixture(path):
    require(Path(path).stat().st_size <= 32 * 1024 * 1024, 'Bound local replay input to 32 MiB.')
    value = json.loads(Path(path).read_bytes())
    require(isinstance(value, dict) and set(value) == {'version', 'evidence_kind', 'integration_id', 'mailbox', 'exchanges'}
            and value['version'] == 1 and value['evidence_kind'] == 'mocked-api', 'Explicit mocked replay required.')
    require(isinstance(value['exchanges'], list) and len(value['exchanges']) <= MAX_ACTIONS, 'Bound replay exchanges.')
    for entry in value['exchanges']:
        require(isinstance(entry, dict) and set(entry) in ({'request', 'response'}, {'request', 'error'}), 'Invalid replay entry.')
        require(isinstance(entry['request'], dict) and set(entry['request']) == {'method', 'args'}
                and entry['request']['method'] in {'profile', 'history', 'messages', 'message'}
                and isinstance(entry['request']['args'], dict), 'Read-only replay operations required.')
        require(len(_json(entry).encode()) <= 4 * 1024 * 1024, 'Bound individual replay responses.')
        if 'error' in entry: require(entry['error'] is None or type(entry['error']) is int, 'Invalid replay error.')
    return value


def _rows(conn):
    """Seal application data in the same transaction as ingestion and progress."""
    return {name: sorted([dict(r) for r in conn.execute(text('SELECT * FROM ' + quoted(name))).mappings()], key=_json)
            for name in sorted(inspect(conn).get_table_names()) if name not in {TABLE, 'alembic_version'}}


def _journal(conn):
    previous = None; records = []
    for n, row in enumerate(conn.execute(select(s.gmail_recovery_steps).order_by(s.gmail_recovery_steps.c.sequence)).mappings(), 1):
        value = json.loads(row['record_json'])
        require(row['sequence'] == n and value['sequence'] == n and value['previous_sha256'] == previous
                and digest(value) == row['record_sha256'], 'Recovery journal integrity failed.')
        require(all(value['state'].get(k) == v for k, v in CONDITIONS.items()), 'Coverage requirement changed.')
        records.append(value); previous = row['record_sha256']
    require(records and digest(_rows(conn)) == records[-1]['data_sha256'], 'Recovery data differs from durable receipt.')
    return records


def _append(conn, state, observation, previous=None, binding=None):
    count = state['actions'] + 1
    state['actions'] = count
    value = {'sequence': count, 'previous_sha256': digest(previous) if previous else None,
             'state': copy.deepcopy(state), 'observation': observation, 'data_sha256': digest(_rows(conn))}
    if binding is not None: value['binding'] = binding
    conn.execute(s.gmail_recovery_steps.insert().values(sequence=count, record_json=_json(value), record_sha256=digest(value)))
    return value


def _manifest(runtime, root):
    runtime = e._destination(runtime, root)
    require(runtime.is_file() and runtime.name == 'runtime.db' and reserved(runtime), 'Select an owned recovery runtime.')
    target = runtime.parent.parent
    for path in target.rglob('*'): e._destination(path, root)
    manifest = located(json.loads(e._destination(target / 'ready.json', root).read_bytes()), root)
    # Project-relative bindings ('.' is the project folder) keep working after the folder moves.
    require(names(manifest['runtime'], runtime, root) and names(manifest['root'], root, root)
            and all(manifest.get(k) == v for k, v in CONDITIONS.items()), 'Recovery ownership/coverage mismatch.')
    owner = json.loads((target / 'owner.json').read_bytes())
    require(owner == manifest['owner'], 'Recovery owner changed.')
    require(sha(e._destination(manifest['source'], root)) == owner['source_sha256'], 'Enrolled source changed.')
    if manifest['execution'] in {'gmail-client-mocked', 'gmail-read-authorized'}:
        from app.mailbox_provider import validate_binding
        validate_binding(manifest)
    else:
        require(manifest['execution'] == 'local-json-replay-only', 'Unknown recovery executor.')
        require(sha(e._destination(manifest['fixture'], root)) == owner['fixture_sha256'], 'Replay evidence changed.')
    return manifest


def check_binding(conn, path, enrollment_record):
    """Guard-only validation; never permits sending, even after completion."""
    root = project_root_of(path)
    require(names(enrollment_record['project_root'], root, root), 'Recovery enrollment binding changed.')
    manifest = _manifest(path, root)
    records = _journal(conn)
    require(records[0]['binding'] == manifest and manifest['source_enrollment'] == enrollment_record,
            'Recovery enrollment binding changed.')
    return True


def create(workspace, source, fixture, fixture_sha256, run_id, root=ROOT):
    return _create(workspace, source, fixture, fixture_sha256, run_id, root)


def create_provider(workspace, source, expected_mailbox, run_id, root=ROOT):
    """Create an owned mocked-client runtime, without constructing a service."""
    require(isinstance(expected_mailbox, str) and bool(expected_mailbox), 'Explicit expected mailbox required.')
    return _create(workspace, source, None, None, run_id, root, expected_mailbox)


def _create(workspace, source, fixture, fixture_sha256, run_id, root, expected_mailbox=None, read_service=None, checkpoint_from=None):
    _dry(); root = Path(root).resolve()
    require(isinstance(run_id, str) and re.fullmatch('[a-zA-Z0-9_-]{1,32}', run_id), 'Use a short literal recovery ID.')
    inv = inventory(workspace, root); record = e._read(e._destination(workspace, root))
    p = next((p for p in record['partitions'] if p['source'] == source), None)
    allowed = {'mocked-api', 'gmail-controlled-test'} if read_service else {'mocked-api'}
    require(p is not None and p['namespace'] in allowed, 'Only a mocked enrollment partition may consume replay observations; scoped reads require an enrolled Gmail partition.')
    summary = next(x for x in inv['partitions'] if x['source'] == source)
    provider = None
    if expected_mailbox is not None:
        from app.mailbox_provider import binding
        require(expected_mailbox == summary['mailbox'], 'Expected mailbox differs from enrollment.')
        if read_service:
            from app.mailbox_access import provider_binding
            provider = provider_binding(summary, read_service)
        else: provider = binding(summary)
    else:
        fixture = e._destination(fixture, root)
        require(sha(fixture) == fixture_sha256, 'Replay input hash mismatch.')
        replay = _fixture(fixture)
        require(replay['integration_id'] == summary['integration_id'] and replay['mailbox'] == summary['mailbox'], 'Replay mailbox/integration mismatch.')
    checkpoint = None
    source_path = p['database']
    if checkpoint_from is not None:
        from app.pilot_activation import checkpoint as verified_checkpoint
        require(read_service is not None, 'Checkpoint handoff requires guarded provider reads.')
        checkpoint = verified_checkpoint(checkpoint_from, root)
        require(checkpoint['workspace']==record['workspace'] and checkpoint['source']==source
                and checkpoint['namespace']==p['namespace'], 'Checkpoint enrollment/source mismatch.')
        source_path = checkpoint['runtime']
        summary = {**summary, 'selected_anchor':checkpoint['checkpoint']}
    before = database(local_path(source_path, root))
    require(checkpoint is not None or not before['rows'].get(TABLE), 'Nested recovery requires a verified checkpoint handoff.')
    owner = {'workspace': inv['workspace'], 'enrollment_sha256': digest(record), 'source': source,
             'source_sha256': sha(local_path(source_path, root)), 'fixture_sha256': fixture_sha256}
    if checkpoint is not None: owner['checkpoint'] = checkpoint
    base = e._destination(root / 'output/reconciliations', root)
    if provider: owner['provider'] = provider
    if fixture is not None: require(not fixture.is_relative_to(base), 'Replay input cannot be a destination.')
    target = e._destination(base / run_id, root)
    with local_lock(e._destination(base / ('.' + run_id + '.lock'), root), timeout=30):
        if target.exists():
            require((target / 'owner.json').is_file() and json.loads((target / 'owner.json').read_bytes()) == owner,
                    'Unowned or conflicting recovery directory.')
            for file in target.rglob('*'): e._destination(file, root)
        else:
            target.mkdir(parents=True, exist_ok=False); write_json(target / 'owner.json', owner)
        if (target / 'ready.json').is_file():
            old = json.loads((target / 'ready.json').read_bytes())
            return {**status(old['runtime'], root), 'reused': True}
        work = target / ('pass-' + str(len(list(target.glob('pass-*'))) + 1)); work.mkdir()
        runtime = work / 'runtime.db'
        snapshot_sqlite(local_path(source_path, root), runtime)
        script = None
        if fixture is not None:
            script = work / 'replay.json'; e._copy(fixture, script, fixture_sha256)
        engine = make_engine('sqlite:///' + str(runtime))
        try:
            migrate(engine)
            source_enrollment = e._read(local_path(p['database'], root))
            manifest = {**CONDITIONS, 'version': 1, 'root': '.', 'runtime': rel(runtime, root),
                'source': source_path, 'owner': owner, 'source_enrollment': source_enrollment,
                'fixture': rel(script, root) if script else None, 'scope': summary, 'artifact_root': record['artifact_root'],
                'requested_scope': {'partition': source, 'start_anchor': summary['selected_anchor'],
                    'mailbox': summary['mailbox'], 'selection': 'all messages including spam/trash; no query or label filter',
                    'mode': 'history-with-full-sync-and-catchup-fallback'},
                'execution': 'gmail-client-mocked' if provider else 'local-json-replay-only'}
            if provider: manifest.update(version=2, provider=provider)
            if read_service: manifest.update(version=3, execution='gmail-read-authorized')
            with engine.begin() as conn:
                if checkpoint is not None: conn.execute(s.gmail_recovery_steps.delete())
                require(_rows(conn) == {k: v for k, v in before['rows'].items() if k not in {TABLE, 'alembic_version'}},
                        'Runtime copy changed historical records.')
                anchor = summary['selected_anchor']
                gaps = list(GAPS)
                if any(a['incomplete_polls'] for a in summary['retained_anchors']):
                    gaps.append('retained_incomplete_polls_not_rewritten')
                if summary['uncertain_attempts']: gaps.append('uncertain_attempts_remain_nonretryable')
                try: history_id(anchor)
                except ValueError: anchor = None; gaps.append('retained_anchor_unusable')
                state = {**CONDITIONS, 'stage': 'identify', 'cursor': anchor, 'token': None,
                    'history_high': anchor,
                    'pending': [], 'page': None, 'seen_tokens': [], 'calls': 0, 'actions': 0,
                    'retries': 0, 'scans': 0, 'pages': 0, 'observations': 0, 'duplicates': 0,
                    'conflicts': 0, 'missing': 0, 'ambiguous': 0, 'gaps': gaps,
                    'observed_ranges': [], 'state': 'incomplete'}
                if provider: state['provider_pending'] = None
                _append(conn, state, {'kind': 'created'}, binding=manifest)
            verify_history(runtime, local_path(record['artifact_root'], root))
            require(sha(local_path(source_path, root)) == owner['source_sha256'], 'Source changed during creation.')
            write_json(target / 'ready.json', manifest)
        finally: engine.dispose()
        return {**status(runtime, root), 'reused': False}


def _gap(state, value):
    if value not in state['gaps']: state['gaps'].append(value)


def _request(state):
    if state['pending']: return {'method': 'message', 'args': {'id': state['pending'][0]}}
    if state['stage'] in {'identify', 'checkpoint'}: return {'method': 'profile', 'args': {}}
    if state['stage'] == 'full': return {'method': 'messages', 'args': {'page': state['token'], 'includeSpamTrash': True}}
    return {'method': 'history', 'args': {'start': state['cursor'], 'page': state['token']}}


def _page(state, response):
    token = _page_token(response)
    require(token is None or token not in state['seen_tokens'], 'Repeated page token.')
    ids = set(); deleted = set()
    if state['stage'] == 'full':
        values = response.get('messages', [])
        require(isinstance(values, list) and len(values) <= 50, 'Invalid message page.')
        ids.update(provider_id(x['id']) for x in values); end = state['cursor']
    else:
        end = history_id(response.get('historyId'))
        require(int(end) >= int(state['history_high'] or state['cursor']), 'History cursor regressed.')
        values = response.get('history', [])
        require(isinstance(values, list) and len(values) <= 50, 'Invalid history page.')
        last = int(state['cursor'])
        for event in values:
            require(isinstance(event, dict), 'Invalid history event.')
            hid = int(history_id(event.get('id')))
            require(last <= hid <= int(end) and hid > int(state['cursor']), 'History ordering or range mismatch.')
            last = hid
            for group in ('messagesAdded', 'messagesDeleted', 'labelsAdded', 'labelsRemoved'):
                entries = event.get(group, [])
                require(isinstance(entries, list) and len(entries) <= 100, 'Invalid history changes.')
                found = {provider_id(x['message']['id']) for x in entries}; ids.update(found)
                if group == 'messagesDeleted': deleted.update(found)
            entries = event.get('messages', [])
            require(isinstance(entries, list) and len(entries) <= 100, 'Invalid history messages.')
            ids.update(provider_id(x['id']) for x in entries)
    require(len(ids) <= 100, 'Page resource bound exceeded.')
    if deleted: _gap(state, 'deletions_observed_history_not_reconstructed')
    state['history_high'] = end
    state['pending'] = sorted(ids)
    state['page'] = {'next': token, 'end': end, 'deleted': sorted(deleted)}
    if token: state['seen_tokens'].append(token)


def _ingest(conn, row, response, state):
    require(response.get('id') == state['pending'][0], 'Message identity mismatch.')
    data, message = raw_message(response)
    labels = response.get('labelIds', [])
    require(isinstance(labels, list) and all(isinstance(x, str) for x in labels), 'Invalid message labels.')
    old = conn.execute(select(s.gmail_mailbox_messages).where(s.gmail_mailbox_messages.c.provider_id == response['id'])).mappings().all()
    result = ingest_message(conn, row, response, int(time.time()))
    # Preserve all resource variants in the receipt, even when canonical raw bytes
    # deduplicate. A repeated observation must not lose a newly applicable stop.
    conflict = any(x['content_sha256'] != digest_bytes(data) or json.loads(x['resource_json'])['threadId'] != response['threadId'] for x in old)
    if conflict:
        conn.execute(s.gmail_control.update().values(review_hold=1)); state['conflicts'] += 1
        _gap(state, 'conflicting_provider_observations')
    elif result == 'duplicate':
        state['duplicates'] += 1
        try:
            meta, kind, _ = _classification(conn, response, data, message)
            _apply_response(conn, old[0]['id'], meta, kind, int(time.time()))
        except (ValueError, KeyError, TypeError): kind = 'ambiguous'
        result = kind
    if result == 'ambiguous': state['ambiguous'] += 1; _gap(state, 'ambiguous_feedback_requires_review')
    state['observations'] += 1; state['pending'].pop(0)
    return {'classification': result, 'conflict': conflict}


def digest_bytes(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()


def _advance_page(state):
    page = state['page']; state['pages'] += 1; state['page'] = None
    state['token'] = page['next']
    if page['next'] is not None: return
    if state['stage'] == 'full':
        state['stage'] = 'catchup'; state['seen_tokens'] = []
    else:
        state['observed_ranges'].append({'start': state['cursor'], 'end': page['end'], 'mode': state['stage']})
        state['cursor'] = page['end']; state['stage'] = 'complete'; state['state'] = 'complete'


def _response(conn, row, manifest, state, request, entry):
    if 'error' in entry:
        code = entry['error']
        if request['method'] == 'history' and code == 404:
            _gap(state, 'history_cursor_expired_or_invalid')
            state.update(stage='checkpoint', token=None, page=None, seen_tokens=[], retries=0)
            if state['scans'] >= 2: state['state'] = 'exhausted'; _gap(state, 'fallback_limit_reached')
        elif request['method'] == 'message' and code == 404:
            state['missing'] += 1; state['pending'].pop(0); state['retries'] = 0
            _gap(state, 'message_missing_or_deleted')
        else:
            state['retries'] += 1; _gap(state, 'request_failure_recorded')
            if code not in {None, 429, 500, 502, 503, 504}:
                state['state'] = 'blocked'; _gap(state, 'nonretryable_response')
            elif state['retries'] >= MAX_RETRIES:
                state['state'] = 'exhausted'; _gap(state, 'retry_limit_reached')
        return {'error_status': code}
    response = entry['response']; require(isinstance(response, dict), 'Invalid response object.')
    state['retries'] = 0
    if request['method'] == 'profile':
        require(response.get('emailAddress') == manifest['scope']['mailbox'], 'Mailbox identity mismatch.')
        checkpoint = history_id(response.get('historyId'))
        if state['stage'] == 'identify' and state['cursor'] and int(state['cursor']) <= int(checkpoint):
            state['stage'] = 'history'
        else:
            state.update(stage='full', cursor=checkpoint, history_high=checkpoint, token=None, seen_tokens=[], scans=state['scans'] + 1)
            _gap(state, 'full_scan_cannot_restore_missing_history')
        return {'checkpoint': checkpoint}
    if request['method'] == 'message': return _ingest(conn, row, response, state)
    _page(state, response)
    return {'listed_resources': len(state['pending'])}


def consume(conn, row, manifest, state, entry, *, reject=False):
    """Shared transactional response ingestion for both execution drivers."""
    request = _request(state)
    observation = {'kind': 'mocked_response', 'request': request, 'exchange': entry}
    state['calls'] += 1
    try:
        require(not reject, 'Provider identity or resource evidence rejected.')
        require(entry['request'] == request, 'Response request mismatch.')
        with conn.begin_nested():
            next_state = copy.deepcopy(state)
            details = _response(conn, row, manifest, next_state, request, entry)
        state = next_state; observation['result'] = details
    except (ValueError, KeyError, TypeError, IndexError, UnicodeError):
        state['state'] = 'blocked'; _gap(state, 'invalid_or_conflicting_evidence')
        observation['result'] = {'invalid_evidence': True}
    return state, observation


def _after_commit():
    """Crash-injection seam; no production action."""


def resume(runtime, max_steps=20, root=ROOT, *, api=None):
    _dry(); root = Path(root).resolve()
    require(type(max_steps) is int and 1 <= max_steps <= 100, 'Bound work to 1-100 steps per invocation.')
    manifest = _manifest(runtime, root); path = e._destination(manifest['runtime'], root)
    if manifest['execution'] in {'gmail-client-mocked', 'gmail-read-authorized'}:
        from app.mailbox_provider import resume as resume_provider
        return resume_provider(runtime, api, max_steps, root)
    require(api is None, 'Replay runtime cannot consume a provider client.')
    with local_lock(e._destination(path.parent.parent / 'operation.lock', root), timeout=30):
        # Read/verify everything again after waiting for another invocation.
        status(path, root)
        replay = _fixture(e._destination(manifest['fixture'], root))
        engine = make_engine('sqlite:///' + str(path))
        try:
            for _ in range(max_steps):
                with engine.begin() as conn:
                    records = _journal(conn); previous = records[-1]; state = copy.deepcopy(previous['state'])
                    if state['state'] != 'incomplete': break
                    row = dict(conn.execute(select(s.gmail_control)).mappings().one())
                    require(row['evidence_kind'] == 'mocked-api' and row['enabled'] == 0 and row['paused'] == 1,
                            'Recovery requires disabled/paused mocked controls.')
                    observation = {'kind': 'page_committed'}
                    if state['actions'] >= MAX_ACTIONS:
                        state['state'] = 'exhausted'; _gap(state, 'work_limit_reached')
                    elif state['page'] is not None and not state['pending']:
                        _advance_page(state)
                    else:
                        request = _request(state)
                        if state['calls'] >= len(replay['exchanges']):
                            state['state'] = 'blocked'; _gap(state, 'replay_evidence_missing')
                            observation = {'kind': 'missing_exchange', 'request': request}
                        else:
                            entry = replay['exchanges'][state['calls']]
                            state, observation = consume(conn, row, manifest, state, entry)
                    _append(conn, state, observation, previous)
                _after_commit()
        finally: engine.dispose()
    return status(path, root)


def status(runtime, root=ROOT):
    root = Path(root).resolve(); manifest = _manifest(runtime, root)
    # Parent integrity includes all retained histories, artifacts and the original decision.
    e.status(manifest['owner']['workspace'], root)
    engine = local_readonly_engine('sqlite:///' + str(e._destination(manifest['runtime'], root)))
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql('BEGIN')
            records = _journal(conn)
            require(records[0]['binding'] == manifest, 'Runtime receipt binding mismatch.')
            require(e._record(conn) == manifest['source_enrollment'], 'Historical enrollment binding changed.')
            state = records[-1]['state']
            row = dict(conn.execute(select(s.gmail_control)).mappings().one())
            original = database(local_path(manifest['source'], root))['rows']['gmail_control'][0]
            require({k: v for k, v in row.items() if k != 'review_hold'} == {k: v for k, v in original.items() if k != 'review_hold'}
                    and row['review_hold'] >= original['review_hold'], 'Original controls/configuration changed.')
            blockers = e.reasons(conn)
            require(e.COVERAGE in blockers, 'Runtime coverage guard missing.')
            evidence_count = len(conn.execute(select(s.gmail_mailbox_messages.c.id)).all())
    finally: engine.dispose()
    return {**CONDITIONS, 'runtime': manifest['runtime'], 'execution': manifest['execution'],
            'provider_pending': ('response' if state.get('provider_pending', {}).get('response') else 'request') if state.get('provider_pending') else None,
            'mocked': manifest['scope']['namespace'] == 'mocked-api', 'scope': manifest['scope'], 'requested_scope': manifest['requested_scope'], 'run_state': state['state'],
            'reconciliation_complete': state['state'] == 'complete', 'coverage_cleared': False,
            'stage': state['stage'], 'cursor': state['cursor'], 'pages': state['pages'],
            'calls': state['calls'], 'actions': state['actions'], 'pending_resources': len(state['pending']),
            'page_completion_pending': state['page'] is not None, 'retry_count': state['retries'],
            'fallback_scans': state['scans'], 'saved_events': evidence_count,
            'observations': state['observations'], 'duplicates': state['duplicates'], 'conflicts': state['conflicts'],
            'missing': state['missing'], 'ambiguous': state['ambiguous'], 'observed_ranges': state['observed_ranges'],
            'residual_gaps': state['gaps'], 'blockers': blockers,
            'review_hold': bool(row['review_hold']), 'enabled': False, 'paused': True}
