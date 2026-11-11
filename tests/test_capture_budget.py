"""Replay serial broker service using a virtual clock; no sites or sleeps."""
import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.capture_net as net


spec = importlib.util.spec_from_file_location("budget_worker", Path(__file__).resolve().parents[1] / "capture-runtime" / "worker.py")
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
ROOT = "https://fixtures.capture-selftest.net/"


class Clock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.mark.parametrize("navigation_ms,expected", [(20000, "timeout"), (75000, "complete")])
def test_serial_parser_and_asset_service_use_one_sufficient_page_budget(monkeypatch, navigation_ms, expected):
    clock = Clock()
    # Replace this module's clock reference, never asyncio's global time module.
    monkeypatch.setattr(net, "time", SimpleNamespace(monotonic=clock, sleep=clock.advance))

    def resolver(*args):
        clock.advance(.003)
        return ["1.1.1.1"]

    def transport(url, *args):
        clock.advance(.75)  # observed normal HTTP service, below individual cap
        return net.Response(200, {"content-type": "text/html" if url == ROOT else "text/plain"},
                            b"User-agent: *\nDisallow:\n" if url.endswith("robots.txt") else b"controlled")

    settings = (net.CaptureSettings(max_pages=1, page_timeout_ms=navigation_ms) if expected == "timeout"
                else net.CaptureSettings(max_pages=1))
    broker = net.Broker(ROOT, settings, resolver=resolver, transport=transport)
    deadline = worker.PageDeadline(settings.dictionary(), 0, clock)
    idle = asyncio.Event()
    idle.set()
    lifecycle = []

    class Page:
        url = ROOT

        async def goto(self, url, **kwargs):
            started = clock()
            # Observed page has 58 RPC calls: document, parser dependencies,
            # then fonts/images. DOMContentLoaded waits for the serial scripts.
            for n in range(38):
                broker.fetch(ROOT if n == 0 else ROOT + f"parser-{n}.js", resource="document" if n == 0 else "script")
                if (clock() - started) * 1000 >= kwargs["timeout"]:
                    raise worker.NavigationTimeout("serial_parser_queue_exceeded_navigation_budget")
            return SimpleNamespace(status=200)

        async def evaluate(self, expression):
            assert "document.fonts.ready" in expression and "Promise.race" not in expression
            for n in range(20):
                broker.fetch(ROOT + f"asset-{n}.png", resource="image")

    async def scenario():
        page = Page()
        response = await deadline.run(lambda: worker.navigate_document(page, ROOT, deadline.remaining_ms(), {}, lifecycle))
        assert response.status == 200 and clock() > 20
        remaining_after_navigation = deadline.remaining_ms()
        await deadline.run(lambda: worker.wait_for_assets(page, SimpleNamespace(idle=idle)))
        assert 0 < deadline.remaining_ms() < remaining_after_navigation - 19000

    if expected == "timeout":
        with pytest.raises(worker.NavigationTimeout, match="serial_parser_queue"):
            asyncio.run(scenario())
        assert not any(e["event"] == "domcontentloaded" for e in lifecycle)
    else:
        asyncio.run(scenario())
        assert any(e["event"] == "domcontentloaded" for e in lifecycle)
        assert 58 < clock() < 60 and broker.requests == 59  # includes robots
        assert not broker.blocked and all(e["http_status"] == 200 for e in broker.events)
        assert sum(e["timings_ms"]["crawl_delay_ms"] for e in broker.events) > 14000


def test_page_budget_clips_to_capture_deadline_and_does_not_reset_between_stages():
    clock = Clock()
    clock.now = 170
    budget = worker.PageDeadline(net.CaptureSettings().dictionary(), 0, clock)
    assert budget.remaining_ms() == 10000
    clock.advance(6)
    assert budget.remaining_ms() == 4000
    assert budget.remaining_ms(3000) == 3000
    clock.advance(4)
    with pytest.raises(worker.NavigationTimeout, match="page_budget_exhausted"):
        budget.remaining_ms()


def test_stuck_asset_readiness_is_cancelled_at_finite_page_deadline():
    cancelled = []

    class StuckPage:
        async def evaluate(self, expression):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(True)

    async def scenario():
        settings = net.CaptureSettings(page_timeout_ms=100).dictionary()
        budget = worker.PageDeadline(settings, worker.time.monotonic())
        with pytest.raises(TimeoutError):
            await budget.run(lambda: worker.wait_for_assets(StuckPage(), SimpleNamespace(idle=asyncio.Event())))

    asyncio.run(scenario())
    assert cancelled == [True]


def test_page_budget_cannot_exceed_reviewed_cap():
    with pytest.raises(ValueError):
        net.CaptureSettings(page_timeout_ms=75001)
