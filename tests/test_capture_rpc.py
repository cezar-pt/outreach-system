"""Deterministic pipe/cancellation tests: no Docker, DNS, network or sleeps."""
import asyncio
import importlib.util
from pathlib import Path
import queue


spec = importlib.util.spec_from_file_location("rpc_capture_worker", Path(__file__).resolve().parents[1] / "capture-runtime" / "worker.py")
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


async def turn():
    ready = asyncio.Event()
    asyncio.get_running_loop().call_soon(ready.set)
    await ready.wait()


class Pipe:
    def __init__(self):
        self.sent = asyncio.Queue()
        self.replies = queue.Queue()

    def send(self, message):
        self.sent.put_nowait(message)

    def receive(self):
        return self.replies.get(timeout=2)

    def reply(self, message, **extra):
        self.replies.put({"rpc_id": message["rpc_id"], "status": 200, **extra})


def test_cancelled_inflight_read_is_drained_before_next_viewport():
    async def check():
        pipe = Pipe()
        async with worker.BrokerRPC({"max_requests": 10, "total_seconds": 5}, pipe.send, pipe.receive) as rpc:
            first = asyncio.create_task(rpc.exchange("https://fixtures.capture-selftest.net/old.png", "GET", "image", "main", "desktop"))
            sent = await pipe.sent.get()
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            second = asyncio.create_task(rpc.exchange("https://fixtures.capture-selftest.net/new.css", "GET", "stylesheet", "main", "mobile"))
            await turn()
            assert pipe.sent.empty()  # The cancelled caller cannot release the reader.
            assert rpc.active["viewport"] == "desktop"
            assert [r["state"] for r in rpc.outstanding()] == ["sent", "queued"]
            pipe.reply(sent, body="old")
            next_sent = await pipe.sent.get()
            assert next_sent["url"].endswith("new.css")
            pipe.reply(next_sent, body="new")
            assert (await second)["body"] == "new"
            await rpc.idle.wait()
            assert rpc.trace[0]["state"] == "discarded_reply"
            assert rpc.trace[1]["state"] == "replied"
    asyncio.run(check())


def test_parser_dependency_overtakes_queued_images_without_network_parallelism():
    async def check():
        pipe = Pipe()
        async with worker.BrokerRPC({"max_requests": 10, "total_seconds": 5}, pipe.send, pipe.receive) as rpc:
            def call(name, resource):
                return asyncio.create_task(rpc.exchange("https://fixtures.capture-selftest.net/" + name, "GET", resource, "main", "desktop"))
            tasks = [call("active.png", "image")]
            active = await pipe.sent.get()
            tasks += [call("queued1.png", "image"), call("queued2.png", "image"), call("parser.js", "script")]
            await turn()
            assert pipe.sent.empty()
            # The event loop services an unrelated callback while pipe I/O waits.
            assert len(rpc.trace) == 4
            pipe.reply(active)
            order = []
            for _ in range(3):
                sent = await pipe.sent.get()
                order.append(sent["url"].rsplit("/", 1)[1])
                assert pipe.sent.empty()
                pipe.reply(sent)
            await asyncio.gather(*tasks)
            assert order == ["parser.js", "queued1.png", "queued2.png"]
            for record in rpc.trace:
                assert record["queued_ms"] <= record["sent_ms"] <= record["done_ms"]
    asyncio.run(check())


def test_cancelled_queued_route_never_fetches_its_resource():
    async def check():
        pipe = Pipe()
        async with worker.BrokerRPC({"max_requests": 10, "total_seconds": 5}, pipe.send, pipe.receive) as rpc:
            first = asyncio.create_task(rpc.exchange("https://fixtures.capture-selftest.net/active", "GET", "image", "main", "desktop"))
            active = await pipe.sent.get()
            queued = asyncio.create_task(rpc.exchange("https://fixtures.capture-selftest.net/cancelled", "GET", "image", "main", "desktop"))
            await turn()
            queued.cancel()
            await asyncio.gather(queued, return_exceptions=True)
            pipe.reply(active)
            await first
            await rpc.idle.wait()
            assert pipe.sent.empty()
            assert rpc.trace[-1]["state"] == "cancelled_before_dispatch"
    asyncio.run(check())


def test_mismatched_response_identity_fails_closed():
    async def check():
        pipe = Pipe()
        async with worker.BrokerRPC({"max_requests": 10, "total_seconds": 5}, pipe.send, pipe.receive) as rpc:
            call = asyncio.create_task(rpc.exchange("https://fixtures.capture-selftest.net/", "GET", "document", "main", "desktop"))
            sent = await pipe.sent.get()
            pipe.replies.put({"rpc_id": sent["rpc_id"] + 1, "status": 200})
            assert (await call)["blocked"] == "broker_protocol_error"
            assert (await rpc.exchange("https://fixtures.capture-selftest.net/next", "GET", "document", "main", "desktop"))["blocked"] == "broker_protocol_error"
            assert pipe.sent.empty()
    asyncio.run(check())


def test_rpc_queue_cannot_exceed_request_budget():
    async def check():
        pipe = Pipe()
        async with worker.BrokerRPC({"max_requests": 1, "total_seconds": 5}, pipe.send, pipe.receive) as rpc:
            first = asyncio.create_task(rpc.exchange("https://fixtures.capture-selftest.net/", "GET", "document", "main", "desktop"))
            sent = await pipe.sent.get()
            denied = await rpc.exchange("https://fixtures.capture-selftest.net/extra", "GET", "image", "main", "desktop")
            assert denied["blocked"] == "viewport_rpc_request_limit"
            assert len(rpc.trace) == 1
            pipe.reply(sent)
            await first
    asyncio.run(check())


def test_viewport_close_cancels_queued_assets_and_drains_only_active_request():
    async def check():
        pipe = Pipe()
        async with worker.BrokerRPC({"max_requests": 10, "total_seconds": 5}, pipe.send, pipe.receive) as rpc:
            first = asyncio.create_task(rpc.exchange("https://fixtures.capture-selftest.net/active", "GET", "image", "main", "desktop"))
            sent = await pipe.sent.get()
            queued = asyncio.create_task(rpc.exchange("https://fixtures.capture-selftest.net/queued", "GET", "image", "main", "desktop"))
            await turn()
            closing = asyncio.create_task(rpc.finish_viewport("desktop"))
            await turn()
            pipe.reply(sent)
            await closing
            results = await asyncio.gather(first, queued, return_exceptions=True)
            assert all(isinstance(result, asyncio.CancelledError) for result in results)
            assert pipe.sent.empty()
            assert [record["state"] for record in rpc.trace] == ["discarded_reply", "cancelled_before_dispatch"]
            extra = await asyncio.gather(rpc.exchange("https://fixtures.capture-selftest.net/late", "GET", "image", "main", "desktop"), return_exceptions=True)
            assert isinstance(extra[0], asyncio.CancelledError)
            assert len(rpc.trace) == 2
    asyncio.run(check())


def test_desktop_rpc_exhaustion_preserves_the_entire_mobile_reservation():
    async def check():
        pipe = Pipe()
        async with worker.BrokerRPC({"max_requests": 2, "total_seconds": 5}, pipe.send, pipe.receive) as rpc:
            for viewport in ("desktop", "mobile"):
                for number in range(2):
                    call = asyncio.create_task(rpc.exchange(f"https://fixtures.capture-selftest.net/{viewport}-{number}", "GET", "image", "main", viewport))
                    message = await pipe.sent.get()
                    assert message["viewport"] == viewport
                    pipe.reply(message)
                    assert (await call)["status"] == 200
                if viewport == "desktop":
                    denied = await rpc.exchange("https://fixtures.capture-selftest.net/excess", "GET", "image", "main", viewport)
                    assert denied["blocked"] == "viewport_rpc_request_limit"
                    assert len(rpc.trace) == 2
            assert len(rpc.trace) == 4
            assert (await rpc.exchange("https://fixtures.capture-selftest.net/excess", "GET", "image", "main", "mobile"))["blocked"] == "rpc_request_limit"
    asyncio.run(check())


def test_rpc_time_limit_is_distinct_from_request_count(monkeypatch):
    from types import SimpleNamespace
    timer = SimpleNamespace(now=0)
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: timer.now))
    rpc = worker.BrokerRPC({"max_requests": 2, "total_seconds": 5})
    timer.now = 5
    result = asyncio.run(rpc.exchange("https://fixtures.capture-selftest.net/", "GET", "document", "main", "mobile"))
    assert result["blocked"] == "capture_timeout" and not rpc.trace
