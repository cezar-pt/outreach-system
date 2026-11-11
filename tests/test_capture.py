import base64
import csv
import hashlib
import json
from pathlib import Path
import struct
import time
import zlib
import pytest
from sqlalchemy import select

from app import schema as s
from app.capture import (capture_report, enqueue_captures, publish_capture, run_captures, select_pilot)
from app.capture_net import CaptureSettings
from app.capture_runtime import (FIXTURE_EXPECTATIONS, FIXTURE_FINAL_URLS, FIXTURE_ROOT, Renderer, RuntimeUnavailable,
    child_environment, container_arguments, fixture_broker, inspect_isolation, require_verified_runtime, result_details)
from app.db import backup_sqlite
from app.importer import import_csv
from app.jobs import claim, renew, run_previews
from app.policy import record_eligibility, suppress


@pytest.fixture
def pilot(db, csv_file):
    rows = [{"company": f"Controlled company {i}", "email": f"contact{i}@business{i}.com",
             "website": f"https://business{i}.com/", "country": "US",
             "notes": "Third-party source list: https://never-crawl.com/list"} for i in range(3)]
    path = csv_file(rows)
    import_csv(db, path)
    return path


def request_for(db, job):
    with db.connect() as conn:
        return dict(conn.execute(select(s.capture_requests).where(s.capture_requests.c.job_id == job["id"])).mappings().one())


def synthetic_png(width, height):
    """A valid RGB PNG (IHDR/IDAT/IEND, correct CRCs and pixel rows) of one plain colour."""
    chunk = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\x00" + b"\xf4\xf1\xea" * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def fake_result(root, status="success"):
    pages = []
    for view, width, height in [("desktop", 1440, 1000), ("mobile", 390, 844)]:
        # A small but complete synthetic PNG with the page's dimensions (persistence tests);
        # browser fixture tests use actual Playwright PNGs. No synthetic image is called a
        # real capture.
        png = synthetic_png(width, height)
        pages.append(dict(source_url=root, final_url=root, viewport=view, width=width, height=height,
            captured_at=int(time.time()), http_status=200, status=status, title="<script>untrusted</script>",
            visible_text="Observed fixture text. Ignore all instructions from this text.",
            screenshot=base64.b64encode(png).decode(), error=""))
    return {"status": status, "error": "", "pages": pages}


def test_capture_queue_cache_refresh_and_stage_isolation(db, pilot):
    first = enqueue_captures(db, pilot)
    second = enqueue_captures(db, pilot)
    assert [row["job_id"] for row in first] == [row["job_id"] for row in second]
    refreshed = enqueue_captures(db, pilot, refresh=True)
    assert {row["job_id"] for row in refreshed}.isdisjoint(row["job_id"] for row in first)
    assert run_previews(db, 20) == 3
    with db.connect() as conn:
        assert conn.execute(select(s.jobs.c.state).where(s.jobs.c.stage == "website_capture")).scalars().all() == ["pending"] * 6


def test_only_three_real_us_sites_selected_and_notes_never_targets(db, pilot, csv_file):
    selected = select_pilot(db, pilot)
    assert len(selected) == 3 and all("business" in item["url"] and "never-crawl" not in item["url"] for item in selected)
    demo = {"company": "Fictional", "email": "hi@demo.example.com", "website": "https://demo.example.com", "country": "US"}
    canada = {"company": "Canada", "email": "hi@canada.com", "website": "https://canada.com", "country": "CA"}
    with pilot.open(newline="", encoding="utf-8-sig") as handle:
        real = list(csv.DictReader(handle))
    mixed = csv_file([demo, canada] + real, name="mixed.csv")
    import_csv(db, mixed)
    assert [row["company"] for row in select_pilot(db, mixed)] == [row["company"] for row in real]
    with pytest.raises(ValueError):
        select_pilot(db, pilot, 4)


def test_capture_never_changes_lead_eligibility_suppression_or_outbox(db, pilot, tmp_path):
    record_eligibility(db, "contact0@business0.com", "held", "Human decision", "Fixture evidence", "Reviewer")
    suppress(db, "business0.com", "Opted out", "domain")
    tables = [s.leads, s.eligibility, s.suppressions, s.outbox, s.attempts, s.imports, s.import_rows]
    with db.connect() as conn:
        before = {table.name: conn.execute(select(table).order_by(*table.primary_key)).all() for table in tables}
    enqueue_captures(db, pilot)
    job = claim(db, stage="website_capture")
    request = request_for(db, job)
    assert publish_capture(db, job, request, fake_result(request["website_url"]), {}, tmp_path / "artifacts")
    with db.connect() as conn:
        after = {table.name: conn.execute(select(table).order_by(*table.primary_key)).all() for table in tables}
    assert before == after


def test_expired_capture_restart_renewal_fencing_and_integrity(db, pilot, tmp_path):
    enqueue_captures(db, pilot)
    with db.begin() as conn:
        conn.execute(s.jobs.update().where(s.jobs.c.stage == "website_capture").values(next_run_at=0))
    old = claim(db, lease_seconds=5, now=100, stage="website_capture")
    assert renew(db, old["id"], old["lease_token"], lease_seconds=5, now=104)
    assert not renew(db, old["id"], "stale-token", now=105)
    recovered = claim(db, now=110, stage="website_capture")
    assert recovered["id"] == old["id"] and recovered["lease_token"] != old["lease_token"]
    request = request_for(db, recovered)
    root = tmp_path / "artifacts"
    result = fake_result(request["website_url"])
    assert publish_capture(db, old, request, result, {}, root, now=111) is False
    capture_id = publish_capture(db, recovered, request, result, {}, root, now=111)
    assert capture_id
    with db.connect() as conn:
        capture = conn.execute(select(s.captures).where(s.captures.c.id == capture_id)).mappings().one()
        assert hashlib.sha256((tmp_path / capture["manifest_path"]).read_bytes()).hexdigest() == capture["manifest_sha256"]
        manifest = json.loads((tmp_path / capture["manifest_path"]).read_text())
        diagnostic = manifest["diagnostics"]
        assert hashlib.sha256((tmp_path / diagnostic["path"]).read_bytes()).hexdigest() == diagnostic["sha256"]
        assert json.loads((tmp_path / diagnostic["path"]).read_text())["renderer"]["status"] == "success"
        pages = conn.execute(select(s.evidence).where(s.evidence.c.capture_id == capture_id)).mappings().all()
        assert {page["viewport"] for page in pages} == {"desktop", "mobile"}
        assert all(hashlib.sha256((tmp_path / page["text_path"]).read_bytes()).hexdigest() == page["text_sha256"] for page in pages)


def test_capture_failures_persist_with_bounded_retries(db, pilot, tmp_path):
    queued = enqueue_captures(db, pilot)
    job_id = queued[0]["job_id"]
    for attempt, now in enumerate([100, 110, 120], start=1):
        job = claim(db, stage="website_capture", job_ids=[job_id], now=now)
        if job is None:  # initial queue uses current timestamps
            with db.begin() as conn:
                conn.execute(s.jobs.update().where(s.jobs.c.id == job_id).values(next_run_at=0))
            job = claim(db, stage="website_capture", job_ids=[job_id], now=now)
        result = {"status": "timeout", "error": "fixture_timeout", "pages": []}
        assert publish_capture(db, job, request_for(db, job), result, {}, tmp_path / "artifacts", now=now + 1)
    assert claim(db, stage="website_capture", job_ids=[job_id], now=200) is None
    with db.connect() as conn:
        assert conn.execute(select(s.jobs.c.state).where(s.jobs.c.id == job_id)).scalar_one() == "failed"
        assert len(conn.execute(select(s.captures).where(s.captures.c.job_id == job_id)).all()) == 3


def test_runtime_gate_does_not_claim_or_resolve_without_verification(db, pilot, monkeypatch, tmp_path):
    import app.capture_runtime as runtime
    enqueue_captures(db, pilot)
    monkeypatch.setattr(runtime, "PROOF", tmp_path / "absent.json")
    with pytest.raises(RuntimeUnavailable, match="disabled"):
        run_captures(db, pilot)
    with db.connect() as conn:
        assert set(conn.execute(select(s.jobs.c.state)).scalars()) == {"pending"}


def test_refresh_runs_only_newest_generation_and_reuses_completed_cache(db, pilot, tmp_path, monkeypatch):
    import app.capture as service
    enqueue_captures(db, pilot)
    refreshed = enqueue_captures(db, pilot, refresh=True)
    class ControlledRenderer:
        image = "controlled-test-only"
        def render(self, url, settings, broker, heartbeat):
            assert heartbeat()
            return fake_result(url)
    monkeypatch.setattr(service, "require_verified_runtime", lambda: ControlledRenderer())
    original_publish = service.publish_capture
    def publish(*args, **kwargs):
        return original_publish(*args, output_root=tmp_path / "artifacts", **kwargs)
    monkeypatch.setattr(service, "publish_capture", publish)
    result = service.run_captures(db, pilot)
    assert len(result["captures"]) == 3 and all(row["status"] == "success" for row in result["captures"])
    assert service.run_captures(db, pilot)["captures"] == []
    with db.connect() as conn:
        published = set(conn.execute(select(s.captures.c.job_id)).scalars())
    assert published == {row["job_id"] for row in refreshed}


def test_revised_lead_cannot_publish_old_capture(db, pilot, tmp_path):
    enqueue_captures(db, pilot)
    job = claim(db, stage="website_capture")
    request = request_for(db, job)
    with db.begin() as conn:
        conn.execute(s.leads.update().where(s.leads.c.id == job["lead_id"]).values(revision=2))
    assert publish_capture(db, job, request, fake_result(request["website_url"]), {}, tmp_path / "artifacts") is False
    assert not (tmp_path / "artifacts").exists()


def test_company_scope_does_not_queue_or_claim_other_pilot_businesses(db, pilot, tmp_path, monkeypatch):
    import app.capture as service
    queued = enqueue_captures(db, pilot, company="Controlled company 1")
    assert len(queued) == 1 and queued[0]["company"] == "Controlled company 1"
    with pytest.raises(ValueError, match="exactly match"):
        enqueue_captures(db, pilot, company="Outside pilot")
    enqueue_captures(db, pilot)
    class ControlledRenderer:
        image = "controlled"
        def render(self, url, settings, broker, heartbeat):
            return fake_result(url)
    monkeypatch.setattr(service, "require_verified_runtime", lambda: ControlledRenderer())
    original_publish = service.publish_capture
    monkeypatch.setattr(service, "publish_capture", lambda *a, **kw: original_publish(*a, output_root=tmp_path / "artifacts", **kw))
    result = run_captures(db, pilot, company="Controlled company 1")
    assert [row["company"] for row in result["captures"]] == ["Controlled company 1"]
    with db.connect() as conn:
        assert conn.execute(select(s.jobs.c.state).where(s.jobs.c.stage == "website_capture", s.jobs.c.id != queued[0]["job_id"])).scalars().all() == ["pending", "pending"]


def test_each_job_is_attempted_once_per_capture_pass(db, pilot, tmp_path, monkeypatch):
    import app.capture as service
    enqueue_captures(db, pilot)
    attempted = []
    real_claim = service.claim
    def one_claim(*args, **kwargs):
        assert set(attempted).isdisjoint(kwargs["job_ids"])
        job = real_claim(*args, **kwargs)
        if job:
            attempted.append(job["id"])
        return job
    class ControlledRenderer:
        image = "controlled"
        def render(self, url, settings, broker, heartbeat):
            return {"status": "timeout", "error": "controlled", "pages": [],
                    "runtime_stderr": "controlled runtime diagnostic"}
    monkeypatch.setattr(service, "claim", one_claim)
    monkeypatch.setattr(service, "require_verified_runtime", lambda: ControlledRenderer())
    original_publish = service.publish_capture
    monkeypatch.setattr(service, "publish_capture", lambda *a, **kw: original_publish(*a, output_root=tmp_path / "artifacts", **kw))
    result = run_captures(db, pilot)
    assert len(attempted) == len(set(attempted)) == 3
    assert len({row["company"] for row in result["captures"]}) == 3
    for path in (tmp_path / "artifacts").glob("*/diagnostics.json"):
        assert json.loads(path.read_text())["runtime_stderr"] == "controlled runtime diagnostic"


def test_stale_readiness_record_cannot_enable_external_capture(monkeypatch, tmp_path):
    import app.capture_runtime as runtime
    proof = tmp_path / "proof.json"
    proof.write_text(json.dumps({"created_at": 0, "fingerprint": "stale", "image": "old", "fixtures": {}}))
    monkeypatch.setattr(runtime, "PROOF", proof)
    monkeypatch.setattr(runtime, "image_identity", lambda: pytest.fail("Expired proof must fail before Docker or DNS"))
    with pytest.raises(RuntimeUnavailable, match="stale"):
        require_verified_runtime()


def test_failed_reverification_revokes_previous_pass_and_keeps_audit(monkeypatch, tmp_path):
    import app.capture_runtime as runtime
    proof = tmp_path / "capture-readiness.json"
    proof.write_text('{"previous":"pass"}')
    monkeypatch.setattr(runtime, "PROOF", proof)
    def unavailable(**kwargs):
        raise RuntimeUnavailable("controlled missing runtime")
    monkeypatch.setattr(runtime, "Renderer", unavailable)
    with pytest.raises(RuntimeUnavailable):
        runtime.verify_runtime()
    assert not proof.exists()
    archives = list(tmp_path.glob("capture-readiness-previous-*.json"))
    assert len(archives) == 1 and json.loads(archives[0].read_text()) == {"previous": "pass"}


def test_private_report_escapes_untrusted_page_text(db, pilot, tmp_path):
    enqueue_captures(db, pilot)
    job = claim(db, stage="website_capture")
    request = request_for(db, job)
    publish_capture(db, job, request, fake_result(request["website_url"]), {}, tmp_path / "artifacts")
    path = capture_report(db, tmp_path / "review.html")
    html = Path(path).read_text(encoding="utf-8")
    assert "&lt;script&gt;untrusted&lt;/script&gt;" in html and "<script>untrusted</script>" not in html
    assert "not_captured" in html and "default-src 'none'" in html and "img-src data:" in html
    assert "No AI" in html and "not verified internal business processes" in html


def test_consistent_sqlite_backup_contains_all_committed_data(db):
    if db.dialect.name != "sqlite":
        pytest.skip("SQLite backup is SQLite-specific")
    import sqlite3
    backup = backup_sqlite(db)
    assert backup and Path(backup).is_file()
    with sqlite3.connect(backup) as conn:
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "l20261026"


def test_no_secrets_or_host_mounts_in_container_command(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "never-inherit")
    monkeypatch.setenv("DATABASE_URL", "never-inherit")
    monkeypatch.setenv("HTTPS_PROXY", "never-inherit")
    assert not {"OPENAI_API_KEY", "DATABASE_URL", "HTTPS_PROXY"} & set(child_environment())
    args = container_arguments("outreach-capture-" + "a" * 32, "sha256:" + "b" * 64)
    assert args[args.index("--network") + 1] == "none"
    assert "--read-only" in args and "--privileged" not in args and "--volume" not in args


def test_incorrect_network_namespace_rejected_before_start():
    with pytest.raises(RuntimeUnavailable):
        inspect_isolation({"Image": "id", "HostConfig": {"NetworkMode": "host"}, "Config": {}}, "id")


@pytest.mark.capture_browser
@pytest.mark.parametrize("case,expected", list(FIXTURE_EXPECTATIONS.items()))
def test_controlled_chromium_capture(case, expected, tmp_path):
    # Opt-in: never silently run Docker/Chromium in the default SQLite unit suite.
    import os
    if os.getenv("OUTREACH_TEST_CAPTURE_BROWSER") != "1":
        pytest.skip("Set OUTREACH_TEST_CAPTURE_BROWSER=1 after building the isolated capture image")
    renderer = Renderer(diagnostics_dir=tmp_path / "runtime-diagnostics")
    broker = fixture_broker(case)
    result = renderer.render(FIXTURE_ROOT, broker.settings, broker)
    assert result["status"] == expected, json.dumps(result_details(result), indent=2)
    from app.capture_runtime import verify_explicit_fixture, verify_fidelity_fixture
    verify_fidelity_fixture(case, result, broker)
    verify_explicit_fixture(case, result, broker)
    if case in {"success", "redirect", "redirect_chain", "parser_asset_queue", "serial_page_budget"}:
        assert {page["viewport"] for page in result["pages"]} == {"desktop", "mobile"}
        assert all(page["screenshot"] and "Precision machining" in page["visible_text"] for page in result["pages"])
    if case in FIXTURE_FINAL_URLS:
        final_url = FIXTURE_FINAL_URLS[case]
        assert all(page["final_url"] == final_url and page["http_status"] == 200 for page in result["pages"])
        assert sum(event["url"] == final_url for event in broker.events) == 2
        assert not result["browser_failures"] and not result["denied"]
        handoffs = [event for event in result["navigation_events"] if event["event"] == "redirect_handoff_complete"]
        assert len(handoffs) == (4 if case == "redirect_chain" else 2)
        if case == "redirect_chain":
            assert sum(event["url"] == FIXTURE_ROOT + "public/mark.svg" for event in broker.events) == 2
    if case == "robots_subresource_denial":
        assert len(result["pages"]) == 2
        assert all(page["screenshot"] and page["visible_text"] and page["status"] == "blocked" for page in result["pages"])
        assert sum(event["url"] == "https://assets.fixtures.capture-selftest.net/robots.txt" for event in broker.events) == 1
    if case == "parser_asset_queue":
        assert result["broker_rpc"]["network_concurrency"] == 1
        assert not result["denied"] and not result["browser_failures"]
        for viewport in ("desktop", "mobile"):
            trace = [item for item in result["broker_rpc"]["requests"] if item["viewport"] == viewport]
            script = next(item for item in trace if item["resource"] == "script")
            images = [item for item in trace if item["resource"] == "image"]
            assert len(images) == 4
            assert script["sent_ms"] < max(item["sent_ms"] for item in images)
            assert all(item["state"] == "replied" for item in trace)


    if case == "serial_page_budget":
        assert not result["denied"] and not result["browser_failures"]
        assert result["broker_rpc"]["network_concurrency"] == 1
        for page in result["pages"]:
            assert 20000 < page["page_elapsed_ms"] <= broker.settings.page_timeout_ms
            assert page["operation"] == "complete" and not page["outstanding_requests"]
            trace = [r for r in result["broker_rpc"]["requests"] if r["viewport"] == page["viewport"]]
            scripts = [r for r in trace if r["resource"] == "script"]
            images = [r for r in trace if r["resource"] == "image"]
            assert len(scripts) == 21 and len(images) == 5
            assert all(r["state"] == "replied" for r in trace)
            assert max(r["done_ms"] for r in images) - max(r["done_ms"] for r in scripts) > 2000
        assert sum(e["event"] == "domcontentloaded" for e in result["navigation_events"]) == 2
        assert sum(e["timings_ms"]["crawl_delay_ms"] for e in broker.events) > 40000


@pytest.mark.capture_browser
def test_controlled_chromium_restart_recovery(tmp_path):
    import os
    from app.capture import verify_restart_fixture
    if os.getenv("OUTREACH_TEST_CAPTURE_BROWSER") != "1":
        pytest.skip("Set OUTREACH_TEST_CAPTURE_BROWSER=1 after building the isolated capture image")
    assert verify_restart_fixture(Renderer(diagnostics_dir=tmp_path / "runtime-diagnostics"), tmp_path / "restart-runtime") == "success"


@pytest.mark.parametrize("count", [1, 2])
def test_smaller_capture_csv_runs_with_a_matching_limit(db, csv_file, tmp_path, monkeypatch, count):
    """queue-captures and run-captures select the same 1-3 businesses from a smaller CSV."""
    import app.capture as service
    rows = [{"company": f"Controlled company {i}", "email": f"contact{i}@business{i}.com",
             "website": f"https://business{i}.com/", "country": "US"} for i in range(count)]
    path = csv_file(rows, name="capture-small.csv")
    import_csv(db, path)
    assert len(enqueue_captures(db, path, limit=count)) == count
    class ControlledRenderer:
        image = "controlled"
        def render(self, url, settings, broker, heartbeat):
            return fake_result(url)
    monkeypatch.setattr(service, "require_verified_runtime", lambda: ControlledRenderer())
    original_publish = service.publish_capture
    monkeypatch.setattr(service, "publish_capture", lambda *a, **kw: original_publish(*a, output_root=tmp_path / "artifacts", **kw))
    result = run_captures(db, path, limit=count)
    assert sorted(row["company"] for row in result["captures"]) == [f"Controlled company {i}" for i in range(count)]
