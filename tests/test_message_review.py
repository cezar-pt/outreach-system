import copy
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
from threading import Barrier

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import event, inspect, select, text
from sqlalchemy.exc import IntegrityError
from typer.testing import CliRunner

from app import concepts, materialization as m, message_review as r, schema as s
from app.cli import app
from app.db import make_engine
from app.outbox import reserve_attempt, save_draft
from app.policy import record_eligibility, suppress
from test_concepts import concept, pilot, snapshot
from test_materialization import approved_package, configured


@pytest.fixture
def draft(db, approved_package, configured, tmp_path):
    package, _ = approved_package
    result = m.materialize_email(db, package["package_id"], package["approval_id"], configured, root=tmp_path)
    m.export_draft(db, result["outbox_id"], tmp_path)
    return r.revision_view(db, result["outbox_id"], root=tmp_path)


def decide(db, view, root, decision="approved", previous=None):
    return r.record_final_review(db, view["outbox_id"], view["revision_id"], view["final_message_sha256"],
        view["revision_sha256"], decision, "Synthetic final reviewer", "Synthetic content decision only", previous, root)


def revise(db, view, package, config, root, reason="Synthetic footer revision"):
    return r.revise_draft(db, view["outbox_id"], view["revision_id"], view["revision_sha256"],
        package["package_id"], package["approval_id"], config, "Synthetic revision author", reason, root)


def hashes(directory):
    return {str(p.relative_to(directory)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in directory.rglob('*') if p.is_file()}


def test_exact_private_view_and_separate_final_decisions(db, draft, configured, tmp_path):
    message = draft["message"]
    assert set(message) == {"from", "to", "reply_to", "subject", "body_text", "body_html", "image_mode", "message_id"}
    assert message["from"] == "hello@northwind.example.org" and message["to"].startswith("contact")
    assert message["reply_to"] is None and configured["postal_address"] in message["body_text"]
    assert draft["footer"]["opt_out_text"] == configured["opt_out_text"] and draft["included_assets"] == []
    assert not draft["final_approval_usable"] and draft["review_state"] == "pending"
    before = snapshot(db)
    approved = decide(db, draft, tmp_path)
    assert approved["final_approval_usable"] and approved["review_state"] == "approved"
    record = approved["review_record"]
    assert record["reviewer"] == "Synthetic final reviewer" and record["created_at"] > 0
    assert record["message_sha256"] == draft["final_message_sha256"]
    assert record["revision_sha256"] == draft["revision_sha256"]
    after = snapshot(db)
    assert all(after[k] == before[k] for k in before if k != "final_message_reviews")
    for view in (draft, approved):
        assert not view["sendable"] and not view["delivery_ready"]
        assert "sending_disabled" in view["readiness"]["delivery_blockers"]
        assert "live_final_authorization_not_implemented" in view["readiness"]["delivery_blockers"]
    assert "final_addressed_message_review_missing" not in approved["readiness"]["delivery_blockers"]
    with pytest.raises(ValueError, match="not ready"):
        reserve_attempt(db, draft["outbox_id"])


def test_reject_revoke_reapprove_history_and_idempotent_decisions(db, draft, tmp_path):
    rejected = decide(db, draft, tmp_path, "rejected")
    assert not rejected["final_approval_usable"]
    approved = decide(db, rejected, tmp_path, previous=rejected["review_record"]["id"])
    approval = approved["review_record"]["id"]
    revoked = decide(db, approved, tmp_path, "revoked", approval)
    assert not revoked["final_approval_usable"]
    old = r.revision_view(db, draft["outbox_id"], approval_id=approval, root=tmp_path)
    assert not old["final_approval_usable"] and "final_approval_id_not_current" in old["final_review_blockers"]
    retry = decide(db, rejected, tmp_path, previous=rejected["review_record"]["id"])
    assert not retry["created"] and not retry["final_approval_usable"]  # No resurrected approval.
    again = decide(db, revoked, tmp_path, previous=revoked["review_record"]["id"])
    assert again["final_approval_usable"] and [v["sequence"] for v in again["reviews"]] == [1, 2, 3, 4]


@pytest.mark.parametrize("field", ["final_message_sha256", "revision_sha256"])
def test_review_requires_exact_hashes(db, draft, tmp_path, field):
    bad = {**draft, field: "0" * 64}
    before = snapshot(db)
    with pytest.raises(ValueError, match="exact"):
        decide(db, bad, tmp_path)
    assert snapshot(db) == before


@pytest.mark.parametrize("mutation", ["evidence", "package_review", "suppression", "eligibility", "eligible_reassessment", "lead"])
def test_approval_rechecks_current_package_evidence_and_contact(db, draft, approved_package, concept, tmp_path, mutation):
    approved = decide(db, draft, tmp_path)
    package, lead = approved_package
    if mutation == "evidence":
        (tmp_path / concept[1]["text_path"]).write_text("Altered synthetic evidence")
    elif mutation == "package_review":
        concepts.record_review(package["package_id"], "rejected", "Synthetic package reviewer", "Synthetic revocation",
                               package["manifest_sha256"], tmp_path)
    elif mutation == "suppression":
        suppress(db, lead["email"], "Synthetic opt-out")
    elif mutation in {"eligibility", "eligible_reassessment"}:
        record_eligibility(db, lead["email"], "held" if mutation == "eligibility" else "eligible",
                           "Changed synthetic assessment", "New synthetic evidence", "Another fixture reviewer")
    else:
        with db.begin() as conn:
            conn.execute(s.leads.update().where(s.leads.c.id == lead["id"]).values(revision=2))
    view = r.revision_view(db, draft["outbox_id"], approval_id=approved["review_record"]["id"], root=tmp_path)
    assert not view["final_approval_usable"]
    if mutation == "eligible_reassessment":
        assert "eligibility_changed_since_final_review" in view["final_review_blockers"]
    else:
        assert not view["final_review_ready"]
        with pytest.raises(ValueError, match="blocked"):
            decide(db, view, tmp_path, previous=approved["review_record"]["id"])


@pytest.mark.parametrize("mutation", ["projection", "revision", "original", "review", "export", "head"])
def test_altered_content_and_history_fail_closed(db, draft, tmp_path, mutation):
    approved = decide(db, draft, tmp_path)
    with db.begin() as conn:
        if mutation == "projection":
            conn.execute(s.outbox.update().where(s.outbox.c.id == draft["outbox_id"]).values(subject="Altered"))
        elif mutation == "revision":
            conn.execute(s.email_revisions.update().where(s.email_revisions.c.id == draft["revision_id"]).values(materialization_json="{}"))
        elif mutation == "original":
            conn.execute(s.email_materializations.update().where(s.email_materializations.c.outbox_id == draft["outbox_id"]).values(trace_json="{}"))
        elif mutation == "review":
            conn.execute(s.final_message_reviews.update().where(s.final_message_reviews.c.id == approved["review_record"]["id"]).values(notes="Altered"))
        elif mutation == "head":
            conn.execute(s.email_revision_heads.delete())
        else:
            (tmp_path / "output/email-drafts" / draft["outbox_id"] / "message.html").write_text("Altered")
    view = r.revision_view(db, draft["outbox_id"], root=tmp_path)
    assert not view["final_approval_usable"] and not view["final_review_ready"] and view["message"] is None
    with pytest.raises((ValueError, KeyError), match="integrity|altered|Original|differs|missing"):
        decide(db, draft, tmp_path, "revoked", approved["review_record"]["id"])


def test_revision_preserves_history_and_invalidates_old_approval(db, draft, approved_package, configured, tmp_path):
    approved = decide(db, draft, tmp_path)
    before = snapshot(db)
    exports = hashes(tmp_path / "output/email-drafts")
    changed = {**configured, "postal_address": "CHANGED SYNTHETIC ADDRESS", "reply_to": "review@synthetic.example.com"}
    newer = revise(db, draft, approved_package[0], changed, tmp_path)
    assert newer["created"] and newer["outbox_id"] == draft["outbox_id"] and newer["slot"] == draft["slot"]
    assert newer["revision_number"] == 2 and newer["history"][-1]["previous_revision_id"] == draft["revision_id"]
    assert newer["review_state"] == "pending" and not newer["final_approval_usable"]
    assert newer["message"]["reply_to"] == changed["reply_to"] and newer["footer"]["postal_address"] == changed["postal_address"]
    old = r.revision_view(db, draft["outbox_id"], draft["revision_id"], approved["review_record"]["id"], tmp_path)
    assert old["review_state"] == "approved" and not old["final_approval_usable"] and not old["is_current"]
    assert "message_revision_superseded" in old["readiness"]["local_blockers"]
    assert old["message"] == draft["message"] and old["reviews"] == approved["reviews"]
    with pytest.raises(ValueError, match="blocked"):
        decide(db, draft, tmp_path, previous=approved["review_record"]["id"])
    mismatched = r.revision_view(db, draft["outbox_id"], newer["revision_id"], approved["review_record"]["id"], tmp_path)
    assert not mismatched["final_approval_usable"]
    replacement_approved = decide(db, newer, tmp_path)
    assert replacement_approved["final_approval_usable"]
    directory = Path(m.export_draft(db, draft["outbox_id"], tmp_path))
    assert directory.name == newer["revision_id"] and directory.parent.name == "revisions"
    assert all(hashes(tmp_path / "output/email-drafts")[p] == value for p, value in exports.items())
    after = snapshot(db)
    assert after["email_materializations"] == before["email_materializations"]
    assert before["email_revisions"][0] in after["email_revisions"]
    assert len(after["outbox"]) == 1 and not after["send_attempts"]
    assert all(after[k] == before[k] for k in before if k not in {"outbox", "email_revisions", "email_revision_heads", "final_message_reviews"})


def test_revision_can_replace_a_revoked_package_with_a_new_explicitly_approved_package(db, draft, approved_package, concept, configured, tmp_path):
    old_package = approved_package[0]
    concepts.record_review(old_package["package_id"], "rejected", "Synthetic reviewer", "Replace old content",
                           old_package["manifest_sha256"], tmp_path)
    cfg = copy.deepcopy(concepts.DEFAULT_CONFIG)
    cfg["body"]["cta"] = "Would a synthetic discussion help?"
    package = concepts.generate_preview(db, concept[0], tmp_path, config=cfg, previous=old_package["package_id"])
    reviewed = concepts.record_review(package["package_id"], "approved", "Synthetic reviewer", "New package fixture",
                                     package["manifest_sha256"], tmp_path)
    package["approval_id"] = reviewed["reviews"][-1]["review_id"]
    newer = revise(db, draft, package, configured, tmp_path)
    assert newer["revision_number"] == 2 and newer["provenance"]["package_id"] == package["package_id"]
    assert cfg["body"]["cta"] in newer["message"]["body_text"] and not newer["final_approval_usable"]


def test_duplicate_and_concurrent_identical_revisions_are_idempotent(db, draft, approved_package, configured, tmp_path):
    changed = {**configured, "postal_address": "NEW SYNTHETIC ADDRESS"}
    gate = Barrier(2)
    def change(_):
        gate.wait(timeout=10)
        return revise(db, draft, approved_package[0], changed, tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(change, range(2)))
    assert sum(v["created"] for v in results) == 1
    assert results[0]["revision_id"] == results[1]["revision_id"]
    retry = revise(db, draft, approved_package[0], changed, tmp_path)
    assert not retry["created"] and len(retry["history"]) == 2
    # The original materialize command must use the current version too.
    reused = m.materialize_email(db, approved_package[0]["package_id"], approved_package[0]["approval_id"], changed, root=tmp_path)
    assert not reused["created"] and reused["revision_id"] == retry["revision_id"]


def test_competing_revisions_and_review_are_serialized(db, draft, approved_package, configured, tmp_path):
    gate = Barrier(2)
    def change(index):
        gate.wait(timeout=10)
        try:
            return revise(db, draft, approved_package[0], {**configured, "postal_address": f"SYNTHETIC ADDRESS {index}"}, tmp_path)
        except ValueError as exc:
            return str(exc)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(change, range(2)))
    assert sum(isinstance(v, dict) for v in results) == 1
    assert any(isinstance(v, str) and "changed" in v for v in results)
    current = r.revision_view(db, draft["outbox_id"], root=tmp_path)
    assert len(current["history"]) == 2 and not current["final_approval_usable"]
    with pytest.raises(ValueError, match="blocked"):
        decide(db, draft, tmp_path)
    with db.begin() as conn:
        with pytest.raises(IntegrityError):
            conn.execute(s.email_revision_heads.insert().values(outbox_id=draft["outbox_id"], revision_id=draft["revision_id"]))


def test_review_racing_with_supersession_cannot_approve_replacement(db, draft, approved_package, configured, tmp_path):
    gate = Barrier(2)
    def action(index):
        gate.wait(timeout=10)
        try:
            return (decide(db, draft, tmp_path) if index else
                    revise(db, draft, approved_package[0], {**configured, "postal_address": "RACE SYNTHETIC ADDRESS"}, tmp_path))
        except ValueError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(action, range(2)))
    current = r.revision_view(db, draft["outbox_id"], root=tmp_path)
    assert current["revision_number"] == 2 and current["reviews"] == [] and not current["final_approval_usable"]


@pytest.mark.parametrize("point", ["INSERT INTO email_revisions", "UPDATE email_revision_heads", "UPDATE outbox"])
def test_failed_revision_rolls_back_content_head_and_approval(db, draft, approved_package, configured, tmp_path, point):
    approved = decide(db, draft, tmp_path)
    before = snapshot(db)
    files = hashes(tmp_path / "output/email-drafts")
    def fail(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith(point):
            raise RuntimeError("Synthetic transaction failure")
    event.listen(db, "before_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="Synthetic"):
            revise(db, draft, approved_package[0], {**configured, "postal_address": "ROLLBACK SYNTHETIC ADDRESS"}, tmp_path)
    finally:
        event.remove(db, "before_cursor_execute", fail)
    assert snapshot(db) == before and hashes(tmp_path / "output/email-drafts") == files
    assert r.revision_view(db, draft["outbox_id"], approval_id=approved["review_record"]["id"], root=tmp_path)["final_approval_usable"]


def test_initial_revision_failure_rolls_back_the_entire_materialization(db, approved_package, configured, tmp_path):
    package = approved_package[0]
    before = snapshot(db)
    def fail(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO email_revision_heads"):
            raise RuntimeError("Synthetic initial revision failure")
    event.listen(db, "before_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="Synthetic"):
            m.materialize_email(db, package["package_id"], package["approval_id"], configured, root=tmp_path)
    finally:
        event.remove(db, "before_cursor_execute", fail)
    assert snapshot(db) == before and not (tmp_path / "output/email-drafts").exists()


def test_noop_stale_predecessor_and_later_superseded_retries(db, draft, approved_package, configured, tmp_path):
    approved = decide(db, draft, tmp_path)
    noop = revise(db, draft, approved_package[0], configured, tmp_path)
    assert not noop["created"] and noop["revision_id"] == draft["revision_id"] and noop["final_approval_usable"]
    first_config = {**configured, "postal_address": "SECOND SYNTHETIC ADDRESS"}
    second = revise(db, draft, approved_package[0], first_config, tmp_path)
    third = revise(db, second, approved_package[0], {**configured, "postal_address": "THIRD SYNTHETIC ADDRESS"}, tmp_path)
    before = snapshot(db)
    with pytest.raises(ValueError, match="superseded"):
        revise(db, draft, approved_package[0], first_config, tmp_path)
    with pytest.raises(ValueError, match="predecessor"):
        revise(db, {**third, "revision_sha256": "0" * 64}, approved_package[0], configured, tmp_path)
    assert snapshot(db) == before
    assert not r.revision_view(db, draft["outbox_id"], approval_id=approved["review_record"]["id"], root=tmp_path)["final_approval_usable"]


def test_missing_revision_schema_is_not_implicitly_installed(db, draft, tmp_path):
    # Only this test's disposable DB: remove referencing tables before their
    # parents. PostgreSQL rejects the old parent-first DROP even when empty.
    removed = {"final_message_reviews", "email_revision_heads", "email_revisions"}
    ordered = s.metadata.sorted_tables
    for table in ordered:
        if any(fk.column.table.name in removed for fk in table.foreign_keys):
            removed.add(table.name)
    with db.begin() as conn:
        for table in reversed(ordered):
            if table.name in removed:
                table.drop(conn)
    view = r.revision_view(db, draft["outbox_id"], root=tmp_path)
    assert not view["final_review_ready"] and not view["final_approval_usable"]
    remaining = set(inspect(db).get_table_names())
    assert remaining.isdisjoint(removed)
    assert {"outbox", "send_attempts", "email_materializations"} <= remaining


@pytest.mark.parametrize("state", ["ready", "pending", "unknown", "accepted", "failed"])
def test_delivery_states_and_attempts_prevent_revision_or_approval(db, draft, approved_package, configured, tmp_path, state):
    with db.begin() as conn:
        conn.execute(s.outbox.update().where(s.outbox.c.id == draft["outbox_id"]).values(state=state))
    before = snapshot(db)
    with pytest.raises(ValueError, match="never-attempted"):
        revise(db, draft, approved_package[0], {**configured, "postal_address": "BLOCKED SYNTHETIC ADDRESS"}, tmp_path)
    with pytest.raises(ValueError, match="blocked"):
        decide(db, draft, tmp_path)
    assert snapshot(db) == before


@pytest.mark.parametrize("state", ["pending", "unknown", "accepted", "failed"])
def test_accidentally_held_attempt_history_cannot_be_bypassed(db, draft, approved_package, configured, tmp_path, state):
    with db.begin() as conn:
        conn.execute(s.outbox.update().where(s.outbox.c.id == draft["outbox_id"]).values(state="ready"))
    attempt = reserve_attempt(db, draft["outbox_id"])
    with db.begin() as conn:
        conn.execute(s.attempts.update().where(s.attempts.c.id == attempt).values(state=state))
        conn.execute(s.outbox.update().where(s.outbox.c.id == draft["outbox_id"]).values(state="held"))
    before = snapshot(db)
    with pytest.raises(ValueError, match="never-attempted"):
        revise(db, draft, approved_package[0], {**configured, "postal_address": "BLOCKED SYNTHETIC ADDRESS"}, tmp_path)
    assert not r.revision_view(db, draft["outbox_id"], root=tmp_path)["final_review_ready"]
    assert snapshot(db) == before


def test_legacy_migration_preserves_originals_exports_and_attempts(db, draft, approved_package, tmp_path):
    _, lead = approved_package
    legacy_id = save_draft(db, lead["id"], lead["email"], "legacy-fixture", 0, "Synthetic legacy", "Legacy content")
    with db.begin() as conn:
        conn.execute(s.outbox.update().where(s.outbox.c.id == legacy_id).values(state="ready"))
    reserve_attempt(db, legacy_id)
    legacy = make_engine("sqlite:///" + str(tmp_path / "legacy-upgrade.db"))
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    def upgrade(revision):
        with legacy.begin() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, revision)
    try:
        upgrade("c20261023")
        new_tables = {"email_revisions", "email_revision_heads", "final_message_reviews"}
        new_tables.update({'campaign_targeting','recipient_geography','owner_test_reviews'})
        new_tables.update({'enrollment_state', 'enrollment_stops'})
        new_tables.update({'mailer_events', 'mailer_event_reviews', 'mailer_approvals', 'mailer_log'})
        new_tables.update(table.name for table in s.metadata.tables.values() if table.name.startswith(("simulation_", "gmail_")))
        with db.connect() as original, legacy.begin() as conn:
            for table in s.metadata.sorted_tables:
                if table.name not in new_tables:
                    values = [dict(row) for row in original.execute(select(table)).mappings()]
                    if values:
                        conn.execute(table.insert(), values)
        def old_records():
            with legacy.connect() as conn:
                return {name: conn.execute(text('SELECT * FROM "' + name + '" ORDER BY 1')).all()
                        for name in inspect(conn).get_table_names() if name not in new_tables | {"alembic_version"}}
        before = old_records()
        files = hashes(tmp_path / "output/email-drafts")
        upgrade("head")
        assert old_records() == before and hashes(tmp_path / "output/email-drafts") == files
        view = r.revision_view(legacy, draft["outbox_id"], root=tmp_path)
        assert view["message"] == draft["message"] and view["review_state"] == "pending"
        assert not view["final_approval_usable"]
        with legacy.connect() as conn:
            assert conn.execute(select(s.email_revisions)).mappings().one()["outbox_id"] == draft["outbox_id"]
            assert conn.execute(select(s.attempts)).mappings().one()["outbox_id"] == legacy_id
    finally:
        legacy.dispose()


def test_new_migration_unique_constraint_names_are_portable(db):
    # PostgreSQL creates backing indexes with these names; SQLite permits duplicates.
    names = []
    for table in (s.email_revisions, s.email_revision_heads, s.final_message_reviews):
        constraints = inspect(db).get_unique_constraints(table.name)
        names.extend(row["name"] for row in constraints)
    assert all(names) and len(names) == len(set(names))


@pytest.mark.parametrize("db", ["sqlite"], indirect=True)
def test_synthetic_complete_cli_demonstration(db, approved_package, configured, tmp_path, monkeypatch):
    assert db.dialect.name == "sqlite" and Path(db.url.database).parent == tmp_path
    monkeypatch.setenv("DATABASE_URL", str(db.url))
    monkeypatch.setenv("SEND_MODE", "dry-run")
    # Redirect only artifact roots; CLI still opens the selected disposable DB itself.
    for name in ("revision_view", "record_final_review", "revise_draft"):
        original = getattr(r, name)
        monkeypatch.setattr(r, name, lambda *args, _fn=original, **kwargs: _fn(*args, **{**kwargs, "root": tmp_path}))
    original_export = m.export_draft
    monkeypatch.setattr(m, "export_draft", lambda engine, identity: original_export(engine, identity, tmp_path))
    original_materialize = m.materialize_email
    monkeypatch.setattr(m, "materialize_email", lambda *args, **kwargs: original_materialize(*args, **{**kwargs, "root": tmp_path}))
    runner = CliRunner()
    steps = []
    def invoke(args, code=0):
        result = runner.invoke(app, args)
        assert result.exit_code == code, result.output
        data = json.loads(result.output)
        flags = data.get("readiness", data)
        assert flags["sendable"] is False and flags["delivery_ready"] is False
        steps.append({"command": args[0], "exit_code": result.exit_code, "result": data})
        return data
    def approve(view):
        return invoke(["email-final-review", draft["outbox_id"], "--revision-id", view["revision_id"],
            "--message-sha256", view["final_message_sha256"], "--revision-sha256", view["revision_sha256"],
            "--decision", "approved", "--reviewer", "Synthetic CLI reviewer", "--notes", "Synthetic demonstration only"])
    file = tmp_path / "synthetic-footer.json"
    file.write_text(json.dumps(configured))
    package = approved_package[0]
    created = invoke(["email-materialize", package["package_id"], "--approval-id", package["approval_id"], "--config", str(file)])
    assert created["created"]
    draft = r.revision_view(db, created["outbox_id"])
    reviewed = invoke(["email-final-view", draft["outbox_id"]])
    approved = approve(reviewed)
    file.write_text(json.dumps({**configured, "postal_address": "REPLACEMENT SYNTHETIC DEMO ADDRESS"}))
    newer = invoke(["email-revise", draft["outbox_id"], "--expected-revision-id", draft["revision_id"],
        "--expected-revision-sha256", draft["revision_sha256"], "--package-id", package["package_id"],
        "--approval-id", package["approval_id"], "--config", str(file),
        "--reviewer", "Synthetic CLI reviewer", "--reason", "Synthetic demo revision"])
    old = invoke(["email-final-view", draft["outbox_id"], "--revision-id", draft["revision_id"],
                  "--approval-id", approved["review_record"]["id"]], code=1)
    assert not old["final_approval_usable"]
    reviewed_newer = invoke(["email-final-view", draft["outbox_id"], "--revision-id", newer["revision_id"]])
    approved_newer = approve(reviewed_newer)
    assert approved_newer["final_approval_usable"]
    invoke(["email-draft-export", draft["outbox_id"]])
    (tmp_path / "synthetic-demonstration.json").write_text(json.dumps({"created_draft": created, "steps": steps}, indent=2))
