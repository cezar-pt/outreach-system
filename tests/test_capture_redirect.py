"""Host-side redirect regressions. Browser assertions remain mandatory separately."""
import asyncio
import base64
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.capture_net import Broker, CaptureBlocked, Response
from app.capture_runtime import result_details


spec = importlib.util.spec_from_file_location("capture_worker", Path(__file__).resolve().parents[1] / "capture-runtime" / "worker.py")
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
ROOT = "https://fixtures.capture-selftest.net/"


class Route:
    def __init__(self, url, resource):
        self.request = SimpleNamespace(url=url, resource_type=resource)
        self.aborted = False
        self.fulfilled = None

    async def abort(self):
        self.aborted = True

    async def fulfill(self, **response):
        assert response["status"] not in worker.REDIRECT_STATUSES, "Chromium must never follow an unbrokered redirect"
        self.fulfilled = response


def controlled_exchange(transport, resource="document", resolver=None):
    def serve(url, *args):
        if url.endswith("/robots.txt"):
            return Response(404, {"content-type": "text/plain"}, b"")
        return transport(url)
    broker = Broker(ROOT, resolver=resolver or (lambda *args: ["1.1.1.1"]), transport=serve)

    async def exchange(url):
        broker.next_allowed.clear()
        try:
            response = broker.fetch(url, resource=resource)
            return {"status": response.status, "headers": response.headers,
                    "body": base64.b64encode(response.body).decode()}
        except CaptureBlocked as exc:
            return {"blocked": str(exc)}
    return broker, exchange


class Page:
    """Model navigation commits, including a pending Chromium error navigation."""
    def __init__(self, exchange, redirects, denied):
        self.exchange, self.redirects, self.denied = exchange, redirects, denied
        self.calls = []
        self.routes = []
        self.events = []
        self.error_page_pending = False
        self.url = "about:blank"

    async def goto(self, url, **kwargs):
        self.calls.append((url, kwargs["timeout"]))
        self.events.append(("goto", url))
        assert kwargs["wait_until"] == "domcontentloaded"
        if self.error_page_pending:
            raise RuntimeError('navigation interrupted by chrome-error://chromewebdata/')
        route = Route(url, "document")
        self.routes.append(route)
        await worker.fulfill_brokered(route, self.exchange, self.redirects, self.denied)
        if route.aborted:
            # A failed goto can return before the error page's later commit.
            self.error_page_pending = True
            raise RuntimeError("net::ERR_FAILED (controlled navigation abort)")
        self.url = url
        self.events.append(("commit", url))
        # Deliver lifecycle completion asynchronously, with no clock or sleep.
        loaded = asyncio.Event()
        asyncio.get_running_loop().call_soon(loaded.set)
        await loaded.wait()
        self.events.append(("domcontentloaded", url))
        return route.fulfilled


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_documents_reenter_broker_at_each_redirect_and_keep_final_url(status):
    def transport(url):
        if url == ROOT:
            return Response(status, {"location": "/welcome"}, b"")
        return Response(200, {"content-type": "text/html"}, b"Business fixture")
    broker, exchange = controlled_exchange(transport)
    redirects, denied = {}, []
    page = Page(exchange, redirects, denied)
    result = asyncio.run(worker.navigate_document(page, ROOT, 1000, redirects))
    assert page.url == ROOT + "welcome"
    assert [url for url, _ in page.calls] == [ROOT, ROOT + "welcome"]
    assert page.calls[1][1] <= page.calls[0][1]  # One navigation deadline across hops.
    assert [event["url"] for event in broker.events if not event["url"].endswith("robots.txt")] == [ROOT, ROOT + "welcome"]
    assert result["status"] == 200 and result["body"] == b"Business fixture"
    assert not page.error_page_pending and all(not route.aborted for route in page.routes)
    assert page.routes[0].fulfilled["body"] == worker.HANDOFF_BODY
    assert page.events.index(("domcontentloaded", ROOT)) < page.events.index(("goto", ROOT + "welcome"))
    assert not denied


def test_navigation_preserves_unrelated_browser_error():
    class BrokenPage:
        async def goto(self, *args, **kwargs):
            raise RuntimeError("original browser diagnostic")
    with pytest.raises(RuntimeError, match="original browser diagnostic"):
        asyncio.run(worker.navigate_document(BrokenPage(), ROOT, 1000, {}))


def test_failed_handoff_does_not_start_destination_while_error_page_is_pending():
    redirects, calls, lifecycle = {}, [], []
    class FailedHandoff:
        async def goto(self, url, **kwargs):
            calls.append(url)
            redirects[url] = ROOT + "welcome"
            raise RuntimeError("net::ERR_FAILED; Chromium error-page commit pending")
    with pytest.raises(RuntimeError, match="error-page commit pending"):
        asyncio.run(worker.navigate_document(FailedHandoff(), ROOT, 1000, redirects, lifecycle))
    assert calls == [ROOT]
    assert [event["event"] for event in lifecycle] == ["goto_started"]


def test_handoff_is_inert_and_does_not_forward_redirect_body_or_headers():
    async def exchange(url):
        return {"status": 302, "headers": {"location": ROOT + "welcome", "refresh": "0;url=http://127.0.0.1/"},
                "body": base64.b64encode(b'<script>location="http://127.0.0.1/"</script>').decode()}
    route, redirects, denied = Route(ROOT, "document"), {}, []
    asyncio.run(worker.fulfill_brokered(route, exchange, redirects, denied))
    assert not route.aborted and not denied
    assert route.fulfilled["status"] == 200
    assert route.fulfilled["headers"] == worker.HANDOFF_HEADERS
    assert route.fulfilled["body"] == worker.HANDOFF_BODY
    assert b"script" not in route.fulfilled["body"]
    assert "default-src 'none'" in route.fulfilled["headers"]["content-security-policy"]
    assert redirects == {ROOT: ROOT + "welcome"}


def test_multiple_handoffs_finish_before_destination_and_preserve_final_response():
    def transport(url):
        if url == ROOT:
            return Response(302, {"location": "/middle"}, b"")
        if url == ROOT + "middle":
            return Response(307, {"location": "/public/welcome/"}, b"")
        return Response(200, {"content-type": "text/html"}, b"Final business text")
    broker, exchange = controlled_exchange(transport)
    redirects, denied, lifecycle = {}, [], []
    page = Page(exchange, redirects, denied)
    result = asyncio.run(worker.navigate_document(page, ROOT, 2000, redirects, lifecycle))
    assert result["body"] == b"Final business text"
    assert page.url == ROOT + "public/welcome/"
    assert not denied and not redirects and not page.error_page_pending
    assert [event["event"] for event in lifecycle] == [
        "goto_started", "domcontentloaded", "redirect_handoff_complete",
        "goto_started", "domcontentloaded", "redirect_handoff_complete",
        "goto_started", "domcontentloaded"]
    assert all(not route.aborted for route in page.routes)
    assert [event["http_status"] for event in broker.events] == [404, 302, 307, 200]


def test_document_redirect_loop_is_bounded():
    broker, exchange = controlled_exchange(lambda url: Response(302, {"location": "/"}, b""))
    redirects, denied = {}, []
    page = Page(exchange, redirects, denied)
    with pytest.raises(worker.RedirectLimit, match="redirect_limit"):
        asyncio.run(worker.navigate_document(page, ROOT, 10000, redirects))
    assert len(page.calls) == 6
    assert broker.requests <= broker.settings.max_requests


@pytest.mark.parametrize("location", ["http://127.0.0.1/private", "https://other.capture-selftest.net/", "/private"])
def test_document_private_or_cross_site_redirect_never_navigated(location):
    # Same-site /private checks rebinding after the initial robots/document DNS.
    answers = iter([["1.1.1.1"], ["1.1.1.1"], ["127.0.0.1"]])
    def resolver(*args):
        return next(answers)
    broker, exchange = controlled_exchange(lambda url: Response(302, {"location": location}, b""), resolver=resolver)
    redirects, denied = {}, []
    page = Page(exchange, redirects, denied)
    with pytest.raises(RuntimeError):
        asyncio.run(worker.navigate_document(page, ROOT, 1000, redirects))
    assert [url for url, _ in page.calls] == [ROOT]
    assert denied and not redirects
    assert broker.events[-1]["http_status"] == 302
    assert all(event["url"] in {ROOT, ROOT + "robots.txt"} for event in broker.events)


@pytest.mark.parametrize("unsafe", [False, True])
def test_resource_redirect_hops_remain_brokered(unsafe):
    def transport(url):
        if url.endswith("/logo.png"):
            return Response(302, {"location": "http://127.0.0.1/private" if unsafe else "/actual.png"}, b"")
        return Response(200, {"content-type": "image/png"}, b"controlled image bytes")
    broker, exchange = controlled_exchange(transport, resource="image")
    route, denied = Route(ROOT + "logo.png", "image"), []
    asyncio.run(worker.fulfill_brokered(route, exchange, {}, denied))
    if unsafe:
        assert route.aborted and denied and route.fulfilled is None
        assert not any(event["url"].endswith("/actual.png") for event in broker.events)
    else:
        assert route.fulfilled["body"] == b"controlled image bytes" and not denied
        assert broker.events[-1]["url"] == ROOT + "actual.png"


def test_redirect_without_location_fails_closed():
    broker, exchange = controlled_exchange(lambda url: Response(302, {}, b""))
    route, denied = Route(ROOT, "document"), []
    asyncio.run(worker.fulfill_brokered(route, exchange, {}, denied))
    assert route.aborted and denied[-1]["reason"] == "redirect_without_location"
    assert broker.blocked[-1]["reason"] == "redirect_without_location"


def test_resource_redirect_loop_is_bounded():
    broker, exchange = controlled_exchange(lambda url: Response(302, {"location": "/loop.png"}, b""), resource="image")
    route, denied = Route(ROOT + "loop.png", "image"), []
    asyncio.run(worker.fulfill_brokered(route, exchange, {}, denied))
    assert route.aborted and denied[-1]["reason"] == "redirect_limit"
    assert broker.requests == 7  # robots plus exactly six redirect responses


def test_redirect_rebinding_after_destination_validation_is_blocked():
    answers = iter([["1.1.1.1"], ["1.1.1.1"], ["1.1.1.1"], ["127.0.0.1"]])
    broker, exchange = controlled_exchange(lambda url: Response(302, {"location": "/welcome"}, b""),
        resolver=lambda *args: next(answers))
    redirects, denied = {}, []
    page = Page(exchange, redirects, denied)
    with pytest.raises(RuntimeError):
        asyncio.run(worker.navigate_document(page, ROOT, 1000, redirects))
    assert [url for url, _ in page.calls] == [ROOT, ROOT + "welcome"]
    assert denied[-1]["reason"] == "non_public_address"
    assert all(event["url"] != ROOT + "welcome" for event in broker.events)


def test_document_redirects_share_a_wall_clock_deadline(monkeypatch):
    ticks = iter([0, 0, 2])
    monkeypatch.setattr(worker.time, "monotonic", lambda: next(ticks))
    redirects = {}
    class RedirectingPage:
        async def goto(self, url, **kwargs):
            redirects[url] = ROOT + "welcome"
            return {"status": 200}
    # Run coroutine directly: asyncio itself also uses time.monotonic, so a
    # normal event loop would consume this deterministic deadline clock.
    coroutine = worker.navigate_document(RedirectingPage(), ROOT, 1000, redirects)
    with pytest.raises(worker.NavigationTimeout):
        coroutine.send(None)


def test_diagnostic_summary_retains_errors_without_png_or_page_text():
    result = {"status": "error", "error": "failure", "pages": [{"error": "net::ERR_NAME_NOT_RESOLVED",
        "screenshot": "large base64 payload", "visible_text": "private page text"}]}
    detail = result_details(result)
    assert detail["pages"][0]["error"] == "net::ERR_NAME_NOT_RESOLVED"
    assert "screenshot" not in detail["pages"][0] and "visible_text" not in detail["pages"][0]
