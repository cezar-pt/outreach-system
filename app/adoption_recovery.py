"""Explicit operator-selected offline recovery; never historical lineage proof.

Authorization is locally supplied testimony relayed from a conversation. Hashes
bind that testimony and its inputs, not an authenticated human or provider.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import time
import uuid

from app.adoption_inventory import database, local_path, rel, relative_record, sha, summary
from app.adoption_lineage import MUTABLE, binding, control, digest, fingerprints, require
from app.concepts import _json
from app.paths import ROOT
from app.review_lock import local_lock

CONDITIONS = {'recovery_basis': 'operator-selected', 'historical_lineage': 'unproven',
              'mailbox_coverage': 'unresolved', 'sendable': False}
KIND = 'operator-selected-offline-recovery'


def pinned(path, expected, root):
    path = local_path(path, Path(root).resolve())
    require(isinstance(expected, str) and re.fullmatch('[a-f0-9]{64}', expected), 'An exact SHA-256 pin is required.')
    content = path.read_bytes()
    require(hashlib.sha256(content).hexdigest() == expected, 'Pinned recovery input changed: ' + str(path))
    return json.loads(content)


def source_key(source):
    # Source labels belong to a particular inventory, not to the source identity.
    return {k: source[k] for k in ('path', 'sha256', 'before', 'identity', 'evidence_kind')}


def selections(proposal):
    return [item['proposed_candidate'] for item in proposal['identities']]


def authorization_choices(proposal):
    return sorted([{k: c['binding'][k] for k in ('path', 'identity', 'evidence_kind', 'control_sha256')}
                   for c in selections(proposal)], key=_json)


def proposal_inputs(path, expected, root):
    """Validate an approved version-1 proposal against its already rehearsed copies."""
    from app.adoption import preserved, verify_history
    root = Path(root).resolve()
    proposal = pinned(path, expected, root)
    require(proposal['version'] == 1 and proposal['applied'] is False
            and proposal['sending_authorized'] is False and proposal['bundle_published'] is False,
            'Expected an unapplied offline recovery proposal.')
    inputs = {name: pinned(pin['path'], pin['sha256'], root) for name, pin in proposal['inputs'].items()}
    report = inputs['lineage_report']
    require(report['sendable'] is False and report['catalog']['all_sources_verified'], 'Proposal rehearsal is incomplete.')
    sources = report['inventory']['sources']
    expected_sources = [{k: s[k] for k in ('source_id', 'path', 'sha256', 'before')} for s in sources]
    require(proposal['all_required_sources'] == expected_sources, 'Proposal source inventory differs from its rehearsal.')
    require(len({s['path'] for s in sources}) == len(sources), 'Duplicate source identity.')
    require(proposal['artifact_references'] == report['inventory']['artifacts'], 'Proposal artifacts differ from its rehearsal.')
    for name, value in proposal['artifact_references'].items():
        require(sha(local_path(name, root)) == value, 'Approved artifact changed.')
    for name, value in report['output_hashes'].items():
        require(sha(local_path(local_path(proposal['inputs']['lineage_report']['path'], root).parent / name, root)) == value,
                'Approved rehearsal output changed.')
    partitions, approved = [], []
    for src in sources:
        saved = next(s for s in report['sources'] if s['source_id'] == src['source_id'])
        original = database(local_path(src['path'], root))
        require(sha(local_path(src['path'], root)) == src['sha256'] and summary(original) == src['before'], 'Approved source changed.')
        before = database(local_path(saved['snapshot'], root))
        after = database(local_path(saved['adopted_copy'], root))
        require(before == original and summary(after) == saved['after'] and saved['preserved'], 'Approved snapshot changed.')
        preserved(before, after)
        adopted = local_path(saved['adopted_copy'], root)
        verify_history(adopted, local_path(adopted.parent.parent / 'artifacts', root))
        enriched = {**src, 'original_control': before['rows'].get('gmail_control', [])}
        partitions.append((enriched, after))
        approved.append({**source_key(src), 'approved_source_id': src['source_id'], 'after': saved['after'],
                         'original_control': enriched['original_control']})
    require(proposal['identities'] and len({(x['namespace'], x['identity']) for x in proposal['identities']}) == len(proposal['identities']),
            'Distinct recovery identities required.')
    bindings = {'sources': approved, 'identities': proposal['identities'], 'artifacts': proposal['artifact_references']}
    resolve(partitions, bindings)  # Also checks whole states and immutable supersets.
    return proposal, bindings


def check_authorization(auth, proposal, expected):
    require(set(auth) == {'version', 'kind', 'approved', 'proposal_sha256', 'scope', 'selected_controls',
                         'statement', 'authenticated_operator'}, 'Complete explicit authorization required.')
    require(type(auth['version']) is int and auth['version'] == 1 and auth['kind'] == 'relayed-user-conversation'
            and auth['approved'] is True and auth['authenticated_operator'] is None
            and auth['proposal_sha256'] == expected and auth['scope'] == 'disposable-offline-recovery-only',
            'Absent, wrong or out-of-scope recovery authorization.')
    require(auth['selected_controls'] == authorization_choices(proposal), 'Authorization selects different whole controls.')
    require(isinstance(auth['statement'], str) and 1 <= len(auth['statement'].strip()) <= 8000,
            'Relayed conversation provenance is required; no authenticated identity is inferred.')


def decision_path(root, proposal_sha256):
    return local_path(Path(root) / 'output/adoption-decisions' / proposal_sha256 / 'decision.json', Path(root).resolve())


def check_decision(record, proposal_pin, auth_pin, auth, bindings):
    require(set(record) == {'version', 'kind', 'decision_id', 'recorded_at', 'proposal', 'authorization', 'bindings',
                           'conditions', 'previous_record_sha256', 'record_sha256'}, 'Malformed recovery decision.')
    payload = {k: v for k, v in record.items() if k != 'record_sha256'}
    require(record['record_sha256'] == digest(payload), 'Recovery decision integrity failed.')
    require(record['version'] == 1 and record['kind'] == KIND and record['proposal'] == proposal_pin
            and record['authorization'] == {**auth_pin, 'record': auth} and record['bindings'] == bindings
            and record['conditions'] == CONDITIONS and record['previous_record_sha256'] is None,
            'Stale or conflicting recovery decision.')
    require(str(uuid.UUID(record['decision_id'])) == record['decision_id'] and type(record['recorded_at']) is int
            and record['recorded_at'] > 0, 'Invalid decision ID/recording time.')


def record_decision(proposal_path, proposal_sha256, authorization_path, root=ROOT):
    require(os.getenv('SEND_MODE', 'dry-run') == 'dry-run', 'Recovery requires dry-run.')
    root = Path(root).resolve()
    proposal_path, authorization_path = local_path(proposal_path, root), local_path(authorization_path, root)
    proposal, bindings = proposal_inputs(proposal_path, proposal_sha256, root)
    auth_hash = sha(authorization_path)
    auth = pinned(authorization_path, auth_hash, root)
    check_authorization(auth, proposal, proposal_sha256)
    proposal_pin = {'path': rel(proposal_path, root), 'sha256': proposal_sha256}
    auth_pin = {'path': rel(authorization_path, root), 'sha256': auth_hash}
    target = decision_path(root, proposal_sha256)
    require(not proposal_path.is_relative_to(target.parent) and not authorization_path.is_relative_to(target.parent),
            'Decision inputs must be outside the owned decision directory.')
    target.parent.mkdir(parents=True, exist_ok=True)
    with local_lock(target.parent / 'decision.lock'):
        owner = target.parent / 'owner.json'
        marker = {'version': 1, 'proposal_sha256': proposal_sha256}
        if owner.exists():
            require(json.loads(owner.read_bytes()) == marker, 'Decision directory ownership mismatch.')
        else:
            require(not any(p.name != 'decision.lock' for p in target.parent.iterdir()), 'Unowned decision directory.')
            with owner.open('x', encoding='utf-8') as handle:
                handle.write(_json(marker)); handle.flush(); os.fsync(handle.fileno())
        if target.exists():
            record = json.loads(target.read_bytes())
            check_decision(record, proposal_pin, auth_pin, auth, bindings)
        else:
            payload = {'version': 1, 'kind': KIND, 'decision_id': str(uuid.uuid4()), 'recorded_at': int(time.time()),
                       'proposal': proposal_pin, 'authorization': {**auth_pin, 'record': auth}, 'bindings': bindings,
                       'conditions': CONDITIONS, 'previous_record_sha256': None}
            record = {**payload, 'record_sha256': digest(payload)}
            temporary = target.with_name(uuid.uuid4().hex + '.pending')
            # Atomic, exclusive publication: never replace an existing decision.
            with temporary.open('x', encoding='utf-8') as handle:
                handle.write(_json(record)); handle.flush(); os.fsync(handle.fileno())
            os.link(temporary, target)
            temporary.unlink()
    return {'decision_path': rel(target, root), 'decision_sha256': sha(target), 'decision_id': record['decision_id']}


def load_decision(path, expected, root=ROOT):
    root = Path(root).resolve()
    record = pinned(path, expected, root)
    require(local_path(path, root) == decision_path(root, record['proposal']['sha256']), 'Not the canonical append-only decision.')
    proposal, bindings = proposal_inputs(record['proposal']['path'], record['proposal']['sha256'], root)
    pin = {k: record['authorization'][k] for k in ('path', 'sha256')}
    auth = pinned(pin['path'], pin['sha256'], root)
    check_authorization(auth, proposal, record['proposal']['sha256'])
    check_decision(record, record['proposal'], pin, auth, bindings)
    return {'pin': {'path': rel(path, root), 'sha256': expected}, 'record': record}


def resolve(partitions, bindings):
    """Account for approved mutable differences only; do not rewrite any record."""
    actual = {s['path']: (s, db) for s, db in partitions}
    expected = {s['path']: s for s in bindings['sources']}
    require(len(actual) == len(partitions) == len(expected) and set(actual) == set(expected), 'Every approved source is required, without substitutions.')
    require(len({s['source_id'] for s, _ in partitions}) == len(partitions), 'Duplicate inventory labels cannot identify recovery copies.')
    for name, (s, db) in actual.items():
        old = expected[name]
        require(source_key(s) == source_key(old) and control_rows(s, db) == old['original_control'], 'Stale source or control binding.')
        require(summary(db) == old['after'], 'Migrated history differs from the approved rehearsal.')
    replacements, chosen = {}, []
    for item in bindings['identities']:
        key = (item['namespace'], item['identity'])
        candidate = item['proposed_candidate']
        approved_binding = candidate['binding']
        source, db = actual[approved_binding['path']]
        require({**binding(source, db), 'source_id': approved_binding['source_id']} == approved_binding,
                'Selected source identity/hash differs from the approved candidate.')
        row = control(source, db)
        require(row == candidate['whole_original_control'] and (row['evidence_kind'], row['integration_id']) == key,
                'Whole selected control identity mismatch.')
        peers = [(s, data) for s, data in partitions if (s['evidence_kind'], s['identity']) == key]
        retained = {entry['binding']['path']: (state['control'], entry['binding'])
                    for state in item['competing_states'].values() for entry in state['sources']}
        require(set(retained) == {s['path'] for s, _ in peers}, 'Missing or additional competing history.')
        for peer, data in peers:
            original, old_binding = retained[peer['path']]
            require(control(peer, data) == original and digest(original) == old_binding['control_sha256']
                    and {**binding(peer, data), 'source_id': old_binding['source_id']} == old_binding,
                    'Retained state/source binding mismatch.')
            changed = {k for k in row.keys() | original.keys() if row.get(k) != original.get(k)}
            require(changed <= MUTABLE, 'Recovery cannot waive other control differences.')
            require(fingerprints(data) <= fingerprints(db), 'Selected source lacks complete non-control history.')
        require(digest(sorted(fingerprints(db))) == candidate['immutable_union_sha256'], 'Approved immutable history changed.')
        replacements[key] = {**row, 'enabled': 0, 'paused': 1}
        chosen.append({'namespace': key[0], 'identity': key[1], 'source': source['source_id'],
                       'approved_binding': approved_binding, 'current_binding': binding(source, db)})
    return replacements, chosen


def control_rows(source, db):
    return source.get('original_control', db['rows'].get('gmail_control', []))


def metadata(bundle, context, sources, artifact_root, root):
    record = context['record']
    copies = [{k: s[k] for k in ('source_id', 'path', 'snapshot', 'adopted_copy', 'provenance')} |
              {'snapshot_sha256': sha(local_path(s['snapshot'], root)), 'copy_sha256': sha(local_path(s['adopted_copy'], root))}
              for s in sources]
    artifacts = [{'original': p, 'copy': rel(artifact_root / local_path(p, root).relative_to(root), root), 'sha256': h}
                 for p, h in record['bindings']['artifacts'].items()]
    inputs = [{'name': name, 'path': rel(artifact_root.parent / (name + '.json'), root),
               'sha256': pin['sha256']} for name, pin in [('decision', context['pin']),
                ('proposal', record['proposal']), ('authorization', record['authorization'])]]
    payload = {**CONDITIONS, 'decision': context['pin'], 'decision_record_sha256': record['record_sha256'],
               'proposal_sha256': record['proposal']['sha256'], 'source_sha256': bundle['source_sha256'],
               'catalog_sha256': digest(bundle['catalog']), 'partitions_sha256': digest(bundle['partitions']),
               'sources': copies, 'artifacts': artifacts, 'input_copies': inputs}
    return {**payload, 'record_sha256': digest(payload)}


def validate_bundle(path, expected_sha256, root=ROOT):
    """Validate an operator-recovery bundle; missing coverage metadata is fatal.

    The external file pin is required. This validates offline integrity only;
    future enrollment enforcement and mailbox-coverage clearance do not exist.
    """
    from app.adoption import catalog, preserved
    root = Path(root).resolve()
    bundle = pinned(path, expected_sha256, root)
    require(all(bundle.get(k) == v for k, v in CONDITIONS.items()) and bundle.get('sendable') is False
            and bundle['operational_enrollment'] is False, 'Missing or altered mandatory recovery coverage block.')
    info = bundle['recovery']
    require(info['record_sha256'] == digest({k: v for k, v in info.items() if k != 'record_sha256'}), 'Recovery metadata integrity failed.')
    context = load_decision(info['decision']['path'], info['decision']['sha256'], root)
    record = context['record']
    input_hashes = {'decision': context['pin']['sha256'], 'proposal': record['proposal']['sha256'],
                    'authorization': record['authorization']['sha256']}
    require(len(info['input_copies']) == 3 and {c['name']: c['sha256'] for c in info['input_copies']} == input_hashes,
            'Recovery input copies are missing or inconsistent.')
    for copy in info['input_copies']:
        file = local_path(copy['path'], root)
        require(file.is_relative_to(local_path(path, root).parent) and sha(file) == copy['sha256'], 'Archived recovery input changed.')
    require(all(info.get(k) == v for k, v in CONDITIONS.items()) and info.get('sendable') is False
            and info['decision_record_sha256'] == record['record_sha256']
            and info['proposal_sha256'] == record['proposal']['sha256']
            and info['source_sha256'] == bundle['source_sha256']
            and info['catalog_sha256'] == digest(bundle['catalog'])
            and info['partitions_sha256'] == digest(bundle['partitions']), 'Recovery metadata/decision binding mismatch.')
    approved = {s['path']: s for s in record['bindings']['sources']}
    require(len(info['sources']) == len(approved) and {s['path'] for s in info['sources']} == set(approved), 'Recovery bundle omits sources.')
    partitions = []
    for copy in info['sources']:
        for field, pin in [('snapshot', 'snapshot_sha256'), ('adopted_copy', 'copy_sha256')]:
            file = local_path(copy[field], root)
            require(file.is_relative_to(local_path(path, root).parent) and sha(file) == copy[pin], 'Recovery copy changed or escaped its bundle.')
        before, after = database(local_path(copy['snapshot'], root)), database(local_path(copy['adopted_copy'], root))
        original = approved[copy['path']]
        require(summary(before) == original['before'], 'Recovery backup no longer matches approval.')
        preserved(before, after)
        partitions.append(({**original, 'source_id': copy['source_id'], 'provenance': copy['provenance'],
                            'original_control': before['rows'].get('gmail_control', [])}, after))
    require(len(info['artifacts']) == len(record['bindings']['artifacts'])
            and {a['original']: a['sha256'] for a in info['artifacts']} == record['bindings']['artifacts'], 'Missing recovery artifact references.')
    for artifact in info['artifacts']:
        file = local_path(artifact['copy'], root)
        require(file.is_relative_to(local_path(path, root).parent) and sha(file) == artifact['sha256'], 'Recovery artifact changed.')
    indexed = catalog(partitions, root=root, recovery=context)
    require(not indexed['conflicts'], 'Recovery history no longer passes strict catalog checks.')
    expected_catalog = {**indexed, 'all_sources_verified': True}
    require(relative_record(bundle['catalog'], root) == relative_record(expected_catalog, root), 'Recovery catalog differs from retained history.')
    expected_partitions = [{**selection, 'database': next(s['adopted_copy'] for s in info['sources'] if s['source_id'] == selection['source'])}
                           for selection in indexed['selected_partitions']]
    require(relative_record(bundle['partitions'], root) == relative_record(expected_partitions, root) and bundle['controls'] == {'enabled': False, 'paused': True},
            'Recovery selected partitions/controls changed.')
    return {'valid': True, **CONDITIONS, 'decision_id': record['decision_id']}
