"""Focused policy, allocation and evidence tests; no public website requests."""
import asyncio
import base64
import importlib.util
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.capture import _valid_result, capture_report, enqueue_captures, publish_capture
from app.capture_net import Broker, CaptureBlocked, CaptureSettings, CaptureTimeout, Response, checked_url
from app.jobs import claim
from tests.test_capture import fake_result, request_for, pilot  # shared synthetic persistence fixtures

spec = importlib.util.spec_from_file_location("fidelity_worker", Path(__file__).resolve().parents[1] / "capture-runtime/worker.py")
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
ROOT = "https://business.com/"
FONT = ROOT + "wp-content/themes/Divi/core/admin/fonts/modules/all/modules.woff"
SCRIPT = ROOT + "wp-content/themes/Divi/core/admin/js/common.js"


def broker_for(response, **kwargs):
    def transport(url, *args):
        return Response(404, {"content-type": "text/plain"}, b"") if url.endswith("robots.txt") else response
    broker = Broker(ROOT, resolver=lambda *args: ["1.1.1.1"], transport=transport, **kwargs)
    # These tests exercise policy/accounting, not real rate timing.
    broker.next_allowed = {}
    return broker


@pytest.mark.parametrize("url,resource,mime,body", [
    (FONT, "font", "font/woff", b"wOFFcontrolled"),
    (FONT.replace(".woff", ".woff2"), "font", "font/woff2", b"wOF2controlled"),
    (FONT.replace(".woff", ".ttf"), "font", "application/octet-stream", b"\x00\x01\x00\x00controlled"),
    (SCRIPT + "?ver=4.27.9", "script", "text/javascript; charset=UTF-8", b"/* synthetic public bundle */"),
])
def test_only_reviewed_same_site_divi_resource_types_can_load(url, resource, mime, body):
    assert broker_for(Response(200, {"content-type": mime}, body)).fetch(url, resource=resource).body == body
    with pytest.raises(CaptureBlocked, match="interactive_path"):
        checked_url(url)  # An admin document is NEVER exempt, even at the exact path.


@pytest.mark.parametrize("url,resource", [
    (FONT, "script"), (SCRIPT, "font"), (ROOT + "admin/font.woff", "font"),
    (SCRIPT.replace("common.js", "delete.js"), "script"),
    (FONT + "?action=delete", "font"), (SCRIPT + "?ver=4&action=logout", "script"),
    (FONT.replace("admin", "%61dmin"), "font"),
    (FONT.replace("/fonts/", "/../fonts/"), "font"),
])
def test_admin_resource_exception_is_not_a_directory_or_extension_exemption(url, resource):
    broker = broker_for(Response(200, {"content-type": "text/javascript"}, b"no"))
    with pytest.raises(CaptureBlocked, match="interactive_path"):
        broker.fetch(url, resource=resource)
    assert not broker.events


@pytest.mark.parametrize("url,resource,mime,body", [
    (FONT, "font", "text/html", b"<html>admin login</html>"),
    (FONT, "font", "font/woff", b"not a font"),
    (SCRIPT, "script", "text/html", b"<html>admin login</html>"),
])
def test_reviewed_dependencies_reject_html_and_spoofed_fonts(url, resource, mime, body):
    with pytest.raises(CaptureBlocked, match="static_dependency_type_mismatch"):
        broker_for(Response(200, {"content-type": mime}, body)).fetch(url, resource=resource)


def test_static_dependency_redirects_and_dns_keep_existing_protections():
    broker = broker_for(Response(302, {"location": "/admin/"}, b""))
    with pytest.raises(CaptureBlocked, match="interactive_path"):
        broker.fetch(SCRIPT, resource="script")
    broker = broker_for(Response(302, {"location": FONT.replace("business.com", "other.com")}, b""))
    with pytest.raises(CaptureBlocked, match="static_dependency_redirect_mismatch"):
        broker.fetch(FONT, resource="font")
    broker = Broker(ROOT, resolver=lambda *args: ["127.0.0.1"], transport=lambda *args: pytest.fail("No private GET"))
    with pytest.raises(CaptureBlocked, match="non_public_address"):
        broker.fetch(FONT, resource="font")
    with pytest.raises(CaptureBlocked, match="cross_site_admin_dependency"):
        broker_for(Response(200, {"content-type": "font/woff"}, b"wOFFtest")).fetch(
            FONT.replace("business.com", "other.com"), resource="font")


def test_http_reservations_include_robots_without_borrowing(monkeypatch):
    import app.capture_net as net
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(net, "time", SimpleNamespace(monotonic=lambda: clock.now,
        sleep=lambda seconds: setattr(clock, "now", clock.now + seconds)))
    broker = broker_for(Response(200, {"content-type": "image/png"}, b"fixture"), settings=CaptureSettings(max_requests=8))
    for i in range(3):
        broker.fetch(ROOT + f"image-{i}.png", resource="image", viewport="desktop")
    assert broker.requests == 4 and broker.viewport_requests["desktop"] == 4  # robots included
    with pytest.raises(CaptureBlocked, match="viewport_http_request_limit"):
        broker.fetch(ROOT + "extra.png", resource="image", viewport="desktop")
    assert broker.requests == 4
    for i in range(4):
        broker.fetch(ROOT + f"mobile-{i}.png", resource="image", viewport="mobile")
    assert broker.requests == 8 and broker.viewport_requests == {"desktop": 4, "mobile": 4}
    with pytest.raises(CaptureBlocked, match="^request_limit$"):
        broker.fetch(ROOT + "excess.png", resource="image", viewport="mobile")
    clock.now = 181
    with pytest.raises(CaptureTimeout, match="capture_timeout"):
        broker.fetch(ROOT + "late.png", resource="image", viewport="mobile")


def test_failed_body_bytes_remain_charged_and_total_limit_is_distinct():
    def too_large(*args):
        error = CaptureBlocked("response_size_limit"); error.received_bytes = 6
        raise error
    broker = broker_for(Response(200, {"content-type": "image/png"}, b"sixsix"),
                        settings=CaptureSettings(max_response_bytes=10, max_total_bytes=12))
    broker.fetch(ROOT + "first.png", resource="image")
    broker.next_allowed.clear(); broker.transport = too_large
    with pytest.raises(CaptureBlocked, match="^total_byte_limit$"):
        broker.fetch(ROOT + "oversized.png", resource="image")
    assert broker.bytes == 12  # no sentinel byte may exceed the hard allowance
    with pytest.raises(CaptureBlocked, match="^total_byte_limit$"):
        broker.fetch(ROOT + "no-more-network.png", resource="image")


def test_failed_get_consumes_its_viewport_reservation_only():
    broker = broker_for(Response(200, {"content-type": "image/png"}, b"fixture"), settings=CaptureSettings(max_requests=4))
    original = broker.transport
    def fail(url, *args):
        if url.endswith("timeout.png"):
            raise CaptureTimeout("controlled_timeout")
        return original(url, *args)
    broker.transport = fail
    with pytest.raises(CaptureTimeout, match="controlled_timeout"):
        broker.fetch(ROOT + "timeout.png", resource="image", viewport="desktop")
    assert broker.viewport_requests == {"desktop": 2, "mobile": 0}
    with pytest.raises(CaptureBlocked, match="viewport_http_request_limit"):
        broker.fetch(ROOT + "extra.png", resource="image", viewport="desktop")
    broker.next_allowed.clear()
    broker.fetch(ROOT + "mobile.png", resource="image", viewport="mobile")
    assert broker.viewport_requests == {"desktop": 2, "mobile": 1}


def overlay():
    return {"index": 0, "id": "promotion", "content": "Special offer / oven-promo.png", "content_truncated": False,
            "too_many": False, "overlay": True, "area": .8, "has_form": False,
            "controls": [{"button_index": 0, "label": "Close", "visible": True, "disabled": False,
                          "in_form": False, "tag": "BUTTON", "type": "button", "href": False, "close_class": True}]}


def test_promotion_is_selected_only_with_one_unambiguous_close_button():
    assert worker.overlay_decision([overlay()])["decision"] == "dismiss"
    assert worker.overlay_decision([])["decision"] == "none"
    assert worker.overlay_decision([overlay(), overlay()])["decision"] == "review"


@pytest.mark.parametrize("change", [
    {"content": "Special offer; accept marketing consent"}, {"content": "Special offer; cookie privacy"},
    {"content": "Special offer; login required"}, {"content": "Special offer CAPTCHA"},
    {"content": "Special offer subscribe to newsletter"}, {"content": "Unidentified notice"},
    {"has_form": True}, {"content_truncated": True}, {"too_many": True}, {"overlay": False},
])
def test_consent_access_forms_and_unknown_overlays_are_never_clicked(change):
    data = overlay(); data.update(change)
    assert worker.overlay_decision([data])["decision"] == "review"


@pytest.mark.parametrize("change", [{"label": "Accept"}, {"label": "No thanks"}, {"tag": "A"},
    {"href": True}, {"in_form": True}, {"type": "submit"}, {"visible": False}, {"disabled": True}])
def test_ambiguous_or_unsafe_close_controls_are_never_selected(change):
    data = overlay(); data["controls"][0].update(change)
    assert worker.overlay_decision([data])["decision"] == "review"


def test_success_cannot_hide_partial_resources_or_uncertain_interaction():
    result = fake_result(ROOT)
    result["pages"][0]["limitations"] = ["response_too_large"]
    with pytest.raises(ValueError, match="Incomplete evidence"):
        _valid_result(result, ROOT, CaptureSettings())
    result = fake_result(ROOT)
    result["pages"][0]["interactions"] = [{"decision": "dismiss", "outcome": "dismissed"}]
    with pytest.raises(ValueError, match="original screenshot"):
        _valid_result(result, ROOT, CaptureSettings())


def test_interaction_and_original_artifacts_are_immutable_and_reported(db, pilot, tmp_path, monkeypatch):
    import app.capture as capture
    monkeypatch.setattr(capture, "ROOT", tmp_path)
    enqueue_captures(db, pilot)
    job = claim(db, stage="website_capture"); request = request_for(db, job)
    result = fake_result(request["website_url"], "blocked")
    for page in result["pages"]:
        page.update(original_screenshot=page["screenshot"], original_visible_text="Original fixture text",
            interactions=[{"decision": "dismiss", "outcome": "dismissed", "label": "Close"}],
            screenshot_phase="after_promotion_dismissal", screenshot_usability="requires_visual_review",
            text_usability="source_observations_require_review", limitations=["interactive_or_unsupported_request"])
    artifacts = tmp_path / "output/captures"
    capture_id = publish_capture(db, job, request, result, {}, artifacts)
    manifest_path = artifacts / capture_id / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    assert manifest["status"] == "blocked"
    for page in manifest["evidence"]:
        assert (artifacts.parent.parent / page["original_visible_text_path"]).read_text() == "Original fixture text"
        assert (artifacts.parent.parent / page["original_screenshot_path"]).read_bytes().startswith(b"\x89PNG")
        assert page["interactions"][0]["outcome"] == "dismissed"
    report = Path(capture_report(db, tmp_path / "report.html")).read_text(encoding="utf-8")
    assert "Original view before any interaction" in report and "after_promotion_dismissal" in report
    assert "requires_visual_review" in report and "source_observations_require_review" in report
    assert "Capture status: <strong>blocked</strong>" in report


@pytest.mark.parametrize("mode,expected", [("promotion", "success"), ("consent", "cookie_wall"),
                                         ("changed", "blocked"), ("post_timeout", "timeout"), ("extra_pages", "success"),
                                         ("close_navigation", "error")])
def test_render_preserves_original_before_click_and_handles_uncertainty(monkeypatch, mode, expected):
    """Pipeline double tests ordering/failure retention, never visual fidelity."""
    actions = []
    pages = []
    visits = []

    class Page:
        def __init__(self, viewport):
            self.url = ROOT; self.closed = False; self.probes = 0; pages.append(self); self.viewport = viewport
        def on(self, *args): pass
        async def goto(self, url, **kwargs): self.url = url; visits.append((self.viewport, url)); return SimpleNamespace(status=200)
        async def title(self): return "Synthetic pipeline test"
        async def evaluate(self, expression):
            if expression == worker.OVERLAY_PROBE:
                self.probes += 1
                if self.closed: return []
                data = overlay()
                if mode == "consent": data["content"] = "Accept all cookies; consent required"
                if mode == "changed" and self.probes > 1: data["id"] = "changed-overlay"
                return [data]
            if mode == "post_timeout" and self.closed: raise TimeoutError("controlled_post_interaction_timeout")
        async def screenshot(self, **kwargs):
            actions.append("after_png" if self.closed else "original_png")
            return b"synthetic-after" if self.closed else b"synthetic-before"
        def locator(self, selector):
            page = self
            class Locator:
                def nth(self, index): return self
                def locator(self, selector): return self
                async def inner_text(self, **kwargs):
                    return "Precision machining" if page.closed else ("Consent required" if mode == "consent" else "Special offer")
                async def click(self, **kwargs):
                    assert actions[-1] == "original_png"  # preservation precedes any interaction
                    actions.append("click"); page.closed = True
                    if mode == "close_navigation": page.url = "chrome-error://chromewebdata/"
                async def wait_for(self, **kwargs): assert page.closed
                async def evaluate_all(self, *args): return [ROOT + "about"] if mode == "extra_pages" else []
            return Locator()

    class Context:
        def __init__(self, viewport): self.viewport = viewport
        async def route(self, *args): pass
        async def route_web_socket(self, *args): pass
        async def add_init_script(self, script): assert "requestSubmit" in script
        async def new_page(self): return Page(self.viewport)
        def on(self, *args): pass
        async def close(self): pass
    class Browser:
        async def new_context(self, **kwargs): return Context("mobile" if kwargs["is_mobile"] else "desktop")
        async def close(self): pass
    class Playwright:
        async def __aenter__(self): return SimpleNamespace(chromium=self)
        async def __aexit__(self, *args): pass
        async def launch(self, **kwargs): return Browser()
    module = types.ModuleType("playwright.async_api")
    module.async_playwright = Playwright
    module.TimeoutError = type("BrowserTimeout", (TimeoutError,), {})
    monkeypatch.setitem(sys.modules, "playwright.async_api", module)
    monkeypatch.setattr(worker, "isolated", lambda: None)
    monkeypatch.setattr(worker, "send", lambda *args: None)
    result = asyncio.run(worker.render({"url": ROOT, "settings": CaptureSettings(max_pages=2 if mode == "extra_pages" else 1).dictionary()}))
    assert result["status"] == expected and len(result["pages"]) == (4 if mode == "extra_pages" else 2)
    if mode == "extra_pages":
        assert visits == [("desktop", ROOT), ("mobile", ROOT), ("desktop", ROOT + "about"), ("mobile", ROOT + "about")]
    for page in result["pages"]:
        assert base64.b64decode(page["original_screenshot"]) == b"synthetic-before"
        interaction = page["interactions"][0]
        if mode in {"promotion", "extra_pages"}:
            assert interaction["outcome"] == "dismissed" and page["screenshot_phase"] == "after_promotion_dismissal"
            assert base64.b64decode(page["screenshot"]) == b"synthetic-after"
        elif mode in {"consent", "changed"}:
            assert interaction["decision"] == "review" and "outcome" not in interaction
            assert page["screenshot"] == page["original_screenshot"]
        elif mode == "close_navigation":
            assert interaction["outcome"] == "failed_requires_review" and page["screenshot_phase"] == "original"
            assert page["final_url"] == ROOT and page["observed_page_url"] == "chrome-error://chromewebdata/"
            assert page["screenshot"] == page["original_screenshot"]
        else:
            assert interaction["outcome"] == "dismissed" and page["screenshot_phase"] == "original"
            assert page["status"] == "timeout" and page["screenshot"] == page["original_screenshot"]

