"""Process-local cache of deep *offline* validation, guarded by content hashes.

No timestamps/stat cache and no persisted trust shortcut. All transitive source,
decision, review, assessment, acquisition and SQLite-sidecar bytes are checked on
every use. Mutable operational contact/content/authority gates are never cached.
"""
import copy
import json
from pathlib import Path

from app.adoption_inventory import rel, sha
from app.adoption_lineage import digest, require

_CACHE = {}


def recovery_input(name,ref,root):
    """Bind one approved recovery-proposal input; return the trees and files it pins."""
    from app import enrollment as e
    path=e._destination(ref['path'],root)
    require(path.is_file() and sha(path)==ref['sha256'],'pilot_recovery_input_changed')
    report=json.loads(path.read_bytes()); folder=path.parent
    if folder.is_relative_to(root/'output/adoption-rehearsals'):
        # Include additions/removals, not just the originally listed files:
        # a new package-review successor can invalidate old approvals.
        return [folder],[path,*(e._destination(folder/output,root) for output in report.get('output_hashes',{}))]
    # Supporting evidence elsewhere in the owned output tree (the saved proposal's
    # investigation) is bound as its exact pinned file. Only the rehearsal report
    # declares outputs, so it can never be relocated out of its tree.
    require(name!='lineage_report' and 'output_hashes' not in report and folder.is_relative_to(root/'output'),
            'pilot_rehearsal_evidence_outside_owned_tree')
    return [],[path]


def pins(runtime,root):
    from app import enrollment as e, mailbox_recovery as r, coverage as c, feedback_review as f
    paths=set(); trees=set(); seen=set()
    def file(path): paths.add(e._destination(path,root))
    def tree(path): trees.add(e._destination(path,root))
    def read(path):
        file(path)
        return json.loads(e._destination(path,root).read_bytes())
    def source(current):
        current=rel(current,root)
        require(current not in seen,'pilot_checkpoint_cycle')
        seen.add(current)
        info=r._manifest(current,root)
        tree(e._destination(current,root).parent.parent)
        tree(c._directory(c._owner(current,root),root))
        tree(f.directory(f.owner(current,root),root))
        record,_=e._load(info['owner']['workspace'],root)
        tree(e._destination(record['workspace'],root).parent.parent)
        for name in record['files']: file(name)
        bundle=read(record['bundle']['path']); tree(e._destination(record['bundle']['path'],root).parent)
        decision=read(bundle['recovery']['decision']['path']); tree(e._destination(bundle['recovery']['decision']['path'],root).parent)
        file(decision['authorization']['path'])
        proposal=read(decision['proposal']['path'])
        for name,ref in proposal['inputs'].items():
            folders,files=recovery_input(name,ref,root)
            trees.update(folders); paths.update(files)
        for item in decision['bindings']['sources']: file(item['path'])
        for item in decision['bindings']['artifacts']: file(item)
        if 'checkpoint' in info['owner']: source(info['owner']['checkpoint']['runtime'])
    source(runtime)
    for folder in trees:
        if folder.exists():
            for path in folder.rglob('*'):
                # Lock contents convey no evidence. Transient SQLite sidecars DO.
                if path.is_file() and path.suffix!='.lock': file(path)
    for path in list(paths):
        if path.suffix=='.db':
            for suffix in ['-wal','-shm','-journal']:
                sidecar=Path(str(path)+suffix)
                if sidecar.exists(): file(sidecar)
    # These are narrowly bounded evidence trees, not the credential directory.
    return digest({rel(path,root):sha(path) for path in sorted(paths)})


def assessment(runtime,root):
    from app import coverage as c
    root=Path(root).resolve()
    pin=pins(runtime,root); key=(str(runtime),str(root),c.EVALUATOR_VERSION,digest(c.RULES),pin)
    if key in _CACHE: return copy.deepcopy(_CACHE[key])
    result=c.status(runtime,root)
    require(pin==pins(runtime,root),'pilot_evidence_changed_during_validation')
    if len(_CACHE)>=16: _CACHE.clear()
    _CACHE[key]=copy.deepcopy(result)
    return result


def feedback(runtime,root):
    from app import feedback_review as f, coverage as c
    root=Path(root).resolve(); pin=pins(runtime,root)
    key=('feedback',str(runtime),str(root),f.CLASSIFICATION_VERSION,c.EVALUATOR_VERSION,digest(c.RULES),pin)
    if key in _CACHE: return copy.deepcopy(_CACHE[key])
    result=f.inspect_feedback(runtime,root)
    require(pin==pins(runtime,root),'pilot_evidence_changed_during_validation')
    if len(_CACHE)>=16: _CACHE.clear()
    _CACHE[key]=copy.deepcopy(result)
    return result
