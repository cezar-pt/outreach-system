"""Scoped read execution and local admission audit. No OAuth or sending authority.

Trust is the local application/OS operator and constrained TLS transport, not a
provider signature. Injected connections are always synthetic. Audit files are
separate from immutable source/enrollment data and use existing ownership,
hash-chain, compare-and-append and atomic publication conventions.
"""
from contextlib import contextmanager
import json
from pathlib import Path
import time

from app.adoption_inventory import rel
from app import enrollment as e, mailbox_recovery as r
from app.adoption import write_json
from app.adoption_lineage import digest, require
from app.concepts import local_readonly_engine
from app.gmail_api import GmailAPI, history_id
from app.gmail_transport import GmailRESTService, PinnedGoogleConnection, RESTError, HOST
from app.paths import ROOT, root_of
from app.review_lock import local_lock

OPERATIONS = {'profile', 'history', 'messages', 'message'}


def _boundary(name):
    """Interruption test seam; no production action."""


def provider_binding(scope, service):
    return {'adapter': 'GmailAPI-readonly', 'version': 1,
            'origin': 'provider-observed' if scope['namespace'] == 'gmail-controlled-test' else 'mocked-transport',
            'namespace': scope['namespace'], 'mailbox': scope['mailbox'],
            'integration_id': scope['integration_id'], 'service': service}


def validate(manifest):
    provider = manifest['provider']; service = provider['service']; root = root_of(manifest)
    token = e._destination(service['token_file'], root)
    require(token.is_relative_to(root / 'output'), 'Use a private token location under output.')
    require(service == {'host': HOST, 'api': 'gmail/v1', 'scope': 'gmail.readonly', 'token_file': rel(token, root)},
            'Read service configuration mismatch.')
    require(manifest['version'] == 3 and manifest['execution'] == 'gmail-read-authorized' and
            provider == manifest['owner']['provider'] == provider_binding(manifest['scope'], service) and
            provider['namespace'] == manifest['source_enrollment']['partition']['namespace'] and
            provider['namespace'] in {'mocked-api', 'gmail-controlled-test'} and
            manifest['fixture'] is None and manifest['owner']['fixture_sha256'] is None,
            'Read execution provenance mismatch.')


def create(workspace, source, expected_mailbox, token_file, run_id, root=ROOT, *, checkpoint_from=None):
    r._dry(); root = Path(root).resolve()
    token = e._destination(token_file, root)
    require(token.is_relative_to(root / 'output'), 'Use a private token location under output.')
    service = {'host': HOST, 'api': 'gmail/v1', 'scope': 'gmail.readonly', 'token_file': rel(token, root)}
    return r._create(workspace, source, None, None, run_id, root, expected_mailbox, service, checkpoint_from)


def scope(manifest):
    validate(manifest)
    parent = e._read(e._destination(manifest['owner']['workspace'], root_of(manifest)))
    require(digest(parent) == manifest['owner']['enrollment_sha256'], 'Read enrollment binding changed.')
    return {'runtime': manifest['runtime'], 'manifest_sha256': digest(manifest),
            'enrollment_sha256': manifest['owner']['enrollment_sha256'],
            'recovery': parent['bundle'], 'recovery_decision': parent['decision'],
            'provider': 'gmail', 'mailbox': manifest['scope']['mailbox'],
            'integration_id': manifest['scope']['integration_id'],
            'service': manifest['provider']['service'], 'origin': manifest['provider']['origin']}


def directory(manifest):
    root = root_of(manifest)
    return e._destination(e._destination(manifest['runtime'], root).parent.parent / 'read-access', root)


def _head(records):
    return {'count': len(records), 'sha256': digest(records[-1]) if records else None}


def history(manifest, repair=False):
    folder = directory(manifest)
    if not folder.exists(): return []
    for path in folder.rglob('*'): e._destination(path, root_of(manifest))
    require(json.loads((folder / 'owner.json').read_bytes()) == scope(manifest), 'Read audit ownership mismatch.')
    records = []
    for n, path in enumerate(sorted(folder.glob('*.record.json')), 1):
        wrapped = json.loads(path.read_bytes()); record = wrapped['record']
        require(path.name == f'{n:06d}.record.json' and record['sequence'] == n and
                record['previous_sha256'] == _head(records)['sha256'] and digest(record) == wrapped['sha256'],
                'Read audit integrity failed.')
        require(record['kind'] in {'decision', 'attempt', 'outcome', 'denied'} and
                type(record['at_ns']) is int and record['at_ns'] > 0, 'Malformed read audit record.')
        if record['kind'] == 'decision':
            require(record['request_key'] == digest(record['request']), 'Read decision identity changed.')
        records.append(record)
    index = json.loads((folder / 'index.json').read_bytes()) if (folder / 'index.json').exists() else _head([])
    require(type(index['count']) is int and 0 <= index['count'] <= len(records) and
            index == _head(records[:index['count']]), 'Read audit publication mismatch.')
    if index['count'] != len(records):
        require(repair and index['count'] + 1 == len(records), 'Read audit publication incomplete.')
        write_json(folder / 'index.json', _head(records))
    return records


@contextmanager
def locked(manifest):
    root = root_of(manifest); folder = directory(manifest)
    lock = folder.parent / 'read-access.lock'
    require(not lock.is_symlink() and not lock.is_junction() and
            (not lock.exists() or lock.is_file() and lock.stat().st_nlink == 1), 'Unsafe read audit lock.')
    with local_lock(lock, timeout=30):
        if not folder.exists():
            # As in runtime creation, an interrupted unowned directory is retained
            # and refused; it is never silently reclaimed.
            folder.mkdir(); write_json(folder / 'owner.json', scope(manifest))
        yield history(manifest, repair=True)


def _append(manifest, records, kind, **fields):
    record = {'sequence': len(records) + 1, 'previous_sha256': _head(records)['sha256'],
              'kind': kind, 'at_ns': time.time_ns(), **fields}
    path = directory(manifest) / f'{record["sequence"]:06d}.record.json'
    require(not path.exists(), 'Read audit must not be overwritten.')
    write_json(path, {'record': record, 'sha256': digest(record)})
    _boundary('before_access_publication')
    records.append(record); write_json(directory(manifest) / 'index.json', _head(records))
    return record


def _incomplete(manifest):
    engine = local_readonly_engine('sqlite:///' + str(e._destination(manifest['runtime'], root_of(manifest))))
    try:
        with engine.connect() as conn: return r._journal(conn)[-1]['state']['state'] == 'incomplete'
    finally: engine.dispose()


def authorize(runtime, request, root=ROOT):
    """Record one explicit read grant, or its revocation. A grant is never renewed:
    an incomplete runtime continues its durable progress only under a new, separately
    bounded grant recorded after the previous grant was revoked."""
    r._dry(); manifest = r._manifest(runtime, Path(root).resolve()); expected = scope(manifest)
    require(set(request) == {'scope', 'operations', 'expires_at', 'max_requests', 'reviewer', 'notes',
                            'decision', 'previous_id'}, 'Exact read authorization fields required.')
    require(request['scope'] == expected, 'Authorization mailbox/runtime/service binding mismatch.')
    require(request['decision'] in {'authorized', 'revoked'} and
            all(isinstance(request[k], str) and 0 < len(request[k]) <= 2000 for k in ('reviewer', 'notes')),
            'Explicit reviewed decision required.')
    ops = request['operations']
    require(isinstance(ops, list) and ops == sorted(set(ops)) and set(ops) <= OPERATIONS and 'profile' in ops,
            'Explicit read operation allowlist required.')
    require(type(request['max_requests']) is int and 1 <= request['max_requests'] <= 2000 and
            type(request['expires_at']) is int, 'Bound read budget and expiry.')
    with locked(manifest) as records:
        decisions = [x for x in records if x['kind'] == 'decision']
        key = digest(request)
        prior = next((x for x in decisions if x['request_key'] == key), None)
        if prior: return {'authorization_id': digest(prior), 'reused': True, 'sendable': False}
        require(request['previous_id'] == (digest(decisions[-1]) if decisions else None), 'Read decision changed.')
        if request['decision'] == 'authorized':
            require(not decisions or decisions[-1]['request']['decision'] == 'revoked' and _incomplete(manifest),
                    'Only an incomplete runtime continues, under a new grant after revocation.')
            require(time.time() < request['expires_at'] <= time.time() + 86400, 'Read grant must expire within 24 hours.')
        else:
            require(decisions and decisions[-1]['request']['decision'] == 'authorized', 'No active grant to revoke.')
            require(all(request[k] == decisions[-1]['request'][k] for k in ('scope', 'operations', 'expires_at', 'max_requests')),
                    'Revocation must preserve the original read scope.')
        record = _append(manifest, records, 'decision', request=request, request_key=key)
    return {'authorization_id': digest(record), 'reused': False, 'sendable': False}


def _grant(manifest, records, authorization_id, operation=None, at_ns=None, reserved=False, needed=1):
    decisions = [x for x in records if x['kind'] == 'decision']
    require(decisions and digest(decisions[-1]) == authorization_id and
            decisions[-1]['request']['decision'] == 'authorized', 'read_authorization_absent_or_revoked')
    grant = decisions[-1]['request']
    require(grant['scope'] == scope(manifest), 'read_authorization_binding_mismatch')
    now = at_ns if at_ns is not None else time.time_ns()
    require(not records or now >= max(x['at_ns'] for x in records), 'read_authorization_clock_regressed')
    require(decisions[-1]['at_ns'] <= now < grant['expires_at'] * 1_000_000_000, 'read_authorization_expired')
    if operation: require(operation in grant['operations'], 'read_operation_disallowed')
    # Each grant has its own bound; earlier grants' attempts stay in the audit.
    used = sum(x['kind'] == 'attempt' and x['authorization_id'] == authorization_id for x in records)
    require(used <= grant['max_requests'] if reserved else used + needed <= grant['max_requests'], 'read_request_budget_exhausted')
    return grant


def check(manifest, authorization_id, operation):
    """Before an intent: the grant must afford its identity profile GET and its resource
    GET, so a budget stop happens between intents and never strands one mid-request."""
    with locked(manifest) as records:
        try: _grant(manifest, records, authorization_id, operation, needed=1 if operation == 'profile' else 2)
        except ValueError as exc:
            _append(manifest, records, 'denied', reason=str(exc))
            raise


def status(runtime, root=ROOT):
    manifest = r._manifest(runtime, Path(root).resolve()); records = history(manifest)
    decisions = [x for x in records if x['kind'] == 'decision']
    active = decisions[-1] if decisions else None
    identity = digest(active) if active else None
    try:
        _grant(manifest, records, identity)
        blocker = None
    except ValueError as exc: blocker = str(exc)
    return {'scope': scope(manifest), 'authorization_id': digest(active) if active else None,
            'decision': active['request']['decision'] if active else 'absent',
            'expires_at': active['request']['expires_at'] if active else None,
            'max_requests': active['request']['max_requests'] if active else 0,
            'attempted_requests': sum(x['kind'] == 'attempt' for x in records),
            'request_gate_open': blocker is None, 'request_blocker': blocker,
            'audit': _head(records), 'sendable': False, 'coverage_cleared': False,
            'last_denial': next((x['reason'] for x in reversed(records) if x['kind'] == 'denied'), None)}


def expected_request(intent, operation):
    request = intent['request']; args = request['args']
    if operation == 'profile': return None, 'getProfile', {'userId': 'me'}
    require(operation == request['method'], 'Read operation differs from durable intent.')
    if operation == 'history':
        params = {'userId': 'me', 'startHistoryId': args['start'], 'maxResults': 50}
        if args['page']: params['pageToken'] = args['page']
        return 'history', 'list', params
    if operation == 'messages':
        params = {'userId': 'me', 'maxResults': 50, 'includeSpamTrash': True}
        if args['page']: params['pageToken'] = args['page']
        return 'messages', 'list', params
    require(operation == 'message', 'Read operation not supported.')
    return 'messages', 'get', {'userId': 'me', 'id': args['id'], 'format': 'raw'}


class ReadService(GmailRESTService):
    """Fixed read-only use of the existing REST client, with a durable gate per GET."""
    def __init__(self, manifest, authorization_id, connection_factory=PinnedGoogleConnection):
        self.manifest = manifest; self.authorization_id = authorization_id
        self.intent = None; self.receipts = []
        token = e._destination(manifest['provider']['service']['token_file'], root_of(manifest))
        super().__init__(token, enabled=True, connection_factory=connection_factory)

    def guard(self):
        r._dry(); validate(self.manifest)
        require(self.enabled and rel(self.token_file, root_of(self.manifest)) == self.manifest['provider']['service']['token_file'],
                'Read service configuration changed.')
        origin = 'provider-observed' if self._connection_factory is PinnedGoogleConnection else 'mocked-transport'
        require(origin == self.manifest['provider']['origin'], 'Transport origin cannot enter this evidence namespace.')

    def begin(self, intent):
        self.guard(); self.intent = intent; self.receipts = []; self.denied = False
        self._identity_verified = False

    def _execute(self, collection, method, params):
        self.guard(); require(self.intent is not None, 'Read request requires a durable execution intent.')
        operation = {(None, 'getProfile'): 'profile', ('history', 'list'): 'history',
                     ('messages', 'list'): 'messages', ('messages', 'get'): 'message'}.get((collection, method))
        with locked(self.manifest) as records:
            try:
                require(operation is not None, 'read_operation_disallowed')
                _grant(self.manifest, records, self.authorization_id, operation)
                require(operation == 'profile' or self._identity_verified, 'read_profile_required')
                require((collection, method, params) == expected_request(self.intent, operation), 'read_request_mismatch')
                engine = local_readonly_engine('sqlite:///' + str(e._destination(self.manifest['runtime'], root_of(self.manifest))))
                try:
                    with engine.connect() as conn:
                        rows = r._journal(conn); pending = rows[-1]['state']['provider_pending']
                        require(pending and pending['response'] is None and
                                rows[pending['intent']-1]['observation'] == self.intent, 'read_intent_not_current')
                finally: engine.dispose()
                require(not any(x['kind'] == 'attempt' and x['intent_id'] == self.intent['intent_id'] and
                                x['operation'] == operation for x in records), 'read_intent_already_attempted')
                attempt = _append(self.manifest, records, 'attempt', authorization_id=self.authorization_id,
                                  intent_id=self.intent['intent_id'], operation=operation,
                                  request_sha256=digest([collection, method, params]), origin=self.manifest['provider']['origin'])
            except ValueError as exc:
                denied = _append(self.manifest, records, 'denied', reason=str(exc), intent_id=self.intent['intent_id'])
                self.denied = True; self.receipts.append(digest(denied)); raise RESTError() from None
        # Budget is consumed before even opening the token file. No refund for
        # failure/crash; uncertainty is retained. Revocation can proceed in flight.
        _boundary('after_attempt_persisted')
        with locked(self.manifest) as records:
            try: _grant(self.manifest, records, self.authorization_id, operation, reserved=True)
            except ValueError as exc:
                denied = _append(self.manifest, records, 'denied', reason=str(exc), intent_id=self.intent['intent_id'])
                self.denied = True; self.receipts.append(digest(denied)); raise RESTError() from None
        response = None; error = None
        self.used_credential_sha256 = None
        try: response = self._perform(collection, method, params)
        except Exception as exc:
            error = getattr(getattr(exc, 'resp', None), 'status', None)
            if type(error) is not int: error = None
        with locked(self.manifest) as records:
            outcome = _append(self.manifest, records, 'outcome', attempt_sha256=digest(attempt),
                              response_sha256=digest(response) if response is not None else None, error=error,
                              credential_sha256=self.used_credential_sha256)
            self.receipts.append(digest(outcome))
        if response is None: raise RESTError(error)
        if operation == 'profile':
            try:
                history_id(response.get('historyId'))
                self._identity_verified = response.get('emailAddress') == self.manifest['scope']['mailbox']
            except ValueError: self._identity_verified = False
        return response


def verify_envelope(envelope, intent, manifest):
    """Admission against the local acquisition audit, not caller-asserted origin."""
    records = history(manifest); by_hash = {digest(x): x for x in records}
    access = envelope['access']
    require(set(access) == {'authorization_id', 'receipts', 'origin'} and
            access['origin'] == manifest['provider']['origin'] and access['receipts'], 'Missing read admission.')
    operations = []; payload = envelope['payload']; denied = False
    for ref in access['receipts']:
        record = by_hash[ref]
        if record['kind'] == 'denied':
            require(record['intent_id'] == intent['intent_id'] and payload['failure'] == 'read_authorization_denied',
                    'Read denial binding mismatch.')
            require(envelope['started_at_ns'] <= record['at_ns'] <= envelope['observed_at_ns'], 'Read denial time mismatch.')
            denied = True; continue
        require(record['kind'] == 'outcome', 'Read acquisition outcome missing.')
        attempt = by_hash[record['attempt_sha256']]
        require(attempt['kind'] == 'attempt' and attempt['intent_id'] == intent['intent_id'] and
                attempt['authorization_id'] == access['authorization_id'] and attempt['origin'] == access['origin'] and
                attempt['sequence'] < record['sequence'], 'Read receipt belongs to another execution.')
        _grant(manifest, records[:attempt['sequence']-1], access['authorization_id'], attempt['operation'], attempt['at_ns'])
        operation = attempt['operation']; operations.append(operation)
        require(intent['requested_at_ns'] <= envelope['started_at_ns'] <= attempt['at_ns'] <= record['at_ns'] <=
                envelope['observed_at_ns'] and (operation != 'profile' or record['at_ns'] <= envelope['profile_observed_at_ns']),
                'Read acquisition time mismatch.')
        require(attempt['request_sha256'] == digest(list(expected_request(intent, operation))), 'Read request changed.')
        observed = payload['profile'] if operation == 'profile' else payload['exchange'].get('response')
        if payload['failure'] not in {'sensitive_response_fields_rejected', 'response_size_limit'}:
            require(record['response_sha256'] == (digest(observed) if observed is not None else None), 'Read response differs from acquisition.')
        if observed is None:
            error = payload['profile_error'] if operation == 'profile' else payload['exchange'].get('error')
            require(record['error'] == error, 'Read error differs from acquisition.')
    expected = ['profile']
    if intent['request']['method'] != 'profile' and payload['profile'] is not None and payload['failure'] is None:
        expected.append(intent['request']['method'])
    rejected = payload['failure'] in {'sensitive_response_fields_rejected', 'response_size_limit'}
    require(operations == expected or denied and operations in ([], ['profile']) or
            rejected and operations in (['profile'], ['profile', intent['request']['method']]), 'Read acquisition ordering mismatch.')


def resume(runtime, authorization_id, *, execute_read_only=False, max_steps=20,
           root=ROOT, connection_factory=PinnedGoogleConnection):
    require(execute_read_only is True, 'Explicit read-only execution boundary required.')
    manifest = r._manifest(runtime, Path(root).resolve()); validate(manifest)
    service = ReadService(manifest, authorization_id, connection_factory)
    return r.resume(runtime, max_steps, root, api=GmailAPI(service, enabled=True))
