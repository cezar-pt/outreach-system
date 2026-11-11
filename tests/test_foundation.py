import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import pytest
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from typer.testing import CliRunner
from app import schema as s
from app.importer import import_csv
from app.jobs import claim, finish, run_previews
from app.policy import suppress, blocked_reasons, record_eligibility
from app.outbox import save_draft, reserve_attempt, record_outcome, DisabledTransport
from app.reports import make_report, status
from app.normalize import normalize_row, public_url
from app.config import Settings
from app.cli import app


def first_lead(db):
    with db.connect() as conn:
        return conn.execute(select(s.leads)).mappings().first()


def reasons(db):
    with db.connect() as conn:
        return blocked_reasons(conn, conn.execute(select(s.leads)).mappings().first())


def approved(db, lead):
    record_eligibility(db, lead["email"], "eligible", "Synthetic test assessment", "Synthetic evidence only", "Test reviewer")


def message(db, csv_file, lead):
    import_csv(db, csv_file([lead]))
    identity = first_lead(db)["id"]
    return save_draft(db, identity, lead["email"], "test-campaign", 0, "Subject", "Body")


def ready(db, mid):
    with db.begin() as conn:
        conn.execute(s.outbox.update().where(s.outbox.c.id == mid).values(state="ready"))


def test_reimport_is_idempotent(db, csv_file, lead):
    path = csv_file([lead, lead])
    assert import_csv(db, path)["inserted"] == 1
    assert import_csv(db, path)["duplicate"] == 2
    assert status(db)["leads"] == 1
    assert status(db)["jobs"] == {"pending": 1}


def test_bad_record_does_not_discard_good_records(db, csv_file, lead):
    result = import_csv(db, csv_file([lead, {**lead, "email": "bad"}, {**lead, "email": "two@sample.example.com"}]))
    assert result["inserted"] == 2 and result["error"] == 1
    with db.connect() as conn:
        assert conn.execute(select(s.import_rows.c.error).where(s.import_rows.c.status == "error")).scalar_one() == "Email address has invalid syntax."


def test_legacy_headers_and_missing_country_remain_unknown(db, csv_file):
    import_csv(db, csv_file([{"name": "", "company": "Legacy", "email": "legacy@example.com", "message": "Ignored legacy draft"}]))
    row = first_lead(db)
    assert row["contact_name"] == "" and row["country"] == ""
    assert any("Country is missing" in reason for reason in reasons(db))


def test_explicit_column_mapping(db, csv_file):
    result = import_csv(db, csv_file([{"Business": "Example", "Email Address": "a@example.com"}]), {"Business": "company", "Email Address": "email"})
    assert result["inserted"] == 1


def test_ambiguous_headers_rejected(db, tmp_path):
    path = tmp_path / "ambiguous.csv"
    path.write_text("company,email,Email\nA,a@example.com,b@example.com\n")
    with pytest.raises(ValueError, match="More than one"):
        import_csv(db, path)


def test_column_count_error_isolated(db, tmp_path):
    path = tmp_path / "bad-count.csv"
    path.write_text("company,email\nA,a@example.com,unexpected\nB,b@example.com\n")
    result = import_csv(db, path)
    assert result["error"] == result["inserted"] == 1


def test_changed_lead_creates_revision_and_keeps_recorded_decisions(db, csv_file, lead):
    import_csv(db, csv_file([lead]))
    approved(db, lead)
    result = import_csv(db, csv_file([{**lead, "website": "https://new.example.com"}]))
    assert result["updated"] == 1
    assert first_lead(db)["revision"] == 2
    with db.connect() as conn:
        record = conn.execute(select(s.eligibility)).mappings().one()
    # A genuine permission record is never erased by a re-import.
    assert record["decision"] == "eligible" and record["evidence"] == "Synthetic evidence only"
    assert not reasons(db)
    record_eligibility(db, lead["email"], "held", "Asked not to be contacted", "Synthetic phone note", "Test reviewer")
    import_csv(db, csv_file([{**lead, "website": "https://newer.example.com"}]))
    assert first_lead(db)["revision"] == 3
    # A do-not-contact decision survives a changed re-import.
    assert any(reason.startswith("Eligibility held: Asked not to be contacted") for reason in reasons(db))
    with db.connect() as conn:  # one preview job and one snapshot per contact revision
        assert conn.execute(select(func.count()).select_from(s.jobs)).scalar_one() == 3
        assert conn.execute(select(func.count()).select_from(s.import_rows).where(s.import_rows.c.snapshot_json.is_not(None))).scalar_one() == 3


def test_blank_cells_never_erase_fields(db, csv_file, lead):
    import_csv(db, csv_file([lead]))
    import_csv(db, csv_file([{**lead, "website": "", "notes": ""}]))
    assert first_lead(db)["website"] == lead["website"] + "/"
    assert first_lead(db)["notes"] == lead["notes"]


def test_suppression_survives_reimport_and_assessment(db, csv_file, lead):
    suppress(db, lead["email"], "Recipient opted out")
    path = csv_file([lead])
    import_csv(db, path)
    approved(db, lead)
    import_csv(db, path)
    assert any("Suppressed" in reason for reason in reasons(db))


def test_domain_suppression_applies_to_organization(db, csv_file, lead):
    import_csv(db, csv_file([lead]))
    suppress(db, "sample.example.com", "Organization opted out", "domain")
    assert any("Suppressed" in reason for reason in reasons(db))


@pytest.mark.parametrize("country", ["CA", "DK", ""])
def test_non_us_or_unknown_country_cannot_pass_policy(db, csv_file, lead, country):
    import_csv(db, csv_file([{**lead, "country": country}]))
    approved(db, lead)
    assert reasons(db)


def test_new_lead_with_valid_email_needs_no_assessment_and_records_no_consent(db, csv_file, lead):
    import_csv(db, csv_file([lead]))
    assert not reasons(db)
    with db.connect() as conn:
        record = conn.execute(select(s.eligibility)).mappings().one()
    # Nothing is fabricated: the stored record still says nobody assessed (or consented for) this contact.
    assert record["decision"] == "unknown" and record["evidence"] == "" and record["reviewer"] == ""


def test_concurrent_workers_claim_distinct_jobs(db, csv_file, lead):
    import_csv(db, csv_file([{**lead, "email": f"contact{i}@example.com"} for i in range(12)]))
    with ThreadPoolExecutor(max_workers=4) as pool:
        claimed = list(pool.map(lambda _: claim(db), range(12)))
    assert len({job["id"] for job in claimed}) == 12
    assert claim(db) is None


def test_expired_generation_job_recovers_with_fencing(db, csv_file, lead):
    import_csv(db, csv_file([lead]))
    now = int(time.time()) + 5
    old = claim(db, lease_seconds=10, now=now)
    assert claim(db, now=now + 5) is None
    new = claim(db, lease_seconds=10, now=now + 11)
    assert old["id"] == new["id"] and old["lease_token"] != new["lease_token"]
    assert not finish(db, old["id"], old["lease_token"], result={}, now=now + 12)
    assert finish(db, new["id"], new["lease_token"], result={"ok": True}, now=now + 12)


def test_expired_worker_cannot_complete_without_reclaim(db, csv_file, lead):
    import_csv(db, csv_file([lead]))
    now = int(time.time()) + 5
    job = claim(db, lease_seconds=1, now=now)
    assert not finish(db, job["id"], job["lease_token"], result={}, now=now + 1)


def test_retries_stop_after_maximum_attempts(db, csv_file, lead):
    import_csv(db, csv_file([lead]))
    now = int(time.time()) + 5
    for offset in [0, 2, 4]:
        assert claim(db, lease_seconds=1, now=now + offset)
    assert claim(db, now=now + 6) is None
    assert status(db)["jobs"] == {"failed": 1}


def test_failure_backoff_prevents_immediate_retry(db, csv_file, lead):
    import_csv(db, csv_file([lead]))
    now = int(time.time()) + 5
    job = claim(db, now=now)
    assert finish(db, job["id"], job["lease_token"], error="TestError", now=now)
    assert claim(db, now=now + 1) is None
    assert claim(db, now=now + 2)


def test_preview_does_not_claim_assets_or_delivery(db, csv_file, lead):
    import_csv(db, csv_file([lead]))
    assert run_previews(db) == 1 and run_previews(db) == 0
    with db.connect() as conn:
        result = json.loads(conn.execute(select(s.jobs.c.result_json)).scalar_one())
    assert result["would_send"] is False
    assert result["website_checked"] is False and result["mockups_generated"] is False
    assert status(db)["outbox"] == status(db)["send_attempts"] == 0


@pytest.mark.parametrize("state", ["pending", "unknown", "accepted"])
def test_unresolved_or_accepted_attempt_cannot_be_resent(db, csv_file, lead, state):
    mid = message(db, csv_file, lead)
    ready(db, mid)
    aid = reserve_attempt(db, mid)
    if state != "pending":
        record_outcome(db, aid, state)
    ready(db, mid)  # Even accidental outbox reset cannot bypass attempt history.
    with pytest.raises(ValueError, match="Reconcile"):
        reserve_attempt(db, mid)


def test_definite_failure_can_have_new_attempt(db, csv_file, lead):
    mid = message(db, csv_file, lead)
    ready(db, mid)
    first = reserve_attempt(db, mid)
    record_outcome(db, first, "failed")
    assert reserve_attempt(db, mid) != first


def test_terminal_provider_outcome_cannot_be_overwritten(db, csv_file, lead):
    mid = message(db, csv_file, lead)
    ready(db, mid)
    aid = reserve_attempt(db, mid)
    record_outcome(db, aid, "accepted")
    with pytest.raises(ValueError, match="terminal"):
        record_outcome(db, aid, "failed")


def test_outbox_database_enforces_unique_campaign_step(db, csv_file, lead):
    mid = message(db, csv_file, lead)
    with db.connect() as conn:
        row = dict(conn.execute(select(s.outbox).where(s.outbox.c.id == mid)).mappings().one())
    with pytest.raises(IntegrityError):
        with db.begin() as conn:
            conn.execute(s.outbox.insert().values(**{**row, "id": "different-id"}))


def test_suppression_holds_ready_mail(db, csv_file, lead):
    mid = message(db, csv_file, lead)
    ready(db, mid)
    suppress(db, lead["email"], "Stop requested")
    with pytest.raises(ValueError):
        reserve_attempt(db, mid)


def test_report_escapes_untrusted_input_and_flags_org_duplicates(db, csv_file, lead, tmp_path):
    import_csv(db, csv_file([{**lead, "notes": "<script>alert(1)</script>"}, {**lead, "email": "other@sample.example.com"}]))
    path = Path(make_report(db, tmp_path / "report.html"))
    content = path.read_text()
    assert "<script>alert" not in content and "&lt;script&gt;" in content
    assert "shared website domain" in content and "shared company name" in content
    assert "default-src 'none'" in content


@pytest.mark.parametrize("url", ["http://127.0.0.1", "http://localhost", "http://secret.internal", "https://user:password@example.com", "file:///etc/passwd", "https://example.com:8080"])
def test_unsafe_url_shapes_rejected(url):
    with pytest.raises(ValueError):
        public_url(url)


def test_normalization_does_not_strip_email_dots_or_plus(lead):
    row = normalize_row({**lead, "email": "Sales.Team+One@Example.com"})
    assert row["email_key"] == "sales.team+one@example.com"


def test_live_mode_is_not_a_configuration_toggle(monkeypatch):
    monkeypatch.setenv("SEND_MODE", "live")
    with pytest.raises(ValueError, match="dry-run only"):
        Settings.load()
    with pytest.raises(RuntimeError, match="not implemented"):
        DisabledTransport().send()


def test_cli_status(db, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", db.url.render_as_string(hide_password=False))
    monkeypatch.setenv("SEND_MODE", "dry-run")
    result = CliRunner().invoke(app, ["status"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["send_mode"] == "dry-run"
