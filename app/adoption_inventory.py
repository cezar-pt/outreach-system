"""Explicit local source inventory. No provider access or writable source connections."""
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from app.concepts import _json, _hash
from app.paths import capture_artifact, portable

# Set only inside one explicit supervised invocation (see invocation_memo).
_MEMO = None


@contextmanager
def invocation_memo():
    """Reuse validations within one short supervised invocation.

    Repeated gates otherwise re-hash and re-walk the same unchanged evidence many
    times inside the fixed freshness window. A file is re-hashed whenever its size,
    modification/change time or identity differs; first use always reads content.
    Path link verdicts already established in this invocation are reused.
    """
    global _MEMO
    previous, _MEMO = _MEMO, {'paths': {}, 'hashes': {}}
    try:
        yield
    finally:
        _MEMO = previous


def sha(path):
    key = None
    if _MEMO is not None:
        status = os.stat(path)
        key = (os.path.abspath(path), status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns)
        if key in _MEMO['hashes']:
            return _MEMO['hashes'][key]
    with Path(path).open('rb') as stream:
        value = hashlib.file_digest(stream, 'sha256').hexdigest()
    if key is not None and _MEMO is not None:
        _MEMO['hashes'][key] = value
    return value


def local_path(value, root):
    key = (str(value), str(root))
    if _MEMO is not None and key in _MEMO['paths']:
        return _MEMO['paths'][key]
    path = Path(value)
    if not path.is_absolute():
        path = root / path
    if not path.is_relative_to(root) or any(p.is_symlink() or p.is_junction() for p in [path, *path.parents] if p != root.parent):
        raise ValueError('Source/destination must be a local non-linked path inside the project.')
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError('Path escaped the project.')
    if _MEMO is not None:
        _MEMO['paths'][key] = resolved
    return resolved


def rel(value, root):
    """Project-relative text for a contained path; inventories never record machine paths."""
    return portable(local_path(value, root), root)


def names(value, path, root):
    """A stored path refers to `path`: its project-relative form, or (records written before paths were stored
    project-relative) an absolute path to the same place inside this project."""
    try:
        return isinstance(value, str) and rel(value, root) == rel(path, root)
    except (ValueError, OSError):
        return False


def relative_record(value, root):
    """A stored record with absolute paths inside this project (written before paths were stored project-relative)
    rewritten to the project-relative form, for comparison only; hash pins still cover the stored bytes."""
    if isinstance(value, dict):
        return {relative_record(k, root): relative_record(v, root) for k, v in value.items()}
    if isinstance(value, list):
        return [relative_record(v, root) for v in value]
    if isinstance(value, str) and Path(value).is_absolute() and Path(value).is_relative_to(root):
        return rel(value, root)
    return value


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


def database(path):
    """A single read transaction returns complete records, including unknown tables."""
    with closing(sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN')
        integrity = [r[0] for r in conn.execute('PRAGMA quick_check')]
        foreign_keys = [list(r) for r in conn.execute('PRAGMA foreign_key_check')]
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        rows, keys = {}, {}
        for table in tables:
            keys[table] = [r[1] for r in sorted(conn.execute('PRAGMA table_info(' + quoted(table) + ')'), key=lambda r: r[5]) if r[5]]
            values = [dict(r) for r in conn.execute('SELECT * FROM ' + quoted(table))]
            rows[table] = sorted(values, key=_json)
        version = rows.get('alembic_version', [])
        return {'version': version[0]['version_num'] if len(version) == 1 else None,
                'integrity': integrity, 'foreign_keys': foreign_keys, 'rows': rows, 'keys': keys}


def summary(db):
    return {**{k: db[k] for k in ('version', 'integrity', 'foreign_keys')},
            'counts': {k: len(v) for k, v in db['rows'].items()},
            'table_sha256': {k: _hash(_json(v)) for k, v in db['rows'].items()}}


def inventory(spec, root):
    required = {'version', 'operational_database', 'preservation_manifests', 'history_records', 'additional_databases', 'artifact_files'}
    if set(spec) != required or spec['version'] != 1 or not spec['preservation_manifests']:
        raise ValueError('Complete explicit version-1 inventory and preservation manifests required.')
    root = Path(root).resolve()
    operational = local_path(spec['operational_database'], root)
    expected, origins, errors = {}, {}, []
    candidates = {rel(operational, root): ['operational_database']}
    required_sources = {rel(operational, root)}
    artifacts = {}

    def candidate(value, origin, required=False):
        path = rel(value, root)
        candidates.setdefault(path, []).append(origin)
        if required:
            required_sources.add(path)

    def pin(value, digest, origin):
        path = rel(value, root)
        if path in expected and expected[path] != digest:
            errors.append({'kind': 'inconsistent_preservation_hash', 'path': path, 'origin': origin})
        expected[path] = digest
        origins.setdefault(path, []).append(origin)

    for value in spec['preservation_manifests']:
        path = local_path(value, root)
        content = json.loads(path.read_bytes())
        if not isinstance(content, dict) or not all(isinstance(v, str) and len(v) == 64 for v in content.values()):
            raise ValueError('Preservation manifest must map exact paths to SHA-256 values.')
        pin(path, sha(path), 'preservation_manifest')
        for name, digest in content.items():
            pin(name, digest, rel(path, root))
            if Path(name).suffix in {'.db', '.sqlite', '.sqlite3'}:
                candidate(name, rel(path, root))
    for value in spec['history_records']:
        path = local_path(value, root)
        data = json.loads(path.read_bytes())
        pin(path, sha(path), 'history_record')
        for row in data['database_checks']:
            candidate(row['path'], rel(path, root), required=True)
    for value in spec['additional_databases']:
        candidate(value, 'explicit_additional_database', required=True)
    for directory in (root / 'output/gmail-integrations', root / 'data/backups'):
        for path in sorted(directory.rglob('*.db')):
            candidate(path, 'repository_database_directory', required=directory == root / 'output/gmail-integrations')
    for row in spec['artifact_files']:
        pin(row['path'], row['sha256'], 'explicit_artifact')
        artifacts[rel(row['path'], root)] = row['sha256']

    artifact_roots = ['data/email-signature'] + ['output/' + name for name in ('captures', 'concepts', 'concept-reviews', 'email-drafts', 'concept-rasters')]
    for name, digest in expected.items():
        path = local_path(name, root)
        if not path.is_file():
            errors.append({'kind': 'missing_preserved_file', 'path': name})
        elif sha(path) != digest:
            errors.append({'kind': 'preservation_hash_mismatch', 'path': name})
        if any(path.is_relative_to(root / prefix) for prefix in artifact_roots):
            artifacts[name] = digest

    sources, excluded = [], []
    for name, provenance in sorted(candidates.items()):
        path = local_path(name, root)
        if not path.is_file():
            errors.append({'kind': 'missing_database', 'path': name, 'provenance': provenance})
            continue
        try:
            db = database(path)
        except (sqlite3.Error, ValueError, TypeError) as exc:
            errors.append({'kind': 'unreadable_database', 'path': name, 'detail': str(exc)})
            continue
        controls = db['rows'].get('gmail_control', [])
        gmail_history = any(rows for table, rows in db['rows'].items() if table.startswith('gmail_'))
        operational_history = path.name == operational.name or path.name.startswith(operational.stem + '-pre-migration-')
        if not gmail_history and name not in required_sources and not operational_history:
            excluded.append({'path': name, 'version': db['version'], 'reason': 'No Gmail identity; not an operational history or explicitly required source', 'provenance': provenance})
            continue
        row = controls[0] if len(controls) == 1 else None
        identity = row['integration_id'] if row else ('operational' if operational_history or path == operational else 'unclassified')
        kind = row['evidence_kind'] if row else 'operational'
        if len(controls) > 1 or identity == 'unclassified' or gmail_history and not controls:
            errors.append({'kind': 'ambiguous_source_identity', 'path': name})
        sources.append({'source_id': 's' + str(len(sources)), 'path': name, 'sha256': sha(path),
                        'identity': identity, 'evidence_kind': kind, 'provenance': provenance,
                        'explicitly_required': name in required_sources,
                        'before': summary(db)})
        # Structured, hash-pinned file dependencies in historical message traces.
        def dependencies(value):
            if isinstance(value, list):
                for child in value: dependencies(child)
            elif isinstance(value, dict):
                if set(value) == {'path', 'sha256'}:
                    key = rel(value['path'], root)
                    if key in artifacts and artifacts[key] != value['sha256']:
                        errors.append({'kind': 'artifact_hash_conflict', 'path': key, 'source': name})
                    artifacts[key] = value['sha256']
                if value.get('raster_bundle_id'):
                    from app.concepts import _uuid
                    _uuid(value['raster_bundle_id'])
                    folder = root / 'output/concept-rasters' / value['raster_bundle_id']
                    key = portable(folder / 'manifest.json', root)
                    if key in artifacts and artifacts[key] != value['raster_manifest_sha256']:
                        errors.append({'kind': 'artifact_hash_conflict', 'path': key, 'source': name})
                    artifacts[key] = value['raster_manifest_sha256']
                    manifest_file = local_path(key, root)
                    if manifest_file.is_file() and sha(manifest_file) == value['raster_manifest_sha256']:
                        for asset in json.loads(manifest_file.read_bytes())['assets']:
                            if Path(asset['filename']).name != asset['filename']:
                                raise ValueError('Invalid raster dependency filename.')
                            file = rel(folder / asset['filename'], root)
                            if file in artifacts and artifacts[file] != asset['sha256']:
                                errors.append({'kind': 'artifact_hash_conflict', 'path': file, 'source': name})
                            artifacts[file] = asset['sha256']
                for child in value.values(): dependencies(child)
        for table in ('email_materializations', 'email_revisions'):
            for entry in db['rows'].get(table, []):
                dependencies(json.loads(entry['trace_json'] if table == 'email_materializations' else entry['materialization_json']))
                if table == 'email_revisions':
                    dependencies(json.loads(json.loads(entry['materialization_json'])['trace_json']))
        # Database-pinned capture dependencies; use only the existing relocation rule.
        for table, fields in [('captures', [('manifest_path', 'manifest_sha256')]),
                              ('evidence', [('text_path', 'text_sha256'), ('screenshot_path', 'screenshot_sha256')])]:
            for entry in db['rows'].get(table, []):
                for field, digest_field in fields:
                    if not entry[field]:
                        continue
                    artifact = capture_artifact(entry[field], entry['id'] if table == 'captures' else entry['capture_id'], root)
                    if artifact is None:
                        errors.append({'kind': 'unresolved_artifact_path', 'source': name, 'reference': entry[field]})
                    else:
                        key = rel(artifact, root)
                        if key in artifacts and artifacts[key] != entry[digest_field]:
                            errors.append({'kind': 'artifact_hash_conflict', 'path': key, 'source': name})
                        artifacts[key] = entry[digest_field]
        # Include package lineage, reviews and existing exports, not just current heads.
        packages = set()
        for entry in db['rows'].get('email_materializations', []):
            packages.add(entry['package_id'])
        for entry in db['rows'].get('email_revisions', []):
            packages.add(json.loads(entry['materialization_json'])['package_id'])
        seen = set()
        while packages - seen:
            identity = sorted(packages - seen)[0]
            from app.concepts import _uuid
            _uuid(identity)
            seen.add(identity)
            manifest = root / 'output/concepts' / identity / 'manifest.json'
            if not manifest.is_file():
                errors.append({'kind': 'missing_package', 'source': name, 'package_id': identity})
                continue
            content = json.loads(manifest.read_bytes())
            if content.get('previous_package_id'):
                packages.add(content['previous_package_id'])
            for folder in (manifest.parent, root / 'output/concept-reviews' / identity):
                for file in folder.rglob('*'):
                    if file.is_file():
                        artifacts.setdefault(rel(file, root), sha(local_path(file, root)))
        for entry in db['rows'].get('outbox', []):
            from app.concepts import _uuid
            _uuid(entry['id'])
            for file in (root / 'output/email-drafts' / entry['id']).rglob('*'):
                if file.is_file():
                    artifacts.setdefault(rel(file, root), sha(local_path(file, root)))
    for name, digest in artifacts.items():
        path = local_path(name, root)
        if not path.is_file() or sha(path) != digest:
            errors.append({'kind': 'artifact_missing_or_corrupt', 'path': name, 'expected_sha256': digest})
    return {'sources': sources, 'excluded_databases': excluded, 'artifacts': artifacts,
            'preservation': expected, 'errors': errors}
