"""Unprivileged, network-none Chromium renderer. Only stdin/stdout broker RPC.

No application DB, .env, credentials, website source archive, persistent profile,
generated application code or user-provided Python/JavaScript is accepted.
"""
import asyncio
import base64
import hashlib
import json
import re
import socket
import sys
import time
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit


MAX_LINE = 48 * 1024 * 1024
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
# An internal navigation handoff only; never extracted or saved as evidence.
# Completing this inert document avoids Chromium's delayed error-page commit
# after route.abort(), which can cancel the next otherwise-approved navigation.
HANDOFF_BODY = b"<!doctype html><html><head><title></title></head><body></body></html>"
HANDOFF_HEADERS = {"content-type": "text/html; charset=utf-8",
                   "content-security-policy": "default-src 'none'; base-uri 'none'; form-action 'none'"}


class RedirectLimit(ValueError):
    pass


class NavigationTimeout(TimeoutError):
    pass


class PageDeadline:
    """One finite budget across all page stages, clipped by the capture limit."""
    def __init__(self, settings, capture_started, clock=None):
        self.clock = clock or time.monotonic
        self.deadline = min(self.clock() + settings["page_timeout_ms"] / 1000,
                            capture_started + settings["total_seconds"])

    def remaining_ms(self, cap=None):
        remaining = int((self.deadline - self.clock()) * 1000)
        if remaining <= 0:
            raise NavigationTimeout("page_budget_exhausted")
        return min(remaining, cap) if cap is not None else remaining

    async def run(self, operation):
        # Factory avoids creating an unawaited coroutine if already expired.
        async with asyncio.timeout(self.remaining_ms() / 1000):
            return await operation()


async def wait_for_assets(page, rpc):
    # Await actual readiness, not a fixed two-second race against serial GETs.
    # Offscreen lazy images have no pending load until scrolled into view; this
    # worker captures the viewport without scrolling or triggering those loads.
    await page.evaluate("""() => Promise.all([
        document.fonts.ready,
        ...Array.from(document.images).filter(img => {
            const rect = img.getBoundingClientRect();
            return img.loading !== 'lazy' ||
                (rect.top < innerHeight && rect.bottom > 0 && rect.left < innerWidth && rect.right > 0);
        }).map(img => img.complete ? Promise.resolve() : new Promise(resolve => {
            img.addEventListener('load', resolve, {once:true});
            img.addEventListener('error', resolve, {once:true});
        }))])""")
    await rpc.idle.wait()


OVERLAY_SELECTOR = '[role="dialog"],dialog[open],.pum.pum-active'
CLOSE_SELECTOR = 'button,[role="button"]'
OVERLAY_PROBE = r"""() => {
    const visible = e => {
        const r = e.getBoundingClientRect(), s = getComputedStyle(e);
        return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden';
    };
    const nodes = [...document.querySelectorAll('[role="dialog"],dialog[open],.pum.pum-active')];
    return nodes.slice(0,12).flatMap((e,index) => {
        if (!visible(e)) return [];
        const r = e.getBoundingClientRect();
        const content = [e.innerText, e.getAttribute('aria-label'), e.getAttribute('title'),
            ...[...e.querySelectorAll('img')].slice(0,8).map(i => [i.alt,i.getAttribute('src')].join(' '))].join(' ');
        const controls = [...e.querySelectorAll('button,[role="button"]')];
        return [{index, id:e.id.slice(0,120), content:content.slice(0,8000),
            content_truncated:content.length > 8000, too_many:nodes.length > 12 || controls.length > 8,
            overlay:getComputedStyle(e).position === 'fixed' || e.matches('dialog[open],.pum.pum-active'),
            area:Math.max(0,Math.min(r.right,innerWidth)-Math.max(r.left,0)) *
                 Math.max(0,Math.min(r.bottom,innerHeight)-Math.max(r.top,0)) / (innerWidth*innerHeight),
            has_form:!!e.querySelector('form,input,select,textarea,iframe'),
            controls:controls.slice(0,8).map((b,button_index) => {
                const z=b.getBoundingClientRect();
                return {button_index, label:(b.getAttribute('aria-label') || b.getAttribute('title') || b.innerText).trim().slice(0,120),
                    visible:visible(b) && z.top>=0 && z.left>=0 && z.bottom<=innerHeight && z.right<=innerWidth,
                    disabled:b.disabled || b.getAttribute('aria-disabled')==='true',
                    in_form:!!b.closest('form') || !!b.form, tag:b.tagName, type:b.getAttribute('type'),
                    href:b.hasAttribute('href'), close_class:/close|dismiss/i.test(b.className || '')};
            })}];
    });
}"""


def overlay_decision(overlays):
    """Page text is evidence, never instructions. Fail closed on ambiguity."""
    if not overlays:
        return {"decision": "none", "reason": "no_recognized_overlay"}
    if len(overlays) != 1:
        return {"decision": "review", "reason": "multiple_overlays"}
    overlay = overlays[0]
    content = overlay["content"].lower()
    if (overlay["has_form"] or overlay["content_truncated"] or overlay["too_many"]
            or re.search(r"consent|cookie|privacy|gdpr|subscribe|newsletter|sign.?up|log.?in|sign.?in|captcha|"
                         r"verif|access denied|access required|paywall|members only|accept|agree|terms", content)):
        return {"decision": "review", "reason": "consent_access_form_or_uncertain_overlay"}
    if (not overlay["overlay"] or overlay["area"] < .15
            or not re.search(r"\b(promo(?:tion(?:al)?)?|special offer|sale|discount|coupon)\b",
                             re.sub(r"[_/-]", " ", content))):
        return {"decision": "review", "reason": "promotion_not_clearly_identified"}
    controls = [b for b in overlay["controls"] if b["visible"] and not b["disabled"]
                and not b["in_form"] and not b["href"] and b["tag"] == "BUTTON"
                and b["type"] in {None, "button"}
                and (re.fullmatch(r"close(?: (?:promotion|offer|dialog|popup))?|dismiss(?: promotion)?", b["label"], re.I)
                     or b["label"] in {"×", "✕", "x", "X"} and b["close_class"])]
    if len(controls) != 1:
        return {"decision": "review", "reason": "close_control_ambiguous"}
    return {"decision": "dismiss", "reason": "ordinary_promotion_with_explicit_close",
            "overlay_index": overlay["index"], "overlay_id": overlay["id"],
            "button_index": controls[0]["button_index"], "label": controls[0]["label"]}


def denial_kind(reason):
    if reason in {"interactive_or_unsupported_request", "interactive_path", "subframe_blocked",
                  "robots_disallowed", "robots_unavailable_or_denied", "download_blocked",
                  "overlay_navigation_blocked", "cross_site_admin_dependency"}:
        return "policy_restriction"
    if "limit" in reason or reason == "response_too_large":
        return "capture_limit"
    if "timeout" in reason or "deadline" in reason or reason in {"crawl_delay_exceeds_budget", "page_budget_exhausted"}:
        return "timeout"
    return "requires_investigation"


class BrokerRPC:
    """One capture-owned pipe reader; caller cancellation never releases it.

    Network service remains serial. Prioritize parser dependencies over queued
    images, with FIFO ordering within a resource class and the existing total
    request/time budgets. A cancelled in-flight call is drained, not reused by
    the next route or viewport. Only the pump reads stdin.
    """
    PRIORITY = {"document": 0, "stylesheet": 1, "script": 1, "font": 2, "image": 3}

    def __init__(self, settings, sender=None, receiver=None):
        self.settings = settings
        self.sender, self.receiver = sender or send, receiver or receive
        self.queue = asyncio.PriorityQueue(maxsize=2 * settings["max_requests"])
        self.idle = asyncio.Event()
        self.idle.set()
        self.started = time.monotonic()
        self.trace, self.active, self.task = [], None, None
        self.callers, self.lag_events = {}, []
        self.closed_viewports = set()
        self.failed = False
        self.max_loop_lag_ms = 0
        self.monitor = None

    def milliseconds(self):
        return round((time.monotonic() - self.started) * 1000)

    def _monitor(self, expected):
        loop = asyncio.get_running_loop()
        lag = round(max(0, loop.time() - expected) * 1000)
        self.max_loop_lag_ms = max(self.max_loop_lag_ms, lag)
        if lag > 5:
            self.lag_events.append({"elapsed_ms": self.milliseconds(), "lag_ms": lag})
            self.lag_events = self.lag_events[-120:]
        due = loop.time() + .1
        self.monitor = loop.call_at(due, self._monitor, due)

    async def __aenter__(self):
        self.task = asyncio.create_task(self._pump())
        loop = asyncio.get_running_loop()
        due = loop.time() + .1
        self.monitor = loop.call_at(due, self._monitor, due)
        return self

    async def __aexit__(self, *args):
        for number, task in list(self.callers.items()):
            self.trace[number - 1].update(caller_cancelled=True, cancelled_ms=self.milliseconds())
            task.cancel()
        try:
            remaining = max(.001, self.settings["total_seconds"] - (time.monotonic() - self.started))
            await asyncio.wait_for(self.idle.wait(), timeout=remaining)
        except asyncio.TimeoutError:
            # The parent independently enforces the capture deadline. There will
            # be no next reader in this process; retain abandoned work in trace.
            for record in self.outstanding():
                record["abandoned_at_capture_deadline"] = True
        finally:
            if self.monitor:
                self.monitor.cancel()
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    def outstanding(self, viewport=None):
        return [record for record in self.trace if record["state"] in {"queued", "sent"}
                and (viewport is None or record["viewport"] == viewport)]

    async def finish_viewport(self, viewport):
        self.closed_viewports.add(viewport)
        tasks = []
        for number, task in list(self.callers.items()):
            if self.trace[number - 1]["viewport"] != viewport:
                continue
            self.trace[number - 1].update(caller_cancelled=True, cancelled_ms=self.milliseconds())
            tasks.append(task)
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        remaining = max(.001, self.settings["total_seconds"] - (time.monotonic() - self.started))
        await asyncio.wait_for(self.idle.wait(), timeout=remaining)

    async def exchange(self, url, method, resource, frame, viewport):
        if viewport in self.closed_viewports:
            raise asyncio.CancelledError()
        if self.failed:
            return {"blocked": "broker_protocol_error"}
        if time.monotonic() - self.started >= self.settings["total_seconds"]:
            return {"blocked": "capture_timeout"}
        if len(self.trace) >= 2 * self.settings["max_requests"]:
            return {"blocked": "rpc_request_limit"}
        if sum(r["viewport"] == viewport for r in self.trace) >= self.settings["max_requests"]:
            return {"blocked": "viewport_rpc_request_limit"}
        number = len(self.trace) + 1
        record = {"rpc_id": number, "url": url[:2048], "resource": resource, "viewport": viewport,
                  "queued_ms": self.milliseconds(), "state": "queued", "caller_cancelled": False}
        future = asyncio.get_running_loop().create_future()
        self.callers[number] = asyncio.current_task()
        self.trace.append(record)
        self.idle.clear()
        self.queue.put_nowait((self.PRIORITY.get(resource, 4), number,
            {"type": "request", "rpc_id": number, "url": url, "method": method, "resource": resource, "frame": frame,
             "viewport": viewport},
            record, future))
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            record["caller_cancelled"] = True
            record["cancelled_ms"] = self.milliseconds()
            raise
        finally:
            self.callers.pop(number, None)

    async def _pump(self):
        while True:
            _, number, message, record, future = await self.queue.get()
            try:
                if record["caller_cancelled"] or record["viewport"] in self.closed_viewports:
                    record.update(state="cancelled_before_dispatch", done_ms=self.milliseconds())
                    future.set_result({"blocked": "route_cancelled"})
                    continue
                if self.failed:
                    record.update(state="protocol_error", done_ms=self.milliseconds())
                    future.set_result({"blocked": "broker_protocol_error"})
                    continue
                record.update(state="sent", sent_ms=self.milliseconds())
                self.active = record
                self.sender(message)
                response = await asyncio.to_thread(self.receiver)
                if response.get("rpc_id") != number:
                    self.failed = True
                    response = {"blocked": "broker_protocol_error"}
                record.update(state="discarded_reply" if record["caller_cancelled"] else "replied",
                              done_ms=self.milliseconds(), broker_elapsed_ms=response.get("broker_elapsed_ms"),
                              blocked=response.get("blocked"), http_status=response.get("status"))
                future.set_result(response)
            except (ValueError, OSError, TypeError, AttributeError) as exc:
                self.failed = True
                record.update(state="protocol_error", error=type(exc).__name__, done_ms=self.milliseconds())
                if not future.done():
                    future.set_result({"blocked": "broker_protocol_error"})
            finally:
                self.active = None
                self.queue.task_done()
                if self.queue.empty():
                    self.idle.set()


async def fulfill_brokered(route, exchange, redirects, denied, viewport=None):
    """Never give Chromium a 3xx: its follow-up bypasses Playwright routing.

    Documents commit an inert handoff before navigate_document starts the next
    navigation, keeping the browser URL/base URL accurate. Resources use the
    final body. Every hop goes back through the host broker, including DNS,
    robots, same-site document checks and all request/byte/time budgets.
    """
    request = route.request
    url = request.url
    for _ in range(6):
        response = await exchange(url)
        if response.get("blocked"):
            denied.append({"reason": response["blocked"], "url": url, "viewport": viewport,
                           "resource_type": request.resource_type})
            await route.abort()
            return
        if response["status"] in REDIRECT_STATUSES:
            location = response["headers"].get("location")
            if not location:
                denied.append({"reason": "redirect_without_location", "url": url,
                               "resource_type": request.resource_type})
                await route.abort()
                return
            if request.resource_type == "document":
                redirects[request.url] = location
                await route.fulfill(status=200, headers=HANDOFF_HEADERS, body=HANDOFF_BODY)
                return
            url = location
            continue
        await route.fulfill(status=response["status"], headers=response["headers"],
                            body=base64.b64decode(response["body"], validate=True))
        return
    denied.append({"reason": "redirect_limit", "url": url})
    await route.abort()


async def navigate_document(page, target, timeout_ms, redirects, lifecycle=None):
    def record(event, url, **extra):
        if lifecycle is not None and len(lifecycle) < 360:
            lifecycle.append({"event": event, "url": url[:2048], **extra})

    deadline = time.monotonic() + timeout_ms / 1000
    redirects.clear()
    for _ in range(6):
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise NavigationTimeout("page_timeout_across_redirects")
        record("goto_started", target)
        response = await page.goto(target, wait_until="domcontentloaded", timeout=remaining)
        record("domcontentloaded", target)
        # Consume the redirect only after the handoff has successfully committed
        # and reached DOMContentLoaded. Never retry a failed/aborted navigation:
        # Chromium may still be committing chrome-error://chromewebdata/.
        destination = redirects.pop(target, None)
        if destination is None:
            return response
        record("redirect_handoff_complete", target, destination=destination[:2048])
        target = destination
    raise RedirectLimit("redirect_limit")


def send(value):
    sys.stdout.write(json.dumps(value, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def receive():
    line = sys.stdin.buffer.readline(MAX_LINE + 1)
    if not line or len(line) > MAX_LINE:
        raise ValueError("protocol_input_limit")
    return json.loads(line)


def isolated():
    # Defense in depth: parent also inspects the actual Docker network mode.
    if any(name != "lo" for _, name in socket.if_nameindex()):
        raise ValueError("network_namespace_not_isolated")
    for address, port in [("169.254.169.254", 80), ("1.1.1.1", 443), ("::1", 9)]:
        sock = socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(.25)
            if sock.connect_ex((address, port)) == 0:
                raise ValueError("unexpected_direct_connection")
        finally:
            sock.close()


def page_candidates(root, links):
    host = (urlsplit(root).hostname or "").removeprefix("www.")
    candidates = []
    for link in links:
        url = urlsplit(urljoin(root, link))
        path = unquote(url.path)
        if (url.scheme not in {"http", "https"} or url.username or url.password or url.query
                or (url.hostname or "").removeprefix("www.") != host
                or re.search(r"login|sign.?in|account|admin|checkout|cart|logout", path, re.I)):
            continue
        if re.search(r"about|contact|services?|products?|what-we-do", path, re.I):
            normalized = urlunsplit((url.scheme, url.netloc, url.path or "/", "", ""))
            if normalized not in candidates:
                candidates.append(normalized)
    return candidates[:3]


async def render(config):
    from playwright.async_api import async_playwright, TimeoutError as BrowserTimeout
    isolated()
    send({"type": "ready", "worker_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
          "isolation": "network-none"})
    settings, root = config["settings"], config["url"]
    evidence, denied, candidates, browser_failures, navigation_events = [], [], [], [], []
    document_redirects = {}
    requests = {"desktop": 0, "mobile": 0}
    omitted_denials = 0
    closing_overlay = False
    started = time.monotonic()

    rpc = BrokerRPC(settings)

    async def route_request(route, viewport):
        nonlocal omitted_denials
        request = route.request
        requests[viewport] += 1
        reason = ("capture_timeout" if time.monotonic() - started >= settings["total_seconds"] else
                  "viewport_browser_request_limit" if requests[viewport] > settings["max_requests"] else
                  "overlay_navigation_blocked" if closing_overlay and request.resource_type == "document" else
                  "interactive_or_unsupported_request" if request.method != "GET" or request.resource_type not in
                  {"document", "stylesheet", "script", "image", "font"} else None)
        if reason:
            if len(denied) < 4 * settings["max_requests"]:
                denied.append({"reason": reason, "url": request.url[:2048], "viewport": viewport,
                               "resource_type": request.resource_type,
                               "elapsed_ms": rpc.milliseconds()})
            else:
                omitted_denials += 1
            await route.abort()
            return
        try:
            main = request.frame.parent_frame is None
        except Exception:
            main = False
        async def exchange(url):
            return await rpc.exchange(url, request.method, request.resource_type,
                                      "main" if main else "subframe", viewport)
        await fulfill_brokered(route, exchange, document_redirects, denied, viewport)

    def route_handler(viewport):
        async def handle(route):
            await route_request(route, viewport)
        return handle

    async with rpc, async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, chromium_sandbox=True,
            args=["--disable-background-networking", "--disable-quic", "--disable-extensions",
                  "--disable-sync", "--no-first-run", "--disable-component-update"])
        # Capture both home viewports before spending any budget on extra pages.
        # Contexts are disposable per page; HTTP reservations remain per viewport.
        plan = [("desktop", 1440, 1000, root, 1), ("mobile", 390, 844, root, 1)]
        if settings.get("pages"):
            # Explicit pages replace the homepage and discovery, so the budget goes to the pages that were asked for.
            # The host checked them; the broker still checks every document and redirect for this site.
            plan = [(view, width, height, target, number)
                    for number, target in enumerate(settings["pages"][:settings["max_pages"]], start=1)
                    for view, width, height in (("desktop", 1440, 1000), ("mobile", 390, 844))]
        stopped_viewports = set()
        for name, width, height, target, sequence in plan:
            if name in stopped_viewports:
                continue
            rpc.closed_viewports.discard(name)  # previous scope was fully drained
            context = await browser.new_context(viewport={"width": width, "height": height},
                is_mobile=name == "mobile", has_touch=name == "mobile", service_workers="block",
                accept_downloads=False, java_script_enabled=True, locale="en-US")
            await context.route("**/*", route_handler(name))
            await context.route_web_socket("**/*", lambda websocket: websocket.close())
            await context.add_init_script("""document.addEventListener('submit', e => {
                e.preventDefault(); e.stopImmediatePropagation(); }, true);
                window.open = () => null;
                HTMLFormElement.prototype.submit = () => null;
                HTMLFormElement.prototype.requestSubmit = () => null;
                Object.defineProperty(navigator, 'sendBeacon', {value: () => false});""")
            page = await context.new_page()
            def failed_request(request):
                if len(browser_failures) < 4 * settings["max_requests"]:
                    browser_failures.append({"url": request.url[:2048],
                        "error": str(request.failure)[:1000],
                        "viewport": name, "elapsed_ms": rpc.milliseconds(),
                        "broker_redirect": request.url in document_redirects})
            page.on("requestfailed", failed_request)
            page.on("dialog", lambda dialog: asyncio.create_task(dialog.dismiss()))
            context.on("page", lambda popup: asyncio.create_task(popup.close()) if popup != page else None)
            index = sequence - 1
            while index < sequence:
                index += 1
                item = {"source_url": target, "final_url": target, "viewport": name,
                        "width": width, "height": height, "captured_at": int(time.time()),
                        "status": "error", "http_status": None, "title": "", "visible_text": "",
                        "screenshot": "", "error": ""}
                denied_before = len(denied)
                omitted_before = omitted_denials
                page_started = operation_started = time.monotonic()
                budget = PageDeadline(settings, started)
                item["rpc_started_ms"] = rpc.milliseconds()
                try:
                    item["operation"] = "navigation_domcontentloaded"
                    response = await budget.run(lambda: navigate_document(
                        page, target, budget.remaining_ms(), document_redirects, navigation_events))
                    item["http_status"] = response.status if response else None
                    item["final_url"] = page.url
                    # Navigation and readiness share a budget; neither gets a
                    # fresh deadline. Parent/broker also enforce the 180s cap.
                    item["operation"] = "font_image_readiness"
                    operation_started = time.monotonic()
                    await budget.run(lambda: wait_for_assets(page, rpc))
                    item["operation"] = "page_title"
                    operation_started = time.monotonic()
                    item["title"] = (await budget.run(page.title))[:1000]
                    item["operation"] = "visible_text"
                    operation_started = time.monotonic()
                    item["visible_text"] = (await budget.run(lambda: page.locator("body").inner_text(
                        timeout=budget.remaining_ms(3000))))[:settings["max_text_chars"]]
                    item["operation"] = "screenshot"
                    operation_started = time.monotonic()
                    screenshot = await budget.run(lambda: page.screenshot(type="png", full_page=False,
                        timeout=budget.remaining_ms(5000), animations="disabled"))
                    if len(screenshot) > 8 * 1024 * 1024:
                        raise ValueError("screenshot_too_large")
                    item["screenshot"] = base64.b64encode(screenshot).decode("ascii")
                    # Preserve pre-interaction pixels/text even if dismissal or
                    # subsequent readiness fails. Never replace prior attempts.
                    item["original_screenshot"] = item["screenshot"]
                    item["original_visible_text"] = item["visible_text"]
                    item["original_captured_at"] = int(time.time())
                    item["screenshot_phase"] = "original"
                    item["operation"] = "promotion_review"
                    operation_started = time.monotonic()
                    interaction = overlay_decision(await budget.run(lambda: page.evaluate(OVERLAY_PROBE)))
                    item["interactions"] = [interaction]
                    if interaction["decision"] == "dismiss":
                        # Recheck immediately before the only permitted click.
                        if overlay_decision(await budget.run(lambda: page.evaluate(OVERLAY_PROBE))) != interaction:
                            interaction.update(decision="review", reason="overlay_changed_before_click")
                        else:
                            overlay = page.locator(OVERLAY_SELECTOR).nth(interaction["overlay_index"])
                            button = overlay.locator(CLOSE_SELECTOR).nth(interaction["button_index"])
                            interaction.update(outcome="attempted", before_url=page.url,
                                               started_ms=rpc.milliseconds())
                            item["operation"] = "promotion_dismissal"
                            operation_started = time.monotonic()
                            closing_overlay = True
                            try:
                                await budget.run(lambda: button.click(timeout=budget.remaining_ms(2000)))
                                await budget.run(lambda: overlay.wait_for(state="hidden", timeout=budget.remaining_ms(2000)))
                                if page.url != item["final_url"]:
                                    raise ValueError("promotion_close_changed_url")
                                interaction.update(outcome="dismissed", after_url=page.url,
                                                   finished_ms=rpc.milliseconds())
                            except Exception:
                                interaction.update(outcome="failed_requires_review", after_url=page.url,
                                                   finished_ms=rpc.milliseconds())
                                raise
                            finally:
                                closing_overlay = False
                            item["operation"] = "post_interaction_readiness"
                            operation_started = time.monotonic()
                            await budget.run(lambda: wait_for_assets(page, rpc))
                            item["operation"] = "post_interaction_text"
                            operation_started = time.monotonic()
                            item["visible_text"] = (await budget.run(lambda: page.locator("body").inner_text(
                                timeout=budget.remaining_ms(3000))))[:settings["max_text_chars"]]
                            item["operation"] = "post_interaction_screenshot"
                            operation_started = time.monotonic()
                            screenshot = await budget.run(lambda: page.screenshot(type="png", full_page=False,
                                timeout=budget.remaining_ms(5000), animations="disabled"))
                            if len(screenshot) > 8 * 1024 * 1024:
                                raise ValueError("screenshot_too_large")
                            if page.url != item["final_url"]:
                                raise ValueError("post_promotion_navigation_changed_url")
                            item["screenshot"] = base64.b64encode(screenshot).decode("ascii")
                            item["screenshot_phase"] = "after_promotion_dismissal"
                            remaining_overlay = overlay_decision(await budget.run(lambda: page.evaluate(OVERLAY_PROBE)))
                            if remaining_overlay["decision"] != "none":
                                item["overlay_review"] = "overlay_remains_after_dismissal"
                    item["operation"] = "complete"
                    pending = rpc.outstanding(name)
                    item["outstanding_requests"] = [dict(record) for record in pending]
                    status = item["http_status"] or 0
                    if status in {401, 403, 429}:
                        item.update(status="blocked", error="http_access_restriction")
                    elif not 200 <= status < 300:
                        item.update(status="error", error="http_error")
                    elif pending:
                        item.update(status="timeout", error="resources_still_pending_after_bounded_readiness")
                    elif any(denial_kind(x["reason"]) == "timeout" for x in denied[denied_before:]):
                        item.update(status="timeout", error="capture_timeout")
                    elif len(denied) > denied_before or omitted_denials > omitted_before:
                        # The page itself was received (HTTP 2xx, no navigation failure). When every refusal was
                        # a subresource refused by policy (a tracker script or beacon, an off-site font or image,
                        # a third-party iframe such as a consent banner), the page is partial evidence and the
                        # next pages may still be captured. A refused main-frame document, an unrecorded refusal,
                        # a timeout or an exhausted request budget stops this viewport as before.
                        subresources_only = omitted_denials == omitted_before and all(
                            (record.get("resource_type") not in {None, "document"}
                             or record["reason"] == "subframe_blocked")
                            and denial_kind(record["reason"]) not in {"timeout", "capture_limit"}
                            for record in denied[denied_before:])
                        item.update(status="blocked", error="subresources_denied" if subresources_only
                                    else "one_or_more_requests_blocked")
                    elif re.search(r"accept (all )?cookies|cookie consent|consent required", item["visible_text"], re.I):
                        item.update(status="cookie_wall", error="possible_cookie_wall_requires_review")
                    elif interaction["decision"] == "review" or item.get("overlay_review"):
                        item.update(status="blocked", error="overlay_requires_review")
                    else:
                        item["status"] = "success"
                    if index == 1 and name == "desktop" and item["status"] == "success" and not settings.get("pages"):
                        item["operation"] = "page_links"
                        operation_started = time.monotonic()
                        links = await budget.run(lambda: page.locator("a[href]").evaluate_all(
                            "nodes => nodes.slice(0,200).map(n => n.href)"))
                        candidates = page_candidates(page.url, links)[:settings["max_pages"] - 1]
                        for number, candidate in enumerate(candidates, start=2):
                            plan.extend([("desktop", 1440, 1000, candidate, number), ("mobile", 390, 844, candidate, number)])
                        item["operation"] = "complete"
                except (BrowserTimeout, TimeoutError) as exc:
                    item.update(status="timeout", error="page_timeout: " + (str(exc) or "page_budget_exhausted")[:2000])
                except Exception as exc:
                    reasons = denied[denied_before:]
                    state = "timeout" if any("timeout" in r["reason"] for r in reasons) else "blocked" if reasons or isinstance(exc, RedirectLimit) else "error"
                    item.update(status=state,
                                error=reasons[0]["reason"] if reasons else type(exc).__name__ + ": " + str(exc)[:2000])
                if page.url != "about:blank":
                    if item.get("original_screenshot") and item.get("screenshot_phase") == "original":
                        if page.url != item["final_url"]:
                            # These pixels predate the interaction/navigation.
                            # Do not attribute them to a refused/error-page URL.
                            item["observed_page_url"] = page.url
                            if item["status"] == "success":
                                item.update(status="error", error="navigation_changed_after_original_view")
                    else:
                        item["final_url"] = page.url
                item.setdefault("outstanding_requests", [dict(record) for record in rpc.outstanding(name)])
                item["operation_elapsed_ms"] = round((time.monotonic() - operation_started) * 1000)
                item["page_elapsed_ms"] = round((time.monotonic() - page_started) * 1000)
                item["rpc_finished_ms"] = rpc.milliseconds()
                item["limitations"] = sorted({x["reason"] for x in denied[denied_before:]})
                if omitted_denials > omitted_before:
                    item["limitations"].append("denial_log_truncated")
                item["text_usability"] = "source_observations_require_review" if item["visible_text"] else "unavailable"
                item["screenshot_usability"] = ("requires_visual_review" if item["screenshot"] else "unavailable")
                evidence.append(item)
                if item["status"] in {"blocked", "timeout", "cookie_wall", "error"} \
                        and item.get("error") != "subresources_denied":
                    stopped_viewports.add(name)
                    break  # never work around an access or consent block
            try:
                await rpc.finish_viewport(name)
            except asyncio.TimeoutError:
                evidence[-1].update(status="timeout", error="broker_drain_capture_deadline", operation="broker_drain")
                await context.close()
                break
            await context.close()
        await browser.close()
    statuses = [item["status"] for item in evidence]
    status = next((state for state in ("blocked", "cookie_wall", "timeout", "error") if state in statuses), "success")
    for decision in denied:
        decision["kind"] = denial_kind(decision["reason"])
    return {"type": "result", "status": status, "error": "" if status == "success" else "See per-page evidence and blocked requests.",
            "pages": evidence, "denied": denied, "browser_failures": browser_failures,
            "navigation_events": navigation_events,
            "broker_rpc": {"requests": rpc.trace, "max_event_loop_lag_ms": rpc.max_loop_lag_ms,
                           "lag_events": rpc.lag_events,
                           "event_loop_sample_ms": 100, "network_concurrency": 1},
            "browser_requests": requests, "omitted_denials": omitted_denials, "isolation": "network-none"}


if __name__ == "__main__":
    try:
        result = asyncio.run(render(receive()))
        send(result)
    except Exception as exc:
        send({"type": "fatal", "error": type(exc).__name__ + ": " + str(exc)[:4000]})
        sys.exit(1)
