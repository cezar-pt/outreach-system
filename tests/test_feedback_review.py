"""Offline synthetic feedback review; no private mailbox inputs."""
import copy
import base64
import json
from pathlib import Path
import socket

import pytest
from sqlalchemy import select

from app import coverage as c, feedback_review as f, schema as s, gmail_delivery as g
from app.adoption_inventory import sha
from app.concepts import local_readonly_engine
from app.gmail_mailbox import _classification, raw_message
from app.adoption_lineage import digest
from app.outbox import reserve_attempt
from test_coverage import spare, seed, runtime, codes
from test_mailbox_recovery import enrolled, finish, profile, hist, exchange, app_rows
from test_mailbox_access import scoped
from test_gmail import (db, integration, ready, api, service, draft, approved_package,
                       configured, concept, pilot, dispatch, reply_resource, sent_resource,
                       rewritten_resource, rewritten_reply)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs): pytest.fail('Network forbidden')
    monkeypatch.setattr(socket, 'getaddrinfo', deny)
    monkeypatch.setattr(socket, 'create_connection', deny)
    monkeypatch.setattr(socket.socket, 'connect', deny)


@pytest.fixture
def case(seed, db, tmp_path):
    resource = reply_resource(db, headers=False)
    created = runtime(seed, tmp_path, [profile(), hist(seed[2]['history_id'], ids=['reply1']),
                                      exchange('message', resource, id='reply1')])
    finish(created, tmp_path)
    return created


def request(case, root, disposition='out_of_scope'):
    view = f.inspect_feedback(case['runtime'], root)
    event = next(x for x in view['events'] if x['reviewable'])
    return {'version': 1, 'scope': view['scope'], 'event': event['binding'],
            'disposition': disposition, 'reviewer': 'Synthetic operator',
            'rationale': 'Reviewed synthetic event and linked evidence; no clearance.',
            'evidence': [event['reference']], 'previous_id': None}


def test_review_idempotency_supersession_and_gates(case, spare, ready, tmp_path):
    before = app_rows(tmp_path / case['runtime']); runtime_hash = sha(tmp_path / case['runtime'])
    first = c.assess(case['runtime'], tmp_path)
    review = request(case, tmp_path)
    saved = f.record(case['runtime'], review, tmp_path)
    assert f.record(case['runtime'], review, tmp_path)['reused']
    assert c.status(case['runtime'], tmp_path)['applicability'] == 'outdated'
    assessed = c.assess(case['runtime'], tmp_path)
    assert 'ambiguous_feedback' in codes(assessed)
    summary = assessed['evaluation']['feedback_review']
    assert summary['original_ambiguous_events'] == 1 and summary['out_of_scope'] == 1
    assert not assessed['evaluation']['clearance_permitted']
    changed = {**review, 'disposition': 'unresolved', 'previous_id': saved['review_id']}
    second = f.record(case['runtime'], changed, tmp_path)
    assert second['review_id'] != saved['review_id']
    # An exact old submission stays idempotent; it never reactivates its disposition.
    assert f.record(case['runtime'], review, tmp_path)['reused']
    assert f.inspect_feedback(case['runtime'], tmp_path)['summary']['unresolved'] == 1
    with pytest.raises(ValueError): f.record(case['runtime'], {**review, 'rationale': 'stale predecessor'}, tmp_path)
    assert app_rows(tmp_path / case['runtime']) == before and sha(tmp_path / case['runtime']) == runtime_hash
    engine = local_readonly_engine('sqlite:///' + str(tmp_path / case['runtime']))
    try:
        with pytest.raises(ValueError, match='coverage unresolved'): reserve_attempt(engine, spare)
        with pytest.raises(g.GmailBlocked, match='coverage unresolved'): dispatch(engine, ready, None, tmp_path)
    finally: engine.dispose()
    assert first['assessment_id'] != assessed['assessment_id']


def test_reject_bad_bindings_and_unsupported_verified_claim(case, tmp_path):
    good = request(case, tmp_path)
    for field in ['scope', 'event', 'evidence']:
        bad = copy.deepcopy(good)
        if field == 'scope': bad[field]['runtime_revision'] += 1
        elif field == 'event': bad[field]['event_sha256'] = '0' * 64
        else: bad[field] = [{'kind': 'unverified_url', 'url': 'https://example.invalid'}]
        with pytest.raises(ValueError): f.record(case['runtime'], bad, tmp_path)
    with pytest.raises(ValueError): f.record(case['runtime'], {**good, 'disposition': 'verified_correlation'}, tmp_path)
    assert not f.inspect_feedback(case['runtime'], tmp_path)['reviews']


def test_stale_runtime_review_is_not_reused(seed, db, tmp_path):
    created = runtime(seed, tmp_path, [profile(), hist(seed[2]['history_id'], ids=['reply1']),
        exchange('message', reply_resource(db, headers=False), id='reply1')])
    finish(created, tmp_path, 3)
    old = request(created, tmp_path)
    f.record(created['runtime'], old, tmp_path)
    finish(created, tmp_path)
    assert f.inspect_feedback(created['runtime'], tmp_path)['summary']['stale'] == 1
    with pytest.raises(ValueError): f.record(created['runtime'], old, tmp_path)


def test_tamper_and_unpublished_record(case, tmp_path, monkeypatch):
    review = request(case, tmp_path)
    def crash(name):
        if name == 'before_feedback_publication': raise RuntimeError('synthetic interruption')
    monkeypatch.setattr(f, '_boundary', crash)
    with pytest.raises(RuntimeError): f.record(case['runtime'], review, tmp_path)
    assert c.status(case['runtime'], tmp_path)['applicability'] == 'invalid'
    monkeypatch.setattr(f, '_boundary', lambda name: None)
    result = f.record(case['runtime'], review, tmp_path)
    assert result['reused']
    directory = f.directory(f.owner(case['runtime'], tmp_path), tmp_path)
    path = directory / '000001.review.json'
    value = json.loads(path.read_bytes()); value['record']['request']['disposition'] = 'verified_correlation'
    path.write_text(json.dumps(value))
    assert c.status(case['runtime'], tmp_path)['applicability'] == 'invalid'
    with pytest.raises(ValueError): f.record(case['runtime'], review, tmp_path)


def test_old_assessment_interpretation_preserved(case, tmp_path, monkeypatch):
    snapshot, evaluate = c._snapshot, c.evaluate
    def legacy_snapshot(conn, runtime, root): return snapshot(conn, runtime, root, include_feedback=False)
    def legacy_evaluate(value):
        result = evaluate(value)
        for key in ('freshness', 'feedback_review', 'feedback_dispositions'): result.pop(key)
        return result
    with monkeypatch.context() as m:
        m.setattr(c, 'EVALUATOR_VERSION', 4)
        m.setattr(c, 'RULES', {**c.RULES, 'version': 3})
        m.setattr(c, '_snapshot', legacy_snapshot)
        m.setattr(c, 'evaluate', legacy_evaluate)
        first = c.assess(case['runtime'], tmp_path)
    directory = c._directory(c._owner(case['runtime'], tmp_path), tmp_path)
    path = directory / '000001.assessment.json'; before = sha(path)
    saved = json.loads(path.read_bytes())['record']
    assert 'feedback_reviews' not in saved['binding'] and 'freshness' not in saved['evaluation']
    assert c.status(case['runtime'], tmp_path)['reason_codes'] == ['assessment_rules_changed']
    second = c.assess(case['runtime'], tmp_path)
    assert second['assessment_id'] != first['assessment_id'] and sha(path) == before
    assert second['history'][0]['evaluation_status'] == first['evaluation']['evaluation_status']
    fresh = second['evaluation']['freshness']
    assert fresh['trusted_provider_time'] is False
    assert fresh['operational']['status'] == 'policy_not_defined'
    assert fresh['operational']['max_age_seconds'] is None


def test_rewritten_sent_classification_and_inbound_unchanged(db, ready, api, tmp_path):
    dispatch(db, ready, api, tmp_path)
    sent = rewritten_resource(sent_resource(db))
    reply = rewritten_reply(db)
    original_reply = reply_resource(db)
    with db.connect() as conn:
        data, message = raw_message(sent)
        assert _classification(conn, sent, data, message)[1] == 'sent'
        assert _classification(conn, reply, *raw_message(reply))[1] == 'ambiguous'
        assert _classification(conn, original_reply, *raw_message(original_reply))[1] == 'reply'
    for change in [{'id': 'other'}, {'threadId': 'other'}, {'labelIds': ['INBOX']}]:
        changed = {**sent, **change}
        with db.connect() as conn:
            assert _classification(conn, changed, *raw_message(changed))[1] == 'ambiguous'


def test_sent_rejects_conflicting_content_multiple_attempts_and_unaccepted(db, ready, api, tmp_path):
    from app.gmail_mailbox import ingest_message
    dispatch(db, ready, api, tmp_path)
    sent = rewritten_resource(sent_resource(db))
    corrupted = {**sent, 'raw': reply_resource(db, identity='provider1')['raw']}
    with db.begin() as conn:
        row = dict(conn.execute(select(s.gmail_control)).mappings().one())
        original_meta = dict(conn.execute(select(s.gmail_attempts)).mappings().one())
        original_attempt = dict(conn.execute(select(s.attempts)).mappings().one())
        conn.execute(s.attempts.update().values(state='unknown'))
        assert _classification(conn, sent, *raw_message(sent))[1] == 'ambiguous'
        conn.execute(s.attempts.update().values(state='accepted'))
        assert _classification(conn, corrupted, *raw_message(corrupted))[1] == 'ambiguous'
        # The live schema forbids duplicate provider IDs. Simulate an anomalous
        # read result to exercise the additional unique-match refusal directly.
        from app.gmail_correlation import verified_sent_matches
        class DuplicateResult:
            def mappings(self): return self
            def all(self): return [original_meta, original_meta]
        class AnomalousConnection:
            def execute(self, query):
                if query.get_final_froms() == [s.gmail_attempts]: return DuplicateResult()
                return conn.execute(query)
        assert verified_sent_matches(AnomalousConnection(), row, sent) == []
        assert ingest_message(conn, row, sent, 123) == 'sent'
        # Different saved raw content at a provider ID must not gain trust.
        assert _classification(conn, corrupted, *raw_message(corrupted))[1] == 'ambiguous'


def test_retained_reviews_preserve_relationship_and_verified_sent_evidence(db, ready, api, service, tmp_path, monkeypatch):
    from app.gmail_mailbox import ingest_message
    from test_adoption_recovery import make_case, decide, run, bundle
    from app import enrollment as e
    from app.adoption_inventory import database
    accepted = dispatch(db, ready, api, tmp_path)
    g.set_controls(db, enabled=False, paused=True, root=tmp_path)
    sent = rewritten_resource(sent_resource(db))
    failure = reply_resource(db, headers=False, identity='unresolved-report', sender='mailer-daemon@synthetic.example.com')
    _, report = raw_message(failure)
    report['In-Reply-To'] = '<provider-assigned@synthetic.example.com>'
    report['References'] = '<provider-assigned@synthetic.example.com>'
    report.set_type('multipart/report'); report.set_param('report-type', 'delivery-status')
    from email.message import EmailMessage, Message
    text_part = EmailMessage(); text_part.set_content('Synthetic delivery failure')
    status_part = Message(); status_part.set_type('message/delivery-status')
    status_block = Message(); status_block['Action'] = 'failed'; status_block['Status'] = '5.5.1'
    status_part.set_payload([status_block]); report.set_payload([text_part, status_part])
    failure['raw'] = base64.urlsafe_b64encode(report.as_bytes()).decode()
    older = [reply_resource(db, headers=False, identity=f'retained-{n}') for n in range(20)]
    opt_out = reply_resource(db, body='please unsubscribe me', identity='existing-stop')
    with db.begin() as conn:
        row = dict(conn.execute(select(s.gmail_control)).mappings().one())
        ingest_message(conn, row, sent, 123); ingest_message(conn, row, failure, 124)
        for resource in older: ingest_message(conn, row, resource, 124)
        ingest_message(conn, row, opt_out, 125)
        # Historical classifier result, before this increment; never rewritten later.
        conn.execute(s.gmail_mailbox_messages.update().where(s.gmail_mailbox_messages.c.provider_id == sent['id']).values(
            classification='ambiguous', matched_attempt_id=None, reason='Historical rewritten ID refusal'))
    sample = make_case(db, api, service, tmp_path, monkeypatch)
    path = bundle(run(sample, decide(sample, tmp_path), tmp_path), tmp_path)
    enrolled_result = e.enroll(path, sha(path), 'review-retained', tmp_path)
    partition = next(x for x in enrolled_result['partitions'] if x['namespace'] == 'mocked-api')
    control = database((tmp_path / partition['database']))['rows']['gmail_control'][0]
    created = runtime((enrolled_result, partition, control), tmp_path)
    finish(created, tmp_path)
    before = sha(tmp_path / created['runtime']); before_rows = app_rows(tmp_path / created['runtime'])
    assert before_rows['gmail_contact_holds'] and before_rows['suppressions']
    view = f.inspect_feedback(created['runtime'], tmp_path)
    target = next(x for x in view['events'] if x['binding']['provider_id'] == sent['id'])
    other = next(x for x in view['events'] if x['binding']['provider_id'] == failure['id'])
    attempt_ref = next(x for x in view['evidence_catalog'] if x['kind'] == 'attempt')
    review = {'version': 1, 'scope': view['scope'], 'event': target['binding'],
        'disposition': 'verified_correlation', 'reviewer': 'Synthetic reviewer', 'rationale': 'Strict saved evidence',
        'evidence': [target['reference'], attempt_ref], 'previous_id': None}
    with pytest.raises(ValueError): f.record(created['runtime'], {**review, 'disposition': 'out_of_scope'}, tmp_path)
    f.record(created['runtime'], review, tmp_path)
    f.record(created['runtime'], {**review, 'event': other['binding'], 'disposition': 'unresolved',
        'evidence': [other['reference'], target['reference']]}, tmp_path)
    assessed = c.assess(created['runtime'], tmp_path)
    assert 'retained_ambiguous_feedback' in codes(assessed)
    summary = assessed['evaluation']['feedback_review']
    assert summary['retained_ambiguous_events'] == 22 and summary['unreviewed'] == 20
    assert summary['verified_correlation'] == summary['unresolved'] == 1
    assert sha(tmp_path / created['runtime']) == before
    assert app_rows(tmp_path / created['runtime']) == before_rows


def test_review_rollback_is_detected_by_assessment(case, tmp_path):
    review = request(case, tmp_path)
    f.record(case['runtime'], review, tmp_path); c.assess(case['runtime'], tmp_path)
    directory = f.directory(f.owner(case['runtime'], tmp_path), tmp_path)
    # Simulate an old empty store; retain removed record bytes in the test directory.
    (directory/'000001.review.json').rename(directory/'retained-original.json')
    (directory/'index.json').write_text(json.dumps({'count': 0, 'sha256': None}))
    assert c.status(case['runtime'], tmp_path)['applicability'] == 'invalid'
    with pytest.raises(ValueError): f.record(case['runtime'], review, tmp_path)


def test_linked_or_cross_runtime_store_is_refused(case, tmp_path, monkeypatch):
    review = request(case, tmp_path)
    f.record(case['runtime'], review, tmp_path)
    directory = f.directory(f.owner(case['runtime'], tmp_path), tmp_path)
    value = json.loads((directory/'owner.json').read_bytes()); value['runtime'] = 'different-runtime'
    (directory/'owner.json').write_text(json.dumps(value))
    with pytest.raises(ValueError): f.inspect_feedback(case['runtime'], tmp_path)
    assert c.status(case['runtime'], tmp_path)['applicability'] == 'invalid'


def test_review_concurrent_submissions_and_conflicting_successors(case, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    good = request(case, tmp_path); barrier = Barrier(2)
    def submit(value):
        barrier.wait()
        try: return f.record(case['runtime'], value, tmp_path)
        except ValueError: return None
    with ThreadPoolExecutor(2) as pool: results = list(pool.map(submit, [good, good]))
    assert sum(x['reused'] for x in results) == 1
    previous = results[0]['review_id']
    candidates = [{**good, 'previous_id': previous, 'rationale': reason} for reason in ['first', 'second']]
    with ThreadPoolExecutor(2) as pool: results = list(pool.map(submit, candidates))
    assert sum(x is None for x in results) == 1
    assert len(f.inspect_feedback(case['runtime'], tmp_path)['reviews']) == 2


def test_linked_review_record_is_rejected(case, tmp_path):
    import os
    good = request(case, tmp_path); f.record(case['runtime'], good, tmp_path)
    directory = f.directory(f.owner(case['runtime'], tmp_path), tmp_path)
    os.link(directory/'000001.review.json', tmp_path/'linked-review.json')
    with pytest.raises(ValueError): f.inspect_feedback(case['runtime'], tmp_path)
    with pytest.raises(ValueError): f.record(case['runtime'], good, tmp_path)


def test_cli_review_is_private_and_failure_safe(case, tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from app import cli
    original = cli._recovery_result
    monkeypatch.setattr(cli, '_recovery_result', lambda fn, *a, **kw: original(fn, *a, root=tmp_path, **kw))
    monkeypatch.chdir(tmp_path)  # Commands run from the project folder, so printed project paths work as typed.
    runner = CliRunner()
    result = runner.invoke(cli.app, ['mailbox-feedback-status', '--runtime', case['runtime']])
    assert result.exit_code == 0
    assert all(word not in result.output for word in ['resource_json', 'Thanks for your note.', 'raw":'])
    path = tmp_path/'bad-review.json'; path.write_text('sensitive-synthetic-invalid-json')
    result = runner.invoke(cli.app, ['mailbox-feedback-review', '--runtime', case['runtime'], '--review', str(path)])
    assert result.exit_code == 1 and 'sensitive-synthetic' not in result.output


@pytest.mark.parametrize('valid_profile', [True, False])
def test_freshness_reports_local_acquisition_and_checkpoint_bindings(scoped, tmp_path, valid_profile):
    from test_mailbox_access import grant, run, revoke
    if not valid_profile:
        scoped[2].handler = lambda path, query: (200, {'emailAddress': 'hello@northwind.example.org'})
    identity, authorization = grant(scoped, tmp_path)
    run(scoped, identity, tmp_path)
    revoke(scoped, identity, authorization, tmp_path)
    result = c.assess(scoped[0]['runtime'], tmp_path)
    fresh = result['evaluation']['freshness']; local = fresh['local_acquisition']
    assert local['status'] == 'recorded' and 0 < local['first_started_at_ns'] <= local['last_observed_at_ns']
    assert bool(local['checkpoints']) == valid_profile
    for checkpoint in local['checkpoints']:
        assert checkpoint['history_id'] == '100' and checkpoint['reference']['sha256']
        assert local['first_started_at_ns'] <= checkpoint['profile_observed_at_ns'] <= local['last_observed_at_ns']
    assert fresh['operational'] == {'status': 'policy_not_defined', 'policy': None, 'max_age_seconds': None}
    assert not fresh['trusted_provider_time'] and result['applicability'] == 'current'
    assert result['binding']['read_access_audit']['count'] > 0
    assert result['evaluation']['evidence_origin'] == 'mocked-api'
    assert 'provider_freshness_unverified' in codes(result)


def test_new_legacy_ambiguity_can_be_reviewed_without_receipt_rewrite(seed, db, tmp_path, monkeypatch):
    from app import gmail_mailbox as box
    sent = rewritten_resource(sent_resource(db))
    created = runtime(seed, tmp_path, [profile(), hist(seed[2]['history_id'], ids=[sent['id']]),
                                      exchange('message', sent, id=sent['id'])])
    with monkeypatch.context() as patch:
        patch.setattr(box, '_classification', lambda *a: (None, 'ambiguous', 'Synthetic legacy classifier'))
        finish(created, tmp_path)
    before = sha(tmp_path / created['runtime'])
    review = request(created, tmp_path, 'verified_correlation')
    view = f.inspect_feedback(created['runtime'], tmp_path)
    review['evidence'].append(next(x for x in view['evidence_catalog'] if x['kind'] == 'attempt'))
    f.record(created['runtime'], review, tmp_path)
    result = c.assess(created['runtime'], tmp_path)
    assert 'ambiguous_feedback' in codes(result)
    summary = result['evaluation']['feedback_review']
    assert summary['original_ambiguous_events'] == summary['verified_correlation'] == 1
    assert summary['retained_ambiguous_events'] == 0 and sha(tmp_path / created['runtime']) == before
