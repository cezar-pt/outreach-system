"""Offline, namespace-preserving adoption bundles; never enroll a sending database."""
import json
import os
from pathlib import Path
import re
import uuid

from sqlalchemy import select

from app import identity
from app import schema as s
from app.adoption_inventory import database, inventory, local_path, rel, sha, summary
from app.adoption_lineage import resolve
from app.concepts import _hash, _json, local_readonly_engine, package_status
from app.db import make_engine, migrate, snapshot_sqlite
from app.paths import ROOT
from app.review_lock import local_lock


def write_json(path, value):
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    with temporary.open('x', encoding='utf-8') as handle:
        handle.write(_json(value))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def preserved(before, after):
    """All old columns/rows survive migration; only sending switches may tighten."""
    for table, rows in before['rows'].items():
        if table == 'alembic_version':
            continue
        columns = set(rows[0]) if rows else set()
        expected = rows
        actual = [{k: r[k] for k in columns} for r in after['rows'].get(table, [])]
        if table in {'gmail_control', 'simulation_control'}:
            if any(('enabled' in r and r['enabled'] != 0) or r.get('paused') != 1
                   for r in after['rows'].get(table, [])):
                raise ValueError('Copied controls are not disabled/paused: ' + table)
            def disabled(values):
                return [{**r, **({'enabled': 0} if 'enabled' in r else {}),
                         **({'paused': 1} if 'paused' in r else {})} for r in values]
            expected, actual = disabled(expected), disabled(actual)
        if sorted(expected, key=_json) != sorted(actual, key=_json):
            raise ValueError('Migration changed existing records: ' + table)


def verify_history(path, artifacts_root):
    """Reuse immutable revision, package, attempt and stop verifiers without a client."""
    from app.gmail_delivery import attempt_snapshot, authorization_history
    from app.gmail_correlation import verified_associations, classification_history
    from app.gmail_mailbox import raw_message
    from app.gmail_stops import _history
    from app.message_review import load_revisions
    import hashlib
    db = database(path)
    if db['integrity'] != ['ok'] or db['foreign_keys']:
        raise ValueError('Database integrity/foreign-key verification failed.')
    if db['rows'].get('gmail_control') and any(rows for table, rows in db['rows'].items() if table.startswith('simulation_')):
        raise ValueError('Simulation records cannot be adopted as Gmail history.')
    engine = local_readonly_engine('sqlite:///' + str(path))
    try:
        with engine.connect() as conn:
            for row in db['rows'].get('gmail_control', []):
                config = json.loads(row['config_json'])
                if (_hash(_json(config)) != row['config_sha256'] or config['evidence_kind'] != row['evidence_kind']
                        or config['sender_email'] != identity.load().sender_email
                        or config['mailbox_email'] != identity.load().sender_email):
                    raise ValueError('Gmail identity/configuration integrity failed.')
                verified_associations(conn, row)
            for revision in {r['revision_id'] for r in db['rows'].get('gmail_authorizations', [])}:
                authorization_history(conn, revision)
            for row in db['rows'].get('gmail_attempts', []):
                attempt_snapshot(row)
                if row['evidence_json'] and _hash(_json(json.loads(row['evidence_json']))) != row['evidence_sha256']:
                    raise ValueError('Gmail attempt evidence changed.')
            for row in db['rows'].get('gmail_mailbox_messages', []):
                resource = json.loads(row['resource_json'])
                raw, _ = raw_message(resource)
                if resource['id'] != row['provider_id'] or hashlib.sha256(raw).hexdigest() != row['content_sha256']:
                    raise ValueError('Mailbox evidence changed.')
                classification_history(conn, row)
            for table in ('gmail_authorizations', 'gmail_sent_associations', 'gmail_reclassifications',
                          'campaign_targeting', 'recipient_geography', 'owner_test_reviews'):
                for row in db['rows'].get(table, []):
                    if _hash(_json(json.loads(row['record_json']))) != row['record_sha256']:
                        raise ValueError('Immutable record integrity failed: ' + table)
            for lead_id in {r['lead_id'] for r in db['rows'].get('gmail_stop_reviews', [])}:
                _history(conn, lead_id)
            materialized = {r['outbox_id'] for r in db['rows'].get('email_materializations', [])}
            for message in conn.execute(select(s.outbox)).mappings():
                if message['id'] not in materialized:
                    continue
                for item in load_revisions(conn, message, artifacts_root):
                    mat = item['materialization']
                    sender = json.loads(mat['trace_json'])['sender_configuration']
                    if sender.get('raster_bundle_id'):
                        from app.raster import load_bundle
                        load_bundle(sender['raster_bundle_id'], sender['raster_manifest_sha256'],
                                    mat['package_id'], mat['package_manifest_sha256'], artifacts_root)
                    if sender.get('signature'):
                        from app.signature import load_signature
                        load_signature(sender['signature'], artifacts_root)
                    status = package_status(mat['package_id'], artifacts_root)
                    if status['manifest_sha256'] != mat['package_manifest_sha256'] or not any(
                        r['review_id'] == mat['approval_id'] and r['record_sha256'] == mat['approval_record_sha256']
                        for r in status['reviews']):
                        raise ValueError('Historical package/approval dependency missing or changed.')
    finally:
        engine.dispose()


def catalog(partitions, lineage=None, artifacts=None, root=ROOT, recovery=None):
    """Compare, never concatenate histories. Exact overlaps count once per namespace."""
    records, attempts, providers, requests, identities, groups, namespaces = {}, {}, {}, {}, {}, {}, {}
    stops, conflicts, overlap, lineage_overlap = [], [], 0, 0
    replacements, lineage_report = resolve(partitions, lineage, artifacts, root)
    conflicts.extend(lineage_report['conflicts'])
    recovery_report, recovery_overlap = None, 0
    if recovery is not None:
        from app.adoption_recovery import resolve as recover, CONDITIONS
        if lineage is not None:
            raise ValueError('Receipt lineage and operator recovery are separate modes.')
        try:
            replacements, chosen = recover(partitions, recovery['record']['bindings'])
            recovery_report = {**CONDITIONS, 'decision': recovery['pin'], 'selections': chosen}
        except (ValueError, KeyError, TypeError) as exc:
            replacements = {}
            conflicts.append({'kind': 'operator_recovery_blocked', 'detail': str(exc)})
    for source, db in partitions:
        namespace = source['evidence_kind']
        identity = source['identity']
        sid = source['source_id']
        if identity in namespaces and namespaces[identity] != namespace:
            conflicts.append({'kind': 'evidence_namespace_conflict', 'identity': identity, 'source': sid})
        namespaces[identity] = namespace
        comparison = {**db['rows']}
        if (namespace, identity) in replacements:
            comparison['gmail_control'] = [replacements[(namespace, identity)]]
        fingerprints = {(table, _hash(_json(row))) for table, rows in comparison.items()
                        if table != 'alembic_version' for row in rows}
        groups.setdefault((namespace, identity), []).append((sid, fingerprints))
        for table, rows in db['rows'].items():
            if table == 'alembic_version':
                continue
            for row in rows:
                original_digest = _hash(_json(row))
                if table in {'suppressions', 'gmail_contact_holds', 'gmail_stop_reviews'} or table == 'gmail_control' and row['review_hold']:
                    stops.append({'namespace': namespace, 'source': sid, 'table': table, 'record': row})
                if table == 'gmail_control' and (namespace, identity) in replacements:
                    row = replacements[(namespace, identity)]
                key = (namespace, identity, table, _json([row[k] for k in db['keys'][table]]))
                digest = _hash(_json(row))
                if key in records:
                    if records[key]['sha256'] != digest:
                        conflicts.append({'kind': 'divergent_history', 'table': table, 'identity': identity,
                                          'key': key[-1], 'sources': records[key]['sources'] + [sid],
                                          'different_columns': sorted(k for k in set(row) | set(records[key]['row'])
                                                                      if row.get(k) != records[key]['row'].get(k)),
                                          'resolution': 'Review saved versions; no automatic winner or field merge.'})
                    else:
                        if original_digest in records[key]['original_sha256']:
                            overlap += 1
                        else:
                            if recovery is None:
                                lineage_overlap += 1
                            else:
                                recovery_overlap += 1
                        records[key]['original_sha256'].add(original_digest)
                        records[key]['sources'].append(sid)
                else:
                    records[key] = {'sha256': digest, 'original_sha256': {original_digest}, 'sources': [sid], 'row': row}
                if table == 'leads':
                    lead_key = (namespace, row['id'])
                    if lead_key in identities and identities[lead_key] != row['email_key']:
                        conflicts.append({'kind': 'lead_identity_conflict', 'source': sid, 'lead_id': row['id']})
                    identities[lead_key] = row['email_key']
        meta = {r['attempt_id']: r for r in db['rows'].get('gmail_attempts', [])}
        for row in db['rows'].get('send_attempts', []):
            key = namespace + ':' + row['id']
            combined = {'attempt': row, 'gmail': meta.get(row['id'])}
            digest = _hash(_json(combined))
            if key in attempts and attempts[key]['sha256'] != digest:
                conflicts.append({'kind': 'attempt_identity_conflict', 'attempt_id': row['id'], 'source': sid})
            else:
                entry = attempts.setdefault(key, {'sha256': digest, 'record': combined, 'sources': []})
                entry['sources'].append(sid)
            if row['id'] in meta:
                for field, seen in [('provider_message_id', providers), ('request_id', requests)]:
                    value = meta[row['id']][field]
                    if value:
                        external_key = (namespace, value)
                        if external_key in seen and seen[external_key] != row['id']:
                            conflicts.append({'kind': field + '_collision', 'source': sid, 'value': value})
                        seen[external_key] = row['id']
    quotas = {}
    for key, entry in attempts.items():
        namespace = key.split(':', 1)[0]
        quotas[namespace] = quotas.get(namespace, 0) + bool(entry['record']['gmail'])
    selected = []
    for (namespace, identity), snapshots in groups.items():
        complete = [sid for sid, values in snapshots if all(other <= values for _, other in snapshots)]
        if (namespace, identity) in replacements:
            # The selected DB must contain the complete terminal control, not an
            # earlier DB made comparable by the alias above.
            terminal = replacements[(namespace, identity)]
            complete = [sid for sid in complete if next(db for src, db in partitions if src['source_id'] == sid)
                        ['rows']['gmail_control'] == [terminal]]
            if recovery_report is not None:
                selected_id = next(c['source'] for c in recovery_report['selections']
                                   if (c['namespace'], c['identity']) == (namespace, identity))
                complete = [sid for sid in complete if sid == selected_id]
        if complete:
            selected.append({'namespace': namespace, 'identity': identity, 'source': sorted(complete)[0],
                             'provenance_sources': [sid for sid, _ in snapshots]})
        else:
            union = set().union(*(values for _, values in snapshots))
            missing = {sid: {table: sum(t == table for t, _ in union - values)
                             for table in sorted({t for t, _ in union - values})} for sid, values in snapshots}
            conflicts.append({'kind': 'no_complete_history', 'identity': identity,
                              'missing_record_counts_by_source': missing,
                              'resolution': 'No single preserved snapshot contains all records. Explicit reconciliation is required; no blind union.'})
    return {'exact_overlaps': overlap, 'resolved_control_overlaps': lineage_overlap,
            'operator_selected_control_overlaps': recovery_overlap, 'recovery': recovery_report, 'selected_partitions': selected,
            'unique_attempts': attempts, 'reserved_quota_by_namespace': quotas,
            'stop_provenance': stops, 'conflicts': conflicts, 'lineage': lineage_report,
            'quota_policy': 'Count each Gmail reservation once by evidence namespace and attempt ID; conflicts block adoption. No quota reset or live remaining-capacity claim.'}


def rehearse(spec, run_id, root=ROOT, lineage_path=None, recovery_path=None, recovery_sha256=None):
    if os.getenv('SEND_MODE', 'dry-run') != 'dry-run':
        raise ValueError('Rehearsal requires dry-run.')
    if not re.fullmatch('[a-zA-Z0-9_-]{1,32}', run_id):
        raise ValueError('Use a short literal run ID (letters, numbers, underscore or dash).')
    root = Path(root).resolve()
    from app import adoption_recovery as recover
    recovery = None
    if recovery_path is not None or recovery_sha256 is not None:
        if lineage_path is not None or recovery_path is None or recovery_sha256 is None:
            raise ValueError('Recovery needs an exact decision path/hash and cannot be mixed with receipt lineage.')
        recovery = recover.load_decision(recovery_path, recovery_sha256, root)
    lineage, lineage_pin, lineage_bytes = None, None, None
    if lineage_path is not None:
        import hashlib
        path = local_path(lineage_path, root)
        lineage_bytes = path.read_bytes()
        lineage = json.loads(lineage_bytes)
        if not isinstance(lineage, dict):
            raise ValueError('Lineage document must be an object.')
        lineage_pin = {'path': rel(path, root), 'sha256': hashlib.sha256(lineage_bytes).hexdigest()}
    base = local_path(root / 'output/adoption-rehearsals', root)
    target = local_path(base / run_id, root)
    inputs = spec if lineage_pin is None else {'inventory': spec, 'lineage': lineage_pin}
    if recovery is not None:
        inputs = {'inventory': spec, 'recovery': recovery['pin']}
    input_hash = _hash(_json(inputs))
    found = inventory(spec, root)
    if recovery is not None:
        approved = recovery['record']['bindings']
        if (sorted((recover.source_key(s) for s in found['sources']), key=_json)
                != sorted((recover.source_key(s) for s in approved['sources']), key=_json)
                or found['artifacts'] != approved['artifacts']):
            raise ValueError('Current inventory differs from approved recovery sources/artifacts; no substitution.')
    if lineage_pin and local_path(lineage_pin['path'], root).is_relative_to(base):
        raise ValueError('Rehearsal outputs cannot supply lineage decisions.')
    for source in found['sources']:
        if local_path(source['path'], root).is_relative_to(base):
            raise ValueError('Rehearsal outputs cannot be source databases.')
    if any(local_path(p, root).is_relative_to(base) for p in found['preservation'] | found['artifacts']):
        raise ValueError('Rehearsal outputs cannot be original artifacts/manifests.')
    # Check source/output separation before creating even the ownership lock.
    with local_lock(local_path(base / ('.' + run_id + '.claim.lock'), root)):
        # No caller-selected writable DB/artifact path; existing directories need our marker.
        if target.exists():
            marker = target / 'owner.json'
            if not marker.is_file() or json.loads(marker.read_bytes()) != {'version': 1, 'input_sha256': input_hash}:
                raise ValueError('Destination is not this rehearsal; refusing to write.')
            for path in target.rglob('*'):
                local_path(path, root)
        else:
            target.mkdir(parents=True, exist_ok=False)
            write_json(target / 'owner.json', {'version': 1, 'input_sha256': input_hash})
    with local_lock(target / 'rehearsal.lock'):
        if inventory(spec, root) != found:
            raise ValueError('Sources changed while waiting for rehearsal ownership; retry after review.')
        code_root = Path(__file__).resolve().parent.parent
        implementation = {p.relative_to(code_root).as_posix(): sha(p) for p in [
            code_root / 'app/adoption.py', code_root / 'app/adoption_inventory.py', code_root / 'app/db.py',
            code_root / 'app/adoption_lineage.py',
            code_root / 'app/adoption_recovery.py',
            *sorted((code_root / 'migrations/versions').glob('*.py'))]}
        source_hash = _hash(_json({'inventory': found, 'implementation': implementation, 'lineage': lineage_pin,
                                  'recovery': recovery['pin'] if recovery else None}))
        report_file = target / 'report.json'
        if report_file.is_file():
            prior = json.loads(report_file.read_bytes())
            if prior['source_sha256'] != source_hash:
                raise ValueError('Sources changed; use a new run ID after reviewing the changed inventory.')
            if prior['state'] == 'complete':
                for name, digest in prior['output_hashes'].items():
                    if sha(local_path(target / name, root)) != digest:
                        raise ValueError('Completed rehearsal output changed; no silent overwrite.')
                if recovery is not None:
                    bundle = target / ('pass-' + str(prior['pass'])) / 'adopted.json'
                    recover.validate_bundle(bundle, prior['output_hashes'][bundle.relative_to(target).as_posix()], root)
                return {**prior, 'reused': True}
        number = len(list(target.glob('pass-*'))) + 1
        work = target / ('pass-' + str(number))
        work.mkdir(exist_ok=False)
        report = {'version': 1, 'run_id': run_id, 'state': 'running', 'sendable': False,
                  'source_sha256': source_hash, 'inventory': found, 'sources': [],
                  'implementation': implementation,
                  'lineage_input': lineage_pin,
                  'recovery_input': recovery['pin'] if recovery else None,
                  'errors': list(found['errors']), 'recovery': [], 'pass': number,
                  'output_hashes': {}, 'report_path': rel(report_file, root),
                  'supported_adoption': 'Verified partitioned offline bundle only; no sending enrollment, path repinning, history merge or authorization.'}
        write_json(report_file, report)
        if lineage_bytes is not None:
            with (work / 'lineage-input.json').open('xb') as handle:
                handle.write(lineage_bytes)
        if recovery is not None:
            for name, pin in [('decision', recovery['pin']), ('proposal', recovery['record']['proposal']),
                              ('authorization', recovery['record']['authorization'])]:
                recover.pinned(pin['path'], pin['sha256'], root)
                with (work / (name + '.json')).open('xb') as handle:
                    handle.write(local_path(pin['path'], root).read_bytes())
                if sha(work / (name + '.json')) != pin['sha256']:
                    raise ValueError('Recovery input changed while copying.')
        artifact_root = work / 'artifacts'
        artifact_root.mkdir()
        for name, digest in found['artifacts'].items():
            path = local_path(name, root)
            if not path.is_file() or sha(path) != digest:
                continue
            destination = artifact_root / path.relative_to(root)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open('xb') as handle:
                handle.write(path.read_bytes())
            if sha(destination) != digest:
                raise ValueError('Artifact changed during snapshot.')
        partitions = []
        for source in found['sources']:
            sid = source['source_id']
            before_path, after_path, restored = (work / folder / (sid + '.db') for folder in ('before', 'after', 'restored'))
            item = {**source, 'snapshot': rel(before_path, root), 'adopted_copy': rel(after_path, root)}
            try:
                snapshot_sqlite(local_path(source['path'], root), before_path)
                before = database(before_path)
                if summary(before) != source['before']:
                    raise ValueError('Source changed while taking its consistent snapshot.')
                if before['integrity'] != ['ok'] or before['foreign_keys']:
                    raise ValueError('Source integrity/foreign keys invalid.')
                snapshot_sqlite(before_path, after_path)
                engine = make_engine('sqlite:///' + str(after_path))
                try:
                    migrate(engine)
                    with engine.begin() as conn:
                        conn.execute(s.gmail_control.update().values(enabled=0, paused=1))
                        conn.execute(s.simulation_control.update().values(paused=1))
                finally:
                    engine.dispose()
                after = database(after_path)
                preserved(before, after)
                verify_history(after_path, artifact_root)
                item['after'] = summary(after)
                item['preserved'] = True
                partitions.append(({**source, 'original_control': before['rows'].get('gmail_control', [])}, after))
            except Exception as exc:
                # Keep failed copies and exact errors private; never apply recovery to originals.
                item['error'] = type(exc).__name__ + ': ' + str(exc)
                report['errors'].append({'kind': 'source_rehearsal_failed', 'source': sid, 'detail': item['error']})
            finally:
                if before_path.is_file():
                    try:
                        snapshot_sqlite(before_path, restored)
                        if database(restored) != database(before_path):
                            raise ValueError('Restored backup differs.')
                        report['recovery'].append({'source': sid, 'restored': rel(restored, root), 'verified': True})
                    except Exception as exc:
                        report['errors'].append({'kind': 'restore_failed', 'source': sid, 'detail': str(exc)})
                report['sources'].append(item)
                write_json(report_file, report)
        report['catalog'] = catalog(partitions, lineage, found['artifacts'], root, recovery)
        report['catalog']['all_sources_verified'] = len(partitions) == len(found['sources'])
        report['errors'].extend(report['catalog']['conflicts'])
        report['source_files_unchanged'] = all(local_path(p, root).is_file() and sha(local_path(p, root)) == digest
                                             for p, digest in (found['preservation'] | found['artifacts']).items())
        for source in found['sources']:
            original = local_path(source['path'], root)
            if sha(original) != source['sha256'] or summary(database(original)) != source['before']:
                report['source_files_unchanged'] = False
        if not report['source_files_unchanged']:
            report['errors'].append({'kind': 'original_source_changed', 'resolution': 'Investigate concurrent external changes; no original was opened writable by this command.'})
        if lineage_pin and (not local_path(lineage_pin['path'], root).is_file()
                            or sha(local_path(lineage_pin['path'], root)) != lineage_pin['sha256']):
            report['errors'].append({'kind': 'lineage_input_changed'})
        if recovery is not None:
            recover.load_decision(recovery['pin']['path'], recovery['pin']['sha256'], root)
        report['state'] = 'blocked' if report['errors'] else 'complete'
        if report['state'] == 'complete':
            # This is the adoption commit point. Partition provenance and quota/stop union
            # are required together; none of these copies is a new empty integration.
            bundle = {'version': 1, 'sendable': False, 'source_sha256': source_hash,
                'partitions': [{**selection, 'database': next(r['adopted_copy'] for r in report['sources']
                                                           if r['source_id'] == selection['source'])}
                               for selection in report['catalog']['selected_partitions']],
                'catalog': report['catalog'], 'controls': {'enabled': False, 'paused': True},
                'operational_enrollment': False}
            if recovery is not None:
                bundle.update(recover.CONDITIONS)
                bundle['recovery'] = recover.metadata(bundle, recovery, report['sources'], artifact_root, root)
                pending = work / 'pending-bundle.json'
                write_json(pending, bundle)
                recover.validate_bundle(pending, sha(pending), root)
                os.replace(pending, work / 'adopted.json')
            else:
                write_json(work / 'adopted.json', bundle)
        report['output_hashes'] = {p.relative_to(target).as_posix(): sha(p) for p in work.rglob('*') if p.is_file()}
        write_json(report_file, report)
        return report
