"""Narrow offline lineage proofs. Hashes bind archived evidence, not Gmail authority.

Only a recorded single-page, empty history poll is understood here. Never create
receipts from endpoint snapshots: that would assert the very fact being checked.
"""
import hashlib
import json

from app import identity
from app.adoption_inventory import local_path, rel, sha
from app.concepts import _hash, _json

MUTABLE = {'history_id', 'last_observed_at', 'last_poll_at'}


def digest(value):
    return _hash(_json(value))


def control(source, db):
    # Originals, before tightening switches, prevent hidden flag/hold changes.
    rows = source.get('original_control', db['rows'].get('gmail_control', []))
    if len(rows) != 1:
        raise ValueError('Exactly one original Gmail control state required.')
    return rows[0]


def binding(source, db):
    return {k: source[k] for k in ('source_id', 'path', 'sha256', 'identity', 'evidence_kind')} | {
        'snapshot_sha256': digest(source['before']), 'control_sha256': digest(control(source, db))}


def fingerprints(db):
    return {(table, digest(row)) for table, rows in db['rows'].items()
            if table not in {'alembic_version', 'gmail_control'} for row in rows}


def require(value, message):
    if not value:
        raise ValueError(message)


def check_poll(receipt, predecessor, successor, before, after):
    """Replay only the understood writer's control updates, never mutate a DB."""
    require(set(receipt) == {'version', 'kind', 'identity', 'evidence_kind', 'predecessor_control_sha256',
                            'successor_control_sha256', 'poll_run', 'profile', 'request', 'response', 'clock'},
            'Unsupported receipt fields.')
    require(type(receipt['version']) is int and receipt['version'] == 1
            and receipt['kind'] == 'completed-empty-history-poll', 'Unsupported receipt kind.')
    require(receipt['identity'] == predecessor['integration_id'] == successor['integration_id']
            and receipt['evidence_kind'] == predecessor['evidence_kind'] == successor['evidence_kind'],
            'Receipt identity/namespace mismatch.')
    require(receipt['predecessor_control_sha256'] == digest(predecessor)
            and receipt['successor_control_sha256'] == digest(successor), 'Receipt endpoint state mismatch.')
    changed = {k for k in predecessor.keys() | successor.keys() if predecessor.get(k) != successor.get(k)}
    require(changed and changed <= MUTABLE, 'Unsupported control change; only cursor and poll/observation clocks are understood.')
    require(fingerprints(before) <= fingerprints(after), 'Predecessor immutable ledger is missing or changed.')
    config = json.loads(predecessor['config_json'])
    require(digest(config) == predecessor['config_sha256'] and config['evidence_kind'] == receipt['evidence_kind']
            and config['sender_email'] == config['mailbox_email'] == identity.load().sender_email,
            'Configuration identity mismatch.')
    require(receipt['profile'].get('emailAddress') == config['mailbox_email'], 'Recorded profile identity mismatch.')
    start = predecessor['history_id']
    require(isinstance(start, str) and start.isascii() and start.isdecimal(), 'A history-poll predecessor cursor is required.')
    require(receipt['request'] == {'start_history_id': start, 'page_token': None}, 'Recorded request does not start at predecessor.')
    response = receipt['response']
    require(isinstance(response, dict) and set(response) <= {'historyId', 'history'}
            and response.get('history', []) == [], 'Only an empty, terminal history page is supported.')
    cursor = response.get('historyId')
    require(isinstance(cursor, str) and cursor.isascii() and cursor.isdecimal(), 'Missing recorded terminal cursor.')
    tick = receipt['clock']
    require(type(tick) is int and tick >= 0 and type(predecessor['last_observed_at']) is int, 'Invalid recorded clock.')
    now = max(tick, predecessor['last_observed_at'])
    expected = {**predecessor, 'history_id': cursor, 'last_observed_at': now, 'last_poll_at': now}
    require(successor == expected, 'Complete successor does not match recorded poll transition.')
    poll = receipt['poll_run']
    require(set(poll) == {'id', 'mode', 'start_history_id', 'page_token', 'state', 'pages', 'reason', 'created_at', 'updated_at'}
            and poll['mode'] == 'history' and poll['start_history_id'] == start and poll['page_token'] is None
            and poll['state'] == 'complete' and type(poll['pages']) is int and poll['pages'] == 1 and poll['reason'] == ''
            and poll['updated_at'] == now and type(poll['created_at']) is int and 0 <= poll['created_at'] <= now,
            'Receipt does not match a complete single-page poll.')
    old_polls = before['rows'].get('gmail_poll_runs', [])
    new_polls = after['rows'].get('gmail_poll_runs', [])
    require(not any(p['id'] == poll['id'] or p['state'] == 'running' for p in old_polls)
            and sorted(new_polls, key=_json) == sorted([*old_polls, poll], key=_json),
            'Poll ledger has an unrecorded transition or unfinished predecessor.')
    require(before['rows'].get('gmail_mailbox_messages', []) == after['rows'].get('gmail_mailbox_messages', []),
            'An empty poll cannot explain changed mailbox evidence.')


def resolve(partitions, document=None, artifacts=None, root=None):
    """Return comparison-only aliases and a full retained-state decision record.

    A complete immutable superset is still required by the ordinary catalog.
    Branches, cycles, uncovered states and any invalid decision fail closed.
    """
    sources = {s['source_id']: (s, db) for s, db in partitions}
    groups, edges, accepted, errors = {}, {}, [], []
    for source, db in partitions:
        if len(db['rows'].get('gmail_control', [])) == 1:
            key = (source['evidence_kind'], source['identity'])
            groups.setdefault(key, []).append((source, db))
    decisions = []
    if document is not None:
        if not isinstance(document, dict) or set(document) != {'version', 'decisions'} or document['version'] != 1 or not isinstance(document['decisions'], list):
            errors.append({'kind': 'invalid_lineage_decision', 'detail': 'Expected version-1 decisions document.'})
        else:
            decisions = document['decisions']
    for number, decision in enumerate(decisions):
        try:
            require(set(decision) == {'predecessor', 'successor', 'evidence'}, 'Unsupported decision fields.')
            left = sources[decision['predecessor']['source_id']]
            right = sources[decision['successor']['source_id']]
            require(decision['predecessor'] == binding(*left) and decision['successor'] == binding(*right),
                    'Stale source, snapshot, identity or state binding.')
            a, b = control(*left), control(*right)
            require(left[0]['identity'] == right[0]['identity'] == a['integration_id'] == b['integration_id']
                    and left[0]['evidence_kind'] == right[0]['evidence_kind'] == a['evidence_kind'] == b['evidence_kind'],
                    'Source identity/namespace mismatch.')
            evidence = decision['evidence']
            require(set(evidence) == {'path', 'sha256'}, 'Exact evidence path/hash required.')
            path = local_path(evidence['path'], root)
            require((artifacts or {}).get(rel(path, root)) == evidence['sha256'] == sha(path),
                    'Evidence must match an independently pinned inventory artifact.')
            content = path.read_bytes()
            require(hashlib.sha256(content).hexdigest() == evidence['sha256'], 'Evidence changed during validation.')
            receipt = json.loads(content)
            check_poll(receipt, a, b, left[1], right[1])
            key = (a['evidence_kind'], a['integration_id'])
            edges.setdefault(key, {}).setdefault(digest(a), set()).add(digest(b))
            accepted.append({'decision': number, **decision, 'receipt': receipt})
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
            errors.append({'kind': 'invalid_lineage_decision', 'decision': number, 'detail': str(exc)})
    replacements, unresolved, retained = {}, [], []
    for key, peers in groups.items():
        states = {}
        for source, db in peers:
            row = control(source, db)
            entry = states.setdefault(digest(row), {'control': row, 'sources': []})
            entry['sources'].append({'binding': binding(source, db), 'provenance': source['provenance'],
                                     'poll_runs': db['rows'].get('gmail_poll_runs', [])})
        retained.append({'namespace': key[0], 'identity': key[1], 'states': states})
        if len(states) <= 1:
            continue
        graph = edges.get(key, {})
        terminals = set()
        problem = None
        for state in states:
            visited = set()
            while state in graph:
                if state in visited or len(graph[state]) != 1:
                    problem = 'Ambiguous branch or cycle; no state selected.'
                    break
                visited.add(state)
                state = next(iter(graph[state]))
            terminals.add(state)
        if problem or len(terminals) != 1 or errors:
            unresolved.append({'namespace': key[0], 'identity': key[1], 'state_sha256': list(states),
                'reason': problem or 'Not every competing state has a validated path to one complete successor.',
                'missing_evidence': 'Exact source/state-bound recorded empty terminal history-poll receipt(s), pinned as inventory artifacts. Endpoint clocks/cursors and poll rows alone are insufficient. Other transitions require a separately reviewed rule, not an override.'})
        else:
            terminal = next(iter(terminals))
            # Alias only for comparisons. Keep all original and migrated copies intact.
            row = states[terminal]['control']
            replacements[key] = {**row, 'enabled': 0, 'paused': 1}
    return replacements, {'mode': 'strict' if document is None else 'explicit-evidence',
        'accepted_decisions': accepted, 'retained_states': retained, 'unresolved': unresolved,
        'conflicts': errors, 'authority_limit': 'Local archived execution evidence, not authenticated provider proof or sending authorization.'}
