"""Gmail reader wiring for owned reconciliation runtimes; live access refused.

Requests use GmailAPI, not scripted replay. The injected service is trusted test
code, not a sandbox. Evidence is always synthetic in this execution boundary.
Receipts contain resource JSON and local timestamps, never transport headers or
exception text. Hashes bind application observations, not provider signatures.
"""
import copy
import time
from pathlib import Path

from sqlalchemy import select

from app import mailbox_recovery as r, enrollment as e, schema as s
from app.adoption_lineage import digest, require
from app.concepts import _json
from app.db import make_engine
from app.gmail_api import GmailAPI, GmailAPIError, history_id
from app.review_lock import local_lock

ADAPTER_VERSION = 1
ORIGIN = 'injected-mocked-gmail-client'


def binding(scope):
    return {'adapter': 'GmailAPI-reader', 'version': ADAPTER_VERSION, 'origin': ORIGIN,
            'namespace': 'mocked-api', 'mailbox': scope['mailbox'],
            'integration_id': scope['integration_id']}


def validate_binding(manifest):
    if manifest['execution'] == 'gmail-read-authorized':
        from app.mailbox_access import validate
        validate(manifest)
        return
    require(manifest['version'] == 2 and manifest['execution'] == 'gmail-client-mocked' and
            manifest['provider'] == manifest['owner']['provider'] == binding(manifest['scope']) and
            manifest['scope']['namespace'] == manifest['source_enrollment']['partition']['namespace'] == 'mocked-api' and
            manifest['fixture'] is None and manifest['owner']['fixture_sha256'] is None,
            'Invalid provider runtime provenance.')


def _safe(value):
    """Resource bodies are private evidence; transport secrets are never evidence."""
    removed = False
    def walk(item):
        nonlocal removed
        if isinstance(item, dict):
            result = {}
            for key, val in item.items():
                if not isinstance(key, str):
                    removed = True; key = str(key)
                if key.lower().replace('-', '_') in {'authorization', 'proxy_authorization', 'headers',
                        'access_token', 'refresh_token', 'id_token', 'client_secret', 'credentials'}:
                    removed = True
                else: result[key] = walk(val)
            return result
        if isinstance(item, list): return [walk(x) for x in item]
        return item
    return walk(value), removed


class Reader:
    def __init__(self, api, manifest):
        r._dry(); validate_binding(manifest)
        # Exact application adapter only. No caller-provided origin flag can
        # create real evidence, and even a disabled REST service is rejected.
        self.scoped = manifest['execution'] == 'gmail-read-authorized'
        if self.scoped:
            from app.mailbox_access import ReadService
            require(type(api) is GmailAPI and type(api.service) is ReadService and
                    api.service.manifest == manifest and not api.mocked, 'Bound scoped read service required.')
        else:
            require(type(api) is GmailAPI and api.mocked is True, 'Inject a mocked GmailAPI; live recovery is disabled.')
        api.guard()
        self.api, self.manifest = api, manifest

    def observe(self, intent):
        self.api.guard()
        if self.scoped: self.api.service.begin(intent)
        request = intent['request']; method = request['method']; args = request['args']
        started = time.time_ns(); profile = None; profile_error = None; failure = None; redacted = False
        entry = {'request': request}
        try:
            profile, redacted = _safe(self.api.profile())
            profile_time = time.time_ns()
            if profile.get('emailAddress') != self.manifest['scope']['mailbox']:
                failure = 'mailbox_identity_mismatch'
            else:
                try: history_id(profile.get('historyId'))
                except ValueError: failure = 'mailbox_checkpoint_invalid'
            if failure:
                entry['error'] = 403
            elif method == 'profile': entry['response'] = profile
            else:
                try:
                    if method == 'history': response = self.api.history(args['start'], args['page'])
                    elif method == 'messages': response = self.api.messages(args['page'])
                    elif method == 'message': response = self.api.message(args['id'])
                    else: raise ValueError('Unsupported read request.')
                    entry['response'], removed = _safe(response); redacted |= removed
                except GmailAPIError as exc: entry['error'] = exc.status
        except GmailAPIError as exc:
            profile_time = time.time_ns(); profile_error = exc.status
            # A profile 404 is not history expiration or a missing message.
            entry['error'] = None
        if redacted: failure = 'sensitive_response_fields_rejected'
        if self.scoped and self.api.service.denied: failure = 'read_authorization_denied'
        if len(_json(entry).encode()) > 4 * 1024 * 1024:
            entry = {'request': request, 'error': None}; failure = 'response_size_limit'
        payload = {'profile': profile, 'profile_error': profile_error, 'exchange': entry, 'failure': failure}
        if len(_json(payload).encode()) > 4 * 1024 * 1024:
            payload = {'profile': None, 'profile_error': None,
                       'exchange': {'request': request, 'error': None}, 'failure': 'response_size_limit'}
        envelope = {'binding': self.manifest['provider'], 'intent_id': intent['intent_id'],
                'request_sha256': digest(request), 'started_at_ns': started,
                'profile_observed_at_ns': profile_time, 'observed_at_ns': time.time_ns(),
                'payload': payload, 'response_sha256': digest(payload)}
        if self.scoped:
            service = self.api.service
            envelope['access'] = {'authorization_id': service.authorization_id,
                                  'receipts': list(service.receipts), 'origin': self.manifest['provider']['origin']}
            service.intent = None
        return envelope


def intent_for(manifest, state, sequence):
    pending = state['provider_pending']
    value = {'kind': 'provider_request', 'request': r._request(state),
             'attempt': pending['attempt'] + 1 if pending else 1,
             'binding': manifest['provider'], 'requested_at_ns': time.time_ns()}
    value['intent_id'] = digest({'runtime': manifest['runtime'], 'sequence': sequence,
                                 'request': value['request'], 'attempt': value['attempt']})
    return value


def request_state(state, observation, manifest, sequence):
    pending = state['provider_pending']
    require(state['state'] == 'incomplete' and state['actions'] < r.MAX_ACTIONS - 1 and
            (state['page'] is None or state['pending']), 'Commit the durable page before another request.')
    require(not pending or pending['response'] is None, 'Cannot repeat a durable response.')
    attempt = pending['attempt'] + 1 if pending else 1
    require(observation['binding'] == manifest['provider'] and observation['request'] == r._request(state) and
            observation['attempt'] == attempt and type(observation['requested_at_ns']) is int and
            observation['requested_at_ns'] > 0 and observation['intent_id'] ==
            digest({'runtime': manifest['runtime'], 'sequence': sequence, 'request': observation['request'], 'attempt': attempt}),
            'Request binding mismatch.')
    if pending: r._gap(state, 'unrecorded_response_possible_after_interruption')
    state['provider_pending'] = {'intent': sequence, 'attempt': attempt, 'response': None}


def verify_response(envelope, intent, manifest):
    scoped = manifest['execution'] == 'gmail-read-authorized'
    require(set(envelope) == {'binding', 'intent_id', 'request_sha256', 'started_at_ns',
            'profile_observed_at_ns', 'observed_at_ns', 'payload', 'response_sha256'} | ({'access'} if scoped else set()), 'Unexpected observation fields.')
    require(envelope['binding'] == manifest['provider'] and envelope['intent_id'] == intent['intent_id'] and
            envelope['request_sha256'] == digest(intent['request']), 'Observation identity changed.')
    times = [intent['requested_at_ns'], envelope['started_at_ns'], envelope['profile_observed_at_ns'], envelope['observed_at_ns']]
    require(all(type(x) is int and x > 0 for x in times) and times == sorted(times), 'Observation clock/binding invalid.')
    payload = envelope['payload']; entry = payload['exchange']
    require(set(payload) == {'profile', 'profile_error', 'exchange', 'failure'} and
            payload['failure'] in {None, 'mailbox_identity_mismatch', 'mailbox_checkpoint_invalid',
                                  'sensitive_response_fields_rejected', 'response_size_limit'} | ({'read_authorization_denied'} if scoped else set()) and
            (payload['profile_error'] is None or type(payload['profile_error']) is int) and
            len(_json(payload).encode()) <= 4 * 1024 * 1024, 'Invalid observation outcome.')
    require(digest(payload) == envelope['response_sha256'] and _safe(payload)[1] is False and
            entry['request'] == intent['request'] and set(entry) in ({'request', 'response'}, {'request', 'error'}),
            'Observation payload invalid.')
    if 'error' in entry: require(entry['error'] is None or type(entry['error']) is int, 'Invalid response error.')
    if payload['failure'] is None and payload['profile'] is not None:
        require(payload['profile']['emailAddress'] == manifest['scope']['mailbox'], 'Mailbox identity mismatch.')
        history_id(payload['profile']['historyId'])
        if intent['request']['method'] == 'profile': require(entry.get('response') == payload['profile'], 'Profile changed.')
    elif payload['profile'] is None:
        require(entry.get('error', 'missing') is None and 'response' not in entry, 'Unverified identity cannot supply resources.')
    if scoped:
        from app.mailbox_access import verify_envelope
        verify_envelope(envelope, intent, manifest)
    return entry


def audit_boundary(state, observation, records, record, manifest):
    """Pure transport transition validation, shared by the assessment audit."""
    kind = observation['kind']; pending = state['provider_pending']
    if kind == 'provider_request':
        require(not pending or pending['attempt'] < r.MAX_RETRIES, 'Unbounded interrupted requests.')
        request_state(state, observation, manifest, record['sequence'])
    elif kind == 'provider_response':
        require(pending and pending['response'] is None, 'Unexpected response.')
        intent = records[pending['intent']-1]['observation']
        verify_response(observation['envelope'], intent, manifest)
        state['provider_pending']['response'] = record['sequence']
    elif kind == 'provider_applied':
        require(pending and pending['response'] is not None, 'No durable response to ingest.')
        envelope = records[pending['response']-1]['observation']['envelope']
        entry = verify_response(envelope, records[pending['intent']-1]['observation'], manifest)
        require(observation['exchange'] == entry and observation['response_receipt'] == pending['response'],
                'Ingestion differs from durable response.')
        if envelope['payload']['failure']:
            require(observation['result'] == {'invalid_evidence': True}, 'Rejected observation was ingested.')
        state['provider_pending'] = None
        return {**observation, 'kind': 'mocked_response'}
    elif kind == 'provider_interruption_exhausted':
        require(pending and pending['response'] is None and pending['attempt'] >= r.MAX_RETRIES, 'Invalid interruption limit.')
        state['state'] = 'exhausted'; r._gap(state, 'interrupted_request_limit_reached')
    else: raise ValueError('Unexpected provider boundary.')
    require(record['data_sha256'] == records[record['sequence']-2]['data_sha256'], 'Transport boundary changed application data.')
    return None


def _boundary(name):
    """Fault-injection seam; no production action."""


def resume(runtime, api, max_steps, root):
    r._dry(); root = Path(root).resolve()
    require(type(max_steps) is int and 1 <= max_steps <= 100, 'Bound work to 1-100 steps per invocation.')
    manifest = r._manifest(runtime, root); reader = Reader(api, manifest)
    path = e._destination(manifest['runtime'], root)
    with local_lock(e._destination(path.parent.parent / 'operation.lock', root), timeout=30):
        r.status(path, root)
        if reader.scoped:
            from app import coverage
            from app.mailbox_access import locked
            with locked(manifest): pass  # Publish a verified single interrupted audit append.
            readonly = coverage.local_readonly_engine('sqlite:///' + str(path))
            try:
                with readonly.connect() as conn:
                    conn.exec_driver_sql('BEGIN')
                    coverage._audit(coverage._snapshot(conn, path, root))
            finally: readonly.dispose()
        engine = make_engine('sqlite:///' + str(path))
        try:
            for _ in range(max_steps):
                intent = None
                with engine.begin() as conn:
                    records = r._journal(conn); previous = records[-1]; state = copy.deepcopy(previous['state'])
                    if state['state'] != 'incomplete': break
                    row = dict(conn.execute(select(s.gmail_control)).mappings().one())
                    require(row['evidence_kind'] == manifest['scope']['namespace'] and row['enabled'] == 0 and row['paused'] == 1,
                            'Disabled mocked controls required.')
                    pending = state['provider_pending']; observation = {'kind': 'page_committed'}
                    if state['actions'] >= r.MAX_ACTIONS - 1:
                        state['state'] = 'exhausted'; r._gap(state, 'work_limit_reached')
                    elif pending and pending['response'] is not None:
                        envelope = records[pending['response']-1]['observation']['envelope']
                        entry = verify_response(envelope, records[pending['intent']-1]['observation'], manifest)
                        response_receipt = pending['response']; state['provider_pending'] = None
                        _boundary('before_ingestion')
                        state, observation = r.consume(conn, row, manifest, state, entry, reject=bool(envelope['payload']['failure']))
                        observation.update(kind='provider_applied', response_receipt=response_receipt)
                        _boundary('after_ingestion_before_commit')
                    elif state['page'] is not None and not state['pending']:
                        r._advance_page(state)
                    elif pending and pending['attempt'] >= r.MAX_RETRIES:
                        observation = {'kind': 'provider_interruption_exhausted'}
                        state['state'] = 'exhausted'; r._gap(state, 'interrupted_request_limit_reached')
                    else:
                        if reader.scoped:
                            from app.mailbox_access import check
                            check(manifest, api.service.authorization_id, r._request(state)['method'])
                        intent = intent_for(manifest, state, state['actions'] + 1)
                        request_state(state, intent, manifest, state['actions'] + 1); observation = intent
                    r._append(conn, state, observation, previous)
                if intent is None:
                    _boundary('after_ingestion_commit'); continue
                _boundary('after_request_persisted')
                envelope = reader.observe(intent)
                _boundary('after_response_received')
                with engine.begin() as conn:
                    records = r._journal(conn); previous = records[-1]; state = copy.deepcopy(previous['state'])
                    require(state['provider_pending']['intent'] == previous['sequence'], 'Pending request changed.')
                    verify_response(envelope, intent, manifest)
                    state['provider_pending']['response'] = state['actions'] + 1
                    r._append(conn, state, {'kind': 'provider_response', 'envelope': envelope}, previous)
                _boundary('after_response_persisted')
        finally: engine.dispose()
    return r.status(path, root)
