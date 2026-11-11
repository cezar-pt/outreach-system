"""Offline coverage evidence assessments. No clearance, transport or DB writes.

Assessment records live outside immutable enrollments and reconciliation outputs.
The existing enrollment gate consumes their current applicability; it always keeps
the independent unresolved-coverage refusal. Hashes are local integrity pins only.
"""
import copy
import json
import os
from pathlib import Path
import time
import uuid

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app import enrollment as e, mailbox_recovery as r, schema as s
from app.adoption import write_json
from app.adoption_inventory import database, local_path, rel
from app.adoption_lineage import digest, require
from app.adoption_recovery import CONDITIONS, pinned
from app.concepts import local_readonly_engine
from app.paths import ROOT
from app.review_lock import local_lock

EVALUATOR_VERSION = 6
RULES = {
    'version': 5, 'origin': 'replay/injected evidence stays mocked; scoped REST evidence requires bound acquisition audit',
    'scope': 'all messages including spam/trash; no query or label filter',
    'completion': 'terminal history page after durable resources; full scan requires catch-up',
    'continuity': 'bounded interval only; numeric history IDs need not be contiguous',
    'freshness': 'local acquisition/checkpoint evidence is distinct from applicability and undefined operational freshness policy',
    'feedback': 'original ambiguity retained; separately bound append-only reviews never clear coverage',
    'clearance': 'never; persistent coverage requirement remains unresolved',
    'checkpoint_handoff': 'a new scoped read can start only at the terminal checkpoint of a pinned current complete assessment',
}
ERRORS = (ValueError, KeyError, TypeError, OSError, SQLAlchemyError, IndexError, AttributeError)


def _owner(runtime, root):
    path = e._destination(runtime, root)
    return {'version': 1, 'runtime': rel(path, root), 'root': '.'}


def _directory(owner, root):
    return e._destination(root / 'output/coverage-assessments' / digest(owner)[:32], root)


def _ref(record, field='state'):
    return {'kind': 'reconciliation_receipt', 'sequence': record['sequence'],
            'sha256': digest(record), 'field': field}


def _snapshot(conn, runtime, root, include_feedback=True):
    """One read transaction; no readiness recursion and no connection to Gmail."""
    manifest = r._manifest(runtime, root)
    records = r._journal(conn)
    require(records[0]['binding'] == manifest and e._record(conn) == manifest['source_enrollment'],
            'Runtime enrollment binding changed.')
    parent, stops = e._load(manifest['owner']['workspace'], root)
    require(digest(parent) == manifest['owner']['enrollment_sha256'], 'Enrollment identity changed.')
    # Validate the exact recovery/proposal/approval and retained source bindings.
    # Unlike e.status this does not build unrelated per-contact readiness reports.
    e.validate_bundle(parent['bundle']['path'], parent['bundle']['sha256'], root)
    bundle = pinned(parent['bundle']['path'], parent['bundle']['sha256'], root)
    e._verify(parent, stops, root, bundle)
    row = dict(conn.execute(select(s.gmail_control)).mappings().one())
    original = database(local_path(manifest['source'], root))['rows']
    require(records[0]['data_sha256'] == digest({k: v for k, v in original.items() if k not in {r.TABLE, 'alembic_version'}}),
            'Initial receipt differs from retained history.')
    control = original['gmail_control'][0]
    require({k: v for k, v in row.items() if k != 'review_hold'} ==
            {k: v for k, v in control.items() if k != 'review_hold'} and row['review_hold'] >= control['review_hold'],
            'Historical controls/configuration changed.')
    scope = manifest['scope']; requested = manifest['requested_scope']
    provider = manifest['execution'] in {'gmail-client-mocked', 'gmail-read-authorized'}
    if provider:
        from app.mailbox_provider import validate_binding
        validate_binding(manifest)
        consumed = 0
        for receipt in records[1:]:
            require(receipt['observation']['kind'] in {'provider_request', 'provider_response', 'provider_applied',
                    'provider_interruption_exhausted', 'page_committed'}, 'Unexpected provider receipt origin.')
            if receipt['observation']['kind'] == 'provider_applied': consumed += 1
            require(receipt['state']['calls'] == consumed, 'Provider ingestion progress inconsistent.')
    else:
        replay = r._fixture(e._destination(manifest['fixture'], root))
        consumed = 0
        for receipt in records[1:]:
            observation = receipt['observation']
            if observation['kind'] == 'mocked_response':
                require(consumed < len(replay['exchanges']) and observation['exchange'] == replay['exchanges'][consumed],
                        'Observation differs from pinned replay evidence.')
                consumed += 1
            elif observation['kind'] == 'missing_exchange':
                require(consumed == len(replay['exchanges']), 'Missing exchange contradicts pinned evidence.')
            require(receipt['state']['calls'] == consumed, 'Response progress differs from pinned evidence.')
        require(scope['integration_id'] == replay['integration_id'] and scope['mailbox'] == replay['mailbox'] and
                replay['evidence_kind'] == 'mocked-api', 'Replay identity/origin mismatch.')
    mailbox = json.loads(row['config_json'])['mailbox_email']
    require(scope['integration_id'] == row['integration_id'] and
            scope['mailbox'] == mailbox == requested['mailbox'], 'Identity mismatch.')
    namespace = scope['namespace']
    require(row['evidence_kind'] == namespace == manifest['source_enrollment']['partition']['namespace'] and
            (namespace == 'mocked-api' or namespace == 'gmail-controlled-test' and manifest['execution'] == 'gmail-read-authorized') and
            manifest['execution'] in {'local-json-replay-only', 'gmail-client-mocked', 'gmail-read-authorized'}, 'Unsupported or relabelled evidence origin.')
    start_anchor = control['history_id']
    if 'checkpoint' in manifest['owner']:
        from app.pilot_activation import checkpoint as verified_checkpoint
        prior = manifest['owner']['checkpoint']
        require(prior == verified_checkpoint(prior['runtime'], root) and prior['runtime']==manifest['source']
                and prior['workspace']==parent['workspace'] and prior['source']==scope['source'],
                'Checkpoint handoff changed.')
        start_anchor = prior['checkpoint']
    require(requested == {'partition': scope['source'], 'start_anchor': start_anchor,
            'mailbox': mailbox, 'selection': RULES['scope'],
            'mode': 'history-with-full-sync-and-catchup-fallback'} and
            scope['selected_anchor'] == start_anchor, 'Requested scope/anchor mismatch.')
    try: anchor = r.history_id(start_anchor)
    except ValueError: anchor = None
    initial = records[0]['state']
    require(initial['stage'] == 'identify' and initial['state'] == 'incomplete' and initial['cursor'] == anchor and
            initial['calls'] == 0 and initial['actions'] == 1 and not initial['pending'] and initial['page'] is None,
            'Initial cursor/progress differs from retained anchor.')
    if provider: require(initial['provider_pending'] is None, 'Unexpected initial provider progress.')
    require(not row['enabled'] and row['paused'], 'Disabled controls required.')
    events = [dict(x) for x in conn.execute(select(s.gmail_mailbox_messages)).mappings()]
    binding = {'runtime': rel(runtime, root), 'mailbox': mailbox,
        'integration_id': row['integration_id'], 'evidence_namespace': row['evidence_kind'],
        'enrollment_id': parent['enrollment_id'], 'enrollment_sha256': digest(parent),
        'recovery_bundle': parent['bundle'], 'recovery_decision': parent['decision'],
        'manifest_sha256': digest(manifest), 'source_sha256': manifest['owner']['source_sha256'],
        'fixture_sha256': manifest['owner']['fixture_sha256'],
        'runtime_revision': records[-1]['sequence'], 'findings_sha256': digest(records[-1]),
        'application_seal': records[-1]['data_sha256'], 'requested_scope': requested,
        'evaluator_version': EVALUATOR_VERSION, 'rules_sha256': digest(RULES)}
    if provider: binding['provider'] = manifest['provider']
    if manifest['execution'] == 'gmail-read-authorized':
        from app.mailbox_access import history, _head
        binding['read_access_audit'] = _head(history(manifest))
    snapshot = {'binding': binding, 'manifest': manifest, 'records': records, 'events': events,
                'original_events': original['gmail_mailbox_messages'], 'review_hold': bool(row['review_hold'])}
    if include_feedback:
        from app.feedback_review import attach
        snapshot['feedback'] = attach(conn, snapshot, root)
        binding['feedback_reviews'] = snapshot['feedback']['audit']
    return snapshot


def _audit(snapshot):
    """Check durable queue transitions using the reconciler's existing primitives.

Resource ingestion is verified against saved canonical raw hashes, not replayed
with writes. Classifications remain sealed findings, not independent provider proof.
"""
    records = snapshot['records']; manifest = snapshot['manifest']
    known = list(snapshot['original_events'])
    saved = {(x['provider_id'], x['content_sha256']): x for x in snapshot['events']}
    for previous, record in zip(records, records[1:]):
        state = copy.deepcopy(previous['state']); observation = record['observation']
        require(state['state'] == 'incomplete', 'Progress after terminal state.')
        provider = manifest['execution'] in {'gmail-client-mocked', 'gmail-read-authorized'}
        if provider and observation['kind'].startswith('provider_'):
            from app.mailbox_provider import audit_boundary
            observation = audit_boundary(state, observation, records, record, manifest)
            if observation is None:
                state['actions'] += 1
                require(state == record['state'], 'Provider boundary progress inconsistent.')
                continue
        if state['actions'] >= r.MAX_ACTIONS - (1 if provider else 0):
            state['state'] = 'exhausted'; r._gap(state, 'work_limit_reached')
        elif state['page'] is not None and not state['pending']:
            require(observation['kind'] == 'page_committed', 'Uncommitted page.')
            r._advance_page(state)
        else:
            request = r._request(state)
            require(observation['request'] == request, 'Unexpected request.')
            if observation['kind'] == 'missing_exchange':
                state['state'] = 'blocked'; r._gap(state, 'replay_evidence_missing')
            else:
                require(observation['kind'] == 'mocked_response', 'Unknown receipt.')
                entry = observation['exchange']; result = observation['result']; state['calls'] += 1
                if result.get('invalid_evidence'):
                    require(record['data_sha256'] == previous['data_sha256'], 'Invalid response changed data.')
                    state['state'] = 'blocked'; r._gap(state, 'invalid_or_conflicting_evidence')
                else:
                    require(entry['request'] == request, 'Mismatched response.')
                    if request['method'] == 'message' and 'response' in entry:
                        resource = entry['response']; data, _ = r.raw_message(resource)
                        content = r.digest_bytes(data)
                        require(resource['id'] == request['args']['id'] and (resource['id'], content) in saved,
                                'Observation was not durably ingested.')
                        old = [x for x in known if x['provider_id'] == resource['id']]
                        if not any(x['content_sha256'] == content for x in old):
                            canonical = saved[(resource['id'], content)]
                            require(json.loads(canonical['resource_json']) == resource and
                                    canonical['classification'] == result['classification'],
                                    'Initial ingestion differs from canonical evidence.')
                        # Later label variants retain their own receipt and may
                        # legitimately classify differently from the first GET.
                        conflict = any(x['content_sha256'] != content or
                            json.loads(x['resource_json'])['threadId'] != resource['threadId'] for x in old)
                        require(result['conflict'] is conflict and result['classification'] in
                                {'sent', 'reply', 'opt_out', 'ambiguous', 'duplicate'}, 'Invalid ingestion finding.')
                        if conflict:
                            state['conflicts'] += 1; r._gap(state, 'conflicting_provider_observations')
                        elif old: state['duplicates'] += 1
                        if not any(x['content_sha256'] == content for x in old):
                            known.append({'provider_id': resource['id'], 'content_sha256': content,
                                          'resource_json': json.dumps(resource)})
                        if result['classification'] == 'ambiguous':
                            state['ambiguous'] += 1; r._gap(state, 'ambiguous_feedback_requires_review')
                        state['retries'] = 0; state['observations'] += 1; state['pending'].pop(0)
                    else:
                        # Profile, page and error transitions never call ingestion.
                        derived = r._response(None, None, manifest, state, request, entry)
                        require(derived == result, 'Response finding mismatch.')
        state['actions'] += 1
        require(state == record['state'], 'Progress differs from durable evidence.')


def evaluate(snapshot):
    """Deterministic, content-free findings; caller supplies integrity-checked inputs."""
    records = snapshot['records']; state = records[-1]['state']; manifest = snapshot['manifest']
    first = [_ref(records[0], 'binding')]; last = [_ref(records[-1])]
    findings = []
    def add(code, outcome, category, refs, next_step):
        findings.append({'code': code, 'outcome': outcome, 'category': category,
                         'evidence': refs, 'next_step': next_step})
    add('identity_scope_bound', 'satisfied', 'technical', first, 'None for this sealed offline scope.')
    audited = False
    try:
        _audit(snapshot)
        audited = True
        add('durable_progress_verified', 'satisfied', 'technical', last, 'None for this runtime revision.')
    except ERRORS:
        add('receipt_progress_inconsistent', 'invalid', 'technical', last, 'Preserve evidence; investigate the inconsistent receipt.')
    complete = audited and state['state'] == state['stage'] == 'complete' and not state['pending'] and state['page'] is None and state['token'] is None and not state.get('provider_pending')
    add('bounded_run_complete' if complete else 'run_incomplete', 'satisfied' if complete else 'missing',
        'technical', last, 'None for this bounded run.' if complete else 'Resume bounded reconciliation if incomplete; blocked/exhausted runs need new reviewed evidence.')
    add('terminal_history_durable' if complete and state['observed_ranges'] else 'terminal_history_missing',
        'satisfied' if complete and state['observed_ranges'] else 'missing', 'technical', last,
        'A full scan alone is insufficient; persist terminal history catch-up.')
    if state['scans']:
        add('full_scan_historical_limit', 'limitation', 'human_decision', last,
            'Decide the acceptable historical interval later; full scan cannot recover unavailable mail.')
    for key, code, category in [('missing', 'unavailable_observations', 'human_decision'),
                                ('conflicts', 'conflicting_observations', 'human_decision'),
                                ('ambiguous', 'ambiguous_feedback', 'human_decision')]:
        if state[key]:
            refs = [_ref(x, 'observation') for x in records[1:] if x['state'][key] != records[x['sequence']-2]['state'][key]]
            add(code, 'conflict' if key == 'conflicts' else 'gap', category, refs,
                'Preserve all evidence/stops; later evidence-backed human review is required.')
    if snapshot['review_hold']:
        add('existing_review_hold', 'conflict', 'human_decision', last, 'Resolve through a separately authorized audited process; never release automatically.')
    retained_ambiguous = [{'kind': 'mailbox_event', 'id': x['id'], 'content_sha256': x['content_sha256']}
                          for x in snapshot['original_events'] if x['classification'] == 'ambiguous']
    if retained_ambiguous:
        add('retained_ambiguous_feedback', 'gap', 'human_decision', retained_ambiguous,
            'Review retained feedback without rewriting its original classification or releasing stops.')
    for gap in state['gaps']:
        if gap in {'retained_incomplete_polls_not_rewritten', 'uncertain_attempts_remain_nonretryable',
                   'deletions_observed_history_not_reconstructed', 'unrecorded_response_possible_after_interruption'}:
            add(gap, 'gap', 'human_decision', first if gap.startswith(('retained_', 'uncertain_')) else last,
                'Retain historical uncertainty and stops; a missing message never permits resending.')
        elif gap in {'retained_anchor_unusable', 'history_cursor_expired_or_invalid'}:
            add(gap, 'limitation', 'human_decision', first if gap.startswith('retained_') else last,
                'The original interval remains unproved; a replacement checkpoint only bounds subsequent catch-up.')
    errors = [_ref(x, 'observation') for x in records if x['observation'].get('result', {}).get('error_status') is not None or
              'error' in x['observation'].get('exchange', {}) or x['observation'].get('result', {}).get('invalid_evidence')]
    if errors:
        add('request_errors_retained', 'limitation' if complete else 'missing', 'technical', errors,
            'Recovered errors remain auditable; unresolved failures require new evidence, not a retry reset.')
    invalid = [_ref(x, 'observation') for x in records if x['observation'].get('result', {}).get('invalid_evidence')]
    if invalid:
        add('invalid_response_retained', 'invalid', 'technical', invalid,
            'Preserve the rejected response; obtain corrected evidence in a new owned reconciliation run.')
    synthetic = manifest['scope']['namespace'] == 'mocked-api'
    if synthetic:
        add('mock_origin_only', 'limitation', 'implementation', first,
            'Injected mock observations cannot qualify as operational mailbox evidence.')
    else:
        add('local_provider_provenance', 'limitation', 'human_decision', first,
            'Constrained TLS acquisition and local authorization are application provenance, not provider signatures or coverage clearance.')
    add('before_anchor_unassessed', 'limitation', 'human_decision', first,
        'Define a justified bounded interval later; do not require impossible reconstruction of every historical message.')
    add('historical_lineage_unproven', 'limitation', 'human_decision', first,
        'The recovery selection is recorded approval, not proof of historical transitions; retain that limitation.')
    add('provider_freshness_unverified', 'limitation', 'human_decision', last,
        'Local acquisition times/checkpoints are recorded when available; define an explicit operational freshness policy. '
        'Neither assessment applicability nor local timestamps establish trusted provider time.')
    add('coverage_clearance_not_authorized', 'limitation', 'authorization', first,
        'Assessments confer no clearance. The separate one-contact pilot authority requires explicit scoped acceptance and final gates.')
    feedback = snapshot.get('feedback', {'summary': {}, 'effective': []})
    for review in feedback['effective']:
        add('feedback_review_' + review['disposition'],
            'limitation' if review['applicability'] == 'current' else 'gap', 'human_decision',
            [{'kind': 'feedback_review', 'review_id': review['review_id'], 'event_id': review['event_id']}],
            'Separate operator disposition; original ambiguity and stops remain. '
            + ('Review is stale and cannot be applied.' if review['applicability'] != 'current' else 'No coverage clearance.'))
    envelopes = [x['observation']['envelope'] for x in records if x['observation'].get('envelope')]
    freshness = {'trusted_provider_time': False,
        'local_acquisition': {'status': 'recorded' if envelopes else 'not_recorded',
            'origin': manifest.get('provider', {}).get('origin', 'local-replay'),
            'first_started_at_ns': min((x['started_at_ns'] for x in envelopes), default=None),
            'last_observed_at_ns': max((x['observed_at_ns'] for x in envelopes), default=None),
            'checkpoints': [{'receipt_sequence': x['sequence'],
                'profile_observed_at_ns': x['observation']['envelope']['profile_observed_at_ns'],
                'history_id': x['observation']['envelope']['payload']['profile']['historyId'],
                'reference': _ref(x, 'observation.envelope')}
                for x in records if x['observation'].get('envelope', {}).get('payload', {}).get('profile')
                and x['observation']['envelope']['payload']['failure'] is None]},
        'assessment_applicability': 'Compared separately against the current local evidence/rule/review bindings; not a freshness clock.',
        'operational': {'status': 'policy_not_defined', 'policy': None, 'max_age_seconds': None}}
    outcomes = {f['outcome'] for f in findings}
    status = ('invalid' if 'invalid' in outcomes else 'conflicting' if 'conflict' in outcomes else
              'incomplete' if 'missing' in outcomes else 'complete_with_gaps' if 'gap' in outcomes else 'technically_complete')
    return {**CONDITIONS, 'evaluation_status': status, 'technical_run_complete': complete,
            'requested_history_interval_observed': bool(complete and not state['scans'] and state['observed_ranges'] and
                state['observed_ranges'][0]['start'] == manifest['requested_scope']['start_anchor']),
            'evidence_origin': 'mocked-api' if synthetic else 'provider-observed', 'real_mailbox_coverage_verified': False, 'clearance_permitted': False,
            'requested_scope': manifest['requested_scope'], 'retained_anchors': manifest['scope']['retained_anchors'],
            'feedback_review': feedback['summary'], 'feedback_dispositions': feedback['effective'], 'freshness': freshness,
            'observed_ranges': state['observed_ranges'], 'findings': findings,
            'technical_gaps': [f['code'] for f in findings if f['category'] == 'technical' and f['outcome'] in {'missing', 'invalid'}]}


def _index(owner, records):
    return {'version': 1, 'owner_sha256': digest(owner), 'count': len(records),
            'head_sha256': digest(records[-1]) if records else None}


def _history(directory, owner, root, repair=False):
    if not directory.exists(): return []
    for path in directory.rglob('*'): e._destination(path, root)
    require(json.loads((directory / 'owner.json').read_bytes()) == owner, 'Assessment ownership mismatch.')
    index_path = directory / 'index.json'
    index = json.loads(index_path.read_bytes()) if index_path.exists() else _index(owner, [])
    records = []
    for n, path in enumerate(sorted(directory.glob('*.assessment.json')), 1):
        require(path.name == f'{n:06d}.assessment.json', 'Assessment history sequence missing.')
        wrapped = json.loads(path.read_bytes()); record = wrapped['record']
        require(digest(record) == wrapped['sha256'] and record['sequence'] == n and record['owner'] == owner and
                record['previous_sha256'] == (digest(records[-1]) if records else None) and
                record['assessment_id'] == digest({'binding': record['binding'], 'evaluation': record['evaluation']}) and
                record['evaluation']['sendable'] is False and record['evaluation']['clearance_permitted'] is False,
                'Assessment record integrity failed.')
        records.append(record)
    require(type(index['count']) is int and 0 <= index['count'] <= len(records) and
            index == _index(owner, records[:index['count']]), 'Assessment publication index mismatch.')
    if len(records) != index['count']:
        require(repair and len(records) == index['count'] + 1, 'Assessment publication incomplete.')
        write_json(index_path, _index(owner, records))
    return records


def _inspect(snapshot, records):
    current = evaluate(snapshot); binding = snapshot['binding']
    found = next((x for x in reversed(records) if x['binding'] == binding), None)
    prior = [x['binding'] for x in records if x['binding']['manifest_sha256'] == binding['manifest_sha256']]
    regressed = any(x['runtime_revision'] > binding['runtime_revision'] for x in prior)
    rewritten = any(x['runtime_revision'] <= binding['runtime_revision'] and
                    digest(snapshot['records'][x['runtime_revision']-1]) != x['findings_sha256'] for x in prior)
    review_records = snapshot.get('feedback', {}).get('records', [])
    from app.feedback_review import _head
    reviews_regressed = any(x.get('feedback_reviews', {}).get('count', 0) > len(review_records) for x in prior)
    reviews_rewritten = any(x.get('feedback_reviews') and x['feedback_reviews']['count'] <= len(review_records)
                           and x['feedback_reviews'] != _head(review_records[:x['feedback_reviews']['count']]) for x in prior)
    if reviews_regressed or reviews_rewritten:
        return _invalid('feedback_history_regressed' if reviews_regressed else 'feedback_history_rewritten')
    if regressed or rewritten:
        found = None
        applicability = 'invalid' if rewritten else 'outdated'
        codes = ['assessment_runtime_history_rewritten' if rewritten else 'assessment_runtime_regressed']
    elif found:
        require(found['evaluation'] == current, 'Assessment findings differ from evaluator.')
        applicability = 'current'; codes = []
    elif not records: applicability = 'missing'; codes = ['assessment_missing']
    else:
        applicability = 'outdated'; old = records[-1]['binding']; codes = []
        if (old['rules_sha256'], old['evaluator_version']) != (binding['rules_sha256'], binding['evaluator_version']):
            codes.append('assessment_rules_changed')
        if old['findings_sha256'] != binding['findings_sha256']: codes.append('assessment_runtime_advanced')
        if not codes: codes.append('assessment_binding_changed')
    return {'applicability': applicability, 'reason_codes': codes, 'assessment_id': found['assessment_id'] if found else None,
        'binding': binding, 'evaluation': current,
        'history': [{'assessment_id': x['assessment_id'], 'runtime_revision': x['binding']['runtime_revision'],
                     'evaluation_status': x['evaluation']['evaluation_status'], 'applicable': x is found} for x in records],
        'blockers': [e.COVERAGE, 'Coverage assessment: ' + (applicability if applicability != 'current' else current['evaluation_status']) +
                     '; real coverage and clearance remain unresolved.'], 'sendable': False, 'coverage_cleared': False}


def _invalid(code):
    return {'applicability': 'invalid', 'reason_codes': [code], 'assessment_id': None,
            'sendable': False, 'coverage_cleared': False, 'blockers': [e.COVERAGE, 'Coverage assessment: ' + code],
            'next_step': 'Preserve inputs and inspect integrity/ownership; no assessment or clearance is trusted.'}


def guard(conn, runtime, root):
    """Existing enrollment policy calls this on its current database transaction."""
    try:
        snapshot = _snapshot(conn, runtime, root)
    except ERRORS: return _invalid('assessment_runtime_invalid')
    try:
        owner = _owner(runtime, root)
        return _inspect(snapshot, _history(_directory(owner, root), owner, root))
    except ERRORS: return _invalid('assessment_store_invalid')


def status(runtime, root=ROOT):
    root = Path(root).resolve()
    try:
        path = e._destination(runtime, root)
        engine = local_readonly_engine('sqlite:///' + str(path))
        try:
            with engine.connect() as conn:
                conn.exec_driver_sql('BEGIN')
                return guard(conn, path, root)
        finally: engine.dispose()
    except ERRORS: return _invalid('assessment_runtime_invalid')


def assess(runtime, root=ROOT):
    r._dry(); root = Path(root).resolve(); owner = _owner(runtime, root)
    directory = _directory(owner, root)
    # Validate the canonical parent and literal leaf without resolving a file
    # another Windows invocation may currently hold under a byte-range lock.
    lock = e._destination(directory.parent, root) / ('.' + directory.name + '.lock')
    require(not lock.is_symlink() and not lock.is_junction() and
            (not lock.exists() or lock.is_file() and lock.stat().st_nlink == 1), 'Unsafe assessment lock.')
    with local_lock(lock, timeout=30):
        engine = local_readonly_engine('sqlite:///' + str(local_path(owner['runtime'], root)))
        try:
            with engine.connect() as conn:
                conn.exec_driver_sql('BEGIN')
                # Repair only the validated one-record publication tail while
                # holding the assessment lock, before feedback checks inspect
                # this store. Read-only status must still refuse that tail.
                _history(directory, owner, root, repair=True)
                snapshot = _snapshot(conn, owner['runtime'], root)
                evaluation = evaluate(snapshot)
                if not directory.exists():
                    # Publish ownership with the directory. An interrupted staging
                    # directory remains private evidence and is never reclaimed.
                    stage = e._destination(directory.parent / ('.' + directory.name + '.' + uuid.uuid4().hex + '.pending'), root)
                    stage.mkdir(parents=True, exist_ok=False)
                    write_json(stage / 'owner.json', owner)
                    os.rename(stage, directory)
                records = _history(directory, owner, root, repair=True)
                matching = next((x for x in records if x['binding'] == snapshot['binding']), None)
                if matching:
                    require(matching['evaluation'] == evaluation, 'Assessment findings changed.')
                else:
                    record = {'sequence': len(records) + 1, 'owner': owner, 'binding': snapshot['binding'],
                        'evaluation': evaluation, 'recorded_at': int(time.time()),
                        'previous_sha256': digest(records[-1]) if records else None,
                        'assessment_id': digest({'binding': snapshot['binding'], 'evaluation': evaluation})}
                    path = e._destination(directory / f'{len(records)+1:06d}.assessment.json', root)
                    require(not path.exists(), 'Assessment record must not be overwritten.')
                    write_json(path, {'record': record, 'sha256': digest(record)})
                    records.append(record)
                    write_json(directory / 'index.json', _index(owner, records))
        finally: engine.dispose()
    # Re-read current revision: concurrent reconciliation can make the new record
    # outdated immediately. Never report snapshot applicability as current blindly.
    return {**status(runtime, root), 'recorded_assessment_id': matching['assessment_id'] if matching else record['assessment_id'],
            'reused': matching is not None}
