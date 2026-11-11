import copy
from concurrent.futures import ThreadPoolExecutor
from email import policy
from email.parser import BytesParser
import hashlib
import json
from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import inspect, select, text
from typer.testing import CliRunner

from app import concepts, materialization as m, schema as s
from app.cli import app
from app.db import make_engine
from app.importer import import_csv
from app.outbox import reserve_attempt, save_draft
from app.policy import record_eligibility, suppress
from test_concepts import concept, pilot, snapshot


@pytest.fixture
def configured():
    return {"version": 1, "config_id": "synthetic-footer-v1", "from_email": "hello@northwind.example.org", "reply_to": None,
            "postal_address": "SYNTHETIC TEST ADDRESS\n123 Fixture Lane\nExample City, ZZ 00000",
            "opt_out_text": "If you prefer no further contact, please reply to let me know.", "image_mode": "text_only"}


@pytest.fixture
def approved_package(db, concept, tmp_path):
    spec, _ = concept
    package = concepts.generate_preview(db, spec, tmp_path)
    review = concepts.record_review(package["package_id"], "approved", "Synthetic reviewer", "Fixture only; not a real approval",
                                    package["manifest_sha256"], tmp_path)
    package["approval_id"] = review["reviews"][-1]["review_id"]
    with db.connect() as conn:
        lead = dict(conn.execute(select(s.leads).where(s.leads.c.id == spec["lead_id"])).mappings().one())
    record_eligibility(db, lead["email"], "eligible", "Synthetic test decision", "Synthetic evidence only", "Fixture reviewer")
    return package, lead


def run(db, fixture, config, root, **kwargs):
    package, _ = fixture
    return m.materialize_email(db, package["package_id"], package["approval_id"], config, root=root, **kwargs)


def rows(db):
    with db.connect() as conn:
        return (conn.execute(select(s.outbox)).mappings().all(), conn.execute(select(s.email_materializations)).mappings().all(),
                conn.execute(select(s.attempts)).mappings().all())


def test_offline_success_holds_existing_outbox_and_exports_escaped_representations(db, approved_package, configured, tmp_path):
    package, lead = approved_package
    protected = snapshot(db)
    configured["postal_address"] += '\n<script>alert("fixture")</script> & test'
    result = run(db, approved_package, configured, tmp_path)
    assert result["created"] and result["state"] == "held" and result["readiness"]["materialization_ready"]
    assert not result["readiness"]["sendable"] and not result["readiness"]["delivery_ready"]
    assert "final_addressed_message_review_missing" in result["readiness"]["delivery_blockers"]
    assert "visual_email_not_complete" in result["readiness"]["delivery_blockers"]
    out, mat, attempts = rows(db)
    assert len(out) == len(mat) == 1 and attempts == []
    assert mat[0]["approval_id"] == package["approval_id"] and mat[0]["lead_revision"] == lead["revision"]
    assert mat[0]["package_manifest_sha256"] == package["manifest_sha256"]
    payload = json.loads(mat[0]["message_json"])
    assert payload["to"] == lead["email"] and payload["from"] == "hello@northwind.example.org"
    assert payload["subject"] == "Growth Opportunities for " + lead["company"]
    assert payload["body_text"].index("Kind regards,\nRobin Fixture\n") < payload["body_text"].index(configured["postal_address"])
    assert payload["body_text"].endswith(configured["opt_out_text"] + "\n")
    assert '<script>' not in payload["body_html"] and '&lt;script&gt;' in payload["body_html"]
    assert '<strong>' not in payload["body_html"] and '<img' not in payload["body_html"]
    directory = Path(m.export_draft(db, result["outbox_id"], tmp_path))
    mime = (directory / "message.eml").read_bytes()
    assert hashlib.sha256(mime).hexdigest() == mat[0]["final_message_sha256"] == result["final_message_sha256"]
    parsed = BytesParser(policy=policy.default).parsebytes(mime)
    assert parsed["To"] == lead["email"] and parsed.get_content_type() == "multipart/alternative"
    assert [p.get_content_type() for p in parsed.iter_parts()] == ["text/plain", "text/html"]
    assert list(parsed.iter_attachments()) == []
    assert m.export_draft(db, result["outbox_id"], tmp_path) == str(directory)
    after = snapshot(db)
    assert all(after[k] == protected[k] for k in protected if k not in {
        "outbox", "email_materializations", "email_revisions", "email_revision_heads"})
    with pytest.raises(ValueError, match="not ready"):
        reserve_attempt(db, result["outbox_id"])


def test_duplicate_and_concurrent_requests_create_one_operational_message(db, approved_package, configured, tmp_path):
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: run(db, approved_package, configured, tmp_path), range(2)))
    assert sum(r["created"] for r in results) == 1
    assert results[0]["outbox_id"] == results[1]["outbox_id"]
    again = run(db, approved_package, configured, tmp_path)
    assert not again["created"] and again["outbox_id"] == results[0]["outbox_id"]
    out, mat, attempts = rows(db)
    assert len(out) == len(mat) == 1 and not attempts


@pytest.mark.parametrize("mode", ["pending", "revoked", "reapproved", "new_package"])
def test_changed_or_missing_approval_never_inherits_permission(db, approved_package, concept, configured, tmp_path, mode):
    package, _ = approved_package
    first = run(db, approved_package, configured, tmp_path)
    if mode == "pending":
        result = m.materialize_email(db, package["package_id"], None, configured, root=tmp_path)
    elif mode == "new_package":
        cfg = copy.deepcopy(concepts.DEFAULT_CONFIG)
        cfg["body"]["cta"] = "Would a short discussion be helpful?"
        newer = concepts.generate_preview(db, concept[0], tmp_path, config=cfg, previous=package["package_id"])
        result = m.materialize_email(db, newer["package_id"], package["approval_id"], configured, root=tmp_path)
    else:
        review = concepts.record_review(package["package_id"], "changes_requested", "Fixture reviewer", "Synthetic revocation",
                                         package["manifest_sha256"], tmp_path)
        if mode == "reapproved":
            concepts.record_review(package["package_id"], "approved", "Fixture reviewer", "Synthetic replacement decision",
                                   package["manifest_sha256"], tmp_path)
        result = run(db, approved_package, configured, tmp_path)
    assert result["state"] == "blocked" and not result["created"]
    assert any("approval" in code for code in result["readiness"]["local_blockers"])
    assert len(rows(db)[0]) == 1
    if mode in {"revoked", "reapproved"}:
        assert not m.draft_readiness(db, first["outbox_id"], tmp_path)["readiness"]["materialization_ready"]
        with pytest.raises(ValueError, match="blocked"):
            m.export_draft(db, first["outbox_id"], tmp_path)


@pytest.mark.parametrize("mutation", ["package", "source", "lead_revision", "recipient_missing", "recipient_header", "held", "email_suppression", "domain_suppression"])
def test_readiness_blocks_altered_stale_ineligible_and_suppressed_contacts(db, approved_package, concept, configured, tmp_path, mutation):
    package, lead = approved_package
    if mutation == "package":
        (Path(package["review"]).parent / "email-preview.txt").write_text("altered")
    elif mutation == "source":
        (tmp_path / concept[1]["text_path"]).write_text("altered")
    elif mutation in {"lead_revision", "recipient_missing", "recipient_header"}:
        with db.begin() as conn:
            changes = {"revision": lead["revision"] + 1} if mutation == "lead_revision" else {
                "email": "" if mutation == "recipient_missing" else "recipient@business.com\r\nBcc: hidden@business.com"}
            conn.execute(s.leads.update().where(s.leads.c.id == lead["id"]).values(**changes))
    elif mutation == "held":
        record_eligibility(db, lead["email"], "held", "Fixture hold", "Fixture evidence", "Reviewer")
    else:
        suppress(db, lead["email"] if mutation == "email_suppression" else lead["domain"], "Synthetic opt-out",
                 "email" if mutation == "email_suppression" else "domain")
    result = run(db, approved_package, configured, tmp_path)
    assert result["state"] == "blocked" and result["readiness"]["local_blockers"]
    assert rows(db) == ([], [], [])
    if "suppression" in mutation:
        assert "suppressed" in result["readiness"]["local_blockers"]


def test_an_unassessed_contact_with_a_valid_address_needs_no_assessment(db, approved_package, configured, tmp_path):
    package, lead = approved_package
    with db.begin() as conn:
        conn.execute(s.eligibility.update().where(s.eligibility.c.lead_id == lead["id"]).values(
            decision="unknown", reason="Not assessed.", evidence="", reviewer=""))
    result = run(db, approved_package, configured, tmp_path)
    assert result["created"] and not any(b.startswith("contact_") for b in result["readiness"]["local_blockers"])
    with db.connect() as conn:  # nothing was recorded as consent or permission
        assert conn.execute(select(s.eligibility.c.decision).where(s.eligibility.c.lead_id == lead["id"])).scalar_one() == "unknown"


@pytest.mark.parametrize("field,value,code", [
    ("from_email", None, "from_email_missing"), ("from_email", "", "from_email_missing"),
    ("postal_address", "  ", "postal_address_missing"), ("postal_address", 0, "postal_address_invalid"),
    ("opt_out_text", None, "opt_out_text_missing"), ("from_email", "other@northwind.example.org", "sender_identity_mismatch"),
    ("from_email", "hello@northwind.example.org\r\nBcc: hidden@business.com", "from_email_invalid"),
    ("reply_to", "reply@business.com\nBcc: hidden@business.com", "reply_to_invalid"),
    ("image_mode", "visual", "raster_bundle_missing"),
])
def test_missing_configuration_and_injected_headers_are_not_valid_values(db, approved_package, configured, tmp_path, field, value, code):
    configured[field] = value
    result = run(db, approved_package, configured, tmp_path)
    assert code in result["readiness"]["local_blockers"] and rows(db) == ([], [], [])


def test_even_a_human_approved_unsafe_subject_is_rejected(db, approved_package, concept, configured, tmp_path):
    package = concepts.generate_preview(db, concept[0], tmp_path)
    folder = Path(package["review"]).parent
    manifest = json.loads((folder / "manifest.json").read_text())
    preview = json.loads((folder / "email-preview.json").read_text())
    preview["subject"] += "\r\nBcc: hidden@business.com"
    payload = json.dumps(preview).encode()
    (folder / "email-preview.json").write_bytes(payload)
    manifest["files"]["email-preview.json"] = hashlib.sha256(payload).hexdigest()
    manifest["email_content_sha256"] = concepts._hash(concepts._json({k:preview[k] for k in ("from","subject","body_text","body_html")}))
    (folder / "manifest.json").write_text(json.dumps(manifest))
    _, digest = concepts.verify_package(package["package_id"], tmp_path)
    review = concepts.record_review(package["package_id"], "approved", "Fixture reviewer", "Synthetic unsafe-copy test only", digest, tmp_path)
    result = m.materialize_email(db, package["package_id"], review["reviews"][-1]["review_id"], configured, root=tmp_path)
    assert "approved_headers_or_copy_invalid" in result["readiness"]["local_blockers"]
    assert rows(db) == ([], [], [])


def test_sender_footer_changes_conflict_instead_of_overwriting_draft(db, approved_package, configured, tmp_path):
    first = run(db, approved_package, configured, tmp_path)
    originals = rows(db)
    changed = {**configured, "config_id": "synthetic-footer-v2", "postal_address": "456 Different Synthetic Street"}
    conflict = run(db, approved_package, changed, tmp_path)
    assert "outbox_slot_has_different_request" in conflict["readiness"]["local_blockers"]
    assert rows(db) == originals
    from app.message_review import revise_draft
    package = approved_package[0]
    newer = revise_draft(db, first["outbox_id"], first["revision_id"], first["revision_sha256"],
        package["package_id"], package["approval_id"], changed, "Synthetic reviewer", "Synthetic footer change", tmp_path)
    assert newer["outbox_id"] == first["outbox_id"] and newer["final_message_sha256"] != first["final_message_sha256"]
    assert "final_addressed_message_review_missing" in newer["readiness"]["delivery_blockers"]


@pytest.mark.parametrize("alter", ["subject", "trace", "export"])
def test_post_materialization_tampering_is_visible(db, approved_package, configured, tmp_path, alter):
    first = run(db, approved_package, configured, tmp_path)
    if alter == "export":
        folder = Path(m.export_draft(db, first["outbox_id"], tmp_path))
        (folder / "message.html").write_text("altered")
        with pytest.raises(ValueError, match="not be overwritten"):
            m.export_draft(db, first["outbox_id"], tmp_path)
    else:
        with db.begin() as conn:
            table = s.outbox if alter == "subject" else s.email_materializations
            key = table.c.id if alter == "subject" else table.c.outbox_id
            changes = {"subject":"Changed subject"} if alter == "subject" else {"trace_json":"{}"}
            conn.execute(table.update().where(key == first["outbox_id"]).values(**changes))
        assert "materialized_draft_altered" in m.draft_readiness(db, first["outbox_id"], tmp_path)["readiness"]["local_blockers"]


@pytest.mark.parametrize("attempt_state", ["pending", "unknown", "accepted"])
def test_unresolved_attempt_is_never_reset_or_retried(db, approved_package, configured, tmp_path, attempt_state):
    first = run(db, approved_package, configured, tmp_path)
    with db.begin() as conn:
        conn.execute(s.outbox.update().where(s.outbox.c.id == first["outbox_id"]).values(state="ready"))
    attempt = reserve_attempt(db, first["outbox_id"])
    with db.begin() as conn:
        conn.execute(s.attempts.update().where(s.attempts.c.id == attempt).values(state=attempt_state))
        conn.execute(s.outbox.update().where(s.outbox.c.id == first["outbox_id"]).values(state=attempt_state))
    before = rows(db)
    blocked = run(db, approved_package, configured, tmp_path)
    expected = "accepted_attempt_prevents_resubmission" if attempt_state == "accepted" else "unresolved_send_attempt_requires_reconciliation"
    assert expected in blocked["readiness"]["local_blockers"]
    assert rows(db) == before and rows(db)[2][0]["id"] == attempt


def test_existing_legacy_slot_is_preserved_and_never_adopted(db, approved_package, configured, tmp_path):
    _, lead = approved_package
    old = save_draft(db, lead["id"], lead["email"], "offline-preview", 0, "Legacy subject", "Legacy body")
    with pytest.raises(ValueError, match="different content"):
        save_draft(db, lead["id"], lead["email"], "offline-preview", 0, "Changed subject", "Legacy body")
    result = run(db, approved_package, configured, tmp_path)
    assert "outbox_slot_has_different_request" in result["readiness"]["local_blockers"]
    assert len(rows(db)[0]) == 1 and rows(db)[0][0]["id"] == old and not rows(db)[1]


def test_new_migration_preserves_populated_legacy_tables(tmp_path, csv_file, lead):
    engine = make_engine("sqlite:///" + str(tmp_path / "legacy.db"))
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    def migrate_to(revision):
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, revision)
    try:
        migrate_to("b20261022")
        import_csv(engine, csv_file([lead]))
        with engine.connect() as conn:
            row = conn.execute(select(s.leads)).mappings().one()
        identity = save_draft(engine, row["id"], row["email"], "legacy", 0, "Legacy", "Retained")
        with engine.begin() as conn:
            conn.execute(s.outbox.update().where(s.outbox.c.id == identity).values(state="ready"))
        reserve_attempt(engine, identity)
        suppress(engine, row["email"], "Synthetic historical opt-out")
        def existing():
            with engine.connect() as conn:
                return {name:conn.execute(text('SELECT * FROM "' + name + '" ORDER BY 1')).all() for name in inspect(conn).get_table_names()
                        if name not in {"alembic_version", "email_materializations", "email_revisions", "email_revision_heads", "final_message_reviews",
                                        "campaign_targeting", "recipient_geography", "owner_test_reviews",
                                        "enrollment_state", "enrollment_stops",
                                        "mailer_events", "mailer_event_reviews", "mailer_approvals", "mailer_log"}
                        and not name.startswith(("simulation_", "gmail_"))}
        before = existing()
        migrate_to("head")
        assert existing() == before
        with engine.connect() as conn:
            assert not conn.execute(select(s.enrollment_state)).first()
            assert not conn.execute(select(s.enrollment_stops)).first()
        assert {c["name"] for c in inspect(engine).get_columns("email_materializations")} == set(s.email_materializations.c.keys())
    finally:
        engine.dispose()


def test_working_schema_is_never_implicitly_upgraded(db, approved_package, configured, tmp_path):
    with db.begin() as conn:
        conn.execute(text("DROP TABLE email_materializations"))
    result = run(db, approved_package, configured, tmp_path)
    assert "materialization_schema_missing" in result["readiness"]["local_blockers"]
    assert not inspect(db).has_table("email_materializations")


@pytest.mark.parametrize("change", ["suppression", "eligibility"])
def test_status_rechecks_contact_changes_after_creation(db, approved_package, configured, tmp_path, change):
    created = run(db, approved_package, configured, tmp_path)
    _, lead = approved_package
    if change == "suppression":
        suppress(db, lead["email"], "Synthetic later opt-out")
    else:
        record_eligibility(db, lead["email"], "held", "Synthetic later hold", "Fixture evidence", "Fixture reviewer")
    report = m.draft_readiness(db, created["outbox_id"], tmp_path)
    assert not report["readiness"]["materialization_ready"] and report["state"] == "held"
    assert len(rows(db)[0]) == 1 and not rows(db)[2]


def test_downgrade_refuses_to_discard_materialization_history(db, approved_package, configured, tmp_path):
    run(db, approved_package, configured, tmp_path)
    before = rows(db)
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    with pytest.raises(ValueError, match="history"):
        with db.begin() as conn:
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, "b20261022")
    assert rows(db) == before


def test_cli_materialization_and_status_use_only_the_selected_temporary_database(db, approved_package, configured, tmp_path, monkeypatch):
    if db.dialect.name != "sqlite":
        pytest.skip("Offline CLI intentionally targets existing local SQLite")
    package, _ = approved_package
    file = tmp_path / "sender.json"
    file.write_text(json.dumps(configured))
    monkeypatch.setenv("DATABASE_URL", str(db.url))
    monkeypatch.setenv("SEND_MODE", "dry-run")
    original_materialize, original_export, original_readiness, original_status = m.materialize_email, m.export_draft, m.email_readiness, m.draft_readiness
    monkeypatch.setattr(m, "materialize_email", lambda engine, pkg, aid, conf, campaign, step: original_materialize(engine, pkg, aid, conf, campaign, step, root=tmp_path))
    monkeypatch.setattr(m, "export_draft", lambda engine, identity: original_export(engine, identity, root=tmp_path))
    def readiness(engine, pkg, aid, conf, campaign="offline-preview", step=0, root=tmp_path):
        return original_readiness(engine, pkg, aid, conf, campaign, step, root=tmp_path)
    monkeypatch.setattr(m, "email_readiness", readiness)
    monkeypatch.setattr(m, "draft_readiness", lambda engine, identity, root=tmp_path: original_status(engine, identity, root=tmp_path))
    runner = CliRunner()
    args = [package["package_id"], "--approval-id", package["approval_id"], "--config", str(file)]
    result = runner.invoke(app, ["email-readiness", *args])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["sendable"] is False
    def failed_export(engine, identity):
        raise OSError("Synthetic first-export failure")
    monkeypatch.setattr(m, "export_draft", failed_export)
    first = runner.invoke(app, ["email-materialize", *args])
    assert first.exit_code == 1, first.output
    message = json.loads(first.output)
    assert message["created"] and message["export_status"] == "failed"
    monkeypatch.setattr(m, "export_draft", lambda engine, identity: original_export(engine, identity, root=tmp_path))
    again = runner.invoke(app, ["email-materialize", *args])
    assert again.exit_code == 0 and not json.loads(again.output)["created"]
    assert json.loads(again.output)["outbox_id"] == message["outbox_id"]
    status = runner.invoke(app, ["email-draft-status", message["outbox_id"]])
    assert status.exit_code == 0 and json.loads(status.output)["state"] == "held"
    assert len(rows(db)[0]) == 1 and not rows(db)[2]
