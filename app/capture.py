"""Pilot selection, capture leases, immutable artifacts and private evidence report."""
import base64
import csv
from dataclasses import replace
import hashlib
import html
import json
from pathlib import Path
import struct
import time
from sqlalchemy import func, select

from app.capture_net import Broker, CaptureBlocked, CaptureSettings, CaptureTimeout, checked_url, same_site
from app.capture_runtime import ROOT, RuntimeUnavailable, fingerprint, require_verified_runtime, result_details
from app.importer import ALIASES, uid
from app.jobs import claim, finish, renew
from app.normalize import normalize_row
from app.paths import capture_artifact, portable
from app.schema import capture_requests, captures, evidence, jobs, leads
from app.campaigns import campaign_policy, effective_geography, DEFAULT_COUNTRIES

STATUSES = {"success", "blocked", "timeout", "missing_website", "cookie_wall", "error"}


def select_pilot(engine, filename, limit=3, *, campaign=None, active_countries=DEFAULT_COUNTRIES, company=None):
    """company: explicit-page capture names one business anywhere in the CSV; other rows are not examined."""
    if not 1 <= limit <= 3:
        raise ValueError("This pilot is limited to three distinct targeted businesses.")
    path = Path(filename)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    selected, domains, refused = [], set(), []
    with path.open(encoding="utf-8-sig", newline="") as handle, engine.connect() as conn:
        targeting = campaign_policy(conn,campaign,active_countries)
        if targeting['purpose'] != 'commercial':
            raise ValueError('Owner-mailbox test permission does not authorize website capture.')
        reader = csv.DictReader(handle)
        for number, row in enumerate(reader, start=2):
            if None in row or any(value is None for value in row.values()):
                raise ValueError("Malformed pilot CSV row.")
            data = normalize_row({ALIASES.get(key.strip().lower(), key.strip().lower()): value for key, value in row.items()})
            if company is not None and data["company"] != company:
                continue
            lead = conn.execute(select(leads).where(leads.c.email_key == data["email_key"])).mappings().one_or_none()
            country = effective_geography(conn,lead)['country'] if lead else data['country']
            if not country or country not in targeting['target_countries']:
                continue
            if data["website"]:
                try:
                    website = checked_url(data["website"])
                except CaptureBlocked as exc:
                    refused.append((data["website"], str(exc)))
                    continue  # reserved/demo/invalid targets never become network work
            else:
                website = ""
            if not lead or lead["country"] != data["country"] or lead["website"] != data["website"] or lead["company"] != data["company"]:
                raise ValueError("Pilot and database differ; review the import before capture.")
            domain = data["domain"] or lead["id"]
            if domain in domains:
                continue
            domains.add(domain)
            selected.append({"lead_id": lead["id"], "company": lead["company"], "revision": lead["revision"],
                             "url": website, "pilot_sha256": digest, "pilot_record": number})
            if len(selected) == limit:
                break
    if refused and not selected:
        # One business (a named company, or a one-row file as an automatic campaign writes): say why, instead of
        # "not enough businesses".
        website, reason = refused[0]
        raise ValueError(f"capture_website_refused: the website {website} is never visited ({reason}): "
                         + ("a reserved example or test domain is demonstration data, not a real business website."
                            if reason == "reserved_hostname" else "it is not a public web address."))
    if company is not None and len(selected) != 1:
        raise ValueError("Company must exactly match one targeted business in the pilot CSV.")
    if len(selected) != limit:
        raise ValueError("Pilot does not contain enough distinct imported businesses in the target countries; missing countries are excluded.")
    return selected


def _company_scope(selected, company):
    if company is None:
        return selected
    matches = [item for item in selected if item["company"] == company]
    if len(matches) != 1:
        raise ValueError("Company must exactly match one of the three selected pilot businesses.")
    return matches


def explicit_pages(website, pages):
    """Canonical, sorted, deduplicated pages on the lead's own website; never another site."""
    root = checked_url(website)
    chosen = sorted({checked_url(page) for page in pages})
    if not chosen or any(not same_site(root, page) for page in chosen):
        raise ValueError("Explicit capture pages must be on the lead's own website.")
    return tuple(chosen)


def _selection(engine, filename, limit, company, pages, campaign, active_countries):
    if pages is None:
        return _company_scope(select_pilot(engine, filename, 3 if company is not None else limit,
                              campaign=campaign, active_countries=active_countries), company)
    if company is None:
        raise ValueError("Explicit capture pages require --company to name exactly one business.")
    return select_pilot(engine, filename, 1, campaign=campaign, active_countries=active_countries, company=company)


def enqueue_captures(engine, filename, limit=3, refresh=False, settings=None, company=None, *, campaign=None,
                     active_countries=DEFAULT_COUNTRIES, pages=None):
    """pages: explicit same-site source URLs for the one named company, captured instead of the homepage and discovery."""
    settings = settings or CaptureSettings()
    selected = _selection(engine, filename, limit, company, pages, campaign, active_countries)
    if pages is not None:
        if not selected[0]["url"]:
            raise ValueError("Explicit capture pages need the lead's website.")
        chosen = explicit_pages(selected[0]["url"], pages)
        if len(chosen) > settings.max_pages - 1:
            raise ValueError(f"At most {settings.max_pages - 1} explicit pages per capture.")
        settings = replace(settings, pages=chosen)
    results = []
    with engine.begin() as conn:
        for item in selected:
            lead = conn.execute(select(leads).where(leads.c.id == item["lead_id"]).with_for_update()).mappings().one()
            key = hashlib.sha256(json.dumps([lead["id"], item["url"], lead["revision"], settings.dictionary(), fingerprint()], sort_keys=True).encode()).hexdigest()
            old = conn.execute(select(capture_requests).where(capture_requests.c.cache_key == key)
                               .order_by(capture_requests.c.generation.desc())).mappings().first()
            if old and not refresh:
                results.append({**item, "job_id": old["job_id"], "cached_or_already_queued": True})
                continue
            # Versions span settings changes and explicit refresh without duplicating
            # or replacing the original profile_preview revision.
            maximum = conn.execute(select(func.max(jobs.c.generation)).where(jobs.c.lead_id == lead["id"],
                jobs.c.stage == "website_capture", jobs.c.lead_revision == lead["revision"])).scalar_one()
            generation = 0 if maximum is None else maximum + 1
            job_id, now = uid(), int(time.time())
            conn.execute(jobs.insert().values(id=job_id, lead_id=lead["id"], stage="website_capture",
                lead_revision=lead["revision"], generation=generation, state="pending", attempts=0,
                max_attempts=3, next_run_at=now, created_at=now))
            conn.execute(capture_requests.insert().values(job_id=job_id, cache_key=key, generation=generation,
                website_url=item["url"], settings_json=json.dumps(settings.dictionary(), sort_keys=True),
                pilot_sha256=item["pilot_sha256"], pilot_record=item["pilot_record"]))
            results.append({**item, "job_id": job_id, "cached_or_already_queued": False})
    return results


def _valid_result(result, root, settings):
    if result.get("status") not in STATUSES or not isinstance(result.get("pages"), list):
        raise ValueError("Invalid capture result.")
    pages = result["pages"]
    if len(pages) > settings.max_pages * 2:
        raise ValueError("Capture exceeded page limits.")
    seen, urls = set(), set()
    for page in pages:
        if page["status"] not in STATUSES - {"missing_website"} or page["viewport"] not in {"desktop", "mobile"}:
            raise ValueError("Invalid evidence state.")
        for field in ("source_url", "final_url"):
            if not same_site(root, checked_url(page[field])):
                raise ValueError("Evidence escaped the selected site.")
        pair = page["source_url"], page["viewport"]
        if pair in seen:
            raise ValueError("Duplicate evidence.")
        seen.add(pair)
        urls.add(page["source_url"])
        expected = (1440, 1000) if page["viewport"] == "desktop" else (390, 844)
        if (page["width"], page["height"]) != expected:
            raise ValueError("Invalid viewport.")
        if len(page["visible_text"]) > settings.max_text_chars or len(page["title"]) > 1000:
            raise ValueError("Evidence text limit.")
        if len(page.get("original_visible_text", "")) > settings.max_text_chars:
            raise ValueError("Original evidence text limit.")
        if len(page.get("interactions", [])) > 1:
            raise ValueError("At most one promotional dismissal per page.")
        if (any(i.get("outcome") for i in page.get("interactions", []))
                and not page.get("original_screenshot")):
            raise ValueError("Interaction needs original screenshot evidence.")
        for screenshot_key in ("screenshot", "original_screenshot"):
            if not page.get(screenshot_key):
                continue
            raw = base64.b64decode(page[screenshot_key], validate=True)
            if (len(raw) > 8 * 1024 * 1024 or len(raw) < 24 or raw[:8] != b"\x89PNG\r\n\x1a\n"
                    or struct.unpack(">II", raw[16:24]) != expected):
                raise ValueError("Invalid screenshot PNG.")
        if not page.get("screenshot") and page["status"] == "success":
            raise ValueError("Successful evidence needs a screenshot.")
        if page["status"] == "success" and (page.get("limitations") or page.get("outstanding_requests")
                or page.get("overlay_review") or any(i.get("decision") == "review" or
                   i.get("outcome") in {"attempted", "failed_requires_review"} for i in page.get("interactions", []))):
            raise ValueError("Incomplete evidence cannot be successful.")
    if len(urls) > settings.max_pages:
        raise ValueError("Too many distinct pages.")
    if settings.pages and not urls <= set(settings.pages):
        raise ValueError("Evidence includes a page that was not explicitly requested.")
    required = settings.pages or (root,)  # explicit pages replace the homepage
    if result["status"] == "success" and (not pages or any(page["status"] != "success" for page in pages)
            or not all((url, view) in seen for url in required for view in ("desktop", "mobile"))):
        raise ValueError("Successful capture requires both viewports of every required page.")


def publish_capture(engine, job, request, result, network, output_root=ROOT / "output" / "captures", now=None):
    settings = CaptureSettings(**json.loads(request["settings_json"]))
    _valid_result(result, request["website_url"], settings)
    real_clock = now is None
    now = int(time.time()) if real_clock else now
    capture_id = uid()
    # Every attempt gets a new directory; refresh and retries never overwrite evidence.
    output_root = Path(output_root).resolve()
    directory = output_root / capture_id
    # Stored paths are relative (output/captures/<id>/<file> in a project), so a moved folder keeps working.
    base = output_root.parent.parent if (output_root.name, output_root.parent.name) == ("captures", "output") else output_root.parent
    rel = lambda path: portable(path, base)
    rows, manifest = [], {"version": 1, "capture_id": capture_id, "job_id": job["id"],
        "lead_id": job["lead_id"], "lead_revision": job["lead_revision"], "created_at": now,
        "status": result["status"], "settings": settings.dictionary(), "pilot_sha256": request["pilot_sha256"],
        "pilot_record": request["pilot_record"], "implementation": fingerprint(), "network": network, "evidence": []}
    with engine.begin() as conn:
        current = conn.execute(select(jobs).where(jobs.c.id == job["id"], jobs.c.state == "running",
            jobs.c.lease_token == job["lease_token"], jobs.c.lease_expires_at > now).with_for_update()).mappings().first()
        lead = conn.execute(select(leads).where(leads.c.id == job["lead_id"]).with_for_update()).mappings().one()
        if not current or lead["revision"] != job["lead_revision"] or lead["website"] != request["website_url"]:
            return False
        directory.mkdir(parents=True, exist_ok=False)
        for number, page in enumerate(result["pages"], start=1):
            text = page["visible_text"].encode("utf-8")
            text_path = directory / f"{number:02d}-{page['viewport']}.txt"
            text_path.write_bytes(text)
            screenshot_path, screenshot_hash = "", ""
            if page["screenshot"]:
                screenshot = base64.b64decode(page["screenshot"], validate=True)
                image = directory / f"{number:02d}-{page['viewport']}.png"
                image.write_bytes(screenshot)
                screenshot_path, screenshot_hash = rel(image), hashlib.sha256(screenshot).hexdigest()
            row = {key: page[key] for key in ("source_url", "final_url", "viewport", "width", "height", "http_status", "title", "visible_text", "status")}
            row.update(id=uid(), capture_id=capture_id, captured_at=now, text_path=rel(text_path),
                text_sha256=hashlib.sha256(text).hexdigest(), screenshot_path=screenshot_path,
                screenshot_sha256=screenshot_hash, error=page.get("error", "")[:1000])
            rows.append(row)
            observed = {key: value for key, value in row.items() if key != "visible_text"}
            for key in ("interactions", "screenshot_phase", "original_captured_at", "observed_page_url", "overlay_review", "limitations", "text_usability", "screenshot_usability"):
                if key in page:
                    observed[key] = page[key]
            for key, suffix in (("original_screenshot", "png"), ("original_visible_text", "txt")):
                if key in page:
                    original = (base64.b64decode(page[key], validate=True) if suffix == "png" else page[key].encode("utf-8"))
                    original_path = directory / f"{number:02d}-{page['viewport']}-original.{suffix}"
                    original_path.write_bytes(original)
                    observed[key + "_path"] = rel(original_path)
                    observed[key + "_sha256"] = hashlib.sha256(original).hexdigest()
            manifest["evidence"].append(observed)
        diagnostics_path = directory / "diagnostics.json"
        diagnostics = json.dumps({"renderer": result_details(result),
            "runtime_stderr": result.get("runtime_stderr", "")}, ensure_ascii=True, indent=2).encode()
        diagnostics_path.write_bytes(diagnostics)
        manifest["diagnostics"] = {"path": rel(diagnostics_path), "sha256": hashlib.sha256(diagnostics).hexdigest()}
        manifest_path = directory / "manifest.json"
        payload = json.dumps(manifest, ensure_ascii=True, indent=2).encode()
        manifest_path.write_bytes(payload)
        if real_clock and current["lease_expires_at"] <= int(time.time()):
            # Unpublished files are orphaned private artifacts, not evidence.
            # No stale worker can commit DB references, even after slow disk I/O.
            return False
        conn.execute(captures.insert().values(id=capture_id, job_id=job["id"], lead_id=job["lead_id"],
            lead_revision=job["lead_revision"], created_at=now, status=result["status"], error=result.get("error", "")[:1000],
            manifest_path=rel(manifest_path), manifest_sha256=hashlib.sha256(payload).hexdigest(),
            network_json=json.dumps(network, ensure_ascii=True)))
        if rows:
            conn.execute(evidence.insert(), rows)
        retry = result["status"] in {"timeout", "error"}
        state = ("failed" if current["attempts"] >= current["max_attempts"] else "pending") if retry else "completed"
        conn.execute(jobs.update().where(jobs.c.id == job["id"]).values(state=state,
            lease_token=None, lease_expires_at=None, next_run_at=now + min(300, 2 ** current["attempts"]),
            error=result["status"] if retry else None,
            result_json=json.dumps({"capture_id": capture_id, "status": result["status"]})))
    return capture_id


def run_captures(engine, filename, limit=3, company=None, *, campaign=None, active_countries=DEFAULT_COUNTRIES, pages=None,
                 output_root=None):
    """pages: run only this company's request for exactly these explicit pages; otherwise discovery requests only.
    output_root: artifact folder of the ledger's installation (default: this project's output/captures)."""
    selected = _selection(engine, filename, limit, company, pages, campaign, active_countries)
    wanted = list(explicit_pages(selected[0]["url"], pages)) if pages is not None else None
    # Check before claiming jobs or making DNS requests; failure preserves the queue.
    renderer = require_verified_runtime()
    selected_ids = [item["lead_id"] for item in selected]
    with engine.connect() as conn:
        allowed = conn.execute(select(capture_requests, jobs.c.lead_id, jobs.c.lead_revision).join(jobs)
            .where(jobs.c.lead_id.in_(selected_ids), jobs.c.stage == "website_capture")).mappings().all()
    chosen = {item["lead_id"]: item for item in selected}
    latest = {}
    for row in allowed:
        item = chosen[row["lead_id"]]
        key = hashlib.sha256(json.dumps([item["lead_id"], item["url"], item["revision"],
            json.loads(row["settings_json"]), fingerprint()], sort_keys=True).encode()).hexdigest()
        if (row["lead_revision"] == item["revision"] and row["website_url"] == item["url"]
                and row["pilot_sha256"] == item["pilot_sha256"] and row["cache_key"] == key
                and json.loads(row["settings_json"]).get("pages") == wanted
                and (row["lead_id"] not in latest or row["generation"] > latest[row["lead_id"]]["generation"])):
            latest[row["lead_id"]] = row
    allowed = [row["job_id"] for row in latest.values()]
    results = []
    for _ in range(min(limit, 3)):
        job = claim(engine, lease_seconds=90, stage="website_capture", job_ids=allowed)
        if not job:
            break
        # One attempt per job in this invocation, even if another slow business
        # makes a prior transient failure's backoff expire during this pass.
        allowed.remove(job["id"])
        with engine.connect() as conn:
            request = conn.execute(select(capture_requests).where(capture_requests.c.job_id == job["id"])).mappings().one()
        settings = CaptureSettings(**json.loads(request["settings_json"]))
        broker = None
        try:
            if not request["website_url"]:
                result = {"status": "missing_website", "error": "No website supplied; nothing inferred.", "pages": []}
            else:
                broker = Broker(request["website_url"], settings)
                result = renderer.render(request["website_url"], settings, broker,
                    heartbeat=lambda: renew(engine, job["id"], job["lease_token"]))
        except RuntimeUnavailable:
            finish(engine, job["id"], job["lease_token"], error="isolation_runtime_unavailable")
            raise
        except (CaptureBlocked, CaptureTimeout) as exc:
            result = {"status": "timeout" if isinstance(exc, CaptureTimeout) else "blocked", "error": str(exc), "pages": []}
        except Exception:
            result = {"status": "error", "error": "capture_failed; no fabricated evidence", "pages": []}
        network = {"requests": broker.events if broker else [], "blocked": broker.blocked if broker else [],
                   "failed_requests": broker.failures if broker else [],
                   "robots": broker.robots_decisions if broker else [], "renderer": result_details(result),
                   "isolation": "network-none", "image": renderer.image}
        capture_id = publish_capture(engine, job, request, result, network,
                                     **({'output_root': output_root} if output_root is not None else {}))
        results.append({"company": chosen[job["lead_id"]]["company"], "capture_id": capture_id,
                        "status": result["status"] if capture_id else "stale_worker_discarded"})
    return {"captures": results, "emails_sent": 0}


def capture_report(engine, destination=ROOT / "output" / "capture-review.html"):
    e = lambda value: html.escape(str(value), quote=True)
    cards = []
    def image_markup(path_value, checksum, label, capture_id):
        path = capture_artifact(path_value, capture_id, ROOT)
        if path is not None and path.is_file():
            payload = path.read_bytes()
            if hashlib.sha256(payload).hexdigest() == checksum:
                return '<img alt="' + e(label) + '" src="data:image/png;base64,' + base64.b64encode(payload).decode("ascii") + '">'
            return '<p>Screenshot integrity check failed.</p>'
        return '<p>Screenshot file unavailable.</p>'
    with engine.connect() as conn:
        requests = conn.execute(select(capture_requests, leads.c.company, jobs.c.state, jobs.c.error,
            jobs.c.lead_revision, jobs.c.lead_id).select_from(capture_requests.join(jobs,
            capture_requests.c.job_id == jobs.c.id).join(leads, jobs.c.lead_id == leads.c.id))
            .order_by(jobs.c.created_at, jobs.c.id)).mappings().all()
        for request in requests:
            latest = conn.execute(select(captures).where(captures.c.job_id == request["job_id"])
                .order_by(captures.c.created_at.desc(), captures.c.id.desc())).mappings().first()
            state = latest["status"] if latest else "not_captured"
            cards.append(f'<article><h2>{e(request["company"])}</h2><p>Website: {e(request["website_url"] or "Missing")}</p>'
                         f'<p>Capture status: <strong>{e(state)}</strong>; job: {e(request["state"])}; revision {request["lead_revision"]}; generation {request["generation"]}.</p>')
            if not latest:
                cards.append('<p>No website has been observed for this request. Run capture-doctor --verify before external capture.</p></article>')
                continue
            cards.append(f'<p>Capture ID: {e(latest["id"])}; UTC timestamp: {latest["created_at"]}.</p>'
                         f'<p>{e(latest["error"])}</p><p>Evidence manifest: {e(latest["manifest_path"])}<br>SHA-256: {e(latest["manifest_sha256"])}</p>')
            manifest_pages = {}
            manifest_path = capture_artifact(latest["manifest_path"], latest["id"], ROOT)
            if (manifest_path is not None and manifest_path.is_file()
                    and hashlib.sha256(manifest_path.read_bytes()).hexdigest() == latest["manifest_sha256"]):
                manifest_pages = {p["id"]: p for p in json.loads(manifest_path.read_text(encoding="utf-8"))["evidence"]}
            for page in conn.execute(select(evidence).where(evidence.c.capture_id == latest["id"]).order_by(evidence.c.source_url, evidence.c.viewport)).mappings():
                cards.append(f'<section><h3>{e(page["viewport"])} · {page["width"]}×{page["height"]} · {e(page["status"])}</h3>'
                    f'<p>Source: {e(page["source_url"])}<br>Final URL: {e(page["final_url"])}<br>HTTP: {e(page["http_status"])}; UTC timestamp: {page["captured_at"]}; evidence ID: {e(page["id"])}</p>'
                    f'<p>Observed page title: {e(page["title"])}<br>{e(page["error"])}</p>')
                details = manifest_pages.get(page["id"], {})
                cards.append('<p>Text usability: ' + e(details.get("text_usability", "requires source review" if page["visible_text"] else "unavailable"))
                    + '; screenshot usability: ' + e(details.get("screenshot_usability", "requires visual review" if page["screenshot_path"] else "unavailable"))
                    + '. These assessments are separate from capture status. Missing resources can be caused by capture policy and limits; do not attribute them to website defects.</p>')
                if details.get("interactions"):
                    cards.append('<p>Screenshot phase: ' + e(details.get("screenshot_phase", "original")) + '</p><details><summary>Recorded overlay decision / interaction</summary><pre>'
                        + e(json.dumps(details["interactions"], indent=2)) + '</pre></details>')
                if details.get("original_screenshot_path"):
                    cards.append('<details><summary>Original view before any interaction</summary>' + image_markup(
                        details["original_screenshot_path"], details["original_screenshot_sha256"], "Original pre-interaction " + page["viewport"] + " screenshot", latest["id"]) + '</details>')
                if page["screenshot_path"]:
                    cards.append(image_markup(page["screenshot_path"], page["screenshot_sha256"], page["viewport"] + " screenshot of observed public page", latest["id"]))
                cards.append(f'<details><summary>Observed visible text (untrusted source data)</summary><pre>{e(page["visible_text"])}</pre></details></section>')
            network = json.loads(latest["network_json"])
            decisions = network.get("renderer", {}).get("denied", [])
            if decisions:
                cards.append('<p>Request decisions (kind is recorded by new captures):</p><ul>' + ''.join(
                    '<li>' + e(d.get("kind", "historical decision: inspect rule")) + ': ' + e(d["reason"]) + ' — ' + e(d.get("viewport", "viewport unrecorded")) + ' — ' + e(d["url"]) + '</li>'
                    for d in decisions) + '</ul>')
            cards.append('<details><summary>Network decisions</summary><pre>' + e(json.dumps(network, indent=2)) + '</pre></details></article>')
    document = '''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>Public website evidence</title><style>body{font:16px/1.55 system-ui;background:#f3f2ee;color:#17241e;max-width:1120px;margin:auto;padding:24px}article{background:white;border:1px solid #ccd4c9;border-radius:12px;padding:24px;margin:24px 0;overflow-wrap:anywhere}img{display:block;max-width:100%;height:auto;border:1px solid #ddd}pre{white-space:pre-wrap;overflow-wrap:anywhere}section{margin:24px 0}h1{line-height:1.15}</style></head><body><h1>Public website evidence</h1>
<p>Private report. Sending disabled. These are observations of public pages, not verified internal business processes. No AI, proposed improvements, mockups or functioning recipient applications were generated.</p>
<p>No logins, form submissions, consent clicks or access-block workarounds. An ordinary promotion may be dismissed only using an unambiguous close button; its original view and interaction are preserved. Uncertain overlays remain for review. A cookie-wall flag is a conservative text heuristic requiring human review. Screenshots are bounded viewport images; content outside the captured pages/viewports has not been assessed. Saved screenshots require human visual inspection before use as design references.</p>'''
    document += "".join(cards) or "<p>No capture requests have been queued.</p>"
    document += "</body></html>"
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(document, encoding="utf-8")
    return str(path.resolve())


def verify_restart_fixture(renderer, directory=None):
    """Actual isolated browser + disposable DB recovery; no host or public requests."""
    from app.capture_runtime import FIXTURE_ROOT, fixture_broker
    from app.db import make_engine, migrate
    from app.importer import import_csv
    directory = Path(directory) if directory else ROOT / "data" / "capture-fixtures" / uid()
    directory.mkdir(parents=True, exist_ok=False)
    pilot = directory / "synthetic.csv"
    with pilot.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["company", "email", "website", "country", "notes"])
        writer.writeheader()
        writer.writerow({"company": "Synthetic restart fixture", "email": "controlled@fixtures.capture-selftest.net",
            "website": FIXTURE_ROOT, "country": "US", "notes": "Synthetic controlled fixture, not a real lead."})
    engine = make_engine("sqlite:///" + str((directory / "fixture.db").resolve()))
    try:
        migrate(engine)
        import_csv(engine, pilot)
        enqueue_captures(engine, pilot, limit=1, settings=CaptureSettings(max_pages=1))
        with engine.begin() as conn:
            conn.execute(jobs.update().where(jobs.c.stage == "website_capture").values(next_run_at=0))
        old = claim(engine, stage="website_capture", lease_seconds=5, now=100)
        recovered = claim(engine, stage="website_capture", lease_seconds=90, now=106)
        if not old or not recovered or old["id"] != recovered["id"] or old["lease_token"] == recovered["lease_token"]:
            raise RuntimeUnavailable("Browser recovery fixture could not reclaim its job.")
        with engine.connect() as conn:
            request = conn.execute(select(capture_requests).where(capture_requests.c.job_id == recovered["id"])).mappings().one()
        broker = fixture_broker("success")
        result = renderer.render(FIXTURE_ROOT, broker.settings, broker)
        if result["status"] != "success":
            raise RuntimeUnavailable("Restart fixture browser capture failed.")
        artifacts = directory / "artifacts"
        if publish_capture(engine, old, request, result, {}, artifacts, now=107) is not False:
            raise RuntimeUnavailable("Stale browser worker unexpectedly published.")
        capture_id = publish_capture(engine, recovered, request, result, {}, artifacts, now=107)
        with engine.connect() as conn:
            count = conn.execute(select(func.count()).select_from(evidence).where(evidence.c.capture_id == capture_id)).scalar_one()
        if not capture_id or count != 2:
            raise RuntimeUnavailable("Recovered worker did not publish both real fixture screenshots.")
        return "success"
    finally:
        engine.dispose()
