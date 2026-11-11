"""Explicit capture pages, and capture into the mailer ledger through the documented DATABASE_URL override.

Disposable databases/ledgers and controlled renderers only; never the live ledger."""
from dataclasses import fields
import json
from pathlib import Path

import pytest
from sqlalchemy import func, select
from typer.testing import CliRunner

from app import mailer, schema as s
from app.capture import enqueue_captures, run_captures
from app.capture_net import Broker, CaptureBlocked, CaptureSettings, Response
from app.cli import app
from app.importer import import_csv
from synthetic_identity import CLOSING, CONTACT_TEXT, SENDER
from test_capture import fake_result
from test_mailer import ledger  # noqa: F401  (disposable ledger fixture)

ROOT_URL = "https://business4.com/"
PAGES = ["https://business4.com/we-fix-stuff/", "https://business4.com/repair-policy/"]
INTAKE = "If the repair is more complex or extensive, we'll give you a call to discuss options before we do anything."
POLICY = "the tool will be returned unassembled, unless you specifically request the tool be discarded"
TABLES_KEPT = ("leads", "eligibility", "suppressions", "outbox", "attempts", "campaigns", "mailer_approvals",
               "email_revisions", "gmail_control")


@pytest.fixture
def businesses(db, csv_file):
    rows = [{"company": f"Controlled company {i}", "email": f"contact{i}@business{i}.com",
             "website": f"https://business{i}.com/", "country": "US", "notes": "Synthetic"} for i in range(5)]
    path = csv_file(rows)
    import_csv(db, path)
    return path


def explicit_result(url, settings, texts=None, extra=()):
    """Controlled stand-in: each requested page (not the homepage) in both viewports; discovery gets the homepage."""
    if not settings.pages and not extra:
        return fake_result(url)
    result = {"status": "success", "error": "", "pages": []}
    for page_url in (*settings.pages, *extra):
        for page in fake_result(page_url)["pages"]:
            page["visible_text"] = (texts or {}).get(page_url, "Observed page text.")
            result["pages"].append(page)
    return result


class ControlledRenderer:
    image = "controlled-test-only"

    def __init__(self, texts=None, extra=()):
        self.texts, self.extra, self.calls = texts, extra, []

    def render(self, url, settings, broker, heartbeat=lambda: True):
        self.calls.append((url, settings.pages))
        return explicit_result(url, settings, self.texts, self.extra)


def artifacts_under(monkeypatch, root):
    import app.capture as service
    original = service.publish_capture
    monkeypatch.setattr(service, "publish_capture", lambda *a, **kw: original(*a, output_root=root, **kw))


def requests_for(db, company):
    with db.connect() as conn:
        return [dict(row) for row in conn.execute(select(s.capture_requests, s.jobs.c.state).select_from(
                s.capture_requests.join(s.jobs, s.capture_requests.c.job_id == s.jobs.c.id)
                .join(s.leads, s.jobs.c.lead_id == s.leads.c.id)).where(s.leads.c.company == company)).mappings()]


def test_explicit_pages_select_one_named_business_anywhere_in_the_csv(db, businesses):
    # Discovery selection is limited to the first three; explicit capture names one business directly.
    with pytest.raises(ValueError, match="exactly match"):
        enqueue_captures(db, businesses, company="Controlled company 4")
    queued = enqueue_captures(db, businesses, company="Controlled company 4", pages=list(reversed(PAGES)))
    assert [row["company"] for row in queued] == ["Controlled company 4"] and queued[0]["url"] == ROOT_URL
    [request] = requests_for(db, "Controlled company 4")
    assert json.loads(request["settings_json"])["pages"] == sorted(PAGES)
    # Repeating is deduplicated; another page set is a separate bounded request.
    again = enqueue_captures(db, businesses, company="Controlled company 4", pages=PAGES)
    assert again[0]["job_id"] == queued[0]["job_id"] and again[0]["cached_or_already_queued"]
    enqueue_captures(db, businesses, company="Controlled company 4", pages=PAGES[:1])
    assert len(requests_for(db, "Controlled company 4")) == 2


def test_automatic_discovery_requests_are_unchanged(db, businesses):
    queued = enqueue_captures(db, businesses)
    assert [row["company"] for row in queued] == [f"Controlled company {i}" for i in range(3)]
    legacy = {f.name for f in fields(CaptureSettings)} - {"pages"}
    for i in range(3):
        [request] = requests_for(db, f"Controlled company {i}")
        assert set(json.loads(request["settings_json"])) == legacy
    assert CaptureSettings().dictionary() == {k: v for k, v in CaptureSettings(pages=()).dictionary().items()}
    assert "pages" not in CaptureSettings().dictionary()


@pytest.mark.parametrize("pages", [
    ["https://unrelated.com/we-fix-stuff/"], ["http://127.0.0.1/we-fix-stuff/"], ["https://localhost/x/"],
    ["https://business4.com.evil.com/x/"], ["https://example.com/x/"], ["https://business4.com/login/"],
    ["https://business4.com/we-fix-stuff/?id=1"], ["https://www.unrelated.com/"], ["file:///etc/passwd"],
    [f"https://business4.com/page-{i}/" for i in range(4)]])
def test_unsafe_unrelated_or_unbounded_pages_are_rejected_before_queueing(db, businesses, pages):
    with db.connect() as conn:
        before = conn.execute(select(func.count()).select_from(s.jobs)).scalar_one()
    with pytest.raises(ValueError):
        enqueue_captures(db, businesses, company="Controlled company 4", pages=pages)
    with db.connect() as conn:
        assert conn.execute(select(func.count()).select_from(s.jobs)).scalar_one() == before


def test_explicit_pages_need_one_named_business(db, businesses):
    with pytest.raises(ValueError, match="--company"):
        enqueue_captures(db, businesses, pages=PAGES)
    with pytest.raises(ValueError):
        enqueue_captures(db, businesses, company="Not in the CSV", pages=PAGES)


def test_settings_bound_explicit_pages():
    with pytest.raises(ValueError):
        CaptureSettings(max_pages=2, pages=tuple(PAGES))  # at most max_pages - 1 explicit pages
    with pytest.raises(ValueError):
        CaptureSettings(pages=(PAGES[0], PAGES[0]))


def broker_with(responses, address="93.184.216.34"):
    def resolver(host, port, timeout):
        return [address]

    def transport(url, resolved, timeout, limit):
        from urllib.parse import urlsplit
        path = urlsplit(url).path
        if path == "/robots.txt":
            return Response(404, {"content-type": "text/plain"}, b"")
        return responses[path]
    return Broker(ROOT_URL, CaptureSettings(pages=tuple(PAGES)), resolver=resolver, transport=transport)


def test_broker_still_guards_explicit_page_requests():
    html = Response(200, {"content-type": "text/html"}, b"<h1>ok</h1>")
    assert broker_with({"/we-fix-stuff/": html}).fetch(PAGES[0]).status == 200
    offsite = Response(302, {"location": "https://unrelated.com/x/"}, b"")
    with pytest.raises(CaptureBlocked, match="cross_site_document"):
        broker_with({"/we-fix-stuff/": offsite}).fetch(PAGES[0])
    private = Response(302, {"location": "http://10.0.0.5/x/"}, b"")
    with pytest.raises(CaptureBlocked):
        broker_with({"/we-fix-stuff/": private}).fetch(PAGES[0])
    with pytest.raises(CaptureBlocked, match="non_public_address"):
        broker_with({"/we-fix-stuff/": html}, address="10.0.0.5").fetch(PAGES[0])


def test_runs_are_scoped_to_their_own_requests_and_never_repeat(db, businesses, tmp_path, monkeypatch):
    import app.capture as service
    discovery = enqueue_captures(db, businesses)
    explicit = enqueue_captures(db, businesses, company="Controlled company 4", pages=PAGES)
    renderer = ControlledRenderer()
    monkeypatch.setattr(service, "require_verified_runtime", lambda: renderer)
    artifacts_under(monkeypatch, tmp_path / "captures")
    # The explicit run touches only its request; unrelated queued jobs stay pending.
    result = run_captures(db, businesses, company="Controlled company 4", pages=PAGES)
    assert [row["status"] for row in result["captures"]] == ["success"]
    assert renderer.calls == [(ROOT_URL, tuple(sorted(PAGES)))]
    with db.connect() as conn:
        states = dict(conn.execute(select(s.jobs.c.id, s.jobs.c.state).where(s.jobs.c.stage == "website_capture")).all())
        rows = conn.execute(select(s.evidence.c.source_url, s.evidence.c.final_url, s.evidence.c.viewport)).all()
    assert states[explicit[0]["job_id"]] == "completed"
    assert all(states[row["job_id"]] == "pending" for row in discovery)
    assert sorted(rows) == sorted((u, u, v) for u in PAGES for v in ("desktop", "mobile"))  # no homepage
    manifest = json.loads(next((tmp_path / "captures").glob("*/manifest.json")).read_bytes())
    assert manifest["settings"]["pages"] == sorted(PAGES)  # requested pages recorded with the evidence
    # Repeating creates nothing; a discovery run never picks up explicit requests.
    assert run_captures(db, businesses, company="Controlled company 4", pages=PAGES)["captures"] == []
    enqueue_captures(db, businesses, company="Controlled company 4", pages=PAGES[:1])
    run_captures(db, businesses)
    assert all(call[1] == () for call in renderer.calls[1:]) and len(renderer.calls) == 4
    with db.connect() as conn:
        assert conn.execute(select(func.count()).select_from(s.captures)).scalar_one() == 4


def test_evidence_for_an_unrequested_page_is_rejected_and_nothing_is_published(db, businesses, tmp_path, monkeypatch):
    import app.capture as service
    enqueue_captures(db, businesses, company="Controlled company 4", pages=PAGES)
    monkeypatch.setattr(service, "require_verified_runtime",
                        lambda: ControlledRenderer(extra=["https://business4.com/about/"]))
    artifacts_under(monkeypatch, tmp_path / "captures")
    with pytest.raises(ValueError, match="not explicitly requested"):
        run_captures(db, businesses, company="Controlled company 4", pages=PAGES)
    with db.connect() as conn:
        assert conn.execute(select(func.count()).select_from(s.captures)).scalar_one() == 0
        assert conn.execute(select(func.count()).select_from(s.evidence)).scalar_one() == 0
    assert not (tmp_path / "captures").exists()


# ---------------------------------------------------------------- capture into the mailer ledger

def snapshot(path, tables=TABLES_KEPT):
    from app.db import make_engine
    engine = make_engine("sqlite:///" + str(path))
    try:
        with engine.connect() as conn:
            return {t: sorted(map(tuple, conn.exec_driver_sql(f"select * from {t}").all())) for t in tables
                    if conn.dialect.has_table(conn, t)}
    finally:
        engine.dispose()


def ledger_capture(ledger, monkeypatch, tmp_path, company="Business 1", site="https://business1.com/"):
    import app.capture as service
    pages = [site + "we-fix-stuff/", site + "repair-policy/"]
    texts = {pages[0]: INTAKE, pages[1]: POLICY}
    monkeypatch.setattr(service, "require_verified_runtime", lambda: ControlledRenderer(texts))
    artifacts_under(monkeypatch, ledger.root / "output/captures")  # the ledger root, as in the live layout
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + str(ledger.path))  # documented per-session override
    args = ["--pilot-csv", str(ledger.root / "capture.csv"), "--company", company, "--campaign", "batch-1",
            "--page", pages[1], "--page", pages[0]]
    runner = CliRunner()
    queued = runner.invoke(app, ["queue-captures", *args])
    assert queued.exit_code == 0, queued.output
    ran = runner.invoke(app, ["run-captures", *args])
    assert ran.exit_code == 0, ran.output
    return pages, json.loads(ran.stdout)


def ledger_evidence(ledger, url, viewport="desktop"):
    from app.db import make_engine
    engine = make_engine("sqlite:///" + str(ledger.path))
    try:
        with engine.connect() as conn:
            return dict(conn.execute(select(s.evidence).where(s.evidence.c.source_url == url, s.evidence.c.viewport == viewport)
                                     .order_by(s.evidence.c.captured_at.desc())).mappings().first())
    finally:
        engine.dispose()


def draft_for(ledger, company, lead_email, categories):
    from app.db import make_engine
    engine = make_engine("sqlite:///" + str(ledger.path))
    with engine.connect() as conn:
        lead = conn.execute(select(s.leads).where(s.leads.c.email_key == lead_email)).mappings().one()
    engine.dispose()
    return {"version": 1, "signature": ledger.sender["signature"],
            "source_spec": {"version": 1, "template": "product-enquiry-v1", "lead_id": lead["id"],
                            "lead_revision": lead["revision"],
                            "source_review": {"reviewer": "Automated test selection", "limitations": ["Synthetic."]},
                            "proposal": {"title": "Estimate page", "rationale": "Proposed estimate page.",
                                         "categories": categories}},
            "email": {"from": SENDER, "subject": f"Growth Opportunities for {company}",
                      "body_text": "Hello team,\n\nYour page says you call before complex repairs.\n\nWould this help?"
                                   + CLOSING + CONTACT_TEXT + "\n"}}


def test_ledger_capture_feeds_draft_import_and_preserves_operational_records(ledger, monkeypatch, tmp_path):
    before = snapshot(ledger.path)
    packages = len(list((ledger.root / "output/concepts").iterdir()))
    pages, ran = ledger_capture(ledger, monkeypatch, tmp_path)
    assert [row["status"] for row in ran["captures"]] == ["success"]
    intake, policy = ledger_evidence(ledger, pages[0]), ledger_evidence(ledger, pages[1])
    assert (ledger.root / "output/captures" / intake["capture_id"] / "manifest.json").is_file()
    assert snapshot(ledger.path) == before  # only capture tables changed
    categories = [{"label": "complex", "evidence_id": intake["id"], "quote": INTAKE},
                  {"label": "unassembled", "evidence_id": policy["id"], "quote": POLICY}]
    package = mailer.import_draft(ledger.path, draft_for(ledger, "Business 1", "contact1@business1.com", categories))
    sources = json.loads((ledger.root / "output/concepts" / package["package_id"] / "sources.json").read_bytes())
    assert [x["evidence_id"] for x in sources] == [intake["id"], policy["id"]]
    assert [x["source_url"] for x in sources] == pages
    assert len(list((ledger.root / "output/concepts").iterdir())) == packages + 1
    # Repeating queue/run adds nothing.
    _, again = ledger_capture(ledger, monkeypatch, tmp_path)
    assert again["captures"] == []


@pytest.mark.parametrize("problem", ["altered_text", "missing_text", "other_lead", "wrong_quote"])
def test_ledger_evidence_integrity_and_lead_binding_are_enforced_at_import(ledger, monkeypatch, tmp_path, problem):
    pages, _ = ledger_capture(ledger, monkeypatch, tmp_path)
    page = ledger_evidence(ledger, pages[0])
    artifact = ledger.root / "output/captures" / page["capture_id"] / Path(page["text_path"]).name
    company, email, quote = "Business 1", "contact1@business1.com", INTAKE
    if problem == "altered_text":
        artifact.write_text(INTAKE + " Altered.", encoding="utf-8")
    elif problem == "missing_text":
        artifact.unlink()
    elif problem == "other_lead":
        company, email = "Business 2", "contact2@business2.com"
    else:
        quote = "We never call before repairs."
    categories = [{"label": "complex", "evidence_id": page["id"], "quote": quote},
                  {"label": "repair", "evidence_id": page["id"], "quote": quote}]
    before = len(list((ledger.root / "output/concepts").iterdir()))
    with pytest.raises(ValueError):
        mailer.import_draft(ledger.path, draft_for(ledger, company, email, categories))
    assert len(list((ledger.root / "output/concepts").iterdir())) == before
